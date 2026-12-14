package state

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestSaveLoad(t *testing.T) {
	dir := t.TempDir()
	root := filepath.Join(dir, "root")
	if err := os.MkdirAll(filepath.Join(root, "sub"), 0o755); err != nil {
		t.Fatal(err)
	}
	st, err := NewStore(filepath.Join(dir, "state"), "abc-123", root)
	if err != nil {
		t.Fatal(err)
	}
	initial := NewState(root)
	initial.Cwd = filepath.Join(root, "sub")
	initial.Env = map[string]string{"FOO": "bar", "AWS_SECRET_ACCESS_KEY": "nope", "PHUB_COMMAND": "nope", "SSH_AUTH_SOCK": "nope"}
	if err := st.Save(initial); err != nil {
		t.Fatal(err)
	}
	loaded := st.Load()
	if loaded.Cwd != initial.Cwd {
		t.Fatalf("cwd = %q, want %q", loaded.Cwd, initial.Cwd)
	}
	if loaded.Env["FOO"] != "bar" {
		t.Fatalf("FOO not persisted: %v", loaded.Env)
	}
	for _, k := range []string{"AWS_SECRET_ACCESS_KEY", "PHUB_COMMAND", "SSH_AUTH_SOCK"} {
		if _, ok := loaded.Env[k]; ok {
			t.Fatalf("%s should have been redacted", k)
		}
	}
	info, err := os.Stat(st.FilePath())
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode().Perm() != 0o600 {
		t.Fatalf("state mode = %o", info.Mode().Perm())
	}
}

func TestCorruptAndOutsideRootReset(t *testing.T) {
	dir := t.TempDir()
	root := filepath.Join(dir, "root")
	if err := os.MkdirAll(root, 0o755); err != nil {
		t.Fatal(err)
	}
	st, _ := NewStore(filepath.Join(dir, "state"), "k", root)
	if err := os.MkdirAll(filepath.Dir(st.FilePath()), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(st.FilePath(), []byte("{not json"), 0o600); err != nil {
		t.Fatal(err)
	}
	loaded := st.Load()
	if loaded.Cwd != root {
		t.Fatalf("corrupt state cwd = %q, want root", loaded.Cwd)
	}

	outside := filepath.Join(dir, "outside")
	if err := os.MkdirAll(outside, 0o755); err != nil {
		t.Fatal(err)
	}
	bad := NewState(root)
	bad.Cwd = outside
	if err := st.Save(bad); err != nil {
		t.Fatal(err)
	}
	loaded = st.Load()
	if loaded.Cwd != root {
		t.Fatalf("outside-root cwd = %q, want root", loaded.Cwd)
	}
}

func TestWithin(t *testing.T) {
	root := "/workspace"
	for _, tc := range []struct {
		p    string
		want bool
	}{
		{"/workspace", true},
		{"/workspace/a", true},
		{"/workspace/a/b", true},
		{"/workspace/../etc", false},
		{"/workspacex", false},
		{"/etc", false},
		{"", false},
	} {
		if got := Within(root, tc.p); got != tc.want {
			t.Errorf("Within(%q) = %v, want %v", tc.p, got, tc.want)
		}
	}
}

func TestValidateKey(t *testing.T) {
	for _, key := range []string{"a", "abc-123", "A_b-9"} {
		if _, err := NewStore(t.TempDir(), key, "/"); err != nil {
			t.Errorf("key %q rejected: %v", key, err)
		}
	}
	for _, key := range []string{"../x", "a/b", "", strings.Repeat("x", 65)} {
		_, err := NewStore(t.TempDir(), key, "/")
		if key == "" {
			if err != nil {
				t.Errorf("empty key should default, got %v", err)
			}
			continue
		}
		if err == nil {
			t.Errorf("key %q accepted", key)
		}
	}
}

func TestDefaultCwdIsTheSessionWorkspace(t *testing.T) {
	dir := t.TempDir()
	root := filepath.Join(dir, "root")
	ws := filepath.Join(root, "projects", "app")
	if err := os.MkdirAll(ws, 0o755); err != nil {
		t.Fatal(err)
	}
	st, err := NewStore(filepath.Join(dir, "state"), "k", root)
	if err != nil {
		t.Fatal(err)
	}
	st.DefaultCwd = ws

	// A missing state file starts in the session workspace, not the root.
	if got := st.Load().Cwd; got != ws {
		t.Fatalf("fresh load cwd = %q, want %q", got, ws)
	}

	// A cwd outside the root falls back to the session workspace.
	bad := NewState(root)
	bad.Cwd = filepath.Join(dir, "outside")
	if err := st.Save(bad); err != nil {
		t.Fatal(err)
	}
	if got := st.Load().Cwd; got != ws {
		t.Fatalf("outside-root cwd = %q, want %q", got, ws)
	}

	// A DefaultCwd outside the root is ignored: the root is the fallback.
	st.DefaultCwd = filepath.Join(dir, "outside")
	if got := st.defaultCwd(); got != root {
		t.Fatalf("defaultCwd = %q, want root %q", got, root)
	}
}
