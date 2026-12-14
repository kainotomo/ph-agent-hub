//go:build linux

package main

import (
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func captureStderr(t *testing.T, fn func() int) (int, string) {
	t.Helper()
	old := os.Stderr
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	os.Stderr = w
	code := fn()
	_ = w.Close()
	os.Stderr = old
	data, err := io.ReadAll(r)
	if err != nil {
		t.Fatal(err)
	}
	_ = r.Close()
	return code, string(data)
}

func TestMCPRejectsMissingWorkspace(t *testing.T) {
	root := t.TempDir()
	if err := os.Mkdir(filepath.Join(root, "sub"), 0o755); err != nil {
		t.Fatal(err)
	}
	for _, workspace := range []string{"missing", "../x"} {
		code, output := captureStderr(t, func() int {
			return run([]string{
				"mcp",
				"--root", root,
				"--connection-id", "conn-1",
				"--state-key", "key-1",
				"--workspace", workspace,
			})
		})
		if code != 2 {
			t.Fatalf("workspace %q: exit code = %d, want 2", workspace, code)
		}
		if !strings.Contains(output, "workspace_not_found") {
			t.Fatalf("workspace %q: stderr = %q, want workspace_not_found", workspace, output)
		}
	}
}
