// Package version carries the helper identity and the wire protocol it speaks.
package version

const (
	// Name is the helper name reported in MCP initialize and --version.
	Name = "phub-remote"
	// Protocol is the only hub/helper protocol this build accepts.
	Protocol = "phub-remote/2"
)

// Version is replaced at build time with -ldflags "-X .../internal/version.Version=…".
var Version = "0.2.0"

// String is the first line of --version and of the MCP serverInfo.
func String() string {
	return Name + " " + Version
}
