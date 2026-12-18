"""Web screens for slice 1: login, tasks + run now, run timeline with approvals, settings."""
import json
import os
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import auth, services as S
from app.models import Account, Action, ApiToken, Run, Runner, RunStep, Task, ToolDefault
from app.runner_api import get_db
from shared.catalog import BY_ID, TOOLS
from shared.permissions import LEVELS

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.filters["pretty"] = lambda v: json.dumps(v, indent=2, ensure_ascii=False, default=str)


def _local_time(dt, fmt="%d %b %H:%M"):
    """Times are stored in UTC; screens show them in the app's timezone (APP_TIMEZONE)."""
    from zoneinfo import ZoneInfo
    from app.triggers import app_tz
    if not dt:
        return ""
    if isinstance(dt, str):
        from datetime import datetime
        dt = datetime.fromisoformat(dt)
    return dt.replace(tzinfo=ZoneInfo("UTC")).astimezone(app_tz()).strftime(fmt)


templates.env.filters["lt"] = _local_time


def base_url(request: Request) -> str:
    """The app's address as people reach it (set APP_PUBLIC_URL on the VM, e.g. https://watchtower.example)."""
    return (os.environ.get("APP_PUBLIC_URL") or str(request.base_url)).rstrip("/")


def user_dep(request: Request, db: Session = Depends(get_db)):
    return auth.current_user(request, db)


def nav_info(request, user) -> dict:
    """Counts for the sidebar: approvals waiting, unread notifications, laptop online."""
    from app import notify as N
    with request.app.state.Session() as db:
        runners = db.scalars(select(Runner).where(Runner.user_id == user.id, Runner.revoked_at.is_(None))).all()
        return {"approvals": N.waiting_count(db, user.id), "unread": N.unread_count(db, user.id),
                "online": any(S.runner_online(r) for r in runners), "paired": bool(runners)}


def error_page(request, status: int, detail: str):
    """Shown instead of a raw error when a person's click or form is refused."""
    user = None
    try:
        with request.app.state.Session() as db:
            user = auth.current_user(request, db)
            if user:
                db.expunge(user)
    except Exception:
        user = None
    text = {404: "That page doesn't exist, or it isn't yours.", 403: "You don't have access to that."}.get(status, "")
    resp = page(request, "error.html", user=user, status=status,
                detail=detail if detail not in ("Not Found", "Forbidden") else "", text=text)
    resp.status_code = status
    return resp


def page(request, name, **ctx):
    if ctx.get("user") is not None and "nav" not in ctx:
        ctx["nav"] = nav_info(request, ctx["user"])
    ctx.setdefault("active", request.url.path.strip("/").split("/")[0] or "home")
    return templates.TemplateResponse(request, name, ctx)


def back(url: str):
    return RedirectResponse(url, status_code=303)


def safe_next(next_url: str) -> str:
    """Only go back to a page of this app after sign-in (never another site)."""
    return next_url if next_url.startswith("/") and not next_url.startswith(("//", "/\\")) else "/"


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = ""):
    return page(request, "login.html", error="", next=safe_next(next))


@router.post("/login")
def login(request: Request, email: str = Form(...), password: str = Form(...), next: str = Form(""),
          db: Session = Depends(get_db)):
    token = auth.login(db, email, password)
    if not token:
        return page(request, "login.html", error="Wrong email or password", next=safe_next(next))
    resp = back(safe_next(next))
    resp.set_cookie(auth.COOKIE, token, httponly=True, samesite="lax")
    return resp


@router.get("/logout")
def logout():
    resp = back("/login")
    resp.delete_cookie(auth.COOKIE)
    return resp


@router.get("/", response_class=HTMLResponse)
def home(request: Request, user=Depends(user_dep), db: Session = Depends(get_db)):
    from datetime import timedelta
    from app.models import WorkflowRun, Workflow
    runs = db.scalars(select(Run).where(Run.owner_id == user.id).order_by(Run.id.desc()).limit(200)).all()
    today = S.utcnow() - timedelta(hours=24)
    stats = {"approvals": 0, "running": sum(r.status in ("queued", "running") for r in runs),
             "waiting": sum(r.status == "waiting_reply" for r in runs),
             "done": sum(r.status == "done" and r.finished_at and r.finished_at > today for r in runs)}
    pending = pending_actions(db, user)
    wf_waiting = db.scalars(select(WorkflowRun).where(WorkflowRun.owner_id == user.id,
                                                      WorkflowRun.status == "waiting_approval")).all()
    stuck = [r for r in runs if r.status == "interrupted"
             or (r.status == "failed" and r.finished_at and r.finished_at > today and not r.workflow_run_id)]
    stats["approvals"] = len(pending) + len(wf_waiting)
    recent = [r for r in runs][:12]
    wf_names = {w.id: w.name for w in db.scalars(select(Workflow).where(Workflow.owner_id == user.id))}
    from app.triggers import app_tz
    from datetime import datetime
    return page(request, "home.html", user=user, stats=stats, now_hour=datetime.now(app_tz()).hour, pending=pending, wf_waiting=wf_waiting,
                wf_names=wf_names, stuck=stuck, recent=recent, titles={r.id: S.run_title(db, r) for r in runs[:200]},
                labels={r.id: S.waiting_label(db, r) for r in recent + stuck})


TOOL_TAGS = {"gmail.send_message": "Customer email", "gmail.reply": "Customer email",
             "sf.update_opportunity": "Salesforce change"}


def pending_actions(db, user, status: str = "pending", limit: int = 100) -> list[dict]:
    rows = db.scalars(select(Action).join(Run, Run.id == Action.run_id).where(
        Run.owner_id == user.id, Action.status == status).order_by(Action.id.desc()).limit(limit)).all()
    out = []
    for a in rows:
        run = db.get(Run, a.run_id)
        out.append(dict(a=a, run=run, title=S.run_title(db, run), account=S.account_of(run),
                        tag=TOOL_TAGS.get(a.tool, ""), info=BY_ID.get(a.tool),
                        payload=a.approved_payload or a.proposed_payload))
    return out


@router.get("/approvals", response_class=HTMLResponse)
def approvals(request: Request, show: str = "waiting", user=Depends(user_dep), db: Session = Depends(get_db)):
    from app.models import WorkflowRun, Workflow
    wf_waiting = db.scalars(select(WorkflowRun).where(WorkflowRun.owner_id == user.id,
                                                      WorkflowRun.status == "waiting_approval")).all()
    if show == "proposals":
        items = pending_actions(db, user, "proposal")
    elif show == "decided":
        items = [x for st in ("done", "approved", "executing", "rejected", "check_manually")
                 for x in pending_actions(db, user, st, 30)]
        items.sort(key=lambda x: x["a"].decided_at or x["a"].created_at, reverse=True)
    else:
        items = pending_actions(db, user)
    wf_names = {w.id: w.name for w in db.scalars(select(Workflow).where(Workflow.owner_id == user.id))}
    return page(request, "approvals.html", user=user, items=items, show=show, wf_waiting=wf_waiting,
                wf_names=wf_names, counts={"waiting": len(pending_actions(db, user)) + len(wf_waiting),
                                           "proposals": len(pending_actions(db, user, "proposal"))})


@router.get("/runs", response_class=HTMLResponse)
def runs_page(request: Request, status: str = "", user=Depends(user_dep), db: Session = Depends(get_db)):
    q = select(Run).where(Run.owner_id == user.id)
    if status:
        q = q.where(Run.status == status)
    runs = db.scalars(q.order_by(Run.id.desc()).limit(100)).all()
    return page(request, "runs.html", user=user, runs=runs, status=status,
                titles={r.id: S.run_title(db, r) for r in runs}, labels={r.id: S.waiting_label(db, r) for r in runs})


@router.get("/tasks", response_class=HTMLResponse)
def tasks_page(request: Request, pick: int = 0, user=Depends(user_dep), db: Session = Depends(get_db)):
    from app import library as L
    from app.models import Trigger
    tasks = db.scalars(select(Task).where(Task.owner_id == user.id).order_by(Task.name)).all()
    trig = {}
    for t in db.scalars(select(Trigger).where(Trigger.owner_id == user.id, Trigger.target_type == "task")):
        trig[t.target_id] = trig.get(t.target_id, 0) + 1
    last = {}
    for r in db.scalars(select(Run).where(Run.owner_id == user.id, Run.workflow_run_id.is_(None))
                        .order_by(Run.id.desc()).limit(500)):
        last.setdefault(r.task_id, r)
    return page(request, "tasks.html", user=user, tasks=tasks, accounts=S.user_accounts(db, user.id),
                triggers=trig, published={t.id: L.published_for(db, "task", t.id) for t in tasks},
                last=last, selected=pick or None)


@router.post("/tasks/run")
async def run_picked_task(request: Request, user=Depends(user_dep), db: Session = Depends(get_db)):
    """The run bar: the task comes from the dropdown."""
    form = await request.form()
    try:
        task_id = int(form.get("id", ""))
    except ValueError:
        raise HTTPException(400, "Choose a task")
    inputs = {k.removeprefix("in_"): v for k, v in form.items() if k.startswith("in_")}
    runs = [S.create_run(db, user, task_id, i) for i in S.for_each_account(db, user, inputs)]
    return back(f"/runs/{runs[0].id}" if len(runs) == 1 else "/runs")


@router.get("/notifications", response_class=HTMLResponse)
def notifications_page(request: Request, user=Depends(user_dep), db: Session = Depends(get_db)):
    from app.models import Notification
    rows = db.scalars(select(Notification).where(Notification.user_id == user.id)
                      .order_by(Notification.id.desc()).limit(100)).all()
    resp = page(request, "notifications.html", user=user, rows=rows)
    from app import notify as N
    N.mark_all_read(db, user.id)
    return resp


@router.post("/tasks/{task_id}/run")
async def run_task(task_id: int, request: Request, user=Depends(user_dep), db: Session = Depends(get_db)):
    form = await request.form()
    inputs = {k.removeprefix("in_"): v for k, v in form.items() if k.startswith("in_")}
    run = S.create_run(db, user, task_id, inputs)
    return back(f"/runs/{run.id}")


def run_context(db, user, run_id):
    run = S.own_run(db, user.id, run_id)
    steps = db.scalars(select(RunStep).where(RunStep.run_id == run.id).order_by(RunStep.id)).all()
    actions = db.scalars(select(Action).where(Action.run_id == run.id).order_by(Action.id)).all()
    from app import library as L
    return dict(user=user, run=run, steps=steps, actions=actions, label=S.waiting_label(db, run),
                task=S.run_task(db, run), feedback=L.feedback_for(db, user, run=run), tags=TOOL_TAGS)


@router.get("/runs/{run_id}", response_class=HTMLResponse)
def run_page(run_id: int, request: Request, user=Depends(user_dep), db: Session = Depends(get_db)):
    return page(request, "run.html", **run_context(db, user, run_id))


@router.get("/runs/{run_id}/timeline", response_class=HTMLResponse)
def run_timeline(run_id: int, request: Request, user=Depends(user_dep), db: Session = Depends(get_db)):
    return page(request, "_timeline.html", **run_context(db, user, run_id))


@router.post("/actions/{action_id}/decide")
async def decide(action_id: int, request: Request, user=Depends(user_dep), db: Session = Depends(get_db)):
    form = await request.form()
    decision, payload, comment = form.get("decision", ""), form.get("payload", ""), form.get("comment", "")
    action = db.get(Action, action_id)
    if not action:
        raise HTTPException(404)
    edited = None
    if decision == "approve" and payload.strip():
        try:
            edited = json.loads(payload)
        except json.JSONDecodeError:
            raise HTTPException(400, "The edited action is not valid JSON")
    elif decision == "approve" and any(k.startswith(("f__", "j__")) for k in form.keys()):
        # The form shows each field on its own; text fields come back as text, others as JSON.
        edited = dict(action.proposed_payload)
        for k, v in form.items():
            if k.startswith("f__"):
                edited[k[3:]] = v.replace("\r\n", "\n")  # browsers send text boxes with \r\n line breaks
            elif k.startswith("j__"):
                try:
                    edited[k[3:]] = json.loads(v)
                except json.JSONDecodeError:
                    raise HTTPException(400, f"'{k[3:]}' is not valid JSON")
        if set(edited) != set(action.proposed_payload):
            raise HTTPException(400, "Fields can be edited, not added or removed")
    S.decide_action(db, user, action_id, decision == "approve", edited, comment)
    return back(safe_next(form.get("next", "")) if form.get("next") else f"/runs/{action.run_id}")


@router.post("/runs/{run_id}/feedback")
async def run_feedback(run_id: int, request: Request, user=Depends(user_dep), db: Session = Depends(get_db)):
    from app import library as L
    L.save_feedback(db, user, dict(await request.form()), run=S.own_run(db, user.id, run_id))
    return back(f"/runs/{run_id}")


@router.post("/runs/{run_id}/note")
def note(run_id: int, text: str = Form(...), user=Depends(user_dep), db: Session = Depends(get_db)):
    S.add_note(db, user, S.own_run(db, user.id, run_id), text)
    return back(f"/runs/{run_id}")


@router.post("/runs/{run_id}/cancel")
def cancel(run_id: int, user=Depends(user_dep), db: Session = Depends(get_db)):
    S.cancel_run(db, user, S.own_run(db, user.id, run_id))
    return back(f"/runs/{run_id}")


@router.post("/runs/{run_id}/resume")
def resume(run_id: int, user=Depends(user_dep), db: Session = Depends(get_db)):
    S.resume_interrupted(db, user, S.own_run(db, user.id, run_id))
    return back(f"/runs/{run_id}")


@router.get("/settings", response_class=HTMLResponse)
def settings(request: Request, code: str = "", error: str = "", saved: str = "", user=Depends(user_dep), db: Session = Depends(get_db)):
    runners = db.scalars(select(Runner).where(Runner.user_id == user.id).order_by(Runner.id)).all()
    mine = S.user_defaults(db, user.id)
    defaults = [(t, mine.get(t.id, "approval")) for t in TOOLS if not t.always_on]
    tokens = db.scalars(select(ApiToken).where(ApiToken.user_id == user.id, ApiToken.kind.in_(("laptop", "refresh")),
                                               ApiToken.revoked_at.is_(None)).order_by(ApiToken.id)).all()
    from app.triggers import minutes_setting
    return page(request, "settings.html", user=user, runners=runners, code=code, base=base_url(request), error=error, saved=saved,
                checks={"email": minutes_setting("EMAIL_CHECK_MINUTES"), "reply": minutes_setting("REPLY_CHECK_MINUTES")},
                connections=[t for t in tokens if not t.expires_at or t.expires_at > S.utcnow()],
                online={r.id: S.runner_online(r) for r in runners}, defaults=defaults, levels=LEVELS,
                accounts=db.scalars(select(Account).where(Account.user_id == user.id)).all())


@router.post("/settings/notifications")
def notification_settings(notify_mac: str = Form(""), notify_chat_space: str = Form(""),
                          user=Depends(user_dep), db: Session = Depends(get_db)):
    import re
    space = notify_chat_space.strip()
    if space and not re.match(r"^spaces/[A-Za-z0-9_-]+$", space):
        return back("/settings?error=The Chat space looks like spaces/AAAA... (see Settings help)")
    u = db.get(type(user), user.id)
    u.notify_mac, u.notify_chat_space = bool(notify_mac), space
    db.commit()
    return back("/settings?saved=notifications#notifications")


@router.post("/settings/pair")
def new_code(user=Depends(user_dep), db: Session = Depends(get_db)):
    return back(f"/settings?code={S.new_pairing_code(db, user)}")


@router.post("/settings/runners/{runner_id}/revoke")
def revoke(runner_id: int, user=Depends(user_dep), db: Session = Depends(get_db)):
    S.revoke_runner(db, user, runner_id)
    return back("/settings")


@router.post("/settings/accounts")
def add_account(name: str = Form(...), user=Depends(user_dep), db: Session = Depends(get_db)):
    if not user.is_admin:
        raise HTTPException(403, "Only an admin can change accounts")
    if name.strip() and name.strip() not in S.user_accounts(db, user.id):
        db.add(Account(user_id=user.id, name=name.strip()))
        db.commit()
    return back("/settings")


@router.post("/settings/tools")
def set_tool(tool: str = Form(...), level: str = Form(...), user=Depends(user_dep), db: Session = Depends(get_db)):
    if not user.is_admin:
        raise HTTPException(403, "Only an admin can change tool access")
    if level not in LEVELS or tool not in BY_ID:
        raise HTTPException(400)
    d = db.get(ToolDefault, (user.id, tool))
    if d:
        d.level = level
    else:
        db.add(ToolDefault(user_id=user.id, tool=tool, level=level))
    db.commit()
    return back("/settings")


@router.post("/settings/connections/{token_id}/revoke")
def revoke_connection(token_id: int, user=Depends(user_dep), db: Session = Depends(get_db)):
    """Disconnect Claude: a laptop's token, or a claude.ai sign-in (all its tokens)."""
    t = db.get(ApiToken, token_id)
    if not t or t.user_id != user.id:
        raise HTTPException(404)
    same = [t] if t.kind == "laptop" else db.scalars(select(ApiToken).where(
        ApiToken.user_id == user.id, ApiToken.client_id == t.client_id, ApiToken.revoked_at.is_(None))).all()
    for x in same:
        x.revoked_at = S.utcnow()
    db.commit()
    return back("/settings")
