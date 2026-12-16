"""Library screens: browse, search, publish, copy, rate and comment."""
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app import library as L
from app.models import LibraryComment, LibraryItem, LibraryRating, User, WorkflowRun
from app.runner_api import get_db
from app.ui import back, page, user_dep

router = APIRouter()


def _item(db, item_id) -> LibraryItem:
    item = db.get(LibraryItem, item_id)
    if not item:
        raise HTTPException(404)
    return item


@router.get("/library", response_class=HTMLResponse)
def library(request: Request, q: str = "", kind: str = "", user=Depends(user_dep), db: Session = Depends(get_db)):
    query = select(LibraryItem)
    if kind in L.KINDS:
        query = query.where(LibraryItem.kind == kind)
    if q.strip():
        like = f"%{q.strip()}%"
        query = query.where(or_(LibraryItem.name.ilike(like), LibraryItem.description.ilike(like)))
    items = db.scalars(query.order_by(LibraryItem.updated_at.desc())).all()
    authors = {u.id: u.name for u in db.scalars(select(User))}
    return page(request, "library.html", user=user, items=items, q=q, kind=kind, authors=authors,
                stats={i.id: L.stats(db, i) for i in items})


@router.get("/library/{item_id}", response_class=HTMLResponse)
def library_item(item_id: int, request: Request, user=Depends(user_dep), db: Session = Depends(get_db)):
    item = _item(db, item_id)
    authors = {u.id: u.name for u in db.scalars(select(User))}
    comments = db.scalars(select(LibraryComment).where(LibraryComment.item_id == item.id)
                          .order_by(LibraryComment.id)).all()
    mine = db.get(LibraryRating, (item.id, user.id))
    return page(request, "library_item.html", user=user, item=item, authors=authors, comments=comments,
                stats=L.stats(db, item), my_stars=mine.stars if mine else 0)


@router.post("/library/publish")
def publish(kind: str = Form(...), source_id: int = Form(...), description: str = Form(""),
            user=Depends(user_dep), db: Session = Depends(get_db)):
    if kind not in L.KINDS:
        raise HTTPException(400)
    return back(f"/library/{L.publish(db, user, kind, source_id, description).id}")


@router.post("/library/{item_id}/copy")
def copy(item_id: int, user=Depends(user_dep), db: Session = Depends(get_db)):
    return back(L.copy(db, user, _item(db, item_id)))


@router.post("/library/{item_id}/rate")
def rate(item_id: int, stars: int = Form(...), user=Depends(user_dep), db: Session = Depends(get_db)):
    L.rate(db, user, _item(db, item_id), stars)
    return back(f"/library/{item_id}")


@router.post("/library/{item_id}/comment")
def comment(item_id: int, text: str = Form(""), user=Depends(user_dep), db: Session = Depends(get_db)):
    L.comment(db, user, _item(db, item_id), text)
    return back(f"/library/{item_id}#comments")


@router.post("/library/{item_id}/remove")
def remove(item_id: int, user=Depends(user_dep), db: Session = Depends(get_db)):
    L.unpublish(db, user, _item(db, item_id))
    return back("/library")


@router.post("/workflow-runs/{wr_id}/feedback")
async def wrun_feedback(wr_id: int, request: Request, user=Depends(user_dep), db: Session = Depends(get_db)):
    from app import workflows as W
    L.save_feedback(db, user, dict(await request.form()), wr=W.own_wrun(db, user, wr_id))
    return back(f"/workflow-runs/{wr_id}")
