# CSM Agent Engine (prototype)

Define work once as **tasks**; agents do it across Salesforce, Google Workspace, Jira and our
internal platform, ask people, wait for replies, and finish the job. Humans approve risky actions.
Every run is logged with its cost. Setup: see [SETUP.md](SETUP.md).

## Layout

```
shared/     protocol.py (app <-> runner API models), permissions.py (levels and rules),
            catalog.py (every tool: id, READ/DRAFT/WRITE, which claude.ai connector it comes from)
app/        central server: FastAPI, database, web screens
  models.py       tables
  services.py     core logic: pairing, claim, approvals, waits, leases
  runner_api.py   endpoints the runner calls (/runner/v1/...)
  knowledge.py    uploads, links (public addresses only), chunks, keyword search with sources
  ui.py, ui_build.py, templates/  web screens (runs, settings; task editor, skills, knowledge)
  seed.py         demo users, accounts and task
runner/     runs on each laptop
  __main__.py     pair / run / check / mock-reply
  engine.py       provider-neutral: permissions, approvals, waiting, notes, step log
  tools.py        our own tools (sf CLI, platform) and a mock for every tool
  providers/      base.py (run_task interface), claude_agent.py (Agent SDK),
                  claude_connectors.py (finds this user's claude.ai connectors), fake.py (tests)
tests/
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

Every provider implements `run_task(task, input, session_id, host) -> result, cost, session_id`.
Tools, permissions, approvals, waiting and logging live in `runner/engine.py`, outside the provider.
Each task has `provider` and `model` fields. To add a provider: add a file in `runner/providers/` and
register it in `runner/__main__.py`. The same runner can also run on a server with `AUTH_MODE=api_key`.
