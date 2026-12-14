// Package state persists the per-connection working directory and exported
// environment in a 0600 file under ~/.local/state/ph-agent-hub/.
package state

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"time"

	"golang.org/x/sys/unix"
)

const (
	stateVersion  = 1
	maxStateBytes = 64 * 1024
	maxEnvEntries = 128
	maxEnvValue   = 32 * 1024
	stateFilePerm = 0o600
	stateDirPerm  = 0o700
)

// State is the on-disk shape. It deliberately contains no secret material by
// default: RedactEnv removes secret-looking names before a save.
type State struct {
	Version   int               `json:"version"`
	Cwd       string            `json:"cwd"`
	Env       map[string]string `json:"env"`
	UpdatedAt time.Time         `json:"updated_at"`
}

// Store is one connection/user state slot.
type Store struct {
	Dir  string
	Key  string
	Root string
	// DefaultCwd (Issue #711) is the directory a reset state starts in and
	// the directory a saved cwd falls back to.  It is the session workspace
	// inside Root; empty means Root itself.
	DefaultCwd string
}

// defaultCwd returns the directory a reset state starts in.
func (s *Store) defaultCwd() string {
	if s.DefaultCwd != "" && Within(s.Root, s.DefaultCwd) {
		return s.DefaultCwd
	}
	return s.Root
}

var keyRe = regexp.MustCompile(`^[A-Za-z0-9_-]{1,64}$`)

var secretRe = regexp.MustCompile(`(?i)(secret|token|passw|api[_-]?key|private[_-]?key|credential|cookie|auth)`)

var reservedExact = map[string]bool{
	"PWD": true, "OLDPWD": true, "SHLVL": true, "_": true,
	"HOME": true, "USER": true, "LOGNAME": true, "SHELL": true,
	"TERM": true, "TMPDIR": true, "LANG": true, "LC_ALL": true,
	"PAGER": true, "GIT_PAGER": true, "GIT_TERMINAL_PROMPT": true,
	"NO_COLOR": true, "CLICOLOR": true, "CLICOLOR_FORCE": true,
	"PHUB_COMMAND": true, "PHUB_CWD": true,
}

// DefaultDir returns the per-user helper state directory.
func DefaultDir() (string, error) {
	if xdg := os.Getenv("XDG_STATE_HOME"); xdg != "" {
		return filepath.Join(xdg, "ph-agent-hub"), nil
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return "", err
	}
	return filepath.Join(home, ".local", "state", "ph-agent-hub"), nil
}

// NewStore validates the state key and returns a store.
func NewStore(dir, key, root string) (*Store, error) {
	if dir == "" {
		return nil, errors.New("empty state directory")
	}
	if key == "" {
		key = "default"
	}
	if !keyRe.MatchString(key) {
		return nil, fmt.Errorf("invalid state key %q", key)
	}
	return &Store{Dir: dir, Key: key, Root: root}, nil
}

// FilePath is the state file for this store.
func (s *Store) FilePath() string {
	return filepath.Join(s.Dir, "state-"+s.Key+".json")
}

func (s *Store) lockPath() string {
	return filepath.Join(s.Dir, "state-"+s.Key+".lock")
}

// NewState returns a reset state rooted at root.
func NewState(root string) *State {
	return &State{
		Version:   stateVersion,
		Cwd:       root,
		Env:       map[string]string{},
		UpdatedAt: time.Now().UTC(),
	}
}

// Load reads the state file. A missing, corrupt, oversized, or root-escaping
// state is reset instead of failing the helper (the workspace still works).
func (s *Store) Load() *State {
	st := NewState(s.defaultCwd())
	f, err := os.Open(s.FilePath())
	if err != nil {
		return st
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, maxStateBytes+1))
	if err != nil || len(data) > maxStateBytes {
		return st
	}
	var loaded State
	if err := json.Unmarshal(data, &loaded); err != nil {
		return st
	}
	if loaded.Version != stateVersion {
		return st
	}
	if loaded.Cwd != "" && Within(s.Root, loaded.Cwd) {
		st.Cwd = loaded.Cwd
	}
	st.Env = RedactEnv(loaded.Env)
	return st
}

// Save writes the state atomically under an exclusive lock.
func (s *Store) Save(st *State) error {
	if st == nil {
		return errors.New("nil state")
	}
	if err := os.MkdirAll(s.Dir, stateDirPerm); err != nil {
		return err
	}
	if err := os.Chmod(s.Dir, stateDirPerm); err != nil {
		return err
	}
	lock, err := os.OpenFile(s.lockPath(), os.O_CREATE|os.O_RDWR, stateFilePerm)
	if err != nil {
		return err
	}
	defer lock.Close()
	if err := unix.Flock(int(lock.Fd()), unix.LOCK_EX); err != nil {
		return err
	}
	defer func() { _ = unix.Flock(int(lock.Fd()), unix.LOCK_UN) }()

	st.Version = stateVersion
	st.Env = RedactEnv(st.Env)
	st.UpdatedAt = time.Now().UTC()
	if st.Cwd == "" || !Within(s.Root, st.Cwd) {
		st.Cwd = s.defaultCwd()
	}
	data, err := json.Marshal(st)
	if err != nil {
		return err
	}
	if len(data) > maxStateBytes {
		return fmt.Errorf("state file too large: %d bytes", len(data))
	}
	tmp, err := os.CreateTemp(s.Dir, ".state-*.tmp")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	defer func() { _ = os.Remove(tmpName) }()
	if err := tmp.Chmod(stateFilePerm); err != nil {
		tmp.Close()
		return err
	}
	if _, err := tmp.Write(data); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Sync(); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := os.Rename(tmpName, s.FilePath()); err != nil {
		return err
	}
	if dir, err := os.Open(s.Dir); err == nil {
		_ = dir.Sync()
		_ = dir.Close()
	}
	return nil
}

// RedactEnv keeps only user-exported variables, strips reserved/secret names,
// and enforces the per-value and total caps.
func RedactEnv(env map[string]string) map[string]string {
	out := make(map[string]string, len(env))
	total := 0
	for k, v := range env {
		if !validEnvName(k) || reservedExact[k] || strings.HasPrefix(k, "PHUB_") ||
			strings.HasPrefix(k, "SSH_") || secretRe.MatchString(k) {
			continue
		}
		if len(v) > maxEnvValue {
			v = v[:maxEnvValue]
		}
		if total+len(k)+len(v) > maxStateBytes {
			break
		}
		out[k] = v
		total += len(k) + len(v)
		if len(out) >= maxEnvEntries {
			break
		}
	}
	return out
}

// MergeEnv returns base overlaid by extra. extra wins.
func MergeEnv(base, extra map[string]string) map[string]string {
	out := make(map[string]string, len(base)+len(extra))
	for k, v := range base {
		out[k] = v
	}
	for k, v := range extra {
		out[k] = v
	}
	return out
}

// SortedKeys is useful for deterministic logs/tests.
func SortedKeys(env map[string]string) []string {
	keys := make([]string, 0, len(env))
	for k := range env {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}

func validEnvName(k string) bool {
	if k == "" {
		return false
	}
	for i, r := range k {
		if r == '=' || r == 0 {
			return false
		}
		if i == 0 {
			if !(r == '_' || (r >= 'A' && r <= 'Z') || (r >= 'a' && r <= 'z')) {
				return false
			}
			continue
		}
		if !(r == '_' || (r >= 'A' && r <= 'Z') || (r >= 'a' && r <= 'z') || (r >= '0' && r <= '9')) {
			return false
		}
	}
	return true
}

// Within reports whether p is root or inside root.
func Within(root, p string) bool {
	if root == "" || p == "" {
		return false
	}
	root = filepath.Clean(root)
	p = filepath.Clean(p)
	if p == root {
		return true
	}
	rel, err := filepath.Rel(root, p)
	if err != nil {
		return false
	}
	return rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator)) && !filepath.IsAbs(rel)
}
