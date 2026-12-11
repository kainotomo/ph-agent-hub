//go:build linux

// Package execx runs one command per process group with rlimits, combined
// output capture, progress hooks, and state capture (cwd + exported env).
package execx

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/kainotomo/ph-agent-hub/remote/internal/safefs"
	"github.com/kainotomo/ph-agent-hub/remote/internal/state"
	"golang.org/x/sys/unix"
)

const (
	DefaultExecTimeout = 60 * time.Second
	MaxExecTimeout     = 600 * time.Second
	DefaultRunTimeout  = 3600 * time.Second
	DefaultOutputCap   = 4 * 1024 * 1024
	MaxCommandBytes    = 64 * 1024
	MaxStateDumpBytes  = 256 * 1024
)

// Limits are best-effort RLIMITs applied by the wrapper shell.
type Limits struct {
	CPUSeconds       int
	FileSizeBytes    int64
	OpenFiles        int
	Processes        int
	AddressSpaceByte int64
}

// DefaultLimits is deliberately generous enough for normal builds.
func DefaultLimits() Limits {
	return Limits{
		CPUSeconds:       900,
		FileSizeBytes:    1 << 30,
		OpenFiles:        1024,
		Processes:        512,
		AddressSpaceByte: 2 << 30,
	}
}

// Request is one shell command.
type Request struct {
	Command string
	Cwd     string // relative to the root, or absolute inside it; empty = state cwd
	Env     map[string]string
	Timeout time.Duration
}

// Result is one completed command.
type Result struct {
	Output      string `json:"output"`
	ExitCode    int    `json:"exit_code"`
	Signal      int    `json:"signal,omitempty"`
	TimedOut    bool   `json:"timed_out,omitempty"`
	Cancelled   bool   `json:"cancelled,omitempty"`
	DurationMS  int64  `json:"duration_ms"`
	Cwd         string `json:"cwd"`
	Truncated   bool   `json:"truncated,omitempty"`
	OutputBytes int64  `json:"output_bytes"`
}

// Progress is a cheap snapshot used for notifications/progress.
type Progress struct {
	Bytes int64
	Tail  string
}

// Runner owns the root, state store, and execution limits.
type Runner struct {
	Root     *safefs.Root
	Store    *state.Store
	StateTmp string
	Limits   Limits
	Logger   *slog.Logger
}

// Output is a bounded, offset-addressable byte buffer.
type Output struct {
	mu     sync.Mutex
	data   []byte
	start  int64
	total  int64
	max    int
	notify chan struct{}
}

// NewOutput returns a buffer capped at max bytes.
func NewOutput(max int) *Output {
	if max <= 0 {
		max = DefaultOutputCap
	}
	return &Output{max: max, notify: make(chan struct{}, 1)}
}

func (o *Output) Write(p []byte) (int, error) {
	o.mu.Lock()
	defer o.mu.Unlock()
	o.total += int64(len(p))
	o.data = append(o.data, p...)
	if len(o.data) > o.max {
		drop := len(o.data) - o.max
		o.data = append([]byte(nil), o.data[drop:]...)
		o.start += int64(drop)
	}
	select {
	case o.notify <- struct{}{}:
	default:
	}
	return len(p), nil
}

// ReadFrom returns bytes at or after offset. dropped reports that the
// requested offset was already evicted.
func (o *Output) ReadFrom(offset int64) (data []byte, next int64, dropped bool, total int64) {
	o.mu.Lock()
	defer o.mu.Unlock()
	if offset < o.start {
		offset = o.start
		dropped = true
	}
	if offset > o.total {
		offset = o.total
	}
	idx := int(offset - o.start)
	return append([]byte(nil), o.data[idx:]...), o.total, dropped, o.total
}

// String returns the retained output with a truncation marker.
func (o *Output) String() (string, bool) {
	o.mu.Lock()
	defer o.mu.Unlock()
	s := string(o.data)
	if o.start > 0 {
		s = fmt.Sprintf("\u2026[%d bytes truncated]\u2026\n", o.start) + s
	}
	return s, o.start > 0
}

// Tail returns the last n bytes.
func (o *Output) Tail(n int) string {
	o.mu.Lock()
	defer o.mu.Unlock()
	if n <= 0 || n > len(o.data) {
		n = len(o.data)
	}
	return string(o.data[len(o.data)-n:])
}

// Len is the total number of bytes ever written.
func (o *Output) Len() int64 {
	o.mu.Lock()
	defer o.mu.Unlock()
	return o.total
}

// Notify returns a channel signalled on write/finish.
func (o *Output) Notify() <-chan struct{} { return o.notify }

// Process is one running command.
type Process struct {
	cmd        *exec.Cmd
	out        *Output
	statePath  string
	started    time.Time
	pid        int
	pgid       int
	startState *state.State
	runner     *Runner
	waitCh     chan error
	mu         sync.Mutex
	result     *Result
	killOnce   sync.Once
}

// Start launches the wrapper shell.
func (r *Runner) Start(ctx context.Context, req Request) (*Process, error) {
	if strings.TrimSpace(req.Command) == "" {
		return nil, &safefs.Error{Code: "invalid_command", Message: "command is empty"}
	}
	if len(req.Command) > MaxCommandBytes {
		return nil, &safefs.Error{Code: "invalid_command", Message: "command is too long"}
	}
	if strings.ContainsRune(req.Command, 0) {
		return nil, &safefs.Error{Code: "invalid_command", Message: "command contains NUL"}
	}
	st := r.Store.Load()
	if st.Cwd == "" || !state.Within(r.Root.Path(), st.Cwd) {
		st.Cwd = r.Root.Path()
	}
	cwd, err := r.resolveCwd(st, req.Cwd)
	if err != nil {
		return nil, err
	}
	st.Cwd = cwd

	env, err := r.buildEnv(st, req.Env, req.Command)
	if err != nil {
		return nil, err
	}

	stateFile, err := os.CreateTemp(r.StateTmp, "run-state-*.dump")
	if err != nil {
		return nil, &safefs.Error{Code: "state_error", Message: "cannot create state dump: " + err.Error()}
	}
	statePath := stateFile.Name()
	if err := stateFile.Chmod(0o600); err != nil {
		stateFile.Close()
		_ = os.Remove(statePath)
		return nil, &safefs.Error{Code: "state_error", Message: "cannot secure state dump"}
	}

	cmd := exec.Command("/bin/sh", "-c", wrapperScript(r.Limits))
	cmd.Dir = r.Root.Path()
	cmd.Env = envSlice(env)
	out := NewOutput(DefaultOutputCap)
	cmd.Stdout = out
	cmd.Stderr = out
	cmd.ExtraFiles = []*os.File{stateFile}
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true, Pdeathsig: syscall.SIGKILL}
	cmd.WaitDelay = 2 * time.Second

	if err := cmd.Start(); err != nil {
		stateFile.Close()
		_ = os.Remove(statePath)
		return nil, &safefs.Error{Code: "process_start_failed", Message: "cannot start shell: " + err.Error()}
	}
	_ = stateFile.Close()

	p := &Process{
		cmd:        cmd,
		out:        out,
		statePath:  statePath,
		started:    time.Now(),
		pid:        cmd.Process.Pid,
		pgid:       cmd.Process.Pid,
		startState: st,
		runner:     r,
		waitCh:     make(chan error, 1),
	}
	go func() { p.waitCh <- cmd.Wait() }()
	if r.Logger != nil {
		r.Logger.Info("command started", "pid", p.pid, "cwd", cwd)
	}
	return p, nil
}

func (r *Runner) resolveCwd(st *state.State, cwd string) (string, error) {
	switch {
	case cwd == "":
		if state.Within(r.Root.Path(), st.Cwd) {
			return st.Cwd, nil
		}
		return r.Root.Path(), nil
	case filepath.IsAbs(cwd):
		if !state.Within(r.Root.Path(), cwd) {
			return "", &safefs.Error{Code: "path_traversal", Message: "cwd escapes the workspace root: " + cwd}
		}
		rel, err := filepath.Rel(r.Root.Path(), filepath.Clean(cwd))
		if err != nil {
			return "", &safefs.Error{Code: "path_traversal", Message: "invalid cwd"}
		}
		return r.Root.Abs(rel)
	default:
		return r.Root.Abs(cwd)
	}
}

func (r *Runner) buildEnv(st *state.State, extra map[string]string, command string) (map[string]string, error) {
	home := os.Getenv("HOME")
	if home == "" {
		return nil, &safefs.Error{Code: "home_unavailable", Message: "HOME is not set"}
	}
	base := map[string]string{
		"PATH":                home + "/.local/bin:/usr/local/bin:/usr/bin:/bin",
		"HOME":                home,
		"USER":                os.Getenv("USER"),
		"LOGNAME":             os.Getenv("LOGNAME"),
		"SHELL":               "/bin/sh",
		"LANG":                "C.UTF-8",
		"LC_ALL":              "C.UTF-8",
		"TERM":                "dumb",
		"TMPDIR":              r.StateTmp,
		"PAGER":               "cat",
		"GIT_PAGER":           "cat",
		"GIT_TERMINAL_PROMPT": "0",
		"NO_COLOR":            "1",
	}
	env := state.MergeEnv(base, st.Env)
	env = state.MergeEnv(env, extra)
	env = state.MergeEnv(env, map[string]string{
		"PHUB_COMMAND": command,
		"PHUB_CWD":     st.Cwd,
	})
	for k, v := range env {
		if strings.ContainsRune(k, 0) || strings.ContainsRune(v, 0) {
			return nil, &safefs.Error{Code: "invalid_env", Message: "environment contains NUL"}
		}
	}
	return env, nil
}

func wrapperScript(l Limits) string {
	var b strings.Builder
	b.WriteString("set +e\n")
	if l.CPUSeconds > 0 {
		fmt.Fprintf(&b, "ulimit -t %d 2>/dev/null\n", l.CPUSeconds)
	}
	if l.FileSizeBytes > 0 {
		fmt.Fprintf(&b, "ulimit -f %d 2>/dev/null\n", l.FileSizeBytes/512)
	}
	if l.OpenFiles > 0 {
		fmt.Fprintf(&b, "ulimit -n %d 2>/dev/null\n", l.OpenFiles)
	}
	if l.Processes > 0 {
		fmt.Fprintf(&b, "ulimit -u %d 2>/dev/null\n", l.Processes)
	}
	if l.AddressSpaceByte > 0 {
		fmt.Fprintf(&b, "ulimit -v %d 2>/dev/null\n", l.AddressSpaceByte/1024)
	}
	b.WriteString(`cd -- "$PHUB_CWD" || exit 125
phub_dump() {
  phub_status=$?
  { printf '%s\0' "$PWD"; env -0; } >&3 2>/dev/null
  exit $phub_status
}
trap 'phub_dump' EXIT
eval "$PHUB_COMMAND"
`)
	return b.String()
}

func envSlice(env map[string]string) []string {
	keys := make([]string, 0, len(env))
	for k := range env {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	out := make([]string, 0, len(keys))
	for _, k := range keys {
		out = append(out, k+"="+env[k])
	}
	return out
}

// PID is the shell/process-group leader.
func (p *Process) PID() int { return p.pid }

// PGID is the process group id (equal to PID with Setpgid).
func (p *Process) PGID() int { return p.pgid }

// Output exposes the combined output buffer.
func (p *Process) Output() *Output { return p.out }

// Started is when the process was launched.
func (p *Process) Started() time.Time { return p.started }

// Kill terminates the whole process group.
func (p *Process) Kill() {
	p.killOnce.Do(func() {
		if p.pid > 0 {
			_ = unix.Kill(-p.pgid, unix.SIGKILL)
		}
		if p.cmd.Process != nil {
			_ = p.cmd.Process.Kill()
		}
	})
}

// Wait waits for completion, a deadline, or cancellation. It is safe to call
// more than once; the first result is cached.
func (p *Process) Wait(ctx context.Context) (*Result, error) {
	p.mu.Lock()
	if p.result != nil {
		res := p.result
		p.mu.Unlock()
		return res, nil
	}
	p.mu.Unlock()

	var waitErr error
	cancelled, timedOut := false, false
	select {
	case waitErr = <-p.waitCh:
	case <-ctx.Done():
		cancelled = errors.Is(ctx.Err(), context.Canceled)
		timedOut = errors.Is(ctx.Err(), context.DeadlineExceeded)
		p.Kill()
		select {
		case waitErr = <-p.waitCh:
		case <-time.After(3 * time.Second):
			waitErr = errors.New("process group did not exit after kill")
		}
	}

	p.mu.Lock()
	defer p.mu.Unlock()
	if p.result != nil {
		return p.result, nil
	}
	res := p.buildResult(waitErr, cancelled, timedOut)
	p.result = res
	return res, nil
}

func (p *Process) buildResult(waitErr error, cancelled, timedOut bool) *Result {
	res := &Result{
		DurationMS: time.Since(p.started).Milliseconds(),
		Cancelled:  cancelled,
		TimedOut:   timedOut,
		Cwd:        p.startState.Cwd,
	}
	if p.cmd.ProcessState != nil {
		res.ExitCode = p.cmd.ProcessState.ExitCode()
		if ws, ok := p.cmd.ProcessState.Sys().(syscall.WaitStatus); ok && ws.Signaled() {
			res.Signal = int(ws.Signal())
		}
	} else {
		res.ExitCode = -1
	}
	text, truncated := p.out.String()
	res.Output = text
	res.Truncated = truncated
	res.OutputBytes = p.out.Len()

	if !cancelled && !timedOut {
		if st, ok := p.applyState(); ok {
			res.Cwd = st.Cwd
		}
	}
	_ = os.Remove(p.statePath)
	if p.runner != nil && p.runner.Logger != nil && waitErr != nil {
		p.runner.Logger.Debug("command finished with wait error", "pid", p.pid, "error", waitErr)
	}
	return res
}

func (p *Process) applyState() (*state.State, bool) {
	f, err := os.Open(p.statePath)
	if err != nil {
		return p.startState, false
	}
	defer f.Close()
	data, err := ioReadLimit(f, MaxStateDumpBytes)
	if err != nil || len(data) == 0 {
		return p.startState, false
	}
	cwd, rawEnv := parseDump(data)
	st := p.runner.Store.Load()
	if cwd != "" && state.Within(p.runner.Root.Path(), cwd) {
		st.Cwd = cwd
	} else {
		st.Cwd = p.startState.Cwd
	}
	if rawEnv != nil {
		st.Env = state.RedactEnv(rawEnv)
	}
	if err := p.runner.Store.Save(st); err != nil {
		if p.runner.Logger != nil {
			p.runner.Logger.Warn("could not save workspace state", "error", err)
		}
		return p.startState, false
	}
	return st, true
}

func parseDump(data []byte) (string, map[string]string) {
	fields := bytes.Split(data, []byte{0})
	if len(fields) == 0 {
		return "", nil
	}
	cwd := string(fields[0])
	env := make(map[string]string, len(fields)-1)
	for _, field := range fields[1:] {
		if len(field) == 0 {
			continue
		}
		i := bytes.IndexByte(field, '=')
		if i <= 0 {
			continue
		}
		env[string(field[:i])] = string(field[i+1:])
	}
	return cwd, env
}

func ioReadLimit(r *os.File, max int64) ([]byte, error) {
	data, err := io.ReadAll(io.LimitReader(r, max+1))
	if err != nil {
		return nil, err
	}
	if int64(len(data)) > max {
		return nil, errors.New("state dump too large")
	}
	return data, nil
}
