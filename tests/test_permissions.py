import pytest

from runner.config import ConfigError, check_auth_mode
from shared.permissions import ALLOW, APPROVE, DENY, DRAFT, PROPOSE, READ, WRITE, decide, effective_level


def test_task_can_only_make_levels_stricter():
    assert effective_level("auto", "approval") == "approval"
    assert effective_level("read", "auto") == "read"  # never looser
    assert effective_level(None, None) == "approval"  # default is "act with approval"


@pytest.mark.parametrize("kind,level,auto_ok,expected", [
    (None, "auto", True, DENY),           # unknown tool
    (READ, "off", False, DENY),
    (READ, "read", False, ALLOW),
    (DRAFT, "read", False, DENY),
    (DRAFT, "draft", False, ALLOW),
    (WRITE, "read", False, DENY),
    (WRITE, "draft", False, PROPOSE),     # draft only: saved as a proposal, never executed
    (WRITE, "approval", False, APPROVE),
    (WRITE, "auto", False, APPROVE),      # customer email / Salesforce: auto is not allowed
    (WRITE, "auto", True, ALLOW),         # chat to a colleague / Jira comment
])
def test_decide(kind, level, auto_ok, expected):
    assert decide(kind, level, auto_ok) == expected


def test_auth_mode_switch_needs_no_code_change():
    check_auth_mode("claude_login", {})
    check_auth_mode("api_key", {"ANTHROPIC_API_KEY": "x"})
    with pytest.raises(ConfigError, match="claude_login"):
        check_auth_mode("claude_login", {"ANTHROPIC_API_KEY": "x"})  # would be billed by accident
    with pytest.raises(ConfigError):
        check_auth_mode("api_key", {})
    with pytest.raises(ConfigError):
        check_auth_mode("something", {})
