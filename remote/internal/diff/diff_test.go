package diff

import (
	"strings"
	"testing"
)

func TestUnifiedUpdate(t *testing.T) {
	res := Unified("src/a.txt", []byte("one\ntwo\nthree\n"), []byte("one\nTWO\nthree\n"))
	if res.Omitted != "" {
		t.Fatalf("omitted = %q", res.Omitted)
	}
	if res.Additions != 1 || res.Deletions != 1 {
		t.Fatalf("counts = +%d/-%d, want +1/-1", res.Additions, res.Deletions)
	}
	for _, want := range []string{"--- a/src/a.txt", "+++ b/src/a.txt", "-two", "+TWO"} {
		if !strings.Contains(res.Text, want) {
			t.Fatalf("diff missing %q:\n%s", want, res.Text)
		}
	}
}

func TestUnifiedCreateAndDelete(t *testing.T) {
	create := Unified("new.txt", nil, []byte("hello\n"))
	if !strings.Contains(create.Text, "--- /dev/null") || create.Additions != 1 {
		t.Fatalf("create diff = %+v", create)
	}
	remove := Unified("gone.txt", []byte("bye\n"), nil)
	if !strings.Contains(remove.Text, "+++ /dev/null") || remove.Deletions != 1 {
		t.Fatalf("delete diff = %+v", remove)
	}
}

func TestUnifiedOmitted(t *testing.T) {
	if res := Unified("bin", []byte{0, 1, 2}, []byte{0, 3}); res.Omitted != "binary" {
		t.Fatalf("binary omitted = %q", res.Omitted)
	}
	large := make([]byte, MaxInputBytes+1)
	if res := Unified("large", large, nil); res.Omitted != "too_large" {
		t.Fatalf("large omitted = %q", res.Omitted)
	}
}

func TestUnifiedTruncated(t *testing.T) {
	before := strings.Repeat("old line\n", 20_000)
	after := strings.Repeat("new line\n", 20_000)
	res := Unified("big.txt", []byte(before), []byte(after))
	if res.Omitted != "" {
		t.Fatalf("omitted = %q", res.Omitted)
	}
	if !res.Truncated {
		t.Fatal("expected a truncated diff")
	}
	if len(res.Text) > MaxOutputBytes+64 {
		t.Fatalf("text length = %d", len(res.Text))
	}
	if res.Additions != 20_000 || res.Deletions != 20_000 {
		t.Fatalf("counts = +%d/-%d", res.Additions, res.Deletions)
	}
}
