// Package approval verifies the hub-issued, single-use token that authorises
// one destructive remote command (Issue #694).
//
// The hub signs a compact payload with a per-connection Ed25519 key; the
// helper receives only the public key over the authenticated SSH stdio
// command.  The token is bound to the connection, the chat run, the remote
// tool and the exact command hash, and is accepted at most once.
package approval

import (
	"bytes"
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"
)

const (
	// TokenPrefix identifies the token format.
	TokenPrefix = "phub1"
	// TokenVersion is the only payload version this helper accepts.
	TokenVersion = 1
	// MaxTokenBytes bounds a token before decoding.
	MaxTokenBytes = 4096
	// ClockSkewSeconds tolerates a small hub/helper clock difference.
	ClockSkewSeconds = 30
)

var (
	// ErrUnavailable means no verification key/run id was configured.
	ErrUnavailable = errors.New("approval token verification is unavailable")
	// ErrInvalid means the token is malformed or its signature is wrong.
	ErrInvalid = errors.New("approval token is invalid")
	// ErrExpired means the token's expiry has passed.
	ErrExpired = errors.New("approval token has expired")
	// ErrMismatch means the token is bound to another command, run, connection
	// or tool.
	ErrMismatch = errors.New("approval token does not match this command")
	// ErrReplayed means the token id was already used.
	ErrReplayed = errors.New("approval token was already used")
)

// Command is the exact hash-relevant identity of an exec/run_start request.
type Command struct {
	Tool           string
	Command        string
	Cwd            string
	Env            map[string]string
	TimeoutSeconds int
}

// hashPayload is the canonical JSON shape shared with the Python hub.  Field
// order and names must match workspace_tokens.canonical_command_hash.
type hashPayload struct {
	Tool           string      `json:"tool"`
	Command        string      `json:"command"`
	Cwd            string      `json:"cwd"`
	Env            [][2]string `json:"env"`
	TimeoutSeconds int         `json:"timeout_seconds"`
}

// HashCommand returns the canonical SHA-256 hex of a command request.
//
// Keep this byte-for-byte compatible with the Python hub:
//   - field order tool, command, cwd, env, timeout_seconds;
//   - env is a sorted array of [key, value] pairs;
//   - compact JSON with HTML escaping disabled.
func HashCommand(command Command) string {
	env := make([][2]string, 0, len(command.Env))
	for key, value := range command.Env {
		env = append(env, [2]string{key, value})
	}
	sort.Slice(env, func(i, j int) bool { return env[i][0] < env[j][0] })

	payload := hashPayload{
		Tool:           command.Tool,
		Command:        command.Command,
		Cwd:            command.Cwd,
		Env:            env,
		TimeoutSeconds: command.TimeoutSeconds,
	}
	var buf bytes.Buffer
	encoder := json.NewEncoder(&buf)
	encoder.SetEscapeHTML(false)
	if err := encoder.Encode(payload); err != nil {
		// Encoding a plain struct cannot fail; fall back to an impossible
		// hash rather than panicking.
		return ""
	}
	raw := bytes.TrimSuffix(buf.Bytes(), []byte("\n"))
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:])
}

type tokenPayload struct {
	V            int    `json:"v"`
	TokenID      string `json:"token_id"`
	RunID        string `json:"run_id"`
	ConnectionID string `json:"connection_id"`
	Tool         string `json:"tool"`
	CommandHash  string `json:"command_hash"`
	Exp          int64  `json:"exp"`
}

// HashApplyPlan returns the canonical SHA-256 of one apply_plan request. The
// plan hash covers the exact proposed content; this hash binds the token to
// that plan and the pre-image the user reviewed.
//
// Keep this byte-for-byte compatible with
// workspace_tokens.canonical_apply_plan_hash.
func HashApplyPlan(planID, planSHA256, expectedSHA256 string) string {
	payload := struct {
		Tool           string `json:"tool"`
		PlanID         string `json:"plan_id"`
		PlanSHA256     string `json:"plan_sha256"`
		ExpectedSHA256 string `json:"expected_sha256"`
	}{
		Tool:           "apply_plan",
		PlanID:         planID,
		PlanSHA256:     planSHA256,
		ExpectedSHA256: expectedSHA256,
	}
	var buf bytes.Buffer
	encoder := json.NewEncoder(&buf)
	encoder.SetEscapeHTML(false)
	if err := encoder.Encode(payload); err != nil {
		return ""
	}
	raw := bytes.TrimSuffix(buf.Bytes(), []byte("\n"))
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:])
}

// Verifier checks a token against one helper process (one run/connection).
type Verifier struct {
	PubKey       ed25519.PublicKey
	ConnectionID string
	RunID        string
	Now          func() time.Time
	Used         *UsedStore
}

// NewVerifier builds a verifier.  An empty public key or run id means approval
// verification is unavailable and every token is refused.
func NewVerifier(publicKeyB64, connectionID, runID, usedPath string) (*Verifier, error) {
	if strings.TrimSpace(publicKeyB64) == "" || strings.TrimSpace(runID) == "" {
		return nil, ErrUnavailable
	}
	raw, err := base64.StdEncoding.DecodeString(publicKeyB64)
	if err != nil || len(raw) != ed25519.PublicKeySize {
		return nil, fmt.Errorf("%w: invalid public key", ErrUnavailable)
	}
	verifier := &Verifier{
		PubKey:       ed25519.PublicKey(raw),
		ConnectionID: connectionID,
		RunID:        runID,
		Now:          func() time.Time { return time.Now().UTC() },
	}
	if usedPath != "" {
		store, err := NewUsedStore(usedPath)
		if err != nil {
			return nil, fmt.Errorf("%w: replay store: %v", ErrUnavailable, err)
		}
		verifier.Used = store
	}
	return verifier, nil
}

// Verify checks the token's signature, bindings, expiry and single-use status.
// The caller supplies the tool name and the canonical request hash, because
// exec/run_start and apply_plan use different hash shapes. It marks the token
// used only after every check passes.
func (v *Verifier) Verify(token, tool, hash string) (string, error) {
	if v == nil || len(v.PubKey) == 0 || v.RunID == "" {
		return "", ErrUnavailable
	}
	if len(token) == 0 || len(token) > MaxTokenBytes {
		return "", ErrInvalid
	}
	parts := strings.Split(token, ".")
	if len(parts) != 3 || parts[0] != TokenPrefix {
		return "", ErrInvalid
	}
	payloadBytes, err := base64.RawURLEncoding.DecodeString(parts[1])
	if err != nil {
		return "", ErrInvalid
	}
	signature, err := base64.RawURLEncoding.DecodeString(parts[2])
	if err != nil {
		return "", ErrInvalid
	}
	if !ed25519.Verify(v.PubKey, []byte(parts[1]), signature) {
		return "", ErrInvalid
	}

	var payload tokenPayload
	if err := json.Unmarshal(payloadBytes, &payload); err != nil {
		return "", ErrInvalid
	}
	if payload.V != TokenVersion || payload.TokenID == "" {
		return "", ErrInvalid
	}
	if payload.ConnectionID != v.ConnectionID || payload.RunID != v.RunID {
		return "", ErrMismatch
	}
	if payload.Tool != tool || hash == "" || payload.CommandHash != hash {
		return "", ErrMismatch
	}
	now := time.Now().UTC()
	if v.Now != nil {
		now = v.Now().UTC()
	}
	if payload.Exp+ClockSkewSeconds < now.Unix() {
		return "", ErrExpired
	}
	if v.Used != nil {
		if err := v.Used.CheckAndMark(payload.TokenID, payload.Exp); err != nil {
			return "", err
		}
	}
	return payload.TokenID, nil
}

// UsedStore persists the token ids accepted by this connection state key.
type UsedStore struct {
	path string
	mu   sync.Mutex
	data map[string]int64
}

// NewUsedStore loads (or creates) the replay-protection file.
func NewUsedStore(path string) (*UsedStore, error) {
	store := &UsedStore{path: path, data: make(map[string]int64)}
	if path == "" {
		return store, nil
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return store, nil
		}
		return nil, err
	}
	if len(raw) == 0 {
		return store, nil
	}
	if err := json.Unmarshal(raw, &store.data); err != nil {
		// A corrupt replay store must not make the helper fail open; start
		// empty (old token ids have short TTLs).
		store.data = make(map[string]int64)
	}
	if store.data == nil {
		store.data = make(map[string]int64)
	}
	return store, nil
}

// CheckAndMark returns ErrReplayed when id was already used; otherwise it
// records the id until its expiry and persists the store atomically.
func (s *UsedStore) CheckAndMark(id string, exp int64) error {
	if s == nil || id == "" {
		return ErrInvalid
	}
	s.mu.Lock()
	defer s.mu.Unlock()

	now := time.Now().Unix()
	for key, value := range s.data {
		if value+ClockSkewSeconds < now {
			delete(s.data, key)
		}
	}
	if _, exists := s.data[id]; exists {
		return ErrReplayed
	}
	s.data[id] = exp
	if s.path == "" {
		return nil
	}
	if err := os.MkdirAll(filepath.Dir(s.path), 0o700); err != nil {
		return err
	}
	raw, err := json.Marshal(s.data)
	if err != nil {
		return err
	}
	for attempt := 0; attempt < 2; attempt++ {
		tmp, err := os.CreateTemp(filepath.Dir(s.path), ".used-tokens-*")
		if err != nil {
			return err
		}
		name := tmp.Name()
		if err := tmp.Chmod(0o600); err != nil {
			tmp.Close()
			os.Remove(name)
			return err
		}
		if _, err := tmp.Write(raw); err != nil {
			tmp.Close()
			os.Remove(name)
			return err
		}
		if err := tmp.Close(); err != nil {
			os.Remove(name)
			return err
		}
		if err := os.Rename(name, s.path); err != nil {
			os.Remove(name)
			return err
		}
		return nil
	}
	return errors.New("could not persist replay store")
}
