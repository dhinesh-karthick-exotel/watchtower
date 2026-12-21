"""The app <-> runner API. Both sides import these models, so they stay in step.

All calls go runner -> app over HTTPS under /runner/v1, with "Authorization: Bearer <runner token>".
"""
from typing import Any, Literal

from pydantic import BaseModel

RUN_STATUSES = ["queued", "running", "waiting_approval", "waiting_reply",
                "interrupted", "done", "failed", "cancelled"]


class PairIn(BaseModel):
    code: str
    runner_name: str


class PairOut(BaseModel):
    token: str
    user_name: str
    chat_token: str = ""  # for Claude on this laptop (desktop app, terminal) to use the app as this user


class HeartbeatIn(BaseModel):
    current_run_id: int | None = None
    tool_status: dict[str, Any] = {}


class TaskSpec(BaseModel):
    id: int
    name: str
    mode: Literal["simple", "agent"] = "agent"
    goal: str = ""
    instructions: str = ""
    output_format: str = ""
    done_when: str = ""
    provider: str = "claude"
    model: str = "claude-opus-5-5"
    max_turns: int = 30
    max_budget_usd: float = 2.0
    skills: list[str] = []  # SKILL.md texts


class Resume(BaseModel):
    # start: first turn. action: an approval/rejection was decided. reply: a wait got a reply
    # (or timed out). interrupted: the user pressed Resume.
    kind: Literal["start", "action", "reply", "interrupted"] = "start"
    action_id: int | None = None
    decision: Literal["approved", "rejected"] | None = None
    comment: str = ""
    reply_text: str = ""
    reply_from: str = ""
    timed_out: bool = False
    remind: bool = False  # nobody replied: send one reminder, then wait again


class ClaimOut(BaseModel):
    run_id: int
    input: dict[str, Any]
    session_id: str | None
    task: TaskSpec
    tool_levels: dict[str, str]  # ONLY the tools chosen for this task -> effective level. Others are not offered.
    accounts: list[str]  # account names this user may touch
    resume: Resume
    notes: list[str] = []
    summary: dict[str, Any] | None = None  # running summary so far: facts, people asked, replies, open
    has_knowledge: bool = False  # the task has knowledge collections (enables knowledge.search)
    auto_actions: bool = False  # task/workflow set to "Automatic": internal actions run without approval
    internal_domain: str = ""  # emails only to this domain count as internal


class CatalogItem(BaseModel):
    id: str
    available: bool
    reason: str = ""


class CatalogIn(BaseModel):
    tools: list[CatalogItem]


class KnowledgeQuery(BaseModel):
    query: str


class KnowledgeHit(BaseModel):
    text: str
    source_title: str
    source_uri: str
    updated: str
    score: float = 0.0


class StepIn(BaseModel):
    step_uid: str  # client-generated, makes retries idempotent
    kind: Literal["model", "tool", "approval", "reply", "note", "status", "proposal", "auto_action"]
    tool: str | None = None
    input: Any = None
    output: Any = None
    model: str | None = None
    ms: int | None = None


class ActionIn(BaseModel):
    tool: str
    payload: dict[str, Any]
    kind: Literal["approval", "proposal"] = "approval"


class ActionOut(BaseModel):
    action_id: int
    status: str


class ActionDetail(BaseModel):
    action_id: int
    tool: str
    payload: dict[str, Any]  # the approved (possibly edited) payload
    status: str


class ActionFinishIn(BaseModel):
    ok: bool
    result: Any = None


class WaitIn(BaseModel):
    channel: Literal["chat", "gmail", "mock"] = "mock"
    thread: str
    deadline_iso: str  # ISO 8601
    on_timeout: Literal["remind", "continue", "stop"] = "continue"
    asked: str = ""  # who/what was asked, for the timeline and summary


class WaitOut(BaseModel):
    run_id: int
    channel: str
    thread: str
    since_iso: str
    deadline_iso: str
    on_timeout: str
    reminded: bool = False
    due: bool = True  # live threads are read every REPLY_CHECK_MINUTES (set on the app)
    me: list[str] = []  # the user's email and name: their own messages are not replies


class EmailTriggerOut(BaseModel):
    id: int
    query: str  # Gmail search
    baseline: bool  # first check: only remember what exists


class EventWatchOut(BaseModel):
    key: str  # "t<trigger id>" or "w<workflow run id>"
    source: str  # shared/events.py
    filter: str = ""
    accounts: list[str] = []  # the person's accounts (Salesforce checks look only at these)


class EventsFoundIn(BaseModel):
    items: list[dict[str, Any]] = []  # {"id", "title", "text", "from", "link", "at", "account"?}
    error: str = ""


class EmailsFoundIn(BaseModel):
    emails: list[dict[str, Any]] = []  # {"id", "from", "subject", "text"}
    error: str = ""


class TakeNotificationsIn(BaseModel):
    channel: Literal["mac", "chat"]


class NotificationOut(BaseModel):
    id: int
    title: str
    body: str = ""
    url: str = ""


class TakeNotificationsOut(BaseModel):
    items: list[NotificationOut] = []
    chat_space: str = ""


class ReplyIn(BaseModel):
    text: str = ""
    sender: str = ""
    timed_out: bool = False
    remind: bool = False


class ReportIn(BaseModel):
    # paused: waiting for approval/reply (already recorded). limit: hit turns/budget/no progress.
    status: Literal["done", "failed", "paused", "limit", "cancelled"]
    output: Any = None
    session_id: str | None = None
    # Usage for this turn. Runs use a subscription, so we keep tokens and the model, not money.
    model: str = ""
    tokens_in: int = 0  # input tokens not served from the prompt cache
    cache_read_tokens: int = 0  # input tokens served from the prompt cache
    cache_write_tokens: int = 0  # input tokens written to the prompt cache
    tokens_out: int = 0
    error: str = ""
    summary: dict[str, Any] | None = None


class ControlOut(BaseModel):
    cancelled: bool
    notes: list[str] = []
