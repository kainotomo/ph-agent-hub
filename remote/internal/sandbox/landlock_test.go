//go:build linux

package sandbox

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"testing"

	"golang.org/x/sys/unix"
)

func TestDetectABI(t *testing.T) {
	abi, err := DetectABI()
	if err != nil {
		t.Skipf("Landlock is not available in this environment: %v", err)
	}
	if abi < 1 {
		t.Skipf("Landlock ABI is %d", abi)
	}
}

func TestLandlockConfinement(t *testing.T) {
	if _, err := DetectABI(); err != nil {
		t.Skipf("Landlock is not available: %v", err)
	}
	base := t.TempDir()
	root := filepath.Join(base, "root")
	stateDir := filepath.Join(base, "state")
	stateTmp := filepath.Join(stateDir, "tmp")
	outside := filepath.Join(base, "outside.txt")
	for _, dir := range []string{root, stateDir, stateTmp} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(root, "inside.txt"), []byte("inside"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(outside, []byte("outside"), 0o600); err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command(os.Args[0], "-test.run=TestLandlockHelper")
	cmd.Env = append(os.Environ(),
		"PHUB_LANDLOCK_HELPER=1",
		"PHUB_LANDLOCK_ROOT="+root,
		"PHUB_LANDLOCK_STATE="+stateDir,
		"PHUB_LANDLOCK_TMP="+stateTmp,
		"PHUB_LANDLOCK_OUTSIDE="+outside,
	)
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("landlock helper failed: %v\n%s", err, out)
	}
	if string(out) == "SKIP\n" {
		t.Skip("Landlock unavailable in subprocess")
	}
}

func TestLandlockHelper(t *testing.T) {
	if os.Getenv("PHUB_LANDLOCK_HELPER") != "1" {
		return
	}
	root := os.Getenv("PHUB_LANDLOCK_ROOT")
	stateDir := os.Getenv("PHUB_LANDLOCK_STATE")
	stateTmp := os.Getenv("PHUB_LANDLOCK_TMP")
	outside := os.Getenv("PHUB_LANDLOCK_OUTSIDE")
	info := Apply(Options{Root: root, StateDir: stateDir, StateTmp: stateTmp, Home: HomeDir(), DenyNetwork: true})
	if !info.Available {
		_, _ = os.Stdout.WriteString("SKIP\n")
		os.Exit(0)
	}
	if _, err := os.ReadFile(filepath.Join(root, "inside.txt")); err != nil {
		_, _ = os.Stdout.WriteString("inside read failed: " + err.Error() + "\n")
		os.Exit(1)
	}
	if _, err := os.ReadFile(outside); err == nil {
		_, _ = os.Stdout.WriteString("outside read unexpectedly succeeded\n")
		os.Exit(1)
	} else if !errors.Is(err, os.ErrPermission) && !errors.Is(err, unix.EACCES) {
		_, _ = os.Stdout.WriteString("unexpected outside error: " + err.Error() + "\n")
		os.Exit(1)
	}
	os.Exit(0)
}

func TestLandlockReadOnlyRoot(t *testing.T) {
	if _, err := DetectABI(); err != nil {
		t.Skipf("Landlock is not available: %v", err)
	}
	base := t.TempDir()
	root := filepath.Join(base, "root")
	stateDir := filepath.Join(base, "state")
	stateTmp := filepath.Join(stateDir, "tmp")
	for _, dir := range []string{root, stateDir, stateTmp} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(root, "inside.txt"), []byte("inside"), 0o600); err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command(os.Args[0], "-test.run=TestLandlockReadOnlyHelper")
	cmd.Env = append(os.Environ(),
		"PHUB_LANDLOCK_READONLY_HELPER=1",
		"PHUB_LANDLOCK_ROOT="+root,
		"PHUB_LANDLOCK_STATE="+stateDir,
		"PHUB_LANDLOCK_TMP="+stateTmp,
	)
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("read-only helper failed: %v\n%s", err, out)
	}
	if string(out) == "SKIP\n" {
		t.Skip("Landlock unavailable in subprocess")
	}
}

func TestLandlockReadOnlyHelper(t *testing.T) {
	if os.Getenv("PHUB_LANDLOCK_READONLY_HELPER") != "1" {
		return
	}
	root := os.Getenv("PHUB_LANDLOCK_ROOT")
	stateDir := os.Getenv("PHUB_LANDLOCK_STATE")
	stateTmp := os.Getenv("PHUB_LANDLOCK_TMP")

	fail := func(format string, args ...any) {
		fmt.Fprintf(os.Stdout, format+"\n", args...)
		os.Exit(1)
	}
	denied := func(err error) bool {
		return errors.Is(err, os.ErrPermission) || errors.Is(err, unix.EACCES)
	}

	info := Apply(Options{
		Root:         root,
		StateDir:     stateDir,
		StateTmp:     stateTmp,
		ReadOnlyRoot: true,
	})
	if !info.Available {
		_, _ = os.Stdout.WriteString("SKIP\n")
		os.Exit(0)
	}
	if !info.ReadOnly {
		fail("reported ReadOnly=false, want true")
	}

	// Reading inside the root still works.
	if _, err := os.ReadFile(filepath.Join(root, "inside.txt")); err != nil {
		fail("read inside root failed: %v", err)
	}

	// The helper's own state and tmp directories stay writable.
	if err := os.WriteFile(filepath.Join(stateDir, "state.json"), []byte("{}"), 0o600); err != nil {
		fail("state dir not writable: %v", err)
	}
	if err := os.WriteFile(filepath.Join(stateTmp, "tmp.dump"), []byte("{}"), 0o600); err != nil {
		fail("state tmp not writable: %v", err)
	}

	if err := os.WriteFile(filepath.Join(root, "new.txt"), []byte("x"), 0o600); !denied(err) {
		fail("read-only: write inside root = %v, want permission denied", err)
	}
	os.Exit(0)
}
