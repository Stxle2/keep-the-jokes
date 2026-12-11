# keep-the-jokes

Rolling compaction for Claude Code CLI sessions. Compact the tool work, keep the conversation word for word.

Repository: <https://github.com/Stxle2/keep-the-jokes>

## The problem

When a long agent session hits its context limit, a hard compaction replaces everything with a summary. For the agent that is like waking up with only a note from yourself: the facts may survive, but the exact wording, the tone, the running jokes and the half-finished thought from ten minutes ago are gone.

Most of that context is not conversation anyway. In an agent session the bulk is tool output: file reads, command logs, search results. The chat itself is small. So the summary throws away the part that is cheap to keep and hard to rebuild, to save space that tool output is really using.

## Measured results (one session, our setup)

These are single observations on our own sessions, not a benchmark. Your numbers will differ.

| What | Before | After |
|---|---|---|
| Disposable test session, full roll | 119,659 native tokens | 28,856 (−76%) |
| Long production session, supervised roll | 733,569 native tokens | 84,002 (−89%) |
| Kýma field test, supervised OpenClaw roll | 848,172 native tokens | 77,177 (−91%) |

- In the supervised roll, the whole verbatim dialogue (184 turns) fit in about 38k tokens. The rest of the context was tool work.
- Recall, disposable test: 12 of 12 seeded facts recovered after the roll, and the running joke was still intact.
- Recall, supervised roll: all probes passed (a title, an exact motto and a short anecdote from the conversation, asked on the rolled copy before the swap).
- Kýma field test: 199 dialogue turns were restored and all three recall checks passed after the exact motto was restored from the original transcript. The copy was verified before the swap; the original transcript and OpenClaw session ID stayed unchanged.
- Earlier observation: a context meter showed 986k tokens while the real context from the API usage fields was about 340k. Measure from usage records, not from a meter.

"Native tokens" means the input of the latest assistant turn as reported by the API: input tokens plus cache read plus cache creation.

## How it works: copy-and-swap

Compacting the live transcript in place is unsafe. A message that arrives during `/compact` (which can take minutes) collides with the roll, and a failed re-inject leaves the session compacted without its recent conversation. So `ktj-roll` never writes the original transcript. It works on a copy and hands you a new, verified session id:

```
measure      real context from the last assistant usage record in the session jsonl
   |         below --threshold? exit 0, nothing to do
guard        jsonl touched within --idle-secs, or a process has the session id on its
   |         command line (Linux), or another roll holds the lock? exit 3, try later
snapshot     read the source once, record its SHA-256 (OpenClaw: also the entry's
   |         session id, last activity and binding)
copy         write it under a fresh UUID in the same project dir; the session id is
   |         rewritten in the copy only
extract      hot window from the copy: last whole turns after the last compact
   |         boundary, verbatim, up to --budget-tokens; tool calls become
   |         [tool: Name], thinking is dropped, secrets are redacted
compact      claude -p --resume <new-id> --tools "" --strict-mcp-config  "/compact ..."
   |         require a new compact_boundary record in the copy
re-inject    same, with a preamble + the hot window; require exactly "OK"
   |
verify       measured context of the copy must be lower than before
   |
output       new_session_id=<new-id> on stdout + a manifest in the state dir
```

Then you point your binding at the new id. The original transcript stays untouched and is your rollback: point the binding back at the old id.

Any failure before that (exit 4, 5, 6) leaves the original transcript and binding exactly as they were. The failed copy is moved into the state dir for inspection.

On the next roll, the extractor recognizes the earlier restore turn, unpacks its turns back into history and drops the `OK` reply. The budget walk then runs over old + new turns, so the oldest restored turns fall off the end: a rolling window instead of nested summaries.

### The OpenClaw swap

OpenClaw keeps the Claude session id for a session key in `sessions.json`, in two places that must always agree:

- `cliSessionIds[<provider>]`
- `cliSessionBindings[<provider>].sessionId`

`--swap` (same run, after a verified roll) or `--swap-manifest <file>` (later, from the manifest of a verified roll) changes both together:

1. Re-check: source transcript SHA-256 unchanged since the snapshot; no process has the old id on its command line; under a lock, the entry's `sessionId` and last activity field (`--activity-field`, default `updatedAt`) unchanged; both binding fields still equal the old id.
2. Anything changed: exit 7, nothing written. Roll again.
3. Write a rollback entry (0600) to `<state-dir>/rollback/`.
4. Set both fields to the new id, keep the binding's other metadata, write `sessions.json` atomically.
5. Read the file back; both fields must show the new id. If not: exit 8, use the rollback entry.

`ktj-roll --rollback <rollback entry>` restores the old binding (only if both fields still show the new id).

## Install

Stdlib only, Python 3.9+, Linux or macOS (uses `fcntl`; the process scan is Linux only).

```bash
pip install .            # gives ktj-roll and ktj-extract
# or run without installing:
python3 rolling_context/roll.py --help
```

## Quickstart: plain Claude Code

Find the session id (the newest jsonl in the project's folder):

```bash
ls -t ~/.claude/projects/-home-me-my-app/*.jsonl | head -1
```

Preview, then roll:

```bash
ktj-roll --session-id <id> --workdir /home/me/my-app --dry-run
ktj-roll --session-id <id> --workdir /home/me/my-app
# ... roll: verified copy: 412000 -> 61000 tokens, hot window 140 turns
# new_session_id=<new-id>
```

Continue with `claude -p --resume <new-id>` from then on. Keep the old id until you are happy with the new one.

Use this on sessions driven with `claude -p --resume`. A session open in an interactive Claude Code window keeps its own copy of the context and will not see the roll.

## Supervised roll (OpenClaw)

This is the procedure we use. It is manual on purpose; see Limitations for why it is not automated.

1. **Measure.** `ktj-extract /path/to/projects/<project-dir>/<id>.jsonl --print-stats` shows the real context and what the hot window would keep. A dry run shows the rest:

   ```bash
   ktj-roll --openclaw-sessions /path/to/agent/sessions/sessions.json --session-key <key> \
            --backend claude-cli --workdir /path/to/agent --cli /path/to/claude --dry-run
   ```

2. **Roll the copy.** Same command without `--dry-run`. The live session keeps running on the original; nothing in `sessions.json` changes. Note the printed `new_session_id` and `manifest` path.

3. **Probe the copy.** Ask the copy a few things only the recent conversation knows (a name, an exact phrase, a joke), without persisting the probes into the copy: `claude -p --resume <new-id> --no-session-persistence --tools ""` (in the same `--workdir`). The live session is not involved. If recall is poor, stop here and delete the copy; nothing else changed.

4. **Pause input.** Ask the human (or the channel) to hold messages. Check that no turn is running.

5. **Swap.**

   ```bash
   ktj-roll --openclaw-sessions /path/to/agent/sessions/sessions.json --session-key <key> \
            --swap-manifest /path/to/state/slices/<id>.<stamp>/manifest.json
   ```

   Exit 7 means something moved since the snapshot (a turn ran, the binding changed). Nothing was written; roll again from step 1.

6. **Resume input and verify.** Send one message and confirm the reply came from the new binding (the CLI process for the next turn resumes the new id; `sessions.json` still shows the new id in both fields afterwards).

7. **Rollback if needed.** `ktj-roll --rollback /path/to/state/rollback/<old-id>.<stamp>.json` while input is paused. The old transcript was never touched.

Do not copy real transcripts, logs, manifests or rollback entries into bug reports; they contain your conversation and session ids.

## Flags

| Flag | Default | Meaning |
|---|---|---|
| `--session-id` | | Claude Code session id |
| `--workdir` | current dir | directory the session was started in; the CLI runs here |
| `--projects-dir` | `$KTJ_PROJECTS_DIR`, `$CLAUDE_CONFIG_DIR/projects`, `~/.claude/projects` | where session jsonl files live |
| `--openclaw-sessions`, `--session-key`, `--backend` | backend `claude-cli` | OpenClaw adapter, instead of `--session-id` |
| `--activity-field` | `updatedAt` | entry field re-checked as "last activity" before a swap |
| `--swap` | off | OpenClaw: swap the binding right after a verified roll |
| `--swap-manifest` | | OpenClaw: swap only, from an earlier manifest (no CLI calls) |
| `--rollback` | | OpenClaw: restore the old binding from a rollback entry |
| `--threshold` | 150000 | roll only at or above this many context tokens |
| `--budget-tokens` | 40000 | size of the re-injected hot window |
| `--idle-secs` | 600 | refuse if the session file changed this recently |
| `--timeout` | 600 | seconds per CLI call |
| `--cli` | `$KTJ_CLI` or `claude` | Claude Code CLI or a wrapper script |
| `--no-tools-args` | `--tools "" --strict-mcp-config` | args that disable tools and MCP while rolling; `''` if your wrapper rejects them |
| `--user-name`, `--assistant-name` | `User`, `Assistant` | speaker labels in the hot window |
| `--state-dir` | `$KTJ_STATE_DIR`, `$XDG_STATE_HOME/keep-the-jokes`, `~/.local/state/keep-the-jokes` | locks, slices, manifests, rollback entries, `rolling.log` |
| `--notes-dir` | off | also append a one-line result to `<dir>/YYYY-MM-DD.md` |
| `--dry-run` | | measure and extract; copy nothing, call no CLI |
| `--force` | | ignore `--threshold` |
| `--in-place-unsafe` | off | old behaviour: compact the live transcript (backup kept). Unsafe, see above |

For 1M-context models, larger values work well, for example `--threshold 400000 --budget-tokens 150000`.

`ktj-extract <session.jsonl> --print-stats` shows what a roll would keep, without changing anything. `--out hot.md` writes the hot window, `--tool-results` adds tool results clipped to 200 chars, `--max-turn-tokens` caps a single turn (default budget/4).

## Exit codes

| Code | Meaning | What to do |
|---|---|---|
| 0 | rolled (new id printed), swapped, or no roll needed | nothing |
| 2 | setup error (session not found, bad flags, binding fields disagree) | fix the flags or the store |
| 3 | busy (recent activity, process using the session, or lock held) | try later |
| 4 | compact failed on the copy | check the log; original and binding untouched |
| 5 | re-inject or verification failed on the copy | same; original and binding untouched |
| 6 | hot window over budget, aborted before compact | lower `--max-turn-tokens` or raise the budget |
| 7 | swap refused: snapshot stale or binding changed | nothing written; roll again |
| 8 | swap written but read-back failed | run `--rollback` with the printed entry |

With `--in-place-unsafe`, 4 and 5 mean the live transcript may be changed; the error message carries the restore command for the backup.

## Limitations

- **No safe unattended automation on OpenClaw 2026.6.35 yet.** The `agent_end` hook there is fire-and-forget, so it cannot hold back the next turn. A real automatic roll needs integration with the gateway's own turn admission, before it resolves the CLI binding. Cron jobs and external locks do not stop incoming turns. Until then, roll the copy any time, but swap only under supervision with input paused. `--swap` exists for setups where you control turn admission yourself.
- The `sessions.json` lock only excludes other `ktj-roll` runs, not OpenClaw's own writes. That is why input must be paused during the swap, and why you check the next reply.
- Only sessions driven with `claude -p --resume`. Not the API directly, not interactive windows, not other agents.
- The busy check's process scan reads `/proc` and works on Linux only. On macOS only the idle window protects you.
- Recall is checked by hand on a few sessions (see above), not benchmarked.
- Token counts in the extractor are estimates (3.5 chars per token); the before/after check uses the API usage records.
- Redaction is pattern based and best effort. Review what you re-inject if your sessions carry secrets.
- Each roll costs two extra CLI turns (compact + re-inject) on the copy.
- Not in v0.1: gravity weighting (keeping older turns that matter more than their age suggests). Planned for a later version.

## Prior art and credit

- [NodeNestor/claude-rolling-context](https://github.com/NodeNestor/claude-rolling-context) (MIT): rolling context for Claude Code through a proxy. Same idea, different place: it rewrites requests in flight, we work on a copy of the session file between turns with the stock CLI.
- OpenClaw session pruning: trims old tool results inside OpenClaw sessions.
- Context Mode: keeps bulky tool output out of the context window in the first place.

Built by NeoClawLabs: Martin (direction) with Kýma and Codex (AI collaborators).

MIT License, see `LICENSE`.

> Strip the junk. Keep the jokes.
