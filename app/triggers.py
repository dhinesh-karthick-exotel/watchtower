"""Triggers start a task or a workflow without anyone pressing Run.

  schedule  every weekday / every day / every week at a time, or every N hours (the app's clock)
  webhook   another system POSTs JSON to a secret link
  event     something happens on a platform (see shared/events.py): the runner checks with the person's own
            logins every EVENT_CHECK_MINUTES. Like email, the first check only remembers what exists.
  email     a matching new email arrives. The Google login is on the laptop, so the runner checks Gmail
            (every EMAIL_CHECK_MINUTES) and tells the app what it found. The first check only remembers
            what is already there, so old emails never start runs. Each email starts at most one run.

Inputs are fixed text and may use {{email.from}}, {{email.subject}}, {{email.text}}, {{email.account}}
(the account whose email domain matches the sender), or {{webhook.<field>}}. They are plain text
substitution, never code, and the email text reaches the agent as data.
"""
import os
import re
import secrets
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import services as S
from app import workflows as W
from app.db import utcnow
from app.models import Account, Run, Task, Trigger, TriggerSeen, User, Workflow
from app.notify import notify
from shared import events as E
from shared.catalog import account_key

KINDS = ("schedule", "webhook", "email", "event")
EVERY = ("weekdays", "daily", "weekly", "hours")
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MAX_TRIGGERS = 50  # per person
MAX_RUNS_PER_FIRE = 20  # "for each of my accounts" never starts more than this at once
PLACEHOLDER = re.compile(r"\{\{\s*(email|webhook|event)\.([A-Za-z0-9_]+)\s*\}\}")


def minutes_setting(name: str, default: int = 5) -> int:
    """How often laptops check Gmail for email triggers and threads for replies. Set on the app server:
    EMAIL_CHECK_MINUTES=5, REPLY_CHECK_MINUTES=5 (each person's Claude usage goes up as these go down)."""
    try:
        return max(1, int(os.environ.get(name, default)))
    except ValueError:
        return default


def app_tz() -> ZoneInfo:
    return ZoneInfo(os.environ.get("APP_TIMEZONE", "Asia/Kolkata"))


# ---------- schedules ----------

def next_time(config: dict, after: datetime) -> datetime:
    """The next run time (naive UTC) strictly after `after` (naive UTC)."""
    every = config.get("every")
    if every == "hours":
        return after + timedelta(hours=float(config.get("hours") or 1))
    tz = app_tz()
    hh, mm = (int(x) for x in str(config.get("time") or "09:00").split(":"))
    local = after.replace(tzinfo=ZoneInfo("UTC")).astimezone(tz)
    day = local.replace(hour=hh, minute=mm, second=0, microsecond=0)
    for _ in range(9):
        ok = (every == "daily" or (every == "weekdays" and day.weekday() < 5)
              or (every == "weekly" and day.weekday() == int(config.get("weekday") or 0)))
        if ok and day > local:
            return day.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
        day = (day + timedelta(days=1)).replace(hour=hh, minute=mm)
    raise ValueError("Could not work out the next time")


def describe(t: Trigger) -> str:
    c = t.config or {}
    if t.kind == "schedule":
        if c.get("every") == "hours":
            return f"Every {c.get('hours')} hours"
        when = {"weekdays": "Every weekday", "daily": "Every day",
                "weekly": f"Every {WEEKDAYS[int(c.get('weekday') or 0)]}"}[c["every"]]
        return f"{when} at {c.get('time')}"
    if t.kind == "email":
        parts = [f"from {c['from']}" if c.get("from") else "", f"subject has '{c['subject']}'" if c.get("subject") else ""]
        return "New email " + (" and ".join(p for p in parts if p) or "(any)")
    if t.kind == "event":
        src = E.BY_ID.get(c.get("source"))
        return (src.label if src else "Event") + (f" ({c['filter']})" if c.get("filter") else "")
    return "When another system calls its link"


# ---------- saving ----------

def _target(db: Session, user: User, target: str):
    """'task:3' or 'workflow:5' -> (type, row), only the user's own."""
    typ, _, raw = (target or "").partition(":")
    row = None
    if raw.isdigit():
        row = db.get(Task if typ == "task" else Workflow, int(raw)) if typ in ("task", "workflow") else None
    if not row or row.owner_id != user.id:
        raise HTTPException(400, "Choose one of your tasks or workflows")
    return typ, row


def save(db: Session, user: User, t: Trigger | None, f: dict) -> tuple[Trigger, str]:
    """Create or update a trigger from the form. Returns (trigger, webhook secret shown once or "")."""
    if t is not None and t.owner_id != user.id:
        raise HTTPException(404)
    if t is None and len(db.scalars(select(Trigger.id).where(Trigger.owner_id == user.id)).all()) >= MAX_TRIGGERS:
        raise HTTPException(400, f"You can have at most {MAX_TRIGGERS} triggers")
    typ, row = _target(db, user, f.get("target", ""))
    kind = f.get("kind")
    if kind not in KINDS:
        raise HTTPException(400, "Choose when it starts")
    config: dict = {}
    if kind == "schedule":
        every = f.get("every")
        if every not in EVERY:
            raise HTTPException(400, "Choose how often")
        config["every"] = every
        if every == "hours":
            try:
                hours = float(f.get("hours") or 0)
            except ValueError:
                hours = 0
            if not 1 <= hours <= 24 * 7:
                raise HTTPException(400, "Every 1 to 168 hours")
            config["hours"] = hours
        else:
            if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", f.get("time") or ""):
                raise HTTPException(400, "Time must be like 09:00")
            config["time"] = f["time"]
            if every == "weekly":
                config["weekday"] = int(f.get("weekday") or 0) % 7
    elif kind == "event":
        src = E.BY_ID.get(f.get("source"))
        if not src:
            raise HTTPException(400, "Choose what happens")
        config = {"source": src.id, "filter": (f.get("filter") or "").strip()[:300]}
        if src.filter_required and not config["filter"]:
            raise HTTPException(400, f"Fill in {src.filter_label}")
    elif kind == "email":
        config = {"from": (f.get("from") or "").strip()[:200], "subject": (f.get("subject") or "").strip()[:200]}
        if not config["from"] and not config["subject"]:
            raise HTTPException(400, "Say which emails: a sender (or domain) and/or words in the subject")
        if re.search(r"[\"(){}]", config["from"] + config["subject"]):
            raise HTTPException(400, "Leave out quotes and brackets in the email filter")
    fields = row.input_fields or []
    inputs = {k: str(f.get(f"in_{k}", "")).strip()[:2000] for k in fields}
    for k, v in inputs.items():
        for src, _ in PLACEHOLDER.findall(v):
            if src != kind:
                raise HTTPException(400, f"Input {k}: {{{{{src}.…}}}} only works for {src} triggers")
    each = bool(f.get("each_account")) and "account" in fields
    if "account" in fields and not each and not inputs.get("account"):
        raise HTTPException(400, "Choose the account, or tick 'for each of my accounts'")
    if inputs.get("account") and not PLACEHOLDER.search(inputs["account"]) and not each \
            and inputs["account"] not in S.user_accounts(db, user.id):
        raise HTTPException(400, f"'{inputs['account']}' is not in your account list")
    new = t is None
    t = t or Trigger(owner_id=user.id)
    changed_kind = t.kind != kind
    t.name = (f.get("name") or "").strip()[:200] or f"{row.name}: {kind}"
    if t.config and t.config.get("start_node"):
        config["start_node"] = True  # still the trigger of that workflow's start node
    t.target_type, t.target_id, t.kind, t.config, t.inputs, t.each_account = typ, row.id, kind, config, inputs, each
    t.enabled = True if new else t.enabled
    t.last_error = ""
    secret = ""
    if kind == "webhook" and (new or changed_kind or not t.secret_hash):
        secret = secrets.token_urlsafe(24)
        t.secret_hash = S.hash_secret(secret)
    if kind != "webhook":
        t.secret_hash = None
    if kind in ("email", "event") and (new or changed_kind or config != (t.config or {})):
        t.baseline_done = False
    t.next_at = next_time(config, utcnow()) if kind == "schedule" else None
    db.add(t)
    db.commit()
    return t, secret


def own(db: Session, user: User, trigger_id: int) -> Trigger:
    t = db.get(Trigger, trigger_id)
    if not t or t.owner_id != user.id:
        raise HTTPException(404)
    return t


def new_secret(db: Session, t: Trigger) -> str:
    secret = secrets.token_urlsafe(24)
    t.secret_hash = S.hash_secret(secret)
    db.commit()
    return secret


# ---------- firing ----------

def _fill(template: str, values: dict) -> str:
    return PLACEHOLDER.sub(lambda m: str(values.get(m.group(2), "")), template)


def account_for_email(db: Session, user_id: int, sender: str) -> str:
    """The user's account whose email domain matches the sender, or ""."""
    m = re.search(r"@([A-Za-z0-9.-]+)", sender or "")
    if not m:
        return ""
    domain = m.group(1).lower()
    for a in db.scalars(select(Account).where(Account.user_id == user_id)):
        for d in (a.email_domains or "").replace(";", ",").split(","):
            d = d.strip().lower().lstrip("@")
            if d and (domain == d or domain.endswith("." + d)):
                return a.name
    return ""


def fire(db: Session, t: Trigger, values: dict | None = None) -> list[str]:
    """Start the target. Returns links to what was started. Problems are kept on the trigger."""
    user = db.get(User, t.owner_id)
    if not user or not user.active:
        return []
    inputs = {k: _fill(v, values or {}) for k, v in (t.inputs or {}).items()}
    accounts = S.user_accounts(db, user.id)[:MAX_RUNS_PER_FIRE] if t.each_account else [inputs.get("account")]
    started, errors = [], []
    for account in accounts:
        one = dict(inputs, **({"account": account} if t.each_account or "account" in inputs else {}))
        try:
            if t.target_type == "task":
                run = S.create_run(db, user, t.target_id, one)
                run.trigger_id = t.id
                started.append(f"/runs/{run.id}")
            else:
                wr = W.start(db, user, W.own_workflow(db, user, t.target_id), one,
                             event=dict(values) if values and t.kind in ("event", "email", "webhook") else None)
                wr.trigger_id = t.id
                started.append(f"/workflow-runs/{wr.id}")
            db.commit()
        except HTTPException as e:
            db.rollback()
            errors.append(str(e.detail))
    t.last_fired_at, t.fired_count = utcnow(), t.fired_count + len(started)
    t.last_error = "; ".join(errors)[:1000]
    db.commit()
    if errors:
        notify(db, t.owner_id, "failed", f"Trigger could not start: {t.name}", t.last_error[:300], "/triggers")
    return started


def tick(db: Session) -> int:
    """Called by the scheduler: start every schedule that is due, then set its next time."""
    due = db.scalars(select(Trigger).where(Trigger.kind == "schedule", Trigger.enabled.is_(True),
                                           Trigger.next_at <= utcnow())).all()
    for t in due:
        t.next_at = next_time(t.config, utcnow())  # set first, so a failure never fires it again in a loop
        db.commit()
        fire(db, t)
    return len(due)


def webhook(db: Session, secret: str, body: dict) -> list[str]:
    t = db.scalar(select(Trigger).where(Trigger.secret_hash == S.hash_secret(secret), Trigger.kind == "webhook"))
    if not t or not t.enabled:
        raise HTTPException(404, "Unknown or disabled trigger")
    values = {str(k): (v if isinstance(v, str) else str(v))[:5000] for k, v in (body or {}).items()
              if isinstance(k, str) and re.match(r"^[A-Za-z0-9_]+$", k)}
    return fire(db, t, values)


# ---------- email triggers (the runner checks Gmail) ----------

def gmail_query(config: dict) -> str:
    parts = ["in:inbox", "newer_than:2d", "-in:sent"]
    if config.get("from"):
        parts.append(f"from:{config['from']}")
    if config.get("subject"):
        parts.append(f"subject:({config['subject']})")
    return " ".join(parts)


def due_email_triggers(db: Session, user_id: int) -> list[Trigger]:
    every = timedelta(minutes=minutes_setting("EMAIL_CHECK_MINUTES"))
    rows = db.scalars(select(Trigger).where(Trigger.owner_id == user_id, Trigger.kind == "email",
                                            Trigger.enabled.is_(True))).all()
    return [t for t in rows if not t.last_checked_at or t.last_checked_at <= utcnow() - every]


def emails_found(db: Session, t: Trigger, emails: list[dict], error: str = "") -> int:
    """The runner reports what its Gmail search found. Returns how many runs were started."""
    t.last_checked_at = utcnow()
    if error:
        t.last_error = error[:1000]
        db.commit()
        return 0
    new = []
    for e in emails[:50]:
        key = str(e.get("id") or "")[:300]
        if not key or db.get(TriggerSeen, (t.id, key)):
            continue
        db.add(TriggerSeen(trigger_id=t.id, key=key))
        new.append(e)
    if not t.baseline_done:  # first check: remember what is already there, start nothing
        t.baseline_done, t.last_error = True, ""
        db.commit()
        return 0
    db.commit()
    count = 0
    for e in new:
        sender = str(e.get("from") or "")[:300]
        values = {"from": sender, "subject": str(e.get("subject") or "")[:500],
                  "text": str(e.get("text") or "")[:5000], "account": account_for_email(db, t.owner_id, sender)}
        if "account" in (t.inputs or {}) and not t.each_account and not _fill(t.inputs["account"], values).strip():
            t.last_error = f"No account matches the sender {sender} (set email domains in Admin)"
            db.commit()
            notify(db, t.owner_id, "failed", f"Email not matched to an account: {t.name}", t.last_error,
                   "/triggers")
            continue
        count += len(fire(db, t, values))
    return count


def target_name(db: Session, t: Trigger) -> str:
    row = db.get(Task if t.target_type == "task" else Workflow, t.target_id)
    return row.name if row else "(deleted)"


def started_by(db: Session, t: Trigger, limit: int = 5) -> list[Run]:
    return db.scalars(select(Run).where(Run.trigger_id == t.id).order_by(Run.id.desc()).limit(limit)).all()


# ---------- event triggers and waiting event steps (the runner checks the platforms) ----------

def account_in(db: Session, user_id: int, item: dict) -> str:
    """The user's account an event is about: given by the check, the sender's email domain, or named in it."""
    from shared.catalog import match_account
    mine = S.user_accounts(db, user_id)
    if item.get("account"):
        return match_account(str(item["account"]), mine) or ""
    found = account_for_email(db, user_id, str(item.get("from") or ""))
    if found:
        return found
    text = account_key(f"{item.get('title', '')} {item.get('text', '')}")
    named = [a for a in mine if account_key(a) and re.search(rf"\b{re.escape(account_key(a))}\b", text)]
    return named[0] if len(named) == 1 else ""


def event_values(db: Session, user_id: int, item: dict, source: str) -> dict:
    return {"source": source, "title": str(item.get("title") or "")[:500], "text": str(item.get("text") or "")[:5000],
            "from": str(item.get("from") or "")[:300], "link": str(item.get("link") or "")[:500],
            "at": str(item.get("at") or "")[:40], "account": account_in(db, user_id, item)}


def due_watches(db: Session, user_id: int) -> list[dict]:
    """What this person's laptop should check now: event triggers and workflows waiting on an event step."""
    every = timedelta(minutes=minutes_setting("EVENT_CHECK_MINUTES"))
    out = []
    for t in db.scalars(select(Trigger).where(Trigger.owner_id == user_id, Trigger.kind == "event",
                                              Trigger.enabled.is_(True))):
        if not t.last_checked_at or t.last_checked_at <= utcnow() - every:
            out.append({"key": f"t{t.id}", "source": t.config.get("source"), "filter": t.config.get("filter", "")})
    from app.models import WorkflowRun
    for wr in db.scalars(select(WorkflowRun).where(WorkflowRun.owner_id == user_id,
                                                   WorkflowRun.status == "waiting_event")):
        step = next((x for x in wr.steps if x["id"] == wr.current), None)
        res = (wr.results or {}).get(wr.current) or {}
        last = res.get("checked_at")
        if step and (not last or datetime.fromisoformat(last) <= utcnow() - every):
            out.append({"key": f"w{wr.id}", "source": step["source"], "filter": step.get("filter", "")})
    return [w for w in out if w["source"] in E.BY_ID]


def events_found(db: Session, user_id: int, key: str, items: list[dict], error: str = "") -> int:
    """The runner reports one check. Returns how many runs were started (or 1 if a waiting workflow moved on)."""
    from app.models import WorkflowRun
    if key.startswith("w") and key[1:].isdigit():
        wr = db.get(WorkflowRun, int(key[1:]))
        if not wr or wr.owner_id != user_id:
            raise HTTPException(404)
        if error:
            step = wr.current
            W._set(wr, step, checked_at=utcnow().isoformat(), error=error[:500])
            db.commit()
            return 0
        source = next((x["source"] for x in wr.steps if x["id"] == wr.current), "")
        return int(W.event_found(db, wr, items, lambda i: event_values(db, user_id, i, source)))
    t = db.get(Trigger, int(key[1:])) if key.startswith("t") and key[1:].isdigit() else None
    if not t or t.owner_id != user_id or t.kind != "event":
        raise HTTPException(404)
    t.last_checked_at = utcnow()
    if error:
        t.last_error = error[:1000]
        db.commit()
        return 0
    new = []
    for i in items[:50]:
        k = str(i.get("id") or "")[:300]
        if k and not db.get(TriggerSeen, (t.id, k)):
            db.add(TriggerSeen(trigger_id=t.id, key=k))
            new.append(i)
    if not t.baseline_done:
        t.baseline_done, t.last_error = True, ""
        db.commit()
        return 0
    db.commit()
    count = 0
    for i in new:
        values = event_values(db, t.owner_id, i, t.config.get("source", ""))
        if "account" in (t.inputs or {}) and not t.each_account and not _fill(t.inputs["account"], values).strip():
            t.last_error = f"Could not tell which of your accounts this is about: {values['title'][:100]}"
            db.commit()
            notify(db, t.owner_id, "failed", f"Event not matched to an account: {t.name}", t.last_error, "/triggers")
            continue
        count += len(fire(db, t, values))
    return count


def sync_start_trigger(db: Session, user: User, wf: Workflow):
    """A workflow whose start step is an event step gets one trigger, kept in step with that node."""
    t = next((x for x in db.scalars(select(Trigger).where(Trigger.owner_id == user.id,
                                                             Trigger.target_type == "workflow",
                                                             Trigger.target_id == wf.id))
                 if (x.config or {}).get("start_node")), None)
    step = W.start_step(wf)
    if not step or step["type"] != "event":
        if t:
            t.enabled = False
            db.commit()
        return
    src = step["source"]
    kind = src if src in ("schedule", "webhook") else "event"
    config = {k: v for k, v in step.items() if k in ("every", "time", "weekday", "hours")} if kind == "schedule" \
        else ({"source": src, "filter": step.get("filter", "")} if kind == "event" else {})
    config["start_node"] = True
    fields = wf.input_fields or []
    ref = "webhook" if kind == "webhook" else "event"
    inputs = {f: (f"{{{{{ref}.account}}}}" if f == "account" else "") for f in fields} if kind != "schedule" \
        else {f: "" for f in fields if f != "account"}
    new = t is None
    t = t or Trigger(owner_id=user.id, target_type="workflow", target_id=wf.id, fired_count=0)
    changed = new or t.kind != kind or {k: v for k, v in (t.config or {}).items()} != config
    t.name, t.kind, t.config, t.inputs = f"{wf.name}: start node", kind, config, inputs
    t.each_account = kind == "schedule" and "account" in fields
    t.enabled = True
    if kind == "webhook" and not t.secret_hash:
        t.secret_hash = S.hash_secret(secrets.token_urlsafe(24))  # a fresh link is shown on the Triggers page
    if kind != "webhook":
        t.secret_hash = None
    if changed:
        t.baseline_done = False
        t.next_at = next_time(config, utcnow()) if kind == "schedule" else None
    db.add(t)
    db.commit()
