# clockwork

[![PyPI](https://img.shields.io/pypi/v/clockwork-cli)](https://pypi.org/project/clockwork-cli/)
[![License](https://img.shields.io/badge/License-MIT-green)](LICENSE)
[![Ask DeepWiki](https://deepwiki.com/badge.svg)](https://deepwiki.com/danielsich/clockwork)

A tiny, dependency-free CLI that mines your **Claude Code** and **Codex**
session logs to estimate how much *active* time you've actually spent — per
project, per day — and renders it as ASCII bar charts in your terminal.

No config, no database, no telemetry. Just Python 3 and the log files those
tools already write to your machine.

```
====================================================
  CLOCKWORK — CLAUDE SESSION ANALYSIS
====================================================
  Project : ~/dev/clockwork
  First   : 2026-06-28 09:12
  Last    : 2026-07-05 23:34
  Span    : 8 calendar days
  Prompts : 214 total
  Sessions: 19 (idle threshold: 30 min)
  Active  : 6 days
  Total   : 11h 42m
====================================================

DATE           ACTIVE TIME    PROMPTS    BAR
----------------------------------------------------
  2026-06-28   2h 05m         38         ████████████████████
  2026-06-29   1h 12m         21         ███████████
  2026-07-01   0h 48m         14         ███████
  ...
```

## How it works

`clockwork` reads the JSONL transcripts each tool writes, extracts the
timestamps of user-side activity (not the assistant's replies), and groups them
into sessions. Any gap longer than the *idle threshold* (default 30 minutes)
starts a new session. A session's duration is the time from its first to its
last record, split across calendar-day boundaries so a session that crosses
midnight is credited to each day it spans.

**Prompts vs. activity.** On Claude, most user-side records aren't things you
typed: the API sends every tool result back to the model as a user message.
Those records still count as *activity*, because they show Claude working
through a long tool run, so sessions and active time are built on all of them.
The **Prompts** column counts only messages a person sent. Claude Code tags
these with `origin.kind: "human"` in newer logs; older records are classified by
shape, so tool results, slash-command output, `!` shell output, meta records,
task notifications, and interrupt markers are left out. Text typed while a tool
was running is counted. Codex follows the same rule: its activity is your
prompts plus every tool result (`function_call_output`,
`custom_tool_call_output`), and its Prompts column is your prompts only.

In JSON output, `prompts` is the activity count (every user-side record, tool
results included) on both providers, so Claude consumers see the meaning they
always had, and `human_prompts` carries the corrected count. On Codex,
`prompts` used to count prompts only and now includes tool results too; read
`human_prompts` for the number of messages you sent. Claude Code's Insights report counts more broadly than `human_prompts`
does (it includes slash commands, shell output, and interrupts), so expect
Insights' "messages" to run higher.

**Data sources**

| Provider | Location |
| -------- | -------- |
| `claude` | `~/.claude/projects/<encoded-path>/*.jsonl` (macOS/Linux)<br>`%APPDATA%\Claude\projects\<encoded-path>\*.jsonl` (Windows) |
| `codex`  | `$CODEX_HOME/sessions/**/rollout-*.jsonl` (default `~/.codex/sessions`) |
| `both`   | merges the two sources per project |

> **Note:** "active time" is a proxy. It measures time *within* sessions, so
> thinking and response time between prompts counts as active, and a session
> with a single prompt is floored to one minute. Treat the totals as a
> reasonable estimate, not a stopwatch.

> **`both` and path matching:** `both` combines Claude and Codex prompts by
> project path. Claude's folder names are lossy (every character that isn't a
> letter or digit becomes `-`), so clockwork labels each Claude project with
> the real `cwd` recorded in its logs, which then lines up with Codex's path.
> Only a folder whose logs carry no matching `cwd` falls back to a decoded
> guess, and that guess may appear as a separate row rather than merging.

## Requirements

- Python 3.7+ (standard library only — no dependencies)

## Install

**pip (recommended — works on macOS, Linux, and Windows)**

```bash
pip install clockwork-cli
```

This puts `clockwork` on your PATH. Done.

**From source — macOS / Linux**

```bash
git clone https://github.com/danielsich/clockwork.git
cd clockwork
chmod +x clockwork

# option A: symlink into a directory already on your PATH
ln -s "$PWD/clockwork" ~/.local/bin/clockwork

# option B: just run it directly
./clockwork claude all
```

**From source — Windows**

```powershell
git clone https://github.com/danielsich/clockwork.git
cd clockwork

# Run directly with Python (the shebang line is ignored on Windows)
python clockwork claude all
```

> On Windows, clockwork looks for Claude logs in `%APPDATA%\Claude\projects`
> first, then `~\.claude\projects`.

## Usage

```
clockwork <provider> <project-path> [idle-min] [options]  Analyze one project
clockwork <provider> all [idle-min] [options]             Rank all projects
clockwork <provider> today [idle-min] [options]           Today, all projects
clockwork <provider> week [idle-min] [options]            Last 7 days, all projects
clockwork <provider> export [idle-min] [options]          Bundle all projects as JSON
clockwork <provider> list [options]                       List project folders

  <provider> is one of: claude | codex | both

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
```

### Examples

```bash
# Time spent on a single project (Claude Code)
clockwork claude ~/dev/myproject

# Same, but treat gaps under 45 min as the same session (Codex)
clockwork codex ~/dev/myproject 45

# Both tools at once — combined time on one project, or ranked across all
clockwork both ~/dev/myproject
clockwork both today

# Rank every project you've worked on, most time first
clockwork codex all

# List the projects clockwork can see
clockwork claude list

# Daily check-in: everything you did today, across all projects
clockwork claude today

# Your week at a glance (per-project + a day-by-day breakdown)
clockwork codex week

# Only the last 7 days, across all projects
clockwork claude all --since 7d

# A specific date range for one project
clockwork claude ~/dev/myproject --since 2026-07-01 --until 2026-07-05

# Token and model usage, alongside the timings
clockwork claude all --tokens
clockwork both today --tokens

# Which tools the assistant used, and how often they failed
clockwork claude week --tools

# Which skills were used, how often, and when
clockwork claude all --skills
clockwork codex all --skills
clockwork both week --skills --json

# Files edited, context size, turn latency and subagents
clockwork claude ~/code/myproject --files
clockwork both week --latency --context
clockwork claude all --agents

# Every report at once
clockwork both all --all
clockwork both export --all > clockwork.json

# Machine-readable output — pipe into jq, a spreadsheet, or a dashboard
clockwork codex all --json | jq '.projects[] | {project, minutes}'
```

The optional trailing number overrides the idle threshold in minutes
(default `30`). A larger threshold merges short breaks into one session; a
smaller one splits work into more, shorter sessions.

### Daily & weekly summaries

`today` and `week` aggregate **every** project into a single check-in instead
of analyzing one at a time. `today` covers local midnight to now; `week` is a
rolling 7-day window ending today. Both show a per-project breakdown, and
`week` adds a day-by-day view so you can see your week at a glance. Day
boundaries are **local time**, so "today" means your calendar day, not UTC's.
They honor the optional `idle-min` and pair with `--json`.

### Filtering by date

`--since` and `--until` restrict which prompts are counted. Each accepts a
bare date (`2026-07-01`), a full ISO timestamp, or a relative form — `7d`
(7 days ago) or `2w` (2 weeks ago). A bare `--until` date is inclusive of the
whole day. This works in every mode (`<project>`, `all`, and `list`-adjacent
analysis).

### JSON output

`--json` swaps the ASCII tables for structured JSON on stdout (errors and
usage still go to stderr), so clockwork composes with `jq`, cron jobs, or any
dashboard. Exit codes are script-friendly: `0` on success, `1` when nothing
matched, `2` for bad arguments.

### Token & model usage (`--tokens`)

`--tokens` adds token counts and a per-model breakdown to any command. It reads
the usage each tool already records next to your prompts — nothing is estimated,
and no API is called.

```
  Tokens  : 760.7M across 6,739 responses
  In/Out  : 1.6M in · 5.7M out
  Cache   : 731.7M read · 21.7M write
========================================================================================

  PROJECT                             TIME  PROMPTS       IN      OUT     CACHE     TOTAL
----------------------------------------------------------------------------------------
  /Users/you/dev/alpha             54h 08m     3693     1.1M     2.8M    394.8M    398.7M
  /Users/you/dev/beta              19h 01m     1414   196.4k   870.7k    121.5M    122.6M

  MODEL                   RESP     INPUT    OUTPUT   CACHE R   CACHE W     TOTAL
--------------------------------------------------------------------------------
  claude-opus-4-8        4,732      1.4M      4.3M     572.0M     15.9M    593.7M
  claude-sonnet-4-6      1,431     10.2k    786.0k     108.8M      2.8M    111.6M
```

**The counts are normalized across the two tools**, because they don't report
the same way:

| field         | meaning                        | claude | codex |
| ------------- | ------------------------------ | ------ | ----- |
| `input`       | fresh (uncached) input tokens  | as reported | `input_tokens` minus `cached_input_tokens`, which Codex nests inside it |
| `output`      | output tokens                  | includes thinking | includes reasoning |
| `cache_read`  | input served from cache        | `cache_read_input_tokens` | `cached_input_tokens` |
| `cache_write` | input written to cache         | `cache_creation_input_tokens` | never reported (always 0) |
| `reasoning`   | thinking tokens, a *subset* of `output` | not broken out (always 0) | `reasoning_output_tokens` |

`total` is `input + output + cache_read + cache_write`; `reasoning` is
deliberately left out of it, since `output` already covers those tokens.

Two counting traps are handled for you, both of which inflate the numbers if
you read the logs naively:

- **Claude** writes one line per content block — thinking, text, and each tool
  call — and every line of a single API response repeats its usage block.
  Counting per line overstates usage roughly 2.6x, so responses are
  deduplicated on their message id. Subagent transcripts
  (`<session>/subagents/*.jsonl`) are read too; there the first line of a
  response holds a streaming partial, so the largest count per field wins.
- **Codex** re-emits a stale `last_token_usage` on aborted and no-op turns that
  its cumulative counter never absorbs, so a turn's real cost is read as the
  rise in `total_token_usage` instead. The model name comes from the preceding
  `turn_context` record (`session_meta` only names the provider).

What it can't tell you is cost — the logs carry no prices, and subscription
usage isn't billed per token anyway.

### Tool calls (`--tools`)

A tool call is the assistant asking for something to be done: read a file, run
a command, edit some code. `--tools` adds a call count and a per-tool breakdown
to any analysis command or export, and combines with `--tokens`.

```
  TOOL                                             CALLS    ERRORS   SHARE
--------------------------------------------------------------------------
  Bash                                               412        18   58.9%
  Read                                               203         2   29.0%
  Edit                                                85         1   12.1%
--------------------------------------------------------------------------
  TOTAL                                              700        21
```

With `--json`, the same numbers appear as a `tools` block per project, per day
(single project, `today`, `week`), and in the totals.

- **Claude** calls are deduplicated on their id, since a resumed session replays
  earlier messages. Subagent calls are included. Errors are results flagged
  `is_error`, which includes calls you declined.
- **Retries** are calls to the same tool right after a failed one, within one
  log. They show up in the summary line and as `retries` in JSON (per tool and
  in total). Codex doesn't flag failures, so its retries are `null`.
- **Codex** doesn't flag failed results consistently, so its errors are unknown:
  `-` in tables, `null` in JSON. With `both`, error totals cover Claude only.
  Newer Codex versions run most work through a single `exec` tool, so its
  breakdown is coarser than Claude's.

### Skills (`--skills`)

`--skills` shows how often each skill was used, who started it, and the first
and last dates of use. It combines with `--tokens` and `--tools`. For example,
`clockwork both all --skills` shows separate columns for each assistant.

```
  SKILL                             USES  CLAUDE  CODEX~   YOU  FIRST       LAST
----------------------------------------------------------------------------------------
  humanizer                           12       5       3     4  2026-08-02  2026-12-04
  graphify                             6       2       0     4  2026-07-10  2026-07-24
----------------------------------------------------------------------------------------
  TOTAL                               18       7       3     8
```

- Dates are UTC. With `--json`, a `skills` block appears per project, per day
  (single project, `today`, `week`), and in the totals. Each skill has a
  `by_user` count plus `by_claude`, `by_codex`, or both, depending on the report.
- **Claude** counts successful `Skill` calls and slash commands. Custom slash
  commands count as skills. Built-ins such as `/clear` and `/model` are left out.
- **Codex** counts an explicit request when the rollout contains a structured
  `<skill>` message. A plain mention or an entry in the available skills list
  doesn't count. Clockwork counts each skill once per turn, giving explicit
  requests priority over automatic reads. It uses the lowercase skill name
  without the plugin prefix, so plugins with the same skill name share a row.
- **Automatic Codex uses are estimates**, marked `CODEX~` in the table. Clockwork matches shell reads of
  `SKILL.md` to tool results containing the corresponding skill name in the
  file header. A read can be for inspection. Truncated results, other ways of
  loading skills, or reuse of instructions from an earlier turn can go undetected.

### Files, context, latency and agents

Four more opt-in reports work like `--tools`: each adds a line to the summary,
a block of the same name in `--json` (per project, per day, and in the totals),
and combines with every other flag. `--all` turns all of them on, together with
`--tokens`, `--tools` and `--skills`.

```
  Files   : 935 files · 3,411 edits · +83,977 / -83,569 lines
  Context : peak 559.0k · mean 109.9k tokens per response · 96% peak of window (Codex only) · 48 compactions (2 auto)
  Latency : 2,599 turns · median 38s · p90 4m 03s · first response median 5.0s
  Agents  : 30 spawns · 0 errors · 0 nested · 21.5M tokens (Claude only)
```

- **`--files`** counts the files the assistant edited and the lines it added
  and deleted. Claude: successful Edit/Write results, from the diff Claude Code
  logs with each one (a new file counts its whole content), and NotebookEdit
  cells, diffed old against new. Codex: `FileChange`
  items, which only newer rollouts write. Edits made through the shell
  (`sed -i`, a script, `git checkout`) are invisible to both, so read the
  numbers as a lower bound. A single project also gets a table of its most
  edited files. In JSON, only a project's `files` block lists them
  (`by_file`), with paths relative to the project.
- **`--context`** shows how full the context was. For every main-thread
  response it takes the prompt size (input plus cache reads and writes), and
  reports the mean and peak. Codex logs the window size, so its responses also
  get a utilization ratio. Claude doesn't, so its utilization is `null`.
  Subagents have their own context, so their responses are left out: Claude
  subagent logs and Codex subagent rollouts alike. Compactions come from
  Claude's `compact_boundary` records, which say whether they were automatic
  or manual, and Codex's `compacted` records, which don't (`unknown`).
- **`--latency`** reports turn length (from the prompt to the end of the turn)
  and time to first response, as p50, p90, mean and max in seconds. Claude:
  `turn_duration` records, which newer versions write, and the time from each
  message you sent to the first assistant record after it. Codex:
  `task_complete` events, which carry both numbers. Main thread only, like
  `--context`. A turn is dated by when it started, so `--since`/`--until` and
  the daily buckets put a turn that runs past midnight on the day it began.
- **Codex forks and subagents** begin their rollout with a copy of the
  parent's turns. The copies keep the parent's turn ids, so a turn already
  seen in another rollout adds nothing to these four reports, and edits and
  turns are also deduplicated across rollouts on their own ids.
- **`--agents`** counts subagent spawns (`Task`/`Agent` calls) by
  `subagent_type`, the ones that failed, and the ones a subagent started
  (`nested`). Each subagent log also counts as a run, with its type, depth and
  the tokens it used, read from the meta file beside it. Claude only: Codex
  reports `null`.

## Exporting for external tools

`clockwork <provider> export` writes a single **self-describing, versioned**
JSON bundle covering every project at once — the format a companion web app or
dashboard would ingest. Unlike `--json` on the analysis commands (which emits
one pre-aggregated view), the export is designed to be re-analyzed downstream.

```bash
# Full-fidelity export you can re-analyze anywhere
clockwork claude export > clockwork.json

# Both tools in one bundle, attributed per provider (see "Provider attribution")
clockwork both export > clockwork.json

# Smaller / shareable: grouped sessions only, with paths stripped
clockwork codex export --detail sessions --anonymize > share.json

# Export honors --since/--until too
clockwork claude export --since 30d > last-month.json
```

**Detail levels** (`--detail`, default `raw`). Each level is a superset of the
one below, so a consumer can start with the aggregates and drill down:

| Level | Adds | Lets a consumer… |
| ----- | ---- | ---------------- |
| `daily` | per-day `minutes` / `prompts` | draw timelines and totals |
| `sessions` | grouped `sessions` (start/end + prompt count) | re-bucket by timezone / date range |
| `raw` | every prompt as an epoch-second timestamp | re-apply **any** idle threshold, build hour-of-day heatmaps, streaks — anything |

**Privacy.** Paths are included by default (it's your own data). `--anonymize`
drops the `path`, renames projects to `project-N`, and keeps only a stable
hash `id` — so an uploaded file leaks nothing identifying while still letting a
tool tell projects apart across exports. With `--tools`, tool names are kept as
they are, and MCP tool names include the name of their server. With `--skills`,
skill names are kept too.

### Provider attribution

`clockwork both export` carries **both tools in one bundle** without merging
them: attribution lives at the project level. Every project entry has a
`provider`, and if the same path was touched by both Claude and Codex it emits
**one entry per (path, provider)** — each with its own `totals`, `daily`,
`sessions`, and `prompts`. A viewer can filter by provider or re-merge by path
for a combined view, so nothing is lost either way.

- Top-level `provider` is `"both"` when more than one provider contributed,
  otherwise the single provider name (so a `both` export with only Claude
  activity still reads `"claude"`).
- `providers` lists the sorted, distinct providers included (always present,
  one element for a single-provider export).
- `totals.by_provider` breaks the grand totals down per provider; the grand
  `totals` stay the cross-provider sum.

### Export schema (`clockwork/v3`)

```jsonc
{
  "schema": "clockwork/v3",
  "generated_at": "2026-07-06T00:30:00+02:00",  // local ISO-8601
  "provider": "both",         // "claude" | "codex" | "both"
  "providers": ["claude", "codex"],  // sorted, distinct; ≥ 1 element
  "idle_threshold_min": 30,
  "detail": "raw",           // raw | sessions | daily
  "anonymized": false,
  "tokens": false,           // true when --tokens was given (adds the fields below)
  "tools": false,            // true when --tools was given
  "skills": false,           // true when --skills was given
  "files": false,            // true when --files was given (and so on below)
  "context": false,
  "latency": false,
  "agents": false,
  "daily_tz": "UTC",         // the "daily" buckets use UTC calendar dates
  "since": null,             // ISO bound if --since was given, else null
  "until": null,
  "projects": [
    {
      "id": "0ac6be84",      // stable sha1(provider + "\0" + path) prefix; survives --anonymize
      "provider": "claude",  // the single tool this entry's activity belongs to
      "name": "myproject",   // basename, or "project-N" when anonymized
      "path": "/Users/you/dev/myproject",   // omitted when anonymized
      "totals": {
        "minutes": 1234.76,
        "prompts": 1646,       // every user-side record, tool results included
        "human_prompts": 231,  // messages a person sent
        "sessions": 27,
        "active_days": 12,
        "first": 1780521570, "last": 1782130426   // epoch seconds
      },
      "daily":    [ { "date": "2026-06-03", "minutes": 4.34, "prompts": 27,
                      "human_prompts": 4 } ],
      // every "tokens" block below appears only with --tokens
      "tokens": {
        "responses": 373,    // API responses, deduplicated
        "input": 31065, "output": 287747,
        "cache_read": 20753836, "cache_write": 579725,
        "reasoning": 0,      // subset of output; Codex only
        "total": 21652373,   // input + output + cache_read + cache_write
        "by_model": [        // biggest consumer first
          { "model": "claude-opus-4-8", "responses": 238, "input": 30046,
            "output": 177141, "cache_read": 13207329, "cache_write": 352749,
            "reasoning": 0, "total": 13767265 }
        ]
      },
      // every "tools" block appears only with --tools: also on each day,
      // each by_provider entry, and the grand totals
      "tools": {
        "calls": 700,
        "errors": 21,        // null when unknown (Codex)
        "by_tool": [         // most used first
          { "tool": "Bash", "calls": 412, "errors": 18 }
        ]
      },
      // every "skills" block appears only with --skills, in the same places
      // Codex projects use by_codex, combined totals include both counters
      "skills": {
        "uses": 6,
        "by_skill": [        // most used first
          { "skill": "graphify", "uses": 6, "by_claude": 2, "by_user": 4,
            "first": 1783711981, "last": 1784934793 }  // ISO strings in --json
        ]
      },
      // "files", "context", "latency" and "agents" blocks appear with their
      // flag, in the same places as "tools". Only a project's "files" block
      // has "by_file"; --anonymize hashes its paths and keeps the extension.
      "files": {
        "files": 2, "edits": 14, "lines_added": 973, "lines_deleted": 10,
        "by_file": [         // most edits first
          { "path": "src/app.py", "edits": 13, "lines_added": 614,
            "lines_deleted": 10 }
        ]
      },
      "context": {
        "responses": 412, "mean_tokens": 119800, "peak_tokens": 183600,
        "window": null,            // max window seen; Codex only
        "mean_utilization": null,  // share of the window, where known
        "peak_utilization": null,
        "compactions": 1, "auto": 1, "manual": 0,
        "unknown": 0               // trigger not logged (Codex)
      },
      "latency": {           // seconds; a stats block is null with no samples
        "turns": 12,
        "turn_seconds": { "p50": 19.0, "p90": 130.0, "mean": 41.2, "max": 310.5 },
        "responses": 13,
        "first_response_seconds": { "p50": 1.6, "p90": 4.0, "mean": 2.1, "max": 6.3 }
      },
      "agents": {            // every count is null for Codex
        "spawns": 30, "errors": 0, "nested": 0, "runs": 30,
        "tokens": 21500000, "max_depth": 1,
        "by_type": [
          { "type": "Explore", "spawns": 17, "errors": 0, "runs": 17,
            "tokens": 15400000 }
        ]
      },
      "sessions": [ { "start": 1780521570, "end": 1780521830,
                      "minutes": 4.34, "prompts": 27,
                      "human_prompts": 4 } ],               // detail >= sessions
      "prompts":  [ 1780521570, 1780521582 ],              // detail == raw
      "human_prompts": [ 1780521570 ]                      // detail == raw
    }
  ],
  "totals": {
    "projects": 6, "minutes": 3392.97, "prompts": 4588, "human_prompts": 950,
    "sessions": 64,
    "tokens": { /* same shape, summed across every project */ },
    "by_provider": {
      "claude": { "projects": 4, "minutes": 2500.0, "prompts": 3000,
                  "human_prompts": 420, "sessions": 40, "tokens": { /* ... */ } },
      "codex":  { "projects": 2, "minutes": 892.97, "prompts": 1588,
                  "human_prompts": 530, "sessions": 24, "tokens": { /* ... */ } }
    }
  }
}
```

`human_prompts` sits beside every `prompts` field. It was added inside
`clockwork/v3` without a version bump, because nothing existing changed
meaning: a consumer that doesn't know the field reads the bundle as before. If
you display a prompt count, read `human_prompts` when it's present and fall
back to `prompts` for older bundles.

All instants are **UTC-based epoch seconds** (`new Date(sec * 1000)` in JS), so
the consumer picks the display timezone. The `schema` field is the version
contract — `clockwork/v2` was a breaking bump over `v1` (provider moved to the
project level), so tools should guard on it. `clockwork/v3` is **additive
only**: it adds the `tokens` flag and the `tokens` blocks described above, and a
v2 consumer reads a v3 bundle unchanged. The `tools` and `skills` flags and
blocks were added later on the same terms, without a version bump, and so
were `files`, `context`, `latency`, `agents`, and the `retries` count inside
`tools`.

Counts in the extra blocks (`edits`, `lines_*`, `compactions`, `turns`,
`spawns`, `runs`, `tokens`) sum from days to projects to totals. Means,
percentiles, peaks and the distinct `files` count don't, so recompute those
rather than adding them up.

The per-day `tokens` buckets sum to the project's `tokens`, project totals sum
to `totals.by_provider`, and those sum to `totals.tokens` — at every level, and
per model.

## License

[MIT](LICENSE) © 2026 Daniel Sich
