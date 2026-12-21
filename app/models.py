"""Tables."""
from datetime import datetime

from sqlalchemy import Boolean, LargeBinary, JSON, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, utcnow


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(200), unique=True)
    name: Mapped[str] = mapped_column(String(100))
    password_hash: Mapped[str] = mapped_column(String(200))
    is_admin: Mapped[bool] = mapped_column(default=False)  # manages users, accounts and tool access; not their runs
    active: Mapped[bool] = mapped_column(default=True)  # inactive users can't log in and their runners are refused
    notify_mac: Mapped[bool] = mapped_column(default=True)  # Mac notifications from the laptop runner
    notify_chat_space: Mapped[str] = mapped_column(String(300), default="")  # Google Chat space for alerts; "" = off


class UserSession(Base):  # browser login sessions
    __tablename__ = "user_sessions"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Runner(Base):
    __tablename__ = "runners"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    name: Mapped[str] = mapped_column(String(100))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    paired_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_seen_at: Mapped[datetime | None] = mapped_column(default=None)
    revoked_at: Mapped[datetime | None] = mapped_column(default=None)
    tool_status: Mapped[dict] = mapped_column(JSON, default=dict)
    catalog: Mapped[dict] = mapped_column(JSON, default=dict)  # tool id -> {"available": bool, "reason": str}


class PairingCode(Base):
    __tablename__ = "pairing_codes"
    code_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    expires_at: Mapped[datetime]
    used_at: Mapped[datetime | None] = mapped_column(default=None)


class Account(Base):  # the customer accounts a user may work on
    __tablename__ = "accounts"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    name: Mapped[str] = mapped_column(String(200))
    sf_account_id: Mapped[str | None] = mapped_column(String(50), default=None)
    email_domains: Mapped[str] = mapped_column(String(300), default="")  # e.g. "acme.com, acme.io": new-email triggers
    __table_args__ = (UniqueConstraint("user_id", "name"),)


class ToolDefault(Base):  # the user's default permission level per tool
    __tablename__ = "tool_defaults"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    tool: Mapped[str] = mapped_column(String(100), primary_key=True)
    level: Mapped[str] = mapped_column(String(20))


class Task(Base):
    __tablename__ = "tasks"
    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    name: Mapped[str] = mapped_column(String(200))
    mode: Mapped[str] = mapped_column(String(10), default="agent")
    goal: Mapped[str] = mapped_column(Text, default="")
    instructions: Mapped[str] = mapped_column(Text, default="")
    input_fields: Mapped[list] = mapped_column(JSON, default=list)  # e.g. ["account", "request"]
    output_format: Mapped[str] = mapped_column(Text, default="")
    done_when: Mapped[str] = mapped_column(Text, default="")
    provider: Mapped[str] = mapped_column(String(30), default="claude")
    model: Mapped[str] = mapped_column(String(60), default="claude-opus-5-5")
    max_turns: Mapped[int] = mapped_column(Integer, default=30)
    max_budget_usd: Mapped[float] = mapped_column(Float, default=2.0)
    # The tools chosen for this task: tool id -> level ("" = use my default). Tools not listed are never offered.
    tool_levels: Mapped[dict] = mapped_column(JSON, default=dict)
    auto_actions: Mapped[bool] = mapped_column(Boolean, default=False)  # internal actions skip approval
    skill_ids: Mapped[list] = mapped_column(JSON, default=list)
    knowledge_ids: Mapped[list] = mapped_column(JSON, default=list)  # knowledge collection ids
    visibility: Mapped[str] = mapped_column(String(20), default="private")
    copied_from: Mapped[int | None] = mapped_column(Integer, default=None)  # library item id


class Run(Base):
    __tablename__ = "runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    task_id: Mapped[int | None] = mapped_column(ForeignKey("tasks.id"), default=None)  # None for a workflow tool step
    # Set when the run is one step of a workflow run.
    workflow_run_id: Mapped[int | None] = mapped_column(ForeignKey("workflow_runs.id"), default=None, index=True)
    step_id: Mapped[str | None] = mapped_column(String(20), default=None)
    # Workflow step settings: {"tools": [...]} narrows the task's tools; {"tool_step": {...}} is a one-tool run.
    spec: Mapped[dict | None] = mapped_column(JSON, default=None)
    runner_id: Mapped[int | None] = mapped_column(ForeignKey("runners.id"), default=None)
    status: Mapped[str] = mapped_column(String(20), default="queued")
    input: Mapped[dict] = mapped_column(JSON, default=dict)
    output: Mapped[dict | None] = mapped_column(JSON, default=None)
    resume: Mapped[dict] = mapped_column(JSON, default=dict)  # what the next claim should do
    session_id: Mapped[str | None] = mapped_column(String(100), default=None)
    wait: Mapped[dict | None] = mapped_column(JSON, default=None)
    summary: Mapped[dict | None] = mapped_column(JSON, default=None)
    error: Mapped[str] = mapped_column(Text, default="")
    # Usage (subscription, so no money): the model and tokens, summed over all turns.
    model: Mapped[str] = mapped_column(String(60), default="")
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)  # not from the prompt cache
    cache_read_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_write_tokens: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    lease_until: Mapped[datetime | None] = mapped_column(default=None)
    trigger_id: Mapped[int | None] = mapped_column(Integer, default=None)  # the trigger that started it
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(default=None)


class RunStep(Base):
    __tablename__ = "run_steps"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"), index=True)
    step_uid: Mapped[str] = mapped_column(String(64), unique=True)
    kind: Mapped[str] = mapped_column(String(20))
    tool: Mapped[str | None] = mapped_column(String(100), default=None)
    input: Mapped[dict | list | str | None] = mapped_column(JSON, default=None)
    output: Mapped[dict | list | str | None] = mapped_column(JSON, default=None)
    model: Mapped[str | None] = mapped_column(String(60), default=None)
    ms: Mapped[int | None] = mapped_column(Integer, default=None)
    approved_by: Mapped[str | None] = mapped_column(String(100), default=None)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Action(Base):
    """An action that needs approval, or a draft-only proposal. The exact payload is stored."""
    __tablename__ = "actions"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"), index=True)
    tool: Mapped[str] = mapped_column(String(100))
    proposed_payload: Mapped[dict] = mapped_column(JSON)
    approved_payload: Mapped[dict | None] = mapped_column(JSON, default=None)
    # pending -> approved -> executing -> done | check_manually ; pending -> rejected ; proposal
    status: Mapped[str] = mapped_column(String(20), default="pending")
    decided_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), default=None)
    comment: Mapped[str] = mapped_column(Text, default="")
    result: Mapped[dict | list | str | None] = mapped_column(JSON, default=None)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(default=None)


class Note(Base):
    __tablename__ = "notes"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"), index=True)
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    text: Mapped[str] = mapped_column(Text)
    delivered_at: Mapped[datetime | None] = mapped_column(default=None)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Skill(Base):
    """A SKILL.md: when to use it and the steps, with optional examples."""
    __tablename__ = "skills"
    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    name: Mapped[str] = mapped_column(String(200))
    when_to_use: Mapped[str] = mapped_column(Text, default="")
    steps: Mapped[str] = mapped_column(Text, default="")
    examples: Mapped[str] = mapped_column(Text, default="")
    visibility: Mapped[str] = mapped_column(String(20), default="private")
    updated_at: Mapped[datetime] = mapped_column(default=utcnow)
    copied_from: Mapped[int | None] = mapped_column(Integer, default=None)  # library item id

    def as_markdown(self) -> str:
        md = f"# {self.name}\n\n## When to use\n{self.when_to_use}\n\n## Steps\n{self.steps}\n"
        return md + (f"\n## Examples\n{self.examples}\n" if self.examples.strip() else "")


class KnowledgeCollection(Base):
    __tablename__ = "knowledge_collections"
    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    name: Mapped[str] = mapped_column(String(200))


class KnowledgeSource(Base):
    __tablename__ = "knowledge_sources"
    id: Mapped[int] = mapped_column(primary_key=True)
    collection_id: Mapped[int] = mapped_column(ForeignKey("knowledge_collections.id"), index=True)
    kind: Mapped[str] = mapped_column(String(20))  # upload / url
    title: Mapped[str] = mapped_column(String(300))
    uri: Mapped[str] = mapped_column(String(1000), default="")
    fetched_at: Mapped[datetime] = mapped_column(default=utcnow)
    error: Mapped[str] = mapped_column(Text, default="")


class KnowledgeChunk(Base):
    __tablename__ = "knowledge_chunks"
    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("knowledge_sources.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    page: Mapped[int | None] = mapped_column(Integer, nullable=True)  # PDF page, for citations
    text: Mapped[str] = mapped_column(Text)
    embedding: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)  # meaning vector


class Workflow(Base):
    """Steps run in order: task, tool, condition, approval, wait. See app/workflows.py."""
    __tablename__ = "workflows"
    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    input_fields: Mapped[list] = mapped_column(JSON, default=list)
    steps: Mapped[list] = mapped_column(JSON, default=list)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow)
    copied_from: Mapped[int | None] = mapped_column(Integer, default=None)  # library item id
    auto_actions: Mapped[bool] = mapped_column(Boolean, default=False)  # internal actions skip approval
    start_step: Mapped[str] = mapped_column(String(20), default="")  # "" = the first step


class WorkflowRun(Base):
    __tablename__ = "workflow_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    workflow_id: Mapped[int] = mapped_column(ForeignKey("workflows.id"))
    steps: Mapped[list] = mapped_column(JSON, default=list)  # copy taken at start, so later edits don't change it
    input: Mapped[dict] = mapped_column(JSON, default=dict)
    # running / waiting_step / waiting_approval / waiting_time / done / failed / rejected / cancelled
    status: Mapped[str] = mapped_column(String(20), default="running")
    current: Mapped[str | None] = mapped_column(String(20), default=None)  # step id
    results: Mapped[dict] = mapped_column(JSON, default=dict)  # step id -> {status, output, run_id, ...}
    executed: Mapped[int] = mapped_column(Integer, default=0)  # steps started, to stop endless loops
    resume_at: Mapped[datetime | None] = mapped_column(default=None)
    error: Mapped[str] = mapped_column(Text, default="")
    trigger_id: Mapped[int | None] = mapped_column(Integer, default=None)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(default=None)


class ApiToken(Base):
    """A token Claude uses to reach the app for one user: from a paired laptop (desktop app and terminal)
    or from claude.ai sign-in (OAuth). Only the hash is stored."""
    __tablename__ = "api_tokens"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    kind: Mapped[str] = mapped_column(String(20))  # laptop / access / refresh
    name: Mapped[str] = mapped_column(String(200), default="")
    runner_id: Mapped[int | None] = mapped_column(ForeignKey("runners.id"), default=None)  # revoked with the runner
    client_id: Mapped[str | None] = mapped_column(String(64), default=None)  # OAuth client
    expires_at: Mapped[datetime | None] = mapped_column(default=None)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(default=None)
    revoked_at: Mapped[datetime | None] = mapped_column(default=None)


class OAuthClient(Base):  # registered by claude.ai (dynamic client registration)
    __tablename__ = "oauth_clients"
    client_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    redirect_uris: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class OAuthCode(Base):  # one-time sign-in code, PKCE protected, 5 minutes
    __tablename__ = "oauth_codes"
    code_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    client_id: Mapped[str] = mapped_column(String(64))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    redirect_uri: Mapped[str] = mapped_column(String(1000))
    code_challenge: Mapped[str] = mapped_column(String(200))
    expires_at: Mapped[datetime]
    used_at: Mapped[datetime | None] = mapped_column(default=None)


class Trigger(Base):
    """Starts a task or workflow: on a schedule, from a webhook, or when a matching email arrives."""
    __tablename__ = "triggers"
    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    target_type: Mapped[str] = mapped_column(String(10))  # task / workflow
    target_id: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(10))  # schedule / webhook / email
    enabled: Mapped[bool] = mapped_column(default=True)
    # schedule: {"every": "weekdays|daily|weekly|hours", "time": "09:00", "weekday": 0, "hours": 4}
    # email: {"from": "...", "subject": "..."}
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    inputs: Mapped[dict] = mapped_column(JSON, default=dict)  # fixed inputs; may use {{email.from}} etc.
    each_account: Mapped[bool] = mapped_column(default=False)  # one run per account I work on
    secret_hash: Mapped[str | None] = mapped_column(String(64), default=None, index=True)  # webhook
    next_at: Mapped[datetime | None] = mapped_column(default=None)  # schedule (UTC)
    baseline_done: Mapped[bool] = mapped_column(default=False)  # email: first check only remembers what exists
    last_fired_at: Mapped[datetime | None] = mapped_column(default=None)
    last_checked_at: Mapped[datetime | None] = mapped_column(default=None)
    last_error: Mapped[str] = mapped_column(Text, default="")
    fired_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class TriggerSeen(Base):  # emails a trigger has already handled, so each starts at most one run
    __tablename__ = "trigger_seen"
    trigger_id: Mapped[int] = mapped_column(ForeignKey("triggers.id"), primary_key=True)
    key: Mapped[str] = mapped_column(String(300), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class Notification(Base):
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(30))  # approval / failed / interrupted / no_reply / done
    title: Mapped[str] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text, default="")
    link: Mapped[str] = mapped_column(String(300), default="")  # path in the app, e.g. /runs/12
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    read_at: Mapped[datetime | None] = mapped_column(default=None)
    mac_sent_at: Mapped[datetime | None] = mapped_column(default=None)
    chat_sent_at: Mapped[datetime | None] = mapped_column(default=None)


class LibraryItem(Base):
    """A published copy of a task, skill or workflow. Republishing updates it and raises the version."""
    __tablename__ = "library_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(10))  # task / skill / workflow
    source_id: Mapped[int] = mapped_column(Integer)
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    version: Mapped[int] = mapped_column(Integer, default=1)
    content: Mapped[dict] = mapped_column(JSON, default=dict)  # frozen copy
    published_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow)
    __table_args__ = (UniqueConstraint("kind", "source_id"),)


class LibraryComment(Base):
    __tablename__ = "library_comments"
    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("library_items.id"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class LibraryRating(Base):
    __tablename__ = "library_ratings"
    item_id: Mapped[int] = mapped_column(ForeignKey("library_items.id"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    stars: Mapped[int] = mapped_column(Integer)


class Feedback(Base):
    """"How did it go?" on a finished run or workflow run: feeds success rate and time saved."""
    __tablename__ = "feedback"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    run_id: Mapped[int | None] = mapped_column(ForeignKey("runs.id"), default=None, index=True)
    workflow_run_id: Mapped[int | None] = mapped_column(ForeignKey("workflow_runs.id"), default=None, index=True)
    result: Mapped[str] = mapped_column(String(10))  # yes / partly / no
    edits: Mapped[str] = mapped_column(String(10), default="none")  # none / small / large / rejected
    minutes_saved: Mapped[int] = mapped_column(Integer, default=0)
    comment: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
