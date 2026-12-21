# Watchtower: CSM agent engine (prototype)

Define work once as **tasks** and **workflows**; agents do it across Salesforce, Google Workspace, Jira and our
internal platform, ask people, wait for replies, and finish the job. Humans approve risky actions. Every run is
logged step by step. People use it in the web app or by chatting with Claude (desktop app, terminal).

| Document | For |
|---|---|
| [docs/PRODUCT.md](docs/PRODUCT.md) | What it does, safety promises, how we test it with real work |
| [docs/SETUP.md](docs/SETUP.md) | Setting up a laptop (one command), hosting the app, admin |
| [docs/TECHNICAL.md](docs/TECHNICAL.md) | Architecture, components, what's done and pending |
| [docs/TEST-PLAN.md](docs/TEST-PLAN.md) | Step-by-step checks for a full product test |

Quick start for a teammate: sign in to the app, **Settings → Get my setup command**, paste it in Terminal.

## Layout

```
shared/     protocol.py (app <-> runner messages), permissions.py (levels and rules),
            catalog.py (every tool: id, READ/DRAFT/WRITE, which claude.ai connector it comes from)
app/        central server: FastAPI, database, web screens
  models.py       tables
  services.py     core logic: pairing, claim, approvals, waits, leases
  runner_api.py   endpoints the runner calls (/runner/v1/...)
  workflows.py    workflow checks and step engine
  triggers.py     schedules, webhooks (/hooks/<secret>), new-email triggers
  notify.py       notifications (bell, Mac, Google Chat)
  library.py      shared library, run feedback, stats
  examples.py     example tasks and workflows (`python -m app.seed examples`)
  chat_api.py     /mcp endpoint: Claude chat can list, start and follow work (no approving)
  oauth.py        claude.ai sign-in for the web connector (OAuth 2.1 + PKCE)
  install.py, install.sh   one-command laptop setup and runner download
  admin.py        users, accounts, tool access, runners; `python -m app.admin create`
  knowledge.py, embeddings.py   uploads, links (public addresses only), chunks, hybrid search
  ui*.py, templates/   web screens (one stylesheet in base.html, no JavaScript framework)
  seed.py         demo users, accounts and task
runner/     runs on each laptop
  __main__.py     pair / run / check / status / mode / mcp / desktop-config / mock-reply / mock-email
  watch.py        between runs: Gmail checks for email triggers, reply checks, Mac and Chat alerts
  engine.py       provider-neutral: permissions, approvals, waiting, notes, step log
  tools.py        our own tools (sf CLI, platform) and a mock for every tool
  chat_bridge.py  local MCP bridge used by the Claude desktop app and terminal
  desktop_config.py   adds Watchtower to the Claude desktop app settings
  providers/      base.py (run_task interface), claude_agent.py (Agent SDK),
                  claude_connectors.py (finds this user's claude.ai connectors), fake.py (tests)
tests/      201 tests (pytest), never call Claude
docs/       PRODUCT.md, SETUP.md, TECHNICAL.md, TEST-PLAN.md
```

## How a run flows

1. The user starts a run in the app. It is `queued`.
2. The user's runner claims it (only its own user's runs), runs the task with Claude, and streams each step.
3. A tool that needs approval is blocked by an SDK hook; the exact action is saved, the run becomes
   `waiting_approval` and the Claude process ends.
4. `wait_for_reply` saves the thread and deadline; the run becomes `waiting_reply` and the process ends.
   The runner checks the thread and queues the run again when a reply arrives.
5. Each resume continues the same Claude session on the same laptop (`resume=session_id`).
6. If the runner stops mid-run, the run becomes `interrupted`; an action that was executing is marked
   "check manually" and never retried.

## Which tools a run gets

- The task editor lists every tool in `shared/catalog.py`. The user ticks the ones this task needs and
  can make each one stricter than their default. Only ticked tools are given to Claude; everything else
  (other connector tools, shell, files, web) is hidden and also denied by the hook.
- Gmail, Chat, Calendar, Drive, Sheets, Meetings and Jira come from the user's own **claude.ai
  connectors**. The runner finds which ones are connected and tells the app, so the editor shows ✓ or ✗.
- A connector tool that needs approval: the call is blocked and saved. After approval, Claude is told
  to make exactly the approved call (with the user's edits); the hook lets through only that exact
  input, once. If it never reports back, the action is marked "check manually".
- Connector tools not in the catalog cannot be picked. Adding one is one line in `shared/catalog.py`.

## Workflows

A workflow is a list of steps run in order (`app/workflows.py`, screens in `app/ui_workflows.py`):

| Step | What it does |
|---|---|
| Task | Runs one of my tasks. Inputs can use `{{input.<field>}}` and `{{steps.<id>.output}}`. Ticking tools narrows the task's tools for this step only. |
| Tool call | Calls one tool once with a fixed input, as a small Haiku run whose only tool is that one, so permission levels and approvals work as in any task. |
| Condition | Compares two values (equals, contains, greater than, is empty, ...) and goes to one step or another. |
| Approval | Pauses until I approve or reject. Rejecting ends the workflow. |
| Wait | Pauses for some hours (the app's scheduler wakes it). |

The app only moves the workflow forward; each task or tool step is a normal run that my laptop runner picks up.
A workflow run keeps a copy of its steps, so editing the workflow doesn't change runs already going.
A failed or cancelled step ends the workflow. A condition that loops is stopped after 60 steps.
Placeholders are plain text substitution, never code, and outputs reach the next task as input data.

## Triggers, notifications, library

- **Triggers** start a task or workflow: on a schedule (`APP_TIMEZONE`), from a webhook, or when a matching
  email arrives (the laptop checks Gmail every `EMAIL_CHECK_MINUTES`, default 5; old emails never start runs).
- **Notifications**: approvals needed, failures, no reply. Bell in the app, Mac notification, optional Google
  Chat message to your own space. Reply waits on real Chat/Gmail threads are read every `REPLY_CHECK_MINUTES`.
- **Library**: publish a frozen copy, others copy it (tasks bring their skills; workflows bring their tasks),
  rate and comment. "How did it go?" on each run feeds success rate and time saved.

## Claude chat

`POST /mcp` speaks MCP. Tools: list_tasks, list_workflows, list_accounts, start_task, start_workflow, list_runs,
get_run, get_workflow_run, list_waiting_approvals, add_note, cancel_run. There is no approve tool: approvals stay
in the app, and every answer lists what is waiting with links. The desktop app and terminal reach it through
`python -m runner mcp` with the laptop's own token (issued at pairing, revoked with the laptop). claude.ai on the
web uses OAuth sign-in once the app is on HTTPS and an org Owner adds the connector.

## Usage and caching

- Runs use each person's Claude subscription, so the app shows no money. Each run stores the model and
  its tokens: fresh input, read from the prompt cache, written to the prompt cache, and output.
- Prompt caching: the system prompt and tool list of a task never change between runs or resumes
  (run input, notes, replies and the summary go in messages), so Claude reads them from cache. Runs use
  the 1-hour cache, because they pause for approvals and replies and then resume the same session.
  A test (`test_prompt_prefix_is_identical_across_runs_and_resumes`) guards this.
- Knowledge: search vectors for repeated questions are cached, and refreshing a link re-embeds only the
  text that changed.
- Answers themselves are never reused between runs: account data changes and actions must not be
  replayed.

## Switching AI provider

Every provider implements `run_task(task, input, session_id, host) -> TaskResult` (result, session id, model, tokens).
Tools, permissions, approvals, waiting and logging live in `runner/engine.py`, outside the provider.
Each task has `provider` and `model` fields. To add a provider: add a file in `runner/providers/` and
register it in `runner/__main__.py`. The same runner can also run on a server with `AUTH_MODE=api_key`.
