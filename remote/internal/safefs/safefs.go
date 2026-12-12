//go:build linux

// Package safefs confines every file operation to one connection root.
//
// Paths supplied by the model are always relative and are resolved with
// openat2(RESOLVE_BENEATH|RESOLVE_NO_SYMLINKS) from an already-open root
// directory. Absolute paths and ".." components are refused by name; symlink
// swaps cannot escape the root (and, with RESOLVE_NO_SYMLINKS, cannot be
// followed at all).
package safefs

import (
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"os"
	"path"
	"path/filepath"
	"strings"
	"time"

	"golang.org/x/sys/unix"
)

const (
	// MaxReadBytes is the default per-call read budget.
	MaxReadBytes = 4 * 1024 * 1024
	// MaxWriteBytes is the maximum content a single write_file call accepts.
	MaxWriteBytes = 16 * 1024 * 1024
	// MaxHashBytes bounds full-file hashing. A larger file still reads, but
	// cannot supply the pre-image hash an edit requires.
	MaxHashBytes = 64 * 1024 * 1024
)

// Error is a named, model-safe filesystem error.
type Error struct {
	Code    string
	Message string
}

func (e *Error) Error() string {
	if e.Message == "" {
		return e.Code
	}
	return e.Code + ": " + e.Message
}

func pathErr(code, format string, args ...any) *Error {
	return &Error{Code: code, Message: fmt.Sprintf(format, args...)}
}

// CodeOf returns the named code of err, or "".
func CodeOf(err error) string {
	var e *Error
	if errors.As(err, &e) {
		return e.Code
	}
	return ""
}

// IsCode reports whether err carries code.
func IsCode(err error, code string) bool {
	return CodeOf(err) == code
}

// Root is an open connection root.
type Root struct {
	path string
	fd   int
}

// Open canonicalises root, verifies it is a directory, and opens it O_PATH.
func Open(root string) (*Root, error) {
	if root == "" {
		return nil, pathErr("root_unavailable", "empty root path")
	}
	abs, err := filepath.Abs(root)
	if err != nil {
		return nil, pathErr("root_unavailable", "cannot resolve root: %v", err)
	}
	real, err := filepath.EvalSymlinks(abs)
	if err != nil {
		return nil, pathErr("root_unavailable", "cannot resolve root: %v", err)
	}
	info, err := os.Stat(real)
	if err != nil {
		return nil, pathErr("root_unavailable", "cannot stat root: %v", err)
	}
	if !info.IsDir() {
		return nil, pathErr("root_unavailable", "root is not a directory")
	}
	fd, err := unix.Open(real, unix.O_PATH|unix.O_DIRECTORY|unix.O_CLOEXEC, 0)
	if err != nil {
		return nil, mapErr(err, ".")
	}
	return &Root{path: real, fd: fd}, nil
}

// Close releases the root descriptor.
func (r *Root) Close() error {
	if r == nil || r.fd < 0 {
		return nil
	}
	err := unix.Close(r.fd)
	r.fd = -1
	return err
}

// Path returns the canonical root path (trusted input from the hub).
func (r *Root) Path() string { return r.path }

// cleanRel normalises a model-supplied relative path.
func cleanRel(rel string, allowDot bool) (string, error) {
	if rel == "" {
		return "", pathErr("path_not_found", "empty path")
	}
	if strings.ContainsRune(rel, 0) {
		return "", pathErr("path_not_allowed", "path contains NUL")
	}
	if path.IsAbs(rel) || strings.HasPrefix(rel, "/") {
		return "", pathErr("absolute_path_not_allowed", "absolute paths are not allowed: %s", rel)
	}
	clean := path.Clean(rel)
	if clean == "." {
		if allowDot {
			return ".", nil
		}
		return "", pathErr("path_not_found", "path is empty")
	}
	if clean == ".." || strings.HasPrefix(clean, "../") {
		return "", pathErr("path_traversal", "path escapes the workspace root: %s", rel)
	}
	return clean, nil
}

func splitParent(rel string) (dir, base string) {
	if i := strings.LastIndexByte(rel, '/'); i >= 0 {
		return rel[:i], rel[i+1:]
	}
	return ".", rel
}

func mapErr(err error, rel string) *Error {
	switch {
	case errors.Is(err, unix.EXDEV):
		return pathErr("path_traversal", "path escapes the workspace root: %s", rel)
	case errors.Is(err, unix.ELOOP):
		return pathErr("symlink_not_allowed", "symlinks are not allowed: %s", rel)
	case errors.Is(err, unix.ENOENT):
		return pathErr("path_not_found", "path does not exist: %s", rel)
	case errors.Is(err, unix.EACCES), errors.Is(err, unix.EPERM):
		return pathErr("path_permission_denied", "permission denied: %s", rel)
	case errors.Is(err, unix.ENOTDIR), errors.Is(err, unix.EISDIR):
		return pathErr("path_not_allowed", "not a file or directory as expected: %s", rel)
	case errors.Is(err, unix.ENAMETOOLONG):
		return pathErr("path_not_allowed", "path is too long: %s", rel)
	case errors.Is(err, unix.ENOSYS), errors.Is(err, unix.EINVAL):
		return pathErr("path_not_allowed", "openat2 is not available: %s", rel)
	default:
		return pathErr("path_not_allowed", "cannot access %s: %v", rel, err)
	}
}

func openHow(flags int, perm os.FileMode, write bool) *unix.OpenHow {
	f := uint64(flags) | unix.O_CLOEXEC
	if !write {
		f |= unix.O_NOFOLLOW
	}
	return &unix.OpenHow{
		Flags:   f,
		Mode:    uint64(perm.Perm()),
		Resolve: uint64(unix.RESOLVE_BENEATH | unix.RESOLVE_NO_SYMLINKS),
	}
}

// OpenFile opens rel O_RDONLY or with the supplied flags.
func (r *Root) OpenFile(rel string, flags int, perm os.FileMode) (*os.File, error) {
	clean, err := cleanRel(rel, false)
	if err != nil {
		return nil, err
	}
	fd, err := unix.Openat2(r.fd, clean, openHow(flags, perm, flags&(unix.O_WRONLY|unix.O_RDWR|unix.O_CREAT) != 0))
	if err != nil {
		return nil, mapErr(err, clean)
	}
	return os.NewFile(uintptr(fd), clean), nil
}

// OpenDir opens rel as a readable directory.
func (r *Root) OpenDir(rel string) (*os.File, error) {
	clean, err := cleanRel(rel, true)
	if err != nil {
		return nil, err
	}
	fd, err := unix.Openat2(r.fd, clean, &unix.OpenHow{
		Flags:   unix.O_RDONLY | unix.O_DIRECTORY | unix.O_CLOEXEC,
		Resolve: uint64(unix.RESOLVE_BENEATH | unix.RESOLVE_NO_SYMLINKS),
	})
	if err != nil {
		return nil, mapErr(err, clean)
	}
	return os.NewFile(uintptr(fd), clean), nil
}

// OpenDirRaw opens a directory fd for dirfd-relative operations.
func (r *Root) OpenDirRaw(rel string) (int, error) {
	clean, err := cleanRel(rel, true)
	if err != nil {
		return -1, err
	}
	fd, err := unix.Openat2(r.fd, clean, &unix.OpenHow{
		Flags:   unix.O_RDONLY | unix.O_DIRECTORY | unix.O_CLOEXEC,
		Resolve: uint64(unix.RESOLVE_BENEATH | unix.RESOLVE_NO_SYMLINKS),
	})
	if err != nil {
		return -1, mapErr(err, clean)
	}
	return fd, nil
}

// Stat follows no symlinks and returns metadata for rel.
func (r *Root) Stat(rel string) (os.FileInfo, error) {
	clean, err := cleanRel(rel, false)
	if err != nil {
		return nil, err
	}
	f, err := r.OpenFile(clean, unix.O_RDONLY, 0)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return nil, mapErr(err, clean)
	}
	return info, nil
}

// Lstat returns metadata without following a final symlink.
func (r *Root) Lstat(rel string) (os.FileInfo, error) {
	clean, err := cleanRel(rel, false)
	if err != nil {
		return nil, err
	}
	dir, base := splitParent(clean)
	dfd, err := r.OpenDirRaw(dir)
	if err != nil {
		return nil, err
	}
	defer unix.Close(dfd)
	var st unix.Stat_t
	if err := unix.Fstatat(dfd, base, &st, unix.AT_SYMLINK_NOFOLLOW); err != nil {
		return nil, mapErr(err, clean)
	}
	return &fileInfo{name: base, st: st}, nil
}

// ReadFile reads at most max bytes. The bool reports truncation.
func (r *Root) ReadFile(rel string, max int64) ([]byte, bool, error) {
	if max <= 0 || max > MaxReadBytes {
		max = MaxReadBytes
	}
	return r.ReadFileLimit(rel, max)
}

// ReadFileLimit reads at most max bytes, up to MaxWriteBytes. It is used by
// the editor primitives, which must see a whole file before rewriting it.
func (r *Root) ReadFileLimit(rel string, max int64) ([]byte, bool, error) {
	if max <= 0 || max > MaxWriteBytes {
		max = MaxWriteBytes
	}
	clean, err := cleanRel(rel, false)
	if err != nil {
		return nil, false, err
	}
	f, err := r.OpenFile(clean, unix.O_RDONLY, 0)
	if err != nil {
		return nil, false, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return nil, false, mapErr(err, clean)
	}
	if !info.Mode().IsRegular() {
		return nil, false, pathErr("not_a_regular_file", "not a regular file: %s", clean)
	}
	data, err := io.ReadAll(io.LimitReader(f, max+1))
	if err != nil {
		return nil, false, mapErr(err, clean)
	}
	if int64(len(data)) > max {
		return data[:max], true, nil
	}
	return data, false, nil
}

// ReadFileWithHash reads a window and hashes the whole file in one open. The
// hash is empty when the file exceeds MaxHashBytes; hashUnavailable says why.
func (r *Root) ReadFileWithHash(rel string, max int64) (data []byte, truncated bool, sha string, size int64, hashUnavailable bool, err error) {
	if max <= 0 || max > MaxReadBytes {
		max = MaxReadBytes
	}
	clean, err := cleanRel(rel, false)
	if err != nil {
		return nil, false, "", 0, false, err
	}
	f, err := r.OpenFile(clean, unix.O_RDONLY, 0)
	if err != nil {
		return nil, false, "", 0, false, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return nil, false, "", 0, false, mapErr(err, clean)
	}
	if !info.Mode().IsRegular() {
		return nil, false, "", info.Size(), false, pathErr("not_a_regular_file", "not a regular file: %s", clean)
	}
	size = info.Size()
	data, err = io.ReadAll(io.LimitReader(f, max+1))
	if err != nil {
		return nil, false, "", size, false, mapErr(err, clean)
	}
	if int64(len(data)) > max {
		data = data[:max]
		truncated = true
	}
	if size > MaxHashBytes {
		return data, truncated, "", size, true, nil
	}
	h := sha256.New()
	if _, err := f.Seek(0, io.SeekStart); err != nil {
		return nil, false, "", size, false, mapErr(err, clean)
	}
	if _, err := io.Copy(h, f); err != nil {
		return nil, false, "", size, false, mapErr(err, clean)
	}
	return data, truncated, hex.EncodeToString(h.Sum(nil)), size, false, nil
}

// HashFile returns the SHA-256 of the whole file. Files above MaxHashBytes are
// refused rather than silently hashed partially.
func (r *Root) HashFile(rel string) (string, int64, error) {
	clean, err := cleanRel(rel, false)
	if err != nil {
		return "", 0, err
	}
	f, err := r.OpenFile(clean, unix.O_RDONLY, 0)
	if err != nil {
		return "", 0, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return "", 0, mapErr(err, clean)
	}
	if !info.Mode().IsRegular() {
		return "", info.Size(), pathErr("not_a_regular_file", "not a regular file: %s", clean)
	}
	if info.Size() > MaxHashBytes {
		return "", info.Size(), pathErr("hash_unavailable", "file is too large to hash: %s", clean)
	}
	h := sha256.New()
	if _, err := io.Copy(h, f); err != nil {
		return "", info.Size(), mapErr(err, clean)
	}
	return hex.EncodeToString(h.Sum(nil)), info.Size(), nil
}

// WriteFileAtomic writes data to rel through a 0600 temp file and rename.
func (r *Root) WriteFileAtomic(rel string, data []byte, perm os.FileMode) error {
	return r.writeFileAtomic(rel, data, perm, false)
}

// WriteFileAtomicNoReplace creates rel only when it does not already exist.
// A concurrent creator makes the rename fail instead of being overwritten.
func (r *Root) WriteFileAtomicNoReplace(rel string, data []byte, perm os.FileMode) error {
	return r.writeFileAtomic(rel, data, perm, true)
}

func (r *Root) writeFileAtomic(rel string, data []byte, perm os.FileMode, noReplace bool) error {
	if len(data) > MaxWriteBytes {
		return pathErr("content_too_large", "content exceeds %d bytes", MaxWriteBytes)
	}
	clean, err := cleanRel(rel, false)
	if err != nil {
		return err
	}
	dir, base := splitParent(clean)
	dfd, err := r.OpenDirRaw(dir)
	if err != nil {
		return err
	}
	defer unix.Close(dfd)
	if err := r.rejectTarget(dfd, base, clean); err != nil {
		return err
	}
	if noReplace {
		if _, err := r.Lstat(clean); err == nil {
			return pathErr("file_exists", "file already exists: %s", clean)
		} else if !IsCode(err, "path_not_found") {
			return err
		}
	}
	suffix := make([]byte, 8)
	if _, err := rand.Read(suffix); err != nil {
		return pathErr("path_not_allowed", "cannot generate temp name")
	}
	tmp := "." + base + ".phub-tmp-" + hex.EncodeToString(suffix)
	fd, err := unix.Openat2(dfd, tmp, &unix.OpenHow{
		Flags:   unix.O_CREAT | unix.O_EXCL | unix.O_WRONLY | unix.O_CLOEXEC,
		Mode:    uint64(perm.Perm()),
		Resolve: uint64(unix.RESOLVE_BENEATH | unix.RESOLVE_NO_SYMLINKS),
	})
	if err != nil {
		return mapErr(err, clean)
	}
	f := os.NewFile(uintptr(fd), tmp)
	cleanup := true
	defer func() {
		if cleanup {
			_ = unix.Unlinkat(dfd, tmp, 0)
		}
	}()
	if _, err := f.Write(data); err != nil {
		f.Close()
		return mapErr(err, clean)
	}
	if err := f.Chmod(perm.Perm()); err != nil {
		f.Close()
		return mapErr(err, clean)
	}
	if err := f.Sync(); err != nil {
		f.Close()
		return mapErr(err, clean)
	}
	if err := f.Close(); err != nil {
		return mapErr(err, clean)
	}
	if noReplace {
		if err := unix.Renameat2(dfd, tmp, dfd, base, unix.RENAME_NOREPLACE); err != nil {
			if errors.Is(err, unix.EEXIST) {
				return pathErr("file_exists", "file already exists: %s", clean)
			}
			return mapErr(err, clean)
		}
	} else if err := unix.Renameat(dfd, tmp, dfd, base); err != nil {
		return mapErr(err, clean)
	}
	cleanup = false
	_ = unix.Fsync(dfd)
	return nil
}

// RemoveFile unlinks one regular file without following a symlink. The unlink
// itself is atomic; a directory or symlink target is refused.
func (r *Root) RemoveFile(rel string) error {
	clean, err := cleanRel(rel, false)
	if err != nil {
		return err
	}
	info, err := r.Lstat(clean)
	if err != nil {
		return err
	}
	if info.Mode()&os.ModeSymlink != 0 {
		return pathErr("symlink_not_allowed", "symlinks are not allowed: %s", clean)
	}
	if info.IsDir() {
		return pathErr("not_a_regular_file", "not a regular file: %s", clean)
	}
	if !info.Mode().IsRegular() {
		return pathErr("not_a_regular_file", "not a regular file: %s", clean)
	}
	dir, base := splitParent(clean)
	dfd, err := r.OpenDirRaw(dir)
	if err != nil {
		return err
	}
	defer unix.Close(dfd)
	if err := unix.Unlinkat(dfd, base, 0); err != nil {
		return mapErr(err, clean)
	}
	_ = unix.Fsync(dfd)
	return nil
}

func (r *Root) rejectTarget(dfd int, base, clean string) error {
	var st unix.Stat_t
	err := unix.Fstatat(dfd, base, &st, unix.AT_SYMLINK_NOFOLLOW)
	if err != nil {
		if errors.Is(err, unix.ENOENT) {
			return nil
		}
		return mapErr(err, clean)
	}
	switch st.Mode & unix.S_IFMT {
	case unix.S_IFLNK:
		return pathErr("symlink_not_allowed", "symlinks are not allowed: %s", clean)
	case unix.S_IFDIR:
		return pathErr("not_a_regular_file", "not a regular file: %s", clean)
	}
	return nil
}

// MkdirAll creates every missing component without following symlinks.
func (r *Root) MkdirAll(rel string, perm os.FileMode) error {
	clean, err := cleanRel(rel, true)
	if err != nil {
		return err
	}
	if clean == "." {
		return nil
	}
	cur := r.fd
	owned := false
	defer func() {
		if owned {
			_ = unix.Close(cur)
		}
	}()
	for _, part := range strings.Split(clean, "/") {
		fd, err := unix.Openat2(cur, part, &unix.OpenHow{
			Flags:   unix.O_RDONLY | unix.O_DIRECTORY | unix.O_CLOEXEC,
			Resolve: uint64(unix.RESOLVE_BENEATH | unix.RESOLVE_NO_SYMLINKS),
		})
		if err != nil {
			if !errors.Is(err, unix.ENOENT) {
				return mapErr(err, clean)
			}
			if err := unix.Mkdirat(cur, part, uint32(perm.Perm())); err != nil && !errors.Is(err, unix.EEXIST) {
				return mapErr(err, clean)
			}
			fd, err = unix.Openat2(cur, part, &unix.OpenHow{
				Flags:   unix.O_RDONLY | unix.O_DIRECTORY | unix.O_CLOEXEC,
				Resolve: uint64(unix.RESOLVE_BENEATH | unix.RESOLVE_NO_SYMLINKS),
			})
			if err != nil {
				return mapErr(err, clean)
			}
		}
		if owned {
			_ = unix.Close(cur)
		}
		cur = fd
		owned = true
	}
	return nil
}

// Abs validates that rel is an existing directory and returns its absolute
// path. The path is only usable for argv values (e.g. git -C); file access
// still goes through the rooted fd.
func (r *Root) Abs(rel string) (string, error) {
	f, err := r.OpenDir(rel)
	if err != nil {
		return "", err
	}
	defer f.Close()
	clean, _ := cleanRel(rel, true)
	if clean == "." {
		return r.path, nil
	}
	return filepath.Join(r.path, filepath.FromSlash(clean)), nil
}

// WalkFunc receives a regular file inside the root. Returning an error stops
// the walk.
type WalkFunc func(rel string, info os.FileInfo) error

var skipDirs = map[string]bool{
	".git": true, "node_modules": true, ".venv": true, "venv": true,
	"__pycache__": true, ".mypy_cache": true, ".pytest_cache": true,
}

// Walk visits regular files under rel without following symlinks.
func (r *Root) Walk(rel string, fn WalkFunc) error {
	clean, err := cleanRel(rel, true)
	if err != nil {
		return err
	}
	var walk func(dirRel string, depth int) error
	walk = func(dirRel string, depth int) error {
		if depth > 64 {
			return nil
		}
		dir, err := r.OpenDir(dirRel)
		if err != nil {
			return err
		}
		entries, err := dir.ReadDir(-1)
		_ = dir.Close()
		if err != nil {
			return mapErr(err, dirRel)
		}
		for _, entry := range entries {
			name := entry.Name()
			if name == "." || name == ".." {
				continue
			}
			child := name
			if dirRel != "." {
				child = path.Join(dirRel, name)
			}
			info, err := r.Lstat(child)
			if err != nil {
				continue
			}
			if info.Mode()&os.ModeSymlink != 0 {
				continue
			}
			if info.IsDir() {
				if skipDirs[name] {
					continue
				}
				if err := walk(child, depth+1); err != nil {
					return err
				}
				continue
			}
			if !info.Mode().IsRegular() {
				continue
			}
			if err := fn(child, info); err != nil {
				return err
			}
		}
		return nil
	}
	return walk(clean, 0)
}

type fileInfo struct {
	name string
	st   unix.Stat_t
}

func (f *fileInfo) Name() string { return f.name }
func (f *fileInfo) Size() int64  { return f.st.Size }
func (f *fileInfo) Mode() os.FileMode {
	m := os.FileMode(f.st.Mode & 0o777)
	switch f.st.Mode & unix.S_IFMT {
	case unix.S_IFDIR:
		m |= os.ModeDir
	case unix.S_IFLNK:
		m |= os.ModeSymlink
	case unix.S_IFIFO:
		m |= os.ModeNamedPipe
	case unix.S_IFSOCK:
		m |= os.ModeSocket
	case unix.S_IFCHR:
		m |= os.ModeDevice | os.ModeCharDevice
	case unix.S_IFBLK:
		m |= os.ModeDevice
	}
	return m
}
func (f *fileInfo) ModTime() time.Time { return time.Unix(f.st.Mtim.Sec, f.st.Mtim.Nsec) }
func (f *fileInfo) IsDir() bool        { return f.st.Mode&unix.S_IFMT == unix.S_IFDIR }
func (f *fileInfo) Sys() any           { return &f.st }
