# End User Guide — PH Agent Hub

This guide is for end users (`user` role) who use PH Agent Hub to chat with AI agents. It covers everything you can do in the chat area — from starting your first conversation to using advanced features like branching, memory, and file uploads.

Quick links:
- Documentation index: [README.md](README.md)
- Public demo: [agent.kainotomo.com/demo](https://agent.kainotomo.com/demo)

![Dual UI and multi-tenant architecture](assets/dual-ui-multi-tenant.svg)

---

## 1. Getting Started

### 1.0 Trying the Demo (No Account Required)

If the platform administrator has enabled the demo, you can try PH Agent Hub
without creating an account:

1. On the **login page**, click **Try It Now**
2. You're taken to a simplified chat interface — start typing immediately
3. Your session is **anonymous and temporary** — it expires after 1 hour
4. A banner reminds you that conversations are temporary
5. Click **Sign Up Free** on the banner to create a full account

**Limitations of demo mode:**
- Sessions expire after 1 hour — all messages are lost on expiry
- No sidebar, model selector, or settings are available
- No memory or branching
- Rate limits apply (10 sessions/hour, 30 messages/minute)

The demo is intended to give you a quick taste of the platform. For full access,
sign up for an account.

### 1.1 Logging In

1. Open the PH Agent Hub web app in your browser
2. Enter your email and password
3. Click **Log In**

Your login persists across page reloads — you won't need to re-enter your credentials until your session expires.

### 1.2 The Chat Area

After logging in, you'll see the chat area with:
- **Left sidebar**: Your session list (five chats per folder at a time, with a **Show N more sessions** button), search bar, and new session button
- **Main area**: The active conversation
- **Top bar**: Model selector, template selector, and session controls
- **Input area**: Message composer with skill selector, tool manager, file upload, and memory buttons
- **Usage toolbar** (below the input): shows session statistics (turns, steps, tokens/sec), total token usage with cache-hit percentage, and the context-window ring; click each to open a details popover. Per-response token counts are no longer shown on individual messages.

**Reading the usage toolbar (3.18.0):**

- **Turns** — persisted assistant turns. A user message whose run never produced
  an assistant row is not counted.
- **Steps** — model rounds. The final text-only round counts, and a parallel
  tool batch is still one round. The **Steps / tool calls** row pairs that count
  with individual tool executions.
- **LLM time / Tool time** — measured model-round wall time and tool-call time,
  respectively. They are independent; a parallel batch can make the tool sum
  exceed the turn’s wall time without distorting LLM time.
- **TTFT** — mean per-model-round time to the first token (text, reasoning, or a
  tool call). It is not per-turn time to first visible text.
- **TPS** — decode-only output speed (first token to assembled message), so
  prefill and tool time are excluded.
- **Token usage** — total prompt tokens (uncached + cache read + cache write)
  plus output. Cache hit never rounds a partial hit up to 100%; a 99.6% hit
  reads as 99.6%.
- **Context ring** — the provider-reported prompt size of the latest request
  when available, otherwise an estimate after compaction. The popover names the
  source.
- **Summary card** — when older messages are compacted the summary appears as
  a yellow **Summary** card in the conversation; its text is rendered as
  markdown and a long summary opens with **Show more**.
- **Live updates** — while a turn is running the footer updates from an
  in-flight overlay; when the turn is saved, the persisted row takes over.
  Deleting a message does not reduce lifetime usage totals.
- **Legacy sessions** — turns recorded before 3.18.0 keep their old
  turn-based timing. Their TTFT/TPS rows are omitted and the popover explains
  that legacy timing is in use.

---

## 2. Chat Sessions

### 2.1 Create a Session

Click **New Session** in the left sidebar, or start typing a message — a session is created automatically.

Sessions can be:
- **Permanent**: Saved to the database. Appears in your session list. Supports all features.
- **Temporary**: Lives only in Redis. Disappears after inactivity. Does not support branching or editing.

Temporary sessions can be **converted to permanent** — click the **Finalize** button to migrate the session and all its messages from Redis to the database.

### 2.2 Pin a Session

Click the pin icon on any session to keep it at the top of your session list.

### 2.3 Rename a Session

Click the session title to edit it directly. Good titles help you find conversations later.

### 2.4 Convert a Temporary Session to Permanent

If you started a temporary session and later decide you want to keep it, click the **Finalize** button. This converts the session to permanent — all messages are migrated from Redis to the database, and the session appears permanently in your session list.

### 2.5 Delete a Session

Click the delete icon on a session. A confirmation dialog will appear to prevent accidental deletion. Once confirmed, the session and all its messages are permanently removed.

### 2.6 Collapse the Session List

On desktop, click the minimize button on the session sidebar to collapse it and give the chat area more space.

### 2.7 Search Sessions

Click the magnifier icon in the sidebar header to open the search field inside the sidebar. As you type, the session list itself is filtered in place — there is no separate results window.

- A search term is matched as an **exact, case-insensitive piece of text** (e.g. `MC:xpar` matches only sessions whose title, message content, or tags contain that exact substring).
- Use the **All / Title / Content / Tag** control to narrow the search scope.
- Type `#tagname` (for example `#work`) for an exact tag search.
- `%` and `_` are matched literally (they are not wildcard characters).
- Results keep your folder grouping: a folder only appears while it contains a match, and matching fields are shown as small badges on each row.
- Press **Esc**, click the **✕**, or clear the field to restore the full list. Temporary chats are not included in search results.

### 2.8 Organize Sessions into Folders

Create a folder from the **New Chat** dropdown (**New Folder**), then group your chats:

- **Move a chat**: drag a session onto a folder in the sidebar, or use the **Move to folder** icon on the session row. Choose **Unfiled** to remove it from its folder.
- **Move several chats at once**: click the select (☑) icon in the sidebar header, tick the chats, then choose **Move** in the action bar and pick a folder (or **Unfiled**).
- **Collapse a folder**: click the folder name to collapse or expand it. The state is remembered on your next visit.
- **Rename or recolour**: open the folder's **⋯** menu and choose **Rename** or **Change colour**.
- **Start a chat in a folder**: click **+** on the folder header. The new chat is filed there as soon as you send your first message.
- **Delete a folder**: choose **Delete** from the folder menu. The chats inside are kept and move to **Unfiled**.
- **Reveal older chats**: each folder shows its five most recent chats (pinned first). Click **Show N more sessions** to load the next five; the number counts down as you reveal more.
- **Unfiled** always sits at the bottom of the list and holds every chat without a folder.

Folders are personal to your account and apply to permanent sessions only.

---

## 3. Chatting with AI

### 3.1 Send a Message

Type your message in the input box at the bottom and press **Enter** (or click Send). The AI responds in real time — you'll see tokens appear as they're generated.

### 3.2 Streaming Responses

Responses stream live via Server-Sent Events (SSE). You'll see:
- **Tokens** appearing word by word as the AI generates them
- **Tool calls** — when the agent uses an activated tool, you'll see what it's doing
- **Step completion** — when a tool call finishes
- **Model name** — each assistant response shows which model generated it (e.g., "DeepSeek R1")

### 3.3 Stop Generation

Click the **Stop** button while the AI is responding to cancel generation. The partial response is saved.

---

## 4. Model Selection

Use the model selector in the top bar to choose which AI model to use. You can only select from models that:
- Your administrator has enabled for your tenant
- Are currently active

Models from various providers may be available, including cloud providers (OpenAI, Anthropic, DeepSeek) and **local models** running via Ollama. Local models appear in the selector with an `(ollama)` label.

Different models have different strengths — try a few to find what works best for your use case.

---

## 5. Templates, Prompts & Skills

### 5.1 Templates

Templates are curated by administrators. They define the AI's behavior — its system prompt, default model, and available tools. Select a template from the dropdown to apply its configuration to your session.

### 5.2 Prompts

Prompts are reusable message templates you create yourself. Save commonly used instructions or question formats as prompts, then insert them into any session.

**Create a prompt:**
1. Click the prompts menu
2. Click **New Prompt**
3. Give it a title and content
4. Save

Your prompts are private — only you can see and use them.

### 5.3 Skills

Skills are reusable execution profiles that bundle model, template, and tool defaults. Selecting a skill changes how the agent behaves — it might switch to a specialized persona or a multi-step workflow.

There are two types of skills:
- **Prompt Based** — A conversational agent with a specific system prompt (from a template), tools, and model. Best for domain-specific assistants like "Tax Advisor" or "Code Reviewer".
- **Workflow Based** — A multi-step orchestration that can coordinate multiple agents, branch on conditions, and wait for human approval. Best for business processes like invoice processing or multi-agent research.

**Create a personal skill:**
1. Click the skills menu (gear icon next to the skill selector)
2. Click **New Skill**
3. Choose the execution type:
   - **Prompt Based**: Select a Template (provides the system prompt), optionally pick a default model
   - **Workflow Based**: Enter the MAF Target Key that matches a registered workflow
4. Optionally add a description
5. Save

Tenant skills (created by admins) are available to everyone in your tenant. You can view and select them but cannot edit or delete them.

The skills list supports search and pagination — if you have many skills, use the search box to find specific ones quickly.

---

## 6. Tools

Tools let the AI interact with external systems — query databases, call APIs, generate documents, or perform actions. Your administrator controls which tools are available.

### 6.1 Available Tool Categories

| Category | Tools | What the AI can do |
|---|---|---|
| **Web** | Web Search, Fetch URL, Browser, RSS Feed, Wikipedia, RAG Search | Search the internet, read web pages, take screenshots, extract tables, search your uploaded documents. A browser tool with `mode: interactive` can also open a page, list its clickable elements and click / type / select them across the turns of one chat |
| **Financial** | Stock Data, Stock Screener, Market Overview, ETF Data, Currency Exchange, Portfolio, SEC Filings | Get stock quotes, screen stocks by custom criteria, analyze portfolios, check exchange rates, read SEC filings |
| **Enterprise** | ERPNext, SQL Query | Query your ERP system, create and manage documents. Connect your own ERPNext account via **Settings → Account Settings**. |
| **Utility** | Calculator, Code Interpreter, Datetime, Document Generation, Weather | Do math, run Python code, check dates/times, generate PDFs/Excel/CSV, check weather |
| **Communication** | Slack, Email | Send messages to Slack channels; **read, send, search, and manage emails** from your connected accounts |
| **Creative** | Image Generation | Generate images from text descriptions (DALL·E 3, Stable Diffusion) |
| **MCP** | (dynamically synced) | External tools connected by your administrator via MCP servers — GitHub, databases, file systems, or any MCP-compatible service |
| **A2A** | (dynamically synced) | Skills from remote AI agents connected via the A2A (Agent-to-Agent) Protocol — your agent can collaborate with other agents across different platforms |
| **Agents** | Subagent personas | Delegate a focused task to a sub-agent that works in its own context, so long research does not fill your conversation. Personas are created by your administrator. |
| **Productivity** | Calendar, Tasks | Check your calendar, schedule meetings, find free time slots; **create, update, and manage tasks and to-do lists** from your connected accounts |
| **DevOps** | GitHub | Search code, list issues/PRs, read files from GitHub/GitLab repos. Connect your own GitHub account via **Settings → Account Settings**. |

### 6.2 Activate Tools

1. Click the **Tools** button in the input area
2. Toggle on the tools you want the AI to use in this session
3. The AI will now be able to call these tools when relevant

You can only activate tools that your administrator has approved for your tenant.

**Choosing an account.** When an active Email, Calendar, Tasks or GitHub tool has more
than one connected account, an account dropdown appears under it. Pick the
account this chat may use; leaving it on *All connected accounts (default)*
keeps the current behaviour where the agent can use any connected account. The
choice applies to this session only and is remembered when you reopen it.

**Subagents.** A subagent appears as `delegate_to_<name>` when the AI decides to hand work off. With **Auto Tool Selection** on (the default), a subagent your administrator shared with you is offered automatically and is not dropped by the selection limit. With it off, activate the subagent here or mark it **Always-on**. If you cannot see a subagent, ask your administrator to make it Public or add you to its group. The delegated agent works in the same workspace you bound and with the same access you gave the session (unless your administrator restricted the persona): in a `read_only` or `ask` session it can only read and search and returns the edits for the assistant to apply after you approve each diff; in a `workspace` or `full` session it changes files **and** runs commands itself, recording every action in the workspace audit log.

A subagent can, in turn, hand part of its work to another subagent when your administrator allows a delegation tree deeper than one level. You do not configure this: the depth ceiling is an administrator setting, and a subagent never delegates to itself or to one already in the chain. In **Process Steps** a deeper delegation appears as a fold nested inside the subagent that started it, with a `depth N` badge on the header (a direct subagent has no badge; its own subagent shows `depth 1`).

If your administrator enabled history mode on a subagent persona, that subagent also sees your conversation up to the point where it was asked to take over — so you do not have to repeat context, and the assistant does not have to restate it in the delegated task. It still works with the same tools and the same workspace access the session has.

A subagent is **continuable**: the assistant can send it a follow-up message later in the same conversation (`send_to_subagent`), stop one running subagent without cancelling the chat (`interrupt_subagent`), and list the subagents this conversation has used (`list_subagents`). Each finished subagent answer ends with its `child_id` so the assistant can find it again; a stopped subagent keeps its transcript and can be continued afterwards. These tools only appear in a session that has at least one subagent available, and they cannot reach a subagent from another conversation.

A subagent may also run in parallel with its siblings (the assistant can ask several at once) and may be required to return a machine-readable answer instead of prose — your administrator configures that on the persona; you see the same subagent fold in **Process Steps**.

Some subagents run on another platform's agent instead of inside PH Agent Hub (your administrator configures that as the `a2a` child provider). The fold in **Process Steps** looks the same — its header says `via a2a` — but that agent brings its own tools, model and permissions, so it does not get your workspace access or your conversation history, and it cannot be told to return a fixed JSON shape. Its run is recorded in the audit log.

### 6.3 Always-On Tools

You can mark a tool as **always-on** — it will be automatically activated for every new session you create. In the tool selector, toggle the always-on switch next to a tool. Your preference is saved and applied to all future sessions.

### 6.4 Tool Activation on Skill Change

When you change the selected skill during a session, the active tools are automatically updated:
- Tools associated with the old skill are removed
- Tools associated with the new skill are added
- Tools you've marked as always-on are preserved

### 6.5 Working with A2A Remote Agents

A2A (Agent-to-Agent Protocol) **Remote Agent** tools let your AI assistant collaborate with other AI agents hosted on different platforms, rather than calling individual APIs or tools.

**How it works:**
- Your administrator connects to remote A2A-compatible agents via the admin panel
- Each remote agent's capabilities (skills) are automatically discovered and synced as tools
- You activate them like any other tool — toggle them on in the tool selector

**What to expect:**
- **Latency**: Remote agents take longer to respond than local tools — the AI needs to communicate with another agent across the network
- **Availability**: A remote agent may be temporarily unavailable if its server is down or the circuit breaker has tripped (the system will automatically retry and recover)
- **Visibility**: The AI will tell you when it's using a remote agent — the response will indicate which external agent was contacted
- **Failures**: If a remote agent fails, the AI will receive an error message and can try again or report the issue to you

This ensures the agent always has the right tools for the selected skill without manual reconfiguration.

### 6.4 Deactivate Tools

Toggle a tool off to prevent the AI from using it. The change takes effect immediately.

### 6.5 Tips for Using Tools

- **Be specific** — "Show me the stock price of AAPL for the last 30 days" works better than "What's happening with Apple?"
- **Activate only what you need** — too many active tools can slow down responses
- **Check tool results** — the AI shows you what each tool returned so you can verify accuracy
- **Financial tools are free** — stock data, market overview, and currency exchange require no API keys
- **Generated files** — PDFs, Excel files, images, and screenshots appear as download links in the chat
- **Personal accounts** — tools like Email, Calendar, Tasks, and GitHub can use your own connected accounts. Set them up in **Account Settings** (gear icon in the sidebar)

---

## 8. Account Settings

Account Settings lets you connect your personal email, calendar, task, and GitHub accounts so the AI agent can read, send, and manage them on your behalf.

### 8.1 Accessing Account Settings

Click the **gear icon** ⚙️ in the chat sidebar (next to Logout) to open Account Settings, or navigate directly to `/settings`.

### 8.2 Connecting an Email Account

The agent can connect to any email account that supports IMAP (Gmail, Outlook, Yahoo, Fastmail, etc.).

**Option A: Google OAuth (recommended)**
1. In Account Settings, click **Connect Account** under Email
2. Click **Google (Gmail)**
3. A Google consent popup opens — sign in and grant access
4. You're redirected back to Account Settings — the account appears with a green dot

**Option B: Microsoft OAuth (recommended)**
1. Click **Connect Account** → **Microsoft (Outlook)**
2. Sign in via the Microsoft consent popup

**Option C: Manual IMAP setup**
1. Click **Connect Account** → **Other Email (IMAP)**
2. Fill in:
   - **Account Label** — a name you'll recognize (e.g., "Work Email")
   - **Email Address**
   - **IMAP Server** and **Port** (typically `imap.gmail.com:993` for Gmail)
   - **SMTP Server** and **Port** (typically `smtp.gmail.com:587` for Gmail)
   - **Password** — use an **app password** if you have 2FA enabled (see your provider's security settings)
3. Click **Test Connection** to verify the credentials work
4. Click **Save Account**

### 8.3 Connecting Calendar and Tasks

If you've connected a Google or Microsoft account via OAuth, you can connect calendar and tasks using the same provider. Click **Connect Account** under Calendar or Tasks and choose the provider — the OAuth popup will request the necessary permissions automatically.

For Google, the same OAuth consent can grant access to Gmail, Google Calendar, and Google Tasks simultaneously.

### 8.4 Managing Connected Accounts

Each connected account shows:
- **Status dot** — 🟢 Active, 🟡 Expired (reconnect needed), 🔴 Error
- **Provider badge** — Gmail, Outlook, or IMAP
- **Default star** ⭐ — clicking sets this account as the default
- **Test button** 🔄 — tests the connection
- **Reconnect button** 🔗 — re-authorizes the existing account without deleting it
- **Remove button** 🗑️ — removes the account (agent can no longer access it)

**Reconnecting an account** repairs a connection that stopped working (an
expired or revoked token, or a changed app password) while keeping the same
account row. Google and Microsoft accounts reopen the OAuth consent popup;
IMAP, ERPNext, and GitHub accounts reopen their setup form with the saved
non-secret settings already filled in, so you only re-enter the password, API
secret, or token. The account keeps its label, default flag, and connected
email address — use **Remove** and **Connect Account** if you want to connect a
different account instead.

You can have **multiple accounts** for the same tool type (e.g., Work Gmail + Personal Gmail). When you have multiple accounts, use the `account_label` parameter to tell the agent which one to use.

### 8.5 What the Agent Can Do

Once connected, the agent can:
- **Read emails** — "What's in my inbox?"
- **Search emails** — "Find emails from Sarah about the budget"
- **Get full email body** — "Show me the full content of the first email"
- **Send emails** — "Send a reply saying I'll review it tomorrow"
- **Mark as read/unread** — "Mark that email as read"
- **Move to folders** — "Move it to my Work folder"
- **List folders** — "What folders do I have?"
- **Check calendar** — "What meetings do I have today?"
- **Create events** — "Schedule a 30-minute call with Bob tomorrow at 2 PM"
- **Manage tasks** — "Create a task to review the Q3 budget by Friday"

### 8.6 Troubleshooting

- **"Test connection failed"** — verify your IMAP/SMTP server addresses and port numbers. For Gmail/Outlook with 2FA, use an **app password** (not your regular password).

### 8.7 Connecting a GitHub Account

The agent can search code, list issues/PRs, read files, and — with a token that
can write — deliver branches, commits, tags, releases and pull requests to
GitHub repositories using your personal access token (PAT).

**Connecting with a Personal Access Token:**
1. In Account Settings, click **Connect Account** under GitHub
2. Click **Connect with Personal Access Token**
3. Fill in:
   - **Account Label** — a name you'll recognize (e.g., "Work GitHub" or "Personal Account")
   - **Personal Access Token** — a GitHub PAT that covers what you expect the agent to do; for delivery it needs push permission (see below)
   - **GitHub Username** — optional, for display purposes
4. Click **Save Account**

> **Where to get a token:** Go to [GitHub Settings → Developer settings → Personal access tokens → Tokens (classic)](https://github.com/settings/tokens) and generate a new token with at least the `repo` scope (for private repository access) and `user` scope (for rate limit identification).

> **Token permission for delivery:** reading and searching need only read
> access, but the delivery actions (branch, commit, tag, release, pull request)
> use a token with write permission. A classic PAT needs the `repo` scope for
> private repositories (`public_repo` covers public repositories only); a
> fine-grained PAT needs **Contents: write**, **Pull requests: write** and
> **Releases: write**, plus **Issues: write** if the agent should create,
> comment on or relabel issues. The agent can call `get_repo_access` to see
> exactly what your token allows — a missing push permission is reported
> honestly instead of failing halfway through a delivery.

### 8.8 What the Agent Can Do with GitHub

Once connected, the agent can:
- **Search code** — "Find the function `calculate_total` in the frontend repo"
- **List issues** — "Show me the open issues in kainotomo/ph-agent-hub"
- **Get file contents** — "Read the main configuration file from the backend"
- **List pull requests** — "What PRs are open in the API repository?"
- **Create issues** — "Create an issue about the login bug"
- **Create pull requests** — "Open a PR to fix the typo in README.md"
- **Comment on issues/PRs** — "Add a comment to issue #42 explaining the fix"
- **Create or update files** — "Update the configuration with the new API key and commit it"
- **Create branches and commits** — "Create a branch and commit these three files in one commit" (one hub call creates one commit, described below)
- **Create tags and releases** — "Tag the current main branch as v4.1.2 and create the release"
- **Merge pull requests** — "Merge PR #123 once the checks pass"
- **Add issue labels** — "Add the 'bug' and 'urgent' labels to issue #10"

If you have a tenant-level GitHub token configured by your administrator, you can still use those features — connecting your own account gives you access under your own identity and rate limit quota.

Before a GitHub delivery workflow (pushing a branch, opening or merging a pull
request, creating a tag or release) the agent calls `get_repo_access` once.
The report says whether the hub can deliver, which actions it can perform, the
token's source and scopes (never the token itself), the repository's
permissions and default branch, and whether the branch or tag already exists.
If the hub cannot deliver — no token, a read-only token, an archived
repository, unreachable GitHub, or a repository outside the allowed list — the
agent tells you once, plainly, which step it cannot complete and gives you the
exact fallback commands (`git push`, `gh pr create`, `gh pr merge`, `git tag` +
`git push`, `gh release create`) to run outside the agent. It then stops
probing instead of repeatedly trying `git push` or `gh` in the workspace.

The hub's `commit_files` creates one API-authored commit per call, attributed
to the token's GitHub identity rather than your local git author; local commit
SHAs, signatures and multi-commit history are not preserved. When exact local
history matters, use the fallback commands outside the agent.

- **"Token expired"** (OAuth only) — click the **Reconnect** button next to the account to re-authenticate.
- **"No accounts connected"** — the agent will tell you if no email/calendar/task accounts are found. Go to Account Settings to add one.

---

## Remote Workspaces

Remote workspaces let a chat target a directory on another machine over SSH.
The connection is created in **Account Settings → Remote workspaces**.

1. Click **Add workspace** and enter a name, host, port, SSH user and an
   absolute root directory.
2. Install your own SSH key: click **Generate a new key** and the hub creates
   an Ed25519 key immediately and shows the public half, or click **Import a
   key** to paste an existing OpenSSH/PEM private key and then **Install key**.
   Add the public key to `~/.ssh/authorized_keys` on the machine.
3. Click **Test**. The test checks the SSH handshake, host key, authentication
   and root directory. The first test reports the host-key fingerprint and asks
   you to trust it explicitly; the pin is stored only after you confirm. The
   same action also installs the small `phub-remote` helper the agent uses on
   the machine and keeps it up to date, so a fresh host needs no manual setup.
4. Start a chat and pick the **Workspace** selector in the chat toolbar (under
   **Chat Options** on small screens). A workspace badge appears in the chat
   header. Each chat can use exactly one workspace, and the choice is
   remembered across reloads. **Manage workspaces** in the selector opens the
   same Account Settings section.
5. Use **Disable** to remove access immediately. Live runs are cancelled and no
   new tool can be built until the connection is enabled again.

Each chat also chooses how much of the workspace it may change: **Ask every
change** (the default, one approval card per gated action), **Read-only**
(reads and read-only commands work; every write is refused), **Workspace
write** (writes only inside the optional folder you set relative to the
workspace root) or **Full access** (writes anywhere inside the workspace
root, after one confirmation naming the host and root). The chat's access
level never exceeds the **Maximum session access** the connection owner sets;
lowering that ceiling downgrades live chats on their next run.  The folder
field has a **Browse…** button that lists the remote directories, and a folder
that does not exist on the host is refused as soon as you pick it instead of
failing on the next run.

A shared workspace (created by an administrator with the **Share** switch) is
visible to everyone in the tenant, but **every user still installs their own
SSH key** — one user's key is never used for another user.

> **The workspace is fully usable.** The agent can run commands, read and edit
> files, search, and inspect git in the root, and the hub installs and updates
> the helper automatically. Destructive commands and reviewed file changes
> pause for your approval before anything runs (see below).

### Approving destructive commands

Some commands are destructive (deleting or moving files, `git push`,
`reset --hard`, `git clean`, package installs, network calls, permission
changes).  When the agent asks for one, the run pauses and an approval card
appears above the message box showing the workspace, the exact command and its
working directory.  The command has **not** run yet.

- **Approve** runs exactly that command once and the agent continues from its
  output.
- **Deny** stops it: nothing runs, the decision is audited, and you can ask
  the agent for a different approach.
- **Cancel run** cancels the waiting run; the cancellation is audited.
- Reloading the page keeps the pending request; reopening the chat shows the
  card again.  If you do not decide within 15 minutes the request expires.

Environment variables set by the model are listed by name only; their values
are hidden.  Very long commands are refused rather than approved blindly.
Autopilot, temporary chats and widget conversations cannot pause for an
approval: a destructive command there is refused instead of executed.

### Reviewing agent file edits

Every file change is compare-and-swap: the agent must read a file before it
overwrites, edits or deletes it, and a file that changed since that read is
refused (`stale_patch`) instead of being clobbered.  The agent then re-reads the
file and proposes the change again.

Your workspace's **review mode** decides what pauses for approval (set it when
you create or edit the workspace in Account Settings):

| Mode | What pauses |
|---|---|
| Destructive (default) | Overwrites, edits and deletes show a diff first; new files apply directly |
| Always | Every file change, including creating a file, shows a diff first |
| Off | Nothing pauses; compare-and-swap, diffs and audit still apply. Not available for shared workspaces |

The approval card ("File change approval required", or creation/deletion) shows
the machine, the path, the operation, and the unified diff with its added and
removed line counts; a very large preview is marked truncated — use `git diff`
for the whole change.  Only that preview is kept (encrypted) in the hub
database; the files themselves are never uploaded or stored by the hub.

- **Apply change** writes exactly that content once and the agent continues.
- **Reject change** writes nothing, and you can ask for a different approach.
- **Cancel run** cancels the waiting run; the cancellation is audited.
- The request expires after 15 minutes if you do not decide.

Binary files and files that are too large to review are refused rather than
applied blindly.  For multi-file work, git remains the recommended way to
review and undo changes: the hub does not create commits, branches or
worktrees.

### Helper updates

`phub-remote` is a small static binary that the hub installs in the target
user's `~/.local/bin` over the verified SSH session and updates when the hub's
own build changes.  Account Settings shows the installed **Helper** version and
date, plus the last error if an install failed; a failed install never breaks
the chat, it only leaves that workspace without tools until it is fixed.  Your
administrator can turn automatic installation off
(`WORKSPACE_HELPER_AUTO_INSTALL=false`), in which case the helper must be
installed on the machine manually.

### Which operation uses which tool

A workspace is confined on purpose: an `exec` or `run_start` command cannot
reach the network (Landlock denies outbound connections by default) and cannot
read `~/.ssh`, `~/.config/gh`, `~/.aws` or a similar credential store. Tools
such as `gh`, `git push` or `npm publish` therefore fail — sometimes with a
bare `Permission denied` on a credential path, sometimes with a connection
error — and that is the confinement working, not a file-permission problem or
a GitHub outage. Use the hub tools below for GitHub delivery instead of an
authenticated shell, and the failure disappears.

| To do this | Use |
|---|---|
| Close, reopen, retitle or relabel an issue | `update_issue` |
| Read one issue | `get_issue` |
| Read a pull request, check whether it can merge | `get_pull_request` |
| See the recent commits on a branch | `list_commits` |
| Check whether CI passed on a branch | `list_workflow_runs` |
| Comment on an issue or pull request | `comment_on_issue` |
| Open an issue or a pull request | `create_issue`, `create_pull_request` |
| Merge a pull request | `merge_pull_request` |
| Add, remove or replace labels on an issue | `add_issue_labels` — additive by default; `replace: true` for the whole list, `remove: [...]` to delete named labels |
| Search code, read a file in the repository | `search_code`, `get_file_content` |
| List open issues or pull requests | `list_issues`, `list_pull_requests` — an empty page includes a note that it is only the API answer for that filter at that moment |
| Check what the hub can deliver, and get fallback commands | `get_repo_access` (call once before a delivery workflow) |
| Create a branch on GitHub | `create_branch` — an existing branch returns `created: false` |
| Commit several files or delete files on a branch | `commit_files` — one API-authored commit with writes, deletes, in-place `edits` (patch an existing file without re-sending it), `expected_head_sha`, and optional author/committer |
| Delete a branch after its pull request is merged | `delete_branch` — idempotent, refuses the default branch, honours an `expected_sha` pin |
| Wait for CI to finish after a merge or release | `wait_for_workflow_run` (at most 60 s per call; `in_progress` means call again) |
| Create a tag | `create_tag` — lightweight or annotated; an existing tag returns `created: false` |
| Create a release | `create_release` — needs an existing tag unless `target` is supplied |
| Edit the workspace itself (source, tests, docs) | the workspace tools: `exec`, `read_file`, `write_file`, `edit_file`, `delete_file`, `search`, `git_status`, `git_diff`, `run_start`/`run_output` |
| Prepare local changes (commit / branch) | `git` through `exec` — local commits and branches work, but the shell has no network or credentials |
| Deliver a branch, PR, tag or release to GitHub | `get_repo_access` first; when `can_deliver`, use `create_branch`, `commit_files`, `create_pull_request`, `merge_pull_request`, `create_tag`, `create_release` |
| Keep your exact local commit history, signatures or authorship | run the returned `fallback_commands` outside the agent; `commit_files` creates one commit attributed to the token's GitHub identity and cannot preserve local SHAs |
| Push a branch, publish a package, run a cloud CLI | **not supported** inside a confined workspace (no network, no credentials); use the hub tools for GitHub delivery or run the fallback commands outside the agent |

If a command still fails because of a path the workspace cannot read, its
result now ends with a single line saying so — `note: path is outside the
workspace root (Landlock confinement, not file permissions); credentials must
be supplied by the hub` — instead of leaving you to guess. On a failed command
the note is the only addition; the exit code and output are unchanged. If it
fails because the network is denied, the result instead ends with `note:
network access is denied in this workspace (Landlock confinement), so commands
cannot reach a remote; repository delivery must use the hub tools or run
outside the agent`. At most one note is added, and only to a failed command.

If you would rather the agent's own shell had your SSH user's
permissions, turn on **Let the agent's shell use my SSH permissions** in
Account Settings next to your key (see
[workspace-credentials.md](workspace-credentials.md) §4A). It is off by
default; when it is on and the chat is at **Full access**, the agent
shell can reach the network and read `~/.ssh` and `~/.config/gh`, so
`git push`, `git push origin --delete`, tags and `gh` work there too. A
**Trusted shell** tag on the connection card shows when it is on, and
each launch in trusted mode is written to the audit log.

A confined result that returns `fallback_commands` also shows a **Run in
terminal** button per command: clicking it focuses this chat's Terminal
tab and types the command into that shell for you. It never opens a
terminal on its own.

The decision behind this split, and what is planned next (per-command
credentials injected by the hub), is recorded in
[workspace-credentials.md](workspace-credentials.md).

See [remote-workspaces.md](remote-workspaces.md) for the full design and the
named test errors.

## Workspace Right Rail

When a chat is bound to a remote workspace, a right rail appears beside the
conversation. In a new chat, selecting a workspace creates that chat and opens
the rail immediately — you do not have to send a first message first. It is
hidden for chats with no workspace and never appears for demo, widget or
embedded chats. The collapsed rail is a thin icon strip; expanding it opens the
tabbed panel. Both offer the same user-openable tabs — Files and Terminal — and
the panel's start page lists them too; Preview is not a strip icon or an empty
tab, it opens from a file (a Files row or a file link in the chat). The panel's
header names the workspace connection and the workspace root it shows, and the
layout (collapsed state, width, open tabs and active tab) is remembered per
chat.
Collapse it with the header button or Escape while focus is in the panel;
drag its left edge to resize.

The panel still opens when the host is reachable but something is wrong, and
shows a single line naming the problem instead of an empty tree:

- a disabled connection reads **This workspace connection is disabled.**
  (`connection_disabled`);
- a deleted connection reads `connection_not_found`, and a connection whose
  details could not be fetched reads `workspace_unavailable`;
- an outdated helper reads **The remote workspace helper is outdated — re-test
  the connection in settings.** (`helper_outdated`);
- an unreachable host names `timeout`, `dns_lookup_failed`,
  `connection_refused`, `handshake_failed` or `ssh_error`;
- SSH authentication failures name `auth_failed`, `credential_missing`,
  `key_passphrase_required`, `invalid_private_key` or `invalid_passphrase`;
- an untrusted host key names `host_key_unpinned` or `host_key_mismatch`;
- an unreadable workspace root names `root_not_found`,
  `root_permission_denied` or `root_unavailable`.

Use the **Check** button in the panel header to re-test the connection and
clear a fixed state. The tabs themselves keep working on their own terms —
the Files tab also draws a named failure line under a directory it could not
list.

### Which tab for what

| Tab | What it does |
|---|---|
| **Files** | A lazy tree rooted at the session's workspace path. Each directory is listed only when you expand it. The eye toggle shows or hides dotfiles; **Reload** refreshes the visible tree. A failed listing, an empty directory and a listing cut off at the server cap are each drawn as one line under the directory (for example `not_found`, `outside_workspace`, `permission_denied`, or a connection error above), never a silent gap. There is no watching or polling. The **Reference in the message** action on a row (or the `R` key on a focused row) puts that path in your message box. |
| **Search** | Click the magnifier in the Files header to search. A query without `/` matches entry names; a query containing `/` matches workspace-relative paths, case-insensitively. **Search settings** opens the exclusion list — by default `.git`, `.hg`, `.svn`, `.next`, `.pnpm-store`, `.turbo`, `.yarn`, `build`, `coverage`, `dist`, `node_modules` and common OS metadata entries — where you can add a name or workspace-relative path, disable or remove a rule, or restore the defaults. A rule with wildcard characters is refused (`invalid_exclude_rule`). **Respect ignore files (.gitignore, etc.)** and the hidden-entries toggle limit what is searched. The result count is shown; 500 matches, the entry/time budget or unreadable directories can make the result truncated or incomplete, and the panel says which. Search rules affect search only, not the file tree. |
| **Preview** | A read-only view of code, Markdown (GFM and YAML frontmatter), plain text, images and PDF. Text is paged: scroll or use **Load more** until the end. Known binaries with no renderer show **Unsupported preview** without being read; files over the server limit show the `too_large` outcome. Opening a file from a chat deep link reveals the linked line. Wrap, zoom and copy controls are available where they apply. |
| **Terminal** | A real interactive shell in a tab. One shell per tab and up to 8 live terminals per chat session (32 per user); opening another over the cap reports `terminal_limit`. The terminal is a **plain SSH PTY opened with your own SSH key** and has the **SSH user's full permissions** — no helper, no Landlock confinement and no network denial — so `git push`, package installs and anything that user could do in their own SSH client work. See [workspace-terminal.md](workspace-terminal.md) for the decision record. The session's workspace path is only the starting directory: `cd` in the terminal does not move the agent's working directory, and the agent's working directory does not move the terminal. Closing a tab ends the shell process on the host. Reloading the page reattaches to the saved terminal and replays its screen; if it was reclaimed or is gone, the tab shows **New terminal** instead of allocating automatically. There is no confinement badge. The terminal always fits the visible tab: output scrolls inside the terminal instead of pushing the prompt below the panel, and resizing the rail or the window re-fits the screen. The agent's own shell stays confined as described in [workspace-credentials.md](workspace-credentials.md). |

### Referencing a file or folder in your message

In a chat bound to a workspace you can point the agent at a file or folder
without leaving the message box:

- type `@` in the message box and pick from the workspace tree — start typing
  to search by name or by path, `↑`/`↓` move, `Enter`/`Tab` or a click insert,
  `Esc` closes the list;
- or use the **Reference in the message** action on a Files row (search
  results too), or press `R` on the focused row.

What is inserted is the path the Files tab shows, in single backticks —
`` `src/api/chat.py` `` for a file, `` `src/api/` `` for a folder. Chips above
the message box list the references the draft contains; closing a chip removes
the path from the text.

A reference is a **pointer, not an attachment**: nothing is uploaded and no
file is read on your behalf. The path travels as ordinary message text, so it
survives editing, retrying, exporting and switching models unchanged — and the
agent still opens the file with its own workspace tools, under the session's
access level and review rules. A model with no tool calling gets nothing useful
from the path, and the file may have changed since you cited it.

The `@` picker (and the row action) exist exactly where the rail does, so they
never appear for a chat with no workspace, a demo, widget or embedded chat.

### What is not there yet

- Split panes or floating panes in the rail — one pane, tabs only.
- Editing or creating files from the rail — preview is read-only.
- File watching or live auto-refresh — use **Reload**.
- Excel/Office preview or a native "open in app" action — preview stops at
  code, Markdown, text, image and PDF.
- A browser (HTTP iframe) tab.
- A subagent conversation as a tab.
- Landlock confinement, an admin switch or any confinement badge for the
  terminal.
- Referencing an uploaded file (the paperclip attachment stays the only way)
  or dragging a file from the rail into the message box — the path is text.
- Inlining a referenced file's contents, or a clickable mention in the
  transcript — the agent reads the file with its own workspace tools.

## 9. File Uploads

You can attach files to your chat sessions for the AI to reference.

### 7.1 Upload a File

1. Click the **Upload** (paperclip) button in the input area
2. Select a file from your computer
3. The file is uploaded and attached to the current session

**Supported file types**: Plain text, CSV, Markdown, PDF, JSON, PNG, JPEG, GIF, WebP.
**Maximum file size**: 100 MB.

### 7.2 File Limitations

- Uploaded files are stored securely and scoped to your session

### 7.3 Delete an Upload

Hover over an uploaded file in the session and click the delete icon. The file is removed from storage.

---

## 8. Export & Import

You can export conversations from your session list and import them back later. This is useful for backup, migration between instances, or sharing conversation templates.

### 8.1 Export a Conversation

1. In the session sidebar, hover over the session you want to export
2. Click the **Download** (↓) icon in the session actions row
3. Choose a format:
   - **JSON** — Full structured export including model metadata, token counts, and content blocks. Supports future re-import.
   - **Plain Text** — Human-readable transcript with timestamps and model attribution.

The file will download automatically. The filename is derived from the session title; non-ASCII titles (for example Greek) are preserved using RFC 5987 encoding, with an ASCII fallback. If the export fails, an error notification explains why instead of silently doing nothing.

**Exported JSON format** (version 1):
```json
{
  "version": 1,
  "app_version": "3.18.0",
  "commit": "abc1234",
  "exported_at": "2026-06-12T16:14:13+00:00",
  "application": "ph-agent-hub",
  "session": {
    "title": "Conversation title",
    "created_at": "...",
    "updated_at": "..."
  },
  "messages": [
    {
      "sender": "user",
      "content": [{"type": "text", "text": "Hello"}],
      "model_name": null,
      "model_provider": null,
      "created_at": "..."
    }
  ]
}
```

`version` is the export schema (still 1). `app_version` and `commit` name the
build that produced the export, which is what support needs to triage it;
older exports without those fields still import normally.

Each assistant message's `content` array ends with a `metrics` part recording
that turn's telemetry. Since 3.15.3 it also records **what the model was given**
for the turn: `user_message_chars`, `user_message_sha256`, `user_message_head`
and `user_message_tail` (the first and last 200 characters of the exact string
handed to the model), plus `history_messages` (how many earlier messages were
replayed) and `contextualized` (whether history was replayed at all). If
`context_compacted` is `true`, the model's in-run context was reduced during the
turn, so later rounds may have seen less than the transcript shows. These fields
are additive: exports from older versions, which lack them, still import.
If a turn's model stream failed, `stream_error` records its type, message and
error code, so the export explains the interruption without the server log.

### 8.2 Import a Conversation

1. In the sidebar header, click the **Import** (↑) button
2. Select a `.json` file (must be a valid export file from this application)
3. A new session is created with all imported messages
4. You're automatically navigated to the new session

**Limitations:**
- Only `.json` files from this application's export are accepted
- Only version 1 of the export format is supported
- Uploaded model references (e.g. which model generated a response) are preserved as metadata but not linked to your current model configurations
- Attached file contents are not included in the export

---

## 9. Memory

Memory lets the AI remember information across sessions. Think of it as a persistent notepad the AI can reference.

### 7.0 Chat with Your Documents (RAG)

Upload a PDF, Word document, Excel file, or text file and ask questions about it. The AI automatically indexes your document and uses its content to answer your questions.

**How it works:**
1. Upload a document using the paperclip icon or drag-and-drop into the chat
2. The system automatically extracts the text, chunks it, and creates a searchable index
3. Ask questions related to the document — the AI searches the relevant chunks and answers based on the content
4. Each uploaded file in the session is included in the search scope

**Supported formats:**
- PDF (`.pdf`)
- Word (`.doc`, `.docx`)
- Excel (`.xls`, `.xlsx`)
- PowerPoint (`.ppt`, `.pptx`)
- Text (`.txt`), Markdown (`.md`), CSV (`.csv`)
- JSON (`.json`)

**Tips:**
- For best results, upload files before asking questions about them
- The AI works with the text content of your files (images and charts within documents are not processed)
- Documents are not shared across tenants — your documents are private to your organization
- Deleting a file upload also removes its indexed chunks

---

### 8.0 Cross-Session Memory Retrieval

When enabled on a session, the AI can automatically search across all your stored memories from past conversations. This means:
- If you told the AI about a project in a previous session, it can recall that information in a new session
- The AI uses semantic search to find the most relevant memories
- You control which sessions have this feature — enable it per-session in the session settings

This is particularly useful for:
- Continuing long-running projects across multiple sessions
- Personal assistants that remember your preferences
- Research where context builds over time

### 8.1 View Memory

Click the **Memory** button to see all stored memory entries.

### 8.2 Add Memory

1. Click **Add Memory**
2. Enter the information you want the AI to remember
3. Save

### 8.3 Edit Memory

Click any memory entry to edit its key or value inline. Changes take effect immediately.

### 8.4 Delete Memory

Click the delete icon on any memory entry to remove it. The AI will no longer reference it.

Memory is private to you — no other user can see your memory entries.

### 8.5 Export Memory

Click **Export** in the Memory drawer to download every entry as a JSON file
(`memory-export.json`). The export contains the full, untruncated value of each
entry, so it is also the way to read back a value that the AI's prompt only saw
a shortened version of.

### 8.6 Clear All Memory

Click **Clear all** and confirm to delete every memory entry you own. This cannot
be undone — export first if you want a backup.

### 8.7 Duplicate Keys and Merging

If several entries have keys that differ only in punctuation or casing
(for example `user_preference` and `user-preference`), the drawer shows a
**possible duplicate memory keys** warning. Click **Review duplicates** to see the
groups, then **Merge** on a group to combine it: the oldest entry is kept as the
target and the other values are appended to it, and the now-redundant entries are
removed.

### 8.8 How Memory Reaches the Model

Only global entries (those labelled **Global**) are injected into the AI's
system prompt. When you have more entries than the prompt budget allows, the
entries most relevant to your current message are injected first (rather than
simply the newest ones), and the prompt tells the AI how many entries were left
out so it can call `list_memory` when it needs them. Long values are shortened
inside the prompt; the full value is always available through the tool and
through **Export**.

---

## 9. Message Actions

### 9.1 Edit a Message

1. Hover over your message
2. Click the **Edit** (pencil) icon
3. Modify the text and save

The original user message and its assistant response are replaced. The conversation stays linear — your edit becomes the new history.

### 9.2 Regenerate a Response

Click the **Regenerate** icon on an assistant message to get a new response to the same prompt. The old response is replaced with a fresh one — the conversation stays linear.

### 9.3 Delete a Message

Click the **Delete** (trash) icon on any message to permanently remove it from the conversation. Both the message and any attached file uploads are deleted.

### 9.4 Message Feedback

Click **thumbs up** or **thumbs down** on any assistant message to provide feedback. This helps administrators understand model performance.

### 9.5 Delete a Session

Click the **Delete** icon on a session in the sidebar. A confirmation dialog will ask you to confirm — this prevents accidental deletion of entire conversations. Once confirmed, the session and all its messages are permanently removed.

---

## 10. Auto-Tagging & Follow-Up Questions

### 10.1 Auto-Tagging

After each agent response, the session is automatically labeled with 3–5 topic tags (e.g., "programming", "data analysis", "erpnext"). These tags appear in the session sidebar and help you find conversations later. Tags are displayed as colored badges below the session title.

### 10.2 Follow-Up Questions

After each response, three suggested follow-up questions appear below the assistant message. Click any question to ask it instantly. This feature is enabled per-model by your administrator — not all models generate follow-up questions.

---

## 11. Thinking Mode

> Available for DeepSeek models only.

When enabled, you'll see the model's internal reasoning process before the final answer. The reasoning appears in an expandable panel labeled **Reasoning**. This is useful for understanding *how* the model arrived at its answer, especially for complex or multi-step problems.

In your session settings you can select a **reasoning effort** level, which controls how deeply the model thinks:

- **None** — disables thinking mode.
- **Low** — fastest responses, lighter reasoning.
- **High** — balanced reasoning (the default).
- **Max** — deepest reasoning for complex agent requests.
- **Default** — uses the model's configured default.

Your administrator controls whether a model supports thinking mode, and may set a baseline default effort.

> Note: while thinking mode is enabled, the temperature setting has no effect — DeepSeek ignores it (and the temperature slider is disabled in the chat settings accordingly).

---

## 12. Background Tasks

Background tasks let you run long agent operations without keeping the chat page open. When you start a task in background mode, you can navigate away and come back later.

### 12.1 Starting a Background Task

1. Configure your session with the desired model, tools, and skill
2. Set the composer mode to **Goal** and click the **BG** button beside it
3. Send your message
4. The task starts and runs independently of your current view

### 12.2 Monitoring Progress

- A status indicator in the sidebar shows running background tasks
- You can click on a running task to view its progress and intermediate results
- When the task completes, you receive a notification

### 12.3 Cancelling a Task

Click **Cancel** on any running background task. The agent stops at the next safe boundary.

### 12.4 Limits

- Your administrator controls the maximum number of concurrent background tasks per user
- Each task has a maximum runtime limit (configurable by admin, default 1 hour)
- Tasks running longer than the limit are automatically cancelled

---

## 13. Composer Modes: Chat, Plan and Goal

The composer has a three-way mode control in the input area that decides what the next message
does.  On a desktop it sits beside the message field; on a phone the input area is two lines —
the mode control and the attach button above, the message field with the send button below —
so the message keeps the full width.  The three modes are mutually exclusive.

| Mode | What a message does |
| --- | --- |
| **Chat** | A normal answer — the agent replies and stops. |
| **Plan** | A read-only answer: an implementation plan, with the write-capable tools removed for that one run. |
| **Goal** | Autonomous multi-turn execution toward an objective (the former **Autopilot** mode). |

The mode control is not shown for temporary chats, embedded chats or the widget.

### 13.1 Plan Mode (read-only)

Plan mode answers with a plan instead of doing the work.  It is **request-scoped**: it applies to
the message you are sending and is never stored on the session, so the next message is back in
whatever mode you choose.

What changes for a plan-mode message:

- **The write-capable tools are removed from the tool set** — `create_*`, `update_*`, `delete_*`,
  `save_*`, `send_*`, `upload_*`, `write_*` and the other write prefixes, including
  `save_memory` / `delete_memory`.  Read tools stay available, so the plan is based on what
  actually exists: `list_memory` survives, and the scheduling pair is withheld outright because
  `confirm_schedule` would create a real scheduled task.
- **In a session bound to a remote workspace**, the workspace tool container is pruned to its read
  helpers only (`read_file`, `search`, `git_status`, `git_diff`, `run_output`): no `exec`,
  `run_start`, `write_file`, `edit_file` or `delete_file`.
- **A `## Plan Mode` block** is added to the system prompt, asking for the plan in a fixed shape —
  Goal, Current state, Steps, Risks and open questions, Verification — and telling the agent not
  to perform the work.

Plan mode cannot be combined with Goal mode or a background task; such a request is rejected.
A goal-based skill is not switched to autonomous execution by a plan message.

### 13.2 Plan → Goal handoff

When a plan answer finishes, a bar appears above the composer:

> Plan ready — hand it to Goal mode to execute it autonomously

**Use as goal** puts the plan text into the composer and switches the mode to **Goal**; the plan
stays editable, so you can trim it before sending.  Dismiss the bar with ✕ to ignore it.

### 13.3 Goal Mode (autonomous execution)

Goal mode enables autonomous multi-turn execution — the agent continues working without requiring
a new prompt after each response.

Select **Goal** in the mode control and send your objective; the agent works through it step by
step.  A **BG** button appears beside the mode control while Goal is selected — it runs the task in
the background so it continues after you close the browser, and notifies you when it finishes.

**How it works**

- The agent loops autonomously: picks the next action, executes it, evaluates the result, and decides what to do next
- Progress is streamed to the chat window in real time
- You can see the agent's intermediate results and tool calls

**Controls**

- **Pause** — suspends the loop; the agent stops after its current action, and you can send a steering instruction before resuming
- **Resume** — continues execution from where it paused
- **Stop** — terminates the run permanently

**Safeguards**

- **Max turns**: the run stops after a configurable number of turns (default 20) to prevent runaway execution
- **Max tokens**: an optional cumulative token limit (input + output) — when reached, the run stops
- You can always intervene manually by sending a new message to redirect the agent

---

## 14. Auto Tool Selection

Instead of manually activating tools per session, the agent can automatically select relevant tools from your available pool based on your request.

### 14.1 How It Works

1. When you send a message, the platform scores your available tools against it
2. It shortlists the most relevant tools (up to a configurable limit, default 8)
3. The shortlisted tools are invoked automatically during the conversation

The limit is a cap on the relevance ranking, not a hard ceiling on the pool: tools you marked **Always-on** and subagent personas your administrator shared with you are always retained.

### 14.2 Manual vs Auto Selection

- **Manual**: You explicitly activate tools in session settings — only those tools are available
- **Auto**: The platform picks tools from the accessible pool — you don't need to manage tool activation
- **Mixed**: Auto-selection works alongside manual tool activation; both are supported simultaneously
- **Subagents**: an enabled, Public-or-group-assigned subagent is kept outside the Top-K cut automatically, so it is offered even when the message does not mention delegation. A private, ungrouped persona is not auto-selected; activate only tools your administrator shared with you.

Auto selection is enabled by default. Your administrator can disable it per tenant.

---

## 15. Goal-Based Skills

Goal-based skills let you define an **objective** instead of a detailed prompt. The agent plans its own execution to achieve the goal.

### 15.1 Creating a Goal-Based Skill

1. Go to **Skills** in the chat sidebar
2. Click **Create Skill**
3. Select execution type: **Goal Based**
4. Enter your goal (e.g., "Analyze Q3 financial reports and generate a summary")
5. Select the model and tools the agent can use
6. Click **Save**

### 15.2 Using a Goal-Based Skill

- Select the skill when creating or editing a session
- The agent autonomously breaks down your goal into steps and executes them
- You can monitor progress in the chat window

Goal-based skills work well for complex, multi-step tasks where you want to specify *what* to do, not *how* to do it.

---

## 16. Notifications

Notifications alert you to important events like background task completion and scheduled task execution.

### 16.1 Viewing Notifications

- Click the **bell icon** 🔔 in the chat header to open the notification panel
- Unread notifications show a badge with the count
- Click any notification to view details or navigate to the related session
- **Notification settings** at the bottom of the panel opens `/settings`, where browser notifications are enabled or disabled

### 16.2 Marking Notifications

- Click a notification to mark it as read
- Click **Mark all as read** to clear the badge
- Click **Clear read** to permanently delete notifications you have already read (a confirmation is required); unread notifications are kept

### 16.3 Notification Types

| Type | Trigger |
|---|---|
| Background task completed | Your background task finishes execution |
| Background task failed | Your background task encounters an error |
| Scheduled task executed | A scheduled task you created has run |
| Chat response completed | A chat run finishes while no browser was watching it |
| Chat run failed | A chat run ends with an error |

### 16.4 Browser Notifications

The app can also notify you **outside** the app while it is open in a browser tab:

1. Open **Settings** (`/settings`) and find the **Notifications** card
2. Turn on **Notify me when a response finishes**
3. Allow the browser permission prompt

Settings are saved to your account, so they follow you to other devices — but each browser still needs its own permission. The card shows whether this device is enabled and offers a **Send test notification** button.

| Event | Notification |
|---|---|
| Response completed | A run finishes while you are not reading that session — another tab, another app, or another session |
| Run failed | A run ends with an error |

What does **not** notify:

- A run in the session you are currently reading, with the app visible and focused (the answer is already on screen)
- Nothing when the browser tab is fully closed — this is not a push service. Failures and long unattended runs still appear in the bell when you open the app again; and whenever a browser notification is shown, the same event is also stored in the bell so you can review or clear it later
- The embedded widget and the demo page

When notifications are denied or unsupported, the tab title still shows an unread count (for example `(2) PH Agent Hub`), and the sidebar dot still marks finished sessions.

---

## 17. Tips & Best Practices

- **Use descriptive session titles** — it makes searching and organizing much easier
- **Pin important sessions** — they stay at the top of your list
- **Use memory for cross-session context** — the AI will remember preferences and facts
- **Mark frequently-used tools as always-on** — they'll be active in every new session automatically
- **Try different models** — some are better at coding, others at writing or analysis
- **Experiment with skills** — skills can dramatically change the AI's capabilities
- **Activate tools only when needed** — unnecessary tools can slow down responses
- **Use prompts for repeated workflows** — save time by reusing common instructions
- **Branch instead of deleting** — editing creates branches, preserving your history
- **Use temporary sessions for quick, disposable chats** — they leave no trace

---

## 13. Troubleshooting

### The AI isn't responding

- Check your internet connection
- Wait a moment — some models take longer to process
- Click **Stop** and try again

### I can't see certain models

Only models enabled by your administrator for your tenant appear in the selector. Contact your admin if you need access to a specific model.

### My file won't upload

- Check the file type is supported (see §7.1)
- Check the file is under 20 MB
- Check your session is active (temporary sessions expire after inactivity)

### I see an error message

Error messages appear inline in the chat. They usually include details about what went wrong. If errors persist, contact your administrator.
