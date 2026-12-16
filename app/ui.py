"""Web screens for slice 1: login, tasks + run now, run timeline with approvals, settings."""
import json
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import auth, services as S
from app.models import Account, Action, Run, Runner, RunStep, Task, ToolDefault
from app.runner_api import get_db
from shared.catalog import BY_ID, TOOLS
from shared.permissions import LEVELS

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.filters["pretty"] = lambda v: json.dumps(v, indent=2, ensure_ascii=False, default=str)


def user_dep(request: Request, db: Session = Depends(get_db)):
    return auth.current_user(request, db)


def page(request, name, **ctx):
    return templates.TemplateResponse(request, name, ctx)


def back(url: str):
    return RedirectResponse(url, status_code=303)


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return page(request, "login.html", error="")


@router.post("/login")
def login(request: Request, email: str = Form(...), password: str = Form(...), db: Session = Depends(get_db)):
    token = auth.login(db, email, password)
    if not token:
        return page(request, "login.html", error="Wrong email or password")
    resp = back("/")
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
    task_names = {t.id: t.name for t in tasks}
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
                task=db.get(Task, run.task_id))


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
    return page(request, "settings.html", user=user, runners=runners, code=code,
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
    if name.strip() and name.strip() not in S.user_accounts(db, user.id):
        db.add(Account(user_id=user.id, name=name.strip()))
        db.commit()
    return back("/settings")


@router.post("/settings/tools")
def set_tool(tool: str = Form(...), level: str = Form(...), user=Depends(user_dep), db: Session = Depends(get_db)):
    if level not in LEVELS or tool not in BY_ID:
        raise HTTPException(400)
    d = db.get(ToolDefault, (user.id, tool))
    if d:
        d.level = level
    else:
        db.add(ToolDefault(user_id=user.id, tool=tool, level=level))
    db.commit()
    return back("/settings")
