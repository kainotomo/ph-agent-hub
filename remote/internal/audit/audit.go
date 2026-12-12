package audit

import (
	"encoding/json"
	"os"
	"path/filepath"
	"sync"
	"time"
)

const DefaultMaxBytes int64 = 5 << 20
const MaxCommandChars = 4096

type Record struct {
	TS           string `json:"ts"`
	ConnectionID string `json:"connection_id"`
	RunID        string `json:"run_id,omitempty"`
	Tool         string `json:"tool"`
	Command      string `json:"command,omitempty"`
	Cwd          string `json:"cwd,omitempty"`
	ExitCode     *int   `json:"exit_code,omitempty"`
	DurationMS   int64  `json:"duration_ms,omitempty"`
	Cancelled    bool   `json:"cancelled,omitempty"`
	TimedOut     bool   `json:"timed_out,omitempty"`
	Result       string `json:"result"`
	Approval     string `json:"approval,omitempty"`
	TokenID      string `json:"token_id,omitempty"`
	Path         string `json:"path,omitempty"`
	Operation    string `json:"operation,omitempty"`
	Bytes        int    `json:"bytes,omitempty"`
	SHA256       string `json:"sha256,omitempty"`
	BeforeSHA256 string `json:"before_sha256,omitempty"`
	AfterSHA256  string `json:"after_sha256,omitempty"`
	Additions    int    `json:"additions,omitempty"`
	Deletions    int    `json:"deletions,omitempty"`
}

type Writer struct {
	Path     string
	MaxBytes int64
	Now      func() time.Time
	mu       sync.Mutex
}

func NewWriter(path string, maxBytes int64) *Writer {
	if maxBytes <= 0 {
		maxBytes = DefaultMaxBytes
	}
	return &Writer{
		Path:     path,
		MaxBytes: maxBytes,
		Now:      nowFunc,
	}
}

func nowFunc() time.Time {
	return time.Now().UTC()
}

func (w *Writer) Write(record Record) error {
	if w.Path == "" {
		return nil
	}
	dir := filepath.Dir(w.Path)
	if dir != "." && dir != "" {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			return err
		}
	}
	if record.TS == "" {
		now := time.Now
		if w.Now != nil {
			now = w.Now
		}
		record.TS = now().UTC().Format(time.RFC3339Nano)
	}
	if len(record.Command) > MaxCommandChars {
		record.Command = record.Command[:MaxCommandChars]
	}
	data, err := json.Marshal(record)
	if err != nil {
		return err
	}
	line := append(data, '\n')

	// Serialize size check, rotation and append so concurrent tool calls can
	// never interleave a line or rotate under each other.
	w.mu.Lock()
	defer w.mu.Unlock()

	if w.MaxBytes > 0 {
		var currentSize int64
		if info, statErr := os.Stat(w.Path); statErr == nil {
			currentSize = info.Size()
		}
		if currentSize+int64(len(line)) > w.MaxBytes {
			rotated := w.Path + ".1"
			_ = os.Remove(rotated)
			if err := os.Rename(w.Path, rotated); err != nil && !os.IsNotExist(err) {
				return err
			}
		}
	}

	f, err := os.OpenFile(w.Path, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o600)
	if err != nil {
		return err
	}
	_, writeErr := f.Write(line)
	closeErr := f.Close()
	if writeErr != nil {
		return writeErr
	}
	return closeErr
}
