package protocol

import (
	"bytes"
	"errors"
	"io"
	"strings"
	"testing"

	"github.com/kainotomo/ph-agent-hub/remote/internal/version"
)

func TestGateReplaysInitialize(t *testing.T) {
	line := `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}` + "\n"
	var out bytes.Buffer
	r, err := Gate(strings.NewReader(line+`{"jsonrpc":"2.0","id":2,"method":"tools/list"}`+"\n"), &out, version.Protocol)
	if err != nil {
		t.Fatalf("Gate: %v", err)
	}
	defer r.Close()
	data, _ := io.ReadAll(r)
	got := string(data)
	if !strings.HasPrefix(got, line) {
		t.Fatalf("replay did not start with initialize: %q", got)
	}
	if !strings.Contains(got, "tools/list") {
		t.Fatalf("replay lost the rest of the stream: %q", got)
	}
}

func TestGateRefusesUnknownProtocol(t *testing.T) {
	line := `{"jsonrpc":"2.0","id":42,"method":"initialize","params":{}}` + "\n"
	var out bytes.Buffer
	_, err := Gate(strings.NewReader(line), &out, "phub-remote/3")
	if !errors.Is(err, ErrUnsupported) {
		t.Fatalf("err = %v, want ErrUnsupported", err)
	}
	text := out.String()
	for _, want := range []string{"-32010", "unsupported_hub_protocol", "phub-remote/2", "phub-remote/3", `"id":42`} {
		if !strings.Contains(text, want) {
			t.Fatalf("error response missing %q: %s", want, text)
		}
	}
}

func TestGateRejectsNonInitialize(t *testing.T) {
	line := `{"jsonrpc":"2.0","id":7,"method":"tools/list"}` + "\n"
	var out bytes.Buffer
	if _, err := Gate(strings.NewReader(line), &out, version.Protocol); err == nil {
		t.Fatal("expected an error")
	}
	if !strings.Contains(out.String(), "invalid_request") {
		t.Fatalf("error response = %s", out.String())
	}
}

func TestGateAllowsServerDiscover(t *testing.T) {
	line := `{"jsonrpc":"2.0","id":3,"method":"server/discover","params":{}}` + "\n"
	var out bytes.Buffer
	r, err := Gate(strings.NewReader(line), &out, version.Protocol)
	if err != nil {
		t.Fatalf("Gate: %v", err)
	}
	defer r.Close()
	data, _ := io.ReadAll(r)
	if !strings.Contains(string(data), "server/discover") {
		t.Fatalf("replay = %q", data)
	}
}
