//go:build linux

package tools

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"os"
	pathpkg "path"
	"strconv"
	"strings"

	"github.com/kainotomo/ph-agent-hub/remote/internal/approval"
	"github.com/kainotomo/ph-agent-hub/remote/internal/audit"
	"github.com/kainotomo/ph-agent-hub/remote/internal/diff"
	phubplan "github.com/kainotomo/ph-agent-hub/remote/internal/plan"
	"github.com/kainotomo/ph-agent-hub/remote/internal/safefs"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

const (
	// ReviewOff applies changes without pausing.
	ReviewOff = "off"
	// ReviewDestructive pauses overwrites, edits and deletes (the default).
	ReviewDestructive = "destructive"
	// ReviewAlways pauses every mutation, including creates.
	ReviewAlways = "always"
)

// ValidReviewMode reports whether mode is a supported review setting.
func ValidReviewMode(mode string) bool {
	switch mode {
	case ReviewOff, ReviewDestructive, ReviewAlways:
		return true
	default:
		return false
	}
}

// ---------------------------------------------------------------- read

type ReadInput struct {
	Path     string `json:"path" jsonschema:"file path relative to the workspace root"`
	Offset   int    `json:"offset,omitempty" jsonschema:"1-based first line (default 1)"`
	Limit    int    `json:"limit,omitempty" jsonschema:"number of lines (default 2000, max 10000)"`
	MaxBytes int64  `json:"max_bytes,omitempty" jsonschema:"maximum bytes to read (default 4194304)"`
}

func (d *Deps) readFile(ctx context.Context, req *mcp.CallToolRequest, in ReadInput) *mcp.CallToolResult {
	if err := d.guard(); err != nil {
		return failure(err)
	}
	if in.Offset <= 0 {
		in.Offset = 1
	}
	if in.Limit <= 0 {
		in.Limit = 2000
	}
	if in.Limit > 10000 {
		in.Limit = 10000
	}
	data, truncated, sha, size, hashUnavailable, err := d.Root.ReadFileWithHash(in.Path, in.MaxBytes)
	if err != nil {
		return failure(err)
	}
	if bytes.IndexByte(data, 0) >= 0 {
		return failure(&safefs.Error{Code: "not_a_text_file", Message: "file appears to be binary: " + in.Path})
	}
	lines := strings.Split(string(data), "\n")
	start := in.Offset - 1
	if start >= len(lines) {
		start = len(lines)
	}
	end := start + in.Limit
	if end > len(lines) {
		end = len(lines)
	}
	next := 0
	if end < len(lines) {
		next = end + 1
	}
	body := strings.Join(lines[start:end], "\n")
	header := fmt.Sprintf(
		"[path=%s lines=%d-%d of %d next_offset=%d truncated=%t size=%d sha256=%s hash_unavailable=%t]",
		in.Path, start+1, end, len(lines), next, truncated || next > 0,
		size, sha, hashUnavailable,
	)
	text := header
	if body != "" {
		text += "\n" + body
	}
	return success(text, map[string]any{
		"path":             in.Path,
		"lines":            len(lines),
		"offset":           start + 1,
		"next_offset":      next,
		"truncated":        truncated || next > 0,
		"size":             size,
		"sha256":           sha,
		"hash_unavailable": hashUnavailable,
	})
}

// ---------------------------------------------------------------- write

type WriteInput struct {
	Path       string `json:"path" jsonschema:"file path relative to the workspace root"`
	Content    string `json:"content" jsonschema:"UTF-8 file content"`
	CreateDirs *bool  `json:"create_dirs,omitempty" jsonschema:"create missing parent directories (default true)"`
	Mode       string `json:"mode,omitempty" jsonschema:"octal file mode (default 0644, or keep the existing mode)"`
	// ExpectedSHA256 is the full-file hash returned by read_file. It is
	// required to overwrite an existing file and must be absent for a create.
	ExpectedSHA256 string `json:"expected_sha256,omitempty" jsonschema:"required to overwrite an existing file; use the sha256 returned by read_file"`
	ApprovalToken  string `json:"approval_token,omitempty" jsonschema:"-"`
}

func (d *Deps) writeFile(ctx context.Context, req *mcp.CallToolRequest, in WriteInput) *mcp.CallToolResult {
	if err := d.guard(); err != nil {
		return failure(err)
	}
	content := []byte(in.Content)
	if len(content) > safefs.MaxWriteBytes {
		return failure(&safefs.Error{Code: "content_too_large", Message: fmt.Sprintf("content exceeds %d bytes", safefs.MaxWriteBytes)})
	}
	exists, before, beforeSHA, currentMode, err := d.currentFile(in.Path)
	if err != nil {
		d.auditMutation("write_file", in.Path, "", nil, nil, 0, 0, "failed", "")
		return failure(err)
	}
	if err := checkExpected(in.ExpectedSHA256, beforeSHA, exists); err != nil {
		d.auditMutation("write_file", in.Path, "", before, nil, 0, 0, "failed", "")
		return failure(err)
	}
	mode, err := resolveMode(in.Mode, exists, currentMode)
	if err != nil {
		return failure(err)
	}
	createDirs := true
	if in.CreateDirs != nil {
		createDirs = *in.CreateDirs
	}
	op := "create"
	if exists {
		op = "update"
	}
	if d.reviewRequired("write_file", exists) {
		return d.reviewChange(reviewRequest{
			Tool:       "write_file",
			Path:       in.Path,
			Operation:  op,
			Mode:       modeString(mode),
			CreateDirs: createDirs,
			Content:    in.Content,
			Before:     before,
			After:      content,
			BeforeSHA:  beforeSHA,
			AfterSHA:   sha256Hex(content),
		})
	}
	if err := d.applyWrite(in.Path, content, mode, exists, createDirs); err != nil {
		d.auditMutation("write_file", in.Path, op, before, nil, 0, 0, "failed", "")
		return failure(err)
	}
	diffRes := diff.Unified(in.Path, before, content)
	d.auditMutation("write_file", in.Path, op, before, content, diffRes.Additions, diffRes.Deletions, "executed", "")
	return mutationSuccess("write_file", in.Path, op, len(content), mode, beforeSHA, sha256Hex(content), diffRes)
}

// ---------------------------------------------------------------- edit

type EditInput struct {
	Path           string `json:"path" jsonschema:"file path relative to the workspace root"`
	OldString      string `json:"old_string" jsonschema:"exact literal text to replace (must be unique unless replace_all)"`
	NewString      string `json:"new_string" jsonschema:"replacement text (may be empty)"`
	ReplaceAll     bool   `json:"replace_all,omitempty" jsonschema:"replace every occurrence"`
	ExpectedSHA256 string `json:"expected_sha256" jsonschema:"full-file sha256 returned by read_file"`
	ApprovalToken  string `json:"approval_token,omitempty" jsonschema:"-"`
}

func (d *Deps) editFile(ctx context.Context, req *mcp.CallToolRequest, in EditInput) *mcp.CallToolResult {
	if err := d.guard(); err != nil {
		return failure(err)
	}
	exists, before, beforeSHA, currentMode, err := d.currentFile(in.Path)
	if err != nil {
		d.auditMutation("edit_file", in.Path, "update", nil, nil, 0, 0, "failed", "")
		return failure(err)
	}
	if !exists {
		return failure(&safefs.Error{Code: "path_not_found", Message: "file does not exist: " + in.Path})
	}
	if err := checkExpected(in.ExpectedSHA256, beforeSHA, true); err != nil {
		d.auditMutation("edit_file", in.Path, "update", before, nil, 0, 0, "failed", "")
		return failure(err)
	}
	after, err := replaceLiteral(before, in.OldString, in.NewString, in.ReplaceAll)
	if err != nil {
		d.auditMutation("edit_file", in.Path, "update", before, nil, 0, 0, "failed", "")
		return failure(err)
	}
	if d.reviewRequired("edit_file", true) {
		return d.reviewChange(reviewRequest{
			Tool:       "edit_file",
			Path:       in.Path,
			Operation:  "update",
			Mode:       modeString(currentMode),
			OldString:  in.OldString,
			NewString:  in.NewString,
			ReplaceAll: in.ReplaceAll,
			Before:     before,
			After:      after,
			BeforeSHA:  beforeSHA,
			AfterSHA:   sha256Hex(after),
		})
	}
	if err := d.Root.WriteFileAtomic(in.Path, after, currentMode); err != nil {
		d.auditMutation("edit_file", in.Path, "update", before, nil, 0, 0, "failed", "")
		return failure(err)
	}
	diffRes := diff.Unified(in.Path, before, after)
	d.auditMutation("edit_file", in.Path, "update", before, after, diffRes.Additions, diffRes.Deletions, "executed", "")
	return mutationSuccess("edit_file", in.Path, "update", len(after), currentMode, beforeSHA, sha256Hex(after), diffRes)
}

// ---------------------------------------------------------------- delete

type DeleteInput struct {
	Path           string `json:"path" jsonschema:"file path relative to the workspace root"`
	ExpectedSHA256 string `json:"expected_sha256" jsonschema:"full-file sha256 returned by read_file"`
	ApprovalToken  string `json:"approval_token,omitempty" jsonschema:"-"`
}

func (d *Deps) deleteFile(ctx context.Context, req *mcp.CallToolRequest, in DeleteInput) *mcp.CallToolResult {
	if err := d.guard(); err != nil {
		return failure(err)
	}
	exists, before, beforeSHA, _, err := d.currentFile(in.Path)
	if err != nil {
		d.auditMutation("delete_file", in.Path, "delete", nil, nil, 0, 0, "failed", "")
		return failure(err)
	}
	if !exists {
		return failure(&safefs.Error{Code: "path_not_found", Message: "file does not exist: " + in.Path})
	}
	if err := checkExpected(in.ExpectedSHA256, beforeSHA, true); err != nil {
		d.auditMutation("delete_file", in.Path, "delete", before, nil, 0, 0, "failed", "")
		return failure(err)
	}
	if d.reviewRequired("delete_file", true) {
		return d.reviewChange(reviewRequest{
			Tool:      "delete_file",
			Path:      in.Path,
			Operation: "delete",
			Before:    before,
			After:     nil,
			BeforeSHA: beforeSHA,
			AfterSHA:  "",
		})
	}
	if err := d.Root.RemoveFile(in.Path); err != nil {
		d.auditMutation("delete_file", in.Path, "delete", before, nil, 0, 0, "failed", "")
		return failure(err)
	}
	diffRes := diff.Unified(in.Path, before, nil)
	d.auditMutation("delete_file", in.Path, "delete", before, nil, diffRes.Additions, diffRes.Deletions, "executed", "")
	return mutationSuccess("delete_file", in.Path, "delete", 0, 0, beforeSHA, "", diffRes)
}

// ---------------------------------------------------------------- apply plan

type ApplyPlanInput struct {
	PlanID         string `json:"plan_id" jsonschema:"plan id returned by the review prompt"`
	PlanSHA256     string `json:"plan_sha256" jsonschema:"canonical plan hash returned by the review prompt"`
	ExpectedSHA256 string `json:"expected_sha256" jsonschema:"pre-image hash the user reviewed"`
	ApprovalToken  string `json:"approval_token,omitempty" jsonschema:"-"`
}

func (d *Deps) applyPlan(ctx context.Context, req *mcp.CallToolRequest, in ApplyPlanInput) *mcp.CallToolResult {
	if err := d.guard(); err != nil {
		return failure(err)
	}
	if d.Plans == nil {
		return failure(&safefs.Error{Code: "plan_missing", Message: "the plan store is not configured"})
	}
	hash := approval.HashApplyPlan(in.PlanID, in.PlanSHA256, in.ExpectedSHA256)
	tokenID, refused := d.verifyWriteToken("apply_plan", hash, in.ApprovalToken)
	if refused != nil {
		d.auditMutation("apply_plan", "", "", nil, nil, 0, 0, "failed", "")
		return refused
	}
	p, err := d.Plans.Load(in.PlanID)
	if err != nil {
		return failure(planError(err))
	}
	if p.ConnectionID == "" || p.ConnectionID != d.ConnectionID || in.PlanSHA256 == "" || p.SHA256() != in.PlanSHA256 || p.BeforeSHA256 != in.ExpectedSHA256 {
		d.Plans.Delete(in.PlanID)
		return failure(&safefs.Error{Code: "plan_corrupt", Message: "the reviewed plan no longer matches its hash"})
	}

	exists, current, currentSHA, currentMode, err := d.currentFile(p.Path)
	if err != nil {
		d.Plans.Delete(in.PlanID)
		return failure(err)
	}
	var before, after []byte
	switch p.Tool {
	case "write_file":
		if p.BeforeSHA256 == "" {
			if exists {
				d.Plans.Delete(in.PlanID)
				return failure(staleError(p.Path, "the file already exists; the reviewed create cannot be applied"))
			}
			mode, err := resolveMode(p.Mode, false, 0)
			if err != nil {
				return failure(err)
			}
			if err := d.applyWrite(p.Path, []byte(p.Content), mode, false, p.CreateDirs); err != nil {
				d.Plans.Delete(in.PlanID)
				d.auditMutation("apply_plan", p.Path, "create", nil, nil, 0, 0, "failed", tokenID)
				return failure(err)
			}
			after = []byte(p.Content)
			if p.AfterSHA256 != sha256Hex(after) {
				d.Plans.Delete(in.PlanID)
				return failure(&safefs.Error{Code: "plan_corrupt", Message: "the reviewed plan content no longer matches its hash"})
			}
		} else {
			if !exists || currentSHA != p.BeforeSHA256 {
				d.Plans.Delete(in.PlanID)
				d.auditMutation("apply_plan", p.Path, "update", current, nil, 0, 0, "stale", tokenID)
				return failure(staleError(p.Path, "the file changed after review; re-read it and propose the change again"))
			}
			mode, err := resolveMode(p.Mode, true, currentMode)
			if err != nil {
				return failure(err)
			}
			if err := d.applyWrite(p.Path, []byte(p.Content), mode, true, p.CreateDirs); err != nil {
				d.Plans.Delete(in.PlanID)
				d.auditMutation("apply_plan", p.Path, "update", current, nil, 0, 0, "failed", tokenID)
				return failure(err)
			}
			before = current
			after = []byte(p.Content)
			if p.AfterSHA256 != sha256Hex(after) {
				d.Plans.Delete(in.PlanID)
				return failure(&safefs.Error{Code: "plan_corrupt", Message: "the reviewed plan content no longer matches its hash"})
			}
		}
	case "edit_file":
		if !exists || currentSHA != p.BeforeSHA256 {
			d.Plans.Delete(in.PlanID)
			d.auditMutation("apply_plan", p.Path, "update", current, nil, 0, 0, "stale", tokenID)
			return failure(staleError(p.Path, "the file changed after review; re-read it and propose the change again"))
		}
		after, err = replaceLiteral(current, p.OldString, p.NewString, p.ReplaceAll)
		if err == nil && p.AfterSHA256 != sha256Hex(after) {
			err = &safefs.Error{Code: "plan_corrupt", Message: "the reviewed plan content no longer matches its hash"}
		}
		if err != nil {
			d.Plans.Delete(in.PlanID)
			d.auditMutation("apply_plan", p.Path, "update", current, nil, 0, 0, "failed", tokenID)
			return failure(err)
		}
		if err := d.Root.WriteFileAtomic(p.Path, after, currentMode); err != nil {
			d.Plans.Delete(in.PlanID)
			d.auditMutation("apply_plan", p.Path, "update", current, nil, 0, 0, "failed", tokenID)
			return failure(err)
		}
		before = current
	case "delete_file":
		if !exists || currentSHA != p.BeforeSHA256 {
			d.Plans.Delete(in.PlanID)
			d.auditMutation("apply_plan", p.Path, "delete", current, nil, 0, 0, "stale", tokenID)
			return failure(staleError(p.Path, "the file changed after review; re-read it and propose the change again"))
		}
		if err := d.Root.RemoveFile(p.Path); err != nil {
			d.Plans.Delete(in.PlanID)
			d.auditMutation("apply_plan", p.Path, "delete", current, nil, 0, 0, "failed", tokenID)
			return failure(err)
		}
		before = current
	default:
		d.Plans.Delete(in.PlanID)
		return failure(&safefs.Error{Code: "plan_corrupt", Message: "unsupported plan tool"})
	}

	d.Plans.Delete(in.PlanID)
	diffRes := diff.Unified(p.Path, before, after)
	d.auditMutation("apply_plan", p.Path, p.Operation, before, after, diffRes.Additions, diffRes.Deletions, "executed", tokenID)
	text := fmt.Sprintf(
		"[apply_plan plan=%s path=%s op=%s before_sha256=%s after_sha256=%s additions=%d deletions=%d]",
		p.PlanID, p.Path, p.Operation, p.BeforeSHA256, p.AfterSHA256, diffRes.Additions, diffRes.Deletions,
	)
	return success(text, map[string]any{
		"plan_id":       p.PlanID,
		"path":          p.Path,
		"operation":     p.Operation,
		"before_sha256": p.BeforeSHA256,
		"after_sha256":  p.AfterSHA256,
		"additions":     diffRes.Additions,
		"deletions":     diffRes.Deletions,
	})
}

// ---------------------------------------------------------------- helpers

type reviewRequest struct {
	Tool       string
	Path       string
	Operation  string
	Mode       string
	CreateDirs bool
	Content    string
	OldString  string
	NewString  string
	ReplaceAll bool
	Before     []byte
	After      []byte
	BeforeSHA  string
	AfterSHA   string
}

func (d *Deps) reviewChange(req reviewRequest) *mcp.CallToolResult {
	diffRes := diff.Unified(req.Path, req.Before, req.After)
	if diffRes.Omitted != "" {
		return failure(&safefs.Error{
			Code:    "review_unavailable",
			Message: "cannot produce a reviewable diff (" + diffRes.Omitted + "); split the change or use a smaller edit",
		})
	}
	if d.Plans == nil {
		return failure(&safefs.Error{Code: "approval_unavailable", Message: "approval verification is unavailable; the file was not changed"})
	}
	if d.Approval == nil {
		return failure(&safefs.Error{Code: "approval_unavailable", Message: "approval verification is unavailable; the file was not changed"})
	}
	saved, err := d.Plans.Save(phubplan.Plan{
		ConnectionID: d.ConnectionID,
		Tool:         req.Tool,
		Path:         req.Path,
		Operation:    req.Operation,
		Mode:         req.Mode,
		CreateDirs:   req.CreateDirs,
		Content:      req.Content,
		OldString:    req.OldString,
		NewString:    req.NewString,
		ReplaceAll:   req.ReplaceAll,
		BeforeSHA256: req.BeforeSHA,
		AfterSHA256:  req.AfterSHA,
	})
	if err != nil {
		return failure(&safefs.Error{Code: "plan_error", Message: err.Error()})
	}
	planSHA := saved.SHA256()
	if planSHA == "" {
		d.Plans.Delete(saved.PlanID)
		return failure(&safefs.Error{Code: "plan_error", Message: "cannot hash the reviewed plan"})
	}
	hash := approval.HashApplyPlan(saved.PlanID, planSHA, req.BeforeSHA)
	data := map[string]any{
		"kind":            "write",
		"tool":            req.Tool,
		"plan_id":         saved.PlanID,
		"plan_sha256":     planSHA,
		"expected_sha256": req.BeforeSHA,
		"path":            req.Path,
		"operation":       req.Operation,
		"diff":            diffRes.Text,
		"diff_truncated":  diffRes.Truncated,
		"additions":       diffRes.Additions,
		"deletions":       diffRes.Deletions,
		"review_mode":     d.ReviewMode,
		"command_hash":    hash,
	}
	d.writeAudit(audit.Record{
		Tool:         req.Tool,
		Path:         req.Path,
		Operation:    req.Operation,
		BeforeSHA256: req.BeforeSHA,
		AfterSHA256:  req.AfterSHA,
		Additions:    diffRes.Additions,
		Deletions:    diffRes.Deletions,
		Result:       "approval_required",
		Approval:     "required",
	})
	return failureWithData("approval_required", "user approval is required before this file change", data)
}

func (d *Deps) reviewRequired(tool string, exists bool) bool {
	switch d.ReviewMode {
	case ReviewAlways:
		return true
	case ReviewDestructive:
		// A create has no pre-image to destroy. Every other write touches an
		// existing file (edit/delete always do).
		return tool != "write_file" || exists
	default:
		return false
	}
}

func (d *Deps) currentFile(rel string) (bool, []byte, string, os.FileMode, error) {
	info, err := d.Root.Stat(rel)
	if err != nil {
		if safefs.IsCode(err, "path_not_found") {
			return false, nil, "", 0, nil
		}
		return false, nil, "", 0, err
	}
	if info.IsDir() {
		return false, nil, "", 0, &safefs.Error{Code: "not_a_regular_file", Message: "not a regular file: " + rel}
	}
	data, truncated, err := d.Root.ReadFileLimit(rel, safefs.MaxWriteBytes)
	if err != nil {
		return false, nil, "", 0, err
	}
	if truncated || int64(len(data)) > safefs.MaxWriteBytes {
		return false, nil, "", 0, &safefs.Error{Code: "content_too_large", Message: "file is too large to edit: " + rel}
	}
	return true, data, sha256Hex(data), info.Mode().Perm(), nil
}

func checkExpected(expected, actual string, exists bool) error {
	expected = strings.TrimSpace(expected)
	if !exists {
		if expected != "" {
			return staleError("", "the file does not exist; omit expected_sha256 to create it")
		}
		return nil
	}
	if expected == "" {
		return staleError("", "the file exists; read it and pass its sha256 as expected_sha256 (current sha256="+actual+")")
	}
	if expected != actual {
		return staleError("", "the file changed since it was read; re-read it and retry (current sha256="+actual+")")
	}
	return nil
}

func staleError(path, message string) *safefs.Error {
	if path != "" {
		message = path + ": " + message
	}
	return &safefs.Error{Code: "stale_patch", Message: message}
}

func resolveMode(raw string, exists bool, current os.FileMode) (os.FileMode, error) {
	if raw == "" {
		if exists {
			return current.Perm(), nil
		}
		return 0o644, nil
	}
	value, err := strconv.ParseUint(strings.TrimPrefix(strings.TrimPrefix(raw, "0o"), "0O"), 8, 32)
	if err != nil {
		return 0, &safefs.Error{Code: "invalid_mode", Message: "mode must be octal"}
	}
	return os.FileMode(value).Perm(), nil
}

func modeString(mode os.FileMode) string {
	if mode == 0 {
		return ""
	}
	return fmt.Sprintf("%04o", mode.Perm())
}

func replaceLiteral(before []byte, old, new string, all bool) ([]byte, error) {
	if old == "" {
		return nil, &safefs.Error{Code: "invalid_arguments", Message: "old_string must be non-empty"}
	}
	if old == new {
		return nil, &safefs.Error{Code: "edit_noop", Message: "old_string and new_string are identical"}
	}
	occurrences := bytes.Count(before, []byte(old))
	if occurrences == 0 {
		return nil, &safefs.Error{Code: "edit_not_found", Message: "old_string was not found"}
	}
	if occurrences > 1 && !all {
		return nil, &safefs.Error{Code: "edit_not_unique", Message: fmt.Sprintf("old_string occurs %d times; make it unique or set replace_all", occurrences)}
	}
	var after []byte
	if all {
		after = bytes.ReplaceAll(before, []byte(old), []byte(new))
	} else {
		after = bytes.Replace(before, []byte(old), []byte(new), 1)
	}
	if len(after) > safefs.MaxWriteBytes {
		return nil, &safefs.Error{Code: "content_too_large", Message: "the edited file exceeds the write limit"}
	}
	return after, nil
}

func (d *Deps) applyWrite(rel string, content []byte, mode os.FileMode, exists, createDirs bool) error {
	if createDirs {
		dir := pathpkg.Dir(rel)
		if dir != "." {
			if err := d.Root.MkdirAll(dir, 0o755); err != nil {
				return err
			}
		}
	}
	if exists {
		return d.Root.WriteFileAtomic(rel, content, mode)
	}
	if err := d.Root.WriteFileAtomicNoReplace(rel, content, mode); err != nil {
		if safefs.IsCode(err, "file_exists") {
			return staleError(rel, "the file appeared after review")
		}
		return err
	}
	return nil
}

func (d *Deps) auditMutation(tool, path, op string, before, after []byte, added, deleted int, result, tokenID string) {
	d.writeAudit(audit.Record{
		Tool:         tool,
		Path:         path,
		Operation:    op,
		Bytes:        len(after),
		BeforeSHA256: shaOrEmpty(before),
		AfterSHA256:  shaOrEmpty(after),
		Additions:    added,
		Deletions:    deleted,
		Result:       result,
		Approval:     approvalMode(tokenID),
		TokenID:      tokenID,
	})
}

func mutationSuccess(tool, path, op string, bytesWritten int, mode os.FileMode, beforeSHA, afterSHA string, diffRes diff.Result) *mcp.CallToolResult {
	header := fmt.Sprintf(
		"[%s path=%s op=%s bytes=%d mode=%s before_sha256=%s after_sha256=%s additions=%d deletions=%d diff_truncated=%t]",
		tool, path, op, bytesWritten, modeString(mode), beforeSHA, afterSHA,
		diffRes.Additions, diffRes.Deletions, diffRes.Truncated,
	)
	text := header
	if diffRes.Text != "" {
		text += "\n```diff\n" + diffRes.Text + "```"
	}
	return success(text, map[string]any{
		"path":           path,
		"operation":      op,
		"bytes_written":  bytesWritten,
		"mode":           modeString(mode),
		"before_sha256":  beforeSHA,
		"after_sha256":   afterSHA,
		"additions":      diffRes.Additions,
		"deletions":      diffRes.Deletions,
		"diff_truncated": diffRes.Truncated,
		"diff_omitted":   diffRes.Omitted,
	})
}

func planError(err error) error {
	switch {
	case errors.Is(err, phubplan.ErrNotFound):
		return &safefs.Error{Code: "plan_missing", Message: "the reviewed plan is no longer available; propose the change again"}
	case errors.Is(err, phubplan.ErrExpired):
		return &safefs.Error{Code: "plan_expired", Message: "the reviewed plan expired; propose the change again"}
	case errors.Is(err, phubplan.ErrCorrupt):
		return &safefs.Error{Code: "plan_corrupt", Message: "the reviewed plan is corrupt; propose the change again"}
	default:
		return &safefs.Error{Code: "plan_error", Message: err.Error()}
	}
}

func shaOrEmpty(data []byte) string {
	if len(data) == 0 {
		return ""
	}
	return sha256Hex(data)
}
