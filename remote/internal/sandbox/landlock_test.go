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


func TestLandlockAllowCredentials(t *testing.T) {
	if _, err := DetectABI(); err != nil {
		t.Skipf("Landlock is not available: %v", err)
	}
	base := t.TempDir()
	root := filepath.Join(base, "root")
	stateDir := filepath.Join(base, "state")
	stateTmp := filepath.Join(stateDir, "tmp")
	home := filepath.Join(base, "home")
	for _, dir := range []string{
		root,
		stateDir,
		stateTmp,
		filepath.Join(home, ".ssh"),
		filepath.Join(home, ".config", "gh"),
		filepath.Join(home, ".aws"),
	} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	seeds := []struct {
		path string
		body string
	}{
		{filepath.Join(home, ".ssh", "id_ed25519"), "key"},
		{filepath.Join(home, ".config", "gh", "hosts.yml"), "gh"},
		{filepath.Join(home, ".aws", "credentials"), "aws"},
	}
	for _, seed := range seeds {
		if err := os.WriteFile(seed.path, []byte(seed.body), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	cmd := exec.Command(os.Args[0], "-test.run=TestLandlockAllowCredentialsHelper")
	cmd.Env = append(os.Environ(),
		"PHUB_LANDLOCK_CREDS_HELPER=1",
		"PHUB_LANDLOCK_ROOT="+root,
		"PHUB_LANDLOCK_STATE="+stateDir,
		"PHUB_LANDLOCK_TMP="+stateTmp,
		"PHUB_LANDLOCK_HOME="+home,
	)
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("credentials helper failed: %v\n%s", err, out)
	}
	if string(out) == "SKIP\n" {
		t.Skip("Landlock unavailable in subprocess")
	}
}

func TestLandlockAllowCredentialsHelper(t *testing.T) {
	if os.Getenv("PHUB_LANDLOCK_CREDS_HELPER") != "1" {
		return
	}
	root := os.Getenv("PHUB_LANDLOCK_ROOT")
	stateDir := os.Getenv("PHUB_LANDLOCK_STATE")
	stateTmp := os.Getenv("PHUB_LANDLOCK_TMP")
	home := os.Getenv("PHUB_LANDLOCK_HOME")

	fail := func(format string, args ...any) {
		fmt.Fprintf(os.Stdout, format+"\n", args...)
		os.Exit(1)
	}
	denied := func(err error) bool {
		return errors.Is(err, os.ErrPermission) || errors.Is(err, unix.EACCES)
	}

	info := Apply(Options{
		Root:             root,
		StateDir:         stateDir,
		StateTmp:         stateTmp,
		Home:             home,
		DenyNetwork:      true,
		AllowCredentials: true,
	})
	if !info.Available {
		_, _ = os.Stdout.WriteString("SKIP\n")
		os.Exit(0)
	}

	// Trusted mode: ~/.ssh and ~/.config/gh are readable.
	if _, err := os.ReadFile(filepath.Join(home, ".ssh", "id_ed25519")); err != nil {
		fail("trusted mode: ~/.ssh not readable: %v", err)
	}
	if _, err := os.ReadFile(filepath.Join(home, ".config", "gh", "hosts.yml")); err != nil {
		fail("trusted mode: ~/.config/gh not readable: %v", err)
	}
	// known_hosts is writable so a first SSH connection can be recorded.
	if err := os.WriteFile(filepath.Join(home, ".ssh", "known_hosts"), []byte("host key"), 0o600); err != nil {
		fail("trusted mode: ~/.ssh/known_hosts not writable: %v", err)
	}
	// The private key stays read-only.
	if err := os.WriteFile(filepath.Join(home, ".ssh", "id_ed25519"), []byte("x"), 0o600); !denied(err) {
		fail("trusted mode: private key writable (%v), want permission denied", err)
	}
	// Other credential stores stay out of reach.
	if _, err := os.ReadFile(filepath.Join(home, ".aws", "credentials")); err == nil {
		fail("trusted mode: ~/.aws must stay out of reach")
	}
	os.Exit(0)
}
