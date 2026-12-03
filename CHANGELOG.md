# Changelog

## 0.1.0 (unreleased)

First public version.

- `ktj-extract`: hot-window extractor for Claude Code session jsonl. Verbatim user and assistant text after the last compact boundary, tool calls as one-line markers, thinking dropped, secrets redacted, oversized turns cut in the middle, rolling window across repeated restores.
- `ktj-roll`: copy-and-swap orchestrator. The original transcript is never written. Measure, threshold, busy guard (idle window, default 600 s, plus a process scan on Linux), per-session lock, snapshot with SHA-256, copy under a fresh session id (id rewritten in the copy only), extract the hot window from the copy, native `/compact` and re-inject on the copy with tools and MCP disabled, verification (new compact_boundary, exact `OK`, lower measured context), prints `new_session_id=` and writes a manifest.
- OpenClaw adapter (`--openclaw-sessions`, `--session-key`, `--backend`): reads the binding, refuses if `cliSessionIds` and `cliSessionBindings` disagree. `--swap` / `--swap-manifest` re-check source SHA-256, entry session id, last activity and both binding fields, write a rollback entry, update both fields together atomically and read them back. `--rollback` restores the old binding.
- `--in-place-unsafe`: the old in-place mode (compact the live transcript, backup kept), opt-in only.
- Exit codes 0/2/3/4/5/6/7/8; in copy mode, failures before the swap leave the original transcript and binding untouched.
- Session lookup by `--session-id` and `--workdir`.
- Stdlib only, Python 3.9+.
- Known limits: no safe unattended automation on OpenClaw 2026.6.35 (needs turn-admission integration); `claude -p --resume` sessions only; process scan Linux only. Gravity weighting is planned, not included.
