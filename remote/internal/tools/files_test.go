//go:build linux

package tools

import (
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/kainotomo/ph-agent-hub/remote/internal/approval"
	"github.com/kainotomo/ph-agent-hub/remote/internal/plan"
	"github.com/kainotomo/ph-agent-hub/remote/internal/safefs"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

func newFileDeps(t *testing.T, review string) (*Deps, ed25519.PrivateKey) {
	t.Helper()
	rootDir := t.TempDir()
	stateDir := t.TempDir()
	root, err := safefs.Open(rootDir)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = root.Close() })
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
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
		Root:         root,
		Plans:        plan.New(filepath.Join(stateDir, "plans"), time.Minute, 8, 1<<20),
		ConnectionID: "conn-1",
		RunID:        "run-1",
		ReviewMode:   review,
		Approval:     verifier,
	}, priv
}

func callFile(t *testing.T, res *mcp.CallToolResult) string {
	t.Helper()
	if len(res.Content) == 0 {
		return ""
	}
	tc, ok := res.Content[0].(*mcp.TextContent)
	if !ok {
		t.Fatalf("content type %T", res.Content[0])
	}
	return tc.Text
}

func hashFromRead(t *testing.T, text string) string {
	t.Helper()
	for _, field := range strings.Fields(text) {
		if strings.HasPrefix(field, "sha256=") {
			return strings.TrimPrefix(field, "sha256=")
		}
	}
	t.Fatalf("no sha256 in read header: %q", text)
	return ""
}

func mintApplyToken(t *testing.T, priv ed25519.PrivateKey, planID, planSHA, expected string) string {
	t.Helper()
	payload := map[string]any{
		"v":             1,
		"token_id":      "apply-token-1",
		"run_id":        "run-1",
		"connection_id": "conn-1",
		"tool":          "apply_plan",
		"command_hash":  approval.HashApplyPlan(planID, planSHA, expected),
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

func mustReviewData(t *testing.T, res *mcp.CallToolResult) map[string]any {
	t.Helper()
	payload, ok := res.StructuredContent.(map[string]any)
	if !ok {
		t.Fatalf("structured content = %T", res.StructuredContent)
	}
	errObj, ok := payload["error"].(map[string]any)
	if !ok {
		t.Fatalf("missing error: %#v", payload)
	}
	if errObj["code"] != "approval_required" {
		t.Fatalf("code = %v", errObj["code"])
	}
	data, ok := errObj["data"].(map[string]any)
	if !ok {
		t.Fatalf("missing data: %#v", errObj)
	}
	return data
}

func TestWriteEditDeleteOffMode(t *testing.T) {
	d, _ := newFileDeps(t, ReviewOff)
	req := &mcp.CallToolRequest{}

	created := d.writeFile(context.Background(), req, WriteInput{Path: "src/a.txt", Content: "one\n"})
	if created.IsError {
		t.Fatalf("create: %s", callFile(t, created))
	}
	read := d.readFile(context.Background(), req, ReadInput{Path: "src/a.txt"})
	sha := hashFromRead(t, callFile(t, read))

	stale := d.writeFile(context.Background(), req, WriteInput{
		Path: "src/a.txt", Content: "two\n", ExpectedSHA256: strings.Repeat("0", 64),
	})
	if !stale.IsError || !strings.Contains(callFile(t, stale), "stale_patch") {
		t.Fatalf("stale write = %q", callFile(t, stale))
	}
	updated := d.writeFile(context.Background(), req, WriteInput{
		Path: "src/a.txt", Content: "two\n", ExpectedSHA256: sha,
	})
	if updated.IsError {
		t.Fatalf("update: %s", callFile(t, updated))
	}
	read = d.readFile(context.Background(), req, ReadInput{Path: "src/a.txt"})
	sha = hashFromRead(t, callFile(t, read))
	edited := d.editFile(context.Background(), req, EditInput{
		Path: "src/a.txt", OldString: "two", NewString: "three", ExpectedSHA256: sha,
	})
	if edited.IsError {
		t.Fatalf("edit: %s", callFile(t, edited))
	}
	read = d.readFile(context.Background(), req, ReadInput{Path: "src/a.txt"})
	sha = hashFromRead(t, callFile(t, read))
	deleted := d.deleteFile(context.Background(), req, DeleteInput{Path: "src/a.txt", ExpectedSHA256: sha})
	if deleted.IsError {
		t.Fatalf("delete: %s", callFile(t, deleted))
	}
	if missing := d.readFile(context.Background(), req, ReadInput{Path: "src/a.txt"}); !missing.IsError {
		t.Fatal("file still readable after delete")
	}
}

func TestReviewPauseAndApply(t *testing.T) {
	d, priv := newFileDeps(t, ReviewDestructive)
	req := &mcp.CallToolRequest{}

	if res := d.writeFile(context.Background(), req, WriteInput{Path: "a.txt", Content: "one\n"}); res.IsError {
		t.Fatalf("create: %s", callFile(t, res))
	}
	read := d.readFile(context.Background(), req, ReadInput{Path: "a.txt"})
	sha := hashFromRead(t, callFile(t, read))
	paused := d.writeFile(context.Background(), req, WriteInput{Path: "a.txt", Content: "two\n", ExpectedSHA256: sha})
	data := mustReviewData(t, paused)
	if data["path"] != "a.txt" || data["operation"] != "update" {
		t.Fatalf("review data = %#v", data)
	}
	if !strings.Contains(data["diff"].(string), "-one") {
		t.Fatalf("diff = %q", data["diff"])
	}
	current := d.readFile(context.Background(), req, ReadInput{Path: "a.txt"})
	if !strings.Contains(callFile(t, current), "one") {
		t.Fatal("reviewed write happened before approval")
	}

	token := mintApplyToken(t, priv, data["plan_id"].(string), data["plan_sha256"].(string), sha)
	applied := d.applyPlan(context.Background(), req, ApplyPlanInput{
		PlanID:         data["plan_id"].(string),
		PlanSHA256:     data["plan_sha256"].(string),
		ExpectedSHA256: sha,
		ApprovalToken:  token,
	})
	if applied.IsError {
		t.Fatalf("apply: %s", callFile(t, applied))
	}
	current = d.readFile(context.Background(), req, ReadInput{Path: "a.txt"})
	if !strings.Contains(callFile(t, current), "two") {
		t.Fatal("approved write was not applied")
	}
	replay := d.applyPlan(context.Background(), req, ApplyPlanInput{
		PlanID:         data["plan_id"].(string),
		PlanSHA256:     data["plan_sha256"].(string),
		ExpectedSHA256: sha,
		ApprovalToken:  token,
	})
	if !replay.IsError || !strings.Contains(callFile(t, replay), "approval_token_replayed") {
		t.Fatalf("replay = %q", callFile(t, replay))
	}
}

func TestReviewStalePlan(t *testing.T) {
	d, priv := newFileDeps(t, ReviewDestructive)
	req := &mcp.CallToolRequest{}
	if res := d.writeFile(context.Background(), req, WriteInput{Path: "a.txt", Content: "one\n"}); res.IsError {
		t.Fatalf("create: %s", callFile(t, res))
	}
	read := d.readFile(context.Background(), req, ReadInput{Path: "a.txt"})
	sha := hashFromRead(t, callFile(t, read))
	paused := d.writeFile(context.Background(), req, WriteInput{Path: "a.txt", Content: "two\n", ExpectedSHA256: sha})
	data := mustReviewData(t, paused)

	// Another writer changes the file after review.
	if err := d.Root.WriteFileAtomic("a.txt", []byte("other\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	token := mintApplyToken(t, priv, data["plan_id"].(string), data["plan_sha256"].(string), sha)
	stale := d.applyPlan(context.Background(), req, ApplyPlanInput{
		PlanID:         data["plan_id"].(string),
		PlanSHA256:     data["plan_sha256"].(string),
		ExpectedSHA256: sha,
		ApprovalToken:  token,
	})
	if !stale.IsError || !strings.Contains(callFile(t, stale), "stale_patch") {
		t.Fatalf("stale apply = %q", callFile(t, stale))
	}
	if res := d.readFile(context.Background(), req, ReadInput{Path: "a.txt"}); !strings.Contains(callFile(t, res), "other") {
		t.Fatal("stale apply changed the file")
	}
}
