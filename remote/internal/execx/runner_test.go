//go:build linux

package execx

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/kainotomo/ph-agent-hub/remote/internal/safefs"
	"github.com/kainotomo/ph-agent-hub/remote/internal/state"
	"golang.org/x/sys/unix"
)

func newRunner(t *testing.T) *Runner {
	t.Helper()
	rootDir := t.TempDir()
	if err := os.MkdirAll(filepath.Join(rootDir, "sub"), 0o755); err != nil {
		t.Fatal(err)
	}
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
	return &Runner{Root: root, Store: store, StateTmp: stateTmp, Limits: DefaultLimits()}
}

func TestExecPersistsCwdAndEnv(t *testing.T) {
	r := newRunner(t)
	ctx := context.Background()
	proc, err := r.Start(ctx, Request{Command: "pwd; export FOO=bar; cd sub; pwd"})
	if err != nil {
		t.Fatal(err)
	}
	res, err := proc.Wait(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if res.ExitCode != 0 {
		t.Fatalf("exit = %d output=%s", res.ExitCode, res.Output)
	}
	if !strings.Contains(res.Output, "sub") {
		t.Fatalf("output = %q", res.Output)
	}
	if res.Cwd != filepath.Join(r.Root.Path(), "sub") {
		t.Fatalf("cwd = %q", res.Cwd)
	}

	proc, err = r.Start(ctx, Request{Command: "pwd; echo FOO=$FOO"})
	if err != nil {
		t.Fatal(err)
	}
	res, err = proc.Wait(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(res.Output, filepath.Join(r.Root.Path(), "sub")) {
		t.Fatalf("restored output = %q", res.Output)
	}
	if !strings.Contains(res.Output, "FOO=bar") {
		t.Fatalf("env was not restored: %q", res.Output)
	}
}

func TestExecExitCodeAndCombinedOutput(t *testing.T) {
	r := newRunner(t)
	ctx := context.Background()
	proc, err := r.Start(ctx, Request{Command: "echo out; echo err >&2; exit 7"})
	if err != nil {
		t.Fatal(err)
	}
	res, err := proc.Wait(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if res.ExitCode != 7 {
		t.Fatalf("exit = %d", res.ExitCode)
	}
	if !strings.Contains(res.Output, "out") || !strings.Contains(res.Output, "err") {
		t.Fatalf("combined output = %q", res.Output)
	}
}

func TestExecNoPTY(t *testing.T) {
	r := newRunner(t)
	ctx := context.Background()
	proc, err := r.Start(ctx, Request{Command: "tty"})
	if err != nil {
		t.Fatal(err)
	}
	res, err := proc.Wait(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if res.ExitCode == 0 {
		t.Fatalf("tty unexpectedly succeeded: %q", res.Output)
	}
	if !strings.Contains(strings.ToLower(res.Output), "not a tty") {
		t.Fatalf("output = %q", res.Output)
	}
}

func TestExecTimeoutKillsGroup(t *testing.T) {
	r := newRunner(t)
	ctx, cancel := context.WithTimeout(context.Background(), 250*time.Millisecond)
	defer cancel()
	proc, err := r.Start(ctx, Request{Command: "sleep 30"})
	if err != nil {
		t.Fatal(err)
	}
	res, err := proc.Wait(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if !res.TimedOut {
		t.Fatalf("expected TimedOut, got %+v", res)
	}
	pid := proc.PID()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if err := unix.Kill(pid, 0); errors.Is(err, unix.ESRCH) {
			return
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatalf("process %d still alive after timeout", pid)
}

func TestExecCancelKillsGroup(t *testing.T) {
	r := newRunner(t)
	ctx, cancel := context.WithCancel(context.Background())
	proc, err := r.Start(ctx, Request{Command: "sh -c 'sleep 30 & wait'"})
	if err != nil {
		t.Fatal(err)
	}
	time.Sleep(150 * time.Millisecond)
	cancel()
	res, err := proc.Wait(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if !res.Cancelled {
		t.Fatalf("expected Cancelled, got %+v", res)
	}
	pgid := proc.PGID()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if err := unix.Kill(-pgid, 0); errors.Is(err, unix.ESRCH) {
			return
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatalf("process group %d still alive after cancel", pgid)
}

func TestLimitsApplied(t *testing.T) {
	r := newRunner(t)
	ctx := context.Background()
	proc, err := r.Start(ctx, Request{Command: "ulimit -t"})
	if err != nil {
		t.Fatal(err)
	}
	res, err := proc.Wait(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(res.Output, "900") {
		t.Fatalf("RLIMIT_CPU not applied: %q", res.Output)
	}
}
