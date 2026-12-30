"""Simulated model calls: each one is a new ``claude -p`` process, on a Claude plan, not Bedrock.

``claude`` is offered the call's tools by name and stopped when its first message is complete. That message is
the answer, so FactFlow runs the tools and checks the output, as with Bedrock. The earlier turns of a
conversation go as one text, and the temperature and the output limit can't be set.
"""

import asyncio
import json
import os
import re
import shutil
import signal
import sys
import tempfile
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

from strands.models import Model

from ..config import ReleaseSettings
from ..execution import RunBudgetExceededError, current_budget
from ..setup import STAGE_AGENTS, Setup

name = "claude_code"
# The app's model ID to Claude Code's name. Only the models that were tried.
MODELS = {
    "au.anthropic.claude-sonnet-4-6": "claude-sonnet-4-6",
    "au.anthropic.claude-haiku-4-5-20251001-v1:0": "claude-haiku-4-5-20251001",
}
CALL_SECONDS = 300
SERVER = "f"  # The tools' server; claude calls a tool of it mcp__f__<name>.
TOOL_PREFIX = f"mcp__{SERVER}__"
TOOLS_SERVER = Path(__file__).with_name("claude_code_tools.py")
# claude could be pointed at Bedrock or a billed key by these, and a Claude Code session would leak into it.
DROPPED = ("AWS_", "ANTHROPIC_", "CLAUDE", "LANGFUSE_", "MODELLM_")
SWITCHES = {"CLAUDE_CODE_DISABLE_THINKING": "1", "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}


class ClaudeCodeError(RuntimeError):
    """One simulated call failed."""


def check(setup: Setup, settings: ReleaseSettings) -> None:
    for stage, agent in STAGE_AGENTS.items():
        model = setup.model_id(stage, settings)
        if model not in MODELS:
            raise ValueError(f"{agent}.model can't be simulated: {model}. The models are {', '.join(MODELS)}")
    if not shutil.which("claude"):
        raise ValueError("A simulated run needs the claude command, which was not found")


def build(*, model_id: str, **_bedrock_only) -> "ClaudeCodeModel":
    return ClaudeCodeModel(model_id)


class ClaudeCodeModel(Model):
    def __init__(self, model_id: str):
        if model_id not in MODELS:
            raise ValueError(f"This model can't be simulated: {model_id}")
        self.model_id = model_id
        self.call_record = {"provider": name, "model": MODELS[model_id]}
        self.client = SimpleNamespace(meta=SimpleNamespace(region_name="claude-code"))  # No AWS region answers.
        self.budget = current_budget()

    def get_config(self):
        return {"model_id": self.model_id}

    def update_config(self, **config):
        pass

    async def structured_output(self, *args, **kwargs):
        raise NotImplementedError("FactFlow asks for its output format as a tool")
        yield

    async def stream(self, messages, tool_specs=None, system_prompt=None, *, tool_choice=None, **kwargs):
        specs = tool_specs or []
        if tool_choice and "tool" in tool_choice:
            specs = [spec for spec in specs if spec["name"] == tool_choice["tool"]["name"]]
        tools = [{"name": spec["name"], "description": spec["description"],
                  "inputSchema": spec["inputSchema"]["json"]} for spec in specs]
        text = _as_text(messages)
        started = time.monotonic()
        blocks, stop_reason, usage = await self._ask(system_prompt or "", text, tools)
        self._record_usage(usage)

        offered = {tool["name"] for tool in tools}
        content = []
        for block in blocks:
            if block["type"] == "text" and block["text"]:
                content.append(({}, {"text": block["text"]}))
            elif block["type"] == "tool_use":
                tool = block["name"].removeprefix(TOOL_PREFIX)
                if tool not in offered:
                    raise ClaudeCodeError(f"claude called a tool that wasn't offered: {_clean(tool)}")
                use = {"toolUseId": f"sim_{uuid.uuid4().hex[:16]}", "name": tool}
                content.append(({"toolUse": use}, {"toolUse": {"input": json.dumps(block["input"])}}))
        if stop_reason != "max_tokens":
            if any("toolUse" in start for start, _ in content):
                stop_reason = "tool_use"
            elif stop_reason in ("end_turn", "stop_sequence"):
                stop_reason = "end_turn"
            else:
                raise ClaudeCodeError(f"claude stopped without an answer: {_clean(str(stop_reason))}")

        yield {"messageStart": {"role": "assistant"}}
        for start, delta in content:
            yield {"contentBlockStart": {"start": start}}
            yield {"contentBlockDelta": {"delta": delta}}
            yield {"contentBlockStop": {}}
        yield {"messageStop": {"stopReason": stop_reason}}
        # Zero tokens: nothing is billed, so the run's cost stays zero. What claude used is in call_record.
        yield {"metadata": {"usage": {"inputTokens": 0, "outputTokens": 0, "totalTokens": 0},
                            "metrics": {"latencyMs": int((time.monotonic() - started) * 1000)}}}

    def _record_usage(self, usage: dict) -> None:
        total = self.call_record.get("usage", {})
        keys = {"inputTokens": "input_tokens", "outputTokens": "output_tokens",
                "cacheReadInputTokens": "cache_read_input_tokens",
                "cacheWriteInputTokens": "cache_creation_input_tokens"}
        # A new mapping each time, so that an event already recorded doesn't change.
        self.call_record["usage"] = {ours: total.get(ours, 0) + (usage.get(theirs) or 0)
                                     for ours, theirs in keys.items()}

    async def _ask(self, system_prompt: str, text: str, tools: list[dict]) -> tuple[list, str | None, dict]:
        """Start one ``claude``, and return its first message's blocks, stop reason and usage."""
        with tempfile.TemporaryDirectory(prefix="modellm-claude-") as folder:
            tools_file = Path(folder, "tools.json")
            tools_file.write_text(json.dumps(tools), encoding="utf-8")
            empty = Path(folder, "empty")
            empty.mkdir()
            servers = {"mcpServers": {SERVER: {
                "command": sys.executable, "args": ["-I", str(TOOLS_SERVER), str(tools_file)]}}}
            command = [
                "claude", "-p", "--setting-sources", "", "--disable-slash-commands", "--tools", "",
                "--system-prompt", system_prompt, "--output-format", "stream-json", "--verbose",
                "--include-partial-messages", "--no-session-persistence", "--mcp-config", json.dumps(servers),
                "--strict-mcp-config", "--model", MODELS[self.model_id],
            ]
            environment = {key: value for key, value in os.environ.items() if not key.startswith(DROPPED)}
            try:
                process = await asyncio.create_subprocess_exec(
                    *command, cwd=empty, env={**environment, **SWITCHES}, stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                    start_new_session=True, limit=2**26)  # One line can hold a whole answer.
            except OSError as exc:
                self._stop_run(f"claude can't be started: {type(exc).__name__}")
            seen = {"init": None, "rejected": None, "error": {}}
            try:
                async with asyncio.timeout(CALL_SECONDS):
                    process.stdin.write(text.encode())  # Not drained: claude may end without reading it.
                    process.stdin.close()
                    answer = await self._read(process, tools, seen)
                    if answer:
                        return answer
                    code = await process.wait()
            except TimeoutError:
                if seen["rejected"] or seen["error"]:  # Why it failed is known, though it didn't end.
                    self._fail(seen, None)
                raise ClaudeCodeError(f"claude gave no answer within {CALL_SECONDS} seconds") from None
            finally:
                try:
                    os.killpg(process.pid, signal.SIGKILL)  # The tools' server with it.
                except ProcessLookupError:
                    pass
                await process.wait()
            self._fail(seen, code)

    async def _read(self, process, tools: list[dict], seen: dict) -> tuple[list, str | None, dict] | None:
        """Read until the first message is complete. None: the output ended, or said the call failed."""
        blocks, stop_reason, usage = [], None, {}
        async for line in process.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            kind = event.get("type")
            if kind == "system" and event.get("subtype") == "init":
                seen["init"] = event
                if (source := event.get("apiKeySource")) not in (None, "none"):  # Such as a key kept by /login.
                    self._stop_run(f"claude would bill an API key, not a Claude plan (from {_clean(str(source))})")
                connected = any(server.get("name") == SERVER and server.get("status") == "connected"
                                for server in event.get("mcp_servers", []))
                missing = [tool["name"] for tool in tools if TOOL_PREFIX + tool["name"] not in event.get("tools", [])]
                if tools and (not connected or missing):
                    raise ClaudeCodeError("claude didn't get the tools: "
                                          + (f"missing {', '.join(missing)}" if connected else "no connection"))
            elif kind == "rate_limit_event":
                limit = event.get("rate_limit_info", {})
                if limit.get("status") == "rejected":
                    seen["rejected"] = limit
            elif kind == "assistant":
                if event.get("error") or event.get("is_api_error_message"):  # Claude Code's words, not the model's.
                    seen["error"].update(error=event.get("error"), status=event.get("api_error_status"),
                                         text=_text_of(event))
                else:
                    blocks.extend(event["message"]["content"])
            elif kind == "stream_event":
                part = event["event"]
                if part["type"] == "message_start":  # A second start is claude trying again.
                    blocks, stop_reason = [], None
                    usage = dict(part["message"].get("usage") or {})
                elif part["type"] == "message_delta":
                    stop_reason = part["delta"].get("stop_reason")
                    usage["output_tokens"] = (part.get("usage") or {}).get("output_tokens", 0)
                elif part["type"] == "message_stop" and not seen["error"]:
                    if seen["init"] is None:
                        raise ClaudeCodeError("claude didn't say which tools it has")
                    return blocks, stop_reason, usage
            elif kind == "result" and event.get("is_error"):
                seen["error"].update(status=event.get("api_error_status") or seen["error"].get("status"),
                                     # A failed call's subtype can still say "success".
                                     type=event.get("api_error_type")
                                     or (None if event.get("subtype") == "success" else event.get("subtype")),
                                     text=event.get("result") or seen["error"].get("text"))
                return None
        return None

    def _fail(self, seen: dict, code: int | None):
        """Stop the run if no later call could succeed; otherwise fail this call."""
        error = seen["error"]
        said = _clean(str(error.get("text") or ""))
        said = f": {said}" if said else ""
        words = str(error.get("text") or "").lower()
        status = error.get("status")
        if seen["rejected"] or status == 429 or error.get("error") == "rate_limit" \
                or "usage limit" in words or "hit your limit" in words:
            self._stop_run(f"The Claude plan's limit is reached{said}")
        if status in (401, 403) or error.get("error") == "authentication_failed" or "not logged in" in words:
            self._stop_run(f"claude is not logged in{said}")
        if seen["init"] is None and not error:
            self._stop_run(f"claude didn't start (exit code {code})")
        facts = [str(value) for value in (error.get("error"), status and f"HTTP {status}", error.get("type")) if value]
        raise ClaudeCodeError(f"claude failed ({', '.join([*facts, f'exit code {code}'])}){said}")

    def _stop_run(self, reason: str):
        if self.budget:
            self.budget.stop(reason)
        raise RunBudgetExceededError(reason)


def _text_of(event: dict) -> str:
    content = event.get("message", {}).get("content") or []
    return " ".join(block.get("text", "") for block in content if isinstance(block, dict))


def _clean(text: str) -> str:
    """One short line of what claude said, without addresses or identifiers."""
    line = text.strip().split("\n")[0]
    line = re.sub(r"\S+@\S+|\b[\w-]*\d[\w-]{15,}\b|\b(?:sk|req|msg|org)[-_][\w-]+", "[removed]", line)
    return line[:200]


def _as_text(messages: list) -> str:
    """Strands' messages as the one text ``claude -p`` takes. A kind of block not known here is refused."""
    written = []
    for message in messages:
        parts = []
        for block in message["content"]:
            if "cachePoint" in block:
                continue
            if "text" in block:
                parts.append(block["text"])
            elif "toolUse" in block:
                use = block["toolUse"]
                parts.append(f"[Call {use['toolUseId']}] You called the tool `{use['name']}` with:\n"
                             f"{json.dumps(use['input'], default=str)}")
            elif "toolResult" in block:
                result = block["toolResult"]
                parts.append(f"[Result of call {result['toolUseId']}] status: {result.get('status', 'success')}\n"
                             + "\n".join(_result_part(part) for part in result["content"]))
            else:
                raise ClaudeCodeError(f"A simulated call can't send this kind of content: {', '.join(block)}")
        written.append((message["role"], "\n".join(parts)))
    if len(written) == 1 and written[0][0] == "user":
        return written[0][1]
    speakers = {"user": "To you", "assistant": "You"}
    return ("The conversation so far is below, in order. Take the next step.\n\n"
            + "\n\n".join(f"## {speakers[role]}\n{body}" for role, body in written))


def _result_part(part: dict) -> str:
    if "text" in part:
        return part["text"]
    if "json" in part:
        return json.dumps(part["json"], default=str)
    raise ClaudeCodeError(f"A simulated call can't send this kind of tool result: {', '.join(part)}")
