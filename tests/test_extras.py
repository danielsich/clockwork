"""Tests for the extra reports: --files, --context, --latency, --agents, --all."""

import json
import sys

import clockwork_cli
from clockwork_cli import (
    _claude_scan_files,
    _codex_scan_file,
    _diff_counts,
    _file_label,
    extra_by_day,
    summarize_agents,
    summarize_context,
    summarize_files,
    summarize_latency,
)


def write_jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records),
                    encoding="utf-8")
    return str(path)


def extras(*names):
    return {name: [] for name in names}


# --------------------------------------------------------------------------- #
# Claude
# --------------------------------------------------------------------------- #

def prompt(uid, ts, text="do it"):
    return {"type": "user", "uuid": uid, "timestamp": ts, "cwd": "/w/alpha",
            "message": {"role": "user", "content": text}}


def reply(mid, ts, inp=100, cache_read=1000, cache_write=10, out=5,
          content=None):
    return {"type": "assistant", "timestamp": ts, "cwd": "/w/alpha",
            "message": {"id": mid, "role": "assistant", "model": "claude-x",
                        "content": content or [{"type": "text", "text": "ok"}],
                        "usage": {"input_tokens": inp, "output_tokens": out,
                                  "cache_read_input_tokens": cache_read,
                                  "cache_creation_input_tokens": cache_write}}}


def edit_result(uid, ts, path, result, error=False):
    return {"type": "user", "uuid": "r-" + uid, "timestamp": ts,
            "cwd": "/w/alpha", "toolUseResult": result,
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": uid, "content": "x",
                 "is_error": error}]}}


EDIT = {"filePath": "/w/alpha/src/app.py", "oldString": "a", "newString": "b",
        "structuredPatch": [
            {"oldStart": 1, "oldLines": 3, "newStart": 1, "newLines": 4,
             "lines": [" keep", "-old", "+new", "+more", "+++weird but content"]}]}
CREATE = {"type": "create", "filePath": "/w/alpha/README.md",
          "content": "one\ntwo\nthree\n", "structuredPatch": []}

EDITS = [
    edit_result("e1", "2026-07-01T10:00:00Z", None, EDIT),
    edit_result("e2", "2026-07-01T10:01:00Z", None, CREATE),
    # A failed edit carries a string, not a dict.
    edit_result("e3", "2026-07-01T10:02:00Z", None, "Error: no match", True),
]


def test_claude_edits_count_patch_lines_and_created_files(tmp_path):
    found = extras("files")
    _claude_scan_files([write_jsonl(tmp_path / "a.jsonl", EDITS)], extras=found)

    assert [(r["path"], r["added"], r["deleted"]) for r in found["files"]] == [
        ("/w/alpha/src/app.py", 3, 1),
        ("/w/alpha/README.md", 3, 0),
    ]


def test_claude_replayed_edits_count_once(tmp_path):
    a = write_jsonl(tmp_path / "a.jsonl", EDITS)
    b = write_jsonl(tmp_path / "b.jsonl", EDITS)
    found = extras("files")
    _claude_scan_files([a, b], extras=found)
    assert summarize_files(found["files"])["edits"] == 2


def test_claude_subagent_edits_count(tmp_path):
    found = extras("files")
    _claude_scan_files([], [write_jsonl(tmp_path / "s.jsonl", EDITS)],
                       extras=found)
    assert len(found["files"]) == 2


SESSION = [
    prompt("p1", "2026-07-01T10:00:00Z"),
    reply("m1", "2026-07-01T10:00:04Z"),
    {"type": "system", "subtype": "turn_duration", "uuid": "t1",
     "durationMs": 30000, "timestamp": "2026-07-01T10:00:30Z"},
    {"type": "system", "subtype": "compact_boundary", "uuid": "c1",
     "timestamp": "2026-07-01T10:05:00Z",
     "compactMetadata": {"trigger": "auto", "preTokens": 190000}},
    prompt("p2", "2026-07-01T10:10:00Z"),
    reply("m2", "2026-07-01T10:10:02Z", inp=50, cache_read=500, cache_write=0),
]


def test_claude_latency_reads_turn_durations_and_first_responses(tmp_path):
    found = extras("latency")
    _claude_scan_files([write_jsonl(tmp_path / "a.jsonl", SESSION)], extras=found)
    s = summarize_latency(found["latency"])

    assert s["turns"] == 1
    assert s["turn_seconds"]["p50"] == 30.0
    assert s["responses"] == 2
    assert sorted(r["first"] for r in found["latency"] if r["first"]) == [2.0, 4.0]


def test_claude_replayed_prompts_add_no_latency(tmp_path):
    a = write_jsonl(tmp_path / "a.jsonl", SESSION)
    b = write_jsonl(tmp_path / "b.jsonl", SESSION)
    found = extras("latency")
    _claude_scan_files([a, b], extras=found)
    assert summarize_latency(found["latency"])["responses"] == 2
    assert summarize_latency(found["latency"])["turns"] == 1


def test_claude_context_is_main_thread_prompt_size(tmp_path):
    main = write_jsonl(tmp_path / "a.jsonl", SESSION)
    sub = write_jsonl(tmp_path / "s.jsonl",
                      [reply("m9", "2026-07-01T10:00:05Z", inp=10**6)])
    found = extras("context")
    _claude_scan_files([main], [sub], extras=found)
    s = summarize_context(found["context"])

    assert s["responses"] == 2           # the subagent's window is its own
    assert s["peak_tokens"] == 1110
    assert s["mean_tokens"] == 830
    assert s["window"] is None and s["peak_utilization"] is None
    assert (s["compactions"], s["auto"], s["manual"]) == (1, 1, 0)


def spawn(uid, ts, kind):
    return reply("s-" + uid, ts, content=[
        {"type": "tool_use", "id": uid, "name": "Agent",
         "input": {"subagent_type": kind, "prompt": "go"}}])


def test_claude_agents_count_spawns_runs_and_tokens(tmp_path):
    main = write_jsonl(tmp_path / "a.jsonl", [
        spawn("u1", "2026-07-01T10:00:00Z", "Explore"),
        spawn("u2", "2026-07-01T10:00:01Z", "Explore"),
        {"type": "user", "timestamp": "2026-07-01T10:01:00Z",
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "u2", "is_error": True}]}},
    ])
    sub = write_jsonl(tmp_path / "sid" / "subagents" / "agent-1.jsonl", [
        reply("x1", "2026-07-01T10:00:10Z", inp=1, cache_read=2, cache_write=3,
              out=4),
        spawn("u3", "2026-07-01T10:00:20Z", "general-purpose"),
    ])
    (tmp_path / "sid" / "subagents" / "agent-1.meta.json").write_text(
        json.dumps({"agentType": "Explore", "spawnDepth": 1}))
    found = extras("agents")
    _claude_scan_files([main], [sub], extras=found)

    assert summarize_agents(found["agents"]) == {
        "spawns": 3, "errors": 1, "nested": 1, "runs": 1, "tokens": 1125,
        "max_depth": 1, "by_type": [
            # The run's own reply (10) plus the reply that spawned u3.
            {"type": "Explore", "spawns": 2, "errors": 1, "runs": 1,
             "tokens": 1125},
            {"type": "general-purpose", "spawns": 1, "errors": 0, "runs": 0,
             "tokens": 0},
        ]}


def test_codex_agents_are_unknown_not_zero():
    assert summarize_agents([], {"provider": "codex"})["spawns"] is None
    assert summarize_agents([], {"provider": "claude"})["spawns"] == 0


# --------------------------------------------------------------------------- #
# Codex
# --------------------------------------------------------------------------- #

def event(ts, **payload):
    return {"type": "event_msg", "timestamp": ts, "payload": payload}


def token_count(ts, total_in, last_in, window=1000):
    usage = {"input_tokens": total_in, "cached_input_tokens": 0,
             "output_tokens": 1, "reasoning_output_tokens": 0}
    return event(ts, type="token_count", info={
        "total_token_usage": usage,
        "last_token_usage": dict(usage, input_tokens=last_in),
        "model_context_window": window})


CODEX = [
    {"type": "session_meta", "payload": {"cwd": "/w/alpha"}},
    {"type": "turn_context", "payload": {"turn_id": "t1", "model": "gpt-x"}},
    event("2026-07-01T10:00:00Z", type="user_message", message="hi"),
    token_count("2026-07-01T10:00:05Z", 100, 100),
    token_count("2026-07-01T10:00:06Z", 100, 999),  # stale re-emit: ignored
    token_count("2026-07-01T10:00:07Z", 600, 500),
    event("2026-07-01T10:00:08Z", type="item_completed", item={
        "type": "FileChange", "id": "fc1", "status": "completed", "changes": {
            "/w/alpha/new.py": {"type": "add", "content": "a\nb\n"},
            "/w/alpha/old.py": {"type": "update", "move_path": None,
                                "unified_diff": "--- a\n+++ b\n@@ -1,2 +1,2 @@\n x\n-y\n+z\n"},
            "/w/alpha/gone.txt": {"type": "delete", "content": "1\n2\n3"},
        }}),
    event("2026-07-01T10:00:09Z", type="task_complete", turn_id="t1",
          duration_ms=9000, time_to_first_token_ms=1500),
    {"type": "compacted", "timestamp": "2026-07-01T10:00:10Z",
     "payload": {"message": ""}},
]


def test_codex_file_changes(tmp_path):
    found = extras("files")
    _codex_scan_file(write_jsonl(tmp_path / "r.jsonl", CODEX), None, None, found)
    assert sorted((r["path"], r["added"], r["deleted"]) for r in found["files"]) == [
        ("/w/alpha/gone.txt", 0, 3),
        ("/w/alpha/new.py", 2, 0),
        ("/w/alpha/old.py", 1, 1),
    ]


def test_codex_context_and_compaction(tmp_path):
    found = extras("context")
    _codex_scan_file(write_jsonl(tmp_path / "r.jsonl", CODEX), None, None, found)
    s = summarize_context(found["context"])

    assert s["responses"] == 2
    assert s["peak_tokens"] == 500
    assert s["window"] == 1000
    assert s["peak_utilization"] == 0.5
    assert s["mean_utilization"] == 0.3
    assert s["compactions"] == 1
    compaction = [r for r in found["context"] if r["kind"] == "compaction"][0]
    assert compaction["pre_tokens"] == 500


def test_codex_latency_from_task_complete(tmp_path):
    found = extras("latency")
    _codex_scan_file(write_jsonl(tmp_path / "r.jsonl", CODEX), None, None, found)
    assert found["latency"][0]["turn"] == 9.0
    assert found["latency"][0]["first"] == 1.5


def test_extras_leave_the_scan_result_unchanged(tmp_path):
    path = write_jsonl(tmp_path / "r.jsonl", CODEX)
    assert (_codex_scan_file(path, None, None, extras(*clockwork_cli.EXTRA_NAMES))
            == _codex_scan_file(path))


# --------------------------------------------------------------------------- #
# Summaries
# --------------------------------------------------------------------------- #

def test_diff_counts_skip_headers_only_before_the_first_hunk():
    assert _diff_counts(["--- a", "+++ b", "@@", "+x", "---y"]) == (1, 1)
    assert _diff_counts(["+++x", "-y"], in_hunk=True) == (1, 1)


def test_file_labels_are_relative_or_hashed():
    assert _file_label("/w/alpha/src/a.py", "/w/alpha") == "src/a.py"
    assert _file_label("/elsewhere/a.py", "/w/alpha") == "/elsewhere/a.py"
    hashed = _file_label("/w/alpha/src/a.py", "/w/alpha", anonymize=True)
    assert hashed.endswith(".py") and "alpha" not in hashed


def test_files_by_day_sum_to_the_total_and_omit_the_file_list(tmp_path):
    found = extras("files")
    _claude_scan_files([write_jsonl(tmp_path / "a.jsonl", EDITS)], extras=found)
    ctx = {"provider": "claude", "by_file": True, "root": "/w/alpha"}
    total = summarize_files(found["files"], ctx)
    days = extra_by_day("files", found["files"], ctx)

    assert [f["path"] for f in total["by_file"]] == ["src/app.py", "README.md"]
    assert sum(d["edits"] for d in days.values()) == total["edits"]
    assert all("by_file" not in d for d in days.values())


def test_latency_percentiles_are_nearest_rank():
    records = [{"ts": None, "turn": float(t), "first": None}
               for t in range(1, 11)]
    assert summarize_latency(records)["turn_seconds"] == {
        "p50": 5.0, "p90": 9.0, "mean": 5.5, "max": 10.0}


# --------------------------------------------------------------------------- #
# Command line
# --------------------------------------------------------------------------- #

def run(monkeypatch, capsys, tmp_path, *argv):
    folder = tmp_path / "claude" / "-w-alpha"
    write_jsonl(folder / "s.jsonl", SESSION + EDITS)
    write_jsonl(tmp_path / "codex" / "sessions" / "rollout-1.jsonl", CODEX)
    monkeypatch.setattr(clockwork_cli, "CLAUDE_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setattr(sys, "argv", ["clockwork", *argv])
    clockwork_cli.main()
    return capsys.readouterr().out


def test_all_flag_turns_on_every_report_in_the_export(monkeypatch, capsys,
                                                      tmp_path):
    export = json.loads(run(monkeypatch, capsys, tmp_path,
                            "both", "export", "--all"))

    for name in ("tokens", "tools", "skills", "files", "context", "latency",
                 "agents"):
        assert export[name] is True
        assert name in export["totals"]
    assert export["schema"] == "clockwork/v3"
    by_provider = export["totals"]["by_provider"]
    assert by_provider["claude"]["files"]["edits"] == 2
    assert by_provider["codex"]["files"]["edits"] == 3
    assert export["totals"]["files"]["edits"] == 5
    assert by_provider["codex"]["agents"]["spawns"] is None
    claude = [p for p in export["projects"] if p["provider"] == "claude"][0]
    assert [f["path"] for f in claude["files"]["by_file"]] == [
        "src/app.py", "README.md"]
    assert "by_file" not in export["totals"]["files"]
    assert all("latency" in day for day in claude["daily"])


def test_anonymized_export_hashes_file_paths(monkeypatch, capsys, tmp_path):
    out = run(monkeypatch, capsys, tmp_path,
              "both", "export", "--files", "--anonymize")
    assert "app.py" not in out and "/w/alpha" not in out
    assert json.loads(out)["context"] is False


def test_views_agree(monkeypatch, capsys, tmp_path):
    def go(*argv):
        return json.loads(run(monkeypatch, capsys, tmp_path, *argv))

    ranked = go("both", "all", "--files", "--latency", "--json")
    single = go("both", "/w/alpha", "--files", "--latency", "--json")

    assert ranked["totals"]["files"]["edits"] == 5
    assert single["files"]["edits"] == 5
    assert single["latency"] == ranked["totals"]["latency"]
    assert sum(d["files"]["edits"] for d in single["days"]) == 5


def test_tables_are_opt_in(monkeypatch, capsys, tmp_path):
    plain = run(monkeypatch, capsys, tmp_path, "claude", "/w/alpha")
    files = run(monkeypatch, capsys, tmp_path, "claude", "/w/alpha", "--all")
    assert "Files" not in plain and "FILE" not in plain
    assert "2 files · 2 edits · +6 / -1 lines" in files
    assert "src/app.py" in files
    assert "1 compaction (1 auto)" in files


# --------------------------------------------------------------------------- #
# Codex subagents, forks and edge cases
# --------------------------------------------------------------------------- #

def rollout(meta, *records):
    """A rollout with ordinals, the way newer Codex numbers its records."""
    lines = [{"type": "session_meta", "payload": dict({"cwd": "/w/alpha"}, **meta)}]
    lines += list(records)
    return [dict(r, ordinal=i) for i, r in enumerate(lines)]


def file_change(ts, uid, path="/w/alpha/a.py"):
    return event(ts, type="item_completed", item={
        "type": "FileChange", "id": uid, "status": "completed",
        "changes": {path: {"type": "add", "content": "x\n"}}})


def done(ts, turn_id, ms=1000, **extra):
    return event(ts, type="task_complete", duration_ms=ms, **extra) if turn_id is None \
        else event(ts, type="task_complete", turn_id=turn_id, duration_ms=ms, **extra)


UUID_TURN = "019f510f-1e53-7000-8000-000000000001"
UUID_EDIT = "exec-64475859-0000-4000-8000-000000000001"


def test_codex_subagent_rollouts_add_no_context_or_latency(tmp_path):
    path = write_jsonl(tmp_path / "r.jsonl", rollout(
        {"source": {"subagent": {"thread_spawn": {"depth": 1}}}},
        token_count("2026-07-01T10:00:05Z", 100, 100),
        done("2026-07-01T10:00:09Z", "t1"),
        {"type": "compacted", "timestamp": "2026-07-01T10:00:10Z", "payload": {}},
        file_change("2026-07-01T10:00:11Z", "fc1"),
    ))
    found = extras("context", "latency", "files")
    _codex_scan_file(path, None, None, found)

    assert found["context"] == [] and found["latency"] == []
    assert len(found["files"]) == 1      # a subagent's edits still count


def started(ts, turn_id):
    return event(ts, type="task_started", turn_id=turn_id)


def test_subagent_edits_count_whatever_the_history_marker_says(tmp_path):
    # Real subagent rollouts put this marker one past their last record.
    path = write_jsonl(tmp_path / "r.jsonl", rollout(
        {"source": {"subagent": {"thread_spawn": {"depth": 1}}},
         "subagent_history_start_ordinal": 99},
        started("2026-07-02T09:00:00Z", "019f6794-0000-7000-8000-000000000001"),
        file_change("2026-07-02T09:00:01Z", "exec-1"),
        file_change("2026-07-02T09:00:02Z", "exec-2"),
    ))
    found = extras("files")
    _codex_scan_file(path, None, None, found)
    assert len(found["files"]) == 2


def test_turns_copied_into_a_fork_count_once(monkeypatch, tmp_path):
    copied_turn = [
        started("2026-07-01T10:00:00Z", UUID_TURN),
        token_count("2026-07-01T10:00:05Z", 100, 100),
        done("2026-07-01T10:00:06Z", UUID_TURN),
    ]
    parent = rollout({}, *copied_turn)
    # An unmarked main-thread fork: the parent's turn, re-stamped, then its own.
    fork = rollout(
        {"forked_from_id": "p"},
        *[dict(r, timestamp=r["timestamp"].replace("07-01", "07-03"))
          for r in copied_turn],
        started("2026-07-03T11:00:00Z", "019fa317-0000-7000-8000-000000000002"),
        token_count("2026-07-03T11:00:05Z", 300, 200),
        done("2026-07-03T11:00:06Z", "019fa317-0000-7000-8000-000000000002"),
    )
    sessions = tmp_path / "codex" / "sessions"
    write_jsonl(sessions / "rollout-a.jsonl", parent)
    write_jsonl(sessions / "rollout-b.jsonl", fork)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    found = {"context": [], "latency": []}
    clockwork_cli.codex_scan_single("/w/alpha", None, None, found)

    assert sorted(r["tokens"] for r in found["context"]) == [100, 200]
    assert len(found["latency"]) == 2


def test_codex_uuid_ids_dedupe_across_rollouts_but_per_file_ids_do_not(
        monkeypatch, tmp_path):
    parent = rollout({}, file_change("2026-07-01T10:00:00Z", UUID_EDIT),
                     done("2026-07-01T10:00:01Z", UUID_TURN),
                     done("2026-07-01T10:00:02Z", "rollout-1"))
    # A fork without a history marker, re-stamped like real replays are.
    fork = rollout({"forked_from_id": "p"},
                   file_change("2026-07-03T10:00:00Z", UUID_EDIT),
                   done("2026-07-03T10:00:01Z", UUID_TURN),
                   done("2026-07-03T10:00:02Z", "rollout-1"))
    sessions = tmp_path / "codex" / "sessions"
    write_jsonl(sessions / "rollout-a.jsonl", parent)
    write_jsonl(sessions / "rollout-b.jsonl", fork)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    found = {"files": [], "latency": []}
    clockwork_cli.codex_scan_single("/w/alpha", None, None, found)

    assert len(found["files"]) == 1
    # The UUID turn once, plus `rollout-1` from each unrelated file.
    assert len(found["latency"]) == 3


def test_codex_turns_without_an_id_are_all_kept(tmp_path):
    path = write_jsonl(tmp_path / "r.jsonl", rollout(
        {}, done("2026-07-01T10:00:01Z", None), done("2026-07-01T10:00:02Z", None)))
    found = extras("latency")
    _codex_scan_file(path, None, None, found)
    assert len(found["latency"]) == 2


def test_turns_are_dated_by_when_they_started(tmp_path):
    claude = write_jsonl(tmp_path / "a.jsonl", [
        {"type": "system", "subtype": "turn_duration", "uuid": "t1",
         "durationMs": 180000, "timestamp": "2026-07-02T00:01:00Z"}])
    codex = write_jsonl(tmp_path / "r.jsonl", rollout({}, done(
        "2026-07-02T00:01:00Z", "t", ms=180000, started_at=1782950280)))
    found = extras("latency")
    _claude_scan_files([claude], extras=found)
    _codex_scan_file(codex, None, None, found)

    assert [str(r["ts"]) for r in found["latency"]] == [
        "2026-07-01 23:58:00+00:00", "2026-07-01 23:58:00+00:00"]


def test_a_turn_past_midnight_survives_an_until_bound(monkeypatch, capsys,
                                                      tmp_path):
    session = [
        prompt("p1", "2026-07-01T23:58:00Z"),
        reply("m1", "2026-07-01T23:58:02Z"),
        {"type": "system", "subtype": "turn_duration", "uuid": "t1",
         "durationMs": 180000, "timestamp": "2026-07-02T00:01:00Z"},
    ]
    write_jsonl(tmp_path / "claude" / "-w-alpha" / "s.jsonl", session)
    monkeypatch.setattr(clockwork_cli, "CLAUDE_DIR", str(tmp_path / "claude"))
    monkeypatch.setattr(sys, "argv", ["clockwork", "claude", "/w/alpha",
                                      "--latency", "--json",
                                      "--until", "2026-07-01"])
    clockwork_cli.main()
    assert json.loads(capsys.readouterr().out)["latency"]["turns"] == 1


def test_compactions_without_a_trigger_say_so():
    line = clockwork_cli._fmt_context_line
    codex = summarize_context([{"ts": None, "kind": "compaction",
                                "trigger": None, "pre_tokens": None}] * 3)
    assert codex["unknown"] == 3 and codex["auto"] == 0
    assert line(codex, "codex").endswith("3 compactions (trigger unknown)")
    mixed = summarize_context([
        {"ts": None, "kind": "compaction", "trigger": t, "pre_tokens": None}
        for t in ("auto", "manual", None)])
    assert line(mixed, "both").endswith("3 compactions (1 auto, 1 manual, 1 unknown)")


def test_latency_does_not_disturb_codex_skill_turns(tmp_path):
    skill = {"type": "response_item", "timestamp": "2026-07-01T10:00:00Z",
             "payload": {"type": "message", "role": "user", "content": [
                 {"type": "input_text", "text":
                  "<skill><name>pdf</name><path>/s/pdf/SKILL.md</path></skill>"}]}}
    records = rollout(
        {}, {"type": "turn_context", "payload": {"turn_id": "t1"}}, skill,
        done("2026-07-01T10:00:01Z", "t1"), dict(skill, timestamp="2026-07-01T10:00:02Z"))
    path = write_jsonl(tmp_path / "r.jsonl", records)
    plain, with_latency = [], []
    _codex_scan_file(path, None, plain)
    _codex_scan_file(path, None, with_latency, extras("latency"))
    assert len(with_latency) == len(plain) == 1   # one use per turn


def test_claude_notebook_edits_diff_the_cell(tmp_path):
    notebook = {"notebook_path": "/w/alpha/nb.ipynb", "cell_id": "c1",
                "edit_mode": "replace", "error": "",
                "old_source": "a = 1\nb = 2", "new_source": "a = 1\nb = 3\nc = 4"}
    failed = dict(notebook, error="Cell not found")
    found = extras("files")
    _claude_scan_files([write_jsonl(tmp_path / "a.jsonl", [
        edit_result("n1", "2026-07-01T10:00:00Z", None, notebook),
        edit_result("n2", "2026-07-01T10:01:00Z", None, failed),
    ])], extras=found)
    assert [(r["path"], r["added"], r["deleted"]) for r in found["files"]] == [
        ("/w/alpha/nb.ipynb", 2, 1)]
