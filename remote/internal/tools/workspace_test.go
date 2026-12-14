//go:build linux

package tools

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/kainotomo/ph-agent-hub/remote/internal/safefs"
)

func TestWorkspaceDefaults(t *testing.T) {
	base := t.TempDir()
	rootDir := filepath.Join(base, "root")
	workspace := filepath.Join(rootDir, "projects", "app")
	if err := os.MkdirAll(workspace, 0o755); err != nil {
		t.Fatal(err)
	}
	root, err := safefs.Open(rootDir)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = root.Close() })

	d := &Deps{Root: root, Workspace: workspace}
	if got := d.workspaceRel(); got != "projects/app" {
		t.Fatalf("workspaceRel = %q, want projects/app", got)
	}
	if got := d.defaultPath(""); got != "projects/app" {
		t.Fatalf("defaultPath(empty) = %q, want projects/app", got)
	}
	// An explicit path still wins.
	if got := d.defaultPath("other"); got != "other" {
		t.Fatalf("defaultPath(explicit) = %q, want other", got)
	}
	if got := d.workspaceRoot(); got != workspace {
		t.Fatalf("workspaceRoot = %q, want %q", got, workspace)
	}

	// No workspace means the connection root, preserving today's behaviour.
	d.Workspace = ""
	if got := d.defaultPath(""); got != "." {
		t.Fatalf("defaultPath(root) = %q, want .", got)
	}
	if got := d.workspaceRoot(); got != rootDir {
		t.Fatalf("workspaceRoot(root) = %q, want %q", got, rootDir)
	}
}
