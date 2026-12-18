import pytest

from runner.config import ConfigError, check_auth_mode
from shared.permissions import ALLOW, APPROVE, DENY, DRAFT, PROPOSE, READ, WRITE, decide, effective_level


def test_task_can_only_make_levels_stricter():
    assert effective_level("auto", None) == "approval"  # the old "act automatically" now means approval
    assert effective_level("read", "auto") == "read"  # never looser
    assert effective_level(None, None) == "approval"  # default is "act with approval"


@pytest.mark.parametrize("kind,level,expected", [
    (None, "approval", DENY),             # unknown tool
    (READ, "off", DENY),
    (READ, "read", ALLOW),
    (DRAFT, "read", DENY),
    (DRAFT, "draft", ALLOW),
    (WRITE, "read", DENY),
    (WRITE, "draft", PROPOSE),            # draft only: saved as a proposal, never executed
    (WRITE, "approval", APPROVE),
    (WRITE, "auto", APPROVE),             # no action ever runs on its own, Chat and Jira included
])
def test_decide(kind, level, expected):
    assert decide(kind, level) == expected


def test_auth_mode_switch_needs_no_code_change():
    check_auth_mode("claude_login", {})
    check_auth_mode("api_key", {"ANTHROPIC_API_KEY": "x"})
    with pytest.raises(ConfigError, match="claude_login"):
        check_auth_mode("claude_login", {"ANTHROPIC_API_KEY": "x"})  # would be billed by accident
    with pytest.raises(ConfigError):
        check_auth_mode("api_key", {})
    with pytest.raises(ConfigError):
        check_auth_mode("something", {})


@pytest.mark.parametrize("tool,args,expected", [
    ("chat.send_message", {"conversationId": "spaces/x", "messageText": "hi"}, True),
    ("jira.add_comment", {"issue": "CS-1", "body": "x"}, True),
    ("jira.create_issue", {"summary": "x"}, True),
    ("gmail.send_message", {"to": ["a@exotel.com", "B <b@Exotel.com>"]}, True),
    ("gmail.send_message", {"to": "a@exotel.com, dana@acme.example"}, False),   # one customer: approval
    ("gmail.send_message", {"to": "a@exotel.com", "cc": ["x@acme.example"]}, False),
    ("gmail.send_message", {"to": "a@exotel.com.evil.example"}, False),
    ("gmail.send_message", {}, False),
    ("gmail.reply", {"threadId": "t"}, False),                                    # goes to whoever is on the thread
    ("sf.update_opportunity", {"account": "Acme"}, False),                      # Salesforce: always approval
])
def test_automatic_only_covers_internal_actions(tool, args, expected):
    from shared.permissions import runs_automatically
    assert runs_automatically(tool, args, "exotel.com") is expected
