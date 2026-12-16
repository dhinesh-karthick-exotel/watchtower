"""Triggers start a task or a workflow without anyone pressing Run.

  schedule  every weekday / every day / every week at a time, or every N hours (the app's clock)
  webhook   another system POSTs JSON to a secret link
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

KINDS = ("schedule", "webhook", "email")
EVERY = ("weekdays", "daily", "weekly", "hours")
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MAX_TRIGGERS = 50  # per person
MAX_RUNS_PER_FIRE = 20  # "for each of my accounts" never starts more than this at once
PLACEHOLDER = re.compile(r"\{\{\s*(email|webhook)\.([A-Za-z0-9_]+)\s*\}\}")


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
    t.target_type, t.target_id, t.kind, t.config, t.inputs, t.each_account = typ, row.id, kind, config, inputs, each
    t.enabled = True if new else t.enabled
    t.last_error = ""
    secret = ""
    if kind == "webhook" and (new or changed_kind or not t.secret_hash):
        secret = secrets.token_urlsafe(24)
        t.secret_hash = S.hash_secret(secret)
    if kind != "webhook":
        t.secret_hash = None
    if kind == "email" and (new or changed_kind):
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
                wr = W.start(db, user, W.own_workflow(db, user, t.target_id), one)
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
