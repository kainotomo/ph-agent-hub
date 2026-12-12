//go:build e2e

// Package e2e exercises the built helper over real stdio and real SSH.
package e2e

import (
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/kainotomo/ph-agent-hub/remote/internal/approval"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

type factory func(t *testing.T) (*mcp.ClientSession, func())

func TestStdioMusts(t *testing.T) {
	bin := os.Getenv("PHUB_REMOTE_BIN")
	if bin == "" {
		t.Skip("PHUB_REMOTE_BIN is not set")
	}
	root := t.TempDir()
	stateDir := t.TempDir()
	t.Setenv("XDG_STATE_HOME", stateDir)
	if err := os.WriteFile(filepath.Join(filepath.Dir(root), "outside-e2e.txt"), []byte("OUTSIDE-SECRET"), 0o600); err != nil {
		t.Fatal(err)
	}
	runMusts(t, stdioFactory(bin, root, stateDir, "stdio"))
}

func TestSSHMusts(t *testing.T) {
	target := os.Getenv("PHUB_E2E_SSH_TARGET")
	if target == "" {
		t.Skip("PHUB_E2E_SSH_TARGET is not set")
	}
	root := os.Getenv("PHUB_E2E_ROOT")
	if root == "" {
		root = "/home/dev/workspace"
	}
	runMusts(t, sshFactory(t, target, root, "ssh"))
}

func stdioFactory(bin, root, stateDir, key string) factory {
	return func(t *testing.T) (*mcp.ClientSession, func()) {
		cmd := exec.Command(bin,
			"mcp",
			"--root", root,
			"--connection-id", "e2e-"+key,
			"--state-key", "e2e",
			"--state-dir", stateDir,
			"--hub-protocol", "phub-remote/3",
		)
		cmd.Stderr = os.Stderr
		return connect(t, &mcp.CommandTransport{Command: cmd})
	}
}

func sshFactory(t *testing.T, target, root, key string) factory {
	t.Helper()
	keyPath := os.Getenv("PHUB_E2E_SSH_KEY")
	if keyPath == "" {
		t.Fatal("PHUB_E2E_SSH_KEY is not set")
	}
	knownHosts := os.Getenv("PHUB_E2E_KNOWN_HOSTS")
	if knownHosts == "" {
		t.Fatal("PHUB_E2E_KNOWN_HOSTS is not set")
	}
	port := os.Getenv("PHUB_E2E_SSH_PORT")
	if port == "" {
		port = "22"
	}
	// Prepare a root and an outside file with a plain (non-helper) SSH call.
	setup := fmt.Sprintf("mkdir -p %q && echo OUTSIDE-SECRET > %q", root, filepath.Join(filepath.Dir(root), "outside-e2e.txt"))
	if out, err := sshRun(target, port, keyPath, knownHosts, setup); err != nil {
		t.Fatalf("ssh setup failed: %v\n%s", err, out)
	}
	remote := fmt.Sprintf(`PATH="$HOME/.local/bin:$PATH" exec phub-remote mcp --root %q --connection-id e2e-%s --state-key e2e --hub-protocol phub-remote/3`, root, key)
	args := sshArgs(target, port, keyPath, knownHosts, remote)
	return func(t *testing.T) (*mcp.ClientSession, func()) {
		cmd := exec.Command("ssh", args...)
		cmd.Stderr = os.Stderr
		return connect(t, &mcp.CommandTransport{Command: cmd})
	}
}

func sshArgs(target, port, key, knownHosts, remote string) []string {
	return []string{
		"-T", "-i", key, "-p", port,
		"-o", "IdentitiesOnly=yes",
		"-o", "IdentityAgent=none",
		"-o", "BatchMode=yes",
		"-o", "StrictHostKeyChecking=yes",
		"-o", "UserKnownHostsFile=" + knownHosts,
		"-o", "GlobalKnownHostsFile=/dev/null",
		"-o", "CheckHostIP=no",
		"-o", "PreferredAuthentications=publickey",
		"-o", "PasswordAuthentication=no",
		"-o", "KbdInteractiveAuthentication=no",
		"-o", "ClearAllForwardings=yes",
		"-o", "ForwardAgent=no",
		"-o", "ForwardX11=no",
		"-o", "RequestTTY=no",
		"-o", "ControlMaster=no",
		"-o", "ControlPath=none",
		"-o", "LogLevel=ERROR",
		target,
		remote,
	}
}

func sshRun(target, port, key, knownHosts, command string) (string, error) {
	args := sshArgs(target, port, key, knownHosts, command)
	out, err := exec.Command("ssh", args...).CombinedOutput()
	return string(out), err
}

func connect(t *testing.T, transport mcp.Transport) (*mcp.ClientSession, func()) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	client := mcp.NewClient(&mcp.Implementation{Name: "phub-e2e", Version: "0.1"}, nil)
	cs, err := client.Connect(ctx, transport, nil)
	if err != nil {
		t.Fatalf("connect: %v", err)
	}
	return cs, func() { _ = cs.Close() }
}

func call(t *testing.T, cs *mcp.ClientSession, name string, args map[string]any) *mcp.CallToolResult {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	res, err := cs.CallTool(ctx, &mcp.CallToolParams{Name: name, Arguments: args})
	if err != nil {
		t.Fatalf("CallTool(%s): %v", name, err)
	}
	return res
}

func text(t *testing.T, res *mcp.CallToolResult) string {
	t.Helper()
	if len(res.Content) == 0 {
		return ""
	}
	tc, ok := res.Content[0].(*mcp.TextContent)
	if !ok {
		t.Fatalf("content type %T", res.Content[0])
	}
	return tc.Text
}

func structured(t *testing.T, res *mcp.CallToolResult) map[string]any {
	t.Helper()
	m, ok := res.StructuredContent.(map[string]any)
	if !ok {
		t.Fatalf("structured content type %T", res.StructuredContent)
	}
	return m
}

func number(v any) int {
	switch n := v.(type) {
	case float64:
		return int(n)
	case json.Number:
		i, _ := n.Int64()
		return int(i)
	case int:
		return n
	case int64:
		return int(n)
	case string:
		i, _ := strconv.Atoi(n)
		return i
	}
	return 0
}

func mustOK(t *testing.T, res *mcp.CallToolResult, what string) string {
	t.Helper()
	if res.IsError {
		t.Fatalf("%s failed: %s", what, text(t, res))
	}
	return text(t, res)
}

func runMusts(t *testing.T, f factory) {
	t.Helper()
	cs, closeFn := f(t)
	defer closeFn()

	init := cs.InitializeResult()
	if init == nil || init.ServerInfo.Name != "phub-remote" {
		t.Fatalf("initialize = %+v", init)
	}
	if _, ok := init.Capabilities.Extensions["phub-remote/3"]; !ok {
		t.Fatalf("missing phub-remote/3 capability: %+v", init.Capabilities)
	}

	// Must 1: exec + file + search + git.
	out := mustOK(t, call(t, cs, "exec", map[string]any{"command": "pwd"}), "exec pwd")
	if !strings.Contains(out, "exit_code=0") {
		t.Fatalf("exec header: %q", out)
	}
	mustOK(t, call(t, cs, "write_file", map[string]any{"path": "e2e.txt", "content": "hello e2e\n"}), "write_file")
	read := mustOK(t, call(t, cs, "read_file", map[string]any{"path": "e2e.txt"}), "read_file")
	if !strings.Contains(read, "hello e2e") {
		t.Fatalf("read_file = %q", read)
	}
	mustOK(t, call(t, cs, "exec", map[string]any{"command": "mkdir -p sub && printf 'needle\\n' > sub/search.txt"}), "exec setup")
	search := mustOK(t, call(t, cs, "search", map[string]any{"pattern": "needle", "path": "."}), "search")
	if !strings.Contains(search, "sub/search.txt") {
		t.Fatalf("search = %q", search)
	}
	if _, err := exec.LookPath("git"); err == nil {
		mustOK(t, call(t, cs, "exec", map[string]any{"command": "git init -q ."}), "git init")
		mustOK(t, call(t, cs, "git_status", map[string]any{}), "git_status")
		mustOK(t, call(t, cs, "git_diff", map[string]any{}), "git_diff")
	}

	// Must 2: remote-side confinement.
	for _, tc := range []struct {
		name string
		call *mcp.CallToolResult
		code string
	}{
		{"relative escape", call(t, cs, "read_file", map[string]any{"path": "../outside-e2e.txt"}), "path_traversal"},
		{"absolute escape", call(t, cs, "read_file", map[string]any{"path": "/etc/passwd"}), "absolute_path_not_allowed"},
		{"write escape", call(t, cs, "write_file", map[string]any{"path": "../outside-write.txt", "content": "x"}), "path_traversal"},
	} {
		if !tc.call.IsError || !strings.Contains(text(t, tc.call), tc.code) {
			t.Fatalf("%s: isError=%v text=%q want %s", tc.name, tc.call.IsError, text(t, tc.call), tc.code)
		}
	}
	mustOK(t, call(t, cs, "exec", map[string]any{"command": "ln -sf ../outside-e2e.txt link"}), "symlink setup")
	link := call(t, cs, "read_file", map[string]any{"path": "link"})
	if !link.IsError || !strings.Contains(text(t, link), "symlink_not_allowed") {
		t.Fatalf("symlink read: isError=%v text=%q", link.IsError, text(t, link))
	}
	denied := call(t, cs, "exec", map[string]any{"command": "cat ../outside-e2e.txt"})
	if !denied.IsError && strings.Contains(text(t, denied), "OUTSIDE-SECRET") {
		t.Fatalf("landlock did not deny exec outside the root: %q", text(t, denied))
	}
	if denied.IsError && strings.Contains(text(t, denied), "OUTSIDE-SECRET") {
		t.Fatalf("landlock leaked outside data in the error: %q", text(t, denied))
	}

	// Must 3: no pty, exit code, cancellation, handles.
	tty := call(t, cs, "exec", map[string]any{"command": "tty"})
	if tty.IsError && strings.Contains(strings.ToLower(text(t, tty)), "not a tty") {
		// expected
	} else if !strings.Contains(strings.ToLower(text(t, tty)), "not a tty") {
		t.Fatalf("tty output = %q", text(t, tty))
	}
	exit := call(t, cs, "exec", map[string]any{"command": "exit 7"})
	if !strings.Contains(text(t, exit), "exit_code=7") {
		t.Fatalf("exit code not returned: %q", text(t, exit))
	}
	started := call(t, cs, "run_start", map[string]any{"command": "sleep 300"})
	if started.IsError {
		t.Fatalf("run_start: %s", text(t, started))
	}
	st := structured(t, started)
	handle, _ := st["handle"].(string)
	pid := number(st["pid"])
	if handle == "" || pid == 0 {
		t.Fatalf("run_start structured = %v", st)
	}
	cancelled := call(t, cs, "run_cancel", map[string]any{"handle": handle})
	if !strings.Contains(text(t, cancelled), "status=cancelled") {
		t.Fatalf("run_cancel = %q", text(t, cancelled))
	}
	gone := call(t, cs, "exec", map[string]any{"command": fmt.Sprintf("kill -0 %d 2>/dev/null && echo alive || echo gone", int(pid))})
	if !strings.Contains(text(t, gone), "gone") {
		t.Fatalf("cancelled pid still alive: %q", text(t, gone))
	}

	// Must 4: persistent cwd + env across a reconnect.
	mustOK(t, call(t, cs, "exec", map[string]any{"command": "cd sub && export E2E_VAR=hello"}), "state set")
	closeFn()
	cs, closeFn = f(t)
	defer closeFn()
	persisted := mustOK(t, call(t, cs, "exec", map[string]any{"command": "pwd; echo VAR=$E2E_VAR"}), "state read")
	if !strings.Contains(persisted, "sub") || !strings.Contains(persisted, "VAR=hello") {
		t.Fatalf("state not persisted: %q", persisted)
	}
	mustOK(t, call(t, cs, "state_reset", map[string]any{}), "state_reset")
	reset := mustOK(t, call(t, cs, "exec", map[string]any{"command": "pwd; echo VAR=$E2E_VAR"}), "state reset read")
	if strings.Contains(reset, "VAR=hello") {
		t.Fatalf("state_reset did not clear env: %q", reset)
	}
}

func TestLongRunning(t *testing.T) {
	if os.Getenv("PHUB_E2E_LONG") != "1" {
		t.Skip("set PHUB_E2E_LONG=1 to run the >180s handle proof")
	}
	bin := os.Getenv("PHUB_REMOTE_BIN")
	if bin == "" {
		t.Skip("PHUB_REMOTE_BIN is not set")
	}
	root := t.TempDir()
	stateDir := t.TempDir()
	cs, closeFn := stdioFactory(bin, root, stateDir, "long")(t)
	defer closeFn()
	started := call(t, cs, "run_start", map[string]any{"command": "sleep 181; echo done"})
	if started.IsError {
		t.Fatalf("run_start: %s", text(t, started))
	}
	handle := structured(t, started)["handle"].(string)
	deadline := time.Now().Add(200 * time.Second)
	start := time.Now()
	for time.Now().Before(deadline) {
		res := call(t, cs, "run_output", map[string]any{"handle": handle, "offset": 0, "wait_ms": 5000})
		if res.IsError {
			t.Fatalf("run_output: %s", text(t, res))
		}
		if strings.Contains(text(t, res), "status=exited") {
			if time.Since(start) < 180*time.Second {
				t.Fatalf("finished too early: %s", text(t, res))
			}
			if !strings.Contains(text(t, res), "done") {
				t.Fatalf("missing output: %s", text(t, res))
			}
			return
		}
	}
	t.Fatal("long run did not finish")
}

func TestProtocolRefused(t *testing.T) {
	bin := os.Getenv("PHUB_REMOTE_BIN")
	if bin == "" {
		t.Skip("PHUB_REMOTE_BIN is not set")
	}
	root := t.TempDir()
	stateDir := t.TempDir()
	cmd := exec.Command(bin, "mcp", "--root", root, "--connection-id", "proto", "--state-key", "e2e", "--state-dir", stateDir, "--hub-protocol", "phub-remote/4")
	cmd.Stdin = strings.NewReader(`{"jsonrpc":"2.0","id":9,"method":"initialize","params":{}}` + "\n")
	out, err := cmd.CombinedOutput()
	if err == nil {
		t.Fatal("expected a non-zero exit")
	}
	exit, _ := err.(*exec.ExitError)
	if exit != nil && exit.ExitCode() != 3 {
		t.Fatalf("exit = %d, want 3", exit.ExitCode())
	}
	if !strings.Contains(string(out), "unsupported_hub_protocol") || !strings.Contains(string(out), "-32010") {
		t.Fatalf("output = %s", out)
	}
}

// TestApprovalStdio proves the destructive-command gate over stdio: the
// command is refused without a token, executes with a correctly bound
// single-use token, and the same token is then rejected as a replay.
func TestApprovalStdio(t *testing.T) {
	bin := os.Getenv("PHUB_REMOTE_BIN")
	if bin == "" {
		t.Skip("PHUB_REMOTE_BIN is not set")
	}
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	root := t.TempDir()
	stateDir := t.TempDir()
	t.Setenv("XDG_STATE_HOME", stateDir)
	victim := filepath.Join(root, "victim.txt")
	if err := os.WriteFile(victim, []byte("delete me"), 0o600); err != nil {
		t.Fatal(err)
	}

	cmd := exec.Command(bin,
		"mcp",
		"--root", root,
		"--connection-id", "e2e-approval",
		"--run-id", "e2e-approval",
		"--approval-pubkey", base64.StdEncoding.EncodeToString(pub),
		"--state-key", "e2e",
		"--state-dir", stateDir,
		"--hub-protocol", "phub-remote/3",
	)
	cmd.Stderr = os.Stderr
	cs, closeFn := connect(t, &mcp.CommandTransport{Command: cmd})
	defer closeFn()

	command := "rm -f victim.txt"
	refused := call(t, cs, "exec", map[string]any{"command": command})
	if !refused.IsError || !strings.Contains(text(t, refused), "approval_required") {
		t.Fatalf("destructive command without token: isError=%v text=%q", refused.IsError, text(t, refused))
	}
	if _, err := os.Stat(victim); err != nil {
		t.Fatalf("command executed before approval: %v", err)
	}

	hash := approval.HashCommand(approval.Command{Tool: "exec", Command: command})
	payload := map[string]any{
		"v":             1,
		"token_id":      "e2e-token",
		"run_id":        "e2e-approval",
		"connection_id": "e2e-approval",
		"tool":          "exec",
		"command_hash":  hash,
		"exp":           time.Now().Add(time.Minute).Unix(),
	}
	raw, err := json.Marshal(payload)
	if err != nil {
		t.Fatal(err)
	}
	payloadB64 := base64.RawURLEncoding.EncodeToString(raw)
	signature := ed25519.Sign(priv, []byte(payloadB64))
	token := approval.TokenPrefix + "." + payloadB64 + "." + base64.RawURLEncoding.EncodeToString(signature)

	executed := call(t, cs, "exec", map[string]any{"command": command, "approval_token": token})
	if executed.IsError {
		t.Fatalf("approved command failed: %s", text(t, executed))
	}
	if _, err := os.Stat(victim); !os.IsNotExist(err) {
		t.Fatalf("approved command did not delete the file: %v", err)
	}

	replayed := call(t, cs, "exec", map[string]any{"command": command, "approval_token": token})
	if !replayed.IsError || !strings.Contains(text(t, replayed), "approval_token_replayed") {
		t.Fatalf("replay: isError=%v text=%q", replayed.IsError, text(t, replayed))
	}
}

// TestReviewStdio proves the reviewed file-change flow over stdio: a create is
// allowed in destructive mode, an overwrite returns a plan instead of writing,
// the plan applies exactly once with a bound token, a replay is refused, and a
// plan whose pre-image changed is refused as stale.
func TestReviewStdio(t *testing.T) {
	bin := os.Getenv("PHUB_REMOTE_BIN")
	if bin == "" {
		t.Skip("PHUB_REMOTE_BIN is not set")
	}
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	root := t.TempDir()
	stateDir := t.TempDir()
	t.Setenv("XDG_STATE_HOME", stateDir)

	cmd := exec.Command(bin,
		"mcp",
		"--root", root,
		"--connection-id", "e2e-review",
		"--run-id", "e2e-review",
		"--review-mode", "destructive",
		"--approval-pubkey", base64.StdEncoding.EncodeToString(pub),
		"--state-key", "e2e",
		"--state-dir", stateDir,
		"--hub-protocol", "phub-remote/3",
	)
	cmd.Stderr = os.Stderr
	cs, closeFn := connect(t, &mcp.CommandTransport{Command: cmd})
	defer closeFn()

	mustOK(t, call(t, cs, "write_file", map[string]any{"path": "a.txt", "content": "one\n"}), "create")
	read := mustOK(t, call(t, cs, "read_file", map[string]any{"path": "a.txt"}), "read")
	sha := headerField(t, read, "sha256")

	paused := call(t, cs, "write_file", map[string]any{
		"path": "a.txt", "content": "two\n", "expected_sha256": sha,
	})
	if !paused.IsError || !strings.Contains(text(t, paused), "approval_required") {
		t.Fatalf("overwrite without approval: isError=%v text=%q", paused.IsError, text(t, paused))
	}
	afterReview := mustOK(t, call(t, cs, "read_file", map[string]any{"path": "a.txt"}), "read after review")
	if !strings.Contains(afterReview, "one") {
		t.Fatalf("reviewed write happened before approval: %q", afterReview)
	}

	payload := structured(t, paused)
	errObj, _ := payload["error"].(map[string]any)
	data, _ := errObj["data"].(map[string]any)
	planID, _ := data["plan_id"].(string)
	planSHA, _ := data["plan_sha256"].(string)
	if planID == "" || planSHA == "" {
		t.Fatalf("review data = %#v", data)
	}
	applyToken := mintApplyToken(t, priv, planID, planSHA, sha)

	applied := call(t, cs, "apply_plan", map[string]any{
		"plan_id": planID, "plan_sha256": planSHA,
		"expected_sha256": sha, "approval_token": applyToken,
	})
	if applied.IsError {
		t.Fatalf("apply_plan: %s", text(t, applied))
	}
	updated := mustOK(t, call(t, cs, "read_file", map[string]any{"path": "a.txt"}), "read after apply")
	if !strings.Contains(updated, "two") {
		t.Fatalf("approved write missing: %q", updated)
	}

	replayed := call(t, cs, "apply_plan", map[string]any{
		"plan_id": planID, "plan_sha256": planSHA,
		"expected_sha256": sha, "approval_token": applyToken,
	})
	if !replayed.IsError || !strings.Contains(text(t, replayed), "approval_token_replayed") {
		t.Fatalf("replay: isError=%v text=%q", replayed.IsError, text(t, replayed))
	}

	// A plan whose pre-image changed must not overwrite the new content.
	sha2 := headerField(t, updated, "sha256")
	stalePlan := call(t, cs, "write_file", map[string]any{
		"path": "a.txt", "content": "three\n", "expected_sha256": sha2,
	})
	if !stalePlan.IsError || !strings.Contains(text(t, stalePlan), "approval_required") {
		t.Fatalf("second review: %q", text(t, stalePlan))
	}
	payload = structured(t, stalePlan)
	errObj, _ = payload["error"].(map[string]any)
	data, _ = errObj["data"].(map[string]any)
	mustOK(t, call(t, cs, "exec", map[string]any{"command": "printf 'other\\n' > a.txt"}), "external change")
	staleToken := mintApplyToken(t, priv,
		data["plan_id"].(string), data["plan_sha256"].(string), sha2)
	stale := call(t, cs, "apply_plan", map[string]any{
		"plan_id": data["plan_id"], "plan_sha256": data["plan_sha256"],
		"expected_sha256": sha2, "approval_token": staleToken,
	})
	if !stale.IsError || !strings.Contains(text(t, stale), "stale_patch") {
		t.Fatalf("stale apply: isError=%v text=%q", stale.IsError, text(t, stale))
	}
	final := mustOK(t, call(t, cs, "read_file", map[string]any{"path": "a.txt"}), "read after stale")
	if !strings.Contains(final, "other") {
		t.Fatalf("stale apply changed the file: %q", final)
	}
}

func headerField(t *testing.T, text, key string) string {
	t.Helper()
	for _, field := range strings.Fields(text) {
		if strings.HasPrefix(field, key+"=") {
			return strings.TrimPrefix(field, key+"=")
		}
	}
	t.Fatalf("no %s in header: %q", key, text)
	return ""
}

func mintApplyToken(t *testing.T, priv ed25519.PrivateKey, planID, planSHA, expected string) string {
	t.Helper()
	payload := map[string]any{
		"v":             1,
		"token_id":      fmt.Sprintf("e2e-apply-%d", time.Now().UnixNano()),
		"run_id":        "e2e-review",
		"connection_id": "e2e-review",
		"tool":          "apply_plan",
		"command_hash":  approval.HashApplyPlan(planID, planSHA, expected),
		"exp":           time.Now().Add(time.Minute).Unix(),
	}
	raw, err := json.Marshal(payload)
	if err != nil {
		t.Fatal(err)
	}
	payloadB64 := base64.RawURLEncoding.EncodeToString(raw)
	signature := ed25519.Sign(priv, []byte(payloadB64))
	return approval.TokenPrefix + "." + payloadB64 + "." + base64.RawURLEncoding.EncodeToString(signature)
}
