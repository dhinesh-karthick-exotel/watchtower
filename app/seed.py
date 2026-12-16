"""Create demo users, accounts, tool defaults and the first demo task.

    python -m app.seed            # demo users + examples; uses DATABASE_URL, or the local SQLite file
    python -m app.seed examples   # only the example tasks/workflows/library, for the first admin of a real database
Passwords come from SEED_PASSWORD (default "changeme") - change them before hosting.
"""
import os

from sqlalchemy import select

from app.auth import hash_password
from app.db import Base, make_engine, make_sessionmaker
from app.models import Account, Task, ToolDefault, User

USERS = [("asha@example.com", "Asha", ["Acme Corp", "Globex"]),  # demo admin
         ("ravi@example.com", "Ravi", ["Initech"])]

# Anything not listed defaults to "approval" (READ tools still run without asking).
TOOL_DEFAULTS = {
    "gmail.send_message": "approval", "gmail.reply": "approval", "chat.send_message": "approval",
    "sf.update_opportunity": "approval", "jira.create_issue": "approval", "jira.add_comment": "approval",
}

DEMO_TASK = dict(
    name="Customer request (slice 1 demo)", mode="agent",
    goal="Prepare a reply to the customer's request, checking with a colleague first.",
    instructions=(
        "1. Read the account, its contacts and its usage trend.\n"
        "2. Ask the colleague named in the input, in Chat, one short question about the usage drop.\n"
        "3. Wait for the reply (deadline 1 day, continue if nobody replies).\n"
        "4. Write the customer email to the account's main contact and send it (it needs approval)."),
    input_fields=["account", "request", "colleague"],
    output_format="A short summary of what you found and what was sent.",
    done_when="The customer email was sent, or the user rejected it.",
    max_turns=20, max_budget_usd=1.0,
    tool_levels={"sf.get_account": "", "sf.list_contacts": "", "platform.get_usage_trend": "",
                 "chat.send_message": "", "wait_for_reply": "", "gmail.send_message": ""},
)


def seed(Session, password: str = "changeme"):
    with Session() as db:
        for email, name, accounts in USERS:
            if db.scalar(select(User).where(User.email == email)):
                continue
            u = User(email=email, name=name, password_hash=hash_password(password), is_admin=(email == USERS[0][0]))
            db.add(u)
            db.flush()
            db.add_all([Account(user_id=u.id, name=a) for a in accounts])
            db.add_all([ToolDefault(user_id=u.id, tool=t, level=l) for t, l in TOOL_DEFAULTS.items()])
            db.add(Task(owner_id=u.id, **DEMO_TASK))
        db.commit()


if __name__ == "__main__":
    import sys
    from app.db import add_missing_columns
    from app.examples import install
    engine = make_engine()
    Base.metadata.create_all(engine)
    add_missing_columns(engine)
    Session = make_sessionmaker(engine)
    if sys.argv[1:] != ["examples"]:
        seed(Session, os.environ.get("SEED_PASSWORD", "changeme"))
        print("Seeded users:", ", ".join(e for e, _, _ in USERS))
    with Session() as db:
        added = install(db)
    print("Examples added:", ", ".join(added) if added else "none (already there)")
