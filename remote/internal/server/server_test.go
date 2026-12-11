//go:build linux

package server

import (
	"context"
	"io"
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/kainotomo/ph-agent-hub/remote/internal/execx"
	"github.com/kainotomo/ph-agent-hub/remote/internal/runs"
	"github.com/kainotomo/ph-agent-hub/remote/internal/safefs"
	"github.com/kainotomo/ph-agent-hub/remote/internal/sandbox"
	"github.com/kainotomo/ph-agent-hub/remote/internal/state"
	"github.com/kainotomo/ph-agent-hub/remote/internal/tools"
	"github.com/kainotomo/ph-agent-hub/remote/internal/version"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

type harness struct {
	cs   *mcp.ClientSession
	root string
}

func newHarness(t *testing.T) *harness {
	t.Helper()
	rootDir := t.TempDir()
	root, err := safefs.Open(rootDir)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = root.Close() })
	stateDir := t.TempDir()
	stateTmp := filepath.Join(stateDir, "tmp", "test")
	if err := os.MkdirAll(stateTmp, 0o700); err != nil {
		t.Fatal(err)
	}
	store, err := state.NewStore(stateDir, "test", root.Path())
	if err != nil {
		t.Fatal(err)
	}
	logger := slog.New(slog.NewTextHandler(io.Discard, nil))
	runner := &execx.Runner{Root: root, Store: store, StateTmp: stateTmp, Limits: execx.DefaultLimits(), Logger: logger}
	registry := runs.New(logger, 8, time.Minute)
	deps := &tools.Deps{Root: root, Store: store, Runner: runner, Runs: registry, Logger: logger}
	srv := New(deps, sandbox.Info{ABI: 7, Available: true}, logger)

	serverTransport, clientTransport := mcp.NewInMemoryTransports()
	ctx := context.Background()
	ss, err := srv.Connect(ctx, serverTransport, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = ss.Close() })
	client := mcp.NewClient(&mcp.Implementation{Name: "test", Version: "0.1"}, nil)
	cs, err := client.Connect(ctx, clientTransport, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = cs.Close() })
	return &harness{cs: cs, root: root.Path()}
}

func (h *harness) call(t *testing.T, name string, args map[string]any) *mcp.CallToolResult {
	t.Helper()
	res, err := h.cs.CallTool(context.Background(), &mcp.CallToolParams{Name: name, Arguments: args})
	if err != nil {
		t.Fatalf("CallTool(%s): %v", name, err)
	}
	return res
}

func textOf(t *testing.T, res *mcp.CallToolResult) string {
	t.Helper()
	if len(res.Content) == 0 {
		return ""
	}
	tc, ok := res.Content[0].(*mcp.TextContent)
	if !ok {
		t.Fatalf("content is %T, not TextContent", res.Content[0])
	}
	return tc.Text
}

func TestMCPHandshakeAndTools(t *testing.T) {
	h := newHarness(t)
	init := h.cs.InitializeResult()
	if init == nil || init.ServerInfo.Name != version.Name {
		t.Fatalf("serverInfo = %+v", init)
	}
	if init.Capabilities == nil || init.Capabilities.Extensions == nil {
		t.Fatalf("missing capabilities extensions: %+v", init.Capabilities)
	}
	if _, ok := init.Capabilities.Extensions[version.Protocol]; !ok {
		t.Fatalf("missing %s capability: %+v", version.Protocol, init.Capabilities.Extensions)
	}
	list, err := h.cs.ListTools(context.Background(), nil)
	if err != nil {
		t.Fatal(err)
	}
	names := map[string]bool{}
	for _, tool := range list.Tools {
		names[tool.Name] = true
	}
	for _, want := range []string{"exec", "read_file", "write_file", "search", "git_status", "git_diff", "run_start", "run_output", "run_cancel", "state_reset"} {
		if !names[want] {
			t.Fatalf("missing tool %q in %v", want, names)
		}
	}

	res := h.call(t, "exec", map[string]any{"command": "pwd"})
	if res.IsError {
		t.Fatalf("exec error: %s", textOf(t, res))
	}
	if !strings.Contains(textOf(t, res), h.root) {
		t.Fatalf("exec pwd = %q, want root %q", textOf(t, res), h.root)
	}

	res = h.call(t, "write_file", map[string]any{"path": "hello.txt", "content": "hi\n"})
	if res.IsError {
		t.Fatalf("write error: %s", textOf(t, res))
	}
	res = h.call(t, "read_file", map[string]any{"path": "hello.txt"})
	if res.IsError || !strings.Contains(textOf(t, res), "hi") {
		t.Fatalf("read = %q (error=%v)", textOf(t, res), res.IsError)
	}
	res = h.call(t, "exec", map[string]any{"command": "cat hello.txt"})
	if res.IsError || !strings.Contains(textOf(t, res), "hi") {
		t.Fatalf("cat = %q", textOf(t, res))
	}

	res = h.call(t, "search", map[string]any{"pattern": "hi", "path": "."})
	if res.IsError || !strings.Contains(textOf(t, res), "hello.txt") {
		t.Fatalf("search = %q", textOf(t, res))
	}

	res = h.call(t, "exec", map[string]any{"command": "export PERSIST=yes; cd ."})
	if res.IsError {
		t.Fatalf("exec state error: %s", textOf(t, res))
	}
	res = h.call(t, "exec", map[string]any{"command": "echo $PERSIST"})
	if res.IsError || !strings.Contains(textOf(t, res), "yes") {
		t.Fatalf("persisted env = %q", textOf(t, res))
	}
	res = h.call(t, "state_reset", map[string]any{})
	if res.IsError {
		t.Fatalf("state_reset error: %s", textOf(t, res))
	}

	if _, err := exec.LookPath("git"); err == nil {
		res = h.call(t, "exec", map[string]any{"command": "git init -q ."})
		if res.IsError {
			t.Fatalf("git init: %s", textOf(t, res))
		}
		res = h.call(t, "git_status", map[string]any{})
		if res.IsError {
			t.Fatalf("git_status: %s", textOf(t, res))
		}
	}
}

func TestMCPRunHandles(t *testing.T) {
	h := newHarness(t)
	res := h.call(t, "run_start", map[string]any{"command": "echo started; sleep 0.2; echo done"})
	if res.IsError {
		t.Fatalf("run_start: %s", textOf(t, res))
	}
	structured, ok := res.StructuredContent.(map[string]any)
	if !ok {
		t.Fatalf("structured = %T %v", res.StructuredContent, res.StructuredContent)
	}
	handle, _ := structured["handle"].(string)
	if handle == "" {
		t.Fatalf("missing handle: %v", structured)
	}
	var out string
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		res = h.call(t, "run_output", map[string]any{"handle": handle, "offset": 0, "wait_ms": 500})
		if res.IsError {
			t.Fatalf("run_output: %s", textOf(t, res))
		}
		out = textOf(t, res)
		if strings.Contains(out, "done") && strings.Contains(out, "status=exited") {
			break
		}
		time.Sleep(50 * time.Millisecond)
	}
	if !strings.Contains(out, "done") || !strings.Contains(out, "status=exited") {
		t.Fatalf("run did not finish: %q", out)
	}

	res = h.call(t, "run_start", map[string]any{"command": "sleep 30"})
	structured = res.StructuredContent.(map[string]any)
	handle = structured["handle"].(string)
	res = h.call(t, "run_cancel", map[string]any{"handle": handle})
	if res.IsError || !strings.Contains(textOf(t, res), "status=cancelled") {
		t.Fatalf("run_cancel = %q", textOf(t, res))
	}
}
