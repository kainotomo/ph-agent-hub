# Administrator Guide — PH Agent Hub

This guide is for platform administrators (`admin` role) and tenant managers (`manager` role) who operate a PH Agent Hub instance. It covers deployment, configuration, and day-to-day management of tenants, users, AI models, tools, templates, and skills.

Quick links:
- Documentation index: [README.md](README.md)
- Architecture overview: [architecture-overview.md](architecture-overview.md)

![Dual UI and multi-tenant architecture](assets/dual-ui-multi-tenant.svg)

---

## 1. Roles and Permissions

PH Agent Hub has three roles:

| Role | Scope | Capabilities |
|---|---|---|
| **admin** | Platform-wide | Manage all tenants, users, models, tools, templates, skills, groups. View all analytics, audit logs, and sessions. |
| **manager** | Single tenant | Manage users, models, tools, templates, skills, and groups within their own tenant. View tenant-scoped analytics, sessions, and memory entries. |
| **user** | Single tenant | Chat only. Access the chat area within their tenant. No admin access. |

All authorization is enforced by the backend. Frontend route guards are for UX only.

---

## 2. Deployment

### 2.1 Prerequisites

- Docker and Docker Compose v2
- A domain name (production only, for Traefik + Let's Encrypt)

### 2.2 First-Time Setup

```bash
cd infrastructure
cp env.example env
```

Edit the `env` file and set the following **required** values:

| Variable | Purpose |
|---|---|
| `JWT_SECRET` | Random string (≥32 chars) for signing JWTs |
| `ENCRYPTION_KEY` | Fernet key for encrypting API keys at rest. Generate with: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` |
| `ADMIN_EMAIL` | Initial admin user email (default: `admin@phagent.local`) |
| `ADMIN_PASSWORD` | Initial admin password — **change before production** |

## 2a. Configuring OAuth2 for A2A Outbound Connections

PH Agent Hub supports the **OAuth2 Authorization Code** grant type for outbound
A2A (Agent-to-Agent) connections to remote agents that require OAuth2
authentication.

### Setup Flow

1. **Add the A2A server** with `OAuth2 (Authorization Code)` as the
authentication scheme.
2. **Fill in the OAuth2 provider details**:
   - `Client ID` — from your OAuth2 provider
   - `Client Secret` — from your OAuth2 provider (Fernet-encrypted at rest)
   - `Authorization URL` — e.g. `https://provider.example.com/oauth2/authorize`
   - `Token URL` — e.g. `https://provider.example.com/oauth2/token`
   - `Scopes` — space-separated, e.g. `openid profile email`
3. **Click `Authorize`**. A new browser tab opens with the OAuth2 provider's
   consent screen.
4. **Approve the authorization request**. The provider redirects back to PH Agent
   Hub, and the access + refresh tokens are stored (Fernet-encrypted).
5. **Verify** — the token status shows ✅ Authorized. Run a test connection to
   confirm.

### Callback URL

The backend listens for the OAuth2 redirect at:
```
{API_BASE_URL}/api/a2a/oauth2/callback
```
Add this URL to your OAuth2 provider's list of allowed redirect URIs.

### Token Lifecycle

- **Access tokens** are checked for expiry before every outbound request (with a
  5-minute buffer).
- **Expired tokens are auto-refreshed** using the stored refresh token — this
  happens transparently.
- **If the refresh token expires** (the provider returns `invalid_grant`), the
  stored tokens are cleared and the admin must re-authorize. The UI shows ⚠️
  Token expired — re-authorize.
- **Tokens can be revoked** at any time via the `Revoke` button in the server
  edit form.

### Concurrent Refresh Protection

If multiple concurrent requests hit an expired token simultaneously, only one
refresh request is sent to the provider. The other callers wait and receive the
fresh token (per-server `asyncio.Lock` with double-check pattern).

### 2.3 Start the Platform

**Development:**
```bash
docker compose up --build
```

**Production:**
```bash
docker compose -f docker-compose.prod.yml up -d
```

The seed script runs automatically on first start, creating the default tenant and admin user. Subsequent runs are idempotent.

### 2.4 Access

| Service | Dev URL | Production |
|---|---|---|
| App (frontend) | http://localhost | Your configured `APP_DOMAIN` |
| phpMyAdmin | http://localhost:8080 | Your configured `PMA_DOMAIN` |
| MinIO Console | http://localhost:9001 | Not exposed (use CLI) |

---

## 3. Managing Tenants

Tenants are isolated environments. Each tenant has its own users, models, tools, templates, skills, and sessions.

### 3.1 Create a Tenant

1. Go to **Admin Area → Tenants**
2. Click **Create**
3. Enter a unique tenant name
4. Save

### 3.2 Delete a Tenant

A tenant can only be deleted if it has no users. Remove or reassign all users first, then delete the tenant.

### 3.3 Tenant Isolation

- Users in Tenant A cannot see or access Tenant B's models, tools, sessions, or data
- Managers are scoped to their own tenant — they cannot create tenants or see cross-tenant data
- Admins have full visibility across all tenants
- Cross-tenant group member addition and model/tool assignment are explicitly blocked

#### Verifying Tenant Isolation

Run the tenant isolation test suite to verify separation is working correctly:

```bash
pytest backend/tests/ -m tenant_isolation -v
```

These tests verify:
- Cross-tenant data access is blocked for sessions, memories, prompts, and skills
- Cross-tenant group member addition raises `ForbiddenError`
- Cross-tenant model/tool assignment raises `ForbiddenError`
- Guest tokens are scoped to their correct tenant
- Embed configs are isolated per tenant

See [security-testing.md](security-testing.md) for the full test suite documentation.

### 3.4 Demo Tenant

PH Agent Hub supports a **demo tenant** for the "Try It Now" experience and embedded widget demo mode. Anonymous visitors are auto-provisioned a temporary session under this tenant.

#### Setup Steps

1. **Create or choose a tenant** that will serve as the demo tenant
2. **Mark it as the demo tenant**: Edit the tenant → set **Is Demo** to `true`
   - Only one tenant can be the demo tenant at a time
   - Marking a new tenant as demo automatically clears the flag on the previous one
3. **Configure models**: Add at least one model with valid credentials under the demo tenant
4. **Configure skills and templates**: Set up the chat experience visitors will see
   - Optionally set default model, skill, and template — these are auto-selected when a demo session starts
5. **Enable demo mode**: Go to **Admin → Settings** → toggle **Demo Mode** ON
   - When disabled, the "Try It Now" button is hidden and demo API endpoints return 503
6. **Configure demo features**: In **Admin → Settings** → **Demo Features**, toggle:
   - **File Upload** — allow visitors to attach files
   - **Follow-up Questions** — show suggested follow-ups after each response
   - *Note: Follow-up questions also require `follow_up_questions_enabled` to be ON
     on the model itself (edit the model in **Admin → Models**)*
7. **Rate limits**: Demo sessions are rate-limited (10 sessions/hour per IP, 30 messages/minute per session) to prevent abuse

#### What Visitors See

- A simplified chat interface (no sidebar, no settings, no model selector)
- A banner: *"You're trying the demo — sign up to save your conversations"*
- Sessions expire after **1 hour** of inactivity
- No persistence — closing the page loses the session
- Configurable features: file upload and follow-up questions (toggle in **Admin → Settings**)

#### Usage

- **Platform demo**: Visitors click **Try It Now** on the login page → redirected to `/demo`
- **Embedded demo**: Add `<script src="/embed.js" data-ph-demo="true"></script>` on any website

#### Limitations

- Only one demo tenant can exist at a time
- The demo tenant's model usage costs are borne by the platform owner
- Demo sessions are anonymous — there is no way to recover a session after expiry

---

## 4. Managing Tenant Balances

PH Agent Hub supports per-tenant euro balances for tracking and limiting spending on model API calls. This is an opt-in feature — tenants with no balance set (NULL) have unlimited usage.

### 4.1 Enable a Balance Limit

1. Go to **Admin Area → Tenants**
2. Click the **$** button next to the tenant
3. Enter an amount (€) and an optional reason
4. Click **Add Funds**

The first time funds are added to a tenant, the spending limit is **enabled**. The tenant's usage will now be deducted from this balance.

### 4.2 Deduct Funds

1. Open the same **$** modal for the tenant
2. Enter the amount to deduct and an optional reason
3. Click **Deduct Funds**

### 4.3 Remove the Limit

1. Open the **$** modal for the tenant
2. Click **Remove Limit**
3. Confirm — the balance is cleared (set to NULL) and the tenant becomes unlimited again

### 4.4 View Transaction History

Click the **history** button next to any tenant to see a paginated log of all balance changes (top-ups, deductions, limit removals).

### 4.5 Balance Display in Tenant List

The **Balance** column shows:
| Value | Meaning |
|---|---|
| **Unlimited** | No balance limit set (tenant can use unlimited API calls) |
| **€X.XX** | Current remaining balance with spending limit active |
| **€X.XX + ⚠️** | Balance is below the configured warning threshold |
| **€X.XX + Blocked** | Balance is €0 or below — subsequent API calls will be rejected |

When one or more tenants have low balances, a **warning banner** appears at the top of the Tenants page listing affected tenants.

### 4.6 Warning Threshold

You can configure a warning threshold per tenant via the `PUT /admin/tenants/{id}/balance/config` API. When balance drops at or below this value, the admin panel shows a ⚠️ badge next to the balance.

---

## 5. Managing Users

### 5.1 Create a User

1. Go to **Admin Area → Users**
2. Click **Create**
3. Fill in email, display name, role, and select a tenant
4. The user can log in immediately with the password you set

### 5.2 User Roles

- **admin**: Platform superuser. Assign sparingly.
- **manager**: Tenant operator. Can manage their tenant's resources and users.
- **user**: End user. Chat access only.

### 5.3 Deactivate a User

Toggle the user's **Active** status off. Deactivated users cannot log in. Their data is preserved.

### 5.4 Reset a User's Password

1. Go to the user's edit screen
2. Enter a new password
3. Save — the user can log in with the new password immediately

### 5.5 Impersonate a User (admin only)

Impersonation lets an administrator see and use the instance exactly as a
selected user does, without that user's password. It is intended for support and
debugging.

1. Go to **Admin Area → Users**.
2. Click the **Impersonate** (switch-user) icon on an active user row. The
   action is hidden for administrators, inactive users, and yourself.
3. Read the confirmation and click **Impersonate**. You are taken to the chat
   area as that user, with a persistent warning banner showing who you are
   impersonating and who started it.
4. Click **Exit impersonation** in the banner to return to your administrator
   account. You can also reload the page: the impersonation session is
   memory-only and a reload restores your admin session.

Limitations and safety rules:

- **Admins only.** Managers and regular users cannot impersonate.
- **Active manager/user targets only.** You cannot impersonate another
  administrator, an inactive user, or yourself.
- **Full user powers.** While impersonating, actions run with the target's
  permissions, including their connected accounts and tools. Usage and cost are
  attributed to the target user.
- **Short and bounded.** Impersonation ends automatically after
  `IMPERSONATION_TOKEN_TTL_SECONDS` (default 30 minutes) or immediately if the
  target is deactivated, deleted, or promoted to admin.
- **Audited.** Starting and ending an impersonation are written to the audit
  log as `user.impersonation_started` / `user.impersonation_ended`; every audited
  action performed during the session also records the administrator in
  `payload.impersonated_by`.
- Logging out while impersonating signs the administrator out, because the
  refresh cookie belongs to the admin session.

---

## 6. Managing AI Models

Models are configured per tenant. Each model row represents an AI provider + API key combination.

### 6.1 Add a Model

1. Go to **Admin Area → Models**
2. Click **Create**
3. Configure:

| Field | Description |
|---|---|
| **Name** | Display name, e.g. "DeepSeek R1" |
| **Provider** | `deepseek`, `openai`, `anthropic`, `ollama`, or `customendpoint` |
| **API Key** | Provider API key — **encrypted at rest** (Fernet). Never appears in API responses. For custom endpoints, a placeholder such as `freetoken` is accepted when the endpoint is local or unauthenticated. |
| **Base URL** | Optional for most providers. For `customendpoint`, use the full chat-completions URL, e.g. `http://host.docker.internal:1919/v1/chat/completions` (or the Linux host IP / gateway address if running in Docker). Do not use `127.0.0.1` when the backend runs inside Docker, because that points at the container instead of the host machine. The client normalizes it to the OpenAI-compatible base path automatically. |
| **Enabled** | Toggle on to make available to users |
| **Max Tokens** | Maximum output tokens per response |
| **Temperature** | 0.0–2.0. Lower = more deterministic. |
| **Routing Priority** | Integer. Lower numbers are preferred when multiple models match. |
| **Tenant** | Which tenant this model belongs to |

### 6.2 Enable / Disable Models

Toggle the **Enabled** flag. Disabled models are hidden from the user-facing model selector. Existing sessions that had the model selected will continue to work until the user switches.

### 6.3 API Key Security

- API keys are stored encrypted with Fernet symmetric encryption
- The encryption key is the `ENCRYPTION_KEY` env variable — **never lose this key**
- API keys are **never returned in API responses** (even to admins)
- To rotate a key, edit the model and enter the new key

### 6.4 Binding Model Roles to Workflows

Workflow definitions reference logical model roles — `@reasoning`, `@general`, `@fast` — declared in backend code; a definition must never name a concrete model. A tenant admin binds each role to one or more of that tenant's models on the **Admin Area → Model Roles** screen.

1. Open **Admin Area → Model Roles**
2. For each role, select the desired models in the multi-select widget
3. Click **Save** to persist the bindings
4. Use **Clear** to unbind all models from a role

An admin may switch tenants with the tenant selector in the top bar; a manager always operates on their own tenant.

Unbound roles are a hard runtime failure, not an empty state: running a workflow that uses an unbound role fails with `No model bound to role '@reasoning' for tenant '<tenant-id>'`. A role bound only to disabled models fails the same way.

The backend re-validates on save: a model that does not exist, or that belongs to another tenant, is rejected and the screen shows the error.

The change takes effect for subsequent runs; no restart is required.

### 6.5 Delete a Model

Deleting a model can be destructive. Deleting it from **Admin Area → Models** opens a confirmation dialog that reports:

- the number of conversations that will be permanently deleted,
- the total number of messages in those conversations, and how many came from this model,
- workflow role bindings that will be removed,
- embed/widget configs whose default model will be cleared.

**Which conversations are deleted:** every session in the model's tenant that has the model selected or contains at least one message produced by it. The whole conversation is removed — including messages from other models in that conversation — together with its uploads, memories, tags, attachment metadata, autopilot runs, and run history. This cannot be undone.

If any affected conversation is currently running, deletion is refused with **409 Conflict**. Stop the run(s) and retry; the model and conversations are left untouched.

Deleting a model also clears user-profile and skill defaults that point to it, removes its workflow role bindings, and clears embed/widget defaults. `usage_logs` are retained as historical cost records.

---

## 7. Managing Tools

Tools extend agent capabilities — they can call external APIs, query ERPNext instances, or run custom code.

### 7.1 Tool Types

| Type | Category | Description | Configuration |
|---|---|---|---|
| **browser** | Web | Playwright headless Chromium — screenshot pages, extract text, extract tables. `mode: interactive` adds 13 session-scoped verbs (navigate, snapshot, click, type, …) driven by the browser worker | `timeout`, `viewport_width`, `viewport_height`, `mode`, `allowed_domains`, `max_actions_per_run`, `session_ttl`, `snapshot_max_chars` |
| **calculator** | Utility | Safe AST expression evaluator | None |
| **calendar** | Productivity | Google Calendar or Microsoft Outlook — list/create events, find free slots. Supports tenant-level service accounts and per-user OAuth. | `provider`, `credentials`, `calendar_id`, `timezone` |
| **code_interpreter** | Utility | Docker-sandboxed Python execution (pandas, numpy, matplotlib, plotly) | `timeout`, `allow_network` |
| **currency_exchange** | Financial | Exchange rates via frankfurter.dev (ECB data) | `base_currency`, `timeout` |
| **custom** | Extensibility | Admin-authored sandboxed Python tools | `code` (Python), `config` (JSON) |
| **datetime** | Utility | Timezone-aware date/time queries | `timezone` |
| **document_generation** | Utility | Markdown→PDF (weasyprint), Markdown→.md (verbatim), list→Excel (openpyxl), list→CSV | `company_logo_url` |
| **email** | Communication | Send, read, search, and manage emails. Supports SMTP/SendGrid (tenant-level) and per-user connected accounts (IMAP, Gmail API, Microsoft Graph). Users connect their own accounts via Account Settings. | `provider`, `smtp_host`, `smtp_port`, `smtp_username`, `smtp_password`, `api_key`, `from_email`, `from_name`, `allowed_recipients` |
| **erpnext** | Enterprise | ERPNext full CRUD, file upload, doctype metadata. Supports tenant-level config (admin) **and** per-user connected accounts (users connect their own ERPNext site via Account Settings). | `base_url`, `api_key`, `api_secret` (tenant-level) OR per-user credentials via Account Settings |
| **etf_data** | Financial | ETF holdings and profiles (yfinance) | None |
| **fetch_url** | Web | HTTP GET fetching with HTML→text conversion | `timeout`, `user_agent`, `sec_user_agent` |
| **github** | DevOps | GitHub/GitLab — search code, list issues/PRs, read files, create issues/PRs, comment on issues/PRs, create/update files, merge PRs, and set issue labels. GitHub-only delivery verbs: `get_repo_access` preflight, `create_branch`, `commit_files`, `create_tag` and `create_release`. Supports tenant-level PAT (admin) **and** per-user connected accounts (users connect their own GitHub PAT via Account Settings). | `provider`, `token`, `api_base`, `allowed_repos` (tenant-level) OR per-user PAT via Account Settings |
| **image_generation** | Creative | DALL·E 3 / Stable Diffusion — text prompt → image (stored in MinIO/S3) | `provider`, `api_key`, `model`, `default_size`, `default_quality` |
| **market_overview** | Financial | Global index quotes, market movers (yfinance) | None |
| **membrane** | Enterprise | Membrane framework integration | (provider-specific) |
| **portfolio** | Financial | Portfolio analysis, optimization, efficient frontier (numpy+scipy) | None |
| **rag_search** | Web | Semantic search across uploaded documents (embedding API + fallback TF-IDF) | `embedding_model`, `api_key`, `base_url`, `chunk_size`, `top_k` |
| **rss_feed** | Web | RSS/Atom feed reader | `timeout` |
| **sec_filings** | Financial | SEC EDGAR filing search and retrieval (US gov, free) | None |
| **slack** | Communication | Send messages to Slack channels | `webhook_url`, `bot_token`, `default_channel`, `allowed_channels` |
| **sql_query** | Enterprise | Read-only SQL against tenant-configured DB (PostgreSQL, MySQL, MariaDB) | `connection_string`, `row_limit` |
| **stock_data** | Financial | Stock quotes, historical prices, financials, analyst ratings (yfinance) | None |
| **stock_screener** | Financial | Stock screening by custom criteria — region, sector, P/E, dividend yield, etc. (yfinance EquityQuery) | None |
| **subagent** | Agents | Delegated sub-agent persona — the parent agent hands a focused task to a child that runs in its own context. One level of nesting by default; `max_depth` + `SUBAGENT_MAX_DEPTH` allow a deeper delegation tree (Issue #757). | `instructions` (required), `model_role` (required: `@reasoning`, `@general` or `@fast`), `tool_deny`, `temperature`, `timeout_s`, `max_depth` |
| **tasks** | Productivity | Create, update, and list tasks via Google Tasks or Microsoft To Do. Requires per-user OAuth. Users connect via Account Settings. | None |
| **weather** | Utility | Weather via wttr.in | None |
| **web_search** | Web | SearXNG-backed web search | `searxng_url` |
| **wikipedia** | Knowledge | Article lookup and summary | `language` |

> **SEC fair-access User-Agent.** SEC returns `403 Undeclared Automated Tool`
> when a request's User-Agent has no contact address, and it also rejects
> User-Agents that contain a URL. `fetch_url` therefore sends
> `ph-agent-hub/1.0 (fetch-url tool; phalouvas@gmail.com)` to `*.sec.gov`
> by default. Override it per tool with `sec_user_agent` (SEC hosts only) or
> `user_agent` (all hosts), keeping the `Product/Version (contact@example.com)`
> form — for example `{"sec_user_agent": "MyTool/1.0 (me@example.com)"}`. For
> EDGAR filings prefer the `sec_filings` tools, which parse the filing rather
> than the index page.

### 7.2 Add a Tool

1. Go to **Admin Area → Tools**
2. Click **Create**
3. Set the tool **Name**, **Type**, and **Tenant**
4. Depending on the tool type, fill in the **Configuration (JSON)** field:

**ERPNext example:**
```json
{"base_url": "https://erp.example.com", "api_key": "...", "api_secret": "..."}
```

**SQL Query example:**
```json
{"connection_string": "mysql://user:pass@host:3306/dbname", "row_limit": 1000}
```

**GitHub example:**
```json
{"provider": "github", "token": "ghp_...", "allowed_repos": ["myorg/*"]}
```

> **GitHub delivery permissions (Issue #712).** The delivery verbs
> (`create_branch`, `commit_files`, `create_tag`, `create_release`, and the
> pull-request verbs) need a token with push permission. A classic PAT needs
> the `repo` scope for private repositories (`public_repo` for public-only
> access); a fine-grained PAT needs **Contents: write**, **Pull requests:
> write** and **Releases: write**, plus **Issues: write** for the issue and
> comment verbs. `get_repo_access` is the agent's preflight: it reports
> missing push permission honestly (`no_push_permission`) together with
> exact fallback commands. The delivery verbs are GitHub-only — with
> `provider: "gitlab"` they return an explicit unsupported error
> (`unsupported_provider`) rather than failing obscurely.

**Image Generation example:**
```json
{"provider": "openai", "api_key": "sk-...", "model": "dall-e-3", "default_size": "1024x1024"}
```

**Slack example:**
```json
{"webhook_url": "https://hooks.slack.com/services/...", "default_channel": "#general"}
```

**Email example:**
```json
{"provider": "smtp", "smtp_host": "smtp.gmail.com", "smtp_port": 587, "smtp_username": "...", "smtp_password": "...", "from_email": "noreply@example.com"}
```

**Subagent example:**
```json
{
  "instructions": "You research a topic and return a concise, source-cited summary.",
  "model_role": "@general",
  "tool_deny": ["send_email"],
  "workspace_grant": "full",
  "temperature": 0.2,
  "timeout_s": 300
}
```
`instructions` and `model_role` are required. `workspace_grant` (`inherit` default, `off`, `write` or `full`) is the persona's standing permission to use approval-gated workspace tools. The default `inherit` gives the child the same workspace access as the chat session it was delegated from, so a delegation matches the chat window with nothing extra to configure; `off` leaves it read-only (edit instructions only), `write` limits it to file edits and `full` to file edits plus shell commands — each still capped by the session's own level. The top-level **Approval required** flag gates the delegation itself: when ON, every `delegate_to_*` call needs operator approval before the child runs.

5. Set **Enabled** to ON
6. Configure **Public** access — when ON, all tenant users can use the tool regardless of group membership. New subagent tools default to Public; see §7.4.

> **Note:** API keys and secrets in the config JSON are **not** automatically encrypted. Use the `EncryptedString` format in the database, or encrypt values manually with the Fernet key before storing them in config JSON. Tools that expect encrypted values (`github.token`, `image_generation.api_key`, `slack.bot_token`, `email.smtp_password`, `email.api_key`, `calendar.credentials`, `sql_query.connection_string`) will attempt decryption at runtime and fall back to plaintext if decryption fails. Per-user credentials stored in `user_tool_credentials` are encrypted at the ORM level automatically.

### 7.3 Tool-Specific Notes

**Financial tools** (`stock_data`, `market_overview`, `etf_data`, `sec_filings`, `portfolio`, `currency_exchange`): No API keys required. All data comes from free public sources (yfinance, SEC EDGAR, ECB).

**Code Interpreter**: Executes user-submitted Python code in a subprocess. AST-validated for safety — blocks `os`, `sys`, `subprocess`, `eval`, `exec`. Configurable timeout (default 60s) and network access (default off).

**Browser**: Uses Playwright with headless Chromium. Blocks internal/private IPs for security. Screenshots stored in MinIO/S3. In `mode: read_only` (the default) it exposes only the three original verbs and runs in-process. In `mode: interactive` it adds 13 session-scoped verbs (`browser_navigate`, `browser_snapshot`, `browser_click`, …) which are executed by the **browser worker** service — set `BROWSER_WORKER_URL` (e.g. `http://browser-worker:8100`) and the same `BROWSER_WORKER_TOKEN` on both services. Without them the interactive verbs answer `browser_worker_unavailable` and the read-only verbs keep working. The interactive verbs additionally refuse to run outside a live chat turn (no autopilot, scheduled task, embed widget, temporary session, delegated child or plan/read-only run). Full reference: [browser-tool.md](browser-tool.md).

**RAG Search**: By default, the system attempts to use an OpenAI-compatible
embedding API (`text-embedding-3-small`) to generate vector embeddings for
semantic search. When no embedding API key is configured, it falls back to
local TF-IDF-like hashing (256‑dim).

> **Fallback warning**: File uploads will still succeed (HTTP 201), but the
> response will include an `embedding_warning` field when fallback is active.
> Upgrade search quality by configuring an embedding API key via the
> `OPENAI_API_KEY` environment variable or in the RAG tool config JSON
> (`api_key` field).

**Calendar**: Currently supports Google Calendar (API key, OAuth, service account) and Microsoft Graph Calendar (OAuth). Admins can configure tenant-level service accounts; users can connect personal calendars via Account Settings.

**Email**: When using per-user accounts (IMAP, Gmail, Outlook), users connect their own credentials in Account Settings. The admin only needs to create one Email tool (type=`email`, config=`{}`).

**Tasks**: Requires per-user OAuth (Google Tasks or Microsoft To Do). Users connect their accounts in Account Settings. Admins create one Tasks tool (type=`tasks`, config=`{}`).

### 7.4 Subagents (delegated agents)

A `subagent` tool is a persona, not a capability of its own: the parent session's agent calls `delegate_to_<slug>` and the child runs with a copy of the parent session's already-resolved tool set. Delegated tools are removed from that copy, `tool_deny` subtracts further, and approval-gated tools are withheld unless the persona's `workspace_grant` covers them. A persona can therefore never grant a capability the parent session did not already have; a grant only decides whether the child may execute the approval-gated workspace tools it already inherits (see below). Since Issue #730 the grant defaults to `inherit` — the session's own access level, capped by it — so a persona needs no grant to behave like the main chat window.

Nesting is **one level by default**: a child never receives a delegate tool, so it cannot delegate further. Since Issue #757 the ceiling is `SUBAGENT_MAX_DEPTH` (default `1`) and a persona may lower it with `max_depth`; at a ceiling of 2 or more a child below the ceiling is offered delegate tools for the *sibling* personas only — never its own persona, never an ancestor in the chain (see "Delegation trees" below).

**Configuration**

| Key | Required | Meaning |
|---|---|---|
| `instructions` | yes | The child agent's system prompt. |
| `model_role` | yes | `@reasoning`, `@general` or `@fast`; bound per tenant in **Models → Model roles**. |
| `tool_deny` | no | List of tool names the child must not receive. |
| `temperature` | no | 0–2; defaults to the parent turn's temperature. |
| `timeout_s` | no | Child run timeout in seconds; falls back to `SUBAGENT_TIMEOUT`. |
| `workspace_grant` | no | `inherit` (default), `off`, `write` or `full`: which approval-gated workspace tools the child may execute without pausing. `inherit` runs the child at the session's own access level (capped by it), `off` leaves it read-only, `write` limits it to file edits, `full` lets it write and run shell commands; see "Delegated agents and workspace approvals" below. |
| `max_steps` | no | Tool-round cap for the child (1–500); falls back to `SUBAGENT_MAX_STEPS`. |
| `max_depth` | no | Depth ceiling for this persona's subtree (1–10; Issue #757). Capped by the global `SUBAGENT_MAX_DEPTH` — a persona can tighten it, never widen it. Absent means the global ceiling; `1` keeps today's one-level behaviour. |
| `history_mode` | no | `none` (default) or `prefix` (Issue #756). `prefix` seeds the child with the parent conversation up to — but not including — the current turn, so the delegating model does not have to restate the context in `task`. History is context only: the child's tool pool, `workspace_grant` and non-pausable context are unchanged. The replayed prefix is re-sent to the child's model and billed to the parent turn. |
| `output_schema` | no | JSON Schema object (Issue #759). When set, the child must deliver its answer through a single-call `structured_output` tool instead of free text; the parent receives that JSON object. The schema must declare `"type": "object"` with a non-empty `properties` object; validation covers `type`, `required`, `properties`, `additionalProperties`, `items` and `enum`. One retry is allowed, then the parent gets `structured_output_missing` / `structured_output_invalid`. |
| **Approval required** (top-level) | no | When ON, the `delegate_to_*` call itself requires approval. |
| `provider` | no | Which backend runs this persona's child (Issue #760): `hub` (default — the hub's own in-process child) or `a2a` (a remote A2A agent skill, which also needs `a2a_server_id` and `skill_id`). Unknown names and capabilities the provider cannot enforce are rejected at save time. |

**Activation chain — from Create to a delegated read**

1. **Admin Area → Tools → Create**, type **Subagent**, paste the config example above, save.
2. Leave **Enabled** ON.
3. Leave **Public** ON (the default for new subagents) or assign the tool to a group (**Admin Area → Groups → Tools**). An enabled but private, ungrouped subagent is invisible to `/chat/session/tools/available` and is not auto-selected.
4. With **Auto Tool Selection** on, the persona is kept in the model's pool outside the Top-K cut automatically; no per-session activation is needed.
5. With **Auto Tool Selection** off, activate the subagent in the chat tool drawer, or mark it **Always-on** so new sessions activate it for you.
6. The model sees `delegate_to_<slug>` (the slug comes from the tool name) and can hand it a `task`.

**Diagnostics.** If a delegate cannot be built for an enabled persona (for example a malformed config on an old row), the run continues and emits a `warning` SSE event with `code = "subagent_delegate_build_failed"` plus the tool id/name; the backend also logs `subagent_delegate_build_failed` at ERROR. Auto-select logs the personas it retained and any excluded by Public/group at INFO.

**Delegation trees (Issue #757).** Depth is the number of delegation hops from the root turn: the chat agent is depth 0, a direct child depth 1, its child depth 2, and so on. Two settings bound it:

| Setting | Default | Meaning |
|---|---|---|
| `SUBAGENT_MAX_DEPTH` | `1` | Global ceiling on hops. `1` reproduces the pre-#757 behaviour (a child cannot delegate); `0` disables delegation entirely. |
| persona `max_depth` | absent | Optional per-persona tightening of the global ceiling (`min(persona, global)` at run time). |
| `SUBAGENT_MAX_CHILD_RUNS` | `8` | Cap on child runs one turn's tree may start, counted across every depth (`0` = no cap). |
| `SUBAGENT_TREE_MAX_INPUT_TOKENS` | `0` | Optional tree-wide input-token budget (`0` = unlimited). Child usage is reported when a child stream ends, so the budget refuses the *next* delegation rather than cutting off a running one. |
| `SUBAGENT_MAX_CONCURRENT` | `3` | Maximum number of children of one tree running at the same time (Issue #759). A fan-out above the limit **queues** instead of being refused; `0` leaves concurrency unlimited. |

What the tree guarantees:

- **No cycles.** A child is never offered the delegate tool of its own persona or of any ancestor in the chain; the persona tool-row ids travel with the run as the child's ancestry.
- **One shared budget.** Nesting × fan-out is multiplicative, so the whole tree counts against one `TreeBudget` shared by reference from the root run — every child, at every depth, spends from it.
- **One shared deadline.** A nested child's timeout is clamped to what is left of its parent's, so a grandchild can never outlive the root turn.
- **Same access rules at every depth.** `workspace_grant` resolution is unchanged and idempotent, so a grandchild can never be wider than its parent: a `read_only` session, an `ask` session's `inherit`, or a plan-mode run all resolve to `off` at depth 2 just as at depth 1.
- **Named refusals.** A refusal before the child starts returns a structured error with `reason` = `depth_limit` (ceiling reached), `delegation_cycle` (persona already in the chain) or `tree_budget` (child-run or token budget spent), plus `guidance` telling the parent what to do.
- **Events.** Every `subagent_*` SSE event carries `child_id`, `parent_child_id` and `depth` (display depth: a direct child is `0`, a grandchild `1`). The transcript fold nests a grandchild's record into its parent child's delegate step, and **Process Steps** renders the nested fold.

Raise both the global ceiling and the persona's `max_depth` to let a delegation tree go deeper: for example `SUBAGENT_MAX_DEPTH=2` with `max_depth: 2` on the delegating persona. Remember that every child bills the parent turn and that a `workspace`/`full` session hands the whole session-verified workspace access to the whole tree.

**History-seeded children — fork (Issue #756).** By default a delegated child starts from an empty conversation: it receives only the `task` string, which is why the delegate tool description tells the model to give a complete, self-contained task. With `history_mode: prefix` on the persona, the child's system prompt also carries a `## Parent conversation (context only)` block: the parent session's messages rendered exactly as the main chat replays history (`[Previous conversation]`, built by the runner's `_build_history`), up to — but not including — the message that asked for the delegation. The in-flight turn is identified by the id of the just-persisted user message, so the block is balanced by construction: there is never a dangling tool call or result from the current round.

- **Context, not authority.** The child's tool pool, its resolved `workspace_grant`, its depth/ancestry and its non-pausable context are identical to a `none` fork; only the prompt is seeded.
- **Bounded.** The block honours the same token budget the main chat uses for history (based on the child model's `context_length`) and skips messages already summarised, so an oversize conversation is trimmed newest-first rather than overflowing the child's window.
- **Cost.** The prefix is re-sent to the child's model on every child turn and billed to the parent turn (`SubagentBus.add_usage`), exactly like all other child tokens.
- **Diagnostics.** `subagent_start` reports `history_messages` — how many parent messages were replayed (0 for `none`, or when the session has no history yet).
- **Temporary sessions** work too: their history is read from the same helper (Redis rather than the database).

**Parallel fan-out and structured child output (Issue #759).** Two additions to the delegate **call contract**:

- **Bounded fan-out.** A parent may emit several `delegate_to_*` calls in one batch (`AGENT_PARALLEL_TOOLS_ENABLED`); each child runs in its own task context, takes its own `ChildRun` identity and writes to its own transcript. How many children of one tree run at the same time is bounded by `SUBAGENT_MAX_CONCURRENT` (default `3`) through a semaphore on the shared `TreeBudget`: a fan-out of five against a limit of three runs three at a time and the rest wait. One child failing or timing out only affects itself — each delegate call has its own error handling and returns its own structured payload.
- **Structured output.** A persona may declare `output_schema`. The child then receives a `structured_output` tool whose arguments are that schema, a system-prompt section saying the answer must come through that tool, and one retry if it never calls it. The first call is the answer (single-call guard): the stream stops there, the object is validated against the schema and the **JSON object** is what the parent receives instead of prose. Failures are named: `structured_output_missing` (the tool was never called, even after the retry) and `structured_output_invalid` (the object did not satisfy the schema), each carrying the child's free text as `partial_output`. A provider that cannot constrain a child's answer is refused **before** the child starts with `provider_unsupported`.

**Child providers (Issue #760).** A persona's `provider` names the backend that runs its child. Every provider advertises what it can enforce, and the request is checked against that **before** a child is created — an unsupported combination is a named `provider_unsupported` refusal, never a half-started run.

| Provider | What runs | `output_schema` | Tool filter / `workspace_grant` | Depth budget | Parent-context fork | Where it runs |
|---|---|---|---|---|---|---|
| `hub` (default) | the hub's in-process MAF child | yes | yes | hub counts it | yes (`history_mode: prefix`) | `hub-process` — the parent's helper root |
| `a2a` | a call to a remote A2A agent skill (`a2a_server_id`, `skill_id` on the persona) | **no** | **no** | provider-managed | **no** | `remote-agent` |

- **The remote peer is outside the hub's confinement.** It brings its own tools, model and policies, so the persona's `workspace_grant` and `tool_deny` do not apply and the hub's `maxDepth` does not count its recursion. The operator opts in by naming the provider; the permission policy is the remote peer's own (`remote-agent-policy`).
- **Same observability either way.** An external child emits the same `subagent_start` / `subagent_tool_*` / `subagent_complete` events (every `subagent_start` carries `provider`, and the folded transcript in `subagent_events.py` keeps it), is persisted as the same `subagent_runs` row (with `provider`) and its token usage is billed to the parent turn exactly like a hub child. It also writes one audit row `subagent.external_run` (actor, session, run, persona, child id, skill, duration, ok). In **Process Steps** the sub-agent header shows `via <provider>` for a child that ran elsewhere and nothing for the in-process `hub` child.
- **Validation at save time.** `provider` must be a registered name; `a2a` requires non-empty `a2a_server_id` and `skill_id`; a persona that asks an `a2a` provider for `output_schema` is rejected (the peer cannot be constrained).
- **Executes once.** An external child is not continuable: `send_to_subagent` refuses a child that ran on a provider other than `hub` with `provider_not_continuable`, because such a provider keeps no conversation the hub could resume. Delegate the work again instead. `list_subagents` reports the `provider` of every child in the session.

**Delegated agents and workspace approvals (Issue #706, #730, #752).** A delegated child runs as a stream inside the parent's run: it has no run id, approval row, SSE channel or resume path of its own, so it can never pause for a human approval. What it may do is decided by the persona's `workspace_grant`, the session's access level (`read_only`, `workspace`, `full` or `ask`; chosen per session) and the workspace connection's `review_mode`.

`workspace_grant` is resolved to a concrete `off` / `write` / `full` **before** the child's tool list is built (Issue #730):

| Session access | `inherit` (default) | `off` | `write` | `full` |
|---|---|---|---|---|
| `full` | `full` | `off` | `write` | `full` |
| `workspace` | `full` | `off` | `write` | `full` |
| `ask` | `off` | `off` | `off` | `off` |
| `read_only` | `off` | `off` | `off` | `off` |

The session's level is a ceiling: a child can never exceed it, and an explicit persona grant can only narrow what the session itself may execute unattended (Issue #778). `inherit` at an `ask` or `read_only` session resolves to read-only, because a child cannot pause for the approval those levels need — so "as the main chat" only reaches the levels the chat window itself runs unattended. At `ask`, every persona grant resolves to `off`: the chat pauses for the human, and a delegated run cannot. Since Issue #752 a `workspace` session is one of those levels in full: the delegated child gets the shell as well, because it runs in the parent's helper, Landlock root and session folder — the kernel still confines it to exactly what the session user allowed. An explicit `off` / `write` / `full` on the persona is the operator's restriction and applies as written. The resolved value decides the child's tool pool, its instructions and the grant it executes under together, so the child never receives a tool every call of which would be refused.

| Resolved grant | Approval-gated workspace tools the child receives | Effect |
|---|---|---|
| `off` | none | Read-only workspace (read, list, search, git inspection). The child is told to return exact edit instructions for the parent to apply. |
| `write` | `write_file`, `edit_file`, `delete_file` | The child edits files inside the workspace root; shell tools (`exec`, `run_start`) stay withheld and are reported. |
| `full` | all of them | The child writes **and** runs shell commands. |

- In review mode `off` no tool is gated, so the grant makes no difference.
- A session at `workspace` or `full` access auto-approves a gated workspace
  action in **chat, autopilot and workflow runs alike** (Issue #778): the
  authority comes from the session level (`access_covers_tools`), not from
  whether the run can pause, so a Goal/autopilot parent and its delegated
  child reach the same decision. An `ask` session still pauses when it can
  and is refused (`approval_unavailable`) when it cannot.
- In review mode `destructive` or `always`, when the helper refuses a gated call, the hub resolves it under the grant: it creates the approval row, approves it as the session user, mints the single-use token bound to that exact command/plan and run id, and executes the action once — no pause, no lost work, no content re-entering the parent conversation.
- **Who approves:** the administrator who sets `workspace_grant`, or — under `inherit` — the session user who chose the session's access level. There is no per-change approval card under a grant. The session user is recorded as actor and approver, every action is audited (the approval row's policy carries `delegation_grant`), and each auto-approved action leaves an approved-then-consumed `chat_run_approvals` row.
- A child that is blocked anyway (a tool outside its grant, timeout, step cap `max_steps`, cancellation) returns its accumulated work plus a named `reason`, the tools it used and the tools that were withheld; the parent model is told what to do instead.
- Known limitation: the top-level **Approval required** flag gates the `delegate_to_*` call, not workspace changes. In plain chat the runner only pauses for workspace-gate approvals, so that flag does not currently prevent a granted child from writing — treat `workspace_grant` as the write/shell consent switch.

**Continuable sub-agents (Issue #758).** Each delegated child is now persisted as one `subagent_runs` row (keyed by the child id the SSE events carry) with its depth/ancestry, status, a bounded transcript (the newest 60 entries, 4000 chars each) and its token/step usage. Three model-facing control tools are added to a session's pool whenever it has at least one subagent persona; they are never inherited by a child (`_build_child_pool` drops them).

| Tool | Arguments | What it does |
|---|---|---|
| `send_to_subagent` | `child_id`, `message` | Continues the *same* child conversation: its persisted transcript is replayed into the child's prompt, then the follow-up message runs with the persona's own tool pool, resolved `workspace_grant`, depth and ancestry. |
| `interrupt_subagent` | `child_id` | Sets a per-child cancel flag (Redis, `subagent:cancel:<child_id>`, 10-minute TTL) and marks a **running** child `interrupted`; the child stops at its next step with `reason = interrupted`, keeps its transcript, and can be continued later. A child that already finished (`completed` / `failed` / `cancelled`) is refused with `child_not_running` and keeps its recorded status; interrupting an already-`interrupted` child answers `interrupted` without rewriting anything (Issue #777). The session's own cancel is untouched. |
| `list_subagents` | — | Lists this session's children (id, persona, status, depth, model role, provider, tokens, steps, last message). |

- **Authority.** The owning parent session is the authority: `get_run(tenant_id, session_id, child_id)` scopes the lookup, so a child id from another session or another tenant is refused with `unknown_child` and never loaded. A child that is still `running` is refused with `child_busy` (interrupt it first); a persona row that no longer exists is refused with `persona_missing`; a child that ran on an external provider (Issue #760) is refused with `provider_not_continuable` — such a provider executes once and keeps no conversation the hub could resume.
- **The child id is announced.** A successful delegate answer ends with a one-line trailer `[subagent child_id: <id> — continue it with send_to_subagent]`; a structured failure payload already carries `child_id` in its JSON body, so it is returned unchanged.
- **No new capability.** Continuing a child rebuilds its tool pool with the same `_build_child_pool` filter a fresh child gets, so `send_to_subagent` can only reproduce the persona's existing restrictions — never widen them. `send_to_subagent` gets the same extended tool timeout a delegate tool has, because it runs a whole child inside one call.
- **Lifecycle.** The row is written best-effort (a persistence failure is logged and never fails the delegation) and deleted with its session on both single and batch delete (`subagent_run_service.delete_for_session`). The interrupt flag is single-use and consumed: the child's next poll removes it, and every terminal path of the child run clears it (Issue #777), so a `send_to_subagent` after a real interrupt runs normally instead of stopping at its first step.
- **Billing.** Child tokens (first run and every continuation) are still billed to the parent turn via `SubagentBus.add_usage`.

---

## 8. Managing MCP Servers

MCP (Model Context Protocol) servers let you connect external tools without writing code. Instead of building each integration manually, you configure a connection to any MCP-compliant server and sync its tools into the platform. Synced MCP tools appear in the **Tools** list with type `mcp` and category `MCP`, and work identically to built-in tools in the chat area.

### 8.1 Supported Transports

| Transport | Use Case |
|---|---|
| **Streamable HTTP** | Remote MCP servers over HTTP/SSE. Best for Docker deployments — the server runs as a separate service (sidecar, SaaS, or serverless). |
| **Stdio** | Local MCP servers spawned as a subprocess (e.g., `npx @modelcontextprotocol/server-github`). Requires the server runtime (Node.js, Python, etc.) to be available in the backend container, or route through an HTTP proxy sidecar (`supergateway`). |
| **WebSocket** | Persistent bidirectional connections for streaming use cases. |

### 8.2 Add an MCP Server

1. Go to **Admin Area → MCP Servers**
2. Click **Add MCP Server**
3. Fill in the fields:
   - **Server Name** — a label to identify this connection
   - **Transport** — select `Streamable HTTP`, `Stdio`, or `WebSocket`
   - **Server URL** (HTTP/WS) — the MCP server endpoint, e.g., `https://learn.microsoft.com/api/mcp`
   - **Command** (stdio) — the program to run, e.g., `npx`
   - **Arguments** (stdio) — one per line, e.g., `-y`, `@modelcontextprotocol/server-github`
   - **Environment Variables** — `KEY=VALUE` per line; encrypted at rest via Fernet
   - **HTTP Headers** — `KEY=VALUE` per line for Authorization or API keys; encrypted at rest
   - **Allowed Tools** — leave empty to allow all tools from this server, or type specific tool names to filter

4. Click **Test Connection** to verify the server is reachable and see what tools it exposes
5. Click **OK** to save the configuration
6. Click **Sync Tools** to discover the server's tools and register them as Tool records

### 8.3 Syncing Tools

When you click **Sync Tools**, the platform:
1. Connects to the MCP server and calls its `tools/list` endpoint
2. For each discovered tool, creates or updates a record in the **Tools** table with:
   - `type`: `mcp`
   - `name`: `{Server Name}: {tool_name}`
   - `config.mcp_server_id`: reference to the MCP server config
   - `config.tool_name`: the tool's original name on the server
3. Tools that were previously synced but no longer appear on the server are soft-deprecated (`enabled = false`)

Synced tools immediately become available for:
- Group assignment (via **Groups**)
- Skill assignment (via **Skills**)
- Session activation (via the chat area's tool selector)

### 8.4 Synced Tools vs Built-in Tools

Synced MCP tools function identically to built-in tools:
- They appear in the **Tools** list as type `mcp`
- They can be enabled/disabled, made public, assigned to groups, and added to skills
- They appear in the chat area's **Session Tools** drawer under the **MCP** category
- The agent calls them the same way as any other tool

The only operational difference is that synced MCP tools trigger an outbound connection to the configured MCP server when invoked, which adds network latency.

### 8.5 Managing MCP Servers

From the **MCP Servers** list you can:
- **Edit** — change the server name, transport, URL, auth headers, or allowed tools filter
- **Toggle enabled** — disable a server without deleting its configuration or synced tools
- **Test Connection** — re-verify connectivity at any time
- **Sync Tools** — refresh the synced tool list (e.g., after an MCP server adds new tools)
- **Delete** — removes the server configuration AND all its synced tools from the Tools table

> **Note:** Deleting an MCP server also deletes all associated Tool records. To preserve the tools but stop the server, disable it instead.

### 8.6 Security Considerations

- **Secrets at rest**: Environment variables and HTTP headers are encrypted using the Fernet key (`ENCRYPTION_KEY`). The admin API returns masked values (`ghp_****`).
- **Network access**: The backend container must be able to reach the MCP server URL. For local servers, use the Docker host address (`host.docker.internal` on Docker Desktop, `172.17.0.1` on Linux).
- **Stdio in Docker**: Running stdio-based MCP servers (`npx`, `uvx`) requires the server runtime to be installed in the backend container. Consider using an HTTP proxy sidecar (`supergateway`) instead.

---

## 9. Managing A2A Servers

A2A (Agent-to-Agent) Protocol servers let you connect to external AI agents, discover their capabilities via Agent Cards, and use their declared skills as tools in ph-agent-hub. This enables your agents to collaborate with remote agents across different platforms.

### 9.1 A2A Client vs A2A Server

ph-agent-hub implements both sides of the protocol:

| Role | Description |
|---|---|
| **A2A Client** | Connect to remote A2A agents, fetch their Agent Card (`/.well-known/agent-card.json`), and sync their skills as Tool records. This works just like MCP server integration. |
| **A2A Server** | Expose ph-agent-hub agents to the A2A ecosystem. Other A2A-compliant clients can discover your platform via `GET /.well-known/agent-card.json` and execute tasks via `POST /message:send`. Requires `A2A_SERVER_ENABLED=true`. |

### 9.2 Add an External A2A Agent

1. Go to **Admin Area → A2A Servers**
2. Click **Add A2A Server**
3. Fill in the fields:
   - **Server Name** — a label to identify this connection
   - **Base URL** — the remote agent's base URL, e.g., `https://research-agent.example.com`
   - **Agent Card Path** — defaults to `/.well-known/agent-card.json` (the IANA-registered well-known URI per A2A spec). Change if the remote agent uses a non-standard path.
   - **Protocol Binding** — the A2A protocol binding: `HTTP+JSON/REST` (default), `JSON-RPC 2.0`, or `gRPC`
   - **Authentication Scheme** — how the remote agent expects authentication: `None`, `Bearer Token`, or `API Key`
   - **Auth Token** — the bearer token or API key (encrypted at rest via Fernet)
   - **Custom HTTP Headers** — additional headers sent with every request; `KEY=VALUE` per line
   - **Allowed Skills** — leave empty to allow all skills from this agent, or type specific skill IDs to restrict

4. Click **Test Connection** to verify the agent is reachable — this fetches and validates the Agent Card
5. Click **OK** to save
6. Click **Sync Skills** to discover the agent's skills and register them as Tool records

### 9.3 Syncing Skills

When you click **Sync Skills**, the platform:
1. Fetches the remote agent's Agent Card via the configured path
2. For each declared skill, creates or updates a Tool record with:
   - `type`: `a2a`
   - `name`: `{Server Name}: {skill_name}`
   - `config.a2a_server_id`: reference to the A2A server config
   - `config.skill_id`: the skill's original ID on the remote agent
3. Skills that were previously synced but no longer appear on the Agent Card are soft-deprecated (`enabled = false`)

Synced A2A skills appear in the **Tools** list with type `a2a` and category `Communication`. They can be assigned to groups, added to skills, and activated in sessions just like any other tool.

### 9.4 Managing A2A Servers

From the **A2A Servers** list you can:
- **Edit** — change the server name, URL, auth settings, or allowed skills filter
- **Toggle enabled** — disable a server without deleting its configuration or synced tools
- **Test Connection** — re-fetch and validate the Agent Card at any time
- **Sync Skills** — refresh the synced tool list (e.g., after a remote agent adds new skills)
- **Delete** — removes the server configuration AND all its synced tools

> **Note:** Deleting an A2A server also deletes all associated Tool records. To preserve the tools but stop the server, disable it instead.

### 9.5 Security Considerations

- **Secrets at rest**: Auth tokens and custom headers are encrypted using the Fernet key (`ENCRYPTION_KEY`). The admin API returns masked values.
- **Network access**: The backend container must be able to reach the remote agent's URL.
- **Agent Card validation**: The connection test fetches and validates the Agent Card against the A2A specification schema. Unreachable or malformed endpoints return descriptive errors.

### 9.6 Resilience Configuration (Issue #409)

Each A2A server has configurable resilience parameters under the **Advanced / Resilience** section in the edit form. These control retry behavior, timeouts, and circuit breaker thresholds when your agents call remote A2A skills.

| Field | Default | Description |
|---|---|---|
| **Max Retry Attempts** | 3 | Number of times to retry on transient errors (timeout, 5xx, connection reset) |
| **Retry Backoff Base (s)** | 1.0 | Exponential backoff base: `base × 2^attempt` |
| **Retry Backoff Max (s)** | 60.0 | Maximum seconds between retries |
| **Connect Timeout (s)** | 30.0 | HTTP connection timeout |
| **Read Timeout (s)** | 300.0 | HTTP read timeout for non-streaming calls |
| **Stream Timeout (s)** | 600.0 | HTTP read timeout for streaming responses |
| **Circuit Breaker Threshold** | 5 | Consecutive failures within the window to trip the circuit |
| **Circuit Breaker Window (s)** | 60 | Time window for counting consecutive failures |
| **Circuit Breaker Cooldown (s)** | 300 | Cooldown before the circuit allows a probe request |

### 9.7 Tool Management

Tools have a **Description** field (visible and editable in the admin Tool form) that allows administrators to document what each tool does. This description is stored in the database and displayed as a tooltip on the tool's name in the list view.

When creating or editing an **A2A-type tool**, the form shows structured fields for:

| Field | Description |
|---|---|
| **A2A Server** | The remote A2A server to connect to |
| **Skill ID** | Identifier of the remote skill |
| **Skill Name** | Human-readable name for the skill |
| **Skill Description** | Description of what the remote skill does |
| **Input Modes** | Accepted media types (`text/plain`, `application/json`) |
| **Output Modes** | Response media types (`text/plain`, `application/json`) |
| **Examples** | Usage examples (one per line) |
| **Tags** | Comma-separated tags for categorization |

These fields are stored in the tool's `config` JSON and used by the A2A tool wrapper to build the rich docstring and negotiate media types with the remote agent.

#### Circuit Breaker Behaviour

1. **Normal operation**: All calls proceed normally
2. **Threshold reached**: After N consecutive failures (within the window), the circuit opens — the server is marked **Degraded** in the admin UI
3. **Cooldown**: While degraded, all calls are immediately rejected with a clear error
4. **Probe**: After the cooldown elapses, the next call is allowed as a probe
5. **Auto-recovery**: If the probe succeeds, the circuit resets; if it fails, the cooldown restarts

The circuit breaker state is stored in Redis and auto-clears after 2× cooldown of inactivity.

#### Observability

Every A2A call is logged with:
- **Trace ID** — unique correlation ID for the call chain
- **Server name** + **skill ID** — which remote skill was called
- **Latency** — call duration in milliseconds
- **Status** — `success`, `timeout`, `error`, or `circuit_open`
- **Retry count** — how many retries were attempted

##### A2A Call Logs UI

**Admin Area → A2A Call Logs** provides a read-only table view of all A2A call records. The page displays:

| Column | Description |
|--------|-------------|
| **Timestamp** | When the call occurred (sorted newest-first by default) |
| **Server** | The A2A server name the call was routed to |
| **Skill ID** | The remote skill identifier |
| **Status** | Colored tag: <Tag color="green">Success</Tag>, <Tag color="red">Error</Tag>, <Tag color="orange">Timeout</Tag>, <Tag color="purple">Circuit Open</Tag> |
| **Latency (ms)** | Call duration in milliseconds |
| **Retries** | Number of retry attempts |
| **Error** | Truncated error message (if any) |

**Filters** are available above the table:
- **Server** — dropdown populated from configured A2A servers
- **Status** — dropdown with all four status values
- **Date range** — date picker to narrow results by creation date

Click any row to **expand** it and view the full **Trace ID** and **Error Message** details.

Call logs are immutable append-only records that survive A2A server deletion. They can be filtered by server, status, or date range.

---

## 10. Configuring OAuth for Personal Accounts (Issue #312)

Some tools (Email, Calendar, Tasks, GitHub, ERPNext) support **per-user credentials** — each user connects their own account (Gmail, Outlook, GitHub PAT, etc.) instead of sharing a single tenant-level configuration.

### 10.1 How It Works

1. **Admin creates one tool** per type (e.g., one "Email" tool, one "Calendar" tool)
2. **Users connect their own accounts** in Account Settings (gear icon in the chat sidebar)
3. **Credentials are stored per-user** in the `user_tool_credentials` table, encrypted at rest
4. **At runtime**, the agent uses each user's credentials automatically — no manual tool activation needed

> **Security note (Issue #345):** The OAuth state parameter is a server-side nonce stored in
> Redis with a 10-minute TTL. It is single-use (consumed atomically on callback) and
> tamper-evident — forged or replayed states are rejected. Users must complete the OAuth
> consent flow within 10 minutes. If the state expires, the callback fails with a clear
> error and the user must retry.

Tools with connected accounts are **always available** in the agent's tool set, regardless of auto-selection keyword matching.

### 10.2 Google OAuth Setup

To allow users to connect Gmail, Google Calendar, and Google Tasks:

1. Go to [Google Cloud Console](https://console.cloud.google.com) → **APIs & Services**
2. Create a project (or select an existing one)
3. Enable these APIs:
   - `Gmail API`
   - `Google Calendar API`
   - `Google Tasks API`
4. Go to **Credentials** → **Create Credentials** → **OAuth 2.0 Client ID**
5. Application type: **Web application**
6. Add the authorized redirect URI: `{API_BASE_URL}/api/credentials/oauth/google/callback`
7. Copy the **Client ID** and **Client Secret**
8. Add them to the environment configuration:

```env
GOOGLE_CLIENT_ID=your-client-id.apps.googleusercontent.com
GOOGLE_CLIENT_SECRET=your-client-secret
API_BASE_URL=https://api.your-domain.com
FRONTEND_URL=https://app.your-domain.com
```

### 10.3 Microsoft OAuth Setup

To allow users to connect Outlook, Outlook Calendar, and Microsoft To Do:

1. Go to [Azure Portal → App registrations](https://portal.azure.com/#view/Microsoft_AAD_RegisteredApps/ApplicationsListBlade)
2. Click **New registration**
3. Name: `PH Agent Hub` (or any name)
4. Supported account types: **Accounts in any organizational directory and personal Microsoft accounts**
5. Redirect URI: `{API_BASE_URL}/api/credentials/oauth/microsoft/callback`
6. Click **Register**
7. Copy the **Application (client) ID**
8. Go to **Certificates & secrets** → **New client secret** → copy the value
9. Go to **API permissions** → **Add a permission** → **Microsoft Graph** → **Delegated permissions**
10. Add these scopes:
    - `Mail.Read`
    - `Mail.Send`
    - `Calendars.ReadWrite`
    - `Tasks.ReadWrite`
    - `offline_access`
11. Click **Grant admin consent** (optional for personal accounts, required for organizational accounts)
12. Add to environment:

```env
MS_CLIENT_ID=your-application-id
MS_CLIENT_SECRET=your-client-secret
```

### 10.4 User Setup (No Action Required from Admin)

Once OAuth is configured, users:
1. Click the gear icon ⚙️ in the chat sidebar → **Account Settings**
2. Click **Connect Account** for Email, Calendar, or Tasks
3. Choose Google or Microsoft — the OAuth popup handles authentication
4. Their accounts appear with a green status dot

Manual IMAP setup (for providers without OAuth) is available from Account Settings → Connect Account → Other Email (IMAP).

---

## 11. Managing Templates & Skills

### 11.1 Templates

Templates define reusable system prompts and default configurations for agent sessions. They include:
- System prompt text
- Default model selection
- Default skill
- Allowed tools

Users select templates when creating or configuring chat sessions.

### 11.2 Skills

Skills are named agent execution profiles that bundle model, template, and tool defaults. There are two types:

**Prompt Based** (`execution_type = prompt_based`):
- Runs a single conversational agent using the MAF `Agent` class.
- Requires a **Template** (provides the system prompt that defines the agent's behavior).
- Optionally link a **Default Model** and **Tools**.
- MAF Target Key is hidden — not used at runtime for this type.

**Workflow Based** (`execution_type = workflow_based`):
- Delegates to a registered MAF Workflow module for multi-step orchestration.
- Requires a **MAF Target Key** that matches a registered workflow module in the backend (`src/agents/workflows/`).
- Template is hidden — workflows carry their own orchestration logic.

**Goal Based** (`execution_type = goal_based`):
- Define an objective instead of a detailed prompt — the agent plans its own execution to achieve the goal.
- Requires a **Template** (provides the goal description).
- The agent autonomously breaks down the goal into steps and executes them.

Both types share:
- **Title** (required) and **Description** (optional)
- **Visibility**: `tenant` (available to all users in the tenant) or `personal` (owned by the creating user)
- **Enabled** toggle

**Tenant skills** (created in Admin Area, `visibility=tenant`) are available to all users in the tenant. **Personal skills** (created by users in the chat area) are owned by the creating user.

### 11.3 Run budgets

Each skill (Admin → Skills) and template (Admin → Templates) can set per-run budgets for the agent turn via the `agent_config` JSON:

- **Max Steps per Turn** (`agent_config.max_steps`): integer 1..500, default `50`.
- **Max Input Tokens per Turn** (`agent_config.max_input_tokens`): integer >= 0, default `0` (0 = unlimited).

Defaults are `50` steps and unlimited input tokens. Precedence per dimension is skill → template → global setting: `AGENT_MAX_STEPS` is the global fallback for `max_steps`, and `AGENT_MAX_INPUT_TOKENS` for `max_input_tokens`. At 60% of a run budget the agent emits a `budget_warning` stream event; at 100% it stops, tells the user the budget and the amount consumed, makes one tool-less wrap-up call, and appends a deterministic budget footer to the final text.

**What the budget counts.** `max_input_tokens` and the `context_pressure`
threshold both compare against `metrics.cumulative_input_tokens`: the sum of the
provider-reported prompt sizes of every model request the turn made (cache
reads and writes included, plus the tool-less wrap-up call when the turn stops
early). It is not the size of any single prompt, and the same number is written
to the turn's usage log (`tokens_in`) and the session statistics.
`last_input_tokens` is only the final request's prompt size — the figure the
context-window percentage uses. Cumulative provider snapshots are normalized to
one increment per request before they are summed, so the counter is not
multiplied by the number of rounds (Issue #682).

**Recommended `max_input_tokens` for tool-heavy skills.** A tool-heavy turn
re-sends the whole conversation, including every tool result, on each model
round, so its *cumulative* input is many times the window: a 46-round turn can
spend 10M+ input tokens even though no single prompt exceeded ~300K. Leaving
`max_input_tokens` at `0` therefore means the run ends
only when the model stops calling tools. Set it to roughly **20× the model's
declared context window** for tool-heavy skills — for example `2_000_000` for
a 128K model and `5_000_000` for a 256K model — and lower it for cost-sensitive
tenants. The per-turn `metrics` part records `avg_input_tokens_per_step` and
`context_growth` (last prompt size minus first, in tokens) so the multiplier
can be tuned from real runs.

Independently of `max_input_tokens`, the agent emits a one-per-turn
`context_pressure` stream event and a warning log when cumulative input
crosses `AGENT_CONTEXT_PRESSURE_MULTIPLIER` × the model window (default `20`,
`0` disables). Use it to find turns that are growing without ever tripping a
budget. Models with no declared `context_length` never fire it. The per-turn
`metrics` part records the evidence for that event — `cumulative_input_tokens`
(the counter the threshold is compared against) and
`context_pressure_at_input_tokens` (its value when it fired, `null` if it never
did) — plus `app_version`, the build that recorded the turn; the export's own
top-level `app_version` names the build that produced the export, so the two
can differ for an old session (Issue #672).

Two absolute ceilings keep the defences effective on large-window models:
`TOOL_OUTPUT_CAP_MAX_CHARS` (default `40_000`) caps a single tool result
entering the model context, and `COMPACTION_TOKEN_CEILING` (default
`150_000` tokens) caps the mid-run compaction budget. Both accept `0` to
restore the purely window-scaled behaviour, which is not recommended. A
truncated line-oriented result keeps a contiguous head (~95 % of the cap) and
a small tail, so paging forward through a large document does not re-deliver
text the previous page already carried; single-line payloads keep both ends
(Issue #672).

**Context-window recovery (Issue #681).** A session that outgrew the model
window used to deadlock: auto-summarization triggered only after a
`characters / 4` estimate crossed 75 % of the declared window, the one-shot
summary request was itself larger than the window, and a failed summary changed
no state — so every retry re-sent the same ~1M-token request. The runner now
budgets in tokens with a deliberately conservative, content-aware estimate
(ASCII letters 4 per token, digits and punctuation 1 per token, Greek/Cyrillic
1 per token, CJK 2 per token), reserves the model's response budget, and
replays history against that bound (newest messages first; the newest message
is kept even when it alone exceeds the budget). Summarization is split into
batches of at most `CONTEXT_SUMMARY_INPUT_RATIO` of the usable window (default
40 %), capped at `CONTEXT_SUMMARY_MAX_CHUNKS_PER_TURN` calls per turn
(default 4); the flags and the summary row commit atomically, and a failure
leaves no half-state, emits a `summarization_failed` warning and continues with
a shortened history. During a turn a projection of the next round's prompt
stops the turn with `stop_reason="context_limit"` before the provider rejects
it, and a provider rejection is classified as `context_length_exceeded` and
remembered for that exact input (`CONTEXT_SUMMARY_SKIP_TTL_SECONDS`), so the
identical failing request is not paid for again. The next turn compacts first
and replays only the compaction budget's worth of history, which guarantees
forward progress. A request whose prompt size (the previous turn's
provider-reported `last_input_tokens`) is larger than the declared window is
ignored for the trigger: that value belongs to the cumulative-accounting defect
tracked separately, not to a single prompt. The per-turn `metrics` part carries
`context_plan` (`window_tokens`, `prompt_budget_tokens`,
`prompt_estimated_tokens`, `history_tokens_estimated`, `history_truncated`,
the summarization outcome, `measured_prompt_tokens`, and the
`context_length_hit` / `context_limit_reached` flags). The current turn's own
user message is no longer replayed twice, so a file-injected request is paid
for once. A message that cannot fit even alone fails before any request is
sent, with HTTP 413 and `code="context_length_exceeded"`.

**Host file access (`read_file`, Issue #658).** The agent reads files that live
on the hub host — a repository prompt, a CSV under `data/`, a generated report
— with the built-in `read_file` tool instead of a shell/MCP command. It is
disabled until `WORKSPACE_ROOTS` names at least one existing directory
(comma-separated allowlist; paths outside the roots, `..` traversal, symlinks
and non-regular files are refused with a named `error_code`). One call returns
at most 600 lines and 30,000 characters — below the model-context cap — with
1-based line numbers, an explicit `encoding` (UTF-8 by default; pass `cp1252`
for a legacy code page) and a `continue_at` line for the next page, so a large
file is paged with arithmetic instead of guesswork. In Docker, mount the
directory into the backend container and point the setting at its in-container
path (e.g. volume `./workspace:/data/workspace` and
`WORKSPACE_ROOTS=/data/workspace`).

### 11.3.1 Remote workspace command approvals and audit (Issues #694–#697)

Remote commands are governed by the helper protocol `phub-remote/3`. The hub
requires `/3` and installs or replaces the helper automatically from the
artifact baked into its image (Issue #697); an older `/1` or `/2` helper is
refused and never run (fail closed). A helper install does not block a chat: a
failure is recorded as `last_error` on the connection and audited as
`workspace.helper_install_failed`, and the session runs without workspace
tools until the helper is fixed.

Audit actions appear in **Admin → Audit log** without a schema change:
`workspace.exec` (one row per `exec`/`run_start`, including denied, cancelled,
expired and failed outcomes), `workspace.write` (one row per reviewed file
mutation, including create/update/delete), `workspace.connection_created`,
`workspace.connection_updated`, `workspace.connection_enabled`,
`workspace.connection_disabled`, `workspace.connection_deleted`,
`workspace.connection_tested`, `workspace.credential_set`,
`workspace.credential_deleted`, `workspace.session_bound`,
`workspace.session_unbound`, `workspace.helper_installed` and
`workspace.helper_install_failed`. Command/write payloads contain the command
(capped at 4096 characters), cwd, workspace snapshot, exit code, duration,
cancelled/timed-out flags, output byte count, approved-by, approval/token ids
and, for writes, the operation and before/after hashes. They never contain the
SSH key, environment values, file content or the command-output body. Audit
rows are append-only and retained indefinitely by default; apply your own
database retention/archival policy if required.

Tunables: `WORKSPACE_APPROVAL_TTL_SECONDS` (default 900),
`WORKSPACE_APPROVAL_TOKEN_TTL_SECONDS` (300),
`WORKSPACE_APPROVAL_SWEEP_SECONDS` (60),
`WORKSPACE_AUDIT_COMMAND_MAX_CHARS` (4096),
`WORKSPACE_HELPER_PROTOCOL` (`phub-remote/3`),
`WORKSPACE_REMOTE_EXECUTION_ENABLED` (true),
`WORKSPACE_HELPER_AUTO_INSTALL` (true),
`WORKSPACE_HELPER_ARTIFACT_DIR` (`/opt/phub-remote`),
`WORKSPACE_HELPER_CHECK_INTERVAL_SECONDS` (3600),
`WORKSPACE_HELPER_RETRY_SECONDS` (300) and
`WORKSPACE_HELPER_INSTALL_TIMEOUT_SECONDS` (120).

### 11.3.2 Remote workspaces (administration)

**Ownership and sharing.** A workspace connection is one machine + SSH user +
root directory. A **personal** connection is owned by its creator and is
invisible to everyone else (cross-user access returns 404, not 403). An
administrator can create a **shared** connection with the **Share with everyone
in this tenant** switch: every active user in the tenant sees and can bind it,
while tenant administrators manage it. Sharing never shares keys — each user
installs their own encrypted SSH key for the connection.

**Lifecycle.** Disabling a connection cancels every live run bound to it,
disables its managed tool row and audits the change; existing bindings survive
so re-enabling restores access. Deleting it cancels runs, removes the
credential rows, the active-tool rows, the managed tool row and the bindings.
A session can use at most one workspace, and changing it while a run is live
returns 409 `session_running`.

**Review policy.** Each connection has a `review_mode`: `destructive` (default;
overwrites/edits/deletes pause), `always` (every change pauses) or `off` (no
pause; compare-and-swap, diffs and audit still apply). A shared connection may
not select `off`.

**Helper distribution.** The backend image bakes the pinned `phub-remote`
release into `/opt/phub-remote` (the `PHUB_REMOTE_VERSION` build argument;
`WORKSPACE_HELPER_ARTIFACT_DIR` selects the directory); the hub pushes the
matching binary over the connection's verified SSH session on first use and on
every Test. Set `WORKSPACE_HELPER_AUTO_INSTALL=false` to require manual
installation (`remote/scripts/install.sh`). A missing artifact directory
disables auto-install with `helper_artifact_missing` and never breaks a chat.

**Network and security.** The backend needs outbound TCP to each target's SSH
port; there is no egress allowlist, so an authenticated user can ask the hub to
connect to any host/port (the Test endpoint is rate-limited and tenant-scoped).
Apply network policy at the infrastructure level. Root confinement, the
destructive-command policy and the approval tokens are enforced by the helper
on the remote side (Landlock + rooted opens), not by the hub. Set
`WORKSPACE_REMOTE_EXECUTION_ENABLED=false` to turn the whole execution plane
off. This feature is unrelated to the host-file `read_file` /
`WORKSPACE_ROOTS` setting above: that one lets the agent read files on the hub
host, while a workspace connection executes on the remote machine.

### 11.4 MAF Target Keys

The `maf_target_key` is only required for **Workflow Based** skills. It must match a registered workflow module in the backend codebase (`src/agents/workflows/`). If the key doesn't match any registered target, the backend logs a warning on startup but does not crash.

For Prompt Based skills, the key is auto-generated from the title if left empty (e.g., "Sales Assistant" → `sales_assistant`). It is not used at runtime for this execution type.

---

## 11. Embed Widget Configurations

Embed configurations let you offer the AI chat assistant on external websites via
a `<script>` tag. See the dedicated [`embed-widget.md`](embed-widget.md) guide for
full details.

### 11.1 Creating an Embed Config

1. Go to **Admin → Embed Widget**
2. Click **New Embed Config** and fill in the form
3. Copy the generated embed snippet **immediately** — the token is shown only once
4. Paste the `<script>` tag on your website

### 11.2 Configuration Options

- **Name** — descriptive label for admin reference
- **Allowed Origins** — optional domain whitelist (comma-separated)
- **Theme** — primary color, logo URL, greeting text, position (bubble/inline)
- **Default Model / Skill / Template** — optional overrides (falls back to tenant defaults)
- **Feature Toggles** — enable/disable file upload, model selection, feedback,
  follow-up questions, and cross-session memory per embed

### 11.3 Managing Tokens

- **Regenerate** invalidates the old token immediately — update your website's snippet
- **Copy Snippet** copies the current `<script>` tag to your clipboard
- **Delete** permanently removes the embed config (existing sessions continue until
  their 24h TTL expires)

---

## 11. Licensing & Tenant Gating *(v1.10)*

PH Agent Hub supports a free/pro licensing model that controls how many tenants can be created.

### 12.1 Free Tier

- By default, a fresh deployment allows up to **3 tenants** (configurable via `MAX_FREE_TENANTS`)
- When the limit is reached, attempting to create a new tenant returns `402 Payment Required`
- No license key is required — the free tier works out of the box

### 12.2 Pro License

To remove the tenant limit, install a Pro license:

1. Obtain a license key from the PH Agent Hub team (Ed25519-signed token)
2. Set the `LICENSE_PUBLIC_KEY` environment variable (base64-encoded Ed25519 public key)
3. Enter the license key in **Admin Area → Settings → Licensing**
4. The license is verified using Ed25519 signature verification. If valid, the tenant creation limit is removed.

**Security notes:**
- The `LICENSE_PUBLIC_KEY` must match the key used to sign the license
- License verification is performed server-side on every `POST /admin/tenants` request
- If the license key is invalid, expired, or tampered with, the system falls back to the free tier limit
- Leaving `LICENSE_PUBLIC_KEY` empty disables license verification entirely (free tier only)

### 12.3 License Key Input

When entering a license key:
- Internal whitespace is automatically stripped
- Expiration dates are formatted for readability
- The key is stored encrypted at rest

---

## 12. Groups (Access Control)

Groups let you control which users can access specific models and tools. Instead of making every model and tool available to an entire tenant, you can restrict access to subsets of users.

### 12.1 How Groups Work

- **Create a group** — a named container (e.g., "Finance Team", "Developers")
- **Add members** — assign users to the group
- **Assign models** — restrict which AI models the group can use
- **Assign tools** — restrict which tools the group can access

A user can belong to multiple groups. When group-based access is active, users see only:
- **Models** that are assigned to at least one of their groups (or marked `is_public`)
- **Tools** that are assigned to at least one of their groups (or marked `is_public`)

### 12.2 Create a Group

1. Go to **Admin Area → Groups**
2. Click **Create**
3. Enter a group name
4. Save

### 12.3 Manage Group Members

1. Open a group
2. Go to the **Members** tab
3. Add or remove users

### 12.4 Assign Models and Tools

1. Open a group
2. Go to the **Models** or **Tools** tab
3. Add the resources you want this group to access

> **Subagents and access (Issue #635).** Subagent tools follow the same rule: only Public or group-assigned personas appear in a user's tool drawer and in the Auto Tool Selection candidate pool. Newly created subagents are Public by default; turn **Public** off and assign the tool to a group to restrict it. Auto-select logs the personas it retained and any excluded by access at INFO.

---

## 13. Managing Background Tasks

**Admin Area → Background Tasks** lists all background agent executions across the platform. Background tasks are long-running agent runs that execute independently of a user's current chat session.

### 13.1 Viewing Background Tasks

- **Admins**: See all background tasks across all tenants
- **Managers**: See tasks within their own tenant only

The task list displays status (`RUNNING`, `COMPLETED`, `FAILED`, `CANCELED`), the user who started it, the session context, timestamps, and progress information.

### 13.2 Cancelling Tasks

Admins and managers can cancel any `RUNNING` background task from the admin panel. This sends a cancellation signal to the agent loop, which stops execution at the next safe boundary.

### 13.3 Configuration

| Setting | Default | Env Variable |
|---|---|---|
| Max concurrent tasks per user | 3 | `MAX_CONCURRENT_BACKGROUND_TASKS_PER_USER` |
| Task timeout (seconds) | 3600 (1 hour) | `BACKGROUND_TASK_TIMEOUT_SECONDS` |

---

## 14. Managing Scheduled Tasks

**Admin Area → Scheduled Tasks** lists all time-based autonomous agent executions. Scheduled tasks can be one-shot (run at a specific datetime) or recurring (cron-like schedule).

### 14.1 Task States

| State | Description |
|---|---|
| `ACTIVE` | Task is enabled and will execute at its scheduled time |
| `PAUSED` | Task is suspended and will not fire until resumed |

### 14.2 Creating a Scheduled Task

1. Go to **Admin Area → Scheduled Tasks**
2. Click **Add Scheduled Task**
3. Configure:
   - **Name** — human-readable label
   - **Prompt** — the instruction the agent will execute
   - **Model** — which AI model to use
   - **Tools** — which tools the agent can access
   - **Schedule** — one-shot datetime or cron expression
   - **Session** — optional existing session to execute in
4. Click **Save**

### 14.3 Managing Tasks

- **Pause** — suspend a task without deleting it
- **Resume** — reactivate a paused task
- **Delete** — permanently remove a task

### 14.4 Configuration

| Setting | Default | Env Variable |
|---|---|---|
| Scheduler poll interval | 30 seconds | `SCHEDULER_POLL_INTERVAL_SECONDS` |

The scheduler runs in the backend process. In testing mode (`TESTING=true`), the scheduler loop is disabled to prevent DB lock contention.

---

## 15. Admin Memory & Session Management

### 15.1 Memory Management

**Admin Area → Memories** shows all memory entries across the platform:
- **Admins**: See all memory entries, optionally filtered by tenant or user
- **Managers**: See entries in their own tenant only

You can view and delete any memory entry. Deleting a memory entry removes it permanently — the user will no longer see it in their Memory Manager.

To remove several entries at once, select them with the checkboxes and click **Delete Selected**. Administrators can delete any selected entry; managers are limited to entries in their own tenant. Entries that no longer exist or belong to another tenant are reported as skipped.

### 15.2 Session Management

**Admin Area → Sessions** provides a read-only view of all permanent chat sessions:
- **Admins**: See all sessions across all tenants
- **Managers**: See sessions in their own tenant only

You can view session metadata (title, user, tags, pin status) and delete sessions. Deleting a session permanently removes all its messages, file uploads, and feedback.

### 15.3 Mass Delete Sessions

**Admin Area → Sessions** supports selecting multiple sessions and deleting them in bulk. This is useful for cleanup of old or unused sessions.

---

## 16. Analytics & Monitoring

### 16.1 Usage Analytics

**Admin Area → Analytics** shows token usage:
- **Admins**: See all tenants
- **Managers**: See their own tenant only

Usage logs are written automatically on every completed agent run (both streaming and non-streaming).

### 16.2 Audit Logs

**Admin Area → Audit** shows a read-only log of all administrative mutations:
- Who performed the action
- What was changed (tenant, user, model, tool, template, skill)
- When it happened

Audit logs are **immutable** — they cannot be deleted or modified. Only admins can view them.

### 16.3 System Logs

**Admin Area → Logs** provides a view of agent activity and error logs. (Currently a stub — detailed log strategy is planned for a future release.)

---

## 17. Security Best Practices

1. **Change the default admin password** immediately after first deployment
2. **Use strong, unique values** for `JWT_SECRET` and `ENCRYPTION_KEY`
3. **Back up your `ENCRYPTION_KEY`** — losing it means all stored API keys are unrecoverable
4. **Never share your `env` file** — it contains secrets
5. **Rotate JWT secrets periodically** — this invalidates all existing tokens
6. **Use HTTPS in production** — Traefik handles this automatically with Let's Encrypt
7. **Restrict admin role** — only assign `admin` to trusted operators
8. **Review audit logs regularly** for suspicious activity

---

## 18. Troubleshooting

### Backend won't start

Check the logs:
```bash
docker compose logs backend
```

Common issues:
- **Missing `ENCRYPTION_KEY`**: Generate one and add it to `env`
- **Database connection refused**: Ensure MariaDB is healthy (`docker compose ps`)
- **Import errors**: Rebuild the image (`docker compose up --build`)

### Migration fails

```bash
docker compose exec backend alembic upgrade head
```

Check for manual migration conflicts in `backend/src/db/migrations/versions/`.

### Can't log in

- Verify the seed script ran: `docker compose logs backend | grep "\[seed\]"`
- If no `[seed]` output, run manually: `docker compose exec backend python scripts/seed.py`
- Check that the user is active in the database (phpMyAdmin → `users` table → `is_active`)

### Models don't appear in the chat

- Verify the model is **enabled** in Admin Area → Models
- Verify the model belongs to the correct tenant
- Verify the user's tenant matches the model's tenant

### A change in Admin → Settings has no effect

**Admin → Settings → Environment Settings** lists every setting the backend
reads, with its current value, default and source (Issue #765):

- **Read-only with a "set by environment" tag** — the variable is defined in
  your `env` file. The environment always wins, so the change must be made
  there and the stack restarted. The API refuses to store a different value.
- **"restart required" badge** — the value is captured when the backend process
  (or a background loop) starts. The save is stored and audited; it applies on
  the next restart (`docker compose restart backend`).
- **No badge** — the value applies immediately in the process that served the
  request, and in every other replica within 30 seconds.
- If a stored value is rejected on load it is ignored with a warning in the
  backend log and the default is used (`docker compose logs backend | grep
  "Ignoring invalid stored setting"`).

The full reference — default, type, range, editable-vs-env-only and why — is
[docs/configuration.md](configuration.md).
