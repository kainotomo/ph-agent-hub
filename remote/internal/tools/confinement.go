//go:build linux

// Package tools — Issue #705 confinement hint.
//
// A command running under the remote ruleset (internal/sandbox) can reach the
// network but has no credential to present: "gh issue close", "git push" or
// "npm publish" fail with a bare "permission denied" on a path outside the
// workspace root. Users read that as a chmod problem, admins as a bug; it is
// neither. This file turns the failure into one explanatory line appended to
// the tool result, so nobody has to rediscover the confinement rules.
package tools

import (
	"os"
	"path/filepath"
	"regexp"
	"strings"
)

// confinementNoteText is the line appended to a failed command's output. It is
// a note, never an error: the exit code, the output and the audit record stay
// exactly as the command produced them.
const confinementNoteText = "note: path is outside the workspace root (Landlock confinement, not file permissions); credentials must be supplied by the hub"

// networkNoteText is the line appended to a failed command whose output looks
// like a network denial or connection failure on a host that denies network
// access.
const networkNoteText = "note: network access is denied in this workspace (Landlock confinement), so commands cannot reach a remote; repository delivery must use the hub tools or run outside the agent"

var (
	// deniedRe matches the two errno spellings a denial can surface as.
	deniedRe = regexp.MustCompile(`(?i)permission denied|operation not permitted`)
	// networkDeniedRe matches a network denial or a connection failure.  A
	// bare "permission denied" is not enough: it must accompany a connect,
	// socket or network mention somewhere in the output.  The denial and the
	// network word may appear in either order and on different lines.
	networkDeniedRe = regexp.MustCompile(`(?is)` +
		`(?:permission denied|operation not permitted).*(?:connect|socket|network)` +
		`|(?:connect|socket|network).*(?:permission denied|operation not permitted)` +
		`|couldn't connect to server|failed to connect to|connection refused` +
		`|network is unreachable|temporary failure in name resolution|no route to host`)
	// pathRe captures an absolute or home-relative path. Only characters that
	// cannot start a path in free text are excluded, so a trailing ": " or
	// quote from the error message never ends up in the path. The tilde is a
	// prefix of its own: in "~/.ssh/id_rsa" a separator follows it directly.
	pathRe = regexp.MustCompile(`(?:^|[\s:("'=[<])((?:~/|~|/)[A-Za-z0-9._@%+~-]+(?:/[A-Za-z0-9._@%+~-]+)*/?)`)
)

// readablePrefixes are the absolute directories the ruleset grants read-only
// access to. A denial there is an ordinary OS permission problem, not a
// confinement symptom, so it gets no note.
var readablePrefixes = []string{
	"/usr/", "/bin/", "/sbin/", "/lib/", "/lib64/", "/proc/", "/dev/",
	"/etc/ssl/", "/etc/ca-certificates/", "/etc/ld.so.conf.d/", "/etc/profile.d/",
}

// readableFiles are the individual files the ruleset grants read-only access to.
var readableFiles = map[string]struct{}{
	"/etc/ld.so.cache":          {},
	"/etc/ld.so.conf":           {},
	"/etc/localtime":            {},
	"/etc/nsswitch.conf":        {},
	"/etc/passwd":               {},
	"/etc/group":                {},
	"/etc/hosts":                {},
	"/etc/resolv.conf":          {},
	"/etc/environment":          {},
	"/etc/profile":              {},
	"/etc/bash.bashrc":          {},
	"/etc/gitconfig":            {},
	"/etc/ca-certificates.conf": {},
}

// noteFor is confinementNote bound to this workspace root. It is the only entry
// point the exec and run_output tools use, and it tolerates a Deps without a
// root (as some tests build one).
func (d *Deps) noteFor(exitCode int, output string) string {
	if d.Root == nil {
		return ""
	}
	if note := confinementNote(exitCode, d.Root.Path(), output); note != "" {
		return note
	}
	if d.NetworkDenied {
		return networkConfinementNote(exitCode, output)
	}
	return ""
}

// networkConfinementNote returns "" or "\n" followed by networkNoteText.
//
// It fires only when the command failed, the output matches a network denial
// or connection failure pattern, and the note is not already present.  The
// filesystem confinement note takes precedence: noteFor checks it first and
// returns at most one note.
func networkConfinementNote(exitCode int, output string) string {
	if exitCode == 0 || output == "" {
		return ""
	}
	if strings.Contains(output, networkNoteText) {
		return ""
	}
	if !networkDeniedRe.MatchString(output) {
		return ""
	}
	return "\n" + networkNoteText
}

// confinementNote returns "" or "\n" followed by confinementNoteText.
//
// It fires only when the command failed, the output mentions a permission
// denial, and at least one path named on such a line lies outside the workspace
// root and outside everything the ruleset leaves readable. At most one note is
// returned per call, and it is never appended twice.
func confinementNote(exitCode int, root, output string) string {
	if exitCode == 0 || output == "" {
		return ""
	}
	if strings.Contains(output, confinementNoteText) {
		return ""
	}
	for _, line := range strings.Split(output, "\n") {
		if !deniedRe.MatchString(line) {
			continue
		}
		for _, match := range pathRe.FindAllStringSubmatch(line, -1) {
			if confined(match[1], root) {
				return "\n" + confinementNoteText
			}
		}
	}
	return ""
}

// confined reports whether path is a location the ruleset keeps out of reach.
func confined(path, root string) bool {
	if strings.HasPrefix(path, "~") {
		home, err := os.UserHomeDir()
		if err != nil {
			return false
		}
		path = filepath.Join(home, strings.TrimPrefix(path, "~"))
	}
	path = filepath.Clean(path)
	if !filepath.IsAbs(path) {
		return false
	}
	home, _ := os.UserHomeDir()
	if insidePath(path, root) || readablePath(path, home) {
		return false
	}
	return true
}

// insidePath reports whether path is root itself or one of its descendants.
func insidePath(path, root string) bool {
	if root == "" {
		return false
	}
	root = filepath.Clean(root)
	if path == root {
		return true
	}
	return strings.HasPrefix(path, root+string(filepath.Separator))
}

// readablePath reports whether the ruleset leaves path readable.
func readablePath(path, home string) bool {
	if _, ok := readableFiles[path]; ok {
		return true
	}
	for _, prefix := range readablePrefixes {
		if strings.HasPrefix(path, prefix) {
			return true
		}
	}
	if home == "" {
		return false
	}
	return insidePath(path, filepath.Join(home, ".local", "bin")) ||
		insidePath(path, filepath.Join(home, ".config", "git")) ||
		path == filepath.Join(home, ".gitconfig")
}
