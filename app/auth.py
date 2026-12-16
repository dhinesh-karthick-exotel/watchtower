"""Simple login for a handful of users: hashed passwords and a session cookie."""
import hashlib
import hmac
import secrets

from fastapi import HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import User, UserSession
from app.services import hash_secret

COOKIE = "sid"


def hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(8)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 200_000).hex()
    return f"{salt}${digest}"


def check_password(password: str, stored: str) -> bool:
    salt = stored.split("$", 1)[0]
    return hmac.compare_digest(hash_password(password, salt), stored)


def login(db: Session, email: str, password: str) -> str | None:
    user = db.scalar(select(User).where(User.email == email.strip().lower()))
    if not user or not user.active or not check_password(password, user.password_hash):
        return None
    token = secrets.token_urlsafe(32)
    db.add(UserSession(token_hash=hash_secret(token), user_id=user.id))
    db.commit()
    return token


def current_user(request: Request, db: Session) -> User:
    token = request.cookies.get(COOKIE)
    s = db.get(UserSession, hash_secret(token)) if token else None
    user = db.get(User, s.user_id) if s else None
    if not user or not user.active:
        raise HTTPException(303, headers={"Location": "/login"})
    return user
