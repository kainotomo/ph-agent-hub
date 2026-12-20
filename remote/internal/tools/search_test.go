//go:build linux

package tools

import (
	"context"
	"strings"
	"testing"

	"github.com/modelcontextprotocol/go-sdk/mcp"
)

func newSearchDeps(t *testing.T) *Deps {
	t.Helper()
	d, _ := newFileDeps(t, ReviewOff)
	req := &mcp.CallToolRequest{}
	if res := d.writeFile(context.Background(), req, WriteInput{Path: "a.txt", Content: "needle one\n"}); res.IsError {
		t.Fatalf("write a.txt: %s", callFile(t, res))
	}
	if err := d.Root.MkdirAll("sub", 0o755); err != nil {
		t.Fatal(err)
	}
	if res := d.writeFile(context.Background(), req, WriteInput{Path: "sub/b.txt", Content: "needle two\n"}); res.IsError {
		t.Fatalf("write sub/b.txt: %s", callFile(t, res))
	}
	return d
}

func TestSearchRefusesAFilePath(t *testing.T) {
	d := newSearchDeps(t)
	res := d.search(context.Background(), &mcp.CallToolRequest{}, SearchInput{
		Pattern: "needle",
		Path:    "a.txt",
	})
	if !res.IsError {
		t.Fatalf("file path search succeeded: %s", callFile(t, res))
	}
	if code := failureCode(t, res.StructuredContent); code != "not_a_directory" {
		t.Fatalf("code = %q, want not_a_directory", code)
	}
	if !strings.Contains(callFile(t, res), "not_a_directory") {
		t.Fatalf("text = %q", callFile(t, res))
	}
}

func TestSearchDirectoryStillWalks(t *testing.T) {
	d := newSearchDeps(t)
	res := d.search(context.Background(), &mcp.CallToolRequest{}, SearchInput{
		Pattern: "needle",
		Path:    ".",
	})
	if res.IsError {
		t.Fatalf("search . failed: %s", callFile(t, res))
	}
	text := callFile(t, res)
	if !strings.Contains(text, "[search pattern=\"needle\" path=. hits=2]") {
		t.Fatalf("header missing: %s", text)
	}
	if !strings.Contains(text, "a.txt:1: needle one") || !strings.Contains(text, "sub/b.txt:1: needle two") {
		t.Fatalf("hits missing: %s", text)
	}
}

func TestSearchNestedDirectoryAndMissingPath(t *testing.T) {
	d := newSearchDeps(t)
	nested := d.search(context.Background(), &mcp.CallToolRequest{}, SearchInput{
		Pattern: "needle",
		Path:    "sub",
	})
	if nested.IsError {
		t.Fatalf("search sub failed: %s", callFile(t, nested))
	}
	if got := callFile(t, nested); !strings.Contains(got, "hits=1") || !strings.Contains(got, "sub/b.txt") {
		t.Fatalf("nested search = %s", got)
	}
	missing := d.search(context.Background(), &mcp.CallToolRequest{}, SearchInput{
		Pattern: "needle",
		Path:    "nope",
	})
	if !missing.IsError {
		t.Fatalf("missing path searched: %s", callFile(t, missing))
	}
	if code := failureCode(t, missing.StructuredContent); code != "path_not_found" {
		t.Fatalf("code = %q, want path_not_found", code)
	}
}
