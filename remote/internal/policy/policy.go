// Package policy is the phub-remote destructive-command policy.
//
// It is a governance layer, not a sandbox: the OS confinement (Landlock +
// rooted opens) remains the security boundary.  A command that matches any
// rule must carry a valid hub-issued approval token before the helper will
// execute it.
package policy

import (
	"regexp"
	"sort"
	"strings"
)

const (
	// Version identifies this rule set.  Bump it when rules change so the
	// approval token and audit payload can record the policy that applied.
	Version = "destructive_shell/v1"
	// MaxCommandChars bounds what a human can review in the approval UI.
	// A matched command longer than this is refused without execution.
	MaxCommandChars = 4096
)

// Finding is one matched rule.
type Finding struct {
	Rule  string `json:"rule"`
	Match string `json:"match"`
}

// Result is the outcome of scanning one command string.
type Result struct {
	Version  string    `json:"version"`
	Findings []Finding `json:"findings"`
	TooLong  bool      `json:"too_long,omitempty"`
}

// Destructive reports whether the command matched at least one rule.
func (r Result) Destructive() bool {
	return len(r.Findings) > 0
}

// ruleOrder is the deterministic order findings are reported in.
var ruleOrder = []string{
	"rm", "mv", "shred", "truncate", "dd", "mkfs", "fdisk", "parted",
	"mount", "umount", "kill", "pkill", "killall", "sudo", "su", "doas",
	"pkexec", "chmod", "chown", "chgrp", "setfacl", "git-push",
	"git-reset-hard", "git-clean", "find-delete", "package-install",
	"network",
}

// boundaryChars are the shell separators/quoting characters used to delimit
// a command word.  Go's regexp (RE2) has no lookaround, so we match an
// explicit boundary on both sides of a command name.
const boundaryChars = "\\s;&|(){}<>\"'"
const startBoundary = "(?:^|[" + boundaryChars + "])"
const endBoundary = "(?:$|[" + boundaryChars + "])"
const pathPrefix = "(?:[^" + boundaryChars + "]*/)?"

func commandPattern(name string) *regexp.Regexp {
	return regexp.MustCompile(startBoundary + pathPrefix + regexp.QuoteMeta(name) + endBoundary)
}

var (
	rmPattern       = commandPattern("rm")
	mvPattern       = commandPattern("mv")
	shredPattern    = commandPattern("shred")
	truncatePattern = commandPattern("truncate")
	ddPattern       = commandPattern("dd")
	mkfsPattern     = regexp.MustCompile(startBoundary + pathPrefix + `mkfs(?:\.[a-z0-9]+)?` + endBoundary)
	fdiskPattern    = commandPattern("fdisk")
	partedPattern   = commandPattern("parted")
	mountPattern    = commandPattern("mount")
	umountPattern   = commandPattern("umount")
	killPattern     = commandPattern("kill")
	pkillPattern    = commandPattern("pkill")
	killallPattern  = commandPattern("killall")
	sudoPattern     = commandPattern("sudo")
	suPattern       = commandPattern("su")
	doasPattern     = commandPattern("doas")
	pkexecPattern   = commandPattern("pkexec")
	chmodPattern    = commandPattern("chmod")
	chownPattern    = commandPattern("chown")
	chgrpPattern    = commandPattern("chgrp")
	setfaclPattern  = commandPattern("setfacl")

	gitPushPattern  = regexp.MustCompile(startBoundary + pathPrefix + `git\s+push` + endBoundary)
	gitResetPattern = regexp.MustCompile(startBoundary + pathPrefix + `git\s+reset\s+--hard` + endBoundary)
	gitCleanPattern = regexp.MustCompile(startBoundary + pathPrefix + `git\s+clean` + endBoundary)
	findDelete      = regexp.MustCompile(startBoundary + pathPrefix + `find\b[^\n]*\s-delete(?:\s|$)`)

	packagePattern = regexp.MustCompile(
		startBoundary + pathPrefix +
			`(?:apt|apt-get|dpkg|snap|yum|dnf|pacman|apk)(?:\s+-\S+)*\s+(?:install|upgrade|remove|purge|add|--?install|--?remove|-S|-i|-R)\b` +
			`|` + startBoundary + pathPrefix + `(?:pip|pip3)\s+install\b` +
			`|` + startBoundary + pathPrefix + `(?:npm|pnpm|yarn)\s+(?:install|add|remove|global)\b` +
			`|` + startBoundary + pathPrefix + `(?:gem|cargo|go)\s+install\b`,
	)
	networkPattern = regexp.MustCompile(
		startBoundary + pathPrefix +
			`(?:curl|wget|nc|netcat|ncat|ssh|scp|sftp|rsync|ftp|telnet)` + endBoundary,
	)

	// kill -0 is a read-only liveness probe, not a destructive command.
	killZeroPattern = regexp.MustCompile(startBoundary + pathPrefix + `kill\s+-0(?:[0-9\s]|$)`)
)

type matcher func(line string) (string, bool)

func firstMatch(pattern *regexp.Regexp, line string) (string, bool) {
	match := pattern.FindString(line)
	if match == "" {
		return "", false
	}
	return match, true
}

func matchKill(line string) (string, bool) {
	match := killPattern.FindString(line)
	if match == "" {
		return "", false
	}
	// Skip only when every kill occurrence on this line is a `kill -0`
	// liveness probe.  The pattern above finds one; check the line's kill
	// words explicitly.
	allKills := killPattern.FindAllString(line, -1)
	zeroKills := killZeroPattern.FindAllString(line, -1)
	if len(allKills) > 0 && len(zeroKills) == len(allKills) {
		return "", false
	}
	return match, true
}

var matchers = map[string]matcher{
	"rm":              func(l string) (string, bool) { return firstMatch(rmPattern, l) },
	"mv":              func(l string) (string, bool) { return firstMatch(mvPattern, l) },
	"shred":           func(l string) (string, bool) { return firstMatch(shredPattern, l) },
	"truncate":        func(l string) (string, bool) { return firstMatch(truncatePattern, l) },
	"dd":              func(l string) (string, bool) { return firstMatch(ddPattern, l) },
	"mkfs":            func(l string) (string, bool) { return firstMatch(mkfsPattern, l) },
	"fdisk":           func(l string) (string, bool) { return firstMatch(fdiskPattern, l) },
	"parted":          func(l string) (string, bool) { return firstMatch(partedPattern, l) },
	"mount":           func(l string) (string, bool) { return firstMatch(mountPattern, l) },
	"umount":          func(l string) (string, bool) { return firstMatch(umountPattern, l) },
	"kill":            matchKill,
	"pkill":           func(l string) (string, bool) { return firstMatch(pkillPattern, l) },
	"killall":         func(l string) (string, bool) { return firstMatch(killallPattern, l) },
	"sudo":            func(l string) (string, bool) { return firstMatch(sudoPattern, l) },
	"su":              func(l string) (string, bool) { return firstMatch(suPattern, l) },
	"doas":            func(l string) (string, bool) { return firstMatch(doasPattern, l) },
	"pkexec":          func(l string) (string, bool) { return firstMatch(pkexecPattern, l) },
	"chmod":           func(l string) (string, bool) { return firstMatch(chmodPattern, l) },
	"chown":           func(l string) (string, bool) { return firstMatch(chownPattern, l) },
	"chgrp":           func(l string) (string, bool) { return firstMatch(chgrpPattern, l) },
	"setfacl":         func(l string) (string, bool) { return firstMatch(setfaclPattern, l) },
	"git-push":        func(l string) (string, bool) { return firstMatch(gitPushPattern, l) },
	"git-reset-hard":  func(l string) (string, bool) { return firstMatch(gitResetPattern, l) },
	"git-clean":       func(l string) (string, bool) { return firstMatch(gitCleanPattern, l) },
	"find-delete":     func(l string) (string, bool) { return firstMatch(findDelete, l) },
	"package-install": func(l string) (string, bool) { return firstMatch(packagePattern, l) },
	"network":         func(l string) (string, bool) { return firstMatch(networkPattern, l) },
}

// Check scans a raw shell command string and returns every matched rule.
func Check(command string) Result {
	findings := make([]Finding, 0, 4)
	seen := make(map[string]bool, len(ruleOrder))

	lines := strings.Split(command, "\n")
	for _, line := range lines {
		for _, rule := range ruleOrder {
			if seen[rule] {
				continue
			}
			match, ok := matchers[rule](line)
			if !ok {
				continue
			}
			match = strings.TrimSpace(match)
			if len(match) > 120 {
				match = match[:120]
			}
			findings = append(findings, Finding{Rule: rule, Match: match})
			seen[rule] = true
		}
	}

	sort.SliceStable(findings, func(i, j int) bool {
		return ruleIndex(findings[i].Rule) < ruleIndex(findings[j].Rule)
	})

	return Result{
		Version:  Version,
		Findings: findings,
		TooLong:  len(command) > MaxCommandChars && len(findings) > 0,
	}
}

func ruleIndex(rule string) int {
	for i, candidate := range ruleOrder {
		if candidate == rule {
			return i
		}
	}
	return len(ruleOrder)
}
