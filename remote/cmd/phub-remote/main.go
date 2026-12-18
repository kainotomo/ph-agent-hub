//go:build linux

// phub-remote is the first-party SSH stdio helper for remote workspaces.
package main

import (
	"context"
	"flag"
	"fmt"
	"log/slog"
	"os"
	"os/signal"
	"path/filepath"
	"regexp"
	"runtime"
	"syscall"

	"github.com/kainotomo/ph-agent-hub/remote/internal/approval"
	"github.com/kainotomo/ph-agent-hub/remote/internal/audit"
	"github.com/kainotomo/ph-agent-hub/remote/internal/execx"
	"github.com/kainotomo/ph-agent-hub/remote/internal/install"
	"github.com/kainotomo/ph-agent-hub/remote/internal/plan"
	"github.com/kainotomo/ph-agent-hub/remote/internal/protocol"
	"github.com/kainotomo/ph-agent-hub/remote/internal/runs"
	"github.com/kainotomo/ph-agent-hub/remote/internal/safefs"
	"github.com/kainotomo/ph-agent-hub/remote/internal/sandbox"
	"github.com/kainotomo/ph-agent-hub/remote/internal/server"
	"github.com/kainotomo/ph-agent-hub/remote/internal/state"
	"github.com/kainotomo/ph-agent-hub/remote/internal/tools"
	"github.com/kainotomo/ph-agent-hub/remote/internal/version"
)

func main() {
	os.Exit(run(os.Args[1:]))
}

func run(args []string) int {
	if len(args) == 0 {
		usage()
		return 2
	}
	switch args[0] {
	case "mcp":
		return runMCP(args[1:])
	case "install":
		return runInstall(args[1:])
	case "uninstall":
		return runUninstall(args[1:])
	case "version", "--version", "-version":
		return runVersion()
	default:
		fmt.Fprintf(os.Stderr, "unknown command %q\n", args[0])
		usage()
		return 2
	}
}

func usage() {
	fmt.Fprintf(os.Stderr, `usage:
  phub-remote mcp --root <abs> --connection-id <id> [--read-only] [--workspace <rel>] [--run-id <id>] [--approval-pubkey <b64>] [--review-mode off|destructive|always] [--allow-network] [--allow-credentials] [flags]
  phub-remote install [--prefix ~/.local/bin] [--add-to-path]
  phub-remote uninstall [--purge-state] [--force]
  phub-remote --version
`)
}

func runVersion() int {
	fmt.Println(version.String())
	fmt.Println("protocol", version.Protocol)
	if abi, err := sandbox.DetectABI(); err != nil {
		fmt.Println("landlock unavailable")
	} else {
		fmt.Println("landlock abi", abi)
	}
	fmt.Println("go", runtime.Version(), runtime.GOOS+"/"+runtime.GOARCH)
	return 0
}

var idRe = regexp.MustCompile(`^[A-Za-z0-9_-]{1,64}$`)

func runMCP(args []string) int {
	fs := flag.NewFlagSet("mcp", flag.ContinueOnError)
	fs.SetOutput(os.Stderr)
	rootPath := fs.String("root", "", "absolute workspace root")
	connectionID := fs.String("connection-id", "", "connection id")
	stateKey := fs.String("state-key", "default", "opaque per-connection/user state key")
	stateDir := fs.String("state-dir", "", "state directory (default ~/.local/state/ph-agent-hub)")
	hubProtocol := fs.String("hub-protocol", version.Protocol, "hub protocol capability")
	runID := fs.String("run-id", "", "authoritative chat run id (binds approval tokens)")
	approvalPubkey := fs.String("approval-pubkey", "", "base64 Ed25519 public key for approval tokens")
	reviewMode := fs.String("review-mode", "destructive", "file review mode: off, destructive, or always")
	readOnly := fs.Bool("read-only", false, "make the workspace root read-only")
	workspaceFlag := fs.String("workspace", "", "session workspace relative to --root (default: the root)")
	allowNetwork := fs.Bool("allow-network", false, "do not deny network access")
	allowCredentials := fs.Bool("allow-credentials", false, "Issue #770 trusted agent shell: also grant ~/.ssh and ~/.config/gh")
	debug := fs.Bool("debug", false, "debug logging")
	defaults := execx.DefaultLimits()
	maxCPU := fs.Int("max-cpu-seconds", defaults.CPUSeconds, "RLIMIT_CPU seconds")
	maxFileMB := fs.Int64("max-file-size-mb", defaults.FileSizeBytes>>20, "RLIMIT_FSIZE MiB")
	maxFiles := fs.Int("max-open-files", defaults.OpenFiles, "RLIMIT_NOFILE")
	maxProcs := fs.Int("max-processes", defaults.Processes, "RLIMIT_NPROC")
	maxASMB := fs.Int64("max-address-space-mb", defaults.AddressSpaceByte>>20, "RLIMIT_AS MiB")
	if err := fs.Parse(args); err != nil {
		return 2
	}
	if *rootPath == "" || *connectionID == "" {
		fmt.Fprintln(os.Stderr, "mcp: --root and --connection-id are required")
		return 2
	}
	if !filepath.IsAbs(*rootPath) {
		fmt.Fprintln(os.Stderr, "mcp: --root must be absolute")
		return 2
	}
	if !idRe.MatchString(*connectionID) {
		fmt.Fprintln(os.Stderr, "mcp: invalid --connection-id")
		return 2
	}
	if !idRe.MatchString(*stateKey) {
		fmt.Fprintln(os.Stderr, "mcp: invalid --state-key")
		return 2
	}
	if *runID != "" && !idRe.MatchString(*runID) {
		fmt.Fprintln(os.Stderr, "mcp: invalid --run-id")
		return 2
	}
	if !tools.ValidReviewMode(*reviewMode) {
		fmt.Fprintln(os.Stderr, "mcp: --review-mode must be off, destructive, or always")
		return 2
	}

	level := slog.LevelInfo
	if *debug {
		level = slog.LevelDebug
	}
	logger := slog.New(slog.NewTextHandler(os.Stderr, &slog.HandlerOptions{Level: level}))

	root, err := safefs.Open(*rootPath)
	if err != nil {
		logger.Error("cannot open workspace root", "error", err)
		return 2
	}
	defer root.Close()

	// Issue #711 — the session's workspace inside the connection root.  It is
	// the directory a reset state starts in and the default path of search and
	// git.  A missing, escaping or non-directory path is a hard failure: the
	// hub then runs the session without workspace tools rather than silently
	// widening it to the connection root.
	workspaceAbs := ""
	if *workspaceFlag != "" {
		abs, absErr := root.Abs(*workspaceFlag)
		if absErr != nil {
			fmt.Fprintf(os.Stderr, "mcp: workspace_not_found: %v\n", absErr)
			return 2
		}
		workspaceAbs = abs
	}

	dir := *stateDir
	if dir == "" {
		dir, err = state.DefaultDir()
		if err != nil {
			logger.Error("cannot resolve state directory", "error", err)
			return 2
		}
	}
	if err := os.MkdirAll(dir, 0o700); err != nil {
		logger.Error("cannot create state directory", "error", err)
		return 2
	}
	_ = os.Chmod(dir, 0o700)
	stateTmp := filepath.Join(dir, "tmp", *stateKey)
	if err := os.MkdirAll(stateTmp, 0o700); err != nil {
		logger.Error("cannot create state tmp directory", "error", err)
		return 2
	}
	_ = os.Chmod(stateTmp, 0o700)

	store, err := state.NewStore(dir, *stateKey, root.Path())
	if err != nil {
		logger.Error("invalid state store", "error", err)
		return 2
	}
	store.DefaultCwd = workspaceAbs

	plans := plan.New(
		filepath.Join(dir, "plans-"+*stateKey),
		plan.DefaultTTL,
		plan.DefaultMaxEntries,
		plan.DefaultMaxBytes,
	)
	if err := plans.Prune(); err != nil {
		logger.Warn("cannot prune reviewed plans", "error", err)
	}

	auditWriter := audit.NewWriter(
		filepath.Join(dir, "audit-"+*stateKey+".log"),
		audit.DefaultMaxBytes,
	)

	var verifier *approval.Verifier
	if *approvalPubkey != "" && *runID != "" {
		verifier, err = approval.NewVerifier(
			*approvalPubkey,
			*connectionID,
			*runID,
			filepath.Join(dir, "used-tokens-"+*stateKey+".json"),
		)
		if err != nil {
			logger.Error("invalid approval configuration", "error", err)
			return 2
		}
	} else if *approvalPubkey != "" || *runID != "" {
		logger.Warn("approval configuration is incomplete; destructive commands will be refused",
			"run_id_set", *runID != "", "approval_pubkey_set", *approvalPubkey != "")
	}

	info := sandbox.Apply(sandbox.Options{
		Root:             root.Path(),
		StateDir:         dir,
		StateTmp:         stateTmp,
		ReadOnlyRoot:     *readOnly,
		Home:             sandbox.HomeDir(),
		DenyNetwork:      !*allowNetwork,
		AllowCredentials: *allowCredentials,
	})
	sandboxErr := ""
	if !info.Available {
		sandboxErr = info.ErrCode
		logger.Warn("landlock unavailable; tool calls will be refused", "code", info.ErrCode, "detail", info.Detail)
	} else {
		logger.Info("landlock applied", "abi", info.ABI, "read_only", info.ReadOnly,
			"workspace", workspaceAbs, "network_denied", info.NetworkDenied,
			"network_note", info.NetworkNote, "credentials_allowed", *allowCredentials)
	}

	limits := execx.Limits{
		CPUSeconds:       *maxCPU,
		FileSizeBytes:    *maxFileMB << 20,
		OpenFiles:        *maxFiles,
		Processes:        *maxProcs,
		AddressSpaceByte: *maxASMB << 20,
	}
	runner := &execx.Runner{
		Root:     root,
		Store:    store,
		StateTmp: stateTmp,
		Limits:   limits,
		Logger:   logger,
	}
	registry := runs.New(logger, runs.DefaultMaxRuns, runs.DefaultTTL)
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM, syscall.SIGHUP)
	defer stop()
	go registry.Janitor(ctx)

	deps := &tools.Deps{
		Root:          root,
		Store:         store,
		Runner:        runner,
		Runs:          registry,
		Plans:         plans,
		SandboxErr:    sandboxErr,
		NetworkDenied: info.NetworkDenied,
		ConnectionID:  *connectionID,
		RunID:         *runID,
		ReviewMode:    *reviewMode,
		Workspace:     workspaceAbs,
		Approval:      verifier,
		Audit:         auditWriter,
		Logger:        logger,
	}
	srv := server.New(deps, info, logger)

	reader, err := protocol.Gate(os.Stdin, os.Stdout, *hubProtocol)
	if err != nil {
		logger.Error("hub protocol gate refused the connection", "error", err)
		return 3
	}
	defer registry.KillAll()
	if err := server.Run(ctx, srv, reader, os.Stdout); err != nil {
		logger.Error("mcp server stopped", "error", err)
		return 1
	}
	logger.Info("mcp server exited")
	return 0
}

func runInstall(args []string) int {
	fs := flag.NewFlagSet("install", flag.ContinueOnError)
	fs.SetOutput(os.Stderr)
	prefix := fs.String("prefix", "", "install directory (default ~/.local/bin)")
	addPath := fs.Bool("add-to-path", false, "append a marked PATH block to ~/.profile")
	if err := fs.Parse(args); err != nil {
		return 2
	}
	res, err := install.Install(install.Options{Prefix: *prefix, AddToPath: *addPath})
	if err != nil {
		printErr(err)
		return 1
	}
	fmt.Printf("installed %s (sha256 %s)\n", res.Path, res.SHA256)
	if !*addPath {
		fmt.Println("add this to PATH if needed: export PATH=\"" + filepath.Dir(res.Path) + ":$PATH\"")
	}
	return 0
}

func runUninstall(args []string) int {
	fs := flag.NewFlagSet("uninstall", flag.ContinueOnError)
	fs.SetOutput(os.Stderr)
	purge := fs.Bool("purge-state", false, "also remove ~/.local/state/ph-agent-hub")
	force := fs.Bool("force", false, "remove the binary even if its checksum changed")
	if err := fs.Parse(args); err != nil {
		return 2
	}
	if err := install.Uninstall(*purge, *force); err != nil {
		printErr(err)
		return 1
	}
	fmt.Println("uninstalled phub-remote")
	return 0
}

func printErr(err error) {
	if coder, ok := err.(interface{ Code() string }); ok {
		fmt.Fprintf(os.Stderr, "%s: %v\n", coder.Code(), err)
		return
	}
	fmt.Fprintln(os.Stderr, err)
}
