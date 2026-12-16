"""ClaudeAgentRunner: the only Claude-specific file. Uses the Claude Agent SDK.

- Claude gets NO built-in tools (no shell, files or web): tools=[].
- It gets only the tools chosen for this task: our own tools from an in-process MCP server named
  "engine", plus the chosen claude.ai connector tools (Gmail, Chat, Jira...).
- Every other connector tool is removed with disallowed_tools, so Claude never sees it. When the task
  uses no connector tools, strict_mcp_config=True loads no outside MCP servers at all.
- Every tool call goes through a PreToolUse hook that asks host.check(): permissions are enforced in code.
- To pause (approval or wait), the hook returns continue=False, so the Claude process ends. The session
  stays on this laptop and is resumed later with resume=session_id.
- setting_sources=[] so the user's own Claude Code settings, hooks and CLAUDE.md are not loaded.
"""
from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, HookMatcher, ResultError, ResultMessage,
                              TextBlock, create_sdk_mcp_server, query, tool)

from runner.config import check_auth_mode, data_dir
from runner.providers.base import TaskResult
from runner.providers.claude_connectors import all_tool_names, resolve
from runner.tools import IMPLS, sdk_name

LOCAL = "mcp__engine__"


class ClaudeAgentRunner:
    def __init__(self, auth_mode: str, connectors: dict[str, dict] | None = None):
        check_auth_mode(auth_mode)  # stops if an API key would be used by accident
        self.connectors = connectors or {}  # from claude_connectors.discover()
        self.workdir = data_dir() / "claude-work"  # sessions are stored per working directory
        self.workdir.mkdir(exist_ok=True)

    @staticmethod
    def _env(uses_connectors: bool) -> dict:
        env = {
            # Prompt cache for 1 hour instead of 5 minutes: runs pause for approvals and replies and then
            # resume the same session, so the conversation so far is read from cache, not re-sent fresh.
            "ENABLE_PROMPT_CACHING_1H": "1",
        }
        if uses_connectors:
            # claude.ai connectors load in the background; without this, a fast first turn starts without them.
            env["MCP_CONNECTION_NONBLOCKING"] = "false"
        return env

    def _local_tools(self, host, tools):
        def make(t):
            @tool(sdk_name(t.id), t.description, IMPLS[t.id].schema)
            async def fn(args):
                return {"content": [{"type": "text", "text": await host.call(t.id, args)}]}
            return fn
        return [make(t) for t in tools]

    async def run_task(self, task, input, session_id, host) -> TaskResult:
        tools = host.tools
        local = [t for t in tools if not host.is_external(t.id)]
        names: dict[str, str] = {LOCAL + sdk_name(t.id): t.id for t in local}  # Claude's name -> our tool id
        for t in tools:
            if host.is_external(t.id) and (full := resolve(t, self.connectors)):
                names[full] = t.id
        uses_connectors = any(not n.startswith(LOCAL) for n in names)
        hidden = [n for n in all_tool_names(self.connectors) if n not in names] if uses_connectors else []

        async def pre_tool(data, tool_use_id, context):
            tool_id = names.get(data.get("tool_name", ""))
            if tool_id is None:
                allow, message = False, f"Tool '{data.get('tool_name')}' is not enabled for this task."
            else:
                d = await host.check(tool_id, data.get("tool_input") or {})
                allow, message = d.allow, d.message
            out = {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                          "permissionDecision": "allow" if allow else "deny",
                                          "permissionDecisionReason": message}}
            if host.should_stop:
                out.update({"continue_": False, "stopReason": message})
            return out

        async def post_tool(data, tool_use_id, context):
            tool_id = names.get(data.get("tool_name", ""))
            out = {}
            if tool_id and host.is_external(tool_id):
                extra = await host.after_external(tool_id, data.get("tool_input") or {}, data.get("tool_response"))
                if extra:
                    out["hookSpecificOutput"] = {"hookEventName": "PostToolUse", "additionalContext": extra}
            if host.should_stop:
                out.update({"continue_": False, "stopReason": "Run paused"})
            return out

        options = ClaudeAgentOptions(
            tools=[],
            mcp_servers={"engine": create_sdk_mcp_server(name="engine", tools=self._local_tools(host, local))},
            strict_mcp_config=not uses_connectors,
            allowed_tools=list(names),  # the hook still runs first and can deny
            disallowed_tools=hidden,
            env=self._env(uses_connectors),
            hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[pre_tool])],
                   "PostToolUse": [HookMatcher(matcher=None, hooks=[post_tool])]},
            setting_sources=[],
            system_prompt=host.system_prompt,
            model=task.model,
            max_turns=min(task.max_turns, 5) if task.mode == "simple" else task.max_turns,
            max_budget_usd=task.max_budget_usd,
            resume=session_id,
            cwd=str(self.workdir),
        )

        res = TaskResult(session_id=session_id, model=task.model)
        texts: list[str] = []
        try:
            async for msg in query(prompt=input, options=options):
                if isinstance(msg, AssistantMessage):
                    res.model = msg.model or res.model
                    text = "".join(b.text for b in msg.content if isinstance(b, TextBlock))
                    if text.strip():
                        texts.append(text)
                        await host.log_model(text, msg.model)
                elif isinstance(msg, ResultMessage):
                    self._read_result(msg, res, texts, host)
        except ResultError:
            # The CLI yields the error ResultMessage (already read above, with its usage), then exits non-zero.
            if res.status == "done" and not host.should_stop:
                res.status, res.error = "failed", res.error or "Claude returned an error"
        return res

    @staticmethod
    def _read_result(msg: ResultMessage, res: TaskResult, texts: list[str], host):
        usage = msg.usage or {}
        res.session_id = msg.session_id or res.session_id
        res.tokens_in = usage.get("input_tokens", 0)
        res.cache_read_tokens = usage.get("cache_read_input_tokens", 0)
        res.cache_write_tokens = usage.get("cache_creation_input_tokens", 0)
        res.tokens_out = usage.get("output_tokens", 0)
        res.result = msg.result or (texts[-1] if texts else "")
        if msg.subtype in ("error_max_turns", "error_max_budget_usd"):
            what = "turn limit" if msg.subtype == "error_max_turns" else "budget limit"
            res.status, res.error = "limit", f"Stopped at the {what}. Add a note if needed, then Resume."
        elif msg.is_error and not host.should_stop:
            res.status, res.error = "failed", "; ".join(msg.errors or []) or msg.subtype
