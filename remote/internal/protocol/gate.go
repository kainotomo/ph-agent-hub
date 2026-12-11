// Package protocol performs the hub-protocol preflight before the MCP server
// sees the first initialize request.
package protocol

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"

	"github.com/kainotomo/ph-agent-hub/remote/internal/version"
)

const (
	// CodeUnsupportedHubProtocol is the JSON-RPC server error for a mismatch.
	CodeUnsupportedHubProtocol = -32010
	// MaxInitializeBytes bounds the preflight line.
	MaxInitializeBytes = 1 << 20
)

// ErrUnsupported is returned when the hub speaks a protocol this helper does
// not implement.
var ErrUnsupported = errors.New("unsupported hub protocol")

type envelope struct {
	JSONRPC string          `json:"jsonrpc"`
	ID      json.RawMessage `json:"id"`
	Method  string          `json:"method"`
}

type replayReader struct {
	r io.Reader
}

func (r *replayReader) Read(p []byte) (int, error) { return r.r.Read(p) }
func (r *replayReader) Close() error               { return nil }

// Gate consumes the first JSON-RPC line. If it is an initialize request from
// an unknown hub protocol, it writes a named JSON-RPC error and returns
// ErrUnsupported. Otherwise it returns a reader that replays the consumed
// line before the remaining stream.
func Gate(in io.Reader, out io.Writer, expected string) (io.ReadCloser, error) {
	if expected == "" {
		expected = version.Protocol
	}
	br := bufio.NewReaderSize(in, 64*1024)
	line, err := readLine(br)
	if err != nil {
		return nil, fmt.Errorf("invalid_initialize: %w", err)
	}
	var env envelope
	if err := json.Unmarshal(line, &env); err != nil {
		writeError(out, nil, -32700, "parse_error", "initialize is not valid JSON", nil)
		return nil, fmt.Errorf("invalid_initialize: %w", err)
	}
	if env.Method != "initialize" && env.Method != "server/discover" {
		writeError(out, env.ID, -32600, "invalid_request", "first request must be initialize or server/discover", nil)
		return nil, fmt.Errorf("invalid_initialize: first method is %q", env.Method)
	}
	if expected != version.Protocol {
		writeError(out, env.ID, CodeUnsupportedHubProtocol, "unsupported_hub_protocol",
			"this helper supports "+version.Protocol,
			map[string]any{"supported": version.Protocol, "received": expected})
		return nil, ErrUnsupported
	}
	return &replayReader{r: io.MultiReader(bytes.NewReader(line), br)}, nil
}

func readLine(br *bufio.Reader) ([]byte, error) {
	var buf []byte
	for {
		chunk, err := br.ReadSlice('\n')
		buf = append(buf, chunk...)
		if len(buf) > MaxInitializeBytes {
			return nil, errors.New("initialize line too large")
		}
		if err == nil {
			return buf, nil
		}
		if errors.Is(err, bufio.ErrBufferFull) {
			continue
		}
		if errors.Is(err, io.EOF) && len(buf) > 0 {
			return buf, nil
		}
		return nil, err
	}
}

func writeError(out io.Writer, id json.RawMessage, code int, name, message string, data any) {
	if len(id) == 0 {
		id = json.RawMessage("null")
	}
	payload := map[string]any{
		"jsonrpc": "2.0",
		"id":      id,
		"error": map[string]any{
			"code":    code,
			"message": name + ": " + message,
			"data":    data,
		},
	}
	b, err := json.Marshal(payload)
	if err != nil {
		return
	}
	_, _ = out.Write(append(b, '\n'))
}
