//go:build linux

package safefs

import (
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
)

func mustRoot(t *testing.T) (*Root, string) {
	t.Helper()
	dir := t.TempDir()
	r, err := Open(dir)
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	t.Cleanup(func() { _ = r.Close() })
	return r, dir
}

func TestPathEscapeRefused(t *testing.T) {
	r, dir := mustRoot(t)
	outside := filepath.Join(filepath.Dir(dir), "outside.txt")
	if err := os.WriteFile(outside, []byte("secret"), 0o600); err != nil {
		t.Fatal(err)
	}
	cases := []struct {
		path string
		code string
	}{
		{"../outside.txt", "path_traversal"},
		{"a/../../outside.txt", "path_traversal"},
		{outside, "absolute_path_not_allowed"},
		{"/etc/passwd", "absolute_path_not_allowed"},
	}
	for _, tc := range cases {
		if _, _, err := r.ReadFile(tc.path, 1024); !IsCode(err, tc.code) {
			t.Errorf("ReadFile(%q) error = %v, want code %s", tc.path, err, tc.code)
		}
	}
}

func TestSymlinkRefused(t *testing.T) {
	r, dir := mustRoot(t)
	outside := filepath.Join(t.TempDir(), "outside.txt")
	if err := os.WriteFile(outside, []byte("secret"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outside, filepath.Join(dir, "link")); err != nil {
		t.Fatal(err)
	}
	if _, _, err := r.ReadFile("link", 1024); !IsCode(err, "symlink_not_allowed") {
		t.Fatalf("ReadFile(symlink) error = %v, want symlink_not_allowed", err)
	}
	sub := filepath.Join(dir, "sub")
	if err := os.Mkdir(sub, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(filepath.Dir(outside), filepath.Join(sub, "parentlink")); err != nil {
		t.Fatal(err)
	}
	if _, _, err := r.ReadFile("sub/parentlink/outside.txt", 1024); !IsCode(err, "symlink_not_allowed") {
		t.Fatalf("parent symlink error = %v, want symlink_not_allowed", err)
	}
	if err := r.MkdirAll("sub/parentlink/newdir", 0o755); !IsCode(err, "symlink_not_allowed") {
		t.Fatalf("MkdirAll through symlink error = %v, want symlink_not_allowed", err)
	}
}

func TestReadWriteAtomic(t *testing.T) {
	r, _ := mustRoot(t)
	if err := r.MkdirAll("a/b", 0o755); err != nil {
		t.Fatal(err)
	}
	if err := r.WriteFileAtomic("a/b/file.txt", []byte("hello\nworld\n"), 0o640); err != nil {
		t.Fatal(err)
	}
	data, truncated, err := r.ReadFile("a/b/file.txt", 1024)
	if err != nil || truncated {
		t.Fatalf("ReadFile: %v truncated=%v", err, truncated)
	}
	if string(data) != "hello\nworld\n" {
		t.Fatalf("content = %q", data)
	}
	info, err := r.Stat("a/b/file.txt")
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode().Perm() != 0o640 {
		t.Fatalf("mode = %o", info.Mode().Perm())
	}
	if _, _, err := r.ReadFile("a/b", 1024); !IsCode(err, "not_a_regular_file") {
		t.Fatalf("ReadFile(dir) error = %v", err)
	}
}

func TestTOCTOUSymlinkSwapNeverReadsOutside(t *testing.T) {
	r, dir := mustRoot(t)
	outside := filepath.Join(t.TempDir(), "outside.txt")
	if err := os.WriteFile(outside, []byte("OUTSIDE-SECRET"), 0o600); err != nil {
		t.Fatal(err)
	}
	target := filepath.Join(dir, "race.txt")
	if err := os.WriteFile(target, []byte("inside"), 0o600); err != nil {
		t.Fatal(err)
	}
	stop := make(chan struct{})
	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		for {
			select {
			case <-stop:
				return
			default:
			}
			_ = os.Remove(target)
			_ = os.Symlink(outside, target)
			_ = os.Remove(target)
			_ = os.WriteFile(target, []byte("inside"), 0o600)
		}
	}()
	for i := 0; i < 500; i++ {
		data, _, err := r.ReadFile("race.txt", 1024)
		if err != nil {
			if !IsCode(err, "symlink_not_allowed") && !IsCode(err, "path_not_found") {
				t.Fatalf("unexpected error: %v", err)
			}
			continue
		}
		if strings.Contains(string(data), "OUTSIDE-SECRET") {
			t.Fatalf("read outside content through a symlink swap")
		}
	}
	close(stop)
	wg.Wait()
}

func TestLstatAndAbs(t *testing.T) {
	r, dir := mustRoot(t)
	if err := os.WriteFile(filepath.Join(dir, "f"), []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("f", filepath.Join(dir, "l")); err != nil {
		t.Fatal(err)
	}
	li, err := r.Lstat("l")
	if err != nil {
		t.Fatal(err)
	}
	if li.Mode()&os.ModeSymlink == 0 {
		t.Fatalf("Lstat did not report a symlink: %v", li.Mode())
	}
	abs, err := r.Abs(".")
	if err != nil {
		t.Fatal(err)
	}
	if abs != r.Path() {
		t.Fatalf("Abs(.) = %q, want %q", abs, r.Path())
	}
}

func TestWalkFindsFiles(t *testing.T) {
	r, dir := mustRoot(t)
	if err := os.WriteFile(filepath.Join(dir, "hello.txt"), []byte("hi\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	var found []string
	if err := r.Walk(".", func(rel string, info os.FileInfo) error {
		found = append(found, rel)
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	if len(found) != 1 || found[0] != "hello.txt" {
		t.Fatalf("walk found %v", found)
	}
}

func TestReadFileWithHash(t *testing.T) {
	r, _ := mustRoot(t)
	if err := r.WriteFileAtomic("a.txt", []byte("hello\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	data, truncated, sha, size, unavailable, err := r.ReadFileWithHash("a.txt", 1024)
	if err != nil {
		t.Fatal(err)
	}
	if string(data) != "hello\n" || truncated || unavailable {
		t.Fatalf("data=%q truncated=%v unavailable=%v", data, truncated, unavailable)
	}
	if size != 6 {
		t.Fatalf("size = %d", size)
	}
	if sha != "5891b5b522d5df086d0ff0b110fbd9d21bb4fc7163af34d08286a2e846f6be03" {
		t.Fatalf("sha = %s", sha)
	}
	window, truncated, _, _, _, err := r.ReadFileWithHash("a.txt", 2)
	if err != nil {
		t.Fatal(err)
	}
	if !truncated || string(window) != "he" {
		t.Fatalf("window = %q truncated=%v", window, truncated)
	}
}

func TestWriteFileAtomicNoReplace(t *testing.T) {
	r, _ := mustRoot(t)
	if err := r.WriteFileAtomicNoReplace("a.txt", []byte("first"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := r.WriteFileAtomicNoReplace("a.txt", []byte("second"), 0o600); !IsCode(err, "file_exists") {
		t.Fatalf("second create error = %v", err)
	}
	data, _, err := r.ReadFile("a.txt", 1024)
	if err != nil || string(data) != "first" {
		t.Fatalf("content = %q err=%v", data, err)
	}
}

func TestRemoveFile(t *testing.T) {
	r, dir := mustRoot(t)
	if err := r.WriteFileAtomic("a.txt", []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := r.RemoveFile("a.txt"); err != nil {
		t.Fatal(err)
	}
	if _, _, err := r.ReadFile("a.txt", 1024); !IsCode(err, "path_not_found") {
		t.Fatalf("read after remove = %v", err)
	}
	if err := os.Mkdir(filepath.Join(dir, "sub"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := r.RemoveFile("sub"); !IsCode(err, "not_a_regular_file") {
		t.Fatalf("remove dir = %v", err)
	}
	if err := os.Symlink(filepath.Join(dir, "a.txt"), filepath.Join(dir, "link")); err != nil {
		t.Fatal(err)
	}
	if err := r.RemoveFile("link"); !IsCode(err, "symlink_not_allowed") {
		t.Fatalf("remove symlink = %v", err)
	}
}
