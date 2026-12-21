"""
clockwork — analyze Claude Code / Codex session activity.

Usage:
  clockwork <provider> <project-path> [idle-min] [options]  Analyze one project
  clockwork <provider> all [idle-min] [options]             Rank all projects
  clockwork <provider> today [idle-min] [options]           Today, all projects
  clockwork <provider> week [idle-min] [options]            Last 7 days, all projects
  clockwork <provider> export [idle-min] [options]          Bundle all projects as JSON
  clockwork <provider> list [options]                       List project folders

  <provider> is one of: claude | codex | both

  both merges Claude and Codex activity per project, so every command above
  works across both tools at once.

  today / week use your local day boundaries and aggregate every project into
  one summary — the "how much have I done" daily check-in. export writes a
  single self-describing JSON bundle for uploading to external tools.

Options:
  --json            Emit machine-readable JSON instead of ASCII tables
  --since <when>    Only count prompts on/after this point in time
  --until <when>    Only count prompts on/before this point in time
                    <when> is YYYY-MM-DD, an ISO timestamp, or a relative
                    form like 7d (7 days ago) or 2w (2 weeks ago)
  --detail <level>  export granularity: raw | sessions | daily (default raw)
  --anonymize       export: replace project paths with a hash id + generic name
  --tokens          Also report token usage and a per-model breakdown
  --tools           Also report tool calls and a per-tool breakdown
  --skills          Also report which skills were used, and when
  --files           Also report files edited and lines added/deleted
  --context         Also report context size per response and compactions
  --latency         Also report turn duration and time to first response
  --agents          Also report subagent spawns by type (Claude only)
  --all             Turn on every report above (tokens through agents)

Examples:
  clockwork claude ~/code/myproject
  clockwork codex ~/code/myproject 45
  clockwork codex all --json
  clockwork claude today
  clockwork codex week --json
  clockwork both all
  clockwork both today
  clockwork claude export > clockwork.json
  clockwork codex export --detail sessions --anonymize > share.json
  clockwork both today --tokens
  clockwork claude all --tokens --since 7d
  clockwork both export --tokens > clockwork.json
  clockwork claude week --tools
  clockwork claude all --skills
  clockwork both all --skills
  clockwork claude ~/code/myproject --files
  clockwork both week --latency --context
  clockwork both export --all > clockwork.json
  clockwork claude all --since 7d
  clockwork claude ~/code/myproject --since 2026-07-01 --until 2026-07-05
  clockwork claude list

Data sources:
  claude → ~/.claude/projects/<encoded-path>/*.jsonl
  codex  → $CODEX_HOME/sessions/**/rollout-*.jsonl[.zst]   (default ~/.codex/sessions)

Token usage (--tokens):
  Both tools log per-response usage, counted differently, so clockwork
  normalizes them before summing:

  claude → `assistant` records carry message.model + message.usage. One API
           response spans several lines (thinking, text, each tool_use), each
           repeating its usage block, so responses are deduplicated on
           message id, keeping the final (largest) count per field.
           Subagent logs (<session>/subagents/*.jsonl) are included. Cache
           reads/writes sit outside input_tokens.
  codex  → `event_msg -> token_count` records carry a cumulative
           total_token_usage; per-turn cost is read as the rise in that counter
           because last_token_usage is re-emitted on aborted turns. The model
           comes from the preceding `turn_context`, and cached_input_tokens is
           subtracted out of input_tokens to match Claude's split.

Tool calls (--tools):
  claude → `tool_use` blocks in assistant records, deduplicated on their id.
           Errors are results flagged `is_error`, which includes calls you
           declined. Subagent calls are included.
  codex  → `response_item` call records. Codex doesn't flag failed results
           consistently, so its errors are reported as unknown, not zero.

Skills (--skills):
  claude → `Skill` tool calls (started by Claude) plus skills typed as a slash
           command. Custom slash commands are logged the same way and count too.
  codex  → explicit skill loads plus inferred SKILL.md reads, counted once
           per skill per turn. Automatic use is an estimate.

Retries (part of --tools):
  claude → a call to the same tool right after a failed one, in one log.
  codex  → unknown, since failures aren't flagged.

Files (--files):
  claude → successful Edit/Write results: `toolUseResult.filePath` and the
           +/- lines of its structuredPatch (a new file counts its content).
           NotebookEdit cells are diffed old against new source.
  codex  → `FileChange` items (newer rollouts only), from their diffs.
  Edits made through the shell (sed -i, scripts) are invisible to both.

Context (--context):
  claude → input + cache tokens of each main-thread response, and
           `compact_boundary` records. The window size isn't logged, so
           utilization is reported for Codex only.
  codex  → last_token_usage input against model_context_window, and
           `compacted` records (trigger unknown). Subagents are left out.

Latency (--latency):
  claude → `turn_duration` records, and the time from each human prompt to
           the first assistant record after it.
  codex  → `task_complete` events (duration_ms, time_to_first_token_ms).
  Main thread only. A turn is dated by when it started.

Agents (--agents):
  claude → `Task`/`Agent` tool calls by subagent_type, plus each subagent
           log's type, depth and tokens from its meta file.
  codex  → not reported.
"""

import sys
import json
import os
import re
import glob
import bisect
import difflib
import hashlib
import math
from datetime import datetime, timedelta, timezone
from collections import defaultdict

__version__ = "0.5.0"


def _resolve_claude_dir():
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            candidate = os.path.join(appdata, "Claude", "projects")
            if os.path.isdir(candidate):
                return candidate
        return os.path.join(os.path.expanduser("~"), ".claude", "projects")
    return os.path.expanduser("~/.claude/projects")

CLAUDE_DIR = _resolve_claude_dir()


# --------------------------------------------------------------------------- #
# Shared timing logic
# --------------------------------------------------------------------------- #

def group_sessions(timestamps, idle_threshold_minutes=30):
    """Group sorted prompt timestamps into (start, end, prompt_count) sessions.

    A gap larger than the idle threshold starts a new session.
    """
    if not timestamps:
        return []
    threshold = timedelta(minutes=idle_threshold_minutes)
    sessions = []
    start = end = timestamps[0]
    count = 1
    for ts in timestamps[1:]:
        if ts - end > threshold:
            sessions.append((start, end, count))
            start = ts
            count = 0
        end = ts
        count += 1
    sessions.append((start, end, count))
    return sessions


def compute_active_hours(timestamps, idle_threshold_minutes=30):
    """Return (per-day active minutes, [(start, end), ...] sessions).

    Session duration is split across calendar-day boundaries so a session
    crossing midnight is credited to each day it actually spans.
    """
    sessions = group_sessions(timestamps, idle_threshold_minutes)
    daily = defaultdict(float)
    for start, end, _ in sessions:
        _add_session_to_daily(daily, start, end)
    return daily, [(start, end) for start, end, _ in sessions]


def _add_session_to_daily(daily, start, end):
    """Distribute a session's minutes across the calendar days it spans."""
    total_min = (end - start).total_seconds() / 60
    if total_min < 1:
        # Zero-length (or sub-minute) session: floor at 1 minute on its day.
        daily[start.date()] += 1
        return
    cursor = start
    while cursor < end:
        next_midnight = datetime.combine(
            cursor.date() + timedelta(days=1),
            datetime.min.time(),
            tzinfo=cursor.tzinfo,
        )
        seg_end = min(end, next_midnight)
        daily[cursor.date()] += (seg_end - cursor).total_seconds() / 60
        cursor = seg_end


# --------------------------------------------------------------------------- #
# Token accounting
# --------------------------------------------------------------------------- #
#
# Both providers log per-response token usage, but they count it differently,
# so every backend normalizes into one record shape before anything is summed:
#
#   input        fresh (uncached) input tokens
#   output       output tokens, thinking/reasoning included
#   cache_read   input served from cache
#   cache_write  input written to cache   (Claude only; Codex never reports it)
#   reasoning    thinking tokens, a SUBSET of output (Codex only; Claude folds
#                thinking into output without breaking it out)
#
# Claude reports cache reads and writes outside `input_tokens`; Codex reports
# `cached_input_tokens` *inside* `input_tokens`, so the Codex reader subtracts
# it back out. After that, total = input + output + cache_read + cache_write
# holds for both, and `reasoning` is deliberately left out of it to avoid
# double counting the part of output it already covers.

TOKEN_FIELDS = ("input", "output", "cache_read", "cache_write", "reasoning")


def _new_token_rec():
    rec = {"responses": 0}
    rec.update({f: 0 for f in TOKEN_FIELDS})
    return rec


def _accumulate_tokens(rec, event):
    rec["responses"] += 1
    for f in TOKEN_FIELDS:
        rec[f] += event[f]


def _sealed(rec):
    """Copy a running record with its derived `total` filled in."""
    out = dict(rec)
    out["total"] = rec["input"] + rec["output"] + rec["cache_read"] + rec["cache_write"]
    return out


def summarize_tokens(events):
    """Aggregate token events into overall totals plus a per-model breakdown."""
    overall = _new_token_rec()
    per_model = defaultdict(_new_token_rec)
    for event in events:
        _accumulate_tokens(overall, event)
        _accumulate_tokens(per_model[event["model"] or "unknown"], event)
    summary = _sealed(overall)
    models = []
    for model, rec in per_model.items():
        entry = {"model": model}
        entry.update(_sealed(rec))
        models.append(entry)
    # Biggest consumer first, name as the tie-break so output is deterministic.
    models.sort(key=lambda m: (-m["total"], m["model"]))
    summary["by_model"] = models
    return summary


def tokens_by_day(events):
    """Bucket token events into per-day (UTC) summaries, each with `by_model`.

    The per-model split lets a consumer show model usage for any date range
    by summing the days in it.
    """
    daily = defaultdict(list)
    for event in events:
        daily[event["ts"].date()].append(event)
    return {day: summarize_tokens(day_events) for day, day_events in daily.items()}


# --------------------------------------------------------------------------- #
# Tool-call accounting
# --------------------------------------------------------------------------- #
#
# Each tool call becomes {"ts", "name", "error"}. `error` is True/False on
# Claude and None on Codex, whose logs don't flag failures consistently.
# Scanners collect calls only when handed a place to put them (`tools`), so
# their return shapes are the same with or without --tools.

def summarize_tools(calls):
    """Aggregate tool calls into totals plus a per-tool breakdown.

    `errors` is None when no call in the group could report one, so "unknown"
    never reads as "no failures". `retries` counts calls that repeat the tool
    of a failed call right before them (`_mark_retries`), and is None on the
    same terms.
    """
    def tally(group):
        known = [c["error"] for c in group if c["error"] is not None]
        retries = [c["retry"] for c in group if c.get("retry") is not None]
        return {"calls": len(group), "errors": sum(known) if known else None,
                "retries": sum(retries) if retries else None}

    per_tool = defaultdict(list)
    for call in calls:
        per_tool[call["name"]].append(call)
    summary = tally(calls)
    by_tool = []
    for name, group in per_tool.items():
        entry = {"tool": name}
        entry.update(tally(group))
        by_tool.append(entry)
    by_tool.sort(key=lambda t: (-t["calls"], t["tool"]))
    summary["by_tool"] = by_tool
    return summary


def _mark_retries(calls):
    """Flag each call that repeats the tool of a failed call just before it.

    `calls` are one log's calls in the order they were made, so a retry is
    the model trying the same tool again after it failed. Only Claude reports
    failures, so only Claude calls are marked; Codex calls carry no flag.
    """
    prev = None
    for call in calls:
        call["retry"] = bool(prev is not None and prev["error"]
                             and prev["name"] == call["name"])
        prev = call


def tools_by_day(calls):
    """Bucket tool calls into per-day (UTC) summaries, each with `by_tool`."""
    daily = defaultdict(list)
    for call in calls:
        daily[call["ts"].date()].append(call)
    return {day: summarize_tools(group) for day, group in daily.items()}


def _epoch(dt):
    return int(dt.timestamp())


def summarize_skills(uses, stamp=None, provider=None):
    """Aggregate skill uses by name and initiator.

    Explicit requests go to by_user. Automatic uses go to the corresponding
    provider. `stamp` formats first/last (default ISO).
    """
    stamp = stamp or _iso
    providers = (_provider_names(provider) if provider else
                 sorted({u.get("provider", "claude") for u in uses}))
    per_skill = defaultdict(list)
    for use in uses:
        per_skill[use["name"]].append(use)
    by_skill = []
    for name, group in per_skill.items():
        automatic = {"by_" + p: 0 for p in providers}
        for use in group:
            if not use["typed"]:
                automatic["by_" + use.get("provider", "claude")] += 1
        by_skill.append({
            "skill": name,
            "uses": len(group),
            **automatic,
            "by_user": len(group) - sum(automatic.values()),
            "first": stamp(min(u["ts"] for u in group)),
            "last": stamp(max(u["ts"] for u in group)),
        })
    by_skill.sort(key=lambda k: (-k["uses"], k["skill"]))
    return {"uses": len(uses), "by_skill": by_skill}


def skills_by_day(uses, stamp=None, provider=None):
    """Bucket skill uses into per-day (UTC) summaries, each with `by_skill`."""
    daily = defaultdict(list)
    for use in uses:
        daily[use["ts"].date()].append(use)
    return {day: summarize_skills(group, stamp, provider)
            for day, group in daily.items()}


# --------------------------------------------------------------------------- #
# Extra reports  (--files, --context, --latency, --agents)
# --------------------------------------------------------------------------- #
#
# Each report is a list of records that carry at least "ts", collected by the
# scanners in the same pass as everything else, and only when asked for.
# `EXTRAS` maps a report's name to its summarizer and text helpers, so all four
# share one path through the views instead of a parameter each:
#
#   files    {"ts", "path", "added", "deleted"}            one per file edited
#   context  {"ts", "kind": "response", "tokens", "window"}  main thread only
#            {"ts", "kind": "compaction", "trigger", "pre_tokens"}
#   latency  {"ts", "turn", "first"}       seconds; either one may be None
#   agents   {"ts", "kind": "spawn", "type", "error", "nested"}
#            {"ts", "kind": "run", "type", "tokens", "depth"}
#
# Summarizers take the records and a context dict: `provider`, plus for files
# `root` (paths under it are shown relative), `anonymize`, and `by_file`
# (whether to list files; project level only, since paths from different
# projects can't be told apart once they are made relative).

EXTRA_NAMES = ("files", "context", "latency", "agents")


def _count_lines(text):
    if not isinstance(text, str) or not text:
        return 0
    return text.count("\n") + (0 if text.endswith("\n") else 1)


def _diff_counts(lines, in_hunk=False):
    """(added, deleted) from unified-diff lines.

    File headers (`--- a/x`, `+++ b/x`) come before the first `@@` and are
    skipped. Claude's structuredPatch hunks carry no headers, so its lines are
    read with `in_hunk` set.
    """
    added = deleted = 0
    for line in lines:
        if not isinstance(line, str):
            continue
        if line.startswith("@@"):
            in_hunk = True
        elif not in_hunk:
            continue
        elif line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            deleted += 1
    return added, deleted


def _file_label(path, root=None, anonymize=False):
    """How a file is shown: relative to the project, or hashed when anonymized.

    The hash keeps the extension, so a consumer can still group by language.
    """
    if anonymize:
        ext = os.path.splitext(path)[1][:12]
        return hashlib.sha1(path.encode("utf-8")).hexdigest()[:8] + ext
    if root:
        root = root.rstrip("/\\")
        for sep in ("/", "\\"):
            if path.startswith(root + sep):
                return path[len(root) + 1:]
    return path


def summarize_files(records, ctx=None):
    """Edits and changed lines, with a per-file list when `by_file` is set."""
    ctx = ctx or {}
    per_file = {}
    for r in records:
        rec = per_file.setdefault(r["path"], [0, 0, 0])
        rec[0] += 1
        rec[1] += r["added"]
        rec[2] += r["deleted"]
    summary = {
        "files": len(per_file),
        "edits": len(records),
        "lines_added": sum(r["added"] for r in records),
        "lines_deleted": sum(r["deleted"] for r in records),
    }
    if ctx.get("by_file"):
        rows = [{"path": _file_label(path, ctx.get("root"), ctx.get("anonymize")),
                 "edits": edits, "lines_added": added, "lines_deleted": deleted}
                for path, (edits, added, deleted) in per_file.items()]
        rows.sort(key=lambda f: (-f["edits"],
                                 -(f["lines_added"] + f["lines_deleted"]),
                                 f["path"]))
        summary["by_file"] = rows
    return summary


def summarize_context(records, ctx=None):
    """Context size per response, and compactions.

    Utilization needs the window size, which only Codex logs. It is computed
    over the responses that carry one and is None when none do.
    """
    responses = [r for r in records if r["kind"] == "response"]
    compactions = [r for r in records if r["kind"] == "compaction"]
    known = [r for r in responses if r.get("window")]
    ratios = [r["tokens"] / r["window"] for r in known]
    sizes = [r["tokens"] for r in responses]
    return {
        "responses": len(responses),
        "mean_tokens": round(sum(sizes) / len(sizes)) if sizes else None,
        "peak_tokens": max(sizes) if sizes else None,
        "window": max(r["window"] for r in known) if known else None,
        "mean_utilization": round(sum(ratios) / len(ratios), 3) if ratios else None,
        "peak_utilization": round(max(ratios), 3) if ratios else None,
        "compactions": len(compactions),
        "auto": sum(1 for r in compactions if r.get("trigger") == "auto"),
        "manual": sum(1 for r in compactions if r.get("trigger") == "manual"),
        # Codex doesn't say what started a compaction.
        "unknown": sum(1 for r in compactions
                       if r.get("trigger") not in ("auto", "manual")),
    }


def _stats(values):
    """Nearest-rank p50/p90 plus mean and max, in seconds, or None."""
    if not values:
        return None
    values = sorted(values)

    def rank(p):
        return values[max(0, math.ceil(p * len(values)) - 1)]
    return {"p50": round(rank(0.5), 1), "p90": round(rank(0.9), 1),
            "mean": round(sum(values) / len(values), 1),
            "max": round(values[-1], 1)}


def summarize_latency(records, ctx=None):
    """Turn duration and time to first response, as distributions."""
    turns = [r["turn"] for r in records if r.get("turn") is not None]
    first = [r["first"] for r in records if r.get("first") is not None]
    return {"turns": len(turns), "turn_seconds": _stats(turns),
            "responses": len(first), "first_response_seconds": _stats(first)}


def summarize_agents(records, ctx=None):
    """Subagent spawns and the transcripts they left, by agent type.

    Only Claude logs subagents in a form clockwork reads, so a Codex-only
    summary reports None rather than zero.
    """
    if (ctx or {}).get("provider") == "codex":
        return {"spawns": None, "errors": None, "nested": None, "runs": None,
                "tokens": None, "max_depth": None, "by_type": []}
    spawns = [r for r in records if r["kind"] == "spawn"]
    runs = [r for r in records if r["kind"] == "run"]
    per_type = defaultdict(lambda: {"spawns": 0, "errors": 0, "runs": 0,
                                    "tokens": 0})
    for s in spawns:
        per_type[s["type"]]["spawns"] += 1
        per_type[s["type"]]["errors"] += int(s["error"])
    for r in runs:
        per_type[r["type"]]["runs"] += 1
        per_type[r["type"]]["tokens"] += r["tokens"]
    by_type = [dict(type=name, **counts) for name, counts in per_type.items()]
    by_type.sort(key=lambda t: (-t["spawns"], -t["runs"], t["type"]))
    return {
        "spawns": len(spawns),
        "errors": sum(int(s["error"]) for s in spawns),
        "nested": sum(int(s["nested"]) for s in spawns),
        "runs": len(runs),
        "tokens": sum(r["tokens"] for r in runs),
        "max_depth": max((r["depth"] for r in runs), default=0),
        "by_type": by_type,
    }


class _DayBuckets(dict):
    """Per-day summaries of one extra report; `empty` stands in for a day
    with no records."""

    def __init__(self, items, empty):
        super().__init__(items)
        self.empty = empty


def extra_by_day(name, records, ctx):
    """Bucket one extra report's records into per-day (UTC) summaries."""
    summarize = EXTRAS[name]["summarize"]
    ctx = dict(ctx, by_file=False)
    daily = defaultdict(list)
    for r in records:
        daily[r["ts"].date()].append(r)
    return _DayBuckets({day: summarize(group, ctx) for day, group in daily.items()},
                       summarize([], ctx))


def _fmt_seconds(sec):
    if sec is None:
        return "-"
    if sec < 60:
        return f"{sec:.0f}s" if sec >= 10 else f"{sec:.1f}s"
    if sec < 3600:
        return f"{int(sec) // 60}m {int(sec) % 60:02d}s"
    return fmt_duration(sec / 60)


def _fmt_files_line(s, provider):
    return (f"{s['files']:,} files · {s['edits']:,} edits · "
            f"+{s['lines_added']:,} / -{s['lines_deleted']:,} lines")


def _fmt_context_line(s, provider):
    if not s["responses"] and not s["compactions"]:
        return "no data"
    parts = []
    if s["responses"]:
        parts.append(f"peak {fmt_tokens(s['peak_tokens'])} · mean "
                     f"{fmt_tokens(s['mean_tokens'])} tokens per response")
    if s["peak_utilization"] is not None:
        note = " (Codex only)" if provider == "both" else ""
        parts.append(f"{s['peak_utilization']:.0%} peak of window{note}")
    noun = "compaction" if s["compactions"] == 1 else "compactions"
    triggers = [f"{s[k]:,} {k}" for k in ("auto", "manual", "unknown") if s[k]]
    if triggers == [f"{s['unknown']:,} unknown"]:
        triggers = ["trigger unknown"]
    parts.append(f"{s['compactions']:,} {noun}"
                 + (f" ({', '.join(triggers)})" if triggers else ""))
    return " · ".join(parts)


def _fmt_latency_line(s, provider):
    if not s["turns"] and not s["responses"]:
        return "no data"
    parts = []
    if s["turns"]:
        t = s["turn_seconds"]
        parts.append(f"{s['turns']:,} turns · median {_fmt_seconds(t['p50'])} · "
                     f"p90 {_fmt_seconds(t['p90'])}")
    if s["responses"]:
        parts.append("first response median "
                     f"{_fmt_seconds(s['first_response_seconds']['p50'])}")
    return " · ".join(parts)


def _fmt_agents_line(s, provider):
    if s["spawns"] is None:
        return "not reported by Codex"
    note = " (Claude only)" if provider == "both" else ""
    errors = "error" if s["errors"] == 1 else "errors"
    return (f"{s['spawns']:,} spawns · {s['errors']:,} {errors} · "
            f"{s['nested']:,} nested · {fmt_tokens(s['tokens'])} tokens{note}")


FILE_TABLE_WIDTH = 80
FILE_TABLE_ROWS = 15


def _print_files_table(s, provider):
    """Most edited files, when the summary lists them."""
    rows = s.get("by_file")
    if not rows:
        return
    print(f"\n  {'FILE':<48} {'EDITS':>7} {'ADDED':>9} {'DELETED':>9}")
    print("-" * FILE_TABLE_WIDTH)
    for f in rows[:FILE_TABLE_ROWS]:
        name = f["path"]
        if len(name) > 47:
            name = "…" + name[-46:]
        print(f"  {name:<48} {f['edits']:>7,} {f['lines_added']:>9,} "
              f"{f['lines_deleted']:>9,}")
    if len(rows) > FILE_TABLE_ROWS:
        print(f"  … {len(rows) - FILE_TABLE_ROWS} more (see --json)")
    print("-" * FILE_TABLE_WIDTH)
    print(f"  {'TOTAL':<48} {s['edits']:>7,} {s['lines_added']:>9,} "
          f"{s['lines_deleted']:>9,}")


def _print_agents_table(s, provider):
    """Subagent spawns and runs per agent type."""
    if not s["by_type"]:
        return
    print(f"\n  {'AGENT TYPE':<36} {'SPAWNS':>7} {'ERRORS':>7} {'RUNS':>6} "
          f"{'TOKENS':>9}")
    print("-" * 74)
    for t in s["by_type"]:
        name = t["type"]
        if len(name) > 35:
            name = "…" + name[-34:]
        print(f"  {name:<36} {t['spawns']:>7,} {t['errors']:>7,} "
              f"{t['runs']:>6,} {fmt_tokens(t['tokens']):>9}")
    print("-" * 74)
    print(f"  {'TOTAL':<36} {s['spawns']:>7,} {s['errors']:>7,} "
          f"{s['runs']:>6,} {fmt_tokens(s['tokens']):>9}")


EXTRAS = {
    "files": {"label": "Files", "summarize": summarize_files,
              "line": _fmt_files_line, "table": _print_files_table},
    "context": {"label": "Context", "summarize": summarize_context,
                "line": _fmt_context_line, "table": None},
    "latency": {"label": "Latency", "summarize": summarize_latency,
                "line": _fmt_latency_line, "table": None},
    "agents": {"label": "Agents", "summarize": summarize_agents,
               "line": _fmt_agents_line, "table": _print_agents_table},
}


def _summarize_extras(found, ctx):
    return {name: EXTRAS[name]["summarize"](records, ctx)
            for name, records in found.items()}


def _print_extra_lines(summaries, provider, width=8):
    for name, summary in summaries.items():
        label = EXTRAS[name]["label"]
        print(f"  {label:<{width}}: {EXTRAS[name]['line'](summary, provider)}")


def _print_extra_tables(summaries, provider):
    for name, summary in summaries.items():
        if EXTRAS[name]["table"]:
            EXTRAS[name]["table"](summary, provider)


def _filter_events(events, since, until):
    if since is None and until is None:
        return events
    return [
        e for e in events
        if (since is None or e["ts"] >= since) and (until is None or e["ts"] <= until)
    ]


def fmt_tokens(n):
    """Compact token count for table cells (1_234_567 -> '1.2M')."""
    for cutoff, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if n >= cutoff:
            return f"{n / cutoff:.1f}{suffix}"
    return str(int(n))


def fmt_duration(minutes):
    h = int(minutes) // 60
    m = int(minutes) % 60
    if h > 0:
        return f"{h}h {m:02d}m"
    return f"{m}m"


def _parse_ts(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError):
        return None
    # Normalize everything to UTC-aware so timestamps from mixed sources
    # (some tz-aware, some naive) can be safely sorted and subtracted.
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_date_bound(value, end_of_day=False):
    """Parse a --since/--until value into a UTC-aware datetime.

    Accepts a relative form (`7d`, `2w`) meaning that many days/weeks before
    now, a bare ISO date (`YYYY-MM-DD`), or a full ISO timestamp. A bare date
    used as an upper bound snaps to the end of that day so the day is inclusive.
    """
    if not value:
        return None
    value = value.strip()
    m = re.fullmatch(r"(\d+)([dw])", value.lower())
    if m:
        n = int(m.group(1))
        delta = timedelta(weeks=n) if m.group(2) == "w" else timedelta(days=n)
        return datetime.now(timezone.utc) - delta
    try:
        dt = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        if end_of_day:
            dt = dt.replace(hour=23, minute=59, second=59, microsecond=999999)
        return dt
    except ValueError:
        pass
    dt = _parse_ts(value)
    if dt is None:
        raise ValueError(
            f"unrecognized date {value!r} (use YYYY-MM-DD, an ISO timestamp, "
            f"or a relative form like 7d / 2w)"
        )
    return dt


def _filter_timestamps(timestamps, since, until):
    """Keep only timestamps within [since, until] (either bound may be None)."""
    if since is None and until is None:
        return timestamps
    return [
        ts for ts in timestamps
        if (since is None or ts >= since) and (until is None or ts <= until)
    ]


def _iso(dt):
    return dt.isoformat() if dt else None


def _print_json(obj):
    print(json.dumps(obj, indent=2))


def _stdout_target():
    """Best-effort name of where stdout is going, for status messages.

    Returns the basename of the file when stdout is redirected to a regular
    file (`> out.json`), or None for a terminal or a pipe. Purely cosmetic;
    any failure degrades to None so it never affects the export itself.
    """
    try:
        if os.isatty(1):
            return None
    except Exception:
        return None
    path = None
    try:  # macOS / BSD: ask the kernel for fd 1's path
        import fcntl
        f_getpath = getattr(fcntl, "F_GETPATH", 50)
        raw = fcntl.fcntl(1, f_getpath, b"\0" * 1024)
        path = raw.split(b"\0", 1)[0].decode() or None
    except Exception:
        try:  # Linux: /proc symlink
            path = os.readlink("/proc/self/fd/1")
        except Exception:
            path = None
    if path and os.path.isfile(path):
        return os.path.basename(path)
    return None


def _project_id(provider, path):
    """Stable short id for a (provider, path) pair (survives anonymization).

    Hashing the provider alongside the path keeps ids distinct when the same
    project is touched by more than one tool, so a combined export can carry
    two entries for one path without id collisions.
    """
    return hashlib.sha1(f"{provider}\0{path}".encode("utf-8")).hexdigest()[:8]


def _display_name(path):
    return os.path.basename(path.rstrip("/\\")) or path


# --------------------------------------------------------------------------- #
# Claude backend  (~/.claude/projects/<encoded-path>/*.jsonl)
# --------------------------------------------------------------------------- #

def _claude_encode_path(path):
    """Encode a path the way Claude Code names its per-project log folder.

    Every character that is not an ASCII letter or digit becomes `-`, so
    `/a/team-5/My Drive` and `/a/team/5/My-Drive` both encode to
    `-a-team-5-My-Drive`. That makes the encoding lossy; see
    `_claude_folder_cwd` for recovering the real path.
    """
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def path_to_claude_folder(project_path):
    abs_path = os.path.abspath(os.path.expanduser(project_path))
    folder_name = _claude_encode_path(abs_path)
    if folder_name.startswith("-"):
        folder_name = folder_name[1:]
    return folder_name


def _claude_session_files(folder_dir):
    """Return ([session logs], [subagent logs]) for one Claude project folder.

    Subagent transcripts are not part of the session log: Claude Code writes
    them beside it, under `<session-id>/subagents/agent-*.jsonl`.
    """
    sessions = glob.glob(os.path.join(folder_dir, "*.jsonl"))
    subagents = glob.glob(os.path.join(folder_dir, "*", "subagents", "*.jsonl"))
    return sessions, subagents


def _claude_resolve_files(project_path):
    """Return (folder_name, [session logs], [subagent logs]) for a project
    path, or (None, [], [])."""
    folder = path_to_claude_folder(project_path)
    # Claude Code retains the leading dash from the absolute path, so try both
    # the dash-prefixed and stripped forms to match whichever convention exists.
    for candidate in ("-" + folder, folder):
        files, subagents = _claude_session_files(os.path.join(CLAUDE_DIR, candidate))
        if files:
            return candidate, files, subagents
    return None, [], []


_CLAUDE_USAGE_FIELDS = (
    ("input", "input_tokens"),
    ("output", "output_tokens"),
    ("cache_read", "cache_read_input_tokens"),
    ("cache_write", "cache_creation_input_tokens"),
)


def _claude_token_event(record, dt, seen):
    """Normalize one Claude assistant record into a token event, or None.

    Claude Code writes one line per content block — thinking, text, and each
    tool_use — and every line repeats the usage of the whole API response.
    Counting per line inflates totals roughly 2.6x, so responses are
    deduplicated on the message id (falling back to the request id).

    The repeated usage is not always identical: subagent logs write the first
    line while the response is still streaming (`output_tokens: 3`) and only
    the last line carries the final count. So a repeat is folded into the
    event already recorded, keeping the larger value per field. Main-thread
    lines are identical, so for them this is the same as keeping the first.
    `seen` maps each key to the event recorded for it.
    """
    message = record.get("message") or {}
    usage = message.get("usage")
    model = message.get("model")
    # `<synthetic>` marks locally generated messages (errors, interrupts);
    # they carry a zero usage block and never hit the API.
    if not usage or not model or model == "<synthetic>" or dt is None:
        return None
    event = {"ts": dt, "model": model}
    for field, usage_key in _CLAUDE_USAGE_FIELDS:
        event[field] = usage.get(usage_key) or 0
    event["reasoning"] = 0  # Claude folds thinking into output_tokens
    key = message.get("id") or record.get("requestId")
    if key is not None:
        prior = seen.get(key)
        if prior is not None:
            for field, _ in _CLAUDE_USAGE_FIELDS:
                prior[field] = max(prior[field], event[field])
            return None
        seen[key] = event
    return event


def _claude_collect_edit(record, dt, out, seen):
    """Add the file a successful Edit/Write/NotebookEdit result changed,
    with line counts.

    Claude Code puts the outcome of a file tool on the result record as
    `toolUseResult`: `filePath` plus a `structuredPatch` of diff hunks. A new
    file written whole has an empty patch and its text in `content`.
    NotebookEdit reports `notebook_path` with the cell's `old_source` and
    `new_source` instead, so its lines come from diffing the two. Failed
    calls carry a plain string there instead, so they never match. Results
    are deduplicated on their tool-use id, for resumed sessions.
    """
    result = record.get("toolUseResult")
    if dt is None or not isinstance(result, dict):
        return
    path = result.get("filePath")
    notebook = not isinstance(path, str)
    if notebook:
        path = result.get("notebook_path")
        if not isinstance(path, str) or result.get("error"):
            return
    key = record.get("uuid")
    content = (record.get("message") or {}).get("content")
    for block in content if isinstance(content, list) else []:
        if isinstance(block, dict) and block.get("type") == "tool_result":
            if block.get("is_error"):
                return
            key = block.get("tool_use_id") or key
            break
    if key is not None:
        if key in seen:
            return
        seen.add(key)
    added = deleted = 0
    patch = result.get("structuredPatch")
    if notebook:
        added, deleted = _source_diff(result.get("old_source"),
                                      result.get("new_source"))
    elif isinstance(patch, list) and patch:
        for hunk in patch:
            if isinstance(hunk, dict) and isinstance(hunk.get("lines"), list):
                a, d = _diff_counts(hunk["lines"], in_hunk=True)
                added += a
                deleted += d
    elif result.get("type") == "create":
        added = _count_lines(result.get("content"))
    out.append({"ts": dt, "path": path, "added": added, "deleted": deleted})


def _source_diff(old, new):
    """(added, deleted) lines between two texts, as a unified diff counts them."""
    old = old.splitlines() if isinstance(old, str) else []
    new = new.splitlines() if isinstance(new, str) else []
    return _diff_counts(difflib.unified_diff(old, new, lineterm=""))


# Tools that start a subagent: `Task` in older Claude Code, `Agent` in newer.
_CLAUDE_AGENT_TOOLS = ("Task", "Agent")


def _claude_collect_spawns(record, dt, out, seen, nested):
    """Add the subagents a record starts, and mark the ones that failed."""
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        if (block.get("type") == "tool_use"
                and block.get("name") in _CLAUDE_AGENT_TOOLS):
            uid = block.get("id")
            if dt is None or (uid is not None and uid in seen):
                continue
            kind = (block.get("input") or {}).get("subagent_type")
            spawn = {"ts": dt, "kind": "spawn",
                     "type": str(kind or "general-purpose"),
                     "error": False, "nested": nested}
            out.append(spawn)
            if uid is not None:
                seen[uid] = spawn
        elif block.get("type") == "tool_result" and block.get("is_error"):
            spawn = seen.get(block.get("tool_use_id"))
            if spawn is not None:
                spawn["error"] = True


def _claude_collect_system(record, dt, context, latency, seen):
    """Read compactions and turn durations from `system` records.

    `compact_boundary` marks a compaction, with its trigger and the context
    size before it. `turn_duration` is written when a turn ends and gives its
    length; the sample is dated by when the turn started, like the
    first-response samples, so a turn that runs past midnight stays on the
    day it began. Both are deduplicated on record uuid.
    """
    subtype = record.get("subtype")
    uid = record.get("uuid")
    if dt is None or (uid is not None and uid in seen):
        return
    if subtype == "compact_boundary" and context is not None:
        meta = record.get("compactMetadata") or {}
        context.append({"ts": dt, "kind": "compaction",
                        "trigger": meta.get("trigger"),
                        "pre_tokens": meta.get("preTokens")})
    elif subtype == "turn_duration" and latency is not None:
        ms = record.get("durationMs")
        if not isinstance(ms, (int, float)) or ms < 0:
            return
        latency.append({"ts": dt - timedelta(milliseconds=ms),
                        "turn": ms / 1000, "first": None})
    else:
        return
    if uid is not None:
        seen.add(uid)


def _claude_agent_meta(path):
    """The `agent-*.meta.json` Claude Code writes beside a subagent log."""
    meta_path = re.sub(r"\.jsonl$", ".meta.json", path)
    try:
        with open(meta_path, encoding="utf-8") as fh:
            meta = json.load(fh)
    except (OSError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


# Leading text of user-role records that Claude Code writes on the user's
# behalf rather than from anything sent as a prompt: local slash-command
# echoes and output (/model, /clear), `!` shell input and output, background
# task notifications, and interrupt markers. Skill-style commands that do go
# to the model start with `<command-message>` instead and are kept.
_CLAUDE_NOT_TYPED_PREFIXES = (
    "<command-name>",
    "<local-command-stdout>",
    "<local-command-stderr>",
    "<local-command-caveat>",
    "<bash-input>",
    "<bash-stdout>",
    "<bash-stderr>",
    "<task-notification>",
    "<system-reminder>",
    "[Request interrupted by user",
)


def _claude_is_typed_text(text):
    text = (text or "").lstrip()
    return bool(text) and not text.startswith(_CLAUDE_NOT_TYPED_PREFIXES)


def _claude_is_human_prompt(record):
    """True when a user-role record is a message a person sent.

    Most user-role records are not: the API returns every tool result to the
    model as a user message, and Claude Code also logs injected context and
    command output under the same role. Newer logs tag real input with
    `origin.kind == "human"`, and that tag is trusted wherever it is present.
    Records without an `origin` (older logs, and some newer ones) are
    classified by shape instead.

    One shape needs care: a message typed while a tool is running is folded
    into that tool's result record as an extra text block. So a tool result
    alone is not a prompt, but a tool result carrying typed text is.
    """
    origin = record.get("origin")
    if isinstance(origin, dict) and origin.get("kind"):
        return origin["kind"] == "human"
    if record.get("isMeta") or record.get("isCompactSummary"):
        return False
    content = (record.get("message") or {}).get("content")
    if isinstance(content, str):
        return _claude_is_typed_text(content)
    if not isinstance(content, list):
        return False
    blocks = [b for b in content if isinstance(b, dict)]
    texts = [b.get("text") for b in blocks if b.get("type") == "text"]
    if any(_claude_is_typed_text(t) for t in texts):
        return True
    # No typed text: an image pasted on its own still counts; a bare tool
    # result or a wrapper-only record does not.
    has_tool_result = any(b.get("type") == "tool_result" for b in blocks)
    return not texts and not has_tool_result and bool(blocks)


def _claude_collect_tools(record, dt, tools, seen):
    """Add a record's tool calls to `tools`, and mark the ones that failed.

    Calls are deduplicated on the tool-use id, because a resumed session
    replays earlier messages into its new log. `seen` maps id to call, which
    is also how a later result finds the call it belongs to.
    """
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use":
            uid = block.get("id")
            if dt is None or (uid is not None and uid in seen):
                continue
            call = {"ts": dt, "name": block.get("name") or "unknown",
                    "error": False}
            tools.append(call)
            if uid is not None:
                seen[uid] = call
        elif block.get("type") == "tool_result" and block.get("is_error"):
            call = seen.get(block.get("tool_use_id"))
            if call is not None:
                call["error"] = True


# Built-in commands that are logged in the same shape as a typed skill.
_CLAUDE_NOT_SKILLS = ("insights",)


def _claude_collect_skills(record, dt, skills, seen):
    """Add the skills a record starts to `skills`.

    Claude starts a skill with a `Skill` tool call. One typed as a slash
    command is logged as a user message opening with `<command-message>`,
    unlike local commands such as /clear, which open with `<command-name>`.
    Uses are deduplicated on tool-use id or record uuid, and a `Skill` call
    that failed is taken back out, since the skill never ran.
    """
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    texts = [content] if isinstance(content, str) else []
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text":
            texts.append(block.get("text") or "")
        elif kind == "tool_use" and block.get("name") == "Skill":
            uid = block.get("id")
            name = str((block.get("input") or {}).get("skill") or "").lstrip("/")
            if dt is None or not name or (uid is not None and uid in seen):
                continue
            use = {"ts": dt, "name": name, "typed": False}
            skills.append(use)
            if uid is not None:
                seen[uid] = use
        elif kind == "tool_result" and block.get("is_error"):
            failed = seen.get(block.get("tool_use_id"))
            if failed is not None:
                # By identity: two uses can compare equal.
                skills[:] = [u for u in skills if u is not failed]
    if dt is None or record.get("type") != "user":
        return
    for text in texts:
        if not text.lstrip().startswith("<command-message>"):
            continue
        match = re.search(r"<command-name>/?([^<]+)</command-name>", text)
        name = match.group(1).strip() if match else ""
        uid = record.get("uuid")
        if (not name or name in _CLAUDE_NOT_SKILLS
                or (uid is not None and uid in seen)):
            continue
        use = {"ts": dt, "name": name, "typed": True}
        skills.append(use)
        if uid is not None:
            seen[uid] = use


def _claude_scan_files(files, subagent_files=(), tools=None, skills=None,
                       extras=None):
    """Return (activity timestamps, token events, human prompt timestamps)
    from Claude .jsonl files.

    Activity is every user-role record, tool results included. Those are what
    show Claude working through a long autonomous run, so session grouping and
    active time are built on them. Human prompts are the subset a person
    actually sent (`_claude_is_human_prompt`), deduplicated on record uuid
    because a resumed session replays earlier messages into its new log.

    Everything comes out of a single pass. The token dedup map is shared
    across the whole file list so a response replayed into a resumed
    session's log is still only counted once.

    `subagent_files` contribute token events and tool calls only. Their
    user-role records are the parent's task prompt plus tool results, none of
    it typed by a person (see ROADMAP §1, which is where subagent activity
    belongs).

    Tool calls are appended to the `tools` list when one is given, and skill
    uses to the `skills` list. `extras` maps the names of extra reports
    (`EXTRAS`) to the lists their records go in:

      files    edits from session and subagent logs alike
      context  main-thread response sizes and compactions
      latency  turn durations, and the time from each human prompt to the
               first assistant record after it (main thread only)
      agents   subagent spawns, plus one run per subagent log with its type
               (from the log's meta file) and the tokens it used
    """
    extras = extras or {}
    files_out = extras.get("files")
    context_out = extras.get("context")
    latency_out = extras.get("latency")
    agents_out = extras.get("agents")
    timestamps = []
    human = []
    events = []
    seen = {}
    seen_prompts = set()
    seen_tools = {}
    seen_skills = {}
    seen_edits = set()
    seen_system = set()
    seen_spawns = {}
    sources = [(f, True) for f in sorted(files)]
    sources += [(f, False) for f in sorted(subagent_files)]
    for f, is_session in sources:
        first_call = len(tools) if tools is not None else 0
        first_event = len(events)
        file_start = None
        pending = None  # the human prompt still waiting for a first response
        with open(f, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                role = d.get("role") or d.get("type", "")
                dt = _parse_ts(d.get("timestamp"))
                if file_start is None:
                    file_start = dt
                if tools is not None:
                    _claude_collect_tools(d, dt, tools, seen_tools)
                if skills is not None:
                    _claude_collect_skills(d, dt, skills, seen_skills)
                if files_out is not None:
                    _claude_collect_edit(d, dt, files_out, seen_edits)
                if agents_out is not None:
                    _claude_collect_spawns(d, dt, agents_out, seen_spawns,
                                           not is_session)
                if is_session and role == "system":
                    _claude_collect_system(d, dt, context_out, latency_out,
                                           seen_system)
                if dt and role in ("human", "user"):
                    if not is_session:
                        continue
                    timestamps.append(dt)
                    if _claude_is_human_prompt(d):
                        uid = d.get("uuid")
                        if uid is None or uid not in seen_prompts:
                            seen_prompts.add(uid)
                            human.append(dt)
                            if not d.get("isSidechain"):
                                pending = dt
                elif role == "assistant":
                    event = _claude_token_event(d, dt, seen)
                    if event:
                        events.append(event)
                    model = (d.get("message") or {}).get("model")
                    if (pending is not None and dt is not None and is_session
                            and model and model != "<synthetic>"):
                        if latency_out is not None:
                            latency_out.append({
                                "ts": pending, "turn": None,
                                "first": max(0.0, (dt - pending).total_seconds())})
                        pending = None
        if tools is not None:
            _mark_retries(tools[first_call:])
        if is_session and context_out is not None:
            for e in events[first_event:]:
                context_out.append({
                    "ts": e["ts"], "kind": "response",
                    "tokens": e["input"] + e["cache_read"] + e["cache_write"],
                    "window": None})
        if not is_session and agents_out is not None and file_start:
            meta = _claude_agent_meta(f)
            agents_out.append({
                "ts": file_start, "kind": "run",
                "type": str(meta.get("agentType") or "unknown"),
                "tokens": sum(e["input"] + e["output"] + e["cache_read"]
                              + e["cache_write"] for e in events[first_event:]),
                "depth": meta.get("spawnDepth") if isinstance(
                    meta.get("spawnDepth"), int) else 1})
    return sorted(timestamps), events, sorted(human)


def _claude_folder_to_pretty(folder):
    """Best-effort readable path from a Claude folder name (display only)."""
    if sys.platform == "win32":
        return folder
    return "/" + folder.lstrip("-").replace("-", "/")


def _claude_folder_cwd(folder, files):
    """The project's real path, read from the `cwd` its records carry.

    The folder name can't be decoded reliably (`team-5` and `team/5` encode
    alike), and a wrong decode both mislabels the project and stops `both`
    from merging it with the Codex rollouts for the same path. Every Claude
    record carries `cwd`, so take the first one that encodes back to this
    folder's name. The check matters because a session that `cd`s elsewhere
    records the new cwd. Falls back to the decoded name if nothing matches.
    """
    for f in sorted(files):
        try:
            with open(f, encoding="utf-8") as fh:
                for line in fh:
                    if '"cwd"' not in line:
                        continue
                    try:
                        cwd = json.loads(line).get("cwd")
                    except (json.JSONDecodeError, AttributeError):
                        continue
                    if cwd and _claude_encode_path(cwd) == folder:
                        return cwd
        except OSError:
            continue
    return _claude_folder_to_pretty(folder)


def claude_scan_single(project_path, tools=None, skills=None, extras=None):
    folder, files, subagents = _claude_resolve_files(project_path)
    if not files:
        return None, 0, [], [], []
    ts, events, human = _claude_scan_files(files, subagents, tools, skills,
                                           extras)
    return folder, len(files), ts, events, human


def _new_found(extras):
    """Per-file (or per-folder) lists for each requested extra report."""
    return None if extras is None else {name: [] for name in extras}


def _keep_found(extras, label, found):
    """File one folder's or rollout's extra records under its project."""
    for name, records in (found or {}).items():
        extras[name][label].extend(records)


def claude_single(project_path):
    folder, count, ts, _, human = claude_scan_single(project_path)
    return folder, count, ts, human


def claude_scan(tools=None, skills=None, extras=None):
    result = []
    for folder in _claude_list_folders():
        files, subagents = _claude_session_files(os.path.join(CLAUDE_DIR, folder))
        calls = None if tools is None else []
        uses = None if skills is None else []
        found = _new_found(extras)
        ts, events, human = _claude_scan_files(files, subagents, calls, uses,
                                               found)
        if ts:
            label = _claude_folder_cwd(folder, files)
            result.append((label, ts, events, human))
            if calls:
                tools[label].extend(calls)
            if uses:
                skills[label].extend(uses)
            _keep_found(extras, label, found)
    return result


def claude_all():
    return [(label, ts, human) for label, ts, _, human in claude_scan()]


def _claude_list_folders():
    if not os.path.exists(CLAUDE_DIR):
        return []
    # Skip stray files such as macOS's .DS_Store; only folders hold logs.
    return sorted(name for name in os.listdir(CLAUDE_DIR)
                  if os.path.isdir(os.path.join(CLAUDE_DIR, name)))


def claude_list():
    return _claude_list_folders()


# --------------------------------------------------------------------------- #
# Codex backend  ($CODEX_HOME/sessions/**/rollout-*.jsonl[.zst])
# --------------------------------------------------------------------------- #

def _codex_files():
    """Every rollout under $CODEX_HOME/sessions, plain or zstd-compressed.

    Newer Codex versions save finished rollouts as `rollout-*.jsonl.zst`.
    If a rollout exists in both forms, the newer file wins so it is counted
    once.
    """
    codex_home = os.environ.get("CODEX_HOME", os.path.expanduser("~/.codex"))
    root = os.path.join(codex_home, "sessions", "**")
    found = {}
    for pattern in ("rollout-*.jsonl", "rollout-*.jsonl.zst"):
        for f in glob.glob(os.path.join(root, pattern), recursive=True):
            key = f[:-4] if f.endswith(".zst") else f
            prev = found.get(key)
            if prev is None or _mtime(f) > _mtime(prev):
                found[key] = f
    return sorted(found.values())


def _mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0


def _zstd_decompress(data):
    """Decompress zstd bytes with whatever is available.

    Python 3.14 ships `compression.zstd`; otherwise try the `zstandard`
    package, then the `zstd` command-line tool.
    """
    try:
        from compression import zstd
        return zstd.decompress(data)
    except ImportError:
        pass
    try:
        import zstandard
        return zstandard.ZstdDecompressor().decompressobj().decompress(data)
    except ImportError:
        pass
    import subprocess
    try:
        return subprocess.run(["zstd", "-dc"], input=data, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, check=True).stdout
    except (OSError, subprocess.CalledProcessError) as e:
        raise OSError("cannot decompress zstd file (needs Python 3.14+, "
                      "the zstandard package, or the zstd tool)") from e


_zstd_warned = False


def _open_log(path):
    """Open a JSONL log for text reading, decompressing `.zst` files."""
    global _zstd_warned
    if not path.endswith(".zst"):
        return open(path, encoding="utf-8")
    import io
    with open(path, "rb") as fh:
        raw = fh.read()
    try:
        data = _zstd_decompress(raw)
    except OSError as e:
        if not _zstd_warned:
            _zstd_warned = True
            print("clockwork: skipping .zst Codex logs: %s" % e, file=sys.stderr)
        raise
    return io.StringIO(data.decode("utf-8", errors="replace"))


_CODEX_TOKEN_KEYS = ("input_tokens", "cached_input_tokens",
                     "output_tokens", "reasoning_output_tokens")


def _codex_token_event(record, payload, running, model):
    """Normalize one Codex `token_count` record into a token event, or None.

    Codex reports both a per-turn `last_token_usage` and a cumulative
    `total_token_usage`, and the per-turn number cannot be trusted on its own:
    aborted and no-op turns re-emit a stale `last_token_usage` that the
    cumulative counter never absorbs, so summing it overstates usage (by up to
    20% in a single session). The turn's real cost is the rise in the
    cumulative counter, which is monotonic within a rollout and restarts at
    zero in forked/resumed sessions — so no cross-file double counting either.
    """
    info = payload.get("info") or {}
    total = info.get("total_token_usage") or {}
    delta = {}
    for k in _CODEX_TOKEN_KEYS:
        value = total.get(k) or 0
        delta[k] = max(0, value - running[k])
        running[k] = value
    if not any(delta.values()):
        return None
    dt = _parse_ts(record.get("timestamp") or payload.get("timestamp"))
    if dt is None:
        return None
    cached = delta["cached_input_tokens"]
    return {
        "ts": dt,
        "model": model,
        # Codex counts cache reads inside input_tokens; split them back out so
        # the number means the same thing it does on the Claude side.
        "input": max(0, delta["input_tokens"] - cached),
        "output": delta["output_tokens"],
        "cache_read": cached,
        "cache_write": 0,  # not reported by Codex
        "reasoning": delta["reasoning_output_tokens"],
    }


# Records that carry a tool's result back to the model. Counted as activity.
_CODEX_TOOL_OUTPUTS = ("function_call_output", "custom_tool_call_output")


def _codex_tool_call(record, payload):
    """Normalize one Codex `response_item` into a tool call, or None.

    Most calls carry a `name`, some under a `namespace`; built-in ones such as
    `web_search_call` carry neither and are named after their record type.
    """
    kind = payload.get("type") or ""
    if not kind.endswith("_call"):
        return None
    dt = _parse_ts(record.get("timestamp"))
    if dt is None:
        return None
    name = payload.get("name") or kind[:-len("_call")]
    namespace = payload.get("namespace")
    if namespace:
        # Match the mcp__server__tool form Claude uses for MCP tools.
        sep = "__" if namespace.startswith("mcp__") else "."
        name = namespace + sep + name
    return {"ts": dt, "name": name, "error": None}


_CODEX_SKILL_MESSAGE = re.compile(
    r"\s*<skill>\s*<name>([\w.:-]+)</name>\s*<path>[^<]+[/\\]SKILL\.md</path>")
_CODEX_READ = re.compile(r"\b(?:cat|head|sed|Get-Content)\s+([^;&|\n]+)")
_CODEX_SKILL_PATH = re.compile(r"[/\\]+([\w.-]+)[/\\]+SKILL\.md(?![\w.-])")
_CODEX_SKILL_HEADER = re.compile(
    r"""---[ \t]*\r?\n\s*name:[ \t]*["']?([\w.-]+)["']?[ \t]*\r?\n""")
_CODEX_READ_FAILED = re.compile(r'Process exited with code -?[1-9]|"exit_code":\s*-?[1-9]')


def _codex_texts(content):
    """Codex stores messages and results as strings or input_text blocks."""
    if isinstance(content, str):
        yield content
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                yield block["text"]


def _codex_skill_reads(payload):
    """Find candidate paths in shell calls, including commands inside exec."""
    if payload.get("name") == "exec":
        command = payload.get("input")
    elif payload.get("name") in ("exec_command", "shell_command", "shell"):
        args = payload.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                return set()
        if not isinstance(args, dict):
            return set()
        command = args.get("cmd") or args.get("command")
        if isinstance(command, list):
            command = " ".join(str(part) for part in command)
    else:
        return set()
    if not isinstance(command, str) or "SKILL.md" not in command:
        return set()
    return {name.lower() for read in _CODEX_READ.findall(command)
            for name in _CODEX_SKILL_PATH.findall(read)}


class _CodexSkills:
    """Match calls to results within a rollout and credit one use per turn."""

    def __init__(self):
        self.pending = {}
        self.uses = {}

    def add(self, turn, name, dt, typed):
        # A plugin may inject plugin:skill but read skills/skill/SKILL.md.
        name = name.rsplit(":", 1)[-1].lower()
        key = (turn, name)
        previous = self.uses.get(key)
        if name and (not previous or (typed and not previous["typed"])):
            self.uses[key] = {"ts": dt, "name": name, "typed": typed,
                              "provider": "codex"}

    def collect(self, record, payload, turn):
        kind = payload.get("type")
        uid = payload.get("call_id")
        if kind == "message" and payload.get("role") == "user":
            for text in _codex_texts(payload.get("content")):
                match = _CODEX_SKILL_MESSAGE.match(text)
                if not match or not text.rstrip().endswith("</skill>"):
                    continue
                dt = _parse_ts(record.get("timestamp") or payload.get("timestamp"))
                if dt:
                    self.add(turn, match[1], dt, True)
        elif not isinstance(uid, str) or not uid:
            return
        elif kind in ("function_call", "custom_tool_call"):
            names = _codex_skill_reads(payload)
            if names:
                self.pending[uid] = (turn, names)
        elif kind in _CODEX_TOOL_OUTPUTS and uid in self.pending:
            turn, names = self.pending.pop(uid)
            dt = _parse_ts(record.get("timestamp"))
            output = "\n".join(_codex_texts(payload.get("output")))
            if not dt or payload.get("is_error") or _CODEX_READ_FAILED.search(output):
                return
            # exec sometimes returns JSON-encoded stdout inside a text block.
            output = output.replace("\\n", "\n").replace('\\"', '"')
            for name in _CODEX_SKILL_HEADER.findall(output):
                if name.lower() in names:
                    self.add(turn, name, dt, False)


# Ids Codex generates as UUIDs are unique across rollouts, so they can be
# deduplicated across files. Older rollouts number turns per file instead
# (`rollout-1`, `rollout-2`), and those repeat in unrelated sessions.
_CODEX_GLOBAL_ID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-")


def _codex_first_sight(uid, seen, local):
    """True the first time an id is seen: across every rollout for a UUID,
    within this rollout (`local`) for a per-file id. A missing id is always
    new, since there is nothing to match it on."""
    if uid is None:
        return True
    store = seen if _CODEX_GLOBAL_ID.search(str(uid)) else local
    if uid in store:
        return False
    store.add(uid)
    return True


def _codex_collect_file_change(record, item, out, seen, local):
    """Add the files a completed `FileChange` item edited, with line counts.

    Newer Codex logs every applied patch, whether made directly or from
    inside `exec`, as an `item_completed` event with a `FileChange` item:
    `changes` maps each path to an `add` (with `content`), an `update` (with
    a `unified_diff`), or a `delete`. Older rollouts don't have these items,
    so their edits go uncounted.
    """
    if item.get("status") not in (None, "completed"):
        return
    if not _codex_first_sight(item.get("id"), seen, local):
        return
    dt = _parse_ts(record.get("timestamp"))
    changes = item.get("changes")
    if dt is None or not isinstance(changes, dict):
        return
    for path, change in changes.items():
        if not isinstance(change, dict):
            continue
        kind = change.get("type")
        if kind == "add":
            added, deleted = _count_lines(change.get("content")), 0
        elif kind == "delete":
            added, deleted = 0, _count_lines(change.get("content"))
        else:
            diff = change.get("unified_diff")
            lines = diff.splitlines() if isinstance(diff, str) else []
            added, deleted = _diff_counts(lines)
        out.append({"ts": dt, "path": change.get("move_path") or path,
                    "added": added, "deleted": deleted})


def _codex_is_subagent(meta):
    """True for a rollout a subagent wrote (`source: {"subagent": ...}`)."""
    source = meta.get("source")
    return isinstance(source, dict) and "subagent" in source


def _codex_latency(payload, dt):
    """One latency sample from a `task_complete` event, dated by when the
    turn started (`started_at`, else the end minus its duration), or None."""
    turn = payload.get("duration_ms")
    first = payload.get("time_to_first_token_ms")
    turn = turn / 1000 if isinstance(turn, (int, float)) and turn >= 0 else None
    first = first / 1000 if isinstance(first, (int, float)) and first >= 0 else None
    if turn is None and first is None:
        return None
    started = payload.get("started_at")
    if isinstance(started, (int, float)):
        start = datetime.fromtimestamp(started, timezone.utc)
    else:
        start = dt - timedelta(seconds=turn or 0)
    return {"ts": start, "turn": turn, "first": first}


def _codex_scan_file(path, tools=None, skills=None, extras=None, seen=None):
    """Return (cwd, [activity], [token events], [prompts]) for one rollout.

    Activity is the prompts plus every tool result (`function_call_output`,
    `custom_tool_call_output`), the same rule the Claude reader uses: a long
    tool run with no human input is still work, not idle time. Prompts stay a
    separate list, so tool results never count as something a person typed.

    Prompts come from the first of these sources that the file contains, so
    the same input is never counted twice:

      1. `event_msg -> user_message`, the canonical record in older rollouts
      2. `event_msg -> item_completed` with a `UserMessage` item, which
         replaced it in newer rollouts
      3. `response_item` user-role messages, as a last resort. These also
         carry injected context (environment, AGENTS.md), so they overcount.

    The model is not in `session_meta` (which only names the provider) — it
    rides on `turn_context`, so each turn is attributed to the most recent one.

    Collect tool calls and skill uses only when requested, and the extra
    reports named in `extras`:

      files    `FileChange` items (`_codex_collect_file_change`)
      context  the prompt size of each response (`last_token_usage`, cached
               input included) against `model_context_window`, and each
               `compacted` record, credited with the last size seen before it
      latency  `task_complete` events, which carry `duration_ms` and, in
               newer rollouts, `time_to_first_token_ms`
      agents   nothing: Codex subagents aren't read, see `summarize_agents`

    Context and latency describe the main thread, so a subagent's rollout
    adds nothing to either. Its edits still count.

    A forked or subagent rollout starts with a copy of its parent's turns,
    re-stamped with new timestamps. The copies keep the parent's turn ids, so
    a turn whose `task_started` id was already seen in another rollout is a
    copy, and nothing in it reaches an extra report. (`session_meta`'s
    `subagent_history_start_ordinal` is no help: it is usually one past the
    rollout's last record.) Edits and turns are also deduplicated on their
    own ids. `seen` holds these ids and a scan shares it between files.
    """
    extras = extras or {}
    files_out = extras.get("files")
    context_out = extras.get("context")
    latency_out = extras.get("latency")
    seen = {} if seen is None else seen
    seen_changes = seen.setdefault("changes", set())
    seen_turns = seen.setdefault("turns", set())
    seen_started = seen.setdefault("started", set())
    local_ids = set()
    local_started = set()
    meta = None
    copied = False  # inside a turn copied from the parent's rollout
    main_thread = True
    last_context = None
    cwd = None
    canonical = []
    items = []
    fallback = []
    tool_outputs = []
    events = []
    model = None
    first_model = None
    turn = None
    skill_log = _CodexSkills() if skills is not None else None
    running = {k: 0 for k in _CODEX_TOKEN_KEYS}
    try:
        with _open_log(path) as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                t = d.get("type")
                payload = d.get("payload") or {}
                if t == "session_meta" and meta is None:
                    meta = payload
                    main_thread = not _codex_is_subagent(meta)
                elif t == "event_msg" and payload.get("type") == "task_started":
                    copied = not _codex_first_sight(payload.get("turn_id"),
                                                    seen_started, local_started)
                own = not copied
                if skill_log is not None and t == "response_item":
                    # Older logs may have prompts but no turn context.
                    skill_log.collect(d, payload, turn or len(canonical) or len(items))
                if tools is not None and t == "response_item":
                    call = _codex_tool_call(d, payload)
                    if call:
                        tools.append(call)
                if t == "session_meta":
                    cwd = payload.get("cwd")
                elif t == "turn_context":
                    turn = payload.get("turn_id") or object()
                    model = payload.get("model") or model
                    if first_model is None:
                        first_model = model
                elif t == "event_msg" and payload.get("type") == "user_message":
                    dt = _parse_ts(d.get("timestamp") or payload.get("timestamp"))
                    if dt:
                        canonical.append(dt)
                elif (t == "event_msg"
                      and payload.get("type") == "item_completed"
                      and (payload.get("item") or {}).get("type") == "UserMessage"):
                    dt = _parse_ts(d.get("timestamp"))
                    if dt:
                        items.append(dt)
                elif t == "event_msg" and payload.get("type") == "token_count":
                    event = _codex_token_event(d, payload, running, model)
                    if event:
                        events.append(event)
                    # Only a fresh count (the cumulative total rose) carries
                    # this response's own last_token_usage.
                    if event and context_out is not None and own and main_thread:
                        info = payload.get("info") or {}
                        size = (info.get("last_token_usage") or {}).get("input_tokens")
                        if isinstance(size, int):
                            window = info.get("model_context_window")
                            context_out.append({
                                "ts": event["ts"], "kind": "response",
                                "tokens": size,
                                "window": window if isinstance(window, int) else None})
                            last_context = size
                elif t == "event_msg" and payload.get("type") == "item_completed":
                    item = payload.get("item") or {}
                    if (files_out is not None and own
                            and item.get("type") == "FileChange"):
                        _codex_collect_file_change(d, item, files_out,
                                                   seen_changes, local_ids)
                elif t == "event_msg" and payload.get("type") == "task_complete":
                    dt = _parse_ts(d.get("timestamp"))
                    if (latency_out is not None and dt is not None and own
                            and main_thread
                            and _codex_first_sight(payload.get("turn_id"),
                                                   seen_turns, local_ids)):
                        sample = _codex_latency(payload, dt)
                        if sample:
                            latency_out.append(sample)
                elif (t == "compacted" and context_out is not None and own
                      and main_thread):
                    dt = _parse_ts(d.get("timestamp"))
                    if dt:
                        context_out.append({"ts": dt, "kind": "compaction",
                                            "trigger": None,
                                            "pre_tokens": last_context})
                elif (t == "response_item"
                      and payload.get("type") == "message"
                      and payload.get("role") == "user"):
                    dt = _parse_ts(d.get("timestamp") or payload.get("timestamp"))
                    if dt:
                        fallback.append(dt)
                elif (t == "response_item"
                      and payload.get("type") in _CODEX_TOOL_OUTPUTS):
                    dt = _parse_ts(d.get("timestamp"))
                    if dt:
                        tool_outputs.append(dt)
    except OSError:
        return None, [], [], []
    # A few turns are logged before the first `turn_context`; credit them to
    # the model the session went on to use rather than losing them to unknown.
    if first_model:
        for event in events:
            if event["model"] is None:
                event["model"] = first_model
    if skill_log is not None:
        skills.extend(skill_log.uses.values())
    prompts = sorted(canonical or items or fallback)
    return cwd, sorted(prompts + tool_outputs), events, prompts


def codex_scan_single(project_path, tools=None, skills=None, extras=None):
    abs_path = os.path.abspath(os.path.expanduser(project_path))
    matched = 0
    timestamps = []
    events = []
    human = []
    seen = {}  # edits and turns, deduplicated across rollouts
    for f in _codex_files():
        calls = None if tools is None else []
        uses = None if skills is None else []
        found = _new_found(extras)
        cwd, file_ts, file_events, file_human = _codex_scan_file(f, calls, uses,
                                                                 found, seen)
        if cwd == abs_path:
            matched += 1
            timestamps.extend(file_ts)
            events.extend(file_events)
            human.extend(file_human)
            if calls:
                tools.extend(calls)
            if uses:
                skills.extend(uses)
            for name, records in (found or {}).items():
                extras[name].extend(records)
    if not matched:
        return None, 0, [], [], []
    return abs_path, matched, sorted(timestamps), events, sorted(human)


def codex_single(project_path):
    label, count, ts, _, human = codex_scan_single(project_path)
    return label, count, ts, human


def codex_scan(tools=None, skills=None, extras=None):
    ts_groups = defaultdict(list)
    event_groups = defaultdict(list)
    human_groups = defaultdict(list)
    seen = {}  # edits and turns, deduplicated across rollouts
    for f in _codex_files():
        calls = None if tools is None else []
        uses = None if skills is None else []
        found = _new_found(extras)
        cwd, file_ts, file_events, file_human = _codex_scan_file(f, calls, uses,
                                                                 found, seen)
        if cwd and file_ts:
            ts_groups[cwd].extend(file_ts)
            event_groups[cwd].extend(file_events)
            human_groups[cwd].extend(file_human)
            if calls:
                tools[cwd].extend(calls)
            if uses:
                skills[cwd].extend(uses)
            _keep_found(extras, cwd, found)
    return [(cwd, sorted(ts), event_groups[cwd], sorted(human_groups[cwd]))
            for cwd, ts in ts_groups.items()]


def codex_all():
    return [(label, ts, human) for label, ts, _, human in codex_scan()]


def _codex_cwd_only(path):
    """Return just the session's cwd, reading only until the meta record.

    `list` doesn't need prompt timestamps, so avoid parsing the whole file:
    the `session_meta` record carrying `cwd` is at the top of the rollout.
    """
    try:
        with _open_log(path) as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if d.get("type") == "session_meta":
                    return (d.get("payload") or {}).get("cwd")
    except OSError:
        return None
    return None


def codex_list():
    cwds = set()
    for f in _codex_files():
        cwd = _codex_cwd_only(f)
        if cwd:
            cwds.add(cwd)
    return sorted(cwds)


# --------------------------------------------------------------------------- #
# Combined backend  (claude + codex merged per project)
# --------------------------------------------------------------------------- #

def _merge_projects(*project_lists):
    """Merge [(label, timestamps, human)] lists, combining same-label projects."""
    ts_groups = defaultdict(list)
    human_groups = defaultdict(list)
    for projects in project_lists:
        for label, ts, human in projects:
            ts_groups[label].extend(ts)
            human_groups[label].extend(human)
    return [(label, sorted(ts), sorted(human_groups[label]))
            for label, ts in ts_groups.items()]


def _merge_scans(*scans):
    """Merge [(label, timestamps, events, human)] lists, combining same-label
    projects."""
    ts_groups = defaultdict(list)
    event_groups = defaultdict(list)
    human_groups = defaultdict(list)
    for scan in scans:
        for label, ts, events, human in scan:
            ts_groups[label].extend(ts)
            event_groups[label].extend(events)
            human_groups[label].extend(human)
    return [(label, sorted(ts), event_groups[label], sorted(human_groups[label]))
            for label, ts in ts_groups.items()]


def both_scan_single(project_path, tools=None, skills=None, extras=None):
    _, c_count, c_ts, c_events, c_human = claude_scan_single(
        project_path, tools, skills, extras)
    _, x_count, x_ts, x_events, x_human = codex_scan_single(
        project_path, tools, skills, extras)
    count = c_count + x_count
    if count == 0:
        return None, 0, [], [], []
    return (project_path, count, sorted(c_ts + x_ts), c_events + x_events,
            sorted(c_human + x_human))


def both_single(project_path):
    label, count, ts, _, human = both_scan_single(project_path)
    return label, count, ts, human


def both_scan(tools=None, skills=None, extras=None):
    return _merge_scans(claude_scan(tools, skills, extras),
                        codex_scan(tools, skills, extras))


def both_all():
    return _merge_projects(claude_all(), codex_all())


def both_list():
    labels = {
        _claude_folder_cwd(f, glob.glob(os.path.join(CLAUDE_DIR, f, "*.jsonl")))
        for f in _claude_list_folders()
    }
    labels.update(codex_list())
    return sorted(labels)


# --------------------------------------------------------------------------- #
# Provider dispatch
# --------------------------------------------------------------------------- #

# Every backend returns two timestamp lists per project: activity (every
# user-role record, which drives sessions and active time) and human (the
# messages a person sent, which is what the `human_prompts` count reports).
#
#   single(path)      → (label, files, activity, human)
#   scan_single(path) → (label, files, activity, events, human)
#   all()             → [(label, activity, human)]
#   scan()            → [(label, activity, events, human)]
#
# `scan`/`scan_single` are the token-aware backends: same work as `all`/`single`
# plus the usage records picked up in the same pass. `all`/`single` remain the
# timing-only views, and are what the plain commands read.
#
# Both also take optional `tools` and `skills` collectors: a list for
# `scan_single`, a defaultdict(list) keyed by project label for `scan`. And an
# optional `extras` dict from report name (`EXTRAS`) to the same kind of
# collector.
PROVIDERS = {
    "claude": {
        "single": claude_single,
        "scan_single": claude_scan_single,
        "all": claude_all,
        "scan": claude_scan,
        "list": claude_list,
        "location": "~/.claude/projects/",
    },
    "codex": {
        "single": codex_single,
        "scan_single": codex_scan_single,
        "all": codex_all,
        "scan": codex_scan,
        "list": codex_list,
        "location": "$CODEX_HOME/sessions/",
    },
    "both": {
        "single": both_single,
        "scan_single": both_scan_single,
        "all": both_all,
        "scan": both_scan,
        "list": both_list,
        "location": "claude + codex",
    },
}


def _provider_label(provider):
    """Human display name for headers ('both' reads better spelled out)."""
    return "CLAUDE + CODEX" if provider == "both" else provider.upper()


def _provider_names(provider):
    """Expand a report's provider into the individual backends it covers."""
    return ["claude", "codex"] if provider == "both" else [provider]


# --------------------------------------------------------------------------- #
# Output modes
# --------------------------------------------------------------------------- #

MODEL_TABLE_WIDTH = 80
TOOL_TABLE_WIDTH = 74
SKILL_TABLE_WIDTH = 80


def _day_keys(daily, token_days, tool_days=(), skill_days=(), extra_days=None):
    """Every day either bucket knows about, in order.

    A response can complete after midnight, past the last prompt that defines
    the session's end — so a day can carry tokens without carrying active
    minutes. The same goes for tools and skills. Taking the union keeps the per-day
    rows summing to the totals.
    """
    days = set(daily) | set(token_days) | set(tool_days) | set(skill_days)
    for buckets in (extra_days or {}).values():
        days |= set(buckets)
    return sorted(days)


def _load_projects(provider, show_tokens, tools=None, skills=None, extras=None):
    """[(label, activity, events, human)] for every project of a provider.

    Reads the token-aware backend only when tokens were asked for; the plain
    backend is the same scan without usage, so `events` is empty. When `tools`
    or `skills` (a defaultdict(list)) is given, it is filled per label, and
    so is each collector in `extras`.
    """
    if tools is not None or skills is not None or extras:
        return PROVIDERS[provider]["scan"](tools, skills, extras)
    if show_tokens:
        return PROVIDERS[provider]["scan"]()
    return [(label, ts, [], human)
            for label, ts, human in PROVIDERS[provider]["all"]()]


def _per_day(timestamps):
    """Count timestamps per calendar day."""
    counts = defaultdict(int)
    for ts in timestamps:
        counts[ts.date()] += 1
    return counts


def _human_per_session(sessions, human):
    """Human prompts inside each (start, end, count) session, in order.

    Every human prompt is also an activity timestamp, so each one falls inside
    exactly one session's [start, end].
    """
    return [bisect.bisect_right(human, end) - bisect.bisect_left(human, start)
            for start, end, _ in sessions]


def _day_entry(day, daily, prompts_per_day, human_per_day, token_days,
               show_tokens, tool_days=None, skill_days=None, extra_days=None):
    """One JSON day bucket, with tokens, tools and skills when collected.

    `prompts` keeps its original meaning (every user-role record, tool results
    included) so existing consumers are unaffected; `human_prompts` is the
    count of messages a person sent.
    """
    entry = {"date": str(day),
             "minutes": round(daily[day], 2),
             "prompts": prompts_per_day[day],
             "human_prompts": human_per_day[day]}
    if show_tokens:
        entry["tokens"] = token_days.get(day) or summarize_tokens([])
    if tool_days is not None:
        entry["tools"] = tool_days.get(day) or summarize_tools([])
    if skill_days is not None:
        entry["skills"] = skill_days.get(day) or summarize_skills([])
    for name, buckets in (extra_days or {}).items():
        entry[name] = buckets.get(day, buckets.empty)
    return entry


def _print_token_lines(summary):
    """The three-line token block used under a run's summary header."""
    print(f"  Tokens  : {fmt_tokens(summary['total'])} across "
          f"{summary['responses']:,} responses")
    print(f"  In/Out  : {fmt_tokens(summary['input'])} in · "
          f"{fmt_tokens(summary['output'])} out")
    print(f"  Cache   : {fmt_tokens(summary['cache_read'])} read · "
          f"{fmt_tokens(summary['cache_write'])} write")
    if summary["reasoning"]:
        print(f"  Thinking: {fmt_tokens(summary['reasoning'])} "
              f"(Codex only; already counted inside output)")


def _print_model_table(summary):
    """Per-model token breakdown, biggest consumer first."""
    if not summary["by_model"]:
        return
    print(f"\n  {'MODEL':<20} {'RESP':>7} {'INPUT':>9} {'OUTPUT':>9} "
          f"{'CACHE R':>9} {'CACHE W':>9} {'TOTAL':>9}")
    print("-" * MODEL_TABLE_WIDTH)
    for m in summary["by_model"]:
        name = m["model"]
        if len(name) > 19:
            name = "…" + name[-18:]
        print(f"  {name:<20} {m['responses']:>7,} {fmt_tokens(m['input']):>9} "
              f"{fmt_tokens(m['output']):>9} {fmt_tokens(m['cache_read']):>9} "
              f"{fmt_tokens(m['cache_write']):>9} {fmt_tokens(m['total']):>9}")
    print("-" * MODEL_TABLE_WIDTH)
    print(f"  {'TOTAL':<20} {summary['responses']:>7,} "
          f"{fmt_tokens(summary['input']):>9} {fmt_tokens(summary['output']):>9} "
          f"{fmt_tokens(summary['cache_read']):>9} "
          f"{fmt_tokens(summary['cache_write']):>9} "
          f"{fmt_tokens(summary['total']):>9}")


def _fmt_errors(errors):
    return "-" if errors is None else f"{errors:,}"


def _fmt_tool_line(summary):
    """Tool-call total for a run's summary header."""
    line = f"{summary['calls']:,} calls"
    if summary["errors"] is not None:
        noun = "error" if summary["errors"] == 1 else "errors"
        line += f" · {summary['errors']:,} {noun}"
        if any(t["errors"] is None for t in summary["by_tool"]):
            line += " (Claude only)"
    if summary.get("retries"):
        noun = "retry" if summary["retries"] == 1 else "retries"
        line += f" · {summary['retries']:,} {noun}"
    return line


def _print_tool_table(summary):
    """Per-tool call counts, most used first."""
    if not summary["by_tool"]:
        return
    print(f"\n  {'TOOL':<44} {'CALLS':>9} {'ERRORS':>9} {'SHARE':>7}")
    print("-" * TOOL_TABLE_WIDTH)
    for t in summary["by_tool"]:
        name = t["tool"]
        if len(name) > 43:
            name = "…" + name[-42:]
        print(f"  {name:<44} {t['calls']:>9,} {_fmt_errors(t['errors']):>9} "
              f"{t['calls'] / summary['calls']:>7.1%}")
    print("-" * TOOL_TABLE_WIDTH)
    print(f"  {'TOTAL':<44} {summary['calls']:>9,} "
          f"{_fmt_errors(summary['errors']):>9}")


def _fmt_skill_line(provider, summary):
    """Skill total for a run's summary header."""
    noun = "use" if summary["uses"] == 1 else "uses"
    note = " (~ automatic Codex uses are estimated)" if provider != "claude" else ""
    return (f"{summary['uses']:,} {noun} of "
            f"{len(summary['by_skill'])} skill(s){note}")


def _print_skill_table(provider, summary):
    """Per-skill use counts, most used first."""
    if not summary["by_skill"]:
        return
    providers = _provider_names(provider)
    width = SKILL_TABLE_WIDTH + 8 * (len(providers) - 1)
    # "~" marks estimates: automatic Codex uses are inferred, not logged.
    labels = [p.upper() + ("~" if p == "codex" else "") for p in providers]
    columns = "".join(f" {label:>7}" for label in labels)
    print(f"\n  {'SKILL':<32} {'USES':>5}{columns} {'YOU':>5}  "
          f"{'FIRST':<10}  {'LAST':<10}")
    print("-" * width)
    keys = ["by_" + p for p in providers]
    for k in summary["by_skill"]:
        name = k["skill"]
        if len(name) > 31:
            name = "…" + name[-30:]
        counts = "".join(f" {k[key]:>7,}" for key in keys)
        print(f"  {name:<32} {k['uses']:>5,}{counts} "
              f"{k['by_user']:>5,}  {k['first'][:10]}  {k['last'][:10]}")
    print("-" * width)
    totals = {key: sum(k[key] for k in summary["by_skill"])
              for key in keys + ["by_user"]}
    counts = "".join(f" {totals[key]:>7,}" for key in keys)
    print(f"  {'TOTAL':<32} {summary['uses']:>5,}{counts} {totals['by_user']:>5,}")


def analyze_single(provider, project_path, idle_threshold, since, until, as_json,
                   show_tokens=False, show_tools=False, show_skills=False,
                   extras=()):
    calls = []
    uses = []
    found = {name: [] for name in extras}
    if show_tools or show_skills or extras:
        label, count, timestamps, events, human = \
            PROVIDERS[provider]["scan_single"](project_path, calls if show_tools else None,
                                               uses if show_skills else None,
                                               found or None)
        events = _filter_events(events, since, until)
        calls = _filter_events(calls, since, until)
        uses = _filter_events(uses, since, until)
        found = {name: _filter_events(records, since, until)
                 for name, records in found.items()}
    elif show_tokens:
        label, count, timestamps, events, human = \
            PROVIDERS[provider]["scan_single"](project_path)
        events = _filter_events(events, since, until)
    else:
        label, count, timestamps, human = PROVIDERS[provider]["single"](project_path)
        events = []
    timestamps = _filter_timestamps(timestamps, since, until)
    human = _filter_timestamps(human, since, until)

    if count == 0:
        if as_json:
            _print_json({
                "provider": provider, "project": project_path,
                "error": "no sessions found", "prompts": 0,
                "human_prompts": 0, "days": [],
            })
            sys.exit(1)
        print(f"❌ No {provider} sessions found for: {project_path}")
        projects = PROVIDERS[provider]["list"]()
        if projects:
            print(f"\n📁 Available {provider} projects ({PROVIDERS[provider]['location']}):")
            for p in projects:
                print(f"   {p}")
        sys.exit(1)

    if not timestamps:
        if as_json:
            _print_json({
                "provider": provider, "project": project_path, "label": label,
                "session_files": count, "since": _iso(since), "until": _iso(until),
                "prompts": 0, "human_prompts": 0, "days": [],
            })
            sys.exit(0)
        print("No user prompts found in the selected range.")
        sys.exit(0)

    daily, sessions = compute_active_hours(timestamps, idle_threshold)

    total_minutes = sum(daily.values())
    first_ts = timestamps[0]
    last_ts = timestamps[-1]
    span_days = (last_ts.date() - first_ts.date()).days + 1

    prompts_per_day = _per_day(timestamps)
    human_per_day = _per_day(human)

    token_summary = summarize_tokens(events) if show_tokens else None
    token_days = tokens_by_day(events) if show_tokens else {}
    tool_summary = summarize_tools(calls) if show_tools else None
    tool_days = tools_by_day(calls) if show_tools else None
    skill_summary = summarize_skills(uses, provider=provider) if show_skills else None
    skill_days = skills_by_day(uses, provider=provider) if show_skills else None
    extra_ctx = {"provider": provider, "by_file": True,
                 "root": os.path.abspath(os.path.expanduser(project_path))}
    extra_summary = _summarize_extras(found, extra_ctx)
    extra_days = {name: extra_by_day(name, records, extra_ctx)
                  for name, records in found.items()}

    if as_json:
        payload = {
            "provider": provider,
            "project": project_path,
            "label": label,
            "session_files": count,
            "idle_threshold_min": idle_threshold,
            "since": _iso(since),
            "until": _iso(until),
            "first": _iso(first_ts),
            "last": _iso(last_ts),
            "span_days": span_days,
            "prompts": len(timestamps),
            "human_prompts": len(human),
            "sessions": len(sessions),
            "active_days": len(daily),
            "total_minutes": round(total_minutes, 2),
            "days": [
                _day_entry(day, daily, prompts_per_day, human_per_day,
                           token_days, show_tokens, tool_days, skill_days,
                           extra_days)
                for day in _day_keys(daily, token_days, tool_days or (),
                                     skill_days or (), extra_days)
            ],
        }
        if show_tokens:
            payload["tokens"] = token_summary
        if show_tools:
            payload["tools"] = tool_summary
        if show_skills:
            payload["skills"] = skill_summary
        payload.update(extra_summary)
        _print_json(payload)
        return

    print(f"✅ Found {count} session file(s) for: {label}\n")

    print("=" * 52)
    print(f"  CLOCKWORK — {_provider_label(provider)} SESSION ANALYSIS")
    print("=" * 52)
    print(f"  Project : {project_path}")
    print(f"  First   : {first_ts.strftime('%Y-%m-%d %H:%M')}")
    print(f"  Last    : {last_ts.strftime('%Y-%m-%d %H:%M')}")
    print(f"  Span    : {span_days} calendar days")
    print(f"  Prompts : {len(human)} total")
    print(f"  Sessions: {len(sessions)} (idle threshold: {idle_threshold} min)")
    print(f"  Active  : {len(daily)} days")
    print(f"  Total   : {fmt_duration(total_minutes)}")
    if show_tokens:
        _print_token_lines(token_summary)
    if show_tools:
        print(f"  Tools   : {_fmt_tool_line(tool_summary)}")
    if show_skills:
        print(f"  Skills  : {_fmt_skill_line(provider, skill_summary)}")
    _print_extra_lines(extra_summary, provider)
    print("=" * 52)

    token_col = f" {'TOKENS':>9}" if show_tokens else ""
    print(f"\n{'DATE':<14} {'ACTIVE TIME':<14} {'PROMPTS':<10}{token_col} BAR")
    print("-" * (52 + len(token_col)))

    max_mins = max(daily.values())
    for day in _day_keys(daily, token_days):
        mins = daily[day]
        bar_len = int((mins / max_mins) * 20) if max_mins else 0
        bar = "█" * bar_len
        cell = (f" {fmt_tokens(token_days.get(day, {}).get('total', 0)):>9}"
                if show_tokens else "")
        print(f"  {str(day):<12} {fmt_duration(mins):<14} "
              f"{human_per_day[day]:<10}{cell} {bar}")

    print("-" * (52 + len(token_col)))
    total_cell = f" {fmt_tokens(token_summary['total']):>9}" if show_tokens else ""
    # rstrip so the plain (no --tokens) row keeps its original width.
    print(f"  {'TOTAL':<12} {fmt_duration(total_minutes):<14} "
          f"{len(human):<10}{total_cell}".rstrip())
    if show_tokens:
        _print_model_table(token_summary)
    if show_tools:
        _print_tool_table(tool_summary)
    if show_skills:
        _print_skill_table(provider, skill_summary)
    _print_extra_tables(extra_summary, provider)
    print()


def analyze_all(provider, idle_threshold, since, until, as_json,
                show_tokens=False, show_tools=False, show_skills=False,
                extras=()):
    tools = defaultdict(list) if show_tools else None
    skills = defaultdict(list) if show_skills else None
    collected = {name: defaultdict(list) for name in extras}
    projects = _load_projects(provider, show_tokens, tools, skills, collected)
    extra_ctx = {"provider": provider}
    all_found = {name: [] for name in extras}

    rows = []
    all_events = []
    all_calls = []
    all_uses = []
    grand_minutes = 0.0
    grand_prompts = 0
    grand_human = 0
    grand_sessions = 0

    for label, timestamps, events, human in projects:
        timestamps = _filter_timestamps(timestamps, since, until)
        if not timestamps:
            continue
        human = _filter_timestamps(human, since, until)
        events = _filter_events(events, since, until)
        calls = _filter_events(tools[label], since, until) if show_tools else []
        uses = _filter_events(skills[label], since, until) if show_skills else []
        found = {name: _filter_events(collected[name][label], since, until)
                 for name in extras}
        daily, sessions = compute_active_hours(timestamps, idle_threshold)
        total_minutes = sum(daily.values())
        rows.append({
            "label": label,
            "minutes": total_minutes,
            "prompts": len(timestamps),
            "human_prompts": len(human),
            "sessions": len(sessions),
            "tokens": summarize_tokens(events) if show_tokens else None,
            "tools": summarize_tools(calls) if show_tools else None,
            "skills": summarize_skills(uses, provider=provider) if show_skills else None,
            "extras": _summarize_extras(found, extra_ctx),
        })
        all_events.extend(events)
        all_calls.extend(calls)
        all_uses.extend(uses)
        for name, records in found.items():
            all_found[name].extend(records)
        grand_minutes += total_minutes
        grand_prompts += len(timestamps)
        grand_human += len(human)
        grand_sessions += len(sessions)

    if not rows:
        if as_json:
            _print_json({
                "provider": provider, "since": _iso(since), "until": _iso(until),
                "projects": [],
                "totals": {"projects": 0, "minutes": 0, "prompts": 0,
                           "human_prompts": 0, "sessions": 0},
            })
            sys.exit(1)
        print(f"❌ No {provider} projects with activity found ({PROVIDERS[provider]['location']})")
        sys.exit(1)

    rows.sort(key=lambda r: r["minutes"], reverse=True)
    grand_tokens = summarize_tokens(all_events) if show_tokens else None
    grand_tools = summarize_tools(all_calls) if show_tools else None
    grand_skills = summarize_skills(all_uses, provider=provider) if show_skills else None
    grand_extras = _summarize_extras(all_found, extra_ctx)

    if as_json:
        projects_json = []
        for r in rows:
            entry = {"project": r["label"],
                     "minutes": round(r["minutes"], 2),
                     "prompts": r["prompts"],
                     "human_prompts": r["human_prompts"],
                     "sessions": r["sessions"]}
            if show_tokens:
                entry["tokens"] = r["tokens"]
            if show_tools:
                entry["tools"] = r["tools"]
            if show_skills:
                entry["skills"] = r["skills"]
            entry.update(r["extras"])
            projects_json.append(entry)
        totals = {
            "projects": len(rows),
            "minutes": round(grand_minutes, 2),
            "prompts": grand_prompts,
            "human_prompts": grand_human,
            "sessions": grand_sessions,
        }
        if show_tokens:
            totals["tokens"] = grand_tokens
        if show_tools:
            totals["tools"] = grand_tools
        if show_skills:
            totals["skills"] = grand_skills
        totals.update(grand_extras)
        _print_json({
            "provider": provider,
            "idle_threshold_min": idle_threshold,
            "since": _iso(since),
            "until": _iso(until),
            "projects": projects_json,
            "totals": totals,
        })
        return

    max_mins = max(r["minutes"] for r in rows)
    width = 88 if show_tokens else 78

    print("=" * width)
    print(f"  CLOCKWORK — ALL {_provider_label(provider)} PROJECTS  (idle threshold: {idle_threshold} min)")
    print("=" * width)
    print(f"  Projects: {len(rows)} with activity")
    print(f"  Prompts : {grand_human} total")
    print(f"  Sessions: {grand_sessions} total")
    print(f"  Total   : {fmt_duration(grand_minutes)}")
    if show_tokens:
        _print_token_lines(grand_tokens)
    if show_tools:
        print(f"  Tools   : {_fmt_tool_line(grand_tools)}")
    if show_skills:
        print(f"  Skills  : {_fmt_skill_line(provider, grand_skills)}")
    _print_extra_lines(grand_extras, provider)
    print("=" * width)
    print()

    if show_tokens:
        # Token columns replace the bar — the numbers carry the comparison.
        print(f"  {'PROJECT':<30} {'TIME':>9} {'PROMPTS':>8} {'IN':>8} "
              f"{'OUT':>8} {'CACHE':>9} {'TOTAL':>9}")
    else:
        print(f"  {'PROJECT':<40} {'TIME':>9} {'PROMPTS':>8} {'SESS':>5}  BAR")
    print("-" * width)

    for r in rows:
        name = r["label"]
        if show_tokens:
            if len(name) > 29:
                name = "…" + name[-28:]
            t = r["tokens"]
            print(f"  {name:<30} {fmt_duration(r['minutes']):>9} {r['human_prompts']:>8} "
                  f"{fmt_tokens(t['input']):>8} {fmt_tokens(t['output']):>8} "
                  f"{fmt_tokens(t['cache_read'] + t['cache_write']):>9} "
                  f"{fmt_tokens(t['total']):>9}")
        else:
            if len(name) > 39:
                name = "…" + name[-38:]
            bar_len = int((r["minutes"] / max_mins) * 12) if max_mins else 0
            bar = "█" * bar_len
            print(f"  {name:<40} {fmt_duration(r['minutes']):>9} {r['human_prompts']:>8} {r['sessions']:>5}  {bar}")

    print("-" * width)
    if show_tokens:
        print(f"  {'TOTAL':<30} {fmt_duration(grand_minutes):>9} {grand_human:>8} "
              f"{fmt_tokens(grand_tokens['input']):>8} "
              f"{fmt_tokens(grand_tokens['output']):>8} "
              f"{fmt_tokens(grand_tokens['cache_read'] + grand_tokens['cache_write']):>9} "
              f"{fmt_tokens(grand_tokens['total']):>9}")
        _print_model_table(grand_tokens)
    else:
        print(f"  {'TOTAL':<40} {fmt_duration(grand_minutes):>9} {grand_human:>8} {grand_sessions:>5}")
    if show_tools:
        _print_tool_table(grand_tools)
    if show_skills:
        _print_skill_table(provider, grand_skills)
    _print_extra_tables(grand_extras, provider)
    print()


def _period_window(period):
    """Return (since, until, title) for a named period, in local time.

    `today` spans local midnight to now; `week` is a rolling 7-day window
    ending today. Boundaries are local-time-aware so "today" means the user's
    calendar day, not UTC's.
    """
    now = datetime.now().astimezone()
    start_today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "today":
        return start_today, now, "TODAY"
    return start_today - timedelta(days=6), now, "THIS WEEK (last 7 days)"


def analyze_summary(provider, period, idle_threshold, as_json, show_tokens=False,
                    show_tools=False, show_skills=False, extras=()):
    since, until, title = _period_window(period)
    tools = defaultdict(list) if show_tools else None
    skills = defaultdict(list) if show_skills else None
    collected = {name: defaultdict(list) for name in extras}
    projects = _load_projects(provider, show_tokens, tools, skills, collected)
    extra_ctx = {"provider": provider}
    all_found = {name: [] for name in extras}

    rows = []
    all_events = []
    all_calls = []
    all_uses = []
    combined_daily = defaultdict(float)
    prompts_per_day = defaultdict(int)
    human_per_day = defaultdict(int)
    grand_minutes = 0.0
    grand_prompts = 0
    grand_human = 0
    grand_sessions = 0

    for label, timestamps, events, human in projects:
        timestamps = _filter_timestamps(timestamps, since, until)
        if not timestamps:
            continue
        human = _filter_timestamps(human, since, until)
        events = _filter_events(events, since, until)
        calls = _filter_events(tools[label], since, until) if show_tools else []
        uses = _filter_events(skills[label], since, until) if show_skills else []
        found = {name: _filter_events(collected[name][label], since, until)
                 for name in extras}
        daily, sessions = compute_active_hours(timestamps, idle_threshold)
        rows.append({
            "label": label,
            "minutes": sum(daily.values()),
            "prompts": len(timestamps),
            "human_prompts": len(human),
            "sessions": len(sessions),
            "tokens": summarize_tokens(events) if show_tokens else None,
            "tools": summarize_tools(calls) if show_tools else None,
            "skills": summarize_skills(uses, provider=provider) if show_skills else None,
            "extras": _summarize_extras(found, extra_ctx),
        })
        all_events.extend(events)
        all_calls.extend(calls)
        all_uses.extend(uses)
        for name, records in found.items():
            all_found[name].extend(records)
        for day, mins in daily.items():
            combined_daily[day] += mins
        for ts in timestamps:
            prompts_per_day[ts.date()] += 1
        for ts in human:
            human_per_day[ts.date()] += 1
        grand_minutes += sum(daily.values())
        grand_prompts += len(timestamps)
        grand_human += len(human)
        grand_sessions += len(sessions)

    rows.sort(key=lambda r: r["minutes"], reverse=True)
    grand_tokens = summarize_tokens(all_events) if show_tokens else None
    grand_tools = summarize_tools(all_calls) if show_tools else None
    grand_skills = summarize_skills(all_uses, provider=provider) if show_skills else None
    grand_extras = _summarize_extras(all_found, extra_ctx)
    token_days = tokens_by_day(all_events) if show_tokens else {}
    tool_days = tools_by_day(all_calls) if show_tools else None
    skill_days = skills_by_day(all_uses, provider=provider) if show_skills else None
    extra_days = {name: extra_by_day(name, records, extra_ctx)
                  for name, records in all_found.items()}

    if as_json:
        projects_json = []
        for r in rows:
            entry = {"project": r["label"],
                     "minutes": round(r["minutes"], 2),
                     "prompts": r["prompts"],
                     "human_prompts": r["human_prompts"],
                     "sessions": r["sessions"]}
            if show_tokens:
                entry["tokens"] = r["tokens"]
            if show_tools:
                entry["tools"] = r["tools"]
            if show_skills:
                entry["skills"] = r["skills"]
            entry.update(r["extras"])
            projects_json.append(entry)
        totals = {
            "projects": len(rows),
            "minutes": round(grand_minutes, 2),
            "prompts": grand_prompts,
            "human_prompts": grand_human,
            "sessions": grand_sessions,
        }
        if show_tokens:
            totals["tokens"] = grand_tokens
        if show_tools:
            totals["tools"] = grand_tools
        if show_skills:
            totals["skills"] = grand_skills
        totals.update(grand_extras)
        _print_json({
            "provider": provider,
            "period": period,
            "idle_threshold_min": idle_threshold,
            "since": _iso(since),
            "until": _iso(until),
            "projects": projects_json,
            "days": [
                _day_entry(day, combined_daily, prompts_per_day, human_per_day,
                           token_days, show_tokens, tool_days, skill_days,
                           extra_days)
                for day in _day_keys(combined_daily, token_days, tool_days or (),
                                     skill_days or (), extra_days)
            ],
            "totals": totals,
        })
        return

    width = 60
    print("=" * width)
    print(f"  CLOCKWORK — {_provider_label(provider)} · {title}")
    print("=" * width)
    if not rows:
        print("  No activity yet. Time to write a prompt.")
        print("=" * width)
        print()
        return
    print(f"  Active   : {fmt_duration(grand_minutes)} across {len(rows)} project(s)")
    print(f"  Prompts  : {grand_human}    Sessions: {grand_sessions}")
    if show_tokens:
        print(f"  Tokens   : {fmt_tokens(grand_tokens['total'])} across "
              f"{grand_tokens['responses']:,} responses")
        print(f"  In/Out   : {fmt_tokens(grand_tokens['input'])} in · "
              f"{fmt_tokens(grand_tokens['output'])} out · "
              f"{fmt_tokens(grand_tokens['cache_read'] + grand_tokens['cache_write'])} cache")
    if show_tools:
        print(f"  Tools    : {_fmt_tool_line(grand_tools)}")
    if show_skills:
        print(f"  Skills   : {_fmt_skill_line(provider, grand_skills)}")
    _print_extra_lines(grand_extras, provider, width=9)
    print("=" * width)
    print()

    if show_tokens:
        print(f"  {'PROJECT':<30} {'TIME':>9} {'PROMPTS':>7} {'TOKENS':>9}")
    else:
        print(f"  {'PROJECT':<34} {'TIME':>9} {'PROMPTS':>7}  BAR")
    print("-" * width)
    max_mins = max(r["minutes"] for r in rows)
    for r in rows:
        name = r["label"]
        if show_tokens:
            if len(name) > 29:
                name = "…" + name[-28:]
            print(f"  {name:<30} {fmt_duration(r['minutes']):>9} "
                  f"{r['human_prompts']:>7} {fmt_tokens(r['tokens']['total']):>9}")
        else:
            if len(name) > 33:
                name = "…" + name[-32:]
            bar = "█" * (int((r["minutes"] / max_mins) * 10) if max_mins else 0)
            print(f"  {name:<34} {fmt_duration(r['minutes']):>9} {r['human_prompts']:>7}  {bar}")
    print("-" * width)
    if show_tokens:
        print(f"  {'TOTAL':<30} {fmt_duration(grand_minutes):>9} "
              f"{grand_human:>7} {fmt_tokens(grand_tokens['total']):>9}")
    else:
        print(f"  {'TOTAL':<34} {fmt_duration(grand_minutes):>9} {grand_human:>7}")

    if period == "week":
        print()
        token_col = f" {'TOKENS':>9}" if show_tokens else ""
        print(f"  {'DAY':<12} {'TIME':>9} {'PROMPTS':>7}{token_col}  BAR")
        print("-" * width)
        max_day = max(combined_daily.values())
        for day in _day_keys(combined_daily, token_days):
            mins = combined_daily[day]
            bar = "█" * (int((mins / max_day) * 10) if max_day else 0)
            cell = (f" {fmt_tokens(token_days.get(day, {}).get('total', 0)):>9}"
                    if show_tokens else "")
            print(f"  {str(day):<12} {fmt_duration(mins):>9} "
                  f"{human_per_day[day]:>7}{cell}  {bar}")
    if show_tokens:
        _print_model_table(grand_tokens)
    if show_tools:
        _print_tool_table(grand_tools)
    if show_skills:
        _print_skill_table(provider, grand_skills)
    _print_extra_tables(grand_extras, provider)
    print()


def export_data(provider, idle_threshold, since, until, detail, anonymize,
                show_tokens=False, show_tools=False, show_skills=False,
                extras=()):
    """Emit one versioned JSON bundle of every project for external tools.

    Always writes JSON to stdout. `detail` selects granularity:
      daily    → per-day minutes/prompts only (smallest, least revealing)
      sessions → adds grouped sessions with start/end + prompt counts
      raw      → adds every prompt's epoch-second timestamp (fully re-analyzable)

    Higher levels are supersets: a `raw` export still carries the daily and
    session aggregates so a consumer can start simple and drill down.
    Timestamps are UTC-based epoch seconds; the `daily` buckets use UTC dates.

    Provider attribution lives at the project level: every entry carries a
    `provider`, and a `both` export emits one entry per (path, provider) pair
    so a path touched by both tools appears twice — each with its own totals,
    daily, sessions, and prompts. Top-level `provider` is "both" when more than
    one provider contributed; `providers` lists them, and `totals.by_provider`
    breaks the grand totals down per provider.

    With `show_tokens`, every project, day, provider and the grand totals also
    carry a normalized `tokens` record with a per-model breakdown. The token
    fields are purely additive — a v2 consumer reads a v3 bundle unchanged.
    `show_tools` adds a `tools` record in the same places, on the same terms,
    and `show_skills` a `skills` record.

    `prompts` counts every user-role record, tool results included, and keeps
    that meaning for existing consumers. Wherever it appears (totals, daily,
    sessions, by_provider, and the raw timestamp list) a `human_prompts`
    sibling carries the messages a person actually sent. Also additive.

    `extras` names the extra reports (`EXTRAS`: files, context, latency,
    agents). Each adds a block of that name in the same places as `tools`,
    plus a top-level flag. Only a project's `files` block lists files, with
    paths relative to the project, or hashed when anonymized.
    """
    out_projects = []
    by_provider = {}
    grand_minutes = 0.0
    grand_prompts = 0
    grand_human = 0
    grand_sessions = 0
    grand_events = []
    grand_calls = []
    grand_uses = []
    grand_found = {name: [] for name in extras}
    name_counter = 0

    for prov in _provider_names(provider):
        tools = defaultdict(list) if show_tools else None
        skills = defaultdict(list) if show_skills else None
        collected = {name: defaultdict(list) for name in extras}
        projects = _load_projects(prov, show_tokens, tools, skills, collected)
        prov_ctx = {"provider": prov}
        p_found = {name: [] for name in extras}
        p_minutes = 0.0
        p_prompts = 0
        p_human = 0
        p_sessions = 0
        p_projects = 0
        p_events = []
        p_calls = []
        p_uses = []

        for label, timestamps, events, human in sorted(projects, key=lambda p: p[0]):
            timestamps = _filter_timestamps(timestamps, since, until)
            if not timestamps:
                continue
            human = _filter_timestamps(human, since, until)
            events = _filter_events(events, since, until)
            calls = (_filter_events(tools[label], since, until)
                     if show_tools else [])
            uses = (_filter_events(skills[label], since, until)
                    if show_skills else [])
            found = {name: _filter_events(collected[name][label], since, until)
                     for name in extras}
            proj_ctx = {"provider": prov, "root": label, "anonymize": anonymize,
                        "by_file": True}
            extra_days = {name: extra_by_day(name, records, proj_ctx)
                          for name, records in found.items()}
            daily, _ = compute_active_hours(timestamps, idle_threshold)
            sessions = group_sessions(timestamps, idle_threshold)
            total_minutes = sum(daily.values())

            prompts_per_day = _per_day(timestamps)
            human_per_day = _per_day(human)

            token_days = tokens_by_day(events) if show_tokens else {}
            tool_days = tools_by_day(calls) if show_tools else None
            skill_days = skills_by_day(uses, _epoch, prov) if show_skills else None

            name_counter += 1
            proj = {
                "id": _project_id(prov, label),
                "provider": prov,
                "name": f"project-{name_counter}" if anonymize else _display_name(label),
                "totals": {
                    "minutes": round(total_minutes, 2),
                    "prompts": len(timestamps),
                    "human_prompts": len(human),
                    "sessions": len(sessions),
                    "active_days": len(daily),
                    "first": int(timestamps[0].timestamp()),
                    "last": int(timestamps[-1].timestamp()),
                },
                "daily": [
                    _day_entry(day, daily, prompts_per_day, human_per_day,
                               token_days, show_tokens, tool_days, skill_days,
                               extra_days)
                    for day in _day_keys(daily, token_days, tool_days or (),
                                         skill_days or (), extra_days)
                ],
            }
            if show_tokens:
                proj["tokens"] = summarize_tokens(events)
            if show_tools:
                proj["tools"] = summarize_tools(calls)
            if show_skills:
                proj["skills"] = summarize_skills(uses, _epoch, prov)
            proj.update(_summarize_extras(found, proj_ctx))
            if not anonymize:
                proj["path"] = label
            if detail in ("sessions", "raw"):
                proj["sessions"] = [
                    {"start": int(s.timestamp()),
                     "end": int(e.timestamp()),
                     "minutes": round((e - s).total_seconds() / 60, 2),
                     "prompts": c,
                     "human_prompts": h}
                    for (s, e, c), h in zip(sessions,
                                            _human_per_session(sessions, human))
                ]
            if detail == "raw":
                proj["prompts"] = [int(ts.timestamp()) for ts in timestamps]
                proj["human_prompts"] = [int(ts.timestamp()) for ts in human]

            out_projects.append(proj)
            p_projects += 1
            p_minutes += total_minutes
            p_prompts += len(timestamps)
            p_human += len(human)
            p_sessions += len(sessions)
            p_events.extend(events)
            p_calls.extend(calls)
            p_uses.extend(uses)
            for name, records in found.items():
                p_found[name].extend(records)

        if p_projects:
            by_provider[prov] = {
                "projects": p_projects,
                "minutes": round(p_minutes, 2),
                "prompts": p_prompts,
                "human_prompts": p_human,
                "sessions": p_sessions,
            }
            if show_tokens:
                by_provider[prov]["tokens"] = summarize_tokens(p_events)
            if show_tools:
                by_provider[prov]["tools"] = summarize_tools(p_calls)
            if show_skills:
                by_provider[prov]["skills"] = summarize_skills(p_uses, _epoch, prov)
            by_provider[prov].update(_summarize_extras(p_found, prov_ctx))
            grand_minutes += p_minutes
            grand_prompts += p_prompts
            grand_human += p_human
            grand_sessions += p_sessions
            grand_events.extend(p_events)
            grand_calls.extend(p_calls)
            grand_uses.extend(p_uses)
            for name, records in p_found.items():
                grand_found[name].extend(records)

    # Report the providers that actually contributed activity; fall back to the
    # requested set so a single-provider export is never emitted with an empty
    # `providers` list even when nothing matched the filters.
    present = sorted(by_provider)
    providers = present if present else sorted(_provider_names(provider))
    provider_field = "both" if len(providers) > 1 else providers[0]

    grand_tokens = summarize_tokens(grand_events) if show_tokens else None
    grand_tools = summarize_tools(grand_calls) if show_tools else None
    grand_skills = (summarize_skills(grand_uses, _epoch, provider_field)
                    if show_skills else None)
    totals = {
        "projects": len(out_projects),
        "minutes": round(grand_minutes, 2),
        "prompts": grand_prompts,
        "human_prompts": grand_human,
        "sessions": grand_sessions,
        "by_provider": by_provider,
    }
    if show_tokens:
        totals["tokens"] = grand_tokens
    if show_tools:
        totals["tools"] = grand_tools
    if show_skills:
        totals["skills"] = grand_skills
    grand_extras = _summarize_extras(grand_found, {"provider": provider_field})
    totals.update(grand_extras)

    _print_json({
        "schema": "clockwork/v3",
        "generated_at": datetime.now().astimezone().isoformat(),
        "provider": provider_field,
        "providers": providers,
        "idle_threshold_min": idle_threshold,
        "detail": detail,
        "anonymized": anonymize,
        "tokens": show_tokens,
        "tools": show_tools,
        "skills": show_skills,
        **{name: name in extras for name in EXTRA_NAMES},
        "daily_tz": "UTC",
        "since": _iso(since),
        "until": _iso(until),
        "projects": out_projects,
        "totals": totals,
    })

    # A friendly receipt on stderr — keeps stdout pure JSON for redirection.
    dest = _stdout_target()
    where = dest if dest else "stdout"
    tags = [provider_field, f"detail={detail}"]
    if anonymize:
        tags.append("anonymized")
    if show_tokens:
        tags.append("tokens")
    if show_tools:
        tags.append("tools")
    if show_skills:
        tags.append("skills")
    tags.extend(extras)
    print(f"\n  ✓ export complete → {where}", file=sys.stderr)
    print(f"    {' · '.join(tags)}", file=sys.stderr)
    print(f"    {len(out_projects)} projects · {grand_human:,} prompts "
          f"· {grand_sessions:,} sessions · {grand_minutes / 60:.1f}h active",
          file=sys.stderr)
    if show_tokens:
        print(f"    {grand_tokens['total']:,} tokens · "
              f"{grand_tokens['responses']:,} responses · "
              f"{len(grand_tokens['by_model'])} model(s)", file=sys.stderr)
    if show_tools:
        print(f"    {_fmt_tool_line(grand_tools)} · "
              f"{len(grand_tools['by_tool'])} tool(s)", file=sys.stderr)
    if show_skills:
        print(f"    skills: {_fmt_skill_line(provider_field, grand_skills)}",
              file=sys.stderr)
    for name, summary in grand_extras.items():
        print(f"    {name}: {EXTRAS[name]['line'](summary, provider_field)}",
              file=sys.stderr)


def list_projects(provider, as_json):
    projects = PROVIDERS[provider]["list"]()
    if as_json:
        _print_json({
            "provider": provider,
            "location": PROVIDERS[provider]["location"],
            "projects": projects,
        })
        sys.exit(0 if projects else 1)
    if not projects:
        print(f"❌ No {provider} projects found ({PROVIDERS[provider]['location']})")
        sys.exit(1)
    print(f"📁 {len(projects)} {provider} project(s) ({PROVIDERS[provider]['location']}):\n")
    for p in projects:
        print(f"   {p}")
    print()


def _die(msg):
    print(f"clockwork: {msg}", file=sys.stderr)
    sys.exit(2)


def _parse_args(argv):
    """Split flags from positionals. Returns (positionals, opts)."""
    opts = {"json": False, "since": None, "until": None,
            "detail": "raw", "anonymize": False, "tokens": False,
            "tools": False, "skills": False}
    opts.update({name: False for name in EXTRA_NAMES})
    positionals = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--json":
            opts["json"] = True
        elif a == "--anonymize":
            opts["anonymize"] = True
        elif a == "--tokens":
            opts["tokens"] = True
        elif a == "--tools":
            opts["tools"] = True
        elif a == "--skills":
            opts["skills"] = True
        elif a[2:] in EXTRA_NAMES and a.startswith("--"):
            opts[a[2:]] = True
        elif a == "--all":
            # Every opt-in report at once.
            for name in ("tokens", "tools", "skills") + EXTRA_NAMES:
                opts[name] = True
        elif a in ("--since", "--until", "--detail"):
            i += 1
            if i >= len(argv):
                _die(f"{a} requires a value")
            opts[a[2:]] = argv[i]
        elif a.startswith("--since="):
            opts["since"] = a.split("=", 1)[1]
        elif a.startswith("--until="):
            opts["until"] = a.split("=", 1)[1]
        elif a.startswith("--detail="):
            opts["detail"] = a.split("=", 1)[1]
        elif a.startswith("--"):
            _die(f"unknown option: {a}")
        else:
            positionals.append(a)
        i += 1
    return positionals, opts


def _force_utf8_streams():
    """Write UTF-8 on stdout/stderr regardless of the platform locale.

    Windows falls back to the locale codepage (usually cp1252) whenever output
    is redirected to a file or pipe, and the bar glyph and status marks used
    below are not encodable there. Reconfiguring keeps output byte-identical
    across platforms; the JSON export is pure ASCII either way.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            # Detached or replaced streams (test capture, some launchers) have
            # nothing to reconfigure; whatever encoding they carry stands.
            pass


def main():
    _force_utf8_streams()
    argv = sys.argv[1:]
    if "-h" in argv or "--help" in argv:
        print(__doc__.strip())
        sys.exit(0)
    positionals, opts = _parse_args(argv)
    if len(positionals) < 2:
        print(__doc__.strip())
        sys.exit(1)

    provider = positionals[0].lower()
    if provider not in PROVIDERS:
        print(f"Unknown provider: {positionals[0]!r} (expected 'claude', 'codex', or 'both')\n")
        print(__doc__.strip())
        sys.exit(1)

    target = positionals[1]
    idle_threshold = int(positionals[2]) if len(positionals) > 2 else 30

    if opts["detail"] not in ("raw", "sessions", "daily"):
        _die(f"--detail must be raw, sessions, or daily (got {opts['detail']!r})")

    try:
        since = _parse_date_bound(opts["since"])
        until = _parse_date_bound(opts["until"], end_of_day=True)
    except ValueError as e:
        _die(str(e))

    extras = tuple(name for name in EXTRA_NAMES if opts[name])
    if target == "all":
        analyze_all(provider, idle_threshold, since, until, opts["json"],
                    opts["tokens"], opts["tools"], opts["skills"], extras)
    elif target in ("today", "week"):
        analyze_summary(provider, target, idle_threshold, opts["json"],
                        opts["tokens"], opts["tools"], opts["skills"], extras)
    elif target == "export":
        export_data(provider, idle_threshold, since, until,
                    opts["detail"], opts["anonymize"], opts["tokens"],
                    opts["tools"], opts["skills"], extras)
    elif target == "list":
        list_projects(provider, opts["json"])
    else:
        analyze_single(provider, target, idle_threshold, since, until,
                       opts["json"], opts["tokens"], opts["tools"],
                       opts["skills"], extras)
