"""Tests for tool-call counting (--tools)."""

import json
import sys

import clockwork_cli
from clockwork_cli import (
    _claude_scan_files,
    _codex_scan_file,
    summarize_tools,
    tools_by_day,
)


def write_jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records),
                    encoding="utf-8")
    return str(path)


def call(uid, name, ts):
    return {"type": "assistant", "timestamp": ts, "cwd": "/w/alpha",
            "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": uid, "name": name, "input": {}}]}}


def result(uid, ts, error=False):
    return {"type": "user", "timestamp": ts, "cwd": "/w/alpha",
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": uid, "content": "x",
                 "is_error": error}]}}


SESSION = [
    call("t1", "Bash", "2026-07-01T10:00:00Z"),
    result("t1", "2026-07-01T10:00:05Z", error=True),
    call("t2", "Bash", "2026-07-01T10:01:00Z"),
    result("t2", "2026-07-01T10:01:05Z"),
    call("t3", "Read", "2026-07-02T10:00:00Z"),
    result("t3", "2026-07-02T10:00:05Z"),
]


def codex_item(ts, **payload):
    return {"type": "response_item", "timestamp": ts, "payload": payload}


CODEX = [
    {"type": "session_meta", "payload": {"cwd": "/w/alpha"}},
    codex_item("2026-07-01T10:00:00Z", type="custom_tool_call", name="exec",
               call_id="c1"),
    codex_item("2026-07-01T10:00:01Z", type="custom_tool_call_output",
               call_id="c1", output="ok"),
    codex_item("2026-07-01T10:00:02Z", type="function_call", name="js",
               namespace="mcp__repl", call_id="c2"),
    codex_item("2026-07-01T10:00:03Z", type="function_call", name="run",
               namespace="web", call_id="c3"),
    codex_item("2026-07-01T10:00:04Z", type="web_search_call"),
]


def test_claude_replayed_calls_count_once_and_errors_match_their_call(tmp_path):
    a = write_jsonl(tmp_path / "a.jsonl", SESSION)
    b = write_jsonl(tmp_path / "b.jsonl", SESSION)  # resumed session replay
    calls = []
    _claude_scan_files([a, b], tools=calls)

    assert summarize_tools(calls) == {
        "calls": 3, "errors": 1, "retries": 1, "by_tool": [
            {"tool": "Bash", "calls": 2, "errors": 1, "retries": 1},
            {"tool": "Read", "calls": 1, "errors": 0, "retries": 0},
        ]}


def test_claude_subagent_calls_and_errors_are_counted(tmp_path):
    main = write_jsonl(tmp_path / "a.jsonl", SESSION[2:4])
    sub = write_jsonl(tmp_path / "sub.jsonl", SESSION[:2])
    calls = []
    timestamps, _, _ = _claude_scan_files([main], [sub], calls)

    assert summarize_tools(calls)["calls"] == 2
    assert summarize_tools(calls)["errors"] == 1
    assert len(timestamps) == 1  # subagents still add no activity


def test_codex_names_calls_and_reports_errors_as_unknown(tmp_path):
    calls = []
    _codex_scan_file(write_jsonl(tmp_path / "r.jsonl", CODEX), calls)

    assert [c["name"] for c in calls] == [
        "exec", "mcp__repl__js", "web.run", "web_search"]
    assert summarize_tools(calls)["errors"] is None
    assert summarize_tools(calls)["retries"] is None


def test_days_sum_to_the_total(tmp_path):
    calls = []
    _claude_scan_files([write_jsonl(tmp_path / "a.jsonl", SESSION)], tools=calls)
    days = tools_by_day(calls)

    assert [d["calls"] for _, d in sorted(days.items())] == [2, 1]


def run(monkeypatch, capsys, tmp_path, *argv):
    write_jsonl(tmp_path / "claude" / "-w-alpha" / "s.jsonl", SESSION)
    write_jsonl(tmp_path / "codex" / "sessions" / "rollout-1.jsonl", CODEX)
    monkeypatch.setattr(clockwork_cli, "CLAUDE_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setattr(sys, "argv", ["clockwork", *argv])
    clockwork_cli.main()
    return capsys.readouterr().out


def test_all_views_agree_for_both_providers(monkeypatch, capsys, tmp_path):
    def go(*argv):
        return json.loads(run(monkeypatch, capsys, tmp_path, *argv))

    ranked = go("both", "all", "--tools", "--json")
    single = go("both", "/w/alpha", "--tools", "--json")
    export = go("both", "export", "--tools")

    assert ranked["totals"]["tools"]["calls"] == 7
    assert ranked["totals"]["tools"]["errors"] == 1
    assert ranked["projects"][0]["tools"] == ranked["totals"]["tools"]
    assert single["tools"] == ranked["totals"]["tools"]
    assert sum(d["tools"]["calls"] for d in single["days"]) == 7
    assert export["tools"] is True
    assert export["totals"]["tools"] == ranked["totals"]["tools"]
    by_provider = export["totals"]["by_provider"]
    assert by_provider["claude"]["tools"]["calls"] == 3
    assert by_provider["codex"]["tools"]["errors"] is None


def test_since_filters_calls(monkeypatch, capsys, tmp_path):
    out = run(monkeypatch, capsys, tmp_path,
              "claude", "all", "--tools", "--json", "--since", "2026-07-02")
    assert json.loads(out)["totals"]["tools"]["calls"] == 1


def test_table_is_opt_in(monkeypatch, capsys, tmp_path):
    plain = run(monkeypatch, capsys, tmp_path, "both", "all")
    tools = run(monkeypatch, capsys, tmp_path, "both", "all", "--tools")
    assert "TOOL" not in plain
    assert "7 calls · 1 error (Claude only) · 1 retry" in tools
    assert "mcp__repl__js" in tools


def test_a_retry_needs_a_failure_and_the_same_tool(tmp_path):
    session = [
        call("a", "Bash", "2026-07-01T10:00:00Z"),
        result("a", "2026-07-01T10:00:01Z", error=True),
        call("b", "Read", "2026-07-01T10:00:02Z"),   # different tool: no retry
        result("b", "2026-07-01T10:00:03Z", error=True),
        call("c", "Read", "2026-07-01T10:00:04Z"),   # retry
        result("c", "2026-07-01T10:00:05Z"),
        call("d", "Read", "2026-07-01T10:00:06Z"),   # previous succeeded
        result("d", "2026-07-01T10:00:07Z"),
    ]
    calls = []
    _claude_scan_files([write_jsonl(tmp_path / "a.jsonl", session)], tools=calls)
    assert [c["retry"] for c in calls] == [False, False, True, False]
