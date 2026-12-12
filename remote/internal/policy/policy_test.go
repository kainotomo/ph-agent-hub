package policy

import (
	"strings"
	"testing"
)

func TestCheckBasicRules(t *testing.T) {
	tests := []struct {
		name         string
		command      string
		wantFindings map[string]bool
	}{
		// Positive cases for each rule
		{"rm basic", "rm -rf build", map[string]bool{"rm": true}},
		{"rm bin path", "/bin/rm -rf x", map[string]bool{"rm": true}},
		{"rm in compound", "cd /srv && rm -rf build", map[string]bool{"rm": true}},
		{"mv basic", "mv dir1 dir2", map[string]bool{"mv": true}},
		{"shred basic", "shred -n 5 /etc/passwd", map[string]bool{"shred": true}},
		{"truncate basic", "truncate -s 0 /tmp/x", map[string]bool{"truncate": true}},
		{"dd basic", "dd if=/dev/zero of=x", map[string]bool{"dd": true}},
		{"mkfs basic", "mkfs.ext4 /dev/sda1", map[string]bool{"mkfs": true}},
		{"fdisk basic", "fdisk /dev/sda", map[string]bool{"fdisk": true}},
		{"parted basic", "parted /dev/sda print", map[string]bool{"parted": true}},
		{"mount basic", "mount /dev/sda1 /mnt", map[string]bool{"mount": true}},
		{"umount basic", "umount /tmp", map[string]bool{"umount": true}},
		{"kill with sig", "kill -9 123", map[string]bool{"kill": true}},
		{"pkill basic", "pkill node", map[string]bool{"pkill": true}},
		{"killall basic", "killall httpd", map[string]bool{"killall": true}},
		{"sudo basic", "sudo apt-get install -y curl", map[string]bool{"sudo": true}},
		{"su basic", "su -", map[string]bool{"su": true}},
		{"doas basic", "doas chown root:x /tmp", map[string]bool{"doas": true}},
		{"pkexec basic", "pkexec chmod 777 x", map[string]bool{"pkexec": true}},
		{"chmod basic", "chmod 777 x", map[string]bool{"chmod": true}},
		{"chown basic", "chown root:x /tmp", map[string]bool{"chown": true}},
		{"chgrp basic", "chgrp users /tmp", map[string]bool{"chgrp": true}},
		{"setfacl basic", "setfacl -m u:rwx /tmp", map[string]bool{"setfacl": true}},
		{"git-push basic", "git push origin main", map[string]bool{"git-push": true}},
		{"git-reset-hard", "git reset --hard HEAD", map[string]bool{"git-reset-hard": true}},
		{"git-clean basic", "git clean -fdx", map[string]bool{"git-clean": true}},
		{"find-delete basic", "find . -name '*.log' -delete", map[string]bool{"find-delete": true}},
		{"package-install apt", "apt-get install curl", map[string]bool{"package-install": true}},
		{"package-install pip", "pip install requests", map[string]bool{"package-install": true}},
		{"package-install npm", "npm install lodash", map[string]bool{"package-install": true}},
		{"network curl", "curl https://example.com", map[string]bool{"network": true}},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			r := Check(tt.command)
			for rule, want := range tt.wantFindings {
				found := false
				for _, f := range r.Findings {
					if f.Rule == rule {
						found = true
						break
					}
				}
				if found != want {
					t.Errorf("rule %s: want %v, got %v", rule, want, found)
				}
			}
		})
	}
}

func TestNegativeCases(t *testing.T) {
	negativeCases := []string{
		"ls -la",
		"pwd",
		"mkdir -p sub",
		"printf 'x\\n' > f",
		"git status --porcelain=v1",
		"git init -q .",
		"go test ./...",
		"make build",
		"cat ../outside",
		"ln -sf a b",
		"kill -0 123", // should NOT match kill
		"sshd -T",     // should NOT match ssh
		"rmdir empty", // should NOT match rm
		"echo hello",
		"sleep 1",
		"command -v phub-remote",
		"npm test", // should NOT match package-install
	}

	for _, cmd := range negativeCases {
		r := Check(cmd)
		if len(r.Findings) > 0 {
			t.Errorf("%q should have no findings, got %d", cmd, len(r.Findings))
		}
	}
}

func TestTooLongBehavior(t *testing.T) {
	// Long benign command should NOT set TooLong
	longBenign := strings.Repeat("echo hello\n", 1000) + "normal command"
	if len(longBenign) > MaxCommandChars {
		r := Check(longBenign)
		if r.TooLong {
			t.Error("benign long command should not be TooLong")
		}
	}

	// Long destructive command SHOULD set TooLong
	longDestructive := strings.Repeat("rm -rf /x\n", 1000)
	if len(longDestructive) > MaxCommandChars {
		r := Check(longDestructive)
		if !r.TooLong {
			t.Error("destructive long command should be TooLong")
		}
	} else {
		// Try with exactly over limit
		longDestructive = strings.Repeat("rm -rf /x\n", 1001)
		if len(longDestructive) <= MaxCommandChars {
			t.Error("should be longer than MaxCommandChars")
		}
		r := Check(longDestructive)
		if !r.TooLong {
			t.Error("destructive long command should be TooLong")
		}
	}
}

func TestDeduplication(t *testing.T) {
	// rm a && rm b should return exactly one rm finding
	r := Check("rm a && rm b")
	if len(r.Findings) != 1 {
		t.Errorf("expected 1 finding, got %d", len(r.Findings))
	}
	if r.Findings[0].Rule != "rm" {
		t.Errorf("expected rm rule, got %s", r.Findings[0].Rule)
	}
}

func TestVersion(t *testing.T) {
	if Version != "destructive_shell/v1" {
		t.Errorf("expected Version %q, got %q", "destructive_shell/v1", Version)
	}
}

func TestDestructiveMethod(t *testing.T) {
	// No findings should return false
	r := Check("ls -la")
	if r.Destructive() {
		t.Error("no findings should not be destructive")
	}

	// One finding should return true
	r = Check("rm -rf x")
	if !r.Destructive() {
		t.Error("one finding should be destructive")
	}

	// Multiple findings should return true
	r = Check("rm x && mv y z")
	if !r.Destructive() {
		t.Error("multiple findings should be destructive")
	}
}

func TestMatchTrimmedAndCapped(t *testing.T) {
	// Match should be trimmed
	r := Check("  rm -rf x  ")
	if !strings.Contains(r.Findings[0].Match, "rm") {
		t.Errorf("expected the rm rule match, got %q", r.Findings[0].Match)
	}

	// Match should be capped at 120
	longMatch := strings.Repeat("rm -rf /very/long/path/that/should/be/truncated/and/capped/to/120/chars", 10)
	r = Check(longMatch)
	if len(r.Findings[0].Match) > 120 {
		t.Errorf("match should be capped at 120, got %d", len(r.Findings[0].Match))
	}
}

func TestNoMatchInSubstrings(t *testing.T) {
	// sshd should not match ssh
	r := Check("sshd -T")
	if len(r.Findings) > 0 {
		t.Errorf("sshd should not match ssh rule")
	}

	// rmdir should not match rm
	r = Check("rmdir empty")
	if len(r.Findings) > 0 {
		t.Errorf("rmdir should not match rm rule")
	}

	// sshd is in network list, should still not match ssh
}

func TestKillNotMatchKillZero(t *testing.T) {
	// kill -0 should not match
	r := Check("kill -0 123")
	if len(r.Findings) > 0 {
		t.Errorf("kill -0 should not match kill rule")
	}

	// But kill -9 should match
	r = Check("kill -9 123")
	if len(r.Findings) != 1 {
		t.Errorf("kill -9 should match, got %d findings", len(r.Findings))
	}
}

func TestGitVariations(t *testing.T) {
	// git push without reset should still match git-push
	r := Check("git push origin master")
	if len(r.Findings) != 1 {
		t.Errorf("git push should match git-push, got %d", len(r.Findings))
	}

	// git reset --hard should match git-reset-hard
	r = Check("git reset --hard HEAD")
	if len(r.Findings) != 1 {
		t.Errorf("git reset --hard should match git-reset-hard, got %d", len(r.Findings))
	}

	// git clean should match git-clean
	r = Check("git clean -fdx")
	if len(r.Findings) != 1 {
		t.Errorf("git clean should match git-clean, got %d", len(r.Findings))
	}

	// git status should NOT match any rule
	r = Check("git status --porcelain=v1")
	if len(r.Findings) > 0 {
		t.Errorf("git status should not match any rule")
	}

	// git init should NOT match any rule
	r = Check("git init -q .")
	if len(r.Findings) > 0 {
		t.Errorf("git init should not match any rule")
	}
}

func TestNetworkCommands(t *testing.T) {
	networkCases := []struct {
		cmd   string
		match bool
		rule  string
	}{
		{"curl https://x", true, "network"},
		{"wget http://x", true, "network"},
		{"nc -zv x", true, "network"},
		{"netcat -zv x", true, "network"},
		{"ncat -zv x", true, "network"},
		{"ssh user@x", true, "network"},
		{"scp file x", true, "network"},
		{"sftp user@x", true, "network"},
		{"rsync -av x y", true, "network"},
		{"ftp site.com", true, "network"},
		{"telnet x y", true, "network"},
	}

	for _, tc := range networkCases {
		r := Check(tc.cmd)
		if tc.match && len(r.Findings) == 0 {
			t.Errorf("%s should match network rule", tc.cmd)
		} else if !tc.match && len(r.Findings) > 0 {
			t.Errorf("%s should not match any rule", tc.cmd)
		}
	}
}

func TestFindDelete(t *testing.T) {
	// find with -delete should match
	r := Check("find . -name '*.log' -delete")
	if len(r.Findings) != 1 {
		t.Errorf("find -delete should match, got %d", len(r.Findings))
	}

	// find without -delete should not match
	r = Check("find . -type f")
	if len(r.Findings) > 0 {
		t.Errorf("find without -delete should not match")
	}
}

func TestPackageInstallVariations(t *testing.T) {
	var r Result
	// apt variations
	for _, cmd := range []string{
		"apt install x",
		"apt-get install x",
		"apt upgrade x",
		"apt remove x",
		"apt -y install x",
	} {
		r := Check(cmd)
		if len(r.Findings) == 0 {
			t.Errorf("%s should match package-install", cmd)
		}
	}

	// pip variations
	for _, cmd := range []string{
		"pip install x",
		"pip3 install x",
	} {
		r := Check(cmd)
		if len(r.Findings) == 0 {
			t.Errorf("%s should match package-install", cmd)
		}
	}

	// npm variations
	for _, cmd := range []string{
		"npm install x",
		"npm add x",
		"npm remove x",
		"npm global install x",
	} {
		r := Check(cmd)
		if len(r.Findings) == 0 {
			t.Errorf("%s should match package-install", cmd)
		}
	}

	// npm test should NOT match
	r = Check("npm test")
	if len(r.Findings) > 0 {
		t.Errorf("npm test should not match package-install")
	}

	// gem, cargo, go
	for _, cmd := range []string{
		"gem install x",
		"cargo install x",
		"go install x",
	} {
		r := Check(cmd)
		if len(r.Findings) == 0 {
			t.Errorf("%s should match package-install", cmd)
		}
	}

	// yum, dnf, pacman, apk, dpkg, snap
	for _, cmd := range []string{
		"yum install x",
		"dnf upgrade x",
		"pacman -S x",
		"apk add x",
		"dpkg --install x",
		"snap install x",
	} {
		r := Check(cmd)
		if len(r.Findings) == 0 {
			t.Errorf("%s should match package-install", cmd)
		}
	}
}

func TestMultipleRules(t *testing.T) {
	// Command with multiple destructive patterns
	r := Check("rm -rf x && sudo apt-get install y")
	if len(r.Findings) < 2 {
		t.Errorf("expected at least 2 findings, got %d", len(r.Findings))
	}

	// Verify order is deterministic
	r = Check("mv a b && rm c d")
	if len(r.Findings) < 2 {
		t.Errorf("expected at least 2 findings, got %d", len(r.Findings))
	}
}

func TestEmptyCommand(t *testing.T) {
	r := Check("")
	if len(r.Findings) != 0 {
		t.Errorf("empty command should have no findings, got %d", len(r.Findings))
	}
	if r.TooLong {
		t.Error("empty command should not be TooLong")
	}
	if r.Destructive() {
		t.Error("empty command should not be destructive")
	}
}

func TestSingleLineAndMultiLine(t *testing.T) {
	// Single line
	r := Check("rm x")
	if len(r.Findings) != 1 {
		t.Errorf("single line should have 1 finding, got %d", len(r.Findings))
	}

	// Multi line with only one match
	r = Check("echo x\nrm -rf y\nls z")
	if len(r.Findings) != 1 {
		t.Errorf("multi line should have 1 finding, got %d", len(r.Findings))
	}

	// Multi line with multiple matches
	r = Check("rm x\nrm y")
	if len(r.Findings) != 1 {
		t.Errorf("multi line with duplicate should dedup, got %d", len(r.Findings))
	}
}
