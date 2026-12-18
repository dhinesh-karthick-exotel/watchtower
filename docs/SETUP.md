# Watchtower: setup guide

Two parts:

- **The app**: one shared website with your tasks, workflows, runs and approvals. For now it runs on one
  laptop on the office network; later it moves to a server (VM).
- **The runner**: a small program on **your** laptop that does the work with **your own** logins (Claude,
  Salesforce, Gmail, Chat, Jira). Your passwords and logins never leave your laptop.

Part A is for everyone. Part B is for the admin. Part C is for developers.

---

## Part A: set up your laptop (about 5 minutes)

### Before you start

| You need | How to check |
|---|---|
| A Mac on the **office network** (same network as the app) | Open the app address the admin sent you (it looks like `http://<numbers>:8000`) in your browser. If the sign-in page doesn't load, stop and tell the admin |
| Your Watchtower sign-in | The admin sends you your email and first password |
| A Claude account (your Exotel Claude login) | You can sign in at claude.ai |
| Optional: Gmail, Google Chat, Calendar, Drive, Jira connected in Claude | claude.ai → Settings → Connectors. Only the ones you connect can be used by tasks |
| Optional: Salesforce CLI (`sf`) signed in | `sf org display` in Terminal shows your org |

You do **not** need an admin password, Homebrew or Python. Everything installs in your home folder.

### Step 1: sign in to the app

Open the app address in your browser and sign in with the email and password the admin gave you.

### Step 2: get your personal setup command

Go to **Settings → Set up this laptop → Get my setup command** and copy the command shown there. Don't type it from this guide: the real one has the app's address and your own one-time code filled in. It looks like:

```bash
curl -fsSL http://<app address>:8000/install.sh | bash -s -- <your code>
```

The last part is a one-time code linked to **your** account. It works once and expires after 10 minutes. If it
expires, click the button again.

### Step 3: run it

Open the **Terminal** app (Cmd+Space, type "Terminal"), paste the command and press Return. It shows 7 steps:

1. **Python tools**: installs `uv` (a Python installer) in your home folder if you don't have it.
2. **Download the runner** from the app into `~/.watchtower`.
3. **Pair this laptop** with your account.
4. **Claude sign-in**: if you are not signed in to Claude Code, a browser window opens. Sign in with your Claude
   account and come back to Terminal.
5. **Keep the runner running**: it starts in the background now and again after every restart. You don't need
   to keep Terminal open.
6. **Use Watchtower from Claude**: adds Watchtower to Claude Code (terminal) and to the Claude desktop app.
7. **Check connections**: shows OK or FAIL for Claude, Salesforce, each Google connector, Jira and the app.

A FAIL for Salesforce or a connector only means tasks can't use that system yet (see Step 5). Everything else
still works.

Want to try with sample data first? Add `--mock` at the end of the command. Run the command again without it
(with a new code) when you're ready for your real systems.

### Step 4: check it in the app

In **Settings** you should see your laptop as **online** and a Claude connection "Claude on <your laptop>".
Start any task with **Run now**: it should move from `queued` to `running` within a few seconds.

### Step 5 (optional): connect your systems

| System | What to do |
|---|---|
| Gmail, Google Chat, Calendar, Drive, Sheets, Meetings, Jira | claude.ai → Settings → Connectors → connect each one. Then restart the runner (see "Useful commands") so it notices. |
| Salesforce | `sf org login web`, then `sf config set target-org <alias> --global`. Account names in Admin can be written loosely (`Meesho`, `meesho`, `Meesho©`): Salesforce tools always use the one "Customer Account" record for that customer, also when a group, PF or tenant name is given, and ask you to pick if several match. Tick `sf.query` on a task to let it write its own Salesforce queries (counts, sums, any object); they are always limited to that account and its sub-accounts. Setup finds `sf` even if it was installed with nvm |

### Using Watchtower from Claude

After quitting and reopening the **Claude desktop app** once, you can ask in any chat:

- "Use watchtower to list my tasks"
- "Start the renewal check workflow for Acme Corp"
- "What's the status of run 12?" / "What is waiting for my approval?"
- "Add a note to run 12: use a formal tone" / "Cancel run 12"

Claude shows a small "watchtower" tool card and asks you to allow it the first time. In the **terminal**
(`claude`), it works the same way. **Approvals are only given in the app**: Claude gives you the link.

### Notifications

In **Settings → Notifications**: keep **Mac notification** on, and optionally paste a Google Chat space only you
are in (open it in Chat: `chat.google.com/room/AAAA…` → `spaces/AAAA…`). The Chat option needs the Google Chat
connector turned on in claude.ai. Clicking a Mac notification does not open the app: open Watchtower to act.

### Useful commands

| What | Command |
|---|---|
| Is it paired? | `~/.watchtower/venv/bin/python -m runner status` |
| Check connections | `~/.watchtower/venv/bin/python -m runner check` |
| See what the runner is doing | `tail -f ~/.watchtower/runner.log` |
| Restart the runner | `launchctl kickstart -k gui/$(id -u)/com.watchtower.runner` |
| Put a sample email in the mock inbox (demo) | `~/.watchtower/venv/bin/python -m runner mock-email "dana@acme.example" "Subject" "Text"` |
| Switch to sample data / live | `~/.watchtower/venv/bin/python -m runner mode mock` (or `live`), then restart |
| Update to the latest version | Automatic: within a minute of the app getting new runner code, an idle laptop updates itself and restarts (never during a run). Laptops set up before 18 Dec 2026 need one manual update: `curl -fsSL http://<app address>:8000/install.sh \| bash` |
| Remove everything | `~/.watchtower/uninstall.sh` (then revoke the laptop in Settings) |

### If something goes wrong

| You see | Do this |
|---|---|
| "Could not reach http://...: are you on the office network?" | Connect to the office network (or VPN) and check the app opens in the browser |
| "Pairing failed" | The code expired or was used. Get a new command in Settings |
| Run stays "Waiting for <you>'s laptop" | The runner isn't running: check the log, or restart it (see above) |
| Claude says the Watchtower connection was revoked | Get a new command in Settings and run it again |
| Claude: "not signed in" | Run the exact `... auth login` command the check prints, sign in in the browser, then restart the runner |
| Watchtower doesn't show in the Claude desktop app | Quit the desktop app completely (Cmd+Q) and reopen it |

---

## Part B: admin

### Host the app (for now: on one laptop on the office network)

```bash
cd ~/csm-engine
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -e ".[app]"
.venv/bin/uvicorn --factory app.main:create_app --host 0.0.0.0 --port 8000
```

Teammates open `http://<this laptop's IP>:8000` (find it with `ipconfig getifaddr en0`). The IP changes when
the network changes; the setup command in Settings always uses the address people opened the app with. macOS
may ask to allow incoming connections: allow it. Plain HTTP is for the office network only.

**Later, on the VM:** same commands, plus `DATABASE_URL=postgresql+psycopg://...` for Postgres,
`APP_PUBLIC_URL=https://<host>` and HTTPS in front (Caddy or nginx). Then ask the Claude org Owner to add the
web connector: claude.ai → Organization settings → Connectors → Add custom connector →
`https://<host>/mcp`. People then click **Connect** and sign in to Watchtower once.

### First admin and users

```bash
.venv/bin/python -m app.admin create --email you@company.com --name "Your Name"   # asks for a password
.venv/bin/python -m app.admin promote --email someone@company.com                  # make an existing user admin
```

Then in the app, **Admin**:
- **Add a user** (up to 10 active): name, email, first password. Send them the app address, their sign-in and
  this guide.
- For each person: **Accounts they work on** (they can only run tasks for these), **Tool access** (the loosest
  level each tool may use; customer email and Salesforce changes always need approval), turn off, reset
  password, revoke laptops.
- Admins don't see other people's tasks, runs, skills or knowledge.

- **Account email domains** (on each person's page): e.g. `acme.com`, so new-email triggers know which account
  an email is about.

Example tasks and workflows (published in the Library under the first admin; safe to run again):
`.venv/bin/python -m app.seed examples`. Demo users for trying things out:
`SEED_PASSWORD=<pick one> .venv/bin/python -m app.seed` creates asha@example.com (admin) and ravi@example.com
plus the examples.

**Background check times** (set when starting the app): `EMAIL_CHECK_MINUTES=5` (Gmail for email triggers),
`REPLY_CHECK_MINUTES=5` (threads a run waits on), `APP_TIMEZONE=Asia/Kolkata` (schedules). Each check is a
small Claude run on that person's plan, so don't set them very low.

### Changing the database tables

No migrations yet. New tables and new columns are added automatically when the app starts. Back up
`csm_engine.db` before updating anyway. Renamed or removed columns need the maintainer to rebuild it.

---

## Part C: developers

```bash
git clone https://github.com/dhinesh-karthick-exotel/watchtower.git csm-engine && cd csm-engine
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -e ".[app,dev]"
.venv/bin/python -m pytest          # 130 tests, ~10 s, never calls Claude
```

Run a runner from the repo instead of `~/.watchtower`:

```bash
.venv/bin/python -m runner pair <CODE> --app http://localhost:8000
.venv/bin/python -m runner mode mock
.venv/bin/python -m runner run
```

Runner settings (environment variables override the config file `~/.csm-runner/config.json`):

| Variable | Values | Meaning |
|---|---|---|
| `APP_URL` | URL | Where the app is |
| `AUTH_MODE` | `claude_login` (default) / `api_key` | Your Claude login, or `ANTHROPIC_API_KEY`. In `claude_login` mode the runner refuses to start if an API key is set, so nothing is billed by accident |
| `MOCK_TOOLS` | `1` / `0` | Mock tools with sample data, or live systems |
| `CSM_RUNNER_HOME` | folder | Where the runner keeps its config (default `~/.csm-runner`) |

**Mock demo:** sign in as asha@example.com, run **Customer request** for Acme Corp with colleague
`priya@example.com`, approve the Chat message, then reply as Priya:
`.venv/bin/python -m runner mock-reply <thread shown on the run page> "Nothing wrong; they moved to the v2 API" --from Priya`.
Edit and approve the customer email; the run finishes.

## Platform data (usage, consumption, health, risk score)

These four tools are not connected to a real source yet. They return sample numbers for Acme Corp, Globex
and Initech only; for any other account they say platform data is unavailable.
