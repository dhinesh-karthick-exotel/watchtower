"""A scripted provider for tests: plays back tool calls without calling any AI.
It keeps its own 'session' state, like a real provider keeps the conversation on disk.
Connector tools (live mode) are 'run by the provider', like Claude runs claude.ai connectors."""
import uuid

from runner.providers.base import TaskResult


class FakeProvider:
    def __init__(self, script: list[tuple]):
        # ("tool", tool_id, args) or ("final", text)
        self.script = script
        self.positions: dict[str, int] = {}
        self.inputs: list[str] = []  # every message the 'model' received
        self.offered: list[list[str]] = []  # tool ids offered on each turn
        self.tool_results: list[tuple[str, str]] = []
        self.connector_calls: list[tuple[str, dict]] = []  # connector calls that actually ran

    async def run_task(self, task, input, session_id, host) -> TaskResult:
        sid = session_id or str(uuid.uuid4())
        self.inputs.append(input)
        self.offered.append([t.id for t in host.tools])
        i = self.positions.get(sid, 0)
        while i < len(self.script):
            step = self.script[i]
            i += 1
            if step[0] == "final":
                self.positions[sid] = i
                await host.log_model(step[1], "fake")
                return TaskResult(result=step[1], cost_usd=0.01, session_id=sid, tokens_in=100, tokens_out=20)
            _, tool_id, args = step
            decision = await host.check(tool_id, args)
            if not decision.allow:
                out = f"DENIED: {decision.message}"
            elif host.is_external(tool_id):
                self.connector_calls.append((tool_id, args))
                out = "connector ok" + await host.after_external(tool_id, args, {"ok": True})
            else:
                out = await host.call(tool_id, args)
            self.tool_results.append((tool_id, out))
            if host.should_stop:
                self.positions[sid] = i
                return TaskResult(cost_usd=0.01, session_id=sid, tokens_in=100, tokens_out=20)
        self.positions[sid] = i
        return TaskResult(status="failed", error="script ended", session_id=sid)
