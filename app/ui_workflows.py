"""Workflow screens: list and start, step editor, and the page for one workflow run."""
import json

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import services as S, workflows as W
from app.models import Run, Task, Workflow, WorkflowRun
from app.runner_api import get_db
from app.ui import back, page, user_dep
from shared.catalog import TOOLS

router = APIRouter()


@router.get("/workflows", response_class=HTMLResponse)
def workflows_home(request: Request, error: str = "", pick: int = 0, user=Depends(user_dep),
                   db: Session = Depends(get_db)):
    wfs = db.scalars(select(Workflow).where(Workflow.owner_id == user.id).order_by(Workflow.id)).all()
    wruns = db.scalars(select(WorkflowRun).where(WorkflowRun.owner_id == user.id)
                       .order_by(WorkflowRun.id.desc()).limit(50)).all()
    from app import library as L
    from app.models import Trigger
    trig = {}
    for t in db.scalars(select(Trigger).where(Trigger.owner_id == user.id, Trigger.target_type == "workflow")):
        trig[t.target_id] = trig.get(t.target_id, 0) + 1
    last = {}
    for r in wruns:
        last.setdefault(r.workflow_id, r)
    return page(request, "workflows.html", user=user, workflows=wfs, wruns=wruns, error=error, last=last,
                selected=pick or None,
                names={w.id: w.name for w in wfs}, accounts=S.user_accounts(db, user.id), triggers=trig,
                published={w.id: L.published_for(db, "workflow", w.id) for w in wfs})


def _js(value) -> str:
    """JSON that is safe inside a <script> tag."""
    return json.dumps(value).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def editor(request, db, user, wf, error="", steps=None, form=None):
    tasks = db.scalars(select(Task).where(Task.owner_id == user.id).order_by(Task.id)).all()
    tools = [dict(id=t.id, kind=t.kind, group=t.group, label=t.description.rstrip(".")) for t in TOOLS
             if not t.always_on and t.id not in W.NO_TOOL_STEP]
    from app.triggers import WEEKDAYS
    from shared import events as E
    start = (form or {}).get("start") or (wf.start_step if wf else "")
    return page(request, "workflow_edit.html", user=user, wf=wf, error=error, form=form or {},
                steps_json=_js(steps if steps is not None else (wf.steps if wf else [])),
                tasks_json=_js([dict(id=t.id, name=t.name, input_fields=t.input_fields,
                                            tools=sorted((t.tool_levels or {}).keys())) for t in tasks]),
                tools_json=_js(tools), ops_json=_js(W.OPS), events_json=_js(E.for_screens()),
                platforms_json=_js(W.platforms()), weekdays_json=_js(WEEKDAYS), start_json=_js(start))


@router.get("/workflows/new", response_class=HTMLResponse)
def workflow_new(request: Request, user=Depends(user_dep), db: Session = Depends(get_db)):
    return editor(request, db, user, None)


@router.get("/workflows/{wf_id}/edit", response_class=HTMLResponse)
def workflow_edit(wf_id: int, request: Request, user=Depends(user_dep), db: Session = Depends(get_db)):
    return editor(request, db, user, W.own_workflow(db, user, wf_id))


@router.post("/workflows/save")
def workflow_save(request: Request, workflow_id: str = Form(""), name: str = Form(""), description: str = Form(""),
                  input_fields: str = Form(""), steps_json: str = Form("[]"), auto_actions: str = Form(""),
                  start: str = Form(""),
                  user=Depends(user_dep), db: Session = Depends(get_db)):
    wf = W.own_workflow(db, user, int(workflow_id)) if workflow_id else None
    try:
        steps = json.loads(steps_json)
    except json.JSONDecodeError:
        steps = None
    form = dict(name=name, description=description, input_fields=input_fields, start=start)
    try:
        if steps is None:
            raise HTTPException(400, "The steps could not be read")
        wf = W.save(db, user, wf, name, description, input_fields, steps, start)
        wf.auto_actions = auto_actions == "on"
        db.commit()
    except HTTPException as e:
        if e.status_code != 400:
            raise
        return editor(request, db, user, wf, error=e.detail, steps=steps or [], form=form)
    return back("/workflows")


@router.post("/workflows/run")
async def workflow_run_picked(request: Request, user=Depends(user_dep), db: Session = Depends(get_db)):
    """The run bar: the workflow comes from the dropdown."""
    form = await request.form()
    try:
        wf = W.own_workflow(db, user, int(form.get("id", "")))
    except ValueError:
        raise HTTPException(400, "Choose a workflow")
    inputs = {k.removeprefix("in_"): v for k, v in form.items() if k.startswith("in_")}
    wrs = [W.start(db, user, wf, i) for i in S.for_each_account(db, user, inputs)]
    return back(f"/workflow-runs/{wrs[0].id}" if len(wrs) == 1 else "/workflows#recent")


@router.post("/workflows/{wf_id}/start")
async def workflow_start(wf_id: int, request: Request, user=Depends(user_dep), db: Session = Depends(get_db)):
    wf = W.own_workflow(db, user, wf_id)
    form = await request.form()
    wr = W.start(db, user, wf, {k.removeprefix("in_"): v for k, v in form.items() if k.startswith("in_")})
    return back(f"/workflow-runs/{wr.id}")


def wrun_context(db, user, wr_id):
    wr = W.own_wrun(db, user, wr_id)
    runs = {r.id: r for r in db.scalars(select(Run).where(Run.workflow_run_id == wr.id))}
    from app import library as L
    return dict(user=user, wr=wr, feedback=L.feedback_for(db, user, wr=wr), wf=db.get(Workflow, wr.workflow_id), runs=runs,
                labels={rid: S.waiting_label(db, r) for rid, r in runs.items()},
                text=W._as_text, task_names={t.id: t.name for t in db.scalars(
                    select(Task).where(Task.owner_id == user.id))})


@router.get("/workflow-runs/{wr_id}", response_class=HTMLResponse)
def wrun_page(wr_id: int, request: Request, user=Depends(user_dep), db: Session = Depends(get_db)):
    return page(request, "workflow_run.html", **wrun_context(db, user, wr_id))


@router.post("/workflow-runs/{wr_id}/decide")
def wrun_decide(wr_id: int, decision: str = Form(...), comment: str = Form(""),
                user=Depends(user_dep), db: Session = Depends(get_db)):
    W.decide(db, user, W.own_wrun(db, user, wr_id), decision == "approve", comment)
    return back(f"/workflow-runs/{wr_id}")


@router.post("/workflow-runs/{wr_id}/cancel")
def wrun_cancel(wr_id: int, user=Depends(user_dep), db: Session = Depends(get_db)):
    W.cancel(db, user, W.own_wrun(db, user, wr_id))
    return back(f"/workflow-runs/{wr_id}")
