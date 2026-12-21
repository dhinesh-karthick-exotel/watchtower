"""Screens for building: task editor (with tool picking), skills, knowledge."""
from fastapi import APIRouter, Depends, Form, HTTPException, Request, UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import knowledge as K
from app import services as S
from app.models import KnowledgeChunk, KnowledgeCollection, KnowledgeSource, Skill, Task
from app.runner_api import get_db
from app.ui import back, page, user_dep
from shared.catalog import TOOLS
from shared.permissions import LEVELS, normal

router = APIRouter()


def tool_rows(db, user, task: Task | None):
    """Every pickable tool, grouped, with whether this user's laptop can run it."""
    cat, defaults = S.user_catalog(db, user.id), S.user_defaults(db, user.id)
    chosen = (task.tool_levels if task else {}) or {}
    groups: dict[str, list] = {}
    for t in TOOLS:
        if t.always_on:
            continue
        avail = cat.get(t.id)
        groups.setdefault(t.group, []).append(dict(
            info=t, chosen=t.id in chosen, level=normal(chosen.get(t.id, "")),
            default=defaults.get(t.id, "approval"),
            available=None if avail is None else avail["available"],
            reason="pair a runner to check" if avail is None else avail["reason"]))
    return groups


HELPERS = "Helpers"


def tool_groups(db, user, task: Task | None) -> list[dict]:
    """The simple picker: per platform, one Read switch (all its read tools) and a checkbox per action."""
    chosen = set((task.tool_levels if task else {}) or {})
    out: dict[str, dict] = {}
    for g, rows in tool_rows(db, user, task).items():
        name = HELPERS if g == "Engine" else g
        grp = out.setdefault(name, dict(name=name, reads=[], actions=[], read_on=False, available=None, reason=""))
        for r in rows:
            if r["info"].kind == "READ" and name != HELPERS:
                grp["reads"].append(r["info"])
                grp["read_on"] = grp["read_on"] or r["info"].id in chosen
            else:
                grp["actions"].append(r)
            if r["available"] is not None and not grp["available"]:  # ok if any tool of the platform works
                grp["available"], grp["reason"] = r["available"], r["reason"]
    return list(out.values())


def picked_tools(form) -> list[str]:
    """Ticked actions plus every read tool of each platform whose Read switch is on."""
    on = set(form.getlist("read"))
    return list(dict.fromkeys(form.getlist("tools") + [t.id for t in TOOLS if t.kind == "READ" and t.group in on
                                                        and not t.always_on]))


def editor(request, db, user, task, error=""):
    skills = db.scalars(select(Skill).where(Skill.owner_id == user.id).order_by(Skill.name)).all()
    cols = db.scalars(select(KnowledgeCollection).where(KnowledgeCollection.owner_id == user.id)).all()
    return page(request, "task_edit.html", user=user, task=task, groups=tool_groups(db, user, task), levels=LEVELS,
                skills=skills, collections=cols, error=error)


@router.get("/tasks/new")
def task_new(request: Request, user=Depends(user_dep), db: Session = Depends(get_db)):
    return editor(request, db, user, None)


@router.get("/tasks/{task_id}/edit")
def task_edit(task_id: int, request: Request, user=Depends(user_dep), db: Session = Depends(get_db)):
    task = db.get(Task, task_id)
    if not task or task.owner_id != user.id:
        raise HTTPException(404)
    return editor(request, db, user, task)


@router.post("/tasks/save")
async def task_save(request: Request, user=Depends(user_dep), db: Session = Depends(get_db)):
    form = await request.form()
    f = {k: v for k, v in form.items()}
    f.update(tools=picked_tools(form), skills=form.getlist("skills"), knowledge=form.getlist("knowledge"))
    task = db.get(Task, int(f["task_id"])) if f.get("task_id") else None
    try:
        S.save_task(db, user, task, f)
    except HTTPException as e:
        if e.status_code != 400:
            raise
        return editor(request, db, user, task, error=e.detail)
    return back("/tasks")


# ---------- skills ----------

@router.get("/skills")
def skills(request: Request, user=Depends(user_dep), db: Session = Depends(get_db)):
    rows = db.scalars(select(Skill).where(Skill.owner_id == user.id).order_by(Skill.name)).all()
    return page(request, "skills.html", user=user, skills=rows, skill=None)


@router.get("/skills/{skill_id}")
def skill_page(skill_id: int, request: Request, user=Depends(user_dep), db: Session = Depends(get_db)):
    skill = db.get(Skill, skill_id)
    if not skill or skill.owner_id != user.id:
        raise HTTPException(404)
    rows = db.scalars(select(Skill).where(Skill.owner_id == user.id).order_by(Skill.name)).all()
    return page(request, "skills.html", user=user, skills=rows, skill=skill)


@router.post("/skills/save")
def skill_save(skill_id: str = Form(""), name: str = Form(...), when_to_use: str = Form(""), steps: str = Form(""),
               examples: str = Form(""), user=Depends(user_dep), db: Session = Depends(get_db)):
    skill = db.get(Skill, int(skill_id)) if skill_id else Skill(owner_id=user.id)
    if skill.owner_id != user.id or not name.strip():
        raise HTTPException(400)
    skill.name, skill.when_to_use, skill.steps, skill.examples = name.strip()[:200], when_to_use, steps, examples
    skill.updated_at = S.utcnow()
    db.add(skill)
    db.commit()
    return back(f"/skills/{skill.id}")


# ---------- knowledge ----------

def own_col(db, user, cid) -> KnowledgeCollection:
    c = K.own_collection(db, user.id, cid)
    if not c:
        raise HTTPException(404)
    return c


@router.get("/knowledge")
def knowledge_home(request: Request, user=Depends(user_dep), db: Session = Depends(get_db)):
    cols = db.scalars(select(KnowledgeCollection).where(KnowledgeCollection.owner_id == user.id)).all()
    return page(request, "knowledge.html", user=user, collections=cols)


@router.post("/knowledge")
def knowledge_create(name: str = Form(...), user=Depends(user_dep), db: Session = Depends(get_db)):
    c = KnowledgeCollection(owner_id=user.id, name=name.strip()[:200] or "Untitled")
    db.add(c)
    db.commit()
    return back(f"/knowledge/{c.id}")


def collection_page(request, db, user, c, message="", hits=None, query=""):
    sources = db.scalars(select(KnowledgeSource).where(KnowledgeSource.collection_id == c.id)
                         .order_by(KnowledgeSource.id)).all()
    counts = {s.id: db.query(KnowledgeChunk).filter(KnowledgeChunk.source_id == s.id).count() for s in sources}
    return page(request, "collection.html", user=user, c=c, sources=sources, counts=counts, message=message,
                hits=hits, query=query)


@router.get("/knowledge/{cid}")
def knowledge_collection(cid: int, request: Request, q: str = "", user=Depends(user_dep),
                         db: Session = Depends(get_db)):
    c = own_col(db, user, cid)
    hits = K.search(db, user.id, [c.id], q) if q else None
    return collection_page(request, db, user, c, hits=hits, query=q)


@router.post("/knowledge/{cid}/upload")
async def knowledge_upload(cid: int, request: Request, file: UploadFile, user=Depends(user_dep),
                           db: Session = Depends(get_db)):
    c = own_col(db, user, cid)
    name = file.filename or "upload"
    if not name.lower().endswith(K.UPLOAD_TYPES):
        return collection_page(request, db, user, c, f"Can't read {name} yet. Supported: {', '.join(K.UPLOAD_TYPES)}")
    data = await file.read(K.MAX_BYTES + 1)
    if len(data) > K.MAX_BYTES:
        return collection_page(request, db, user, c, "File is larger than 20 MB")
    try:
        pieces = K.read_file(name, data)
    except ValueError as e:
        return collection_page(request, db, user, c, f"Could not read {name}: {e}")
    K.store_source(db, c.id, "upload", name, name, pieces)
    return back(f"/knowledge/{c.id}")


@router.post("/knowledge/{cid}/url")
def knowledge_url(cid: int, request: Request, url: str = Form(...), user=Depends(user_dep),
                  db: Session = Depends(get_db)):
    c = own_col(db, user, cid)
    try:
        title, text = K.fetch_url(url.strip(), request.app.state.fetch_transport)
    except Exception as e:
        return collection_page(request, db, user, c, f"Could not add the link: {e}")
    K.store_source(db, c.id, "url", title, url.strip(), text)
    return back(f"/knowledge/{c.id}")


@router.post("/knowledge/sources/{sid}/refresh")
def knowledge_refresh(sid: int, request: Request, user=Depends(user_dep), db: Session = Depends(get_db)):
    src = db.get(KnowledgeSource, sid)
    c = own_col(db, user, src.collection_id) if src else None
    if not c:
        raise HTTPException(404)
    try:
        K.refresh(db, src, request.app.state.fetch_transport)
    except ValueError as e:
        return collection_page(request, db, user, c, f"Refresh failed: {e}")
    return back(f"/knowledge/{c.id}")
