//go:build linux

// Package runs holds background commands started through the handle API.
package runs

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"log/slog"
	"sync"
	"time"

	"github.com/kainotomo/ph-agent-hub/remote/internal/execx"
	"github.com/kainotomo/ph-agent-hub/remote/internal/safefs"
)

const (
	DefaultMaxRuns = 8
	DefaultTTL     = 10 * time.Minute
)

// OutputResult is the handle API's view of one run.
type OutputResult struct {
	Handle     string `json:"handle"`
	Output     string `json:"output"`
	NextOffset int64  `json:"next_offset"`
	TotalBytes int64  `json:"total_bytes"`
	Dropped    bool   `json:"dropped,omitempty"`
	Status     string `json:"status"`
	ExitCode   int    `json:"exit_code,omitempty"`
	Signal     int    `json:"signal,omitempty"`
	Cwd        string `json:"cwd,omitempty"`
	DurationMS int64  `json:"duration_ms,omitempty"`
	PID        int    `json:"pid,omitempty"`
	PGID       int    `json:"pgid,omitempty"`
}

// Run is one background command.
type Run struct {
	handle    string
	proc      *execx.Process
	started   time.Time
	done      chan struct{}
	mu        sync.Mutex
	result    *execx.Result
	cancelled bool
}

// Registry owns all live runs.
type Registry struct {
	mu     sync.Mutex
	runs   map[string]*Run
	max    int
	ttl    time.Duration
	logger *slog.Logger
	closed bool
}

// New returns a registry.
func New(logger *slog.Logger, max int, ttl time.Duration) *Registry {
	if max <= 0 {
		max = DefaultMaxRuns
	}
	if ttl <= 0 {
		ttl = DefaultTTL
	}
	return &Registry{runs: map[string]*Run{}, max: max, ttl: ttl, logger: logger}
}

var errNotFound = &safefs.Error{Code: "run_not_found", Message: "run handle not found"}

// Start launches a background run and returns its handle.
func (r *Registry) Start(runner *execx.Runner, req execx.Request) (*OutputResult, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.closed {
		return nil, &safefs.Error{Code: "helper_shutting_down", Message: "helper is shutting down"}
	}
	if err := r.cleanupLocked(); err != nil {
		return nil, err
	}
	if len(r.runs) >= r.max {
		return nil, &safefs.Error{Code: "too_many_runs", Message: "too many background runs"}
	}
	proc, err := runner.Start(context.Background(), req)
	if err != nil {
		return nil, err
	}
	handle := newHandle()
	run := &Run{
		handle:  handle,
		proc:    proc,
		started: time.Now(),
		done:    make(chan struct{}),
	}
	r.runs[handle] = run
	go func() {
		ctx := context.Background()
		var cancel context.CancelFunc
		if req.Timeout > 0 {
			ctx, cancel = context.WithTimeout(ctx, req.Timeout)
			defer cancel()
		}
		res, _ := proc.Wait(ctx)
		run.mu.Lock()
		run.result = res
		run.mu.Unlock()
		close(run.done)
	}()
	out, next, dropped, total := proc.Output().ReadFrom(0)
	return &OutputResult{
		Handle:     handle,
		Output:     string(out),
		NextOffset: next,
		TotalBytes: total,
		Dropped:    dropped,
		Status:     "running",
		PID:        proc.PID(),
		PGID:       proc.PGID(),
		Cwd:        req.Cwd,
	}, nil
}

// Output returns output at or after offset, optionally waiting for a change.
func (r *Registry) Output(handle string, offset int64, wait time.Duration) (*OutputResult, error) {
	r.mu.Lock()
	run, ok := r.runs[handle]
	r.mu.Unlock()
	if !ok {
		return nil, errNotFound
	}
	if wait > 0 {
		select {
		case <-run.done:
		case <-time.After(wait):
		}
	}
	return snapshot(run, offset), nil
}

// Cancel kills the process group and returns the terminal snapshot.
func (r *Registry) Cancel(handle string, offset int64) (*OutputResult, error) {
	r.mu.Lock()
	run, ok := r.runs[handle]
	r.mu.Unlock()
	if !ok {
		return nil, errNotFound
	}
	run.mu.Lock()
	run.cancelled = true
	run.mu.Unlock()
	run.proc.Kill()
	select {
	case <-run.done:
	case <-time.After(5 * time.Second):
	}
	return snapshot(run, offset), nil
}

// KillAll kills every live run (called on stdin EOF / SIGTERM).
func (r *Registry) KillAll() {
	r.mu.Lock()
	r.closed = true
	runs := make([]*Run, 0, len(r.runs))
	for _, run := range r.runs {
		runs = append(runs, run)
	}
	r.mu.Unlock()
	for _, run := range runs {
		run.proc.Kill()
	}
	for _, run := range runs {
		select {
		case <-run.done:
		case <-time.After(3 * time.Second):
		}
	}
}

func snapshot(run *Run, offset int64) *OutputResult {
	out, next, dropped, total := run.proc.Output().ReadFrom(offset)
	run.mu.Lock()
	res := run.result
	cancelled := run.cancelled
	run.mu.Unlock()
	status := "running"
	resOut := &OutputResult{
		Handle:     run.handle,
		Output:     string(out),
		NextOffset: next,
		TotalBytes: total,
		Dropped:    dropped,
		Status:     status,
		PID:        run.proc.PID(),
		PGID:       run.proc.PGID(),
	}
	if res != nil {
		resOut.ExitCode = res.ExitCode
		resOut.Signal = res.Signal
		resOut.Cwd = res.Cwd
		resOut.DurationMS = res.DurationMS
		switch {
		case res.Cancelled || cancelled:
			resOut.Status = "cancelled"
		case res.TimedOut:
			resOut.Status = "timed_out"
		default:
			resOut.Status = "exited"
		}
	}
	return resOut
}

func (r *Registry) cleanupLocked() error {
	now := time.Now()
	for handle, run := range r.runs {
		select {
		case <-run.done:
			if now.Sub(run.started) > r.ttl {
				delete(r.runs, handle)
			}
		default:
		}
	}
	return nil
}

// Janitor periodically removes finished runs.
func (r *Registry) Janitor(ctx context.Context) {
	ticker := time.NewTicker(time.Minute)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			r.mu.Lock()
			_ = r.cleanupLocked()
			r.mu.Unlock()
		}
	}
}

func newHandle() string {
	b := make([]byte, 16)
	if _, err := rand.Read(b); err != nil {
		return hex.EncodeToString([]byte(time.Now().String()))
	}
	return hex.EncodeToString(b)
}

// ErrNotFound is the sentinel for run lookups.
var ErrNotFound = errNotFound

// IsNotFound reports whether err is the run-not-found error.
func IsNotFound(err error) bool {
	var e *safefs.Error
	return errors.As(err, &e) && e.Code == "run_not_found"
}
