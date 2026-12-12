// Package diff produces bounded unified diffs for reviewable file changes.
//
// It is deliberately small: the hub only needs a human-readable preview and
// line counts. Application never depends on the diff text, so an omitted or
// truncated diff can never change what is written.
package diff

import (
	"bytes"
	"strings"

	"github.com/pmezard/go-difflib/difflib"
)

const (
	// MaxInputBytes bounds each side before diffing. Larger files get no
	// preview (the caller refuses a reviewed change rather than showing a
	// partial picture).
	MaxInputBytes = 2 << 20
	// MaxOutputBytes bounds the returned diff text.
	MaxOutputBytes = 40 << 10
	// ContextLines is the number of unchanged lines around each hunk.
	ContextLines = 3
)

// Result is one bounded unified diff.
type Result struct {
	Text      string
	Additions int
	Deletions int
	Truncated bool
	Omitted   string // "binary", "too_large", or ""
}

// Unified diffs before and after for path. Empty sides render /dev/null.
func Unified(path string, before, after []byte) Result {
	if len(before) > MaxInputBytes || len(after) > MaxInputBytes {
		return Result{Omitted: "too_large"}
	}
	if bytes.IndexByte(before, 0) >= 0 || bytes.IndexByte(after, 0) >= 0 {
		return Result{Omitted: "binary"}
	}

	fromFile := "a/" + path
	toFile := "b/" + path
	if len(before) == 0 {
		fromFile = "/dev/null"
	}
	if len(after) == 0 {
		toFile = "/dev/null"
	}

	text, err := difflib.GetUnifiedDiffString(difflib.UnifiedDiff{
		A:        difflib.SplitLines(string(before)),
		B:        difflib.SplitLines(string(after)),
		FromFile: fromFile,
		ToFile:   toFile,
		Context:  ContextLines,
	})
	if err != nil {
		return Result{Omitted: "diff_error"}
	}

	additions, deletions := count(text)
	if len(text) > MaxOutputBytes {
		cut := text[:MaxOutputBytes]
		if i := strings.LastIndexByte(cut, '\n'); i >= 0 {
			cut = cut[:i+1]
		}
		text = cut + "... (diff truncated)\n"
		return Result{
			Text:      text,
			Additions: additions,
			Deletions: deletions,
			Truncated: true,
		}
	}
	return Result{Text: text, Additions: additions, Deletions: deletions}
}

func count(text string) (additions, deletions int) {
	for _, line := range strings.Split(text, "\n") {
		switch {
		case strings.HasPrefix(line, "+++"), strings.HasPrefix(line, "---"):
			continue
		case strings.HasPrefix(line, "+"):
			additions++
		case strings.HasPrefix(line, "-"):
			deletions++
		}
	}
	return additions, deletions
}
