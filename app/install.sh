#!/usr/bin/env bash
# Watchtower laptop setup. Get your personal command from the app: Settings > Set up this laptop.
#
#   curl -fsSL __APP_URL__/install.sh | bash -s -- <PAIRING CODE> [--mock] [--no-service] [--no-claude-config]
#
# What it does (everything goes in your home folder; no sudo, no admin password):
#   1. installs uv (a Python installer) if missing, and Python 3.12 for Watchtower only
#   2. downloads the runner from the app into ~/.watchtower and installs it
#   3. pairs this laptop with your Watchtower account (the code is valid for 10 minutes)
#   4. checks you are signed in to Claude (asks you to sign in if not)
#   5. keeps the runner running in the background (starts again after a restart)
#   6. adds Watchtower to Claude Code (terminal) and the Claude desktop app, so you can use it by chatting
#   7. checks every connection and tells you what is missing
# Run it again any time to update. To remove everything: ~/.watchtower/uninstall.sh
set -euo pipefail

APP_URL="__APP_URL__"
WT="${WATCHTOWER_HOME:-$HOME/.watchtower}"
RUNNER_CFG="${CSM_RUNNER_HOME:-$HOME/.csm-runner}"   # the runner's settings and tokens
LABEL="com.watchtower.runner"
CODE="" MODE="live" SERVICE=1 CLAUDE_CONFIG=1
for a in "$@"; do
  case "$a" in
    --mock) MODE="mock" ;;
    --no-service) SERVICE=0 ;;
    --no-claude-config) CLAUDE_CONFIG=0 ;;
    -*) echo "Unknown option $a" >&2; exit 2 ;;
    *) CODE="$a" ;;
  esac
done

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
fail() { printf '\n\033[31m%s\033[0m\n' "$*" >&2; exit 1; }
tty_in() { if [ -r /dev/tty ]; then "$@" </dev/tty; else "$@"; fi; }

say "1/7 Python tools"
export PATH="$HOME/.local/bin:$PATH"
if ! command -v uv >/dev/null 2>&1; then
  curl -LsSf https://astral.sh/uv/install.sh | env UV_NO_MODIFY_PATH=1 sh >/dev/null || fail "Could not install uv."
fi
echo "uv $(uv --version | awk '{print $2}')"

say "2/7 Download the runner from $APP_URL"
mkdir -p "$WT"
rm -rf "$WT/src.new" && mkdir "$WT/src.new"
curl -fsSL "$APP_URL/download/runner.tar.gz" | tar -xz -C "$WT/src.new" || fail "Could not reach $APP_URL. Are you on the office network?"
rm -rf "$WT/src" && mv "$WT/src.new" "$WT/src"
uv venv --quiet --allow-existing --python 3.12 "$WT/venv"
uv pip install --quiet --python "$WT/venv/bin/python" "$WT/src"
PY="$WT/venv/bin/python"
echo "Installed in $WT"

say "3/7 Pair this laptop"
if [ -n "$CODE" ]; then
  "$PY" -m runner pair "$CODE" --app "$APP_URL" || fail "Pairing failed. Create a new code in the app (Settings) and run the command again."
elif "$PY" -m runner status >/dev/null 2>&1; then
  echo "Already paired."
else
  fail "No pairing code. In the app, open Settings > Set up this laptop and copy the command from there."
fi
"$PY" -m runner mode "$MODE"

say "4/7 Claude sign-in"
CLAUDE="$(command -v claude || true)"
[ -n "$CLAUDE" ] || CLAUDE="$("$PY" -c 'import claude_agent_sdk, pathlib; print(pathlib.Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude")')"
logged_in() { "$CLAUDE" auth status 2>/dev/null | "$PY" -c 'import json,sys; sys.exit(0 if json.load(sys.stdin).get("loggedIn") else 1)'; }
if ! logged_in; then
  echo "Sign in with your Claude account in the browser window that opens."
  tty_in "$CLAUDE" auth login || true
fi
logged_in && echo "Signed in to Claude." || echo "Not signed in yet. Run: \"$CLAUDE\" auth login   then run this setup again."

say "5/7 Keep the runner running"
# The background service starts with a bare PATH. Add the folders where this person's own shell finds
# sf and node (often under nvm or a version manager), or Salesforce tools fail with "sf not found".
find_dir() { p="$(command -v "$1" 2>/dev/null || "${SHELL:-/bin/zsh}" -lic "command -v $1" 2>/dev/null | tail -1)"; [ -n "$p" ] && [ -x "$p" ] && dirname "$p"; }
EXTRA_PATH=""
for tool in sf node; do d="$(find_dir "$tool" || true)"; case ":$EXTRA_PATH:" in *":$d:"*) ;; *) [ -n "$d" ] && EXTRA_PATH="$EXTRA_PATH$d:";; esac; done
[ -n "$EXTRA_PATH" ] && echo "Salesforce CLI found in: ${EXTRA_PATH%:}" || echo "Salesforce CLI (sf) not found. Salesforce tools will be off until it is installed; then run this setup again."
if [ -n "$EXTRA_PATH" ] && ! PATH="$EXTRA_PATH$PATH" sf config get target-org --json 2>/dev/null | grep -q '"value": *"[^"]'; then
  echo "Salesforce has no default org. Run:  sf config set target-org <your org alias> --global   (see: sf org list)"
fi
if [ "$SERVICE" = 1 ] && [ "$(uname)" = "Darwin" ]; then
  PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
  mkdir -p "$HOME/Library/LaunchAgents"
  cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>$PY</string><string>-m</string><string>runner</string><string>run</string></array>
  <key>WorkingDirectory</key><string>$WT</string>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>$EXTRA_PATH$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>$WT/runner.log</string>
  <key>StandardErrorPath</key><string>$WT/runner.log</string>
</dict></plist>
PLIST
  launchctl bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || true
  launchctl bootstrap "gui/$(id -u)" "$PLIST"
  echo "Runner started in the background. Log: $WT/runner.log"
else
  echo "Start it yourself and keep the window open:  \"$PY\" -m runner run"
fi

say "6/7 Use Watchtower from Claude"
if [ "$CLAUDE_CONFIG" = 1 ]; then
  "$CLAUDE" mcp remove --scope user watchtower >/dev/null 2>&1 || true
  "$CLAUDE" mcp add --scope user watchtower -- "$PY" -m runner mcp >/dev/null && echo "Added to Claude Code (terminal and the desktop app's Code tab)."
  "$PY" -m runner desktop-config add && echo "Added to the Claude desktop app (quit and reopen it once)."
else
  echo "Skipped."
fi

cat > "$WT/uninstall.sh" <<UNINSTALL
#!/usr/bin/env bash
# Removes Watchtower from this laptop. Your account in the app is not touched (revoke the laptop in Settings).
launchctl bootout "gui/\$(id -u)/$LABEL" >/dev/null 2>&1 || true
rm -f "\$HOME/Library/LaunchAgents/$LABEL.plist"
"$CLAUDE" mcp remove --scope user watchtower >/dev/null 2>&1 || true
"$PY" -m runner desktop-config remove || true
rm -rf "$WT" "$RUNNER_CFG"
echo "Watchtower removed from this laptop."
UNINSTALL
chmod +x "$WT/uninstall.sh"

say "7/7 Check connections"
"$PY" -m runner check || true

say "Done."
cat <<DONE
Open $APP_URL to see your tasks, workflows and approvals.
In Claude (desktop app or terminal), try: "Use watchtower to list my tasks".
Mode: $MODE tools. Update: run the same command again with a new code. Remove: $WT/uninstall.sh
DONE
