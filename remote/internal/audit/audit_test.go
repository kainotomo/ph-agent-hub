package audit

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"time"
)

func TestEmptyTS(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "test.log")

	// Create writer with custom now for deterministic time
	w := NewWriter(path, 1<<20)
	w.Now = func() time.Time { return time.Unix(0, 0).UTC() }

	// Create a record with empty TS
	exitCode := 0
	record := Record{
		TS:           "",
		ConnectionID: "conn1",
		Tool:         "test",
		Command:      "echo hello",
		Cwd:          "/tmp",
		ExitCode:     &exitCode,
		Result:       "executed",
	}

	if err := w.Write(record); err != nil {
		t.Fatalf("Write failed: %v", err)
	}

	// Check file exists
	if _, err := os.Stat(path); os.IsNotExist(err) {
		t.Fatal("file not created")
	}

	// Check mode is 0600
	info, err := os.Stat(path)
	if err != nil {
		t.Fatalf("stat failed: %v", err)
	}
	if info.Mode()&0777 != 0600 {
		t.Fatalf("expected mode 0600, got %o", info.Mode()&0777)
	}

	// Read and parse JSON
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read failed: %v", err)
	}

	var parsed Record
	if err := json.Unmarshal(data[:len(data)-1], &parsed); err != nil {
		t.Fatalf("parse failed: %v", err)
	}

	if parsed.Result != "executed" {
		t.Errorf("expected result=executed, got %s", parsed.Result)
	}

	if parsed.TS == "" {
		t.Error("expected non-empty TS")
	}

	if parsed.Command == "" {
		t.Error("expected command present")
	}
}

func TestCommandTruncation(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "test.log")

	const maxChars = MaxCommandChars
	longCommand := strings.Repeat("x", maxChars+100)

	w := NewWriter(path, 1<<20)
	record := Record{
		Tool:    "test",
		Command: longCommand,
		Result:  "executed",
	}

	if err := w.Write(record); err != nil {
		t.Fatalf("Write failed: %v", err)
	}

	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read failed: %v", err)
	}

	var parsed Record
	if err := json.Unmarshal(data[:len(data)-1], &parsed); err != nil {
		t.Fatalf("parse failed: %v", err)
	}

	if len(parsed.Command) > maxChars {
		t.Errorf("command not truncated, len=%d, max=%d", len(parsed.Command), maxChars)
	}
}

func TestRotation(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "test.log")

	w := NewWriter(path, 200)

	// Write 10 records with 60-char command
	for i := 0; i < 10; i++ {
		record := Record{
			Tool:    "test",
			Command: strings.Repeat("x", 60),
			Result:  "executed",
		}
		if err := w.Write(record); err != nil {
			t.Fatalf("Write failed: %v", err)
		}
	}

	// Check .1 exists
	if _, err := os.Stat(path + ".1"); os.IsNotExist(err) {
		t.Fatal(".1 file not created")
	}

	// Check both files have mode 0600
	for _, path := range []string{path, path + ".1"} {
		info, err := os.Stat(path)
		if err != nil {
			t.Fatalf("stat %s failed: %v", path, err)
		}
		if info.Mode()&0777 != 0600 {
			t.Fatalf("expected mode 0600 for %s, got %o", path, info.Mode()&0777)
		}
	}
}

func TestApprovalFields(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "test.log")

	w := NewWriter(path, 1<<20)

	exitCode := 42
	record := Record{
		Approval:  "token",
		TokenID:   "t1",
		ExitCode:  &exitCode,
		Cancelled: true,
		Tool:      "test",
		Result:    "approval_required",
	}

	if err := w.Write(record); err != nil {
		t.Fatalf("Write failed: %v", err)
	}

	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read failed: %v", err)
	}

	var parsed Record
	if err := json.Unmarshal(data[:len(data)-1], &parsed); err != nil {
		t.Fatalf("parse failed: %v", err)
	}

	if parsed.Approval != "token" {
		t.Errorf("expected approval=token, got %s", parsed.Approval)
	}
	if parsed.TokenID != "t1" {
		t.Errorf("expected token_id=t1, got %s", parsed.TokenID)
	}
	if parsed.ExitCode == nil || *parsed.ExitCode != 42 {
		t.Errorf("expected exit_code=42, got %v", parsed.ExitCode)
	}
	if !parsed.Cancelled {
		t.Error("expected cancelled=true")
	}
}

func TestParentDirCreation(t *testing.T) {
	dir := t.TempDir()
	// Create a nested path that doesn't exist
	path := filepath.Join(dir, "a", "b", "c", "test.log")

	w := NewWriter(path, 1<<20)
	record := Record{Tool: "test", Result: "executed"}

	if err := w.Write(record); err != nil {
		t.Fatalf("Write failed: %v", err)
	}

	if _, err := os.Stat(path); os.IsNotExist(err) {
		t.Fatal("file not created")
	}
}

func TestMaxBytesZeroUsesDefault(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "test.log")

	// MaxBytes 0 should use DefaultMaxBytes
	w := NewWriter(path, 0)

	record := Record{Tool: "test", Result: "executed"}

	if err := w.Write(record); err != nil {
		t.Fatalf("Write failed: %v", err)
	}

	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read failed: %v", err)
	}

	if len(data) == 0 {
		t.Error("no line written")
	}
}
