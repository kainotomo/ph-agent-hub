//go:build linux

// Package tools registers the phub-remote MCP tool surface.
package tools

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"os/exec"
	"path"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/google/jsonschema-go/jsonschema"
	"github.com/kainotomo/ph-agent-hub/remote/internal/approval"
	"github.com/kainotomo/ph-agent-hub/remote/internal/audit"
	"github.com/kainotomo/ph-agent-hub/remote/internal/execx"
	"github.com/kainotomo/ph-agent-hub/remote/internal/runs"
	"github.com/kainotomo/ph-agent-hub/remote/internal/safefs"
	"github.com/kainotomo/ph-agent-hub/remote/internal/state"
	"github.com/modelcontextprotocol/go-sdk/mcp"
	"golang.org/x/sys/unix"
)

// Deps is the shared tool state.
type Deps struct {
	Root         *safefs.Root
	Store        *state.Store
	Runner       *execx.Runner
	Runs         *runs.Registry
	SandboxErr   string
	ConnectionID string
	RunID        string
	Approval     *approval.Verifier
	Audit        *audit.Writer
	Logger       *slog.Logger
}

func (d *Deps) guard() error {
	if d.SandboxErr != "" {
		return &safefs.Error{Code: d.SandboxErr, Message: "remote confinement is not available; refusing to run tools"}
	}
	return nil
}

// Register adds every tool to the MCP server.
func Register(s *mcp.Server, d *Deps) {
	addTool(s, "exec", "Run a shell command in the bound workspace. Output is combined stdout/stderr; the exit code is returned. The working directory and exported environment persist between calls.", d.exec)
	addTool(s, "read_file", "Read a UTF-8 text file relative to the workspace root, with optional line paging.", d.readFile)
	addTool(s, "write_file", "Atomically write a text file relative to the workspace root.", d.writeFile)
	addTool(s, "search", "Search regular text files under the workspace root with a Go regular expression.", d.search)
	addTool(s, "git_status", "Run git status --porcelain inside the workspace root (read-only).", d.gitStatus)
	addTool(s, "git_diff", "Run git diff inside the workspace root (read-only).", d.gitDiff)
	addTool(s, "run_start", "Start a long-running command in the background. Use run_output and run_cancel with the returned handle.", d.runStart)
	addTool(s, "run_output", "Read output from a background run, optionally waiting for new output.", d.runOutput)
	addTool(s, "run_cancel", "Cancel a background run and kill its process group.", d.runCancel)
	addTool(s, "state_reset", "Reset the persistent working directory and exported environment to the workspace root.", d.stateReset)
}

type toolFunc[T any] func(context.Context, *mcp.CallToolRequest, T) *mcp.CallToolResult

func addTool[T any](s *mcp.Server, name, description string, fn toolFunc[T]) {
	schema, err := jsonschema.For[T](nil)
	if err != nil {
		panic(fmt.Sprintf("tool %s: schema: %v", name, err))
	}
	// The approval token is hub-injected, never model-input.  Remove it from
	// the advertised schema while keeping the field unmarshalable.
	if schema.Properties != nil {
		delete(schema.Properties, "approval_token")
	}
	if len(schema.Required) > 0 {
		filtered := schema.Required[:0]
		for _, field := range schema.Required {
			if field != "approval_token" {
				filtered = append(filtered, field)
			}
		}
		schema.Required = filtered
	}
	s.AddTool(&mcp.Tool{Name: name, Description: description, InputSchema: schema}, func(ctx context.Context, req *mcp.CallToolRequest) (*mcp.CallToolResult, error) {
		var in T
		if len(req.Params.Arguments) > 0 {
			if err := json.Unmarshal(req.Params.Arguments, &in); err != nil {
				return failure(&safefs.Error{Code: "invalid_arguments", Message: err.Error()}), nil
			}
		}
		return fn(ctx, req, in), nil
	})
}

// ---------------------------------------------------------------- results

func success(text string, structured any) *mcp.CallToolResult {
	return &mcp.CallToolResult{
		Content:           []mcp.Content{&mcp.TextContent{Text: text}},
		StructuredContent: structured,
	}
}

func failure(err error) *mcp.CallToolResult {
	code, msg := "internal_error", err.Error()
	var se *safefs.Error
	if errors.As(err, &se) {
		code, msg = se.Code, se.Message
	}
	payload := map[string]any{"error": map[string]any{"code": code, "message": msg}}
	b, _ := json.Marshal(payload)
	return &mcp.CallToolResult{
		IsError:           true,
		Content:           []mcp.Content{&mcp.TextContent{Text: string(b)}},
		StructuredContent: payload,
	}
}

func failureWithOutput(code, message, output string) *mcp.CallToolResult {
	payload := map[string]any{"error": map[string]any{"code": code, "message": message}}
	b, _ := json.Marshal(payload)
	text := string(b)
	if output != "" {
		text += "\n\n" + output
	}
	return &mcp.CallToolResult{
		IsError:           true,
		Content:           []mcp.Content{&mcp.TextContent{Text: text}},
		StructuredContent: payload,
	}
}

// ---------------------------------------------------------------- exec

type ExecInput struct {
	Command        string            `json:"command" jsonschema:"shell command to run"`
	Cwd            string            `json:"cwd,omitempty" jsonschema:"working directory relative to the workspace root"`
	Env            map[string]string `json:"env,omitempty" jsonschema:"environment variables for this command"`
	TimeoutSeconds int               `json:"timeout_seconds,omitempty" jsonschema:"wall-clock timeout in seconds (default 60, max 600)"`
	ApprovalToken  string            `json:"approval_token,omitempty" jsonschema:"-"`
}

func (d *Deps) exec(ctx context.Context, req *mcp.CallToolRequest, in ExecInput) *mcp.CallToolResult {
	if err := d.guard(); err != nil {
		d.writeAudit(audit.Record{Tool: "exec", Command: in.Command, Cwd: in.Cwd, Result: "failed"})
		return failure(err)
	}
	identity := commandIdentity("exec", in.Command, in.Cwd, in.Env, in.TimeoutSeconds)
	tokenID, refused := d.authorize("exec", identity, in.ApprovalToken)
	if refused != nil {
		return refused
	}
	timeout := time.Duration(in.TimeoutSeconds) * time.Second
	if timeout <= 0 {
		timeout = execx.DefaultExecTimeout
	}
	if timeout > execx.MaxExecTimeout {
		timeout = execx.MaxExecTimeout
	}
	runCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	proc, err := d.Runner.Start(runCtx, execx.Request{
		Command: in.Command,
		Cwd:     in.Cwd,
		Env:     in.Env,
		Timeout: timeout,
	})
	if err != nil {
		d.writeAudit(audit.Record{Tool: "exec", Command: in.Command, Cwd: in.Cwd, Result: "failed", Approval: approvalMode(tokenID), TokenID: tokenID})
		return failure(err)
	}
	stop := startProgress(ctx, req, proc.Output(), timeout)
	res, _ := proc.Wait(runCtx)
	stop()
	exitCode := res.ExitCode
	if res.Cancelled {
		d.writeAudit(audit.Record{Tool: "exec", Command: in.Command, Cwd: res.Cwd, ExitCode: &exitCode, DurationMS: res.DurationMS, Cancelled: true, Result: "failed", Approval: approvalMode(tokenID), TokenID: tokenID})
		return failureWithOutput("cancelled", "command cancelled", res.Output)
	}
	if res.TimedOut {
		d.writeAudit(audit.Record{Tool: "exec", Command: in.Command, Cwd: res.Cwd, ExitCode: &exitCode, DurationMS: res.DurationMS, TimedOut: true, Result: "failed", Approval: approvalMode(tokenID), TokenID: tokenID})
		return failureWithOutput("timeout", "command timed out; use run_start for long work", res.Output)
	}
	d.writeAudit(audit.Record{Tool: "exec", Command: in.Command, Cwd: res.Cwd, ExitCode: &exitCode, DurationMS: res.DurationMS, Result: "executed", Approval: approvalMode(tokenID), TokenID: tokenID})
	header := fmt.Sprintf("[exit_code=%d cwd=%s duration_ms=%d output_bytes=%d truncated=%t]", res.ExitCode, res.Cwd, res.DurationMS, res.OutputBytes, res.Truncated)
	text := header
	if res.Output != "" {
		text += "\n" + res.Output
	}
	return success(text, map[string]any{
		"exit_code":    res.ExitCode,
		"signal":       res.Signal,
		"cwd":          res.Cwd,
		"duration_ms":  res.DurationMS,
		"truncated":    res.Truncated,
		"output_bytes": res.OutputBytes,
	})
}

func startProgress(ctx context.Context, req *mcp.CallToolRequest, out *execx.Output, total time.Duration) func() {
	if req.Session == nil || req.Params.GetProgressToken() == nil {
		return func() {}
	}
	token := req.Params.GetProgressToken()
	done := make(chan struct{})
	var once sync.Once
	start := time.Now()
	go func() {
		ticker := time.NewTicker(time.Second)
		defer ticker.Stop()
		for {
			select {
			case <-done:
				return
			case <-ctx.Done():
				return
			case <-ticker.C:
				_ = req.Session.NotifyProgress(ctx, &mcp.ProgressNotificationParams{
					ProgressToken: token,
					Progress:      time.Since(start).Seconds(),
					Total:         total.Seconds(),
					Message:       fmt.Sprintf("%d bytes", out.Len()),
				})
			}
		}
	}()
	return func() { once.Do(func() { close(done) }) }
}

// ---------------------------------------------------------------- files

type ReadInput struct {
	Path     string `json:"path" jsonschema:"file path relative to the workspace root"`
	Offset   int    `json:"offset,omitempty" jsonschema:"1-based first line (default 1)"`
	Limit    int    `json:"limit,omitempty" jsonschema:"number of lines (default 2000, max 10000)"`
	MaxBytes int64  `json:"max_bytes,omitempty" jsonschema:"maximum bytes to read (default 4194304)"`
}

func (d *Deps) readFile(ctx context.Context, req *mcp.CallToolRequest, in ReadInput) *mcp.CallToolResult {
	if err := d.guard(); err != nil {
		return failure(err)
	}
	if in.Offset <= 0 {
		in.Offset = 1
	}
	if in.Limit <= 0 {
		in.Limit = 2000
	}
	if in.Limit > 10000 {
		in.Limit = 10000
	}
	data, truncated, err := d.Root.ReadFile(in.Path, in.MaxBytes)
	if err != nil {
		return failure(err)
	}
	if bytes.IndexByte(data, 0) >= 0 {
		return failure(&safefs.Error{Code: "not_a_text_file", Message: "file appears to be binary: " + in.Path})
	}
	lines := strings.Split(string(data), "\n")
	start := in.Offset - 1
	if start >= len(lines) {
		start = len(lines)
	}
	end := start + in.Limit
	if end > len(lines) {
		end = len(lines)
	}
	next := 0
	if end < len(lines) {
		next = end + 1
	}
	body := strings.Join(lines[start:end], "\n")
	header := fmt.Sprintf("[path=%s lines=%d-%d of %d next_offset=%d truncated=%t]", in.Path, start+1, end, len(lines), next, truncated || next > 0)
	text := header
	if body != "" {
		text += "\n" + body
	}
	return success(text, map[string]any{
		"path":        in.Path,
		"lines":       len(lines),
		"offset":      start + 1,
		"next_offset": next,
		"truncated":   truncated || next > 0,
	})
}

type WriteInput struct {
	Path       string `json:"path" jsonschema:"file path relative to the workspace root"`
	Content    string `json:"content" jsonschema:"UTF-8 file content"`
	CreateDirs *bool  `json:"create_dirs,omitempty" jsonschema:"create missing parent directories (default true)"`
	Mode       string `json:"mode,omitempty" jsonschema:"octal file mode (default 0644)"`
}

func (d *Deps) writeFile(ctx context.Context, req *mcp.CallToolRequest, in WriteInput) *mcp.CallToolResult {
	if err := d.guard(); err != nil {
		return failure(err)
	}
	mode := os.FileMode(0o644)
	if in.Mode != "" {
		v, err := strconv.ParseUint(strings.TrimPrefix(in.Mode, "0o"), 8, 32)
		if err != nil {
			return failure(&safefs.Error{Code: "invalid_mode", Message: "mode must be octal"})
		}
		mode = os.FileMode(v).Perm()
	}
	createDirs := true
	if in.CreateDirs != nil {
		createDirs = *in.CreateDirs
	}
	if createDirs {
		dir := path.Dir(in.Path)
		if dir != "." {
			if err := d.Root.MkdirAll(dir, 0o755); err != nil {
				return failure(err)
			}
		}
	}
	contentBytes := []byte(in.Content)
	if err := d.Root.WriteFileAtomic(in.Path, contentBytes, mode); err != nil {
		d.writeAudit(audit.Record{Tool: "write_file", Path: in.Path, Bytes: len(contentBytes), SHA256: sha256Hex(contentBytes), Result: "failed"})
		return failure(err)
	}
	d.writeAudit(audit.Record{Tool: "write_file", Path: in.Path, Bytes: len(contentBytes), SHA256: sha256Hex(contentBytes), Result: "executed"})
	return success(fmt.Sprintf("[wrote %d bytes to %s mode=%04o]", len(in.Content), in.Path, mode), map[string]any{
		"path":          in.Path,
		"bytes_written": len(in.Content),
		"mode":          fmt.Sprintf("%04o", mode),
	})
}

// ---------------------------------------------------------------- search

type SearchInput struct {
	Pattern       string `json:"pattern" jsonschema:"Go regular expression"`
	Path          string `json:"path,omitempty" jsonschema:"directory relative to the workspace root (default .)"`
	Glob          string `json:"glob,omitempty" jsonschema:"optional basename glob (e.g. *.go)"`
	CaseSensitive bool   `json:"case_sensitive,omitempty" jsonschema:"case-sensitive match (default false)"`
	MaxResults    int    `json:"max_results,omitempty" jsonschema:"maximum hits (default 200, max 1000)"`
	MaxFileBytes  int64  `json:"max_file_bytes,omitempty" jsonschema:"maximum bytes per file (default 1048576)"`
}

type searchHit struct {
	Path string `json:"path"`
	Line int    `json:"line"`
	Text string `json:"text"`
}

var errSearchLimit = errors.New("search limit")

func (d *Deps) search(ctx context.Context, req *mcp.CallToolRequest, in SearchInput) *mcp.CallToolResult {
	if err := d.guard(); err != nil {
		return failure(err)
	}
	if in.Path == "" {
		in.Path = "."
	}
	if in.MaxResults <= 0 {
		in.MaxResults = 200
	}
	if in.MaxResults > 1000 {
		in.MaxResults = 1000
	}
	if in.MaxFileBytes <= 0 || in.MaxFileBytes > safefs.MaxReadBytes {
		in.MaxFileBytes = 1024 * 1024
	}
	pattern := in.Pattern
	if !in.CaseSensitive {
		pattern = "(?i)" + pattern
	}
	re, err := regexp.Compile(pattern)
	if err != nil {
		return failure(&safefs.Error{Code: "invalid_pattern", Message: err.Error()})
	}
	if in.Glob != "" {
		if _, err := path.Match(in.Glob, "x"); err != nil {
			return failure(&safefs.Error{Code: "invalid_glob", Message: err.Error()})
		}
	}
	var hits []searchHit
	err = d.Root.Walk(in.Path, func(rel string, info os.FileInfo) error {
		select {
		case <-ctx.Done():
			return ctx.Err()
		default:
		}
		if in.Glob != "" {
			if ok, _ := path.Match(in.Glob, path.Base(rel)); !ok {
				return nil
			}
		}
		data, _, err := d.Root.ReadFile(rel, in.MaxFileBytes)
		if err != nil || len(data) == 0 || bytes.IndexByte(data, 0) >= 0 {
			return nil
		}
		for i, line := range strings.Split(string(data), "\n") {
			if re.MatchString(line) {
				hits = append(hits, searchHit{Path: rel, Line: i + 1, Text: strings.TrimSpace(line)})
				if len(hits) >= in.MaxResults {
					return errSearchLimit
				}
			}
		}
		return nil
	})
	if err != nil && !errors.Is(err, errSearchLimit) && !errors.Is(err, context.Canceled) {
		return failure(err)
	}
	var b strings.Builder
	fmt.Fprintf(&b, "[search pattern=%q path=%s hits=%d]\n", in.Pattern, in.Path, len(hits))
	for _, hit := range hits {
		fmt.Fprintf(&b, "%s:%d: %s\n", hit.Path, hit.Line, hit.Text)
	}
	return success(strings.TrimRight(b.String(), "\n"), map[string]any{
		"hits":  hits,
		"count": len(hits),
	})
}

// ---------------------------------------------------------------- git

type GitStatusInput struct {
	Path string `json:"path,omitempty" jsonschema:"directory relative to the workspace root (default .)"`
}

func (d *Deps) gitStatus(ctx context.Context, req *mcp.CallToolRequest, in GitStatusInput) *mcp.CallToolResult {
	if err := d.guard(); err != nil {
		return failure(err)
	}
	if in.Path == "" {
		in.Path = "."
	}
	out, code, err := d.runGit(ctx, in.Path, []string{"status", "--porcelain=v1"})
	if err != nil {
		return failure(err)
	}
	return success(fmt.Sprintf("[git status exit=%d]\n%s", code, out), map[string]any{
		"exit_code": code,
		"output":    out,
	})
}

type GitDiffInput struct {
	Path   string `json:"path,omitempty" jsonschema:"directory relative to the workspace root (default .)"`
	Staged bool   `json:"staged,omitempty" jsonschema:"show the staged diff"`
}

func (d *Deps) gitDiff(ctx context.Context, req *mcp.CallToolRequest, in GitDiffInput) *mcp.CallToolResult {
	if err := d.guard(); err != nil {
		return failure(err)
	}
	if in.Path == "" {
		in.Path = "."
	}
	args := []string{"diff", "--no-ext-diff", "--no-color"}
	if in.Staged {
		args = append(args, "--cached")
	}
	out, code, err := d.runGit(ctx, in.Path, args)
	if err != nil {
		return failure(err)
	}
	return success(fmt.Sprintf("[git diff exit=%d]\n%s", code, out), map[string]any{
		"exit_code": code,
		"output":    out,
	})
}

func (d *Deps) runGit(ctx context.Context, cwdRel string, args []string) (string, int, error) {
	gitPath, err := exec.LookPath("git")
	if err != nil {
		return "", -1, &safefs.Error{Code: "git_unavailable", Message: "git is not installed on the remote machine"}
	}
	cwd, err := d.Root.Abs(cwdRel)
	if err != nil {
		return "", -1, err
	}
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	full := append([]string{"-C", cwd, "-c", "color.ui=false", "--no-pager"}, args...)
	cmd := exec.Command(gitPath, full...)
	cmd.Dir = cwd
	cmd.Env = append(os.Environ(), "GIT_OPTIONAL_LOCKS=0")
	out := execx.NewOutput(1024 * 1024)
	cmd.Stdout = out
	cmd.Stderr = out
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true, Pdeathsig: syscall.SIGKILL}
	if err := cmd.Start(); err != nil {
		return "", -1, &safefs.Error{Code: "git_failed", Message: err.Error()}
	}
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()
	select {
	case <-done:
	case <-ctx.Done():
		_ = unix.Kill(-cmd.Process.Pid, unix.SIGKILL)
		<-done
		text, _ := out.String()
		return text, -1, &safefs.Error{Code: "timeout", Message: "git command timed out"}
	}
	text, _ := out.String()
	return text, cmd.ProcessState.ExitCode(), nil
}

// ---------------------------------------------------------------- handles

type RunStartInput struct {
	Command        string            `json:"command" jsonschema:"shell command to run"`
	Cwd            string            `json:"cwd,omitempty" jsonschema:"working directory relative to the workspace root"`
	Env            map[string]string `json:"env,omitempty" jsonschema:"environment variables"`
	TimeoutSeconds int               `json:"timeout_seconds,omitempty" jsonschema:"wall-clock timeout in seconds (default 3600)"`
	ApprovalToken  string            `json:"approval_token,omitempty" jsonschema:"-"`
}

func (d *Deps) runStart(ctx context.Context, req *mcp.CallToolRequest, in RunStartInput) *mcp.CallToolResult {
	if err := d.guard(); err != nil {
		d.writeAudit(audit.Record{Tool: "run_start", Command: in.Command, Cwd: in.Cwd, Result: "failed"})
		return failure(err)
	}
	identity := commandIdentity("run_start", in.Command, in.Cwd, in.Env, in.TimeoutSeconds)
	tokenID, refused := d.authorize("run_start", identity, in.ApprovalToken)
	if refused != nil {
		return refused
	}
	timeout := time.Duration(in.TimeoutSeconds) * time.Second
	if timeout <= 0 {
		timeout = execx.DefaultRunTimeout
	}
	res, err := d.Runs.Start(d.Runner, execx.Request{
		Command: in.Command,
		Cwd:     in.Cwd,
		Env:     in.Env,
		Timeout: timeout,
	})
	if err != nil {
		d.writeAudit(audit.Record{Tool: "run_start", Command: in.Command, Cwd: in.Cwd, Result: "failed", Approval: approvalMode(tokenID), TokenID: tokenID})
		return failure(err)
	}
	d.writeAudit(audit.Record{Tool: "run_start", Command: in.Command, Cwd: in.Cwd, Result: "started", Approval: approvalMode(tokenID), TokenID: tokenID})
	return success(fmt.Sprintf("[started handle=%s pid=%d pgid=%d]", res.Handle, res.PID, res.PGID), res)
}

type RunOutputInput struct {
	Handle string `json:"handle" jsonschema:"handle returned by run_start"`
	Offset int64  `json:"offset,omitempty" jsonschema:"byte offset to read from (use next_offset)"`
	WaitMS int    `json:"wait_ms,omitempty" jsonschema:"wait up to this many milliseconds for new output (max 30000)"`
}

func (d *Deps) runOutput(ctx context.Context, req *mcp.CallToolRequest, in RunOutputInput) *mcp.CallToolResult {
	if err := d.guard(); err != nil {
		return failure(err)
	}
	wait := time.Duration(in.WaitMS) * time.Millisecond
	if wait < 0 {
		wait = 0
	}
	if wait > 30*time.Second {
		wait = 30 * time.Second
	}
	res, err := d.Runs.Output(in.Handle, in.Offset, wait)
	if err != nil {
		return failure(err)
	}
	header := fmt.Sprintf("[status=%s next_offset=%d total_bytes=%d exit_code=%d]", res.Status, res.NextOffset, res.TotalBytes, res.ExitCode)
	text := header
	if res.Output != "" {
		text += "\n" + res.Output
	}
	return success(text, res)
}

type RunCancelInput struct {
	Handle string `json:"handle" jsonschema:"handle returned by run_start"`
	Offset int64  `json:"offset,omitempty" jsonschema:"byte offset to read from"`
}

func (d *Deps) runCancel(ctx context.Context, req *mcp.CallToolRequest, in RunCancelInput) *mcp.CallToolResult {
	if err := d.guard(); err != nil {
		return failure(err)
	}
	res, err := d.Runs.Cancel(in.Handle, in.Offset)
	if err != nil {
		return failure(err)
	}
	return success(fmt.Sprintf("[status=%s exit_code=%d signal=%d]", res.Status, res.ExitCode, res.Signal), res)
}

// ---------------------------------------------------------------- state

type StateResetInput struct{}

func (d *Deps) stateReset(ctx context.Context, req *mcp.CallToolRequest, in StateResetInput) *mcp.CallToolResult {
	if err := d.guard(); err != nil {
		return failure(err)
	}
	st := state.NewState(d.Root.Path())
	if err := d.Store.Save(st); err != nil {
		return failure(&safefs.Error{Code: "state_error", Message: err.Error()})
	}
	return success(fmt.Sprintf("[state reset cwd=%s]", st.Cwd), map[string]any{"cwd": st.Cwd, "env_count": 0})
}
