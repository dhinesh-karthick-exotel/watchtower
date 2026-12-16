"""Permission levels, shared by the app (to build the run bundle) and the runner (to enforce).

Rules from the spec:
- The user picks a default level per tool. A task can make it stricter, never looser.
- "auto" is only allowed for tools marked auto_ok (Chat to colleagues, Jira comments).
  Customer email and Salesforce writes are never auto_ok, so they always need approval.
- Unknown tools are denied.
"""

LEVELS = ["off", "read", "draft", "approval", "auto"]  # strictest -> loosest
READ, DRAFT, WRITE = "READ", "DRAFT", "WRITE"

ALLOW, DENY, PROPOSE, APPROVE = "allow", "deny", "propose", "approve"


def stricter(a: str, b: str) -> str:
    return a if LEVELS.index(a) <= LEVELS.index(b) else b


def effective_level(user_default: str | None, task_level: str | None) -> str:
    """User default (fallback 'approval'), tightened by the task's setting if any."""
    level = user_default or "approval"
    if task_level:
        level = stricter(level, task_level)
    return level


def decide(kind: str | None, level: str | None, auto_ok: bool = False) -> str:
    """What to do with one tool call. kind=None means the tool is unknown."""
    if kind is None or level is None or level == "off":
        return DENY
    if kind == READ:
        return ALLOW
    if kind == DRAFT:
        return ALLOW if level in ("draft", "approval", "auto") else DENY
    # WRITE
    if level == "read":
        return DENY
    if level == "draft":
        return PROPOSE  # saved in the app as a proposal, never executed
    if level == "auto" and auto_ok:
        return ALLOW
    return APPROVE
