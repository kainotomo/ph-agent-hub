# PH Agent Hub Documentation

This folder contains role-based and architecture-focused documentation for PH Agent Hub.

## Start Here

- New evaluator: read [../README.md](../README.md)
- End user: read [user-guide.md](user-guide.md)
- Admin or manager: read [admin-guide.md](admin-guide.md)
- Developer: read [architecture-overview.md](architecture-overview.md)
- Deployment operator: read [deployment.md](deployment.md)

## Recommended Reading Paths

### 1) Evaluate In 10 Minutes

1. [../README.md](../README.md)
2. [architecture-overview.md](architecture-overview.md)
3. [deployment.md](deployment.md)

### 2) Run As Admin

1. [admin-guide.md](admin-guide.md)
2. [deployment.md](deployment.md)
3. [data-model.md](data-model.md)

### 3) Build Features As Developer

1. [architecture-overview.md](architecture-overview.md)
2. [backend-architecture.md](backend-architecture.md)
3. [frontend-architecture.md](frontend-architecture.md)
4. [agent-framework-integration.md](agent-framework-integration.md)
5. [security-testing.md](security-testing.md) — security test suite reference
6. [testing-guide.md](testing-guide.md) — full test suite guide and patterns

## Full Index

- [admin-guide.md](admin-guide.md)
- [agent-framework-integration.md](agent-framework-integration.md)
- [architecture-overview.md](architecture-overview.md)
- [backend-architecture.md](backend-architecture.md)
- [browser-tool.md](browser-tool.md) — the interactive browser tool (#783): read-only vs interactive mode, the 13 session-scoped verbs, the browser worker service, the three-layer egress/live-run security model and the tool-config keys
- [CHANGELOG.md](../CHANGELOG.md) — release history
- [configuration.md](configuration.md) — every environment variable and `/admin/settings` knob, generated from the settings registry (#765)
- [data-model.md](data-model.md)
- [deepseek-stabilizer.md](deepseek-stabilizer.md)
- [deployment.md](deployment.md)
- [embed-widget.md](embed-widget.md)
- [frontend-architecture.md](frontend-architecture.md)
- [remote-workspaces.md](remote-workspaces.md) — remote workspace epic (#688): connections (#692), SSH execution plane (#693), command approvals + audit (#694), reviewed file edits (#695) and helper install/update (#697)
- [remote-workspaces-gate.md](remote-workspaces-gate.md) — remote workspace validation gate (Issue #693; also covers the #694/#695 approval and review criteria)
- [security-testing.md](security-testing.md)
- [testing-guide.md](testing-guide.md)
- [user-guide.md](user-guide.md)
- [workspace-credentials.md](workspace-credentials.md) — credentials and network confinement in a remote workspace (#705, #712): what the helper can reach, the decision behind the current split, GitHub delivery preflight/errors, and which tool to use for which operation
- [workspace-terminal.md](workspace-terminal.md) — the workspace right rail terminal (#737, #738, #739): the plain-SSH PTY privilege model, who may open one and the limits, audit, transport/routing decisions, and what is out of scope
