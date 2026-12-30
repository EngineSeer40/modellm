"""Simulated model calls. ``claude`` is replaced by a script; Strands, the format check, the budget and the
tools' server are the real ones.
"""

import json
import os
import sys
import time
from pathlib import Path
from typing import Literal

import botocore.session
import pytest
from pydantic import BaseModel
from strands import tool

from src import agent_runtime
from src.config import ReleaseSettings, use_settings
from src.execution import use_budget
from src.providers import claude_code
from src.setup import AgentSetup, Setup, use_setup
from src.workflow import run

# Takes the next of the queued answers, after listing its tools from the server it was told to start.
FAKE = """
import json, os, subprocess, sys, time
from pathlib import Path

folder = Path(__file__).parent
argv = sys.argv[1:]
given = sys.stdin.read()
server = json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]["f"]
ask = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
       {"jsonrpc": "2.0", "method": "notifications/initialized"},
       {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
said = subprocess.run([server["command"], *server["args"]], input="".join(json.dumps(m) + "\\n" for m in ask),
                      capture_output=True, text=True, check=True).stdout
tools = json.loads(said.splitlines()[1])["result"]["tools"]
with open(folder / "calls.jsonl", "a") as log:
    log.write(json.dumps({"argv": argv, "stdin": given, "tools": tools, "env": dict(os.environ),
                          "cwd": os.getcwd(), "in_cwd": os.listdir(), "pid": os.getpid()}) + "\\n")
queue = json.loads((folder / "queue.json").read_text())
answer = queue.pop(0)
(folder / "queue.json").write_text(json.dumps(queue))


def send(**event):
    print(json.dumps(event), flush=True)


def stream(**event):
    send(type="stream_event", event=event)


send(type="system", subtype="init", apiKeySource="/login managed key" if answer == "billed" else "none", mcp_servers=[{"name": "f", "status": "connected"}],
     tools=["mcp__f__" + item["name"] for item in tools])
if answer in ("silent", "billed"):
    time.sleep(60)
elif answer in ("limit", "logged_out", "unavailable"):
    status, error, words = {"limit": (429, "rate_limit", "You've hit your limit, someone@example.com"),
                            "logged_out": (None, "authentication_failed", "Not logged in. Please run /login"),
                            "unavailable": (529, "server_error", "Overloaded")}[answer]
    if answer == "limit":
        send(type="rate_limit_event", rate_limit_info={"status": "rejected"})
    send(type="assistant", error=error, is_api_error_message=True, api_error_status=status,
         message={"content": [{"type": "text", "text": words}]})
    send(type="result", subtype="success", is_error=True, api_error_status=status, result=words)
    sys.exit(1)
else:
    stream(type="message_start", message={"usage": {"input_tokens": 3, "cache_creation_input_tokens": 100}})
    for name, value in answer:
        block = ({"type": "text", "text": value} if name == "text"
                 else {"type": "tool_use", "id": "theirs", "name": "mcp__f__" + name, "input": value})
        send(type="assistant", message={"content": [block]})
    stream(type="message_delta", delta={"stop_reason": "end_turn" if answer[-1][0] == "text" else "tool_use"},
           usage={"output_tokens": 7})
    stream(type="message_stop")
    time.sleep(60)  # The caller stops it here.
"""


class Response(BaseModel):
    value: Literal["ok"]


class Claude:
    def __init__(self, folder: Path):
        self.folder = folder

    def answers(self, *queued):
        (self.folder / "queue.json").write_text(json.dumps(queued))

    @property
    def calls(self) -> list[dict]:
        log = self.folder / "calls.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


@pytest.fixture
def claude(tmp_path, monkeypatch) -> Claude:
    for name in list(os.environ):
        if name.startswith("MODELLM_"):
            monkeypatch.delenv(name)
    folder = tmp_path / "bin"
    folder.mkdir()
    script = folder / "claude"
    script.write_text(f"#!{sys.executable}\n{FAKE}")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    return Claude(folder)


def ask(events: list, tools: list | None = None) -> Response:
    """One agent's call, as a run makes it."""
    return agent_runtime.invoke("Say ok.", Response, "conceptual modelling",
                                lambda *event: events.append(event), "Be brief.", tools)


@pytest.fixture
def simulated(claude):
    settings = ReleaseSettings()
    with use_settings(settings), use_setup(Setup(provider="claude_code")), use_budget(settings) as budget:
        yield budget


def details(events: list, kind: str) -> list[dict]:
    return [event[3] for event in events if event[1] == kind]


def stopped(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def test_the_tools_factflow_runs_and_then_the_answer(claude, simulated):
    ran, events = [], []

    @tool
    def count_rows(table: str) -> str:
        """Count a table's rows."""
        ran.append(table)
        return "72 rows"

    claude.answers([("text", "Counting."), ("count_rows", {"table": "calls"})], [("Response", {"value": "ok"})])

    assert ask(events, [count_rows]).value == "ok"

    first, second = claude.calls
    assert ran == ["calls"]
    assert [item["name"] for item in first["tools"]] == ["count_rows", "Response"]
    assert first["tools"][0]["inputSchema"]["properties"]["table"]["type"] == "string"
    assert first["stdin"] == "Say ok."
    assert "You called the tool `count_rows`" in second["stdin"] and "72 rows" in second["stdin"]
    assert "status: success" in second["stdin"]
    assert first["argv"][first["argv"].index("--model") + 1] == "claude-sonnet-4-6"
    assert first["argv"][first["argv"].index("--system-prompt") + 1] == "Be brief."
    assert all(stopped(call["pid"]) for call in claude.calls)
    # Nothing is billed; what claude used is beside its model's name.
    assert (simulated.calls, simulated.cost, simulated.usage_unknown) == (2, 0, False)
    started, completed = details(events, "model_call")
    assert started["call_record"] == {"provider": "claude_code", "model": "claude-sonnet-4-6"}
    assert completed["call_record"]["usage"] == {"inputTokens": 6, "outputTokens": 14,
                                                 "cacheReadInputTokens": 0, "cacheWriteInputTokens": 200}
    assert completed["accumulated_usage"]["totalTokens"] == 0


def test_a_forced_output_tool_is_the_only_one_offered(claude, simulated):
    @tool
    def count_rows(table: str) -> str:
        """Count a table's rows."""
        return "none"

    claude.answers([("text", "It is ok.")], [("Response", {"value": "ok"})])

    assert ask([], [count_rows]).value == "ok"

    assert [[item["name"] for item in call["tools"]] for call in claude.calls] \
        == [["count_rows", "Response"], ["Response"]]
    assert "## You\nIt is ok." in claude.calls[1]["stdin"]


def test_a_wrong_format_is_sent_back_by_factflows_own_check(claude, simulated):
    claude.answers([("Response", {"value": "purple"})], [("Response", {"value": "ok"})])

    assert ask([]).value == "ok"

    again = claude.calls[1]["stdin"]
    assert "purple" in again and "status: error" in again


def test_a_call_without_an_answer_is_stopped(claude, simulated, monkeypatch):
    monkeypatch.setattr(claude_code, "CALL_SECONDS", 2)
    claude.answers("silent")
    started = time.monotonic()

    with pytest.raises(Exception, match="no answer within 2 seconds"):
        ask([])

    assert time.monotonic() - started < 30
    assert stopped(claude.calls[0]["pid"])
    assert not Path(claude.calls[0]["cwd"]).exists()
    assert simulated.stopped is None  # Only this call failed.


def test_the_plans_limit_stops_later_calls_and_is_the_runs_reason(claude, tmp_path):
    accounts, teams = tmp_path / "accounts.csv", tmp_path / "teams.csv"
    accounts.write_text("account_id,team_id\n1,a\n2,b\n")
    teams.write_text("team_id,team\na,North\nb,South\n")
    claude.answers("limit")

    state = run([accounts, teams], "Compare teams", tmp_path / "runs", setup=Setup(provider="claude_code"),
                settings=ReleaseSettings())

    assert state["status"] == "failed"
    assert "The Claude plan's limit is reached" in state["error"]
    assert "usage or pricing" not in state["error"] and "@" not in json.dumps(state, default=str)
    assert len(claude.calls) == 1

    claude.answers("logged_out")
    settings = ReleaseSettings()
    with use_settings(settings), use_setup(Setup(provider="claude_code")), use_budget(settings):
        for _ in range(2):
            with pytest.raises(Exception, match="claude is not logged in"):
                ask([])
    assert len(claude.calls) == 2  # The second call started no process.


def test_one_failed_call_stops_no_other(claude, simulated):
    claude.answers("unavailable", [("Bash", {"command": "ls"})], [("Response", {"value": "ok"})])

    with pytest.raises(Exception, match=r"claude failed \(server_error, HTTP 529, exit code 1\): Overloaded"):
        ask([])
    with pytest.raises(Exception, match="a tool that wasn't offered: Bash"):
        ask([])
    simulated.usage_unknown = False  # As for any failed call, what it used isn't known.
    assert ask([]).value == "ok"
    with pytest.raises(claude_code.ClaudeCodeError, match="kind of content: image"):
        claude_code._as_text([{"role": "user", "content": [{"image": {}}]}])


def test_a_claude_that_would_bill_an_api_key_is_stopped(claude, simulated):
    claude.answers("billed")

    with pytest.raises(Exception, match="would bill an API key"):
        ask([])

    assert "would bill an API key" in simulated.stopped and stopped(claude.calls[0]["pid"])


def test_claude_gets_an_empty_folder_and_no_keys_and_no_aws_client_is_made(claude, simulated, monkeypatch):
    for name in ("AWS_BEARER_TOKEN_BEDROCK", "ANTHROPIC_API_KEY", "CLAUDECODE", "CLAUDE_CODE_USE_BEDROCK",
                 "LANGFUSE_SECRET_KEY", "MODELLM_PROD"):
        monkeypatch.setenv(name, "not-for-claude")

    def no_client(*args, **kwargs):
        raise AssertionError("An AWS client was made")

    monkeypatch.setattr(botocore.session.Session, "create_client", no_client)
    claude.answers([("Response", {"value": "ok"})])

    assert ask([]).value == "ok"

    [call] = claude.calls
    assert "not-for-claude" not in call["env"].values()
    assert {key for key in call["env"] if key.startswith(("CLAUDE", "ANTHROPIC_", "AWS_"))} \
        == set(claude_code.SWITCHES)
    assert call["env"]["PATH"] == os.environ["PATH"]
    assert call["in_cwd"] == [] and not Path(call["cwd"]).exists()


def test_what_cant_be_simulated_is_refused_before_the_run(claude, monkeypatch, tmp_path):
    settings = ReleaseSettings()
    claude_code.check(Setup(provider="claude_code"), settings)
    unmapped = Setup(provider="claude_code", plotter=AgentSetup(model="au.anthropic.claude-sonnet-5"))
    with pytest.raises(ValueError, match="plotter.model can't be simulated"):
        claude_code.check(unmapped, settings)
    # A model that the setup doesn't name is checked too.
    with pytest.raises(ValueError, match="modeller.model can't be simulated"):
        claude_code.check(Setup(), ReleaseSettings(model_id="global.anthropic.claude-sonnet-4-6"))
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(ValueError, match="claude command, which was not found"):
        claude_code.check(Setup(), settings)
