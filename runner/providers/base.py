"""The one interface every AI provider implements:

    run_task(task, input, session_id, host) -> TaskResult(result, session_id, tokens, ...)

`host` (runner.engine.ToolHost) gives the provider the tool list, the permission check
(host.check), tool execution (host.call), step logging and host.should_stop. Tools, permissions,
approvals, waiting and run logs all live there, so a new provider only adapts its own SDK.
"""
from dataclasses import dataclass
from typing import Protocol


@dataclass
class TaskResult:
    result: str = ""
    session_id: str | None = None
    status: str = "done"  # done / failed / limit
    model: str = ""
    tokens_in: int = 0  # not from the prompt cache
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    tokens_out: int = 0
    error: str = ""


class Provider(Protocol):
    async def run_task(self, task, input: str, session_id: str | None, host) -> TaskResult: ...
