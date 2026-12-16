# Setup guide

Two programs, one repo:

- **App**: one central server (your VM). Web screens, database, approvals, run history.
  Never calls Claude, Salesforce, Jira or Google.
- **Runner**: one on each user's laptop. Does the work with that user's own logins.
  Only makes outbound calls to the app. No ports open on the laptop.

## 1. Host the app (once, on the VM)

Needs Python 3.10+ and Postgres. (pgvector is only needed from slice 2, for knowledge search.)

```bash
git clone <repo> csm-engine && cd csm-engine
python3 -m venv .venv && .venv/bin/pip install -e ".[app]"
export DATABASE_URL=postgresql+psycopg://csm:<password>@localhost/csm
SEED_PASSWORD=<pick one> .venv/bin/python -m app.seed
.venv/bin/uvicorn --factory app.main:create_app --host 0.0.0.0 --port 8000
```

Put it behind HTTPS (for example Caddy or nginx with a certificate) before the runners use it.

For quick local work you can skip Postgres: without `DATABASE_URL` the app uses a SQLite file.

## 2. Set up a runner (each laptop)

Needs Python 3.10+ and Claude Code logged in (`claude` then `/login`).
If your Mac only has Python 3.9: `pip3 install --user uv && ~/Library/Python/3.9/bin/uv python install 3.12`.

```bash
git clone <repo> csm-engine && cd csm-engine
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -e .   # runner packages only
export APP_URL=https://<your-app-host>
```

1. In the app: **Settings → Create pairing code**.
2. On the laptop: `.venv/bin/python -m runner pair <CODE>` (the token is saved in `~/.csm-runner/config.json`, readable only by you; revoke it any time in Settings).
3. Check everything: `.venv/bin/python -m runner check`
4. Start it: `.venv/bin/python -m runner run` (keep it running; it polls every 3 seconds).

### Runner settings (environment variables)

| Variable | Values | Meaning |
|---|---|---|
| `APP_URL` | URL | Where the app is |
| `AUTH_MODE` | `claude_login` (default) / `api_key` | Use your Claude login, or `ANTHROPIC_API_KEY`. In `claude_login` mode the runner refuses to start if an API key is set, so it is never billed by accident. |
| `MOCK_TOOLS` | `1` (default) / `0` | Mock tools with sample data, or live systems |

### Connections the check looks at

| System | How the runner uses it |
|---|---|
| Claude | Your Claude Code login (or API key) |
| Salesforce | Your `sf` CLI login: `sf org login web`, then `sf config set target-org <alias>` |
| Gmail, Google Chat, Calendar, Drive, Jira | Your **claude.ai connectors** (claude.ai > Settings > Connectors). Optional: a task can only use the ones you have connected. |

In live mode (`MOCK_TOOLS=0`) the runner lists your connected claude.ai connectors when it starts
(cached for 6 hours) and reports them to the app.

## 3. Try the demo (mock tools)

1. Sign in as `asha@example.com`, run **Customer request** for Acme Corp with colleague `priya@example.com`.
2. Approve the Chat message on the run page.
3. The run waits for Priya. Reply as her:
   `.venv/bin/python -m runner mock-reply <thread shown on the run page> "Nothing wrong; they moved to the v2 API" --from Priya`
4. Edit and approve the customer email. The run finishes and shows its cost.

## Changing the database tables

This prototype has no migrations yet. After pulling a change to `app/models.py`, delete
`csm_engine.db` and run the seed again (test data only).

## Tests

```bash
.venv/bin/python -m pytest
```

The tests use a scripted fake AI provider, so they never call Claude and cost nothing.
