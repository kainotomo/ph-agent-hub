//go:build linux

// Package sandbox applies the remote-side Landlock ruleset.
//
// The helper never falls back to "string checks only": if Landlock cannot be
// applied, Info.Available is false and the tool layer refuses every call with
// a named error.
package sandbox

import (
	"fmt"
	"os"
	"path/filepath"

	"github.com/landlock-lsm/go-landlock/landlock"
	"golang.org/x/sys/unix"
)

// Info is the applied sandbox state.
type Info struct {
	ABI           int
	Available     bool
	NetworkDenied bool
	NetworkNote   string
	// ReadOnly (Issue #711) reports whether the root was mounted read-only.
	ReadOnly bool
	ErrCode  string
	Detail   string
}

// Options configures the ruleset.
type Options struct {
	Root     string
	StateDir string
	StateTmp string
	Home     string
	// ReadOnlyRoot (Issue #711) makes the whole root readable but not
	// writable.  The helper's own state directories stay writable.
	ReadOnlyRoot bool
	DenyNetwork  bool
	// AllowCredentials (Issue #770) is the credential owner's trusted
	// agent shell opt-in: when true the ruleset also makes ~/.ssh and
	// ~/.config/gh readable (and ~/.ssh/known_hosts writable) so a git
	// push over SSH can authenticate.  Nothing else under $HOME is
	// granted.  The hub only passes this for a credential whose owner
	// turned the flag on and only for a session at full access.
	AllowCredentials bool
}

// DetectABI queries the kernel without creating a ruleset.
func DetectABI() (int, error) {
	r1, _, errno := unix.Syscall(unix.SYS_LANDLOCK_CREATE_RULESET, 0, 0, 1)
	if errno != 0 {
		return 0, fmt.Errorf("landlock_create_ruleset: %w", errno)
	}
	return int(r1), nil
}

func configForABI(abi int) landlock.Config {
	switch {
	case abi >= 11:
		return landlock.V11
	case abi == 10:
		return landlock.V10
	case abi == 9:
		return landlock.V9
	case abi == 8:
		return landlock.V8
	case abi == 7:
		return landlock.V7
	case abi == 6:
		return landlock.V6
	case abi == 5:
		return landlock.V5
	case abi == 4:
		return landlock.V4
	case abi == 3:
		return landlock.V3
	case abi == 2:
		return landlock.V2
	default:
		return landlock.V1
	}
}

// Apply installs the filesystem rules and, when requested, denies TCP (and,
// on ABI >= 10, UDP) network access.
func Apply(opts Options) Info {
	abi, err := DetectABI()
	info := Info{ABI: abi}
	if err != nil {
		info.ErrCode = "landlock_unavailable"
		info.Detail = err.Error()
		return info
	}
	if abi < 1 {
		info.ErrCode = "landlock_abi_too_low"
		info.Detail = "kernel Landlock ABI is 0"
		return info
	}

	rules := []landlock.Rule{
		landlock.RWDirs(opts.StateDir, opts.StateTmp),
		landlock.RODirs("/usr", "/bin", "/sbin", "/lib", "/lib64", "/usr/local").IgnoreIfMissing(),
		landlock.RODirs("/proc").IgnoreIfMissing(),
		landlock.RODirs("/dev").IgnoreIfMissing(),
		landlock.RWFiles("/dev/null", "/dev/zero", "/dev/urandom", "/dev/random").IgnoreIfMissing(),
		landlock.ROFiles(
			"/etc/ld.so.cache",
			"/etc/ld.so.conf",
			"/etc/localtime",
			"/etc/nsswitch.conf",
			"/etc/passwd",
			"/etc/group",
			"/etc/hosts",
			"/etc/resolv.conf",
			"/etc/environment",
			"/etc/profile",
			"/etc/bash.bashrc",
			"/etc/gitconfig",
			"/etc/ca-certificates.conf",
		).IgnoreIfMissing(),
		landlock.RODirs(
			"/etc/ssl",
			"/etc/ca-certificates",
			"/etc/ld.so.conf.d",
			"/etc/profile.d",
		).IgnoreIfMissing(),
	}
	info.ReadOnly = opts.ReadOnlyRoot
	if opts.Root != "" {
		if opts.ReadOnlyRoot {
			rules = append([]landlock.Rule{landlock.RODirs(opts.Root)}, rules...)
		} else {
			rules = append([]landlock.Rule{landlock.RWDirs(opts.Root)}, rules...)
		}
	}
	if opts.Home != "" {
		homeRules := []landlock.Rule{
			landlock.RODirs(filepath.Join(opts.Home, ".local", "bin")).IgnoreIfMissing(),
			landlock.RODirs(filepath.Join(opts.Home, ".config", "git")).IgnoreIfMissing(),
			landlock.ROFiles(filepath.Join(opts.Home, ".gitconfig")).IgnoreIfMissing(),
		}
		if opts.AllowCredentials {
			// Issue #770 — trusted agent shell.  Read-only access to the
			// SSH and gh configuration, plus a writable known_hosts so a
			// first connection can be recorded.  No other credential
			// store (~/.aws, ~/.netrc, ~/.config/gh/hosts.yml is inside
			// the read-only ~/.config/gh grant) is opened up here.
			homeRules = append(homeRules,
				landlock.RODirs(filepath.Join(opts.Home, ".ssh")).IgnoreIfMissing(),
				landlock.RODirs(filepath.Join(opts.Home, ".config", "gh")).IgnoreIfMissing(),
				landlock.RWFiles(filepath.Join(opts.Home, ".ssh", "known_hosts")).IgnoreIfMissing(),
			)
		}
		rules = append(rules, homeRules...)
	}

	if err := configForABI(abi).RestrictPaths(rules...); err != nil {
		info.ErrCode = "landlock_unavailable"
		info.Detail = err.Error()
		return info
	}
	info.Available = true

	if !opts.DenyNetwork {
		info.NetworkNote = "disabled by flag"
		return info
	}
	if abi < 4 {
		info.NetworkNote = "landlock ABI < 4; filesystem only"
		return info
	}
	if abi >= 10 {
		err = landlock.V10.RestrictNet()
	} else {
		err = landlock.V4.RestrictNet()
	}
	if err != nil {
		info.NetworkNote = "network deny failed: " + err.Error()
		return info
	}
	info.NetworkDenied = true
	return info
}

// HomeDir is a small helper for callers that want to build Options.Home.
func HomeDir() string {
	if h, err := os.UserHomeDir(); err == nil {
		return h
	}
	return ""
}
