//go:build linux

package tools

import (
	"path/filepath"
	"testing"
)

func TestConfinementNote(t *testing.T) {
	t.Run("no note when exitCode == 0 even with permission denied in output", func(t *testing.T) {
		output := "permission denied /home/x/.ssh/id_rsa"
		if got := confinementNote(0, t.TempDir(), output); got != "" {
			t.Errorf("noteFor(0, ...) returned %q, want empty", got)
		}
	})

	t.Run("no note when output is empty", func(t *testing.T) {
		if got := confinementNote(1, t.TempDir(), ""); got != "" {
			t.Errorf("noteFor(1, empty output) returned %q, want empty", got)
		}
	})

	t.Run("note fires for permission denied on path outside root and readable prefixes", func(t *testing.T) {
		output := "failed to read configuration: open /home/x/.config/gh/config.yml: permission denied"
		want := "\n" + confinementNoteText
		if got := confinementNote(1, t.TempDir(), output); got != want {
			t.Errorf("noteFor(1, ...) returned %q, want %q", got, want)
		}
	})

	t.Run("note fires for ~-relative path", func(t *testing.T) {
		t.Setenv("HOME", t.TempDir())
		output := "open ~/.ssh/id_rsa: permission denied"
		want := "\n" + confinementNoteText
		if got := confinementNote(1, t.TempDir(), output); got != want {
			t.Errorf("noteFor(1, ~ path) returned %q, want %q", got, want)
		}
	})

	t.Run("no note for path inside workspace root", func(t *testing.T) {
		root := t.TempDir()
		output := root + "/sub/file: permission denied"
		if got := confinementNote(1, root, output); got != "" {
			t.Errorf("noteFor inside root returned %q, want empty", got)
		}
	})

	t.Run("no note for readable system locations", func(t *testing.T) {
		tests := []struct {
			path   string
			output string
		}{
			{"/usr/local/bin/thing", "/usr/local/bin/thing: permission denied"},
			{"/usr/bin/x", "/usr/bin/x: operation not permitted"},
			{"/etc/ssl/certs/x", "/etc/ssl/certs/x: permission denied"},
		}
		for _, tt := range tests {
			if got := confinementNote(1, t.TempDir(), tt.output); got != "" {
				t.Errorf("noteFor for %q returned %q, want empty", tt.path, got)
			}
		}
	})

	t.Run("no note for relative path", func(t *testing.T) {
		output := "./build/out: permission denied"
		if got := confinementNote(1, t.TempDir(), output); got != "" {
			t.Errorf("noteFor for relative path returned %q, want empty", got)
		}
	})

	t.Run("no note when denial line has no path", func(t *testing.T) {
		output := "permission denied"
		if got := confinementNote(1, t.TempDir(), output); got != "" {
			t.Errorf("noteFor with no path returned %q, want empty", got)
		}
	})

	t.Run("no note when failure is not denial", func(t *testing.T) {
		output := "open /home/x/.ssh/id_rsa: no such file or directory"
		if got := confinementNote(1, t.TempDir(), output); got != "" {
			t.Errorf("noteFor non-denial returned %q, want empty", got)
		}
	})

	t.Run("duplicate suppression", func(t *testing.T) {
		output := confinementNoteText + "\nmore"
		if got := confinementNote(1, t.TempDir(), output); got != "" {
			t.Errorf("duplicate suppression returned %q, want empty", got)
		}
	})

	t.Run("noteFor with zero-value Deps returns empty", func(t *testing.T) {
		d := &Deps{}
		if got := d.noteFor(1, "some output"); got != "" {
			t.Errorf("noteFor with nil Root returned %q, want empty", got)
		}
	})

	t.Run("confined() false for root itself", func(t *testing.T) {
		root := t.TempDir()
		if confined(root, root) {
			t.Errorf("confined(root, root) = true, want false")
		}
	})

	t.Run("confined() false for root descendant", func(t *testing.T) {
		root := t.TempDir()
		desc := root + "/sub"
		if confined(desc, root) {
			t.Errorf("confined(desc, root) = true, want false")
		}
	})

	t.Run("confined() false for /usr/bin/env", func(t *testing.T) {
		if confined("/usr/bin/env", t.TempDir()) {
			t.Errorf("confined(/usr/bin/env, ...) = true, want false")
		}
	})

	t.Run("confined() false for $HOME/.gitconfig", func(t *testing.T) {
		home := t.TempDir()
		t.Setenv("HOME", home)
		path := filepath.Join(home, ".gitconfig")
		if confined(path, t.TempDir()) {
			t.Errorf("confined($HOME/.gitconfig, ...) = true, want false")
		}
	})

	t.Run("confined() true for $HOME/.ssh/id_rsa", func(t *testing.T) {
		home := t.TempDir()
		t.Setenv("HOME", home)
		if !confined(filepath.Join(home, ".ssh", "id_rsa"), t.TempDir()) {
			t.Errorf("confined($HOME/.ssh/id_rsa, ...) = false, want true")
		}
	})

	t.Run("confined() true for ~ path outside root and readable", func(t *testing.T) {
		home := t.TempDir()
		t.Setenv("HOME", home)
		output := "open ~/.ssh/id_rsa: permission denied"
		if got := confinementNote(1, t.TempDir(), output); got == "" {
			t.Errorf("confined ~ path should fire note")
		}
	})
}
