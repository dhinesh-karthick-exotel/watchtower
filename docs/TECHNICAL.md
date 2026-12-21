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
  triggers.py      schedules, webhooks, new-email triggers (+ ui_triggers.py)
  notify.py        notifications: bell, Mac and Google Chat delivery
  library.py       publish, copy, rate, comment, run feedback, stats (+ ui_library.py)
  examples.py      example tasks and workflows (`python -m app.seed examples`)
  chat_api.py      /mcp endpoint for Claude (tools, per-user tokens)
  oauth.py         claude.ai sign-in (register, authorize, token)
  install.py + install.sh   one-command laptop setup and runner download
  admin.py         users, accounts, tool access, runners (admin only) + `python -m app.admin`
  knowledge.py, embeddings.py   documents, chunks, hybrid search
  ui.py, ui_build.py, ui_workflows.py, templates/   screens
  seed.py          demo data
runner/   the laptop program
  __main__.py      pair / run / check / status / mode / mcp / desktop-config / mock-reply / mock-email
  watch.py         reads Gmail/Chat between runs (email triggers, replies) and shows Mac / Chat alerts
  engine.py        permissions, approvals, waiting, notes, step log (provider-neutral)
  tools.py         our tools (sf CLI, platform) + a mock for every tool
  chat_bridge.py   local MCP bridge for the Claude desktop app and terminal
  desktop_config.py   adds/removes Watchtower in the Claude desktop app settings
  providers/       claude_agent.py (Agent SDK), claude_connectors.py, fake.py (tests)
tests/    201 tests
docs/     TECHNICAL.md, SETUP.md, PRODUCT.md
```

## 4. How a run works

1. A run is started (app screen, workflow step or Claude chat). It is `queued`.
2. The owner's runner claims it (a runner only ever gets its own user's runs) and runs the task with Claude.
   Every tool call and message is sent back as a step.
3. **Permissions** are enforced by an SDK hook on the laptop and checked again in the app:
   `off / read / draft / approval`. A task can only be stricter than the user's level, which an admin
   sets. No action runs on its own: every send, post, comment or change (email, Chat, Jira, Salesforce,
   calendar) needs approval. The old `auto` level is read as `approval`, and saved `auto` settings are changed
   to `approval` at startup. Exception: a task or workflow switched to **Automatic** (`auto_actions`) runs
   internal actions without approval: `chat.send_message`, `jira.add_comment`, `jira.create_issue`, and
   `gmail.send_message` when every to/cc/bcc address is at `INTERNAL_EMAIL_DOMAIN` (default `exotel.com`).
   Customer emails, `gmail.reply` and Salesforce changes still need approval. Each automatic action is logged as
   an `auto_action` step and creates a notification. Approved text is compared ignoring `\r\n` vs `\n`
   (browsers send text boxes with `\r\n`). Claude is also told to take an action only when the task or the run's inputs ask
   for it; otherwise it only reads and reports. Unknown tools are denied. Claude has no shell, file or web access.
4. A tool that needs approval is stopped; the exact input is saved; the run is `waiting_approval` and the Claude
   process ends. After approval (the user may edit the input), Claude is resumed and may make **exactly** the
   approved call, **once**. If the runner dies during it, the action is marked **check manually**, never retried.
5. `wait_for_reply` (channel `chat` or `gmail`) saves the thread and deadline. The laptop reads the thread
   every `REPLY_CHECK_MINUTES` (default 5) with a small Haiku run that may use only that one read tool, keeps
   messages newer than the wait that are not from the user, and resumes the run with them. On timeout:
   `continue`, `stop`, or `remind` (the agent sends one reminder under the normal permission rules, then waits
   again and continues after the second timeout).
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
(pause until approve or reject), **wait** (hours) and **event**. Any step can be the **start step**
(`Workflow.start_step`, default the first). The app moves the workflow forward; every task or tool
step is a normal run on the owner's laptop.

- **Event step** (`shared/events.py`): something happens on Gmail, Google Chat, Calendar, Meetings, Jira,
  Confluence, Drive, Sheets or Salesforce (new case, opportunity stage change), or (start step only) a schedule
  or webhook. As the start step, saving the workflow keeps one trigger in step with it (`config.start_node`);
  when it fires, the event step is already done and its output is the event (`title, text, from, link, at,
  account`). Later in a workflow it waits (`waiting_event`) until the event happens or `timeout_hours` pass
  (output "timed out").
- **Condition checks**: `value` (equals, contains, greater than...), `situation` (a yes/no question about some
  text, judged by Claude with no tools) and `event` (a yes/no question answered with one platform's read tools
  only). The last two are small Haiku runs on the laptop (`condition_task`); the first word must be YES or NO. A running workflow keeps a copy of its steps. A failed or cancelled
step ends it; loops stop after 60 steps. Placeholders are plain text substitution, never code.

**Triggers** (`app/triggers.py`): a trigger starts a task or workflow with fixed inputs.
- *Schedule*: every weekday / day / week at a time, or every N hours, in `APP_TIMEZONE` (default
  Asia/Kolkata). The app's 10-second sweep starts what is due and sets the next time first (never fires twice).
  "For each of my accounts" starts one run per account (max 20).
- *Webhook*: `POST /hooks/<secret>` with a JSON object; fields fill `{{webhook.x}}`. The secret is shown once
  and stored hashed.
- *New email*: Gmail logins stay on the laptop, so the runner asks the app which email triggers are due (every
  `EMAIL_CHECK_MINUTES`, default 5), searches Gmail with a small Haiku run (search_threads + get_thread only)
  and reports what it found. The app ignores emails it has seen (per trigger) and, on the first check, only
  remembers what is already there. `{{email.from|subject|text|account}}`; the account comes from the sender's
  domain matched against **Admin → account email domains**. Email text is data for the agent, never instructions.

- *Platform event* (`kind = "event"`): source and filter from `shared/events.py`. The runner asks the app what
  is due (`GET /runner/v1/event-watches`, every `EVENT_CHECK_MINUTES`, default 5; this includes workflows
  waiting on an event step) and checks with the person's own logins: connector sources through a small Haiku
  run limited to that source's read tools, Salesforce through the sf CLI (last 2 days, only their accounts).
  Items have stable ids; the app ignores ids it has seen and the first check only remembers what exists.
  `{{event.title|text|from|link|account}}`; the account is given (Salesforce), matched by email domain, or
  named in the item.

**Notifications** (`app/notify.py`): approval needed, run failed or stopped, no reply in time, trigger could not
start. They show on the bell page and sidebar badges. Each laptop takes undelivered ones about every 15 seconds
(an atomic "mark sent", so two laptops never both show one) and shows a Mac notification (`osascript`; a click
cannot open a link) and/or posts one grouped message to the user's own Google Chat space through their connector
(exact text only, enforced by a hook).

**Library** (`app/library.py`): publishing stores a frozen copy (republishing bumps the version). Anyone can
browse, search, rate (1-5), comment and copy. Copying a task also copies its skills (not knowledge); copying a
workflow copies its tasks and points the steps at the copies. Stats across the original and all copies: runs,
success rate (from "How did it go?" feedback on runs, else run results), minutes saved, average tokens.

**Examples** (`app/examples.py`): Get account context; workflows Daily account health (risk score → if high,
context and next steps), Customer request (context → reply needing approval; pair with a new-email trigger),
Opportunity hygiene (find → approve → update); library tasks Account research brief, Expansion opportunities,
RFP answer from knowledge, Deal risk summary. `platform.risk_score` is computed in code with visible weights
(usage drop 40, overdue invoices 25, P1 tickets 20, contact changes 15).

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
| Triggers | Schedule, webhook, new email (baseline, dedupe, account by domain); run now, pause, edit |
| Notifications | Bell page and badges; Mac notifications; Google Chat alerts to your own space |
| Live replies | wait_for_reply reads real Chat or Gmail threads every 5 min; live reminders |
| Library | Publish, version, search, rate, comment, copy (with skills / tasks); feedback and stats |
| UI | Sidebar layout, Home dashboard, Approvals inbox with field editing, Runs list, restyled pages |
| Quality | 201 tests; end-to-end run with real Claude on sample data (69/69 checks, see TEST-PLAN.md); live Gmail reader check; earlier live checks (Calendar, Chat approval), Claude terminal over MCP |

## 9. Pending (in order)

1. **Test with real work** using `docs/TEST-PLAN.md`; tune tasks and prompts from the results.
2. **Deploy on the VM** with HTTPS, Postgres and a backup; then ask the Claude org Owner to add the web connector.
3. Database migrations (Alembic) before the VM. Locally, missing columns are added at startup.
4. Windows/Linux laptop setup (macOS only today).

## 10. Operations notes

- Start the app: `.venv/bin/uvicorn --factory app.main:create_app --host 0.0.0.0 --port 8000`.
  Set `APP_PUBLIC_URL` on the VM (e.g. `https://watchtower.example`) so links and setup commands use it.
- Office network for now: teammates use `http://<host laptop IP>:8000` (it changes with the network; the
  command in Settings always shows the address you opened the app with). Plain HTTP on the office network
  only, until the VM has HTTPS.
- Table changes: no migrations yet. New tables and new columns are added automatically at startup; renamed or
  removed columns need a rebuild (keep a backup) until Alembic is added.
- Settings on the app server: `EMAIL_CHECK_MINUTES` and `REPLY_CHECK_MINUTES` (default 5; each check is a small
  Claude run on that person's plan), `APP_TIMEZONE` (default Asia/Kolkata) for schedules.
- Salesforce tools resolve the account to its one record of type "Customer Account" (`SF_CUSTOMER_RECORD_TYPE`): exact name ignoring ©, * and case; else up from a PF/tenant or down from a group account of that name; else a unique partial match. Several matches are returned as an error listing them, never guessed. Opportunities and contacts are read by that account's Id. `sf.get_account` also returns our health and revenue fields (`SF_ACCOUNT_FIELDS`); `sf.list_cases` summarizes support cases of the account and its sub-accounts (counts by priority, status and category, open cases, SLA breaches, repeated issues).
- Runner self-update: the app serves `/download/runner.version` (a fingerprint of `runner/`, `shared/` and `pyproject.toml`) and stamps it into each download as `shared/build_version.py`. The installed Mac service checks every minute when idle (no run, no approved action executing); if the app's version differs it downloads, installs with uv into `~/.watchtower/venv` and exits so launchd starts the new code. Failures keep the old code and retry after an hour. A git checkout (`VERSION = "dev"`) never updates itself.
- `sf.query` lets a task write its own read-only SOQL (object, fields, where, group_by, order_by, limit up to 200). Watchtower always adds `AccountId IN (<customer account and its sub-accounts>)` (or `Id IN` for Account, or a given `account_field` that must be a lookup to Account) before the model's filter, and refuses clauses with unbalanced brackets or quotes, `;` or comments, so the query can't leave the account.
- If a source fails or has no data, the agent is told to finish with what it has and list what was missing.
- Errors from clicks and forms show a readable page with a way back; the runner, /mcp and webhooks still get JSON.
- Tests: `.venv/bin/python -m pytest` (fast, no Claude). `tests/test_knowledge_accuracy.py` uses the real
  embedding model.
