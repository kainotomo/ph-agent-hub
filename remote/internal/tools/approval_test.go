//go:build linux

package tools

import (
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/kainotomo/ph-agent-hub/remote/internal/approval"
	"github.com/kainotomo/ph-agent-hub/remote/internal/audit"
)

func testCommand() approval.Command {
	return approval.Command{
		Tool:           "exec",
		Command:        "rm -rf build",
		Cwd:            "sub",
		Env:            map[string]string{"B": "2", "A": "1"},
		TimeoutSeconds: 0,
	}
}

func newToolsDeps(t *testing.T) (*Deps, ed25519.PrivateKey) {
	t.Helper()
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	stateDir := t.TempDir()
	verifier, err := approval.NewVerifier(
		base64.StdEncoding.EncodeToString(pub),
		"conn-1",
		"run-1",
		filepath.Join(stateDir, "used-tokens.json"),
	)
	if err != nil {
		t.Fatal(err)
	}
	return &Deps{
		ConnectionID: "conn-1",
		RunID:        "run-1",
		Approval:     verifier,
		Audit:        audit.NewWriter(filepath.Join(stateDir, "audit.log"), audit.DefaultMaxBytes),
	}, priv
}

func mintToolsToken(t *testing.T, priv ed25519.PrivateKey, command approval.Command) string {
	t.Helper()
	payload := map[string]any{
		"v":             1,
		"token_id":      "token-1",
		"run_id":        "run-1",
		"connection_id": "conn-1",
		"tool":          command.Tool,
		"command_hash":  approval.HashCommand(command),
		"exp":           time.Now().Add(time.Minute).Unix(),
	}
	raw, err := json.Marshal(payload)
	if err != nil {
		t.Fatal(err)
	}
	payloadB64 := base64.RawURLEncoding.EncodeToString(raw)
	signature := ed25519.Sign(priv, []byte(payloadB64))
	return approval.TokenPrefix + "." + payloadB64 + "." + base64.RawURLEncoding.EncodeToString(signature)
}

func failureCode(t *testing.T, result any) string {
	t.Helper()
	payload, ok := result.(map[string]any)
	if !ok {
		t.Fatalf("structured content = %T", result)
	}
	errObj, ok := payload["error"].(map[string]any)
	if !ok {
		t.Fatalf("missing error object: %#v", payload)
	}
	code, _ := errObj["code"].(string)
	return code
}

func TestAuthorizeNonDestructive(t *testing.T) {
	d, _ := newToolsDeps(t)
	tokenID, refused := d.authorize("exec", commandIdentity("exec", "ls -la", "", nil, 0), "")
	if refused != nil {
		t.Fatalf("benign command refused: %v", refused)
	}
	if tokenID != "" {
		t.Fatalf("benign command token id = %q", tokenID)
	}
}

func TestAuthorizeRequiresToken(t *testing.T) {
	d, _ := newToolsDeps(t)
	command := testCommand()
	_, refused := d.authorize("exec", command, "")
	if refused == nil {
		t.Fatal("destructive command without token was allowed")
	}
	payload := refused.StructuredContent.(map[string]any)
	errObj := payload["error"].(map[string]any)
	if errObj["code"] != "approval_required" {
		t.Fatalf("code = %v", errObj["code"])
	}
	data := errObj["data"].(map[string]any)
	if data["command_hash"] != approval.HashCommand(command) {
		t.Fatalf("command hash = %v", data["command_hash"])
	}
	findingsJSON, _ := json.Marshal(data["findings"])
	if !strings.Contains(string(findingsJSON), `"rm"`) {
		t.Fatalf("findings = %s", findingsJSON)
	}
	envKeysJSON, _ := json.Marshal(data["env_keys"])
	if !strings.Contains(string(envKeysJSON), `"A"`) || !strings.Contains(string(envKeysJSON), `"B"`) {
		t.Fatalf("env_keys = %s", envKeysJSON)
	}
}

func TestAuthorizeValidTokenAndReplay(t *testing.T) {
	d, priv := newToolsDeps(t)
	command := testCommand()
	token := mintToolsToken(t, priv, command)

	tokenID, refused := d.authorize("exec", command, token)
	if refused != nil {
		t.Fatalf("valid token refused: %v", refused)
	}
	if tokenID != "token-1" {
		t.Fatalf("token id = %q", tokenID)
	}

	_, refused = d.authorize("exec", command, token)
	if refused == nil {
		t.Fatal("replayed token allowed")
	}
	if code := failureCode(t, refused.StructuredContent); code != "approval_token_replayed" {
		t.Fatalf("replay code = %q", code)
	}
}

func TestAuthorizeBoundCommand(t *testing.T) {
	d, priv := newToolsDeps(t)
	token := mintToolsToken(t, priv, testCommand())
	other := testCommand()
	other.Command = "rm -rf other"

	_, refused := d.authorize("exec", other, token)
	if refused == nil {
		t.Fatal("token for another command allowed")
	}
	if code := failureCode(t, refused.StructuredContent); code != "approval_token_mismatch" {
		t.Fatalf("mismatch code = %q", code)
	}
}

func TestAuthorizeTooLong(t *testing.T) {
	d, _ := newToolsDeps(t)
	command := approval.Command{
		Tool:    "exec",
		Command: "rm -rf " + strings.Repeat("x", 5000),
	}
	_, refused := d.authorize("exec", command, "")
	if refused == nil {
		t.Fatal("long destructive command allowed")
	}
	if code := failureCode(t, refused.StructuredContent); code != "approval_command_too_long" {
		t.Fatalf("too-long code = %q", code)
	}
}

func TestAuthorizeWithoutVerifier(t *testing.T) {
	d, _ := newToolsDeps(t)
	d.Approval = nil
	_, refused := d.authorize("exec", testCommand(), "")
	if refused == nil {
		t.Fatal("destructive command allowed without verifier")
	}
	if code := failureCode(t, refused.StructuredContent); code != "approval_unavailable" {
		t.Fatalf("unavailable code = %q", code)
	}
}

func TestWriteAuditCreatesFile(t *testing.T) {
	d, _ := newToolsDeps(t)
	d.writeAudit(audit.Record{Tool: "exec", Command: "pwd", Result: "executed"})
	path := d.Audit.Path
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(raw), `"tool":"exec"`) {
		t.Fatalf("audit line = %s", raw)
	}
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode().Perm() != 0o600 {
		t.Fatalf("audit mode = %o", info.Mode().Perm())
	}
}
