"""Permission levels, shared by the app (to build the run bundle) and the runner (to enforce).

Rules from the spec:
- The user picks a default level per tool. A task can make it stricter, never looser.
- No action runs on its own: every WRITE (email, Chat, Jira, Salesforce...) needs the user's approval.
  The old "auto" level is read as "approval".
- Except: a task or workflow switched to "Automatic" runs internal actions without approval (Chat, Jira,
  emails only to the company's own domain). Customer emails and Salesforce changes still always need approval.
- Unknown tools are denied.
"""

LEVELS = ["off", "read", "draft", "approval"]  # strictest -> loosest


def normal(level: str | None) -> str | None:
    return "approval" if level == "auto" else level
READ, DRAFT, WRITE = "READ", "DRAFT", "WRITE"

ALLOW, DENY, PROPOSE, APPROVE = "allow", "deny", "propose", "approve"


def stricter(a: str, b: str) -> str:
    return a if LEVELS.index(a) <= LEVELS.index(b) else b


def effective_level(user_default: str | None, task_level: str | None) -> str:
    """User default (fallback 'approval'), tightened by the task's setting if any."""
    level = normal(user_default) or "approval"
    if task_level:
        level = stricter(level, normal(task_level))
    return level


def decide(kind: str | None, level: str | None) -> str:
    """What to do with one tool call. kind=None means the tool is unknown."""
    if kind is None or level is None or level == "off":
        return DENY
    if kind == READ:
        return ALLOW
    if kind == DRAFT:
        return ALLOW if level in ("draft", "approval") else DENY
    # WRITE
    if level == "read":
        return DENY
    if level == "draft":
        return PROPOSE  # saved in the app as a proposal, never executed
    return APPROVE


INTERNAL_ONLY_TOOLS = {"chat.send_message", "jira.add_comment", "jira.create_issue"}
EMAIL_TOOLS = {"gmail.send_message"}  # gmail.reply goes to whoever is on the thread: always approval


def _addresses(v) -> list[str]:
    if isinstance(v, str):
        v = v.replace(";", ",").split(",")
    return [a.strip().lower().rsplit("<", 1)[-1].rstrip(">").strip() for a in (v or []) if str(a).strip()]


def runs_automatically(tool_id: str, args: dict, internal_domain: str) -> bool:
    """For an "Automatic" task: may this action run without approval? Only internal ones."""
    if tool_id in INTERNAL_ONLY_TOOLS:
        return True
    if tool_id in EMAIL_TOOLS and internal_domain:
        to = [a for k in ("to", "cc", "bcc") for a in _addresses(args.get(k))]
        return bool(to) and all(a.endswith("@" + internal_domain.lower().lstrip("@")) for a in to)
    return False
