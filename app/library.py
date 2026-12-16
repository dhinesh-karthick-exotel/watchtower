"""The library: published tasks, skills and workflows that everyone can browse, rate, comment on and copy.

Publishing stores a frozen copy, so later edits to your own item don't change what others copied.
Publishing again updates the library copy and raises its version. Copies are fully private to the
person who copied them; tool levels are kept but can never be looser than that person's own access.
Knowledge is never shared (it may hold private documents): a copied task needs its own.
"""
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import (Feedback, LibraryComment, LibraryItem, LibraryRating, Run, Skill, Task, User, Workflow,
                        WorkflowRun)

KINDS = ("task", "skill", "workflow")
TASK_FIELDS = ("name", "mode", "goal", "instructions", "input_fields", "output_format", "done_when", "model",
               "max_turns", "tool_levels")
SKILL_FIELDS = ("name", "when_to_use", "steps", "examples")


def _skill(s: Skill) -> dict:
    return {f: getattr(s, f) for f in SKILL_FIELDS}


def _task(db: Session, t: Task) -> dict:
    d = {f: getattr(t, f) for f in TASK_FIELDS}
    d["skills"] = [_skill(s) for s in db.scalars(select(Skill).where(Skill.owner_id == t.owner_id,
                                                                     Skill.id.in_(t.skill_ids or [])))]
    return d


def _source(db: Session, user: User, kind: str, source_id: int):
    model = {"task": Task, "skill": Skill, "workflow": Workflow}.get(kind)
    row = db.get(model, source_id) if model else None
    if not row or row.owner_id != user.id:
        raise HTTPException(404)
    return row


def publish(db: Session, user: User, kind: str, source_id: int, description: str = "") -> LibraryItem:
    row = _source(db, user, kind, source_id)
    if kind == "task":
        content = _task(db, row)
    elif kind == "skill":
        content = _skill(row)
    else:
        tasks = {}
        for s in row.steps:
            if s["type"] == "task" and str(s["task_id"]) not in tasks:
                t = db.get(Task, s["task_id"])
                if t and t.owner_id == user.id:
                    tasks[str(t.id)] = _task(db, t)
        content = {"name": row.name, "description": row.description, "input_fields": row.input_fields,
                   "steps": row.steps, "tasks": tasks}
    desc = (description or getattr(row, "goal", "") or getattr(row, "description", "")
            or getattr(row, "when_to_use", ""))[:2000]
    item = db.scalar(select(LibraryItem).where(LibraryItem.kind == kind, LibraryItem.source_id == row.id))
    if item:
        item.version += 1
        item.updated_at = utcnow()
    else:
        item = LibraryItem(kind=kind, source_id=row.id, author_id=user.id)
        db.add(item)
    item.name, item.description, item.content = row.name, desc, content
    db.commit()
    return item


def unpublish(db: Session, user: User, item: LibraryItem):
    if item.author_id != user.id and not user.is_admin:
        raise HTTPException(403, "Only the author or an admin can remove it")
    for model in (LibraryComment, LibraryRating):
        for r in db.scalars(select(model).where(model.item_id == item.id)):
            db.delete(r)
    db.delete(item)
    db.commit()


def published_for(db: Session, kind: str, source_id: int) -> LibraryItem | None:
    return db.scalar(select(LibraryItem).where(LibraryItem.kind == kind, LibraryItem.source_id == source_id))


# ---------- copying ----------

def _new_skill(db: Session, user: User, d: dict, item_id: int) -> Skill:
    s = Skill(owner_id=user.id, copied_from=item_id, **{f: d.get(f, "") for f in SKILL_FIELDS})
    db.add(s)
    db.flush()
    return s


def _new_task(db: Session, user: User, d: dict, item_id: int) -> Task:
    skills = [_new_skill(db, user, s, item_id) for s in d.get("skills", [])]
    t = Task(owner_id=user.id, copied_from=item_id, skill_ids=[s.id for s in skills], knowledge_ids=[],
             **{f: d[f] for f in TASK_FIELDS if f in d})
    db.add(t)
    db.flush()
    return t


def copy(db: Session, user: User, item: LibraryItem) -> str:
    """Make the user's own copy. Returns the link to edit it."""
    c = item.content
    if item.kind == "skill":
        s = _new_skill(db, user, c, item.id)
        db.commit()
        return f"/skills/{s.id}"
    if item.kind == "task":
        t = _new_task(db, user, c, item.id)
        db.commit()
        return f"/tasks/{t.id}/edit"
    ids = {old: _new_task(db, user, d, item.id).id for old, d in c.get("tasks", {}).items()}
    steps = []
    for s in c["steps"]:
        s = dict(s)
        if s["type"] == "task":
            s["task_id"] = ids.get(str(s["task_id"]))
        steps.append(s)
    wf = Workflow(owner_id=user.id, name=c["name"], description=c.get("description", ""),
                  input_fields=c.get("input_fields", []), steps=steps, copied_from=item.id)
    db.add(wf)
    db.commit()
    return f"/workflows/{wf.id}/edit"


# ---------- stats ----------

def _rate(results: list[str]) -> float | None:
    if not results:
        return None
    return sum(1 if r == "yes" else 0.5 if r == "partly" else 0 for r in results) / len(results)


def stats(db: Session, item: LibraryItem) -> dict:
    """Across the original and every copy: runs, success rate, time saved, tokens, rating."""
    out = {"runs": 0, "success": None, "minutes_saved": 0, "avg_tokens": None, "feedback": 0}
    if item.kind in ("task", "workflow"):
        if item.kind == "task":
            ids = [item.source_id] + list(db.scalars(select(Task.id).where(Task.copied_from == item.id)))
            runs = db.scalars(select(Run).where(Run.task_id.in_(ids), Run.workflow_run_id.is_(None))).all()
            fb = db.scalars(select(Feedback).where(Feedback.run_id.in_([r.id for r in runs] or [0]))).all()
            ended = [r for r in runs if r.status in ("done", "failed", "cancelled")]
            tokens = [r.tokens_in + r.cache_read_tokens + r.cache_write_tokens + r.tokens_out for r in ended]
        else:
            ids = [item.source_id] + list(db.scalars(select(Workflow.id).where(Workflow.copied_from == item.id)))
            wrs = db.scalars(select(WorkflowRun).where(WorkflowRun.workflow_id.in_(ids))).all()
            fb = db.scalars(select(Feedback).where(Feedback.workflow_run_id.in_([w.id for w in wrs] or [0]))).all()
            runs = wrs
            ended = [w for w in wrs if w.status in ("done", "failed", "rejected", "cancelled")]
            tokens = []
            for w in ended:
                rs = db.scalars(select(Run).where(Run.workflow_run_id == w.id)).all()
                tokens.append(sum(r.tokens_in + r.cache_read_tokens + r.cache_write_tokens + r.tokens_out for r in rs))
        out["runs"] = len(runs)
        out["feedback"] = len(fb)
        out["success"] = _rate([f.result for f in fb])
        if out["success"] is None and ended:
            out["success"] = sum(1 for r in ended if r.status == "done") / len(ended)
        out["minutes_saved"] = sum(f.minutes_saved for f in fb)
        out["avg_tokens"] = int(sum(tokens) / len(tokens)) if tokens else None
    model = {"task": Task, "skill": Skill, "workflow": Workflow}[item.kind]
    out["copies"] = db.scalar(select(func.count(model.id)).where(model.copied_from == item.id)) or 0
    stars = db.scalars(select(LibraryRating.stars).where(LibraryRating.item_id == item.id)).all()
    out["rating"] = round(sum(stars) / len(stars), 1) if stars else None
    out["ratings"] = len(stars)
    return out


def rate(db: Session, user: User, item: LibraryItem, stars: int):
    if not 1 <= stars <= 5:
        raise HTTPException(400, "1 to 5 stars")
    r = db.get(LibraryRating, (item.id, user.id))
    if r:
        r.stars = stars
    else:
        db.add(LibraryRating(item_id=item.id, user_id=user.id, stars=stars))
    db.commit()


def comment(db: Session, user: User, item: LibraryItem, text: str):
    text = (text or "").strip()
    if not text:
        raise HTTPException(400, "Write a comment")
    db.add(LibraryComment(item_id=item.id, user_id=user.id, text=text[:2000]))
    db.commit()


# ---------- feedback on runs ----------

RESULTS, EDITS = ("yes", "partly", "no"), ("none", "small", "large", "rejected")


def save_feedback(db: Session, user: User, f: dict, run: Run | None = None, wr: WorkflowRun | None = None):
    if f.get("result") not in RESULTS or (f.get("edits") or "none") not in EDITS:
        raise HTTPException(400, "Choose how it went")
    try:
        minutes = max(0, min(int(f.get("minutes_saved") or 0), 24 * 60))
    except ValueError:
        raise HTTPException(400, "Minutes saved must be a number")
    q = select(Feedback).where(Feedback.user_id == user.id,
                               Feedback.run_id == run.id if run else Feedback.workflow_run_id == wr.id)
    fb = db.scalar(q) or Feedback(user_id=user.id, run_id=run.id if run else None,
                                  workflow_run_id=wr.id if wr else None)
    fb.result, fb.edits, fb.minutes_saved = f["result"], f.get("edits") or "none", minutes
    fb.comment = (f.get("comment") or "")[:2000]
    db.add(fb)
    db.commit()
    return fb


def feedback_for(db: Session, user: User, run: Run | None = None, wr: WorkflowRun | None = None):
    return db.scalar(select(Feedback).where(Feedback.user_id == user.id,
                                            Feedback.run_id == run.id if run else Feedback.workflow_run_id == wr.id))
