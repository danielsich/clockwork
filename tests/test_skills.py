"""Tests for skill-use counting (--skills)."""

import json
import sys

import clockwork_cli
from clockwork_cli import _claude_scan_files, summarize_skills


def write_jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records),
                    encoding="utf-8")
    return str(path)


def started(uid, skill, ts):
    return {"type": "assistant", "timestamp": ts, "cwd": "/w/alpha",
            "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": uid, "name": "Skill",
                 "input": {"skill": skill}}]}}


def result(uid, ts, error=False):
    return {"type": "user", "timestamp": ts, "cwd": "/w/alpha", "uuid": "r" + uid,
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": uid, "is_error": error}]}}


def typed(uid, text, ts):
    return {"type": "user", "timestamp": ts, "cwd": "/w/alpha", "uuid": uid,
            "message": {"role": "user", "content": text}}


def command(name):
    return (f"<command-message>{name}</command-message>\n"
            f"<command-name>/{name}</command-name>")


SNAPSHOT = dict(started("t1", "pdf", None), type="api-request-blob")
SESSION = [
    SNAPSHOT,  # undated copy of the call that follows
    started("t1", "pdf", "2026-07-01T10:00:00Z"),
    result("t1", "2026-07-01T10:00:01Z"),
    typed("u1", command("pdf"), "2026-07-03T10:00:00Z"),
    typed("u2", command("graphify"), "2026-07-02T10:00:00Z"),
    # None of these is a skill use.
    typed("u3", command("insights"), "2026-07-02T10:01:00Z"),
    typed("u4", "<command-name>/clear</command-name>", "2026-07-02T10:02:00Z"),
    typed("u5", "what does <command-name>/pdf</command-name> do?",
          "2026-07-02T10:03:00Z"),
    started("t2", "missing", "2026-07-02T10:04:00Z"),
    result("t2", "2026-07-02T10:04:01Z", error=True),
]

EXPECTED = {"uses": 3, "by_skill": [
    {"skill": "pdf", "uses": 2, "by_claude": 1, "by_user": 1,
     "first": "2026-07-01T10:00:00+00:00", "last": "2026-07-03T10:00:00+00:00"},
    {"skill": "graphify", "uses": 1, "by_claude": 0, "by_user": 1,
     "first": "2026-07-02T10:00:00+00:00", "last": "2026-07-02T10:00:00+00:00"},
]}


def test_counts_started_and_typed_skills_once(tmp_path):
    a = write_jsonl(tmp_path / "a.jsonl", SESSION)
    b = write_jsonl(tmp_path / "b.jsonl", SESSION)  # resumed session replay
    uses = []
    _claude_scan_files([a, b], skills=uses)
    assert summarize_skills(uses) == EXPECTED


DAY1 = "2026-07-01T10:00:00Z"
DAY2 = "2026-07-02T10:00:00Z"


def item(ts, **payload):
    return {"type": "response_item", "timestamp": ts, "payload": payload}


def turn(uid):
    return {"type": "turn_context", "payload": {"turn_id": uid}}


def injected(name, ts=DAY1):
    path = "/skills/" + name.split(":")[-1] + "/SKILL.md"
    text = f"<skill>\n<name>{name}</name>\n<path>{path}</path>\n...\n</skill>"
    return item(ts, type="message", role="user",
                content=[{"type": "input_text", "text": text}])


def read(uid, name, ts=DAY1):
    return item(ts, type="function_call", name="exec_command", call_id=uid,
                arguments=json.dumps({"cmd": f"cat '/skills/{name}/SKILL.md'"}))


def header(name):
    return f'---\nname: "{name}"\ndescription: example\n---\n'


def output(uid, name, ts=DAY1, code=0):
    return item(ts, type="function_call_output", call_id=uid,
                output=f"Process exited with code {code}\nOutput:\n" + header(name))


CODEX = [
    {"type": "session_meta", "payload": {"cwd": "/w/alpha"}},
    turn("a"),
    injected("pdf:pdf"),
    read("c1", "pdf"), output("c1", "pdf"),
    read("c2", "pdf"), output("c2", "pdf"),
    turn("b"),
    item(DAY2, type="custom_tool_call", name="exec", call_id="c3",
         input="""text(await tools.exec_command({cmd: "sed -n '1,200p' /skills/pdf/SKILL.md"}))"""),
    item(DAY2, type="custom_tool_call_output", call_id="c3",
         output=[{"type": "input_text", "text": "Script completed"},
                 {"type": "input_text", "text": json.dumps(
                     {"exit_code": 0, "output": header("PDF")})}]),
]


def scan(tmp_path, records):
    uses = []
    clockwork_cli._codex_scan_file(write_jsonl(tmp_path / "r.jsonl", records),
                                   skills=uses)
    return summarize_skills(uses)


def test_codex_matches_calls_and_prefers_explicit_per_turn(tmp_path):
    assert scan(tmp_path, CODEX) == {"uses": 2, "by_skill": [
        {"skill": "pdf", "uses": 2, "by_codex": 1, "by_user": 1,
         "first": "2026-07-01T10:00:00+00:00", "last": "2026-07-02T10:00:00+00:00"}]}
    uses = scan(tmp_path, [
        turn("a"), read("a", "pdf"), output("a", "pdf"),
        turn("a"), injected("pdf"), injected("pdf"),
        turn("b"), injected("pdf", DAY2)])
    assert uses["by_skill"][0]["by_user"] == uses["uses"] == 2


def test_codex_ignores_mentions_failures_and_unconfirmed_reads(tmp_path):
    message = injected("pdf")["payload"]["content"][0]["text"]
    assert scan(tmp_path, [
        item(DAY1, type="message", role="developer", content=message),
        item(DAY1, type="message", role="user", content="Explain " + message),
        item(DAY1, type="message", role="user", content="$pdf"),
        item(DAY1, type="function_call", name="exec_command", call_id="a",
             arguments=json.dumps({"cmd": "ls /skills/pdf/SKILL.md"})),
        output("a", "pdf"),
        read("b", "pdf"), output("b", "pdf", code=1),
        read("c", "pdf"), output("c", "other"),
        read("d", "pdf"), output("wrong-id", "pdf"),
        read("e", "pdf"), item(DAY1, type="function_call_output", call_id="e",
                               output="no such file"),
        read("f", "pdf"), output("f", "pdf", ts="bad"),
        item(DAY1, type="function_call", name="exec_command", call_id="g",
             arguments="invalid"), output("g", "pdf"),
    ]) == {"uses": 0, "by_skill": []}


def test_codex_multiple_reads_in_one_call(tmp_path):
    uses = scan(tmp_path, [
        item(DAY1, type="custom_tool_call", name="exec", call_id="multi",
             input='cat /skills/pdf/SKILL.md && head /skills/graphify/SKILL.md'),
        item(DAY1, type="custom_tool_call_output", call_id="multi",
             output=header("pdf") + header("graphify") + header("other")),
    ])
    assert [s["skill"] for s in uses["by_skill"]] == ["graphify", "pdf"]


def test_codex_prompt_boundaries_without_turn_context(tmp_path):
    prompt = {"type": "event_msg", "timestamp": DAY1,
              "payload": {"type": "user_message", "message": "$pdf"}}
    uses = scan(tmp_path, [prompt, injected("pdf"), read("a", "pdf"),
                           output("a", "pdf"), prompt, injected("pdf")])
    assert uses["uses"] == 2
    assert uses["by_skill"][0]["by_user"] == 2


def test_codex_keeps_rollouts_and_projects_separate(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    for i, cwd in enumerate(["/w/alpha", "/w/alpha", "/w/beta"]):
        write_jsonl(tmp_path / "sessions" / f"rollout-{i}.jsonl", [
            {"type": "session_meta", "payload": {"cwd": cwd}},
            turn("a"), injected("pdf")])
    uses = []
    clockwork_cli.codex_scan_single("/w/alpha", skills=uses)
    assert len(uses) == 2


def run(monkeypatch, capsys, tmp_path, *argv):
    write_jsonl(tmp_path / "claude" / "-w-alpha" / "s.jsonl", SESSION)
    write_jsonl(tmp_path / "codex" / "sessions" / "rollout-1.jsonl", CODEX)
    monkeypatch.setattr(clockwork_cli, "CLAUDE_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setattr(sys, "argv", ["clockwork", *argv])
    clockwork_cli.main()
    return capsys.readouterr().out


def test_views_agree(monkeypatch, capsys, tmp_path):
    def go(*argv):
        return json.loads(run(monkeypatch, capsys, tmp_path, *argv))

    single = go("both", "/w/alpha", "--skills", "--json")
    export = go("both", "export", "--skills")

    assert go("claude", "/w/alpha", "--skills", "--json")["skills"] == EXPECTED
    assert "tools" not in single
    assert single["skills"]["uses"] == 5
    pdf, graphify = single["skills"]["by_skill"]
    assert pdf == dict(EXPECTED["by_skill"][0], uses=4, by_codex=1, by_user=2)
    assert graphify == dict(EXPECTED["by_skill"][1], by_codex=0)
    assert sum(d["skills"]["uses"] for d in single["days"]) == 5
    assert go("both", "all", "--skills", "--json")["totals"]["skills"] == single["skills"]
    assert export["totals"]["skills"]["by_skill"][0]["first"] == 1782900000
    by_provider = export["totals"]["by_provider"]
    assert by_provider["claude"]["skills"]["uses"] == 3
    assert by_provider["codex"]["skills"]["uses"] == 2
    codex = next(p for p in export["projects"] if p["provider"] == "codex")
    assert codex["skills"] == by_provider["codex"]["skills"]
    assert [d["skills"]["uses"] for d in codex["daily"]] == [1, 1]


def test_codex_filters_and_opt_in(monkeypatch, capsys, tmp_path):
    def go(*argv):
        return json.loads(run(monkeypatch, capsys, tmp_path, "codex", *argv, "--json"))

    plain = go("/w/alpha", "--tools")
    enabled = go("/w/alpha", "--tools", "--skills")
    assert "skills" not in plain
    assert enabled["tools"] == plain["tools"]
    assert enabled["human_prompts"] == plain["human_prompts"]
    assert enabled["skills"] == go("all", "--skills")["totals"]["skills"]
    filtered = go("all", "--skills", "--since", "2026-07-02")
    row, = filtered["totals"]["skills"]["by_skill"]
    assert row["uses"] == row["by_codex"] == 1
    assert row["by_user"] == 0
    monkeypatch.setattr(clockwork_cli, "_period_window", lambda period: (
        clockwork_cli._parse_ts(DAY1), clockwork_cli._parse_ts(DAY2), "WEEK"))
    week = go("week", "--skills")
    assert week["totals"]["skills"] == enabled["skills"]
    assert [d["skills"]["uses"] for d in week["days"]] == [1, 1]


def test_codex_table(monkeypatch, capsys, tmp_path):
    out = run(monkeypatch, capsys, tmp_path, "codex", "all", "--skills")
    assert "~ automatic Codex uses are estimated" in out
    assert "USES  CODEX~   YOU" in out
    out = run(monkeypatch, capsys, tmp_path, "both", "all", "--skills")
    assert "USES  CLAUDE  CODEX~   YOU" in out
    assert "Claude only" not in out


def test_since_and_table(monkeypatch, capsys, tmp_path):
    out = run(monkeypatch, capsys, tmp_path, "claude", "all", "--skills",
              "--since", "2026-07-02")
    assert "2 uses of 2 skill(s)" in out
    assert "SKILL" not in run(monkeypatch, capsys, tmp_path, "claude", "all")
