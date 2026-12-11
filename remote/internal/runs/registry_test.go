//go:build linux

package runs

import (
	"context"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/kainotomo/ph-agent-hub/remote/internal/execx"
	"github.com/kainotomo/ph-agent-hub/remote/internal/safefs"
	"github.com/kainotomo/ph-agent-hub/remote/internal/state"
)

func newRunner(t *testing.T) *execx.Runner {
	t.Helper()
	rootDir := t.TempDir()
	root, err := safefs.Open(rootDir)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = root.Close() })
	stateDir := t.TempDir()
	stateTmp := filepath.Join(stateDir, "tmp")
	if err := os.MkdirAll(stateTmp, 0o700); err != nil {
		t.Fatal(err)
	}
	store, err := state.NewStore(stateDir, "test", root.Path())
	if err != nil {
		t.Fatal(err)
	}
	return &execx.Runner{Root: root, Store: store, StateTmp: stateTmp, Limits: execx.DefaultLimits()}
}

func newRegistry(t *testing.T, max int) *Registry {
	t.Helper()
	return New(slog.New(slog.NewTextHandler(io.Discard, nil)), max, time.Minute)
}

func TestOutputAndCancel(t *testing.T) {
	r := newRegistry(t, 4)
	runner := newRunner(t)
	res, err := r.Start(runner, execx.Request{Command: "echo one; sleep 0.2; echo two", Timeout: 5 * time.Second})
	if err != nil {
		t.Fatal(err)
	}
	if res.Handle == "" || res.PID == 0 || res.PGID == 0 {
		t.Fatalf("start result = %+v", res)
	}
	deadline := time.Now().Add(5 * time.Second)
	var last *OutputResult
	for time.Now().Before(deadline) {
		last, err = r.Output(res.Handle, 0, 250*time.Millisecond)
		if err != nil {
			t.Fatal(err)
		}
		if last.Status == "exited" && strings.Contains(last.Output, "two") {
			break
		}
	}
	if last == nil || last.Status != "exited" || !strings.Contains(last.Output, "one") || !strings.Contains(last.Output, "two") {
		t.Fatalf("final = %+v", last)
	}

	res, err = r.Start(runner, execx.Request{Command: "sleep 30", Timeout: 60 * time.Second})
	if err != nil {
		t.Fatal(err)
	}
	cancelled, err := r.Cancel(res.Handle, 0)
	if err != nil {
		t.Fatal(err)
	}
	if cancelled.Status != "cancelled" {
		t.Fatalf("cancel status = %q", cancelled.Status)
	}
}

func TestRunNotFound(t *testing.T) {
	r := newRegistry(t, 1)
	if _, err := r.Output("missing", 0, 0); !IsNotFound(err) {
		t.Fatalf("err = %v, want run_not_found", err)
	}
	if _, err := r.Cancel("missing", 0); !IsNotFound(err) {
		t.Fatalf("err = %v, want run_not_found", err)
	}
}

func TestTooManyRuns(t *testing.T) {
	r := newRegistry(t, 1)
	runner := newRunner(t)
	first, err := r.Start(runner, execx.Request{Command: "sleep 30", Timeout: 60 * time.Second})
	if err != nil {
		t.Fatal(err)
	}
	defer r.Cancel(first.Handle, 0)
	_, err = r.Start(runner, execx.Request{Command: "sleep 30", Timeout: 60 * time.Second})
	if err == nil {
		t.Fatal("expected too_many_runs")
	}
	if safefs.CodeOf(err) != "too_many_runs" {
		t.Fatalf("err = %v, want too_many_runs", err)
	}
}

func TestRunTimeout(t *testing.T) {
	r := newRegistry(t, 2)
	runner := newRunner(t)
	res, err := r.Start(runner, execx.Request{Command: "sleep 30", Timeout: 250 * time.Millisecond})
	if err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		out, err := r.Output(res.Handle, 0, 200*time.Millisecond)
		if err != nil {
			t.Fatal(err)
		}
		if out.Status == "timed_out" {
			return
		}
	}
	t.Fatal("run did not time out")
}

func TestKillAll(t *testing.T) {
	r := newRegistry(t, 2)
	runner := newRunner(t)
	res, err := r.Start(runner, execx.Request{Command: "sleep 30", Timeout: 60 * time.Second})
	if err != nil {
		t.Fatal(err)
	}
	r.KillAll()
	cancelled, err := r.Output(res.Handle, 0, time.Second)
	if err != nil {
		t.Fatal(err)
	}
	if cancelled.Status != "running" && cancelled.Status != "exited" && cancelled.Status != "cancelled" {
		t.Fatalf("status = %q", cancelled.Status)
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	r.Janitor(ctx)
}
