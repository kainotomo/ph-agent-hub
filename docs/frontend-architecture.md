# Frontend Architecture — PH Agent Hub

The frontend of PH Agent Hub is a single React web application that exposes two protected product areas:

- **Chat Area** for end users
- **Admin Area** for administrators

This document defines the shared frontend architecture that sits above both areas.

---

## 1. Frontend Role in the System

The frontend is a thin client over the backend and the Microsoft Agent Framework runtime.

The frontend is responsible for:

- authentication and token refresh UX
- route protection and role-aware navigation
- rendering chat conversations and streamed agent output
- rendering administrative resources and CRUD screens
- file upload UX
- prompt, template, skill, and configuration selection UIs

The frontend is **not** responsible for:

- running agents or workflows
- executing tools
- enforcing authorization rules
- storing authoritative conversation or configuration state

Those responsibilities remain in the backend.

---

## 2. Guiding Principles

### **2.1 One App, Two Areas**
- One React codebase
- One deployable frontend service
- Separate route domains, layouts, and feature modules for chat and admin

### **2.2 Backend-Authoritative Behavior**
- The backend owns sessions, prompts, templates, skills, tools, permissions, and agent execution
- Frontend role checks are for UX only; backend authorization is authoritative

### **2.3 Shared Foundation**
- Shared authentication provider
- Shared API client
- Shared design system and UI primitives
- Shared query, mutation, and error handling patterns

### **2.4 Controlled Specialization**
- Chat area uses fully custom React components
- Admin area uses Ant Design 5 components with responsive Table/Card layouts
- Analytics, logs, and agent-specific operational views remain custom when needed

---

## 3. Technology Stack

Recommended stack:

- **React**
- **TypeScript**
- **React Router**
- **TanStack Query** for data fetching and mutations
- **SSE** ([`@microsoft/fetch-event-source`](https://github.com/Azure/fetch-event-source)) for streaming responses and agent events — see [backend-architecture.md](backend-architecture.md) §11
- **Ant Design 5** — the design system for both chat and admin areas

The frontend should remain framework-light and avoid duplicating backend behavior.

---

## 4. High-Level Architecture

```
┌──────────────────────────────────────────────────────┐
│             Frontend React Web App                  │
│                                                      │
│  ┌────────────────────┐  ┌────────────────────────┐  │
│  │   Chat Area        │  │      Admin Area         │  │
│  │ - chat sessions    │  │ - users/tenants        │  │
│  │ - streaming UI     │  │ - models/tools         │  │
│  │ - files/templates  │  │ - templates/skills     │  │
│  │ - prompts/skills   │  │ - analytics/settings   │  │
│  │ - memory manager   │  │ role-aware: admin sees │  │
│  │ - tool activation  │  │ all; manager sees only │  │
│  │ - personal skills  │  │ their tenant scope     │  │
│  └────────────────────┘  └────────────────────────┘  │
│                                                      │
│  Shared: auth, API client, tenant context, routing   │
└───────────────────────────────┬──────────────────────┘
                                │ REST + SSE (text/event-stream)
                                ▼
┌──────────────────────────────────────────────────────┐
│          Backend + Microsoft Agent Framework        │
└──────────────────────────────────────────────────────┘
```

---

## 5. Route Structure

Route domains:

```
/
/login
/chat
/chat/:sessionId
/demo                               — public demo page
/widget                             — embed iframe (no auth, guest token)
/admin
/admin/users
/admin/tenants
/admin/models
/admin/tools
/admin/mcp-servers
/admin/groups                       — model/tool group management
/admin/templates
/admin/skills
/admin/memories
/admin/rag-documents                 — RAG document management
/admin/embed                        — embed widget configuration
/admin/sessions                     — administrative session viewer
/admin/background-tasks             — background agent task list & management
/admin/scheduled-tasks              — scheduled agent task CRUD & management
/admin/audit                        — audit log viewer
/admin/analytics
/admin/settings
```

Admin routes under `/admin/tenants` and `/admin/settings` are visible to `admin` only. All other `/admin` routes are accessible to both `admin` and `manager`, with the backend enforcing tenant scope for managers.

---

## 6. Shared Frontend Modules

Suggested structure:

```
/frontend
  /src
    /app
      App.tsx
      router.tsx
    /providers
      AuthProvider.tsx
      QueryProvider.tsx
      TenantProvider.tsx
    /services
      api.ts
      auth.ts
    /shared
      /components
      /layouts
      /theme
      /utils
    /features
      /chat
      /admin
```

The chat and admin areas should share foundations, but not implementation details that make the code harder to reason about.

---

## 7. Authentication and Access Control

- JWT is stored in memory, not localStorage
- Initial app bootstrap loads authenticated user, role, and tenant context
- Three roles carried in JWT: `admin`, `manager`, `user`
- Route guards:
  - `user` role → chat area only
  - `manager` role → chat area + admin area (tenant-scoped)
  - `admin` role → full access to chat and admin areas
- Backend enforces all authorization rules on every protected endpoint

### Administrator Impersonation (Issue #679)

Admins can impersonate an active manager/user from **Admin → Users**. The
`AuthProvider` swaps its in-memory access token for a short-lived
impersonation token, keeps the admin token/profile in a ref, clears the React
Query cache to avoid mixing identities, and renders a fixed
`ImpersonationBanner` on every route with an explicit **Exit impersonation**
action. The session is memory-only (no `localStorage`/`sessionStorage`): a
reload restores the admin from the refresh cookie. `api.ts` refuses to
auto-refresh while impersonating, so a 401 exits the session instead of
silently turning the target back into the admin. Expiry, target
deactivation/deletion, and a target promotion to admin all take the same exit
path. Logging out while impersonating signs the admin out because the refresh
cookie belongs to the admin.

---

## 8. Embed Widget

The embeddable chat widget uses a separate architecture from the main SPA:

- **`WidgetPage`** (`src/features/chat/routes/WidgetPage.tsx`) — a lightweight React
  page loaded inside an iframe on the host website. Reads `?token=` from URL, fetches
  the embed config, stores the guest JWT via `api.ts`'s `setToken()`, and renders
  `ChatWindow` with `embedded={true}`.
- **`ChatWindow` embedded mode** — the `embedded` prop hides the sidebar, model/template/
  skill selectors, settings drawers, and other chrome. Only the message list, input
  area, and minimal header are shown. The context indicator is also hidden.
- **`embed.js`** (`public/embed.js`) — a ~3 KB vanilla JS loader script injected by
  the host website's `<script>` tag. Creates a floating bubble + drawer (or inline
  iframe) and communicates with the iframe via `window.postMessage`.
- **No auth provider required** — the widget uses guest JWT tokens instead of the
  `AuthProvider`'s user login flow. The `WidgetPage` is a public route (no `RouteGuard`).

See [`embed-widget.md`](embed-widget.md) for the full widget documentation.

This keeps the frontend simple while preserving a strong security model.

---

## 8. Data Access and Streaming

### **8.1 Standard Resource Access**
- REST API for users, tenants, models, tools, MCP servers, templates, prompts, skills, memories, logs, and settings
- Shared data layer for query caching, loading states, and mutation flows

### **8.2 Agent Interaction**
- Streaming responses are delivered from the backend to the chat area
- The frontend renders tokens, tool activity, progress states, and final results
- Agent sessions remain backend-owned and are rehydrated through backend APIs

---

## 9. UI Component Layer

The UI is built directly on **Ant Design 6** (`antd`) with `@ant-design/icons` 6. Refine (and `@refinedev/antd`) was removed in 3.22.0 as unused, so admin screens compose Ant Design components (tables, forms, drawers, modals) and the shared feature modules instead of a CRUD framework. The chat area and the admin area share the same Ant Design theme from the root `ConfigProvider`.

---

## 10. Mobile Support and Progressive Web App (PWA)

The frontend is designed to be mobile-friendly and installable as a PWA on Android and iOS devices.

### **10.1 Responsive Design**
- All chat area layouts must be responsive and usable on small screens
- Ant Design Grid (`Row`/`Col` + `useBreakpoint`) is used for adaptive layouts instead of TailwindCSS responsive prefixes
- The admin area should be functional on tablet and above; full mobile optimization is secondary for admin screens

### **10.2 PWA Requirements**
The frontend must ship as a valid PWA. The required artifacts are:

- **`manifest.json`** — declares app name, short name, icons (192×192 and 512×512 PNG), theme color, background color, and `display: "standalone"`
- **Service Worker** — handles asset caching and enables offline shell loading; use `vite-plugin-pwa` (Workbox-based) to generate this automatically
- **HTTPS** — required for PWA installation and already mandatory for JWT authentication

### **10.3 Installation Behavior**

| Platform | Browser | Install mechanism |
|---|---|---|
| Android | Chrome | Automatic install prompt when manifest + service worker are detected |
| iOS | Safari | Manual: user taps Share → "Add to Home Screen" |
| Desktop | Chrome / Edge | Install button appears in the address bar |

On Android, Chrome automatically shows an install prompt. On iOS, installation is manual through Safari's Share menu — this is an OS-level constraint and cannot be changed.

### **10.4 PWA Scope**
The PWA install targets the **Chat Area** as the primary experience. The admin area is accessible once installed but is not the primary mobile use case.

### **10.5 Implementation Notes**
- Use `vite-plugin-pwa` to generate the service worker and manifest during the build
- Cache the app shell (HTML, JS, CSS) for fast load on repeat visits
- Do not cache backend API responses in the service worker; data freshness is handled by TanStack Query
- **Browser notifications** (Issue #619) are client-side only: a tab that stays open shows an OS notification when a run finishes while the page is hidden, unfocused, or showing a different session. Runs this tab starts are registered with the status store immediately, so a run that begins and ends between two polls is still reported; the hidden cadence drops from 15 s to 5 s while such a run is active. There is no Web Push subscription, so a closed tab receives nothing at that moment; the backend records qualifying finishes for the bell instead (`services/run_notifications.py`). Permission is requested only from the `/settings` switch, and `public/sw-notifications.js` (Workbox `importScripts`) handles notification clicks.
- The tab title shows an unread count while completions are unread — the permission-free fallback when notifications are denied or unsupported.
- In-app notifications (bell icon, count badge, dropdown panel) are supported for all users via the `/api/notifications` endpoints (see [backend-architecture.md](backend-architecture.md) §3.21)
- **Mobile composer (Issue #784)** — on a phone (`!screens.md`) the composer is two lines: a tools row with the Chat/Plan/Goal `Segmented` control, the optional Goal **BG** button and the attach button, then the message row with the text area and an icon-only send/stop button (`aria-label` keeps the accessible name). The desktop layout is unchanged.
- **Conversation summaries (Issue #785)** — a compaction summary is a `sender: "system"` message whose `content` is a `text` part; `MessageBubble` renders that text as markdown (collapsed behind **Show more** when long, and left expanded while it is the newest message) in the same yellow card as the `Summary` badge. The summary row is written atomically by `_commit_summary` in the runner, so a reload shows the same card.
- **Chat start rejections (Issue #788)** — when `POST /chat/session/:id/message` answers a non-SSE status (422 attachment guard, 413 oversized input, …), `useStream` reads the body through `serverErrorMessage` (`shared/utils/http.ts`) and shows the server's `detail` sentence instead of a bare `HTTP <status>`. 401, 404 and 409 `session_busy` keep their existing handling, and the generic sentence stays the fallback when no body is parseable.

---

## 11. Goals of the Frontend Architecture

- keep the frontend thin and backend-driven
- avoid maintaining two separate frontend applications
- share authentication, routing, and UI foundations
- preserve strong separation between chat and admin experiences
- support future prompt, skill, and agent UX without re-architecting the app
- deliver a mobile-friendly, installable experience through PWA support

---

## 12. Chat Area

The chat area is the end-user experience inside the single React frontend. It provides a clean interface for interacting with AI agents while keeping all administrative logic out of the user's view.

### 12.1 Purpose

The chat area focuses on:
- Real-time streaming chat with AI agents
- Model selection based on tenant permissions
- Template, prompt, and skill selection
- Personal skill creation and management
- File uploads
- Memory management (view, delete, add entries, cross-session retrieval)
- Session-level tool activation
- Temporary and permanent chat sessions
- Message editing, branching, and regeneration
- Message feedback
- Session search across user's own sessions and messages
- Follow-up question suggestions

It does **not** include any admin functionality.

### 12.2 Core Features

| Feature | Description |
|---|---|
| **Authentication** | Login shared with admin area; JWT in memory; automatic token refresh |
| **Chat Interface** | Markdown rendering, code highlighting, streaming tokens, file attachments, auto-scroll, stop generation, tool activity display, branch navigation, model name on each response |
| **Model Selection** | Dropdown of tenant-enabled models; default pre-selected; disabled models hidden |
| **Templates & Prompts** | Dropdown for tenant templates; personal prompt library for reusable user-authored prompts |
| **Skills** | Dropdown for tenant and personal skills; maps to MAF agents/workflows; auto-syncs session tools on skill change; users can create/edit/delete personal skills |
| **Session Management** | Create (permanent or temporary), rename, delete (with confirmation), pin/unpin, convert temp→permanent, collapsible session list |
| **Session Folders** | User-scoped, single-level folders; collapsible folder groups in the sidebar with "Unfiled" last; move by native drag & drop, the per-row "Move to folder" menu, or bulk move from selection mode; create/rename/recolour/delete; collapse state persisted in localStorage (Issue #526) |
| **Message Management** | Edit (creates branch + auto-regenerates), delete (soft-delete), regenerate (creates branch), branch navigation, thumbs up/down feedback |
| **Search** | Session search across user's own sessions and messages |
| **Memory** | Paginated view, filter by session, delete, manually add entries, cross-session retrieval, automatic vs. manual entry markers |
| **Tool Activation** | View tenant-enabled tools; activate/deactivate per session; state stored server-side |
| **Remote Workspace** | Toolbar / Chat Options picker backed by the workspace API; pending sessions buffer the choice until the first message; an active workspace badge; a disabled or deleted binding stays visible as unavailable (Issue #692) |
| **Workspace Approvals** | Command approval card and file-change card with a unified diff viewer (additions/deletions, truncation warning), Apply/Reject/Cancel; the pending request is re-read on mount/focus so a reload keeps the card (Issues #694, #695) |
| **File Uploads** | Upload to backend; backend handles extraction and embedding |
| **Temporary Sessions** | Redis-backed with TTL; auto-deleted on logout/expiry; memory disabled; visually marked in UI |

### 12.3 UI Layout Structure

```
/frontend/src/features/chat/
  /routes
  /components
    ChatWindow.tsx
    MessageBubble.tsx
    ProcessSteps.tsx
    MessageBranchNav.tsx
    MessageFeedback.tsx
    ModelSelector.tsx
    TemplateSelector.tsx
    PromptLibrary.tsx
    SkillSelector.tsx
    PersonalSkillEditor.tsx
    FileUpload.tsx
    SessionSidebar.tsx
    SessionFolderHeader.tsx
    sessionRows.ts
    SessionSearchBar.tsx
    MemoryManager.tsx
    SessionToolActivation.tsx
    TemporaryChatBadge.tsx
    SessionUsageToolbar.tsx
    SessionStatsButton.tsx
    TokenUsageButton.tsx
    ContextIndicator.tsx (now renders inside the toolbar)
  /hooks
  /services
    chat.ts
  /utils
    buildSteps.ts — parses content parts into { process: ProcessStep[], answer: string }
    liveSegments.ts — mirrors backend _accumulate_stream_state for SSE streaming
  /state
```

### 12.4 Navigation Structure

**Sidebar:** New Chat (with temp/permanent toggle), sessions grouped into collapsible folders (pinned first within each group, "Unfiled" last) and paged five per group with a "Show N more sessions" row, in-place filter search (magnifier toggles an inline `SessionSearchBar`), memory manager, user settings, logout

**Main Area:** Chat window, input box, model/template/prompt/skill selectors, tool activation panel, file upload button

### 12.5 API Integration

The chat area consumes these backend endpoints:

| Category | Endpoints |
|---|---|
| **Auth** | `POST /auth/login`, `GET /auth/me` |
| **Sessions** | `POST/GET/PUT/DELETE /chat/session`, `POST /chat/session/:id/finalize`, `GET /chat/sessions/sidebar?per_group=5`, `GET /chat/sessions/sidebar/group?group=&offset=&limit=`, `GET /chat/sessions/search?q=&scope=` |

> Session search filters the sidebar **in place**: the magnifier icon toggles an inline
> search field (`SessionSearchBar`) at the top of the sidebar, and matching sessions
> replace the normal rows (folder grouping preserved, groups without matches hidden).
> The `All / Title / Content / Tag` scope control maps to the `scope` query param
> (`all`/`title`/`content`/`tag`), and a `#tag` prefix performs an exact tag search via
> `/chat/sessions/by-tag`. While a filter is active, rows show small badges for the
> `matched_fields` each session matched. Debouncing, the `#tag` handling and the
> react-query cache live in `features/chat/hooks/useSessionSearch.ts`.

> The normal (non-filtered) list is **paged**: `useSidebarSessions`
> (`features/chat/hooks/useSidebarSessions.ts`) loads the grouped first page (five
> sessions per folder from `GET /chat/sessions/sidebar`) and appends one page per
> "Show N more sessions" click (`GET /chat/sessions/sidebar/group`).  Row totals come
> from `buildSidebarRows(..., { reveal: { totals } })`; search results bypass the cap.
> All cache keys live under `["sessions", …]`, so existing invalidations refetch the
> summary and every expanded page.  The active session is merged in from the
> `["session", id]` query when it falls outside the loaded pages (deep links, search,
> temporary chats).
| **Messages** | `POST/GET /chat/session/:id/message`, `PUT/DELETE /chat/session/:id/message/:msgId`, `POST .../regenerate`, `POST .../feedback` |
| **Streaming** | `POST /chat/session/:id/message` (with `Accept: text/event-stream`), `GET /chat/session/:id/stream?since_seq=&since_run=` (resume), `DELETE /chat/session/:id/stream` |
| **Run status** | `GET /chat/runs?sessions=<id>:<run_id>,...` — polled by `useSessionStatusStream` (3 s visible / 15 s hidden); replaces the per-tab status SSE |
| **Config** | `GET /models`, `GET /templates` |
| **Prompts** | `GET/POST/PUT/DELETE /prompts` |
| **Skills** | `GET/POST/PUT/DELETE /skills` |
| **Session Tools** | `GET/POST/DELETE /chat/session/:id/tools` |
| **Memory** | `GET/POST/DELETE /memory` |
| **Files** | `POST/GET /chat/session/:id/upload`, `GET .../upload/:fileId/url`, `DELETE .../upload/:fileId` |

### 12.6 Security Considerations

- JWT stored in memory only (not localStorage)
- No admin endpoints exposed in the chat area
- Tenant context enforced by backend
- File uploads validated server-side
- No sensitive data stored in browser
- Frontend feature visibility does not replace backend authorization

---

## 13. Admin Area

The admin area is the operational control surface for administrators and tenant managers. It provides visibility and control over tenants, users, models, tools, templates, skills, and system configuration.

### 13.1 Purpose

**Platform administrators (role: `admin`)** can:
- Manage all tenants and platform-level settings
- Manage users across any tenant
- Configure models, tools, templates, and skills globally
- Manage MCP server connections and sync their tools
- Manage platform-wide memory entries
- Configure system-level settings (including licensing)
- View platform-wide analytics and logs

**Tenant managers (role: `manager`)** can:
- Manage users within their own tenant only
- Create, edit, and delete tools within their tenant
- Manage MCP server connections within their tenant
- Enable/disable models for their tenant
- Manage templates and skills within their tenant
- View analytics scoped to their tenant

Managers cannot create/delete tenants, access other tenants, or modify platform-level configuration.

### 13.2 Role Capabilities Summary

| Capability | admin | manager |
|---|---|---|
| Create/delete tenants | ✓ | ✗ |
| Manage users (all tenants) | ✓ | ✗ |
| Manage users (own tenant) | ✓ | ✓ |
| Create/edit/delete tools | ✓ | ✓ |
| Manage MCP servers | ✓ | ✓ |
| Enable/disable models | ✓ | ✓ |
| Manage templates and skills | ✓ | ✓ |
| Platform-wide memory entries | ✓ | ✗ |
| View analytics (own tenant) | ✓ | ✓ |
| View platform-wide analytics | ✓ | ✗ |
| System settings (licensing) | ✓ | ✗ |

### 13.3 Core Features

| Feature | Description |
|---|---|
| **User Management** | Create, delete, assign roles, reset passwords, activate/deactivate accounts |
| **Tenant Management** | Create/delete tenants, configure defaults, assign models and tools (admin only) |
| **Model Management** | Add/remove models, configure API keys (encrypted), enable/disable per tenant, set routing priority and defaults |
| **Tool Management** | Create/edit/delete tools, configure ERPNext/Membrane/custom tools, upload definitions, enable/disable per tenant, view MCP-synced tools |
| **MCP Server Management** | Create/edit/delete MCP server configs (Streamable HTTP, Stdio, WebSocket), test connections, preview tools, sync tools, env vars encrypted at rest |
| **Template Management** | Create/edit/delete curated templates, assign to tenants/roles/users, set defaults |
| **Skill Management** | Create/edit/delete skills, map to MAF agents/workflows, configure defaults |
| **Usage Analytics** | Token usage per user/tenant, model breakdown, tool usage statistics, error logs; managers see own tenant only |
| **Audit Logging** | Immutable record of all admin actions; admin only; no delete endpoint |
| **Memory Management** | Read-only (with delete) view of all memory entries; admins see all, managers see own tenant |
| **System Settings** | Global config, logging level, licensing (MAX_FREE_TENANTS, Ed25519 license key) |

### 13.4 UI Layout Structure

```
/frontend/src/features/admin/
  /resources
    /users
    /tenants
    /models
    /tools
    /templates
    /skills
    /groups              — model/tool group assignment
    /rag-documents       — RAG document list, delete, reindex
    /embed               — embed widget configuration
    /sessions            — administrative session viewer
    /audit               — audit log viewer
  /pages
    /analytics
    /settings
    /mcp-servers
    /memories
  /components
```

The admin area is built directly on Ant Design 6 — resource lists, forms, tables and filters are composed from `antd` components plus custom components for analytics and operational views. There is no CRUD framework layer; see §9.