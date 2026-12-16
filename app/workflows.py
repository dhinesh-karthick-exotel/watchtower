"""Workflows: steps that run in order, each with only the tools it needs.

Step types
  task       run one of my tasks; inputs can use the workflow input and earlier step outputs;
             "tools" (optional) narrows the task's tools for this step only
  tool       call one tool once with a fixed input (a small run whose only tool is this one,
             so approvals and permission levels work exactly as in a task)
  condition  compare two values and go to one step or another
  approval   pause until I approve or reject
  wait       pause for some hours

Earlier values are used with placeholders, e.g. {{input.account}} or {{steps.s1.output}}.
Placeholders are plain text substitution, never code. A step's output reaches the next task as input
data, so the "text from outside is data, not instructions" rule still holds.

The app only moves the workflow forward and creates runs; the laptop runner does the work.
"""
import json
import re
from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import services as S
from app.db import utcnow
from app.models import Run, Task, User, Workflow, WorkflowRun
from app.notify import notify
from shared.catalog import BY_ID

STEP_TYPES = ("task", "tool", "condition", "approval", "wait")
OPS = ("equals", "not_equals", "contains", "not_contains", "greater_than", "less_than", "is_empty", "not_empty")
NO_TOOL_STEP = {"wait_for_reply", "knowledge.search"}  # only make sense inside a task
MAX_STEPS = 30
MAX_EXECUTED = 60  # a condition can loop back; stop a workflow run that goes round too often
MAX_WAIT_HOURS = 24 * 30
TOOL_STEP_MODEL = "claude-haiku-5-5"
STEP_ID = re.compile(r"^[a-z0-9_]{1,20}$")
REF = re.compile(r"\{\{\s*(input|steps)\.([A-Za-z0-9_]+)(?:\.(output|status))?\s*\}\}")
ENDED = ("done", "failed", "rejected", "cancelled")


# ---------- checking a workflow before it is saved ----------

def _bad(msg: str):
    raise HTTPException(400, msg)


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)


def _check_refs(text: str, label: str, input_fields: list, step_ids: set):
    for kind, name, _ in REF.findall(text):
        if kind == "input" and name not in input_fields:
            _bad(f"{label}: {{{{input.{name}}}}} is not a workflow input")
        if kind == "steps" and name not in step_ids:
            _bad(f"{label}: {{{{steps.{name}}}}} is not a step")


def _target(value, ids: set, label: str) -> str:
    value = (value or "next").strip()
    if value not in ("next", "end") and value not in ids:
        _bad(f"{label}: go to '{value}' is not a step")
    return value


def clean(db: Session, user: User, input_fields: list, steps: list) -> list:
    """Check every step against what this user owns and return the cleaned list."""
    if not isinstance(steps, list) or not steps:
        _bad("Add at least one step")
    if len(steps) > MAX_STEPS:
        _bad(f"A workflow can have at most {MAX_STEPS} steps")
    ids = [str((s or {}).get("id") or f"s{i + 1}").strip() for i, s in enumerate(steps)]
    for sid in ids:
        if not STEP_ID.match(sid):
            _bad(f"Step id '{sid}' must be lowercase letters, numbers or _")
    if len(set(ids)) != len(ids):
        _bad("Step ids must be different")
    idset = set(ids)
    out = []
    for i, (sid, s) in enumerate(zip(ids, steps)):
        if not isinstance(s, dict):
            _bad("Bad step")
        typ = s.get("type")
        label = f"Step {i + 1} ({sid})"
        if typ not in STEP_TYPES:
            _bad(f"{label}: unknown step type")
        step = {"id": sid, "type": typ, "name": str(s.get("name") or "").strip()[:200] or typ.title(),
                "next": _target(s.get("next"), idset, label)}
        if typ == "task":
            try:
                task = db.get(Task, int(s.get("task_id")))
            except (TypeError, ValueError):
                task = None
            if not task or task.owner_id != user.id:
                _bad(f"{label}: choose one of your tasks")
            inputs = s.get("inputs") or {}
            if not isinstance(inputs, dict) or any(k not in task.input_fields for k in inputs):
                _bad(f"{label}: inputs must be fields of the task ({', '.join(task.input_fields)})")
            tools = s.get("tools") or []
            if not isinstance(tools, list) or any(t not in (task.tool_levels or {}) for t in tools):
                _bad(f"{label}: a step can only use tools its task already has")
            step.update(task_id=task.id, inputs={k: str(v) for k, v in inputs.items()}, tools=list(tools))
        elif typ == "tool":
            tool = s.get("tool")
            info = BY_ID.get(tool)
            if not info or info.always_on or tool in NO_TOOL_STEP:
                _bad(f"{label}: choose a tool")
            inp = s.get("input") or {}
            if isinstance(inp, str):
                try:
                    inp = json.loads(inp or "{}")
                except json.JSONDecodeError:
                    _bad(f"{label}: the tool input must be JSON")
            if not isinstance(inp, dict):
                _bad(f"{label}: the tool input must be a JSON object")
            step.update(tool=tool, input=inp)
        elif typ == "condition":
            op = s.get("op")
            if op not in OPS:
                _bad(f"{label}: choose a comparison")
            step.update(left=str(s.get("left") or ""), op=op, right=str(s.get("right") or ""),
                        then=_target(s.get("then"), idset, label), otherwise=_target(s.get("otherwise"), idset, label))
            if not step["left"].strip():
                _bad(f"{label}: say what to check")
        elif typ == "approval":
            step["message"] = str(s.get("message") or "").strip()
            if not step["message"]:
                _bad(f"{label}: write what you are approving")
        elif typ == "wait":
            try:
                hours = float(s.get("hours"))
            except (TypeError, ValueError):
                hours = -1
            if not 0 < hours <= MAX_WAIT_HOURS:
                _bad(f"{label}: wait between 0 and {MAX_WAIT_HOURS} hours")
            step["hours"] = hours
        for text in _strings({k: v for k, v in step.items() if k not in ("id", "type", "next")}):
            _check_refs(text, label, input_fields, idset)
        out.append(step)
    return out


def save(db: Session, user: User, wf: Workflow | None, name: str, description: str,
         input_fields: str, steps: list) -> Workflow:
    if wf is not None and wf.owner_id != user.id:
        raise HTTPException(404)
    name = (name or "").strip()
    if not name:
        _bad("The workflow needs a name")
    fields = [x.strip() for x in (input_fields or "").split(",") if x.strip()]
    if any(not re.match(r"^[A-Za-z0-9_]+$", f) for f in fields):
        _bad("Input fields can only use letters, numbers and _")
    cleaned = clean(db, user, fields, steps)
    wf = wf or Workflow(owner_id=user.id)
    wf.name, wf.description, wf.input_fields, wf.steps = name[:200], description or "", fields, cleaned
    wf.updated_at = utcnow()
    db.add(wf)
    db.commit()
    return wf


def own_workflow(db: Session, user: User, wf_id: int) -> Workflow:
    wf = db.get(Workflow, wf_id)
    if not wf or wf.owner_id != user.id:
        raise HTTPException(404)
    return wf


def own_wrun(db: Session, user: User, wr_id: int) -> WorkflowRun:
    wr = db.get(WorkflowRun, wr_id)
    if not wr or wr.owner_id != user.id:
        raise HTTPException(404)
    return wr


# ---------- placeholders and conditions ----------

def _as_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, dict) and set(value) == {"text"}:
        return str(value["text"])
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, default=str)


def render(text: str, wr: WorkflowRun) -> str:
    def one(m):
        kind, name, part = m.group(1), m.group(2), m.group(3) or "output"
        if kind == "input":
            return _as_text(wr.input.get(name))
        return _as_text((wr.results.get(name) or {}).get(part))
    return REF.sub(one, text)


def render_all(value, wr: WorkflowRun):
    if isinstance(value, str):
        return render(value, wr)
    if isinstance(value, dict):
        return {k: render_all(v, wr) for k, v in value.items()}
    if isinstance(value, list):
        return [render_all(v, wr) for v in value]
    return value


def _number(s: str):
    try:
        return float(s.strip().replace(",", ""))
    except ValueError:
        return None


def compare(left: str, op: str, right: str) -> bool:
    lt, rt = left.strip().lower(), right.strip().lower()
    if op == "equals":
        return lt == rt
    if op == "not_equals":
        return lt != rt
    if op == "contains":
        return rt in lt
    if op == "not_contains":
        return rt not in lt
    if op == "is_empty":
        return lt == ""
    if op == "not_empty":
        return lt != ""
    a, b = _number(left), _number(right)
    if a is None or b is None:
        return False  # not numbers: a number comparison can't be true
    return a > b if op == "greater_than" else a < b


# ---------- running ----------

def _set(wr: WorkflowRun, sid: str, **fields):
    wr.results = {**wr.results, sid: {**(wr.results.get(sid) or {}), **fields}}


def _finish(wr: WorkflowRun, status: str, error: str = ""):
    wr.status, wr.error, wr.current, wr.finished_at, wr.resume_at = status, error, None, utcnow(), None



def _go(wr: WorkflowRun, step: dict, target: str):
    if target == "end":
        wr.current = None
        return
    if target == "next":
        ids = [s["id"] for s in wr.steps]
        i = ids.index(step["id"]) + 1
        wr.current = ids[i] if i < len(ids) else None
        return
    wr.current = target


def tool_step_task(spec: dict) -> Task:
    """An unsaved task for a tool step: one tool, called once with the given input."""
    return Task(id=0, name=f"Workflow step: {spec['tool']}", mode="simple", provider="claude",
                model=TOOL_STEP_MODEL, max_turns=4, max_budget_usd=0.5, skill_ids=[], knowledge_ids=[],
                goal="Call your one tool once and report its result.",
                instructions=("Call your one available tool exactly once, with exactly the JSON object in the "
                              "input field tool_input as its input. Do not change, add or remove any value. "
                              "Then reply with the tool's result as it is. If the call is denied or rejected, "
                              "say so and stop."),
                output_format="The tool's result.", done_when="The tool was called once.",
                tool_levels={spec["tool"]: ""}, input_fields=["tool_input"])


def start(db: Session, user: User, wf: Workflow, inputs: dict) -> WorkflowRun:
    inputs = {f: str(inputs.get(f, "")) for f in wf.input_fields}
    if inputs.get("account") and inputs["account"] not in S.user_accounts(db, user.id):
        raise HTTPException(403, f"'{inputs['account']}' is not in your account list")
    wr = WorkflowRun(owner_id=user.id, workflow_id=wf.id, steps=wf.steps, input=inputs,
                     current=wf.steps[0]["id"] if wf.steps else None)
    db.add(wr)
    db.commit()
    advance(db, wr)
    return wr


def advance(db: Session, wr: WorkflowRun):
    """Move forward until a step has to wait (a run, an approval, a timer) or the workflow ends."""
    by_id = {s["id"]: s for s in wr.steps}
    while wr.status == "running":
        if wr.current is None:
            _finish(wr, "done")
            break
        step = by_id[wr.current]
        wr.executed += 1
        if wr.executed > MAX_EXECUTED:
            _finish(wr, "failed", f"Stopped after {MAX_EXECUTED} steps (a condition may be looping)")
            break
        typ = step["type"]
        _set(wr, step["id"], status="running", output=None, run_id=None, started_at=utcnow().isoformat())
        if typ in ("task", "tool"):
            if typ == "task":
                run = Run(owner_id=wr.owner_id, task_id=step["task_id"], input=render_all(step["inputs"], wr),
                          spec={"tools": step["tools"]} if step["tools"] else None)
            else:
                spec = {"tool": step["tool"], "input": render_all(step["input"], wr)}
                run = Run(owner_id=wr.owner_id, task_id=None, input={"tool_input": spec["input"]},
                          spec={"tool_step": spec})
            account = run.input.get("account") if isinstance(run.input, dict) else None
            if account and account not in S.user_accounts(db, wr.owner_id):
                _set(wr, step["id"], status="failed", output=f"'{account}' is not in your account list")
                _finish(wr, "failed", f"{step['name']}: '{account}' is not in your account list")
                break
            run.workflow_run_id, run.step_id, run.resume = wr.id, step["id"], {"kind": "start"}
            db.add(run)
            db.flush()
            _set(wr, step["id"], run_id=run.id)
            wr.status = "waiting_step"
        elif typ == "condition":
            ok = compare(render(step["left"], wr), step["op"], render(step["right"], wr))
            _set(wr, step["id"], status="done", output="yes" if ok else "no")
            _go(wr, step, step["then"] if ok else step["otherwise"])
        elif typ == "approval":
            _set(wr, step["id"], status="waiting", message=render(step["message"], wr))
            wr.status = "waiting_approval"
            db.commit()
            notify(db, wr.owner_id, "approval", f"Approval needed: {step['name']}",
                   render(step["message"], wr)[:300], f"/workflow-runs/{wr.id}")
        elif typ == "wait":
            wr.resume_at = utcnow() + timedelta(hours=step["hours"])
            _set(wr, step["id"], status="waiting", until=wr.resume_at.isoformat())
            wr.status = "waiting_time"
    db.commit()
    if wr.status == "failed":
        _failed_note(db, wr)


def _failed_note(db: Session, wr: WorkflowRun):
    wf = db.get(Workflow, wr.workflow_id)
    notify(db, wr.owner_id, "failed", f"Workflow failed: {wf.name if wf else wr.workflow_id}", wr.error[:300],
           f"/workflow-runs/{wr.id}")


def on_run_finished(db: Session, run: Run):
    """Called when a run ends (done, failed or cancelled). Moves its workflow on."""
    if not run.workflow_run_id:
        return
    wr = db.get(WorkflowRun, run.workflow_run_id)
    if not wr or wr.status != "waiting_step" or wr.current != run.step_id:
        return
    step = next(s for s in wr.steps if s["id"] == run.step_id)
    _set(wr, step["id"], status=run.status, output=run.output, run_id=run.id)
    if run.status == "done":
        wr.status = "running"
        _go(wr, step, step["next"])
        advance(db, wr)
    else:
        _finish(wr, "failed" if run.status == "failed" else "cancelled",
                f"{step['name']}: the run {run.status}" + (f" ({run.error})" if run.error else ""))
        db.commit()
        if wr.status == "failed":
            _failed_note(db, wr)


def decide(db: Session, user: User, wr: WorkflowRun, approve: bool, comment: str = ""):
    if wr.status != "waiting_approval":
        raise HTTPException(409, "Nothing is waiting for approval")
    step = next(s for s in wr.steps if s["id"] == wr.current)
    _set(wr, step["id"], status="approved" if approve else "rejected", output=comment or None,
         decided_by=user.name)
    if approve:
        wr.status = "running"
        _go(wr, step, step["next"])
        advance(db, wr)
    else:
        _finish(wr, "rejected", f"{step['name']}: rejected by {user.name}")
        db.commit()


def cancel(db: Session, user: User, wr: WorkflowRun):
    if wr.status in ENDED:
        return
    running = db.scalars(select(Run).where(Run.workflow_run_id == wr.id,
                                           Run.status.notin_(("done", "failed", "cancelled")))).all()
    _finish(wr, "cancelled", f"Cancelled by {user.name}")
    db.commit()
    for r in running:
        S.cancel_run(db, user, r)


def tick(db: Session) -> int:
    """Called by the scheduler: wake workflow runs whose wait step is over."""
    due = db.scalars(select(WorkflowRun).where(WorkflowRun.status == "waiting_time",
                                               WorkflowRun.resume_at <= utcnow())).all()
    for wr in due:
        step = next(s for s in wr.steps if s["id"] == wr.current)
        _set(wr, step["id"], status="done")
        wr.status, wr.resume_at = "running", None
        _go(wr, step, step["next"])
        advance(db, wr)
    return len(due)
