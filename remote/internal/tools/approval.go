//go:build linux

package tools

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"sort"

	"github.com/kainotomo/ph-agent-hub/remote/internal/approval"
	"github.com/kainotomo/ph-agent-hub/remote/internal/audit"
	"github.com/kainotomo/ph-agent-hub/remote/internal/policy"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

// commandIdentity builds the hash-relevant identity of an exec/run_start call.
func commandIdentity(tool, command, cwd string, env map[string]string, timeoutSeconds int) approval.Command {
	return approval.Command{
		Tool:           tool,
		Command:        command,
		Cwd:            cwd,
		Env:            env,
		TimeoutSeconds: timeoutSeconds,
	}
}

func envKeys(env map[string]string) []string {
	keys := make([]string, 0, len(env))
	for key := range env {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	return keys
}

func sha256Hex(data []byte) string {
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}

// authorize applies the destructive-command policy.  It returns nil when the
// command may run and a failure result when it is refused.  A token is only
// consumed after every binding/signature/expiry/replay check passes.
func (d *Deps) authorize(tool string, command approval.Command, token string) (string, *mcp.CallToolResult) {
	result := policy.Check(command.Command)
	if !result.Destructive() {
		return "", nil
	}
	hash := approval.HashCommand(command)
	data := map[string]any{
		"policy_version": result.Version,
		"findings":       result.Findings,
		"command_hash":   hash,
		"env_keys":       envKeys(command.Env),
		"tool":           tool,
	}

	if result.TooLong {
		d.writeAudit(audit.Record{
			Tool:     tool,
			Command:  command.Command,
			Cwd:      command.Cwd,
			Result:   "approval_command_too_long",
			Approval: "none",
		})
		return "", failureWithData(
			"approval_command_too_long",
			"the command is too long to review; split it into smaller commands",
			data,
		)
	}
	if d.Approval == nil {
		d.writeAudit(audit.Record{
			Tool:     tool,
			Command:  command.Command,
			Cwd:      command.Cwd,
			Result:   "approval_required",
			Approval: "none",
		})
		return "", failureWithData(
			"approval_unavailable",
			"approval verification is unavailable; destructive commands are refused",
			data,
		)
	}
	if token == "" {
		d.writeAudit(audit.Record{
			Tool:     tool,
			Command:  command.Command,
			Cwd:      command.Cwd,
			Result:   "approval_required",
			Approval: "required",
		})
		return "", failureWithData("approval_required", "user approval is required", data)
	}

	tokenID, err := d.Approval.Verify(token, tool, hash)
	if err != nil {
		code := "approval_token_invalid"
		switch {
		case errors.Is(err, approval.ErrExpired):
			code = "approval_token_expired"
		case errors.Is(err, approval.ErrMismatch):
			code = "approval_token_mismatch"
		case errors.Is(err, approval.ErrReplayed):
			code = "approval_token_replayed"
		case errors.Is(err, approval.ErrUnavailable):
			code = "approval_unavailable"
		}
		d.writeAudit(audit.Record{
			Tool:     tool,
			Command:  command.Command,
			Cwd:      command.Cwd,
			Result:   "failed",
			Approval: "token",
		})
		return "", failureWithData(code, "the approval token was refused", data)
	}
	return tokenID, nil
}

// verifyWriteToken checks one approval token for a write plan. It is kept
// separate from authorize so apply_plan does not pretend to be a shell command.
func (d *Deps) verifyWriteToken(tool, hash, token string) (string, *mcp.CallToolResult) {
	data := map[string]any{"tool": tool, "command_hash": hash}
	if d.Approval == nil {
		return "", failureWithData(
			"approval_unavailable",
			"approval verification is unavailable; the change was not applied",
			data,
		)
	}
	if token == "" {
		return "", failureWithData(
			"approval_required",
			"user approval is required",
			data,
		)
	}
	tokenID, err := d.Approval.Verify(token, tool, hash)
	if err != nil {
		code := "approval_token_invalid"
		switch {
		case errors.Is(err, approval.ErrExpired):
			code = "approval_token_expired"
		case errors.Is(err, approval.ErrMismatch):
			code = "approval_token_mismatch"
		case errors.Is(err, approval.ErrReplayed):
			code = "approval_token_replayed"
		case errors.Is(err, approval.ErrUnavailable):
			code = "approval_unavailable"
		}
		return "", failureWithData(code, "the approval token was refused", data)
	}
	return tokenID, nil
}

func approvalMode(tokenID string) string {
	if tokenID != "" {
		return "token"
	}
	return "none"
}

func (d *Deps) writeAudit(record audit.Record) {
	if d.Audit == nil {
		return
	}
	record.ConnectionID = d.ConnectionID
	record.RunID = d.RunID
	if record.Approval == "" {
		record.Approval = "none"
	}
	_ = d.Audit.Write(record)
}

// failureWithData returns an MCP error whose JSON payload includes policy /
// approval details the hub needs to create the pending approval row.
func failureWithData(code, message string, data map[string]any) *mcp.CallToolResult {
	payload := map[string]any{
		"error": map[string]any{
			"code":    code,
			"message": message,
			"data":    data,
		},
	}
	b, _ := json.Marshal(payload)
	return &mcp.CallToolResult{
		IsError:           true,
		Content:           []mcp.Content{&mcp.TextContent{Text: string(b)}},
		StructuredContent: payload,
	}
}
