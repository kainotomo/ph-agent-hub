//go:build linux

package install

import (
	"os"
	"path/filepath"
	"testing"
)

func TestInstallUninstall(t *testing.T) {
	t.Setenv("XDG_STATE_HOME", t.TempDir())
	prefix := t.TempDir()
	res, err := Install(Options{Prefix: prefix})
	if err != nil {
		t.Fatal(err)
	}
	if res.Path != filepath.Join(prefix, "phub-remote") {
		t.Fatalf("path = %q", res.Path)
	}
	info, err := os.Stat(res.Path)
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode().Perm() != 0o755 {
		t.Fatalf("binary mode = %o", info.Mode().Perm())
	}
	rp, err := receiptPath()
	if err != nil {
		t.Fatal(err)
	}
	ri, err := os.Stat(rp)
	if err != nil {
		t.Fatal(err)
	}
	if ri.Mode().Perm() != 0o600 {
		t.Fatalf("receipt mode = %o", ri.Mode().Perm())
	}
	if err := Uninstall(false, false); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(res.Path); !os.IsNotExist(err) {
		t.Fatalf("binary still exists: %v", err)
	}
}

func TestUninstallRefusesChangedBinary(t *testing.T) {
	t.Setenv("XDG_STATE_HOME", t.TempDir())
	prefix := t.TempDir()
	res, err := Install(Options{Prefix: prefix})
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(res.Path, []byte("tampered"), 0o755); err != nil {
		t.Fatal(err)
	}
	err = Uninstall(false, false)
	if err == nil {
		t.Fatal("expected a checksum error")
	}
	if coder, ok := err.(interface{ Code() string }); !ok || coder.Code() != "install_receipt_mismatch" {
		t.Fatalf("err = %v", err)
	}
	if err := Uninstall(false, true); err != nil {
		t.Fatal(err)
	}
}
