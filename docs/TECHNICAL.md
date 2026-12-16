# Watchtower: technical document

Status as of 17 December 2026. Audience: the build team. For setup steps see [SETUP.md](SETUP.md); for what the
product does see [PRODUCT.md](PRODUCT.md).

## 1. Architecture in one picture

```
 Browser (app screens)        Claude desktop app / terminal          claude.ai (web, later)
        |                         |  local bridge                          |  OAuth sign-in
        v                         v  (python -m runner mcp)               v
 +----------------------------- APP SERVER (one, on the VM; for now on a laptop on the office network) ---+
 |  FastAPI web screens  |  /mcp Claude endpoint  |  /oauth sign-in  |  /runner/v1 API  |  scheduler     |
 |  SQLite now (Postgres ready)  -  never calls Claude, Salesforce, Jira or Google                         |
 +--------------------------------------------------^------------------------------------------------------+
                                                    | outbound HTTPS only (poll every 3 s, heartbeat)
                                  +-----------------+------------------+
                                  |  RUNNER on each person's laptop    |
                                  |  Claude Agent SDK + our tools      |
                                  |  uses that person's own logins:    |
                                  |  Claude, sf CLI, claude.ai         |
                                  |  connectors (Gmail, Chat, Jira...) |
                                  +------------------------------------+
```

- **The app** keeps the data (users, tasks, runs, approvals, workflows, knowledge) and the screens. It never
  holds anyone's Claude, Salesforce, Google or Jira credentials and never calls those systems.
- **The runner** is a small program on each laptop. It asks the app for work, runs it with Claude using that
  person's own logins, sends every step back, and pauses for approvals. No ports are opened on the laptop.
- **Claude chat** (desktop app, terminal, later the web) can list, start and follow work through the app's
  `/mcp` endpoint. It cannot approve anything.

## 2. Components and packages

| Part | Technology | Why |
|---|---|---|
| Front end | Server-rendered HTML (Jinja2 templates) + a little plain JavaScript | Nothing to build or deploy separately |
| Back end | Python 3.12, **FastAPI** (web framework), **Uvicorn** (server) | Simple, typed, fast |
| Timers | **APScheduler** (every 10 s: mark stuck runs interrupted, wake workflow waits) | In-process, no extra server |
| Database | **SQLite** now (one file), **Postgres** ready (`DATABASE_URL`), via **SQLAlchemy** | Zero setup now, same code later |
| Data formats | **pydantic** (app <-> runner messages) | Validates every message |
| Laptop runner | Python, **httpx** (calls the app), **Claude Agent SDK** (runs Claude with our tools and hooks) | The SDK brings Claude Code, hooks and session resume |
| AI | Claude, through each person's own Claude login (subscription). Tool steps use Haiku; tasks pick a model (default Opus) | No API bill; per-task model choice |
| Google, Jira | The person's own **claude.ai connectors** (Gmail, Chat, Calendar, Drive, Sheets, Meetings, Jira) | No API keys or OAuth apps to manage |
| Salesforce | The person's own **sf CLI** login | Their own Salesforce permissions apply |
| Documents | **pypdf** (PDF), **python-docx** (Word), **fastembed** with BAAI/bge-small-en-v1.5 (search by meaning, runs locally) | Accurate search without sending documents anywhere |
| Claude connection | MCP over HTTP (written by hand in `app/chat_api.py`), OAuth 2.1 + PKCE for claude.ai (`app/oauth.py`) | Small, and we control sign-in |
| Laptop setup | Bash script served by the app + **uv** (installs Python 3.12 in the home folder) + macOS launchd | One command, no admin password |
| Tests | **pytest** (130 tests) | Run in ~10 s, never call Claude |

**Cache: no Redis.** Caching that matters happens elsewhere:
- Claude prompt caching (Anthropic side, 1-hour TTL): a task's instructions and tool list are identical on every
  run and resume, so they are read from cache. A test guards this.
- Search vectors for repeated questions are kept in memory (LRU, 2000 entries); refreshing a document re-embeds
  only changed text.
- Answers are never reused between runs (account data changes; actions must not be replayed).
Redis would only help with several app servers; for 10 users it is an extra server with no gain.

## 3. Code layout

```
shared/   protocol.py (app <-> runner messages), permissions.py (levels and rules), catalog.py (every tool)
app/      the app server
  main.py          creates the app, routes, scheduler
  models.py        tables
  services.py      runs: pairing, claim, approvals, waits, leases, reports
  workflows.py     workflow checking and step engine
  chat_api.py      /mcp endpoint for Claude (tools, per-user tokens)
  oauth.py         claude.ai sign-in (register, authorize, token)
  install.py + install.sh   one-command laptop setup and runner download
  admin.py         users, accounts, tool access, runners (admin only) + `python -m app.admin`
  knowledge.py, embeddings.py   documents, chunks, hybrid search
  ui.py, ui_build.py, ui_workflows.py, templates/   screens
  seed.py          demo data
runner/   the laptop program
  __main__.py      pair / run / check / status / mode / mcp / desktop-config / mock-reply
  engine.py        permissions, approvals, waiting, notes, step log (provider-neutral)
  tools.py         our tools (sf CLI, platform) + a mock for every tool
  chat_bridge.py   local MCP bridge for the Claude desktop app and terminal
  desktop_config.py   adds/removes Watchtower in the Claude desktop app settings
  providers/       claude_agent.py (Agent SDK), claude_connectors.py, fake.py (tests)
tests/    130 tests
docs/     TECHNICAL.md, SETUP.md, PRODUCT.md
```

## 4. How a run works

1. A run is started (app screen, workflow step or Claude chat). It is `queued`.
2. The owner's runner claims it (a runner only ever gets its own user's runs) and runs the task with Claude.
   Every tool call and message is sent back as a step.
3. **Permissions** are enforced by an SDK hook on the laptop and checked again in the app:
   `off / read / draft / approval / auto`. A task can only be stricter than the user's level, which an admin
   sets. `auto` is allowed only for Chat to colleagues and Jira comments. Customer email and Salesforce changes
   always need approval. Unknown tools are denied. Claude has no shell, file or web access.
4. A tool that needs approval is stopped; the exact input is saved; the run is `waiting_approval` and the Claude
   process ends. After approval (the user may edit the input), Claude is resumed and may make **exactly** the
   approved call, **once**. If the runner dies during it, the action is marked **check manually**, never retried.
5. `wait_for_reply` saves the thread and deadline; the runner watches for a reply and resumes the run.
6. Each resume continues the same Claude session on the same laptop.
7. If a laptop stops heartbeating mid-run, the run becomes `interrupted` (the user can resume it).
8. Run statuses: queued, running, waiting_approval, waiting_reply, interrupted, done, failed, cancelled.

**Safety rules from the spec, where they live:** credentials never leave the laptop and are never logged
(runner config is `chmod 600`, tokens are stored hashed in the app); text from emails, chats and documents is
treated as data (system prompt + tool result framing); Claude only gets the fields a task needs (only the task's
inputs and chosen tools are sent).

## 5. Workflows

Steps run in order (`app/workflows.py`): **task** (inputs can use `{{input.x}}` and `{{steps.s1.output}}`;
tools can be narrowed for that step), **tool call** (one tool, fixed input, as a small Haiku run, so approvals
work the same), **condition** (equals, contains, greater than, is empty...; go to a step or end), **approval**
(pause until approve or reject) and **wait** (hours). The app moves the workflow forward; every task or tool
step is a normal run on the owner's laptop. A running workflow keeps a copy of its steps. A failed or cancelled
step ends it; loops stop after 60 steps. Placeholders are plain text substitution, never code.

## 6. Claude connection (chat)

- `POST /mcp`: MCP (JSON-RPC), one JSON reply per request. Tools: list_tasks, list_workflows, list_accounts,
  start_task, start_workflow, list_runs, get_run, get_workflow_run, list_waiting_approvals, add_note, cancel_run.
  **No approve tool**: approvals stay in the app; every answer ends with what is waiting and the links.
- **Desktop app and terminal:** pairing a laptop also issues a "laptop" Claude token (stored only in the
  runner's config file). Claude starts `python -m runner mcp`, a local bridge that forwards to `/mcp` with that
  token. The setup script registers it in Claude Code (`claude mcp add --scope user`) and in the desktop app's
  settings file (backup kept). Revoking the laptop revokes the token.
- **claude.ai on the web:** OAuth 2.1 with PKCE and dynamic client registration (`/.well-known/*`,
  `/oauth/register`, `/oauth/authorize` with a consent page, `/oauth/token`). Access tokens 1 hour, refresh
  tokens 30 days, rotated on every use. Needs the app on HTTPS and an org Owner to add the connector.
- Every token is tied to one user; turning a user off or disconnecting in Settings cuts it immediately.
  Requests from web pages (other Origins) are refused.

## 7. Users and admin

Up to **10 active users**. Admins add users, turn them off (signed out at once, laptop refused), reset
passwords, choose each person's accounts and tool levels, and revoke laptops. Admins do **not** see other
people's tasks, runs, skills or knowledge. First admin: `python -m app.admin create --email ... --name ...`.

## 8. Done

| Area | Done |
|---|---|
| App + runner | Pairing, polling, heartbeat, one run at a time, own runs only, offline label, interrupted runs, resume |
| Safety | Levels, approvals with edit, exactly-once execution, check manually, unknown tools denied, no shell |
| Tools | Salesforce via sf CLI; Gmail, Chat, Calendar, Drive, Sheets, Meetings, Jira via claude.ai connectors; mocks |
| Building blocks | Task editor with per-task tools, skills, knowledge (PDF/Word/links, meaning search, page citations) |
| Workflows | Task, tool, condition, approval, wait steps; per-step tools; earlier outputs in later steps |
| Admin | Users (10), accounts, tool access, turn off, reset password, revoke runners |
| Claude chat | /mcp endpoint, laptop bridge for desktop app and terminal, claude.ai OAuth sign-in |
| Laptop setup | One command from Settings: install, pair, background service, Claude config, checks; uninstall script |
| Usage | Model and tokens per run (no cost shown); prompt and search caching |
| Quality | 130 tests; live checks with real Claude (Calendar, Chat approval), Claude terminal over MCP |

## 9. Pending (in order)

1. **Test cases from real work**: teammates list day-to-day activities (template in PRODUCT.md); each becomes a
   task or workflow plus a test; measure success rate, approvals needed, time saved.
2. **Triggers**: schedules (every Monday 9:00) and events (an email or chat message arrives).
3. **Library**: share tasks, skills and workflows with the team (copy, not shared editing).
4. **Live wait-for-reply** on real Gmail and Chat threads (mocked today).
5. **Notifications** when something needs approval (a Chat message or desktop notification), so nobody has
   to keep checking the app.
6. **UI restyle** to match the mockup (no cost shown).
7. **Deploy on the VM** with HTTPS, Postgres and a backup; then ask the Claude org Owner to add the web connector.
8. Database migrations (Alembic) before the VM, so table changes keep data.
9. Windows/Linux laptop setup (macOS only today).

## 10. Operations notes

- Start the app: `.venv/bin/uvicorn --factory app.main:create_app --host 0.0.0.0 --port 8000`.
  Set `APP_PUBLIC_URL` on the VM (e.g. `https://watchtower.example`) so links and setup commands use it.
- Office network for now: teammates use `http://<host laptop IP>:8000` (it changes with the network; the
  command in Settings always shows the address you opened the app with). Plain HTTP on the office network
  only, until the VM has HTTPS.
- Table changes: no migrations yet. New tables are created automatically; changed columns need a rebuild
  (keep a backup) until Alembic is added.
- Tests: `.venv/bin/python -m pytest` (fast, no Claude). `tests/test_knowledge_accuracy.py` uses the real
  embedding model.
