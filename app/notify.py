"""Notifications: things that need a person (an approval, a failed or stuck run, no reply).

The app only records them. Each person's laptop runner shows them as Mac notifications and, if the
person chose a Google Chat space in Settings, posts them there through their own Chat connector.
The app shows them too (the bell and the Approvals badge).
"""
from datetime import timedelta

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import Action, Notification, Run, User, WorkflowRun

DELIVER_WITHIN_HOURS = 24  # a laptop that was off for days does not pop up old news


def notify(db: Session, user_id: int, kind: str, title: str, body: str = "", link: str = ""):
    db.add(Notification(user_id=user_id, kind=kind, title=title[:300], body=body[:2000], link=link[:300]))
    db.commit()


def take(db: Session, user: User, channel: str) -> list[Notification]:
    """Give the runner the notifications it has not shown yet on this channel, and mark them shown."""
    if channel == "mac" and not user.notify_mac or channel == "chat" and not user.notify_chat_space:
        return []
    col = Notification.mac_sent_at if channel == "mac" else Notification.chat_sent_at
    rows = db.scalars(select(Notification).where(
        Notification.user_id == user.id, col.is_(None),
        Notification.created_at > utcnow() - timedelta(hours=DELIVER_WITHIN_HOURS)).order_by(Notification.id)).all()
    taken = []
    for n in rows:
        got = db.execute(update(Notification).where(Notification.id == n.id, col.is_(None))
                         .values({col.key: utcnow()})).rowcount
        if got:  # 0 = another laptop of this user took it first
            taken.append(n)
    db.commit()
    return taken


def unread_count(db: Session, user_id: int) -> int:
    return db.scalar(select(func.count(Notification.id)).where(
        Notification.user_id == user_id, Notification.read_at.is_(None))) or 0


def waiting_count(db: Session, user_id: int) -> int:
    """Approvals waiting for this person: run actions plus workflow approval steps."""
    actions = db.scalar(select(func.count(Action.id)).join(Run, Run.id == Action.run_id).where(
        Run.owner_id == user_id, Action.status == "pending")) or 0
    steps = db.scalar(select(func.count(WorkflowRun.id)).where(
        WorkflowRun.owner_id == user_id, WorkflowRun.status == "waiting_approval")) or 0
    return actions + steps


def mark_all_read(db: Session, user_id: int):
    db.execute(update(Notification).where(Notification.user_id == user_id, Notification.read_at.is_(None))
               .values(read_at=utcnow()))
    db.commit()
