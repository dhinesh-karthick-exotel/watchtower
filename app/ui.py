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


def base_url(request: Request) -> str:
    """The app's address as people reach it (set APP_PUBLIC_URL on the VM, e.g. https://watchtower.example)."""
    return (os.environ.get("APP_PUBLIC_URL") or str(request.base_url)).rstrip("/")


def user_dep(request: Request, db: Session = Depends(get_db)):
    return auth.current_user(request, db)


def page(request, name, **ctx):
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
    tasks = db.scalars(select(Task).where(Task.owner_id == user.id).order_by(Task.id)).all()
    runs = db.scalars(select(Run).where(Run.owner_id == user.id).order_by(Run.id.desc()).limit(50)).all()
    task_names = {r.id: S.run_title(db, r) for r in runs}
    return page(request, "home.html", user=user, tasks=tasks, runs=runs, task_names=task_names,
                accounts=S.user_accounts(db, user.id),
                labels={r.id: S.waiting_label(db, r) for r in runs})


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
    return dict(user=user, run=run, steps=steps, actions=actions, label=S.waiting_label(db, run),
                task=S.run_task(db, run))


@router.get("/runs/{run_id}", response_class=HTMLResponse)
def run_page(run_id: int, request: Request, user=Depends(user_dep), db: Session = Depends(get_db)):
    return page(request, "run.html", **run_context(db, user, run_id))


@router.get("/runs/{run_id}/timeline", response_class=HTMLResponse)
def run_timeline(run_id: int, request: Request, user=Depends(user_dep), db: Session = Depends(get_db)):
    return page(request, "_timeline.html", **run_context(db, user, run_id))


@router.post("/actions/{action_id}/decide")
def decide(action_id: int, decision: str = Form(...), payload: str = Form(""), comment: str = Form(""),
           user=Depends(user_dep), db: Session = Depends(get_db)):
    action = db.get(Action, action_id)
    if not action:
        raise HTTPException(404)
    edited = None
    if decision == "approve" and payload.strip():
        try:
            edited = json.loads(payload)
        except json.JSONDecodeError:
            raise HTTPException(400, "The edited action is not valid JSON")
    S.decide_action(db, user, action_id, decision == "approve", edited, comment)
    return back(f"/runs/{action.run_id}")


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
def settings(request: Request, code: str = "", user=Depends(user_dep), db: Session = Depends(get_db)):
    runners = db.scalars(select(Runner).where(Runner.user_id == user.id).order_by(Runner.id)).all()
    mine = S.user_defaults(db, user.id)
    defaults = [(t, mine.get(t.id, "approval")) for t in TOOLS if not t.always_on]
    tokens = db.scalars(select(ApiToken).where(ApiToken.user_id == user.id, ApiToken.kind.in_(("laptop", "refresh")),
                                               ApiToken.revoked_at.is_(None)).order_by(ApiToken.id)).all()
    return page(request, "settings.html", user=user, runners=runners, code=code, base=base_url(request),
                connections=[t for t in tokens if not t.expires_at or t.expires_at > S.utcnow()],
                online={r.id: S.runner_online(r) for r in runners}, defaults=defaults, levels=LEVELS,
                accounts=db.scalars(select(Account).where(Account.user_id == user.id)).all())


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
