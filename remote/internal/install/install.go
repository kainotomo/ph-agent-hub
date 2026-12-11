//go:build linux

// Package install implements the user-local install/uninstall commands.
package install

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/kainotomo/ph-agent-hub/remote/internal/state"
	"github.com/kainotomo/ph-agent-hub/remote/internal/version"
)

const (
	pathBlockStart = "# >>> phub-remote >>>"
	pathBlockEnd   = "# <<< phub-remote <<<"
)

// Receipt records what install wrote, so uninstall never deletes an unrelated
// binary.
type Receipt struct {
	Path        string    `json:"path"`
	Version     string    `json:"version"`
	SHA256      string    `json:"sha256"`
	InstalledAt time.Time `json:"installed_at"`
}

// Options configures install.
type Options struct {
	Prefix    string
	AddToPath bool
	Force     bool
}

// Result is returned to the CLI.
type Result struct {
	Path   string `json:"path"`
	SHA256 string `json:"sha256"`
}

// DefaultPrefix is ~/.local/bin.
func DefaultPrefix() (string, error) {
	home, err := os.UserHomeDir()
	if err != nil {
		return "", err
	}
	return filepath.Join(home, ".local", "bin"), nil
}

func receiptPath() (string, error) {
	dir, err := state.DefaultDir()
	if err != nil {
		return "", err
	}
	return filepath.Join(dir, "install.json"), nil
}

// Install copies the running binary to Options.Prefix and writes a receipt.
func Install(opts Options) (*Result, error) {
	prefix := opts.Prefix
	if prefix == "" {
		var err error
		prefix, err = DefaultPrefix()
		if err != nil {
			return nil, err
		}
	}
	prefix = filepath.Clean(prefix)
	if !filepath.IsAbs(prefix) {
		abs, err := filepath.Abs(prefix)
		if err != nil {
			return nil, err
		}
		prefix = abs
	}
	exe, err := os.Executable()
	if err != nil {
		return nil, err
	}
	if resolved, err := filepath.EvalSymlinks(exe); err == nil {
		exe = resolved
	}
	target := filepath.Join(prefix, "phub-remote")
	if filepath.Clean(exe) == filepath.Clean(target) {
		sum, err := sha256File(target)
		if err != nil {
			return nil, err
		}
		if err := writeReceipt(target, sum); err != nil {
			return nil, err
		}
		return &Result{Path: target, SHA256: sum}, nil
	}
	if err := os.MkdirAll(prefix, 0o755); err != nil {
		return nil, permissionError(err)
	}
	src, err := os.Open(exe)
	if err != nil {
		return nil, err
	}
	defer src.Close()
	tmp, err := os.CreateTemp(prefix, ".phub-remote-*")
	if err != nil {
		return nil, permissionError(err)
	}
	tmpName := tmp.Name()
	defer func() { _ = os.Remove(tmpName) }()
	if _, err := io.Copy(tmp, src); err != nil {
		tmp.Close()
		return nil, err
	}
	if err := tmp.Chmod(0o755); err != nil {
		tmp.Close()
		return nil, err
	}
	if err := tmp.Sync(); err != nil {
		tmp.Close()
		return nil, err
	}
	if err := tmp.Close(); err != nil {
		return nil, err
	}
	if err := os.Rename(tmpName, target); err != nil {
		return nil, permissionError(err)
	}
	sum, err := sha256File(target)
	if err != nil {
		return nil, err
	}
	if err := writeReceipt(target, sum); err != nil {
		return nil, err
	}
	if opts.AddToPath {
		if err := addPathBlock(prefix); err != nil {
			return nil, err
		}
	}
	return &Result{Path: target, SHA256: sum}, nil
}

// Uninstall removes the receipt-matching binary and optionally the state dir.
func Uninstall(purgeState bool, force bool) error {
	rp, err := receiptPath()
	if err != nil {
		return err
	}
	data, err := os.ReadFile(rp)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return &stateErr{code: "install_receipt_missing", message: "no install receipt found"}
		}
		return err
	}
	var rec Receipt
	if err := json.Unmarshal(data, &rec); err != nil {
		return &stateErr{code: "install_receipt_invalid", message: "install receipt is corrupt"}
	}
	if rec.Path != "" {
		sum, err := sha256File(rec.Path)
		switch {
		case err == nil && sum != rec.SHA256 && !force:
			return &stateErr{code: "install_receipt_mismatch", message: "installed binary changed; use --force"}
		case err == nil:
			if err := os.Remove(rec.Path); err != nil && !errors.Is(err, os.ErrNotExist) {
				return permissionError(err)
			}
		case errors.Is(err, os.ErrNotExist):
			// already gone
		default:
			return err
		}
		_ = removePathBlock(filepath.Dir(rec.Path))
	}
	_ = os.Remove(rp)
	if purgeState {
		dir, err := state.DefaultDir()
		if err != nil {
			return err
		}
		if err := os.RemoveAll(dir); err != nil {
			return permissionError(err)
		}
	}
	return nil
}

func writeReceipt(target, sum string) error {
	rp, err := receiptPath()
	if err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Dir(rp), 0o700); err != nil {
		return err
	}
	rec := Receipt{Path: target, Version: version.Version, SHA256: sum, InstalledAt: time.Now().UTC()}
	data, err := json.MarshalIndent(rec, "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(rp, data, 0o600)
}

func sha256File(path string) (string, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer f.Close()
	h := sha256.New()
	if _, err := io.Copy(h, f); err != nil {
		return "", err
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}

func profilePath() (string, error) {
	home, err := os.UserHomeDir()
	if err != nil {
		return "", err
	}
	return filepath.Join(home, ".profile"), nil
}

func addPathBlock(prefix string) error {
	p, err := profilePath()
	if err != nil {
		return err
	}
	data, _ := os.ReadFile(p)
	if strings.Contains(string(data), pathBlockStart) {
		return nil
	}
	block := fmt.Sprintf("\n%s\nexport PATH=%q:$PATH\n%s\n", pathBlockStart, prefix, pathBlockEnd)
	f, err := os.OpenFile(p, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o644)
	if err != nil {
		return permissionError(err)
	}
	defer f.Close()
	_, err = f.WriteString(block)
	return err
}

func removePathBlock(prefix string) error {
	p, err := profilePath()
	if err != nil {
		return err
	}
	data, err := os.ReadFile(p)
	if err != nil {
		return nil
	}
	lines := strings.Split(string(data), "\n")
	var out []string
	skip := false
	for _, line := range lines {
		switch {
		case strings.TrimSpace(line) == pathBlockStart:
			skip = true
		case strings.TrimSpace(line) == pathBlockEnd:
			skip = false
		case !skip:
			out = append(out, line)
		}
	}
	return os.WriteFile(p, []byte(strings.Join(out, "\n")), 0o644)
}

type stateErr struct {
	code    string
	message string
}

func (e *stateErr) Error() string { return e.code + ": " + e.message }

// Code returns the named error.
func (e *stateErr) Code() string { return e.code }

func permissionError(err error) error {
	if errors.Is(err, os.ErrPermission) {
		return &stateErr{code: "install_permission_denied", message: err.Error()}
	}
	return err
}
