"""Core app logic, kept out of the HTTP layer so it is easy to test."""
import hashlib
import json
import os
import secrets
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app import knowledge
from app.notify import notify
from app.db import utcnow  # noqa: F401 (also used by the screens)
from app.models import (Account, Action, ApiToken, KnowledgeCollection, Note, PairingCode, Run, Runner, RunStep, Skill, Task,
                        ToolDefault, User)
from shared import protocol as P
from shared.catalog import BY_ID
from shared.permissions import LEVELS, effective_level

LEASE_SECONDS = 30
ONLINE_SECONDS = 30


def hash_secret(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


# ---------- pairing and runner identity ----------

def new_pairing_code(db: Session, user: User) -> str:
    code = secrets.token_hex(4).upper()  # 8 characters, shown once in the UI
    db.add(PairingCode(code_hash=hash_secret(code), user_id=user.id,
                       expires_at=utcnow() + timedelta(minutes=10)))
    db.commit()
    return code


def pair(db: Session, code: str, runner_name: str) -> P.PairOut:
    pc = db.get(PairingCode, hash_secret(code.strip().upper()))
    if not pc or pc.used_at or pc.expires_at < utcnow():
        raise HTTPException(400, "Pairing code is invalid or expired")
    pc.used_at = utcnow()
    token, chat_token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    runner = Runner(user_id=pc.user_id, name=runner_name, token_hash=hash_secret(token))
    db.add(runner)
    db.flush()
    # A second, separate token lets Claude on this laptop (desktop app, terminal) use the app as this user.
    db.add(ApiToken(user_id=pc.user_id, token_hash=hash_secret(chat_token), kind="laptop",
                    name=f"Claude on {runner_name}", runner_id=runner.id))
    db.commit()
    return P.PairOut(token=token, user_name=db.get(User, pc.user_id).name, chat_token=chat_token)


def runner_from_token(db: Session, token: str) -> Runner:
    r = db.scalar(select(Runner).where(Runner.token_hash == hash_secret(token)))
    if not r or r.revoked_at or not db.get(User, r.user_id).active:
        raise HTTPException(401, "Runner token is invalid or revoked")
    return r


def revoke_runner(db: Session, user: User, runner_id: int):
    r = db.get(Runner, runner_id)
    if not r or r.user_id != user.id:
        raise HTTPException(404)
    revoke_runner_row(db, r)


def revoke_runner_row(db: Session, r: Runner):
    """Revoke a runner and the Claude token that came with it."""
    r.revoked_at = utcnow()
    for t in db.scalars(select(ApiToken).where(ApiToken.runner_id == r.id, ApiToken.revoked_at.is_(None))):
        t.revoked_at = utcnow()
    db.commit()


def heartbeat(db: Session, runner: Runner, hb: P.HeartbeatIn):
    runner.last_seen_at = utcnow()
    runner.tool_status = hb.tool_status
    if hb.current_run_id:
        db.execute(update(Run).where(Run.id == hb.current_run_id, Run.runner_id == runner.id,
                                     Run.status == "running")
                   .values(lease_until=utcnow() + timedelta(seconds=LEASE_SECONDS)))
    db.commit()


def runner_online(r: Runner | None) -> bool:
    return bool(r and not r.revoked_at and r.last_seen_at
                and r.last_seen_at > utcnow() - timedelta(seconds=ONLINE_SECONDS))


# ---------- runs ----------

def own_run(db: Session, user_id: int, run_id: int) -> Run:
    run = db.get(Run, run_id)
    if not run or run.owner_id != user_id:
        raise HTTPException(404, "Run not found")
    return run


def runner_run(db: Session, runner: Runner, run_id: int) -> Run:
    run = db.get(Run, run_id)
    if not run or run.owner_id != runner.user_id or run.runner_id != runner.id:
        raise HTTPException(404, "Run not found")
    return run


def user_accounts(db: Session, user_id: int) -> list[str]:
    return list(db.scalars(select(Account.name).where(Account.user_id == user_id)))


NO_ACCOUNTS = "You have no accounts yet. An admin adds them in Admin → your name → Accounts."


def check_account(db: Session, user: User, fields: list, inputs: dict):
    """A task or workflow with an 'account' input needs one of the person's own accounts."""
    account = (inputs.get("account") or "").strip()
    mine = user_accounts(db, user.id)
    if "account" in (fields or []) and not account:
        raise HTTPException(400, "Choose an account" if mine else NO_ACCOUNTS)
    if account:
        from shared.catalog import match_account
        found = match_account(account, mine)
        if found is None:
            raise HTTPException(403, f"'{account}' is not in your account list")
        inputs["account"] = found


ALL_ACCOUNTS = "__all__"  # the run bar's "All my accounts" choice


def for_each_account(db: Session, user: User, inputs: dict) -> list[dict]:
    """One set of inputs per account when "All my accounts" was picked; otherwise just the inputs."""
    if inputs.get("account") != ALL_ACCOUNTS:
        return [inputs]
    mine = user_accounts(db, user.id)
    if not mine:
        raise HTTPException(400, NO_ACCOUNTS)
    return [{**inputs, "account": a} for a in mine]


def create_run(db: Session, user: User, task_id: int, inputs: dict) -> Run:
    task = db.get(Task, task_id)
    if not task or task.owner_id != user.id:
        raise HTTPException(404, "Task not found")
    check_account(db, user, task.input_fields, inputs)
    run = Run(owner_id=user.id, task_id=task.id, input=inputs, resume={"kind": "start"})
    db.add(run)
    db.commit()
    return run


def user_defaults(db: Session, user_id: int) -> dict[str, str]:
    from shared.permissions import normal
    return {d.tool: normal(d.level) for d in db.scalars(select(ToolDefault).where(ToolDefault.user_id == user_id))}


def tool_levels_for(db: Session, user_id: int, task: Task) -> dict[str, str]:
    """Only the tools chosen for the task, each at the user's default made stricter by the task."""
    defaults = user_defaults(db, user_id)
    return {t: effective_level(defaults.get(t), lvl or None)
            for t, lvl in (task.tool_levels or {}).items() if t in BY_ID}


def own_skills(db: Session, user_id: int, ids: list) -> list[Skill]:
    return list(db.scalars(select(Skill).where(Skill.owner_id == user_id, Skill.id.in_(ids or [])).order_by(Skill.id)))


def own_collection_ids(db: Session, user_id: int, ids: list) -> list[int]:
    return list(db.scalars(select(KnowledgeCollection.id).where(
        KnowledgeCollection.owner_id == user_id, KnowledgeCollection.id.in_(ids or []))))


def claim(db: Session, runner: Runner) -> P.ClaimOut | None:
    """Give this runner one queued run of its own user. A run that already started is pinned
    to the runner that started it, because the Claude session lives on that laptop."""
    candidates = db.scalars(select(Run.id).where(
        Run.owner_id == runner.user_id, Run.status == "queued",
        (Run.runner_id.is_(None)) | (Run.runner_id == runner.id)).order_by(Run.id)).all()
    for run_id in candidates:
        got = db.execute(update(Run).where(
            Run.id == run_id, Run.status == "queued",
            (Run.runner_id.is_(None)) | (Run.runner_id == runner.id))
            .values(status="running", runner_id=runner.id,
                    lease_until=utcnow() + timedelta(seconds=LEASE_SECONDS))).rowcount
        db.commit()
        if got:
            return build_bundle(db, db.get(Run, run_id))
    return None


def run_task(db: Session, run: Run) -> Task:
    """The task a run follows. A workflow tool step has no saved task: it gets a one-tool task."""
    if run.task_id:
        return db.get(Task, run.task_id)
    from app.workflows import condition_task, tool_step_task
    if (run.spec or {}).get("condition"):
        return condition_task(run.spec["condition"])
    return tool_step_task((run.spec or {})["tool_step"])


def run_title(db: Session, run: Run) -> str:
    """The task name; for a workflow's tool step, the step's own name (the hidden one-tool task is not useful)."""
    if run.workflow_run_id and run.step_id and (run.spec or {}).get("condition"):
        return f"Check: {run.spec['condition'].get('question', '')[:80]}"
    if run.workflow_run_id and run.step_id and (run.spec or {}).get("tool_step"):
        from app.models import WorkflowRun
        wr = db.get(WorkflowRun, run.workflow_run_id)
        step = next((x for x in (wr.steps if wr else []) if x["id"] == run.step_id), None)
        if step:
            return f"{step['name']} ({step.get('tool', '')})"
    return run_task(db, run).name


def run_tool_levels(db: Session, run: Run, task: Task) -> dict[str, str]:
    levels = tool_levels_for(db, run.owner_id, task)
    narrow = (run.spec or {}).get("tools")
    return {t: lvl for t, lvl in levels.items() if t in narrow} if narrow else levels


INTERNAL_DOMAIN = os.environ.get("INTERNAL_EMAIL_DOMAIN", "exotel.com")


def run_is_automatic(db: Session, run: Run, task: Task) -> bool:
    """A standalone run follows its task's switch; a workflow's runs follow the workflow's switch."""
    if run.workflow_run_id:
        from app.models import Workflow, WorkflowRun
        wr = db.get(WorkflowRun, run.workflow_run_id)
        wf = db.get(Workflow, wr.workflow_id) if wr else None
        return bool(wf and wf.auto_actions)
    return bool(getattr(task, "auto_actions", False))


def build_bundle(db: Session, run: Run) -> P.ClaimOut:
    task = run_task(db, run)
    notes = take_notes(db, run)
    return P.ClaimOut(
        run_id=run.id, input=run.input, session_id=run.session_id,
        task=P.TaskSpec(id=task.id, name=task.name, mode=task.mode, goal=task.goal,
                        instructions=task.instructions, output_format=task.output_format,
                        done_when=task.done_when, provider=task.provider, model=task.model,
                        max_turns=task.max_turns, max_budget_usd=task.max_budget_usd,
                        skills=[sk.as_markdown() for sk in own_skills(db, run.owner_id, task.skill_ids)]),
        tool_levels=run_tool_levels(db, run, task),
        has_knowledge=bool(own_collection_ids(db, run.owner_id, task.knowledge_ids)),
        auto_actions=run_is_automatic(db, run, task), internal_domain=INTERNAL_DOMAIN,
        accounts=user_accounts(db, run.owner_id),
        resume=P.Resume(**(run.resume or {"kind": "start"})),
        notes=notes, summary=run.summary)


def take_notes(db: Session, run: Run) -> list[str]:
    notes = db.scalars(select(Note).where(Note.run_id == run.id, Note.delivered_at.is_(None))
                       .order_by(Note.id)).all()
    for n in notes:
        n.delivered_at = utcnow()
    db.commit()
    return [n.text for n in notes]


def add_step(db: Session, run: Run, s: P.StepIn, approved_by: str | None = None):
    if db.scalar(select(RunStep.id).where(RunStep.step_uid == s.step_uid)):
        return  # retry of a step we already have
    db.add(RunStep(run_id=run.id, step_uid=s.step_uid, kind=s.kind, tool=s.tool, input=s.input,
                   output=s.output, model=s.model, ms=s.ms, approved_by=approved_by))
    db.commit()
    if s.kind == "auto_action":  # the warning: tell the owner every time something ran without approval
        notify(db, run.owner_id, "auto_action", f"Ran automatically: {s.tool}",
                 json.dumps(s.input, default=str)[:1500], f"/runs/{run.id}")


def app_step(db: Session, run: Run, kind: str, output, tool=None, approved_by=None):
    add_step(db, run, P.StepIn(step_uid=secrets.token_hex(16), kind=kind, tool=tool, output=output),
             approved_by)


def report(db: Session, run: Run, r: P.ReportIn):
    run.model = r.model or run.model
    run.tokens_in += r.tokens_in
    run.cache_read_tokens += r.cache_read_tokens
    run.cache_write_tokens += r.cache_write_tokens
    run.tokens_out += r.tokens_out
    if r.session_id:
        run.session_id = r.session_id
    if r.summary:
        run.summary = r.summary
    run.lease_until = None
    if r.status == "paused":
        pass  # status was already set to waiting_approval / waiting_reply
    elif run.status == "cancelled":
        pass
    elif r.status == "limit":
        run.status, run.error = "interrupted", r.error or "Stopped: turn or budget limit reached"
    else:
        run.status, run.error = r.status, r.error
        run.output = r.output if isinstance(r.output, dict) else {"text": r.output}
        run.finished_at = utcnow()
    db.commit()
    app_step(db, run, "status", {"status": run.status, "error": run.error})
    if run.status in ("failed", "interrupted") and not run.workflow_run_id:
        notify(db, run.owner_id, run.status, f"Run {'failed' if run.status == 'failed' else 'stopped'}: "
               f"{run_title(db, run)}", run.error[:300], f"/runs/{run.id}")
    elif run.status == "interrupted":
        notify(db, run.owner_id, "interrupted", f"Run stopped: {run_title(db, run)}", run.error[:300],
               f"/runs/{run.id}")
    _workflow_step_ended(db, run)


def _workflow_step_ended(db: Session, run: Run):
    if run.workflow_run_id and run.status in ("done", "failed", "cancelled"):
        from app.workflows import on_run_finished
        on_run_finished(db, run)


def control(db: Session, run: Run) -> P.ControlOut:
    return P.ControlOut(cancelled=run.status == "cancelled", notes=take_notes(db, run))


def cancel_run(db: Session, user: User, run: Run):
    if run.status in ("done", "failed", "cancelled"):
        return
    run.status, run.finished_at = "cancelled", utcnow()
    db.commit()
    app_step(db, run, "status", {"status": "cancelled"}, approved_by=user.name)
    _workflow_step_ended(db, run)


def add_note(db: Session, user: User, run: Run, text: str):
    db.add(Note(run_id=run.id, author_id=user.id, text=text))
    db.commit()
    app_step(db, run, "note", text, approved_by=user.name)


def resume_interrupted(db: Session, user: User, run: Run):
    if run.status != "interrupted":
        raise HTTPException(409, "Only interrupted runs can be resumed")
    run.status, run.resume, run.error = "queued", {"kind": "interrupted"}, ""
    db.commit()


def waiting_label(db: Session, run: Run) -> str:
    owner = db.get(User, run.owner_id)
    if run.status == "queued":
        if run.runner_id:
            ok = runner_online(db.get(Runner, run.runner_id))
        else:
            ok = any(runner_online(r) for r in db.scalars(select(Runner).where(Runner.user_id == owner.id)))
        return "" if ok else f"Waiting for {owner.name}'s laptop"
    if run.status == "waiting_approval":
        return f"Waiting for {owner.name} to approve"
    if run.status == "waiting_reply" and run.wait:
        return f"Waiting for a reply from {run.wait.get('asked') or run.wait.get('thread')}"
    return ""


# ---------- approvals ----------

def create_action(db: Session, run: Run, a: P.ActionIn) -> Action:
    if a.kind == "proposal":
        action = Action(run_id=run.id, tool=a.tool, proposed_payload=a.payload, status="proposal")
        db.add(action)
        db.commit()
        return action
    action = Action(run_id=run.id, tool=a.tool, proposed_payload=a.payload)
    db.add(action)
    run.status = "waiting_approval"
    db.commit()
    notify(db, run.owner_id, "approval", f"Approval needed: {tool_label(a.tool)}",
           f"{run_title(db, run)} · {account_of(run)}".strip(" ·"), f"/approvals#a{action.id}")
    return action


def tool_label(tool_id: str) -> str:
    info = BY_ID.get(tool_id)
    return f"{info.description.split('.')[0]} ({tool_id})" if info else tool_id


def account_of(run: Run) -> str:
    return str((run.input or {}).get("account") or "") if isinstance(run.input, dict) else ""


def decide_action(db: Session, user: User, action_id: int, approve: bool,
                  edited_payload: dict | None = None, comment: str = ""):
    action = db.get(Action, action_id)
    if not action:
        raise HTTPException(404)
    run = own_run(db, user.id, action.run_id)  # only the run's owner can decide
    if action.status != "pending":
        raise HTTPException(409, f"Action is already {action.status}")
    action.decided_by, action.decided_at, action.comment = user.id, utcnow(), comment
    if approve:
        action.status = "approved"
        action.approved_payload = edited_payload if edited_payload is not None else action.proposed_payload
    else:
        action.status = "rejected"
    if run.status == "waiting_approval":
        run.status = "queued"
        run.resume = {"kind": "action", "action_id": action.id,
                      "decision": "approved" if approve else "rejected", "comment": comment}
    db.commit()
    app_step(db, run, "approval", {"action_id": action.id, "decision": action.status,
                                   "payload": action.approved_payload, "comment": comment},
             tool=action.tool, approved_by=user.name)


def runner_action(db: Session, runner: Runner, action_id: int) -> Action:
    action = db.get(Action, action_id)
    if not action:
        raise HTTPException(404)
    runner_run(db, runner, action.run_id)
    return action


def start_action(db: Session, runner: Runner, action_id: int) -> P.ActionDetail:
    """approved -> executing, exactly once. A second call gets 409, so an action never runs twice."""
    action = runner_action(db, runner, action_id)
    got = db.execute(update(Action).where(Action.id == action_id, Action.status == "approved")
                     .values(status="executing")).rowcount
    db.commit()
    if not got:
        raise HTTPException(409, f"Action is {action.status}, not approved")
    db.refresh(action)
    return P.ActionDetail(action_id=action.id, tool=action.tool, payload=action.approved_payload,
                          status=action.status)


def get_action(db: Session, runner: Runner, action_id: int) -> P.ActionDetail:
    a = runner_action(db, runner, action_id)
    return P.ActionDetail(action_id=a.id, tool=a.tool, payload=a.approved_payload or a.proposed_payload,
                          status=a.status)


def finish_action(db: Session, runner: Runner, action_id: int, f: P.ActionFinishIn):
    action = runner_action(db, runner, action_id)
    if action.status != "executing":
        raise HTTPException(409, f"Action is {action.status}")
    action.status = "done" if f.ok else "check_manually"
    action.result = f.result
    db.commit()


# ---------- waiting for replies ----------

def register_wait(db: Session, run: Run, w: P.WaitIn):
    run.wait = {**w.model_dump(), "since_iso": utcnow().isoformat(), "reminded": False}
    run.status = "waiting_reply"
    db.commit()
    app_step(db, run, "status", {"status": "waiting_reply", "thread": w.thread, "asked": w.asked,
                                 "deadline": w.deadline_iso})


def list_waits(db: Session, runner: Runner) -> list[P.WaitOut]:
    from app.triggers import minutes_setting
    runs = db.scalars(select(Run).where(Run.runner_id == runner.id, Run.status == "waiting_reply")).all()
    every = timedelta(minutes=minutes_setting("REPLY_CHECK_MINUTES"))
    user = db.get(User, runner.user_id)

    def due(w: dict) -> bool:
        checked = w.get("checked_iso")
        return w["channel"] == "mock" or not checked or datetime.fromisoformat(checked) <= utcnow() - every

    return [P.WaitOut(run_id=r.id, channel=r.wait["channel"], thread=r.wait["thread"],
                      since_iso=r.wait["since_iso"], deadline_iso=r.wait["deadline_iso"],
                      on_timeout=r.wait["on_timeout"], reminded=r.wait.get("reminded", False),
                      due=due(r.wait), me=[user.email, user.name])
            for r in runs if r.wait]


def wait_checked(db: Session, run: Run):
    if run.wait:
        run.wait = {**run.wait, "checked_iso": utcnow().isoformat()}
        db.commit()


def mark_reminded(db: Session, run: Run, new_deadline_iso: str):
    run.wait = {**run.wait, "reminded": True, "deadline_iso": new_deadline_iso}
    db.commit()


def post_reply(db: Session, run: Run, r: P.ReplyIn):
    if run.status != "waiting_reply":
        raise HTTPException(409, "Run is not waiting for a reply")
    run.status = "queued"
    run.resume = {"kind": "reply", "reply_text": r.text, "reply_from": r.sender, "timed_out": r.timed_out,
                  "remind": r.remind}
    asked = (run.wait or {}).get("asked") or "your colleague"
    run.wait = None
    db.commit()
    app_step(db, run, "reply", {"from": r.sender, "text": r.text, "timed_out": r.timed_out})
    if r.timed_out:
        notify(db, run.owner_id, "no_reply", f"No reply from {asked}: {run_title(db, run)}",
               "The deadline passed. The agent carries on as the task says.", f"/runs/{run.id}")


# ---------- background sweep ----------

def sweep_leases(db: Session) -> int:
    """Runs whose runner stopped heartbeating become 'interrupted'. An action that was executing
    is never retried: it becomes 'check_manually'."""
    stale = db.scalars(select(Run).where(Run.status == "running", Run.lease_until < utcnow())).all()
    for run in stale:
        run.status, run.error = "interrupted", "The runner stopped during this run. Press Resume."
        for a in db.scalars(select(Action).where(Action.run_id == run.id, Action.status == "executing")):
            a.status = "check_manually"
    db.commit()
    for run in stale:
        notify(db, run.owner_id, "interrupted", f"Run interrupted: {run_title(db, run)}",
               "The laptop stopped during this run. Open it and press Resume.", f"/runs/{run.id}")
    return len(stale)


# ---------- tool catalog ----------

def save_catalog(db: Session, runner: Runner, cat: P.CatalogIn):
    runner.catalog = {i.id: {"available": i.available, "reason": i.reason} for i in cat.tools if i.id in BY_ID}
    db.commit()


def user_catalog(db: Session, user_id: int) -> dict[str, dict]:
    """What the user's laptops can run: a tool is available if any of their active runners has it."""
    out: dict[str, dict] = {}
    for r in db.scalars(select(Runner).where(Runner.user_id == user_id, Runner.revoked_at.is_(None))):
        for tid, v in (r.catalog or {}).items():
            if tid not in out or (v["available"] and not out[tid]["available"]):
                out[tid] = v
    return out


# ---------- tasks ----------

def save_task(db: Session, user: User, task: Task | None, f: dict) -> Task:
    """Create or update a task from the editor form. Everything is checked against what the user owns."""
    if task is not None and task.owner_id != user.id:
        raise HTTPException(404)
    name = (f.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "The task needs a name")
    levels = {}
    for tid in f.get("tools", []):
        if tid not in BY_ID or BY_ID[tid].always_on:
            raise HTTPException(400, f"Unknown tool {tid}")
        lvl = f.get(f"level_{tid}", "")
        if lvl and lvl not in LEVELS:
            raise HTTPException(400, f"Bad level for {tid}")
        levels[tid] = lvl
    try:
        # The budget is not shown (subscription); it stays as a hidden runaway guard.
        max_turns = int(f.get("max_turns") or 30)
        budget = float(f.get("max_budget_usd") or (task.max_budget_usd if task else 2))
    except ValueError:
        raise HTTPException(400, "Max turns and budget must be numbers")
    if not (1 <= max_turns <= 200 and 0 < budget <= 50):
        raise HTTPException(400, "Max turns must be 1-200 and budget between 0 and 50 USD")
    task = task or Task(owner_id=user.id)
    task.name, task.mode = name[:200], "simple" if f.get("mode") == "simple" else "agent"
    for field in ("goal", "instructions", "output_format", "done_when"):
        setattr(task, field, f.get(field, ""))
    task.input_fields = [x.strip() for x in (f.get("input_fields") or "").split(",") if x.strip()]
    task.provider, task.model = f.get("provider") or "claude", (f.get("model") or "claude-opus-5-5").strip()
    task.max_turns, task.max_budget_usd = max_turns, budget
    task.tool_levels = levels
    task.auto_actions = f.get("auto_actions") == "on"
    task.skill_ids = [s.id for s in own_skills(db, user.id, [int(x) for x in f.get("skills", [])])]
    task.knowledge_ids = own_collection_ids(db, user.id, [int(x) for x in f.get("knowledge", [])])
    db.add(task)
    db.commit()
    return task


def knowledge_for_run(db: Session, runner: Runner, run_id: int, query: str) -> list[P.KnowledgeHit]:
    run = runner_run(db, runner, run_id)
    task = run_task(db, run)
    ids = own_collection_ids(db, run.owner_id, task.knowledge_ids)
    hits = knowledge.search(db, run.owner_id, ids, query)
    return [P.KnowledgeHit(**h) for h in hits]
