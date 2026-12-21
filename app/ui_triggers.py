"""Trigger screens and the webhook endpoint."""
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import services as S, triggers as T
from app.models import Run, Task, Trigger, Workflow, WorkflowRun
from app.runner_api import get_db
from app.ui import back, base_url, page, user_dep
from shared import events as E

router = APIRouter()


def _targets(db, user):
    tasks = db.scalars(select(Task).where(Task.owner_id == user.id).order_by(Task.name)).all()
    wfs = db.scalars(select(Workflow).where(Workflow.owner_id == user.id).order_by(Workflow.name)).all()
    return ([dict(key=f"task:{t.id}", name=t.name, kind="Task", fields=t.input_fields) for t in tasks]
            + [dict(key=f"workflow:{w.id}", name=w.name, kind="Workflow", fields=w.input_fields) for w in wfs])


def _page(request, db, user, error="", form=None, secret="", secret_for=None, edit=None):
    rows = db.scalars(select(Trigger).where(Trigger.owner_id == user.id).order_by(Trigger.id)).all()
    recent = {}
    for t in rows:
        runs = db.scalars(select(Run).where(Run.trigger_id == t.id).order_by(Run.id.desc()).limit(3)).all()
        wrs = db.scalars(select(WorkflowRun).where(WorkflowRun.trigger_id == t.id)
                         .order_by(WorkflowRun.id.desc()).limit(3)).all()
        recent[t.id] = [(f"/runs/{r.id}", f"Run #{r.id}", r.status) for r in runs] + \
                       [(f"/workflow-runs/{w.id}", f"Workflow run #{w.id}", w.status) for w in wrs]
    import json
    return page(request, "triggers.html", user=user, rows=rows, error=error, form=form or {}, secret=secret,
                secret_for=secret_for, base=base_url(request), describe=T.describe, recent=recent,
                names={t.id: T.target_name(db, t) for t in rows}, edit=edit,
                targets_json=json.dumps(_targets(db, user)).replace("<", "\\u003c"),
                accounts=S.user_accounts(db, user.id), weekdays=T.WEEKDAYS, tz=str(T.app_tz()),
                email_minutes=T.minutes_setting("EMAIL_CHECK_MINUTES"),
                event_minutes=T.minutes_setting("EVENT_CHECK_MINUTES"),
                events_json=json.dumps(E.for_screens()).replace("<", "\\u003c"))


@router.get("/triggers", response_class=HTMLResponse)
def triggers_page(request: Request, target: str = "", edit: int = 0, user=Depends(user_dep),
                  db: Session = Depends(get_db)):
    t = T.own(db, user, edit) if edit else None
    form = {"target": target} if target else {}
    if t:
        form = {"target": f"{t.target_type}:{t.target_id}", "kind": t.kind, "name": t.name,
                "each_account": t.each_account, **(t.config or {}),
                **{f"in_{k}": v for k, v in (t.inputs or {}).items()}}
    return _page(request, db, user, form=form, edit=t)


@router.post("/triggers/save")
async def trigger_save(request: Request, user=Depends(user_dep), db: Session = Depends(get_db)):
    f = dict(await request.form())
    t = T.own(db, user, int(f["trigger_id"])) if f.get("trigger_id") else None
    try:
        t, secret = T.save(db, user, t, f)
    except HTTPException as e:
        if e.status_code != 400:
            raise
        return _page(request, db, user, error=e.detail, form=f, edit=t)
    if secret:
        return _page(request, db, user, secret=secret, secret_for=t.id)
    return back("/triggers")


@router.post("/triggers/{trigger_id}/toggle")
def trigger_toggle(trigger_id: int, user=Depends(user_dep), db: Session = Depends(get_db)):
    t = T.own(db, user, trigger_id)
    t.enabled = not t.enabled
    if t.enabled and t.kind == "schedule":
        t.next_at = T.next_time(t.config, S.utcnow())
    db.commit()
    return back("/triggers")


@router.post("/triggers/{trigger_id}/delete")
def trigger_delete(trigger_id: int, user=Depends(user_dep), db: Session = Depends(get_db)):
    from app.models import TriggerSeen
    t = T.own(db, user, trigger_id)
    for s in db.scalars(select(TriggerSeen).where(TriggerSeen.trigger_id == t.id)):
        db.delete(s)
    db.delete(t)
    db.commit()
    return back("/triggers")


@router.post("/triggers/{trigger_id}/run-now")
def trigger_run_now(trigger_id: int, user=Depends(user_dep), db: Session = Depends(get_db)):
    t = T.own(db, user, trigger_id)
    if t.kind == "email":
        raise HTTPException(400, "Email triggers start from emails")
    links = T.fire(db, t)
    return back(links[0] if len(links) == 1 else "/triggers")


@router.post("/triggers/{trigger_id}/new-link")
def trigger_new_link(trigger_id: int, request: Request, user=Depends(user_dep), db: Session = Depends(get_db)):
    t = T.own(db, user, trigger_id)
    if t.kind != "webhook":
        raise HTTPException(400)
    return _page(request, db, user, secret=T.new_secret(db, t), secret_for=t.id)


@router.post("/hooks/{secret}")
async def webhook(secret: str, request: Request, db: Session = Depends(get_db)):
    """Another system starts a trigger: POST JSON (fields become {{webhook.<field>}})."""
    try:
        body = await request.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        raise HTTPException(400, "Send a JSON object")
    return {"started": T.webhook(db, secret, body)}
