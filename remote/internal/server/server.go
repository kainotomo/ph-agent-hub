//go:build linux

// Package server wires the MCP server and its capabilities.
package server

import (
	"context"
	"io"
	"log/slog"

	"github.com/kainotomo/ph-agent-hub/remote/internal/policy"
	"github.com/kainotomo/ph-agent-hub/remote/internal/sandbox"
	"github.com/kainotomo/ph-agent-hub/remote/internal/tools"
	"github.com/kainotomo/ph-agent-hub/remote/internal/version"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

// New builds the MCP server and registers every tool.
func New(deps *tools.Deps, info sandbox.Info, logger *slog.Logger) *mcp.Server {
	caps := &mcp.ServerCapabilities{
		Tools: &mcp.ToolCapabilities{ListChanged: false},
	}
	extension := map[string]any{
		"protocol":       version.Protocol,
		"helper_version": version.Version,
		"landlock_abi":   info.ABI,
		"network_denied": info.NetworkDenied,
		// Issue #711 — report the additive launch flags.
		"read_only":        info.ReadOnly,
		"workspace":        deps.Workspace,
		"state_persistent": true,
		"policy_version":   policy.Version,
		"approval": map[string]any{
			"supported":    deps.Approval != nil,
			"token_format": "ed25519-v1",
			"replay_store": "state-dir",
		},
		"audit": map[string]any{"local": "0600-jsonl"},
		"tools": []string{
			"exec", "read_file", "write_file", "search", "git_status",
			"git_diff", "run_start", "run_output", "run_cancel", "state_reset",
		},
	}
	caps.Experimental = map[string]any{version.Protocol: extension}
	caps.AddExtension(version.Protocol, extension)

	instructions := "Remote workspace helper. Paths are relative to the bound workspace root; commands run with Landlock confinement and a persistent cwd/env."
	if info.NetworkDenied {
		instructions += " Network access is denied: commands cannot reach a remote; repository delivery belongs to the hub tools or must run outside the agent."
	}
	s := mcp.NewServer(
		&mcp.Implementation{Name: version.Name, Version: version.Version},
		&mcp.ServerOptions{
			Capabilities: caps,
			Logger:       logger,
			Instructions: instructions,
		},
	)
	tools.Register(s, deps)
	return s
}

// Run serves MCP over the supplied stdio-like transport.
func Run(ctx context.Context, s *mcp.Server, r io.ReadCloser, w io.WriteCloser) error {
	return s.Run(ctx, &mcp.IOTransport{Reader: r, Writer: w})
}
