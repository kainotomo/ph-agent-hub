package approval

import (
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func testCommand() Command {
	return Command{
		Tool:           "exec",
		Command:        "rm -rf build",
		Cwd:            "sub",
		Env:            map[string]string{"B": "2", "A": "1"},
		TimeoutSeconds: 0,
	}
}

func newTestVerifier(t *testing.T) (*Verifier, ed25519.PrivateKey) {
	t.Helper()
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	usedPath := filepath.Join(t.TempDir(), "used-tokens.json")
	verifier, err := NewVerifier(
		base64.StdEncoding.EncodeToString(pub),
		"conn-1",
		"run-1",
		usedPath,
	)
	if err != nil {
		t.Fatal(err)
	}
	return verifier, priv
}

func mintToken(t *testing.T, priv ed25519.PrivateKey, payload tokenPayload) string {
	t.Helper()
	raw, err := json.Marshal(payload)
	if err != nil {
		t.Fatal(err)
	}
	payloadB64 := base64.RawURLEncoding.EncodeToString(raw)
	signature := ed25519.Sign(priv, []byte(payloadB64))
	return TokenPrefix + "." + payloadB64 + "." + base64.RawURLEncoding.EncodeToString(signature)
}

func basePayload() tokenPayload {
	return tokenPayload{
		V:            TokenVersion,
		TokenID:      "token-1",
		RunID:        "run-1",
		ConnectionID: "conn-1",
		Tool:         "exec",
		CommandHash:  HashCommand(testCommand()),
		Exp:          time.Now().Add(time.Minute).Unix(),
	}
}

func TestHashCommandVectors(t *testing.T) {
	tests := []struct {
		name    string
		command Command
		want    string
	}{
		{
			name:    "sorted env",
			command: testCommand(),
			want:    "b3cfcdb961cfd2fa7a2c063df1144beefe0d0ead4351c163efe064825d76c7b9",
		},
		{
			name: "html characters are not escaped",
			command: Command{
				Tool:    "exec",
				Command: "echo <x> & rm",
			},
			want: "5fdbd835a67d652be354ecadbe77d8657dd395218cf72e6f67fecd39bd3c20f0",
		},
		{
			name: "run_start",
			command: Command{
				Tool:           "run_start",
				Command:        "sleep 1",
				TimeoutSeconds: 30,
			},
			want: "2a5d0a52eb9d288f5e332709ad38896e4bacb208613bd82f759a5ebae6f2a440",
		},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			if got := HashCommand(tc.command); got != tc.want {
				t.Fatalf("HashCommand = %s, want %s", got, tc.want)
			}
		})
	}
}

func TestVerifyValidAndReplay(t *testing.T) {
	verifier, priv := newTestVerifier(t)
	token := mintToken(t, priv, basePayload())

	tokenID, err := verifier.Verify(token, testCommand().Tool, HashCommand(testCommand()))
	if err != nil {
		t.Fatalf("Verify valid token: %v", err)
	}
	if tokenID != "token-1" {
		t.Fatalf("token id = %q", tokenID)
	}

	if _, err := verifier.Verify(token, testCommand().Tool, HashCommand(testCommand())); !errors.Is(err, ErrReplayed) {
		t.Fatalf("replayed token error = %v, want ErrReplayed", err)
	}
}

func TestVerifyReplayPersistsAcrossStores(t *testing.T) {
	verifier, priv := newTestVerifier(t)
	token := mintToken(t, priv, basePayload())
	if _, err := verifier.Verify(token, testCommand().Tool, HashCommand(testCommand())); err != nil {
		t.Fatalf("first verify: %v", err)
	}

	reloaded, err := NewVerifier(
		base64.StdEncoding.EncodeToString(verifier.PubKey),
		"conn-1",
		"run-1",
		verifier.Used.path,
	)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := reloaded.Verify(token, testCommand().Tool, HashCommand(testCommand())); !errors.Is(err, ErrReplayed) {
		t.Fatalf("replay after reload = %v, want ErrReplayed", err)
	}
}

func TestVerifyBoundFields(t *testing.T) {
	verifier, priv := newTestVerifier(t)

	wrongCommand := testCommand()
	wrongCommand.Command = "rm -rf other"
	cases := []struct {
		name    string
		mutate  func(*tokenPayload)
		command Command
		want    error
	}{
		{
			name:    "another command",
			mutate:  func(p *tokenPayload) {},
			command: wrongCommand,
			want:    ErrMismatch,
		},
		{
			name:    "another run",
			mutate:  func(p *tokenPayload) { p.RunID = "run-2" },
			command: testCommand(),
			want:    ErrMismatch,
		},
		{
			name:    "another connection",
			mutate:  func(p *tokenPayload) { p.ConnectionID = "conn-2" },
			command: testCommand(),
			want:    ErrMismatch,
		},
		{
			name:    "another tool",
			mutate:  func(p *tokenPayload) { p.Tool = "run_start" },
			command: testCommand(),
			want:    ErrMismatch,
		},
		{
			name:    "expired",
			mutate:  func(p *tokenPayload) { p.Exp = time.Now().Add(-2 * time.Minute).Unix() },
			command: testCommand(),
			want:    ErrExpired,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			payload := basePayload()
			payload.TokenID = "token-" + tc.name
			tc.mutate(&payload)
			token := mintToken(t, priv, payload)
			if _, err := verifier.Verify(token, tc.command.Tool, HashCommand(tc.command)); !errors.Is(err, tc.want) {
				t.Fatalf("Verify error = %v, want %v", err, tc.want)
			}
		})
	}
}

func TestVerifyInvalid(t *testing.T) {
	verifier, priv := newTestVerifier(t)
	token := mintToken(t, priv, basePayload())
	// Corrupt a decoded signature byte (changing the last base64url character
	// can be a no-op because its low bits are padding).
	parts := strings.Split(token, ".")
	sig, err := base64.RawURLEncoding.DecodeString(parts[2])
	if err != nil {
		t.Fatal(err)
	}
	sig[0] ^= 0xff
	corrupt := parts[0] + "." + parts[1] + "." + base64.RawURLEncoding.EncodeToString(sig)
	if _, err := verifier.Verify(corrupt, testCommand().Tool, HashCommand(testCommand())); !errors.Is(err, ErrInvalid) {
		t.Fatalf("corrupt signature error = %v, want ErrInvalid", err)
	}
	if _, err := verifier.Verify("not-a-token", testCommand().Tool, HashCommand(testCommand())); !errors.Is(err, ErrInvalid) {
		t.Fatalf("malformed token error = %v, want ErrInvalid", err)
	}
}

func TestNewVerifierUnavailable(t *testing.T) {
	if _, err := NewVerifier("", "conn-1", "run-1", ""); !errors.Is(err, ErrUnavailable) {
		t.Fatalf("empty key error = %v", err)
	}
	if _, err := NewVerifier("AAAA", "conn-1", "run-1", ""); !errors.Is(err, ErrUnavailable) {
		t.Fatalf("short key error = %v", err)
	}
	pub, _, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := NewVerifier(base64.StdEncoding.EncodeToString(pub), "conn-1", "", ""); !errors.Is(err, ErrUnavailable) {
		t.Fatalf("empty run id error = %v", err)
	}
}

func TestUsedStorePrunesExpired(t *testing.T) {
	path := filepath.Join(t.TempDir(), "used.json")
	store, err := NewUsedStore(path)
	if err != nil {
		t.Fatal(err)
	}
	if err := store.CheckAndMark("old", time.Now().Add(-time.Hour).Unix()); err != nil {
		t.Fatal(err)
	}
	if err := store.CheckAndMark("new", time.Now().Add(time.Hour).Unix()); err != nil {
		t.Fatal(err)
	}
	if err := store.CheckAndMark("old", time.Now().Add(time.Hour).Unix()); err != nil {
		// The old entry was pruned because it expired.
		t.Fatalf("expired entry should have been pruned: %v", err)
	}
	if info, err := os.Stat(path); err != nil {
		t.Fatal(err)
	} else if info.Mode().Perm() != 0o600 {
		t.Fatalf("replay store mode = %o, want 0600", info.Mode().Perm())
	}
}

// TestVerifyHubMintedToken pins cross-language compatibility: this token was
// minted by the Python hub (workspace_tokens.mint_approval_token) with the
// same canonical command hash.  A change to the hash JSON, the signature
// encoding or the payload fields must be reflected on both sides.
func TestVerifyHubMintedToken(t *testing.T) {
	const hubPublicKey = "cpi0+uAcGL1+ZPkMA698whmLuWybBWis68rkcvjgwko="
	const hubToken = "phub1.eyJjb21tYW5kX2hhc2giOiJiM2NmY2RiOTYxY2ZkMmZhN2EyYzA2M2RmMTE0NGJlZWZlMGQwZWFkNDM1MWMxNjNlZmUwNjQ4MjVkNzZjN2I5IiwiY29ubmVjdGlvbl9pZCI6ImNvbm4tMSIsImV4cCI6MjExMjQxNDIwNiwicnVuX2lkIjoicnVuLWZpeHR1cmUiLCJ0b2tlbl9pZCI6Ijc2NWVmODhiLWEyYjEtNGNjMS05M2MwLTc3NjhlZDcwM2RiMyIsInRvb2wiOiJleGVjIiwidiI6MX0.9rIdJKDUGLbUOotg1JXC86P3SLKN381VsYOENPeNlf5_2iYgW4gO1VjNaZQWk8ca4cpuvi44FtsONvXZdKsnCA"

	verifier, err := NewVerifier(
		hubPublicKey,
		"conn-1",
		"run-fixture",
		filepath.Join(t.TempDir(), "used-tokens.json"),
	)
	if err != nil {
		t.Fatal(err)
	}
	command := Command{
		Tool:    "exec",
		Command: "rm -rf build",
		Cwd:     "sub",
		Env:     map[string]string{"A": "1", "B": "2"},
	}
	tokenID, err := verifier.Verify(hubToken, command.Tool, HashCommand(command))
	if err != nil {
		t.Fatalf("hub-minted token rejected: %v", err)
	}
	if tokenID != "765ef88b-a2b1-4cc1-93c0-7768ed703db3" {
		t.Fatalf("token id = %q", tokenID)
	}
	if _, err := verifier.Verify(hubToken, command.Tool, HashCommand(command)); !errors.Is(err, ErrReplayed) {
		t.Fatalf("hub-minted replay = %v, want ErrReplayed", err)
	}
}

func TestHashApplyPlanVector(t *testing.T) {
	got := HashApplyPlan(
		"0123456789abcdef0123456789abcdef",
		strings.Repeat("a", 64),
		strings.Repeat("b", 64),
	)
	const want = "260c94c4cf505e85b1f9ab1210d1c49eca823159bae7756cf4bdcbdb40cdd4f1"
	if got != want {
		t.Fatalf("HashApplyPlan = %q, want %q", got, want)
	}
}
