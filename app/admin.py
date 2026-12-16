"""Admin screens: add users, give them accounts and tool access, turn them off, reset passwords, revoke runners.

An admin manages people and access. An admin does NOT see other users' tasks, runs, skills or knowledge:
those stay private to their owner (spec: "Each user sees only their own items").

Create the first admin from the server's terminal (the password is typed, never passed on the command line):
    python -m app.admin create --email you@company.com --name "Your Name"
    python -m app.admin promote --email someone@company.com
"""
import re

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app import services as S
from app.triggers import minutes_setting
from app.auth import hash_password
from app.models import Account, Runner, ToolDefault, User, UserSession
from app.runner_api import get_db
from app.ui import back as _back, page as _page, user_dep
from shared.catalog import BY_ID, TOOLS
from shared.permissions import LEVELS

MAX_USERS = 10
MIN_PASSWORD = 8
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

router = APIRouter(prefix="/admin")


# ---------- rules (kept out of the HTTP layer so they are easy to test) ----------

def active_count(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(User).where(User.active.is_(True)))


def check_password_rule(password: str):
    if len(password) < MIN_PASSWORD:
        raise HTTPException(400, f"Password must be at least {MIN_PASSWORD} characters")


def add_user(db: Session, email: str, name: str, password: str, is_admin: bool = False) -> User:
    email, name = email.strip().lower(), name.strip()
    if not EMAIL.match(email):
        raise HTTPException(400, "Enter a valid email")
    if not name:
        raise HTTPException(400, "Enter a name")
    check_password_rule(password)
    if db.scalar(select(User).where(User.email == email)):
        raise HTTPException(400, "A user with this email already exists")
    if active_count(db) >= MAX_USERS:
        raise HTTPException(400, f"This app allows at most {MAX_USERS} active users")
    u = User(email=email, name=name, password_hash=hash_password(password), is_admin=is_admin)
    db.add(u)
    db.commit()
    return u


def get_user(db: Session, user_id: int) -> User:
    u = db.get(User, user_id)
    if not u:
        raise HTTPException(404)
    return u


def set_admin(db: Session, me: User, target: User, flag: bool):
    if target.id == me.id and not flag:
        raise HTTPException(400, "You can't remove your own admin rights")
    target.is_admin = flag
    db.commit()


def set_active(db: Session, me: User, target: User, flag: bool):
    if target.id == me.id and not flag:
        raise HTTPException(400, "You can't turn off your own account")
    if flag and not target.active and active_count(db) >= MAX_USERS:
        raise HTTPException(400, f"This app allows at most {MAX_USERS} active users")
    target.active = flag
    if not flag:  # log them out everywhere; their runners are refused while inactive
        db.execute(delete(UserSession).where(UserSession.user_id == target.id))
    db.commit()


def reset_password(db: Session, target: User, password: str):
    check_password_rule(password)
    target.password_hash = hash_password(password)
    db.execute(delete(UserSession).where(UserSession.user_id == target.id))
    db.commit()


def add_account(db: Session, target: User, name: str):
    name = name.strip()
    if name and name not in S.user_accounts(db, target.id):
        db.add(Account(user_id=target.id, name=name))
        db.commit()


def remove_account(db: Session, target: User, account_id: int):
    a = db.get(Account, account_id)
    if not a or a.user_id != target.id:
        raise HTTPException(404)
    db.delete(a)
    db.commit()


def set_domains(db: Session, target: User, account_id: int, domains: str):
    """Email domains of an account (e.g. "acme.com, acme.io"), used to match new-email triggers."""
    import re
    a = db.get(Account, account_id)
    if not a or a.user_id != target.id:
        raise HTTPException(404)
    parts = [d.strip().lower().lstrip("@") for d in domains.replace(";", ",").split(",") if d.strip()]
    if any(not re.match(r"^[a-z0-9.-]+\.[a-z]{2,}$", d) for d in parts):
        raise HTTPException(400, "Domains look like acme.com (comma separated)")
    a.email_domains = ", ".join(parts)[:300]
    db.commit()


def set_tool_level(db: Session, target: User, tool: str, level: str):
    if level not in LEVELS or tool not in BY_ID or BY_ID[tool].always_on:
        raise HTTPException(400, "Unknown tool or level")
    d = db.get(ToolDefault, (target.id, tool))
    if d:
        d.level = level
    else:
        db.add(ToolDefault(user_id=target.id, tool=tool, level=level))
    db.commit()


def revoke_runner(db: Session, target: User, runner_id: int):
    r = db.get(Runner, runner_id)
    if not r or r.user_id != target.id:
        raise HTTPException(404)
    S.revoke_runner_row(db, r)


# ---------- screens ----------

def _do(url: str, fn, *args):
    """Run one admin change; a rule error goes back to the page as a message instead of a raw error."""
    from urllib.parse import quote
    try:
        fn(*args)
    except HTTPException as e:
        if e.status_code != 400:
            raise
        return _back(f"{url}?error={quote(str(e.detail))}")
    return _back(url)


def admin_dep(request: Request, db: Session = Depends(get_db)) -> User:
    user = user_dep(request, db)
    if not user.is_admin:
        raise HTTPException(403, "Only an admin can open this page")
    return user


@router.get("", response_class=HTMLResponse)
def users_page(request: Request, error: str = "", me=Depends(admin_dep), db: Session = Depends(get_db)):
    users = db.scalars(select(User).order_by(User.id)).all()
    runners = db.scalars(select(Runner).where(Runner.revoked_at.is_(None))).all()
    online = {u.id: any(S.runner_online(r) for r in runners if r.user_id == u.id) for u in users}
    return _page(request, "admin_users.html", user=me, users=users, online=online, error=error,
                 accounts={u.id: S.user_accounts(db, u.id) for u in users},
                 active=active_count(db), max_users=MAX_USERS, min_password=MIN_PASSWORD,
                 checks={k: minutes_setting(k) for k in ("EMAIL_CHECK_MINUTES", "REPLY_CHECK_MINUTES")})


@router.post("/users")
def add_user_form(email: str = Form(...), name: str = Form(...), password: str = Form(...),
                  is_admin: str = Form(""), me=Depends(admin_dep), db: Session = Depends(get_db)):
    from urllib.parse import quote
    try:
        u = add_user(db, email, name, password, bool(is_admin))
    except HTTPException as e:
        return _back(f"/admin?error={quote(str(e.detail))}")
    return _back(f"/admin/users/{u.id}")


@router.get("/users/{user_id}", response_class=HTMLResponse)
def user_page(user_id: int, request: Request, error: str = "", me=Depends(admin_dep), db: Session = Depends(get_db)):
    target = get_user(db, user_id)
    mine = S.user_defaults(db, target.id)
    return _page(request, "admin_user.html", user=me, target=target, error=error, levels=LEVELS, min_password=MIN_PASSWORD,
                 defaults=[(t, mine.get(t.id, "approval")) for t in TOOLS if not t.always_on],
                 accounts=db.scalars(select(Account).where(Account.user_id == target.id).order_by(Account.name)).all(),
                 runners=db.scalars(select(Runner).where(Runner.user_id == target.id).order_by(Runner.id)).all(),
                 online=S.runner_online)


@router.post("/users/{user_id}/admin")
def admin_form(user_id: int, flag: str = Form(...), me=Depends(admin_dep), db: Session = Depends(get_db)):
    return _do(f"/admin/users/{user_id}", set_admin, db, me, get_user(db, user_id), flag == "1")


@router.post("/users/{user_id}/active")
def active_form(user_id: int, flag: str = Form(...), me=Depends(admin_dep), db: Session = Depends(get_db)):
    return _do(f"/admin/users/{user_id}", set_active, db, me, get_user(db, user_id), flag == "1")


@router.post("/users/{user_id}/password")
def password_form(user_id: int, password: str = Form(...), me=Depends(admin_dep), db: Session = Depends(get_db)):
    return _do(f"/admin/users/{user_id}", reset_password, db, get_user(db, user_id), password)


@router.post("/users/{user_id}/accounts")
def account_add_form(user_id: int, name: str = Form(...), me=Depends(admin_dep), db: Session = Depends(get_db)):
    return _do(f"/admin/users/{user_id}", add_account, db, get_user(db, user_id), name)


@router.post("/users/{user_id}/accounts/{account_id}/remove")
def account_remove_form(user_id: int, account_id: int, me=Depends(admin_dep), db: Session = Depends(get_db)):
    return _do(f"/admin/users/{user_id}", remove_account, db, get_user(db, user_id), account_id)


@router.post("/users/{user_id}/accounts/{account_id}/domains")
def account_domains_form(user_id: int, account_id: int, domains: str = Form(""), me=Depends(admin_dep),
                         db: Session = Depends(get_db)):
    return _do(f"/admin/users/{user_id}", set_domains, db, get_user(db, user_id), account_id, domains)


@router.post("/users/{user_id}/tools")
def tool_form(user_id: int, tool: str = Form(...), level: str = Form(...), me=Depends(admin_dep),
              db: Session = Depends(get_db)):
    return _do(f"/admin/users/{user_id}", set_tool_level, db, get_user(db, user_id), tool, level)


@router.post("/users/{user_id}/runners/{runner_id}/revoke")
def runner_form(user_id: int, runner_id: int, me=Depends(admin_dep), db: Session = Depends(get_db)):
    return _do(f"/admin/users/{user_id}", revoke_runner, db, get_user(db, user_id), runner_id)


# ---------- command line, for the first admin ----------

def main(argv=None):
    import argparse
    import getpass

    from app.db import Base, make_engine, make_sessionmaker
    p = argparse.ArgumentParser(prog="python -m app.admin")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create", help="create an admin user (asks for the password)")
    c.add_argument("--email", required=True)
    c.add_argument("--name", required=True)
    pr = sub.add_parser("promote", help="make an existing user an admin")
    pr.add_argument("--email", required=True)
    a = p.parse_args(argv)

    engine = make_engine()
    Base.metadata.create_all(engine)
    with make_sessionmaker(engine)() as db:
        try:
            if a.cmd == "create":
                pw = getpass.getpass("Password (not shown): ")
                if pw != getpass.getpass("Again: "):
                    raise SystemExit("Passwords don't match")
                u = add_user(db, a.email, a.name, pw, is_admin=True)
                print(f"Created admin {u.email}")
            else:
                u = db.scalar(select(User).where(User.email == a.email.strip().lower()))
                if not u:
                    raise SystemExit("No user with that email")
                u.is_admin = True
                db.commit()
                print(f"{u.email} is now an admin")
        except HTTPException as e:
            raise SystemExit(e.detail)


if __name__ == "__main__":
    main()
