#!/usr/bin/env python3
"""Hot-window extractor for rolling compaction (stdlib only).

Reads a Claude Code session jsonl, takes the records after the last compact
boundary, and writes the most recent whole turns (verbatim text, tool calls as
one-line markers, secrets redacted) up to a token budget as markdown. A turn
larger than --max-turn-tokens (default budget/4) is cut in the middle with a
marker line, so the output stays within budget + header. The
result is re-injected after a native `/compact` (see roll.py).

    ktj-extract <session.jsonl> --budget-tokens 40000 --out hot.md
    ktj-extract <session.jsonl> --print-stats

Read-only on the session file.
"""
import argparse
import json
import re
import sys

CHARS_PER_TOKEN = 3.5
TOOL_RESULT_MAX = 200
MIN_TURN_BODY_CHARS = 200   # never cut a turn body shorter than this
MIN_MAX_TURN_TOKENS = 1000  # floor for the default --max-turn-tokens (budget/4)
HEADER_TOKENS_MAX = 80      # header + marker lines, allowed on top of --budget-tokens
TRUNC_MARKER = "[… {n} chars omitted by hotwindow (turn exceeded budget) …]"
DEFAULT_NAMES = {"user": "User", "assistant": "Assistant"}

# --- restore-block markers (shared with reinject.md) -------------------------
# The re-inject turn is RESTORE_PREAMBLE (`--print-preamble`) followed by hot.md.
# Changing these strings breaks parsing of restore turns written by older versions. hot.md starts with HOT_HEADER, then RESTORE_MARKER on line 2.
RESTORE_PREAMBLE = "Context restore after compaction, not a new request. Read and keep; reply only OK:"
RESTORE_MARKER = "<!-- hotwindow:restore v1 -->"
HOT_HEADER = "## Recent conversation (verbatim, restored after compaction)"
_PREAMBLE_KEY = "Context restore after compaction"
_MARKER_LINE = re.compile(r"^<!-- hotwindow:restore v\d+ -->[ \t]*$", re.M)
_EMBEDDED_TURN = re.compile(r"^\*\*(?P<name>[^*\n]{1,80})\*\* \((?P<ts>[^)\n]*)\): ?", re.M)
_HEADER_RANGE = re.compile(r"— from (?P<first>.+?) to (?P<last>.+?), \d+ turns")
_HEADER_COUNT = re.compile(r"^## Recent conversation \(verbatim[^\n]*?, (\d+) turns, ", re.M)
_OK_REPLY = re.compile(r"^\s*OK\.?\s*$", re.I)


def is_restore_text(text):
    """True for a re-inject turn: starts with the preamble or the hot.md header,
    or carries the machine marker line anywhere."""
    s = (text or "").lstrip()
    return (s.startswith(_PREAMBLE_KEY) or s.startswith(HOT_HEADER)
            or bool(_MARKER_LINE.search(s)))


def parse_restore(text, names, _depth=0):
    """Turn a restore block back into earlier verbatim turns, in order.
    Nested restore blocks (old files) are flattened, and the assistant OK that
    acknowledged a nested restore is dropped."""
    matches = list(_EMBEDDED_TURN.finditer(text))
    head = text[:matches[0].start()] if matches else text
    hr = _HEADER_RANGE.search(head)
    by_name = {v: k for k, v in names.items()}
    out, skip_ok, pass_through = [], False, 0
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[m.end():end].strip()
        name, ts = m.group("name"), m.group("ts").strip() or None
        role = by_name.get(name, "user")
        if is_restore_text(body):
            nested = parse_restore(body, names, _depth + 1) if _depth < 20 else []
            out.extend(nested)
            # Pre-fix files: the nested block's turns were split out as siblings
            # (line-anchored), so its OK comes after the header's N turns.
            nh = _HEADER_COUNT.search(body)
            pass_through = 0 if nested or not nh else int(nh.group(1))
            skip_ok = True
            continue
        if pass_through:
            pass_through -= 1
        elif skip_ok:
            skip_ok = False
            if role == "assistant" and _OK_REPLY.match(body):
                continue
        if body:
            out.append({"role": role, "name": name, "ts_first": ts, "ts_last": ts,
                        "chunks": [body], "restored": True})
    if out and hr:
        out[-1]["ts_last"] = hr.group("last")  # header carries the real end time
    return out

# --- redaction ---------------------------------------------------------------
# Best effort, pattern based. It catches common shapes (Bearer tokens, KEY=...,
# api_key: ..., PEM keys, ?token= in URLs) and text marked [private]. It is not
# a guarantee: review what you re-inject if your sessions carry secrets.
_RULES = [
    ("private-path", re.compile(r"(?:^|\s)/?memory/private/[^\s]*", re.I | re.M)),
    ("private-tag", re.compile(r"\[private\][\s\S]*?(?=\n\n|$)", re.I | re.M)),
    ("bearer", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]{8,}", re.I)),
    ("token-assignment", re.compile(
        r"\b(?:api[_-]?key|token|secret|password|passwd|pwd)\s*[:=]\s*['\"]?[^\s'\";,]{4,}", re.I)),
    ("env-secret", re.compile(r"\b[A-Z][A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASS|PWD|KEY)\b\s*=\s*[^\s]+")),
    ("pem", re.compile(r"-----BEGIN [^-]+ PRIVATE KEY-----[\s\S]*?-----END [^-]+ PRIVATE KEY-----")),
    ("url-password", re.compile(r"([?&](?:pw|password|token|key)=)[^&\s]+", re.I)),
]


def redact_secrets(text):
    hits = []
    for name, pattern in _RULES:
        def repl(m, name=name):
            hits.append(name)
            if name == "url-password":
                return f"{m.group(1)}[REDACTED:{name}]"
            return f"[REDACTED:{name}]"
        text = pattern.sub(repl, text)
    return text, hits


# --- OpenClaw metadata stripping --------------------------------------------
# A no-op for plain Claude Code sessions. OpenClaw channel turns look like:
#   Conversation info (untrusted metadata):\n```json\n{...}\n```\n\n
#   Sender (untrusted metadata):\n```json\n{...}\n```\n\n
#   Conversation context (untrusted, chronological, ...):\n#<one line per msg>\n...\n\n
#   <the actual new user text>
_META_JSON_BLOCK = re.compile(
    r"^[^\n]{0,80}\(untrusted metadata\):[ \t]*\n```json\n.*?\n```[ \t]*(?:\n|$)", re.S | re.M)
_CONTEXT_HEADER = re.compile(r"^Conversation context \(untrusted[^\n]*\):[ \t]*$", re.M)


def strip_openclaw_metadata(text):
    """Drop OpenClaw's untrusted-metadata JSON blocks and the replayed
    "Conversation context" block. Conservative: the context block ends at the
    first blank line and only lines starting with '#' are removed from it."""
    out = _META_JSON_BLOCK.sub("", text)
    m = _CONTEXT_HEADER.search(out)
    if m:
        before = out[:m.start()]
        lines = out[m.end():].split("\n")
        i = 1 if lines and lines[0] == "" else 0  # remainder of the header line
        while i < len(lines) and lines[i].startswith("#"):
            i += 1
        out = before + "\n".join(lines[i:])
    return out.strip()


# --- record parsing ----------------------------------------------------------
def is_boundary(rec):
    return rec.get("type") == "system" and rec.get("subtype") == "compact_boundary"


def load_records(path):
    recs, bad = [], 0
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                recs.append(json.loads(line))
            except json.JSONDecodeError:
                bad += 1
    return recs, bad


def after_last_boundary(recs):
    last = -1
    for i, r in enumerate(recs):
        if is_boundary(r):
            last = i
    return recs[last + 1:], last >= 0


def _tool_result_text(part):
    c = part.get("content")
    if isinstance(c, list):
        c = " ".join(p.get("text", "") for p in c if isinstance(p, dict) and p.get("type") == "text")
    c = re.sub(r"\s+", " ", str(c or "")).strip()
    return c[:TOOL_RESULT_MAX] + ("…" if len(c) > TOOL_RESULT_MAX else "")


_TASK_SUMMARY = re.compile(r"<summary>(.*?)</summary>", re.S)


def build_turns(recs, include_tool_results=False, names=None):
    """Group records into alternating turns. A user turn is real user text; tool
    results and background-task notifications belong to the assistant flow.
    A restore turn (re-injected hot.md) is expanded back into its embedded
    turns at its position, and the assistant's OK right after it is dropped."""
    names = names or dict(DEFAULT_NAMES)
    turns = []
    await_ok = False

    def add(role, ts, chunk):
        nonlocal await_ok
        if not chunk:
            return
        if await_ok:
            await_ok = False
            if role == "assistant" and _OK_REPLY.match(chunk):
                return
        if turns and turns[-1]["role"] == role and not turns[-1].get("restored"):
            t = turns[-1]
            t["chunks"].append(chunk)
            t["ts_last"] = ts or t["ts_last"]
        else:
            turns.append({"role": role, "ts_first": ts, "ts_last": ts, "chunks": [chunk]})

    for r in recs:
        typ = r.get("type")
        if typ not in ("user", "assistant") or r.get("isSidechain") or r.get("isCompactSummary"):
            continue
        ts = r.get("timestamp")
        content = (r.get("message") or {}).get("content")
        parts = [{"type": "text", "text": content}] if isinstance(content, str) else (content or [])
        for p in parts:
            if not isinstance(p, dict):
                continue
            pt = p.get("type")
            if pt == "thinking" or pt == "redacted_thinking":
                continue
            if typ == "assistant":
                if pt == "text" and p.get("text", "").strip():
                    add("assistant", ts, p["text"].strip())
                elif pt == "tool_use":
                    add("assistant", ts, f"[tool: {p.get('name', '?')}]")
                continue
            # user record
            if pt == "tool_result":
                if include_tool_results:
                    add("assistant", ts, f"[result: {_tool_result_text(p)}]")
                continue
            if pt != "text":
                continue
            raw = p.get("text", "")
            s = raw.lstrip()
            if s.startswith("<task-notification>"):
                m = _TASK_SUMMARY.search(raw)
                summ = re.sub(r"\s+", " ", m.group(1)).strip()[:TOOL_RESULT_MAX] if m else ""
                add("assistant", ts, f"[task-notification: {summ}]" if summ else "[task-notification]")
                continue
            if s.startswith("<system-reminder>") or r.get("isMeta"):
                continue
            text = strip_openclaw_metadata(raw)
            if is_restore_text(raw) or is_restore_text(text):
                turns.extend(parse_restore(raw, names))
                await_ok = True
                continue
            if text:
                add("user", ts, text)
    return turns


def render_turn(turn, names):
    # join consecutive one-line markers on one line, text blocks with blank lines
    out, markers = [], []
    for c in turn["chunks"]:
        if c.startswith("[") and "\n" not in c and (c.startswith("[tool:") or c.startswith("[result:")
                                                     or c.startswith("[task-notification")):
            markers.append(c)
            continue
        if markers:
            out.append(" ".join(markers))
            markers = []
        out.append(c)
    if markers:
        out.append(" ".join(markers))
    body, _ = redact_secrets("\n\n".join(out))
    name = turn.get("name") or names[turn["role"]]
    return f"**{name}** ({fmt_ts(turn['ts_first'])}): {body}"


def fmt_ts(ts):
    if not ts:
        return "?"
    m = re.match(r"(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}:\d{2})", ts)
    return f"{m.group(1)} {m.group(2)} UTC" if m else ts


def est_tokens(text):
    return int(len(text) / CHARS_PER_TOKEN + 0.5)


def cap_rendered(rendered, max_tokens):
    """Shorten a rendered turn in the middle so est_tokens(result) + 1 <= max_tokens.
    The "**Name** (ts): " prefix stays; the body keeps ~60% head and ~40% tail
    around an omission marker line. Bodies up to MIN_TURN_BODY_CHARS are never
    cut (so a degenerate budget can still be exceeded by a tiny newest turn)."""
    if est_tokens(rendered) + 1 <= max_tokens:
        return rendered, 0
    m = _EMBEDDED_TURN.match(rendered)
    prefix, body = (rendered[:m.end()], rendered[m.end():]) if m else ("", rendered)
    if len(body) <= MIN_TURN_BODY_CHARS:
        return rendered, 0
    limit = int((max_tokens - 1) * CHARS_PER_TOKEN)
    keep = limit - len(prefix) - len(TRUNC_MARKER.format(n=len(body))) - 2
    keep = max(MIN_TURN_BODY_CHARS, min(keep, len(body) - 1))
    while True:
        h = int(keep * 0.6)
        tl = keep - h
        omitted = len(body) - keep
        out = (prefix + body[:h].rstrip() + "\n" + TRUNC_MARKER.format(n=omitted) + "\n"
               + body[len(body) - tl:].lstrip())
        if est_tokens(out) + 1 <= max_tokens or keep <= MIN_TURN_BODY_CHARS:
            return out, omitted
        keep = max(MIN_TURN_BODY_CHARS, keep - 8)


def default_max_turn(budget_tokens):
    """budget/4, but never below MIN_MAX_TURN_TOKENS (tiny budgets keep whole turns;
    the budget itself still caps the newest turn)."""
    return max(budget_tokens // 4, MIN_MAX_TURN_TOKENS)


def select_hot_window(turns, budget_tokens, names, max_turn_tokens=None):
    """Walk backwards; keep turns while they fit. Every turn is first capped at
    max_turn_tokens (default budget/4) by cutting its middle. The newest turn is
    always kept, capped to fit the budget. An older turn that still doesn't fit
    after capping is dropped together with everything older (rolling window)."""
    if max_turn_tokens is None:
        max_turn_tokens = default_max_turn(budget_tokens)
    picked, used = [], 0
    for t in reversed(turns):
        rendered = render_turn(t, names)
        rendered, _ = cap_rendered(rendered, min(max_turn_tokens, budget_tokens))
        cost = est_tokens(rendered) + 1
        if picked and used + cost > budget_tokens:
            break
        picked.append((t, rendered))
        used += cost
    picked.reverse()
    return picked, used


def render_markdown(picked, used):
    if not picked:
        return f"{HOT_HEADER} — empty\n{RESTORE_MARKER}\n"
    first, last = picked[0][0]["ts_first"], picked[-1][0]["ts_last"]
    head = (f"{HOT_HEADER} — from {fmt_ts(first)} "
            f"to {fmt_ts(last)}, {len(picked)} turns, ~{used} tokens")
    return head + "\n" + RESTORE_MARKER + "\n\n" + "\n\n".join(r for _, r in picked) + "\n"


def context_estimate(recs):
    for r in reversed(recs):
        if r.get("type") == "assistant" and not r.get("isSidechain"):
            u = (r.get("message") or {}).get("usage")
            if u:
                return (u.get("input_tokens", 0) or 0) + (u.get("cache_read_input_tokens", 0) or 0) \
                    + (u.get("cache_creation_input_tokens", 0) or 0)
    return None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("session", nargs="?")
    ap.add_argument("--print-preamble", action="store_true",
                    help="print the re-inject preamble line and exit")
    ap.add_argument("--budget-tokens", type=int, default=40000)
    ap.add_argument("--max-turn-tokens", type=int, default=None,
                    help=f"cap for a single turn, middle cut with a marker "
                         f"(default: budget/4, min {MIN_MAX_TURN_TOKENS})")
    ap.add_argument("--out", help="output markdown file (default: stdout unless --print-stats only)")
    ap.add_argument("--print-stats", action="store_true")
    ap.add_argument("--user-name", default=DEFAULT_NAMES["user"],
                    help="speaker label for user turns (default: %(default)s)")
    ap.add_argument("--assistant-name", default=DEFAULT_NAMES["assistant"],
                    help="speaker label for assistant turns (default: %(default)s)")
    ap.add_argument("--tool-results", action="store_true", help=f"include tool results clipped to {TOOL_RESULT_MAX} chars")
    a = ap.parse_args(argv)
    if a.print_preamble:
        sys.stdout.write(RESTORE_PREAMBLE + "\n\n")
        return 0
    if not a.session:
        ap.error("session is required")

    recs, bad = load_records(a.session)
    tail, had_boundary = after_last_boundary(recs)
    names = {"user": a.user_name, "assistant": a.assistant_name}
    turns = build_turns(tail, include_tool_results=a.tool_results, names=names)
    picked, used = select_hot_window(turns, a.budget_tokens, names, a.max_turn_tokens)
    md = render_markdown(picked, used)
    out_tokens = est_tokens(md)
    within = out_tokens <= a.budget_tokens + HEADER_TOKENS_MAX
    if not within:
        print(f"warning: hot.md ~{out_tokens} tokens exceeds budget {a.budget_tokens} "
              f"+ header {HEADER_TOKENS_MAX}", file=sys.stderr)

    if a.out:
        with open(a.out, "w", encoding="utf-8") as fh:
            fh.write(md)
    elif not a.print_stats:
        sys.stdout.write(md)

    if a.print_stats:
        ctx = context_estimate(tail) or context_estimate(recs)
        print(f"records_total={len(recs)} malformed={bad}")
        print(f"compact_boundary={'yes' if had_boundary else 'no'} records_after_boundary={len(tail)}")
        restored = sum(1 for t in turns if t.get("restored"))
        restored_kept = sum(1 for t, _ in picked if t.get("restored"))
        print(f"turns_after_boundary={len(turns)} turns_kept={len(picked)} hot_tokens_est={used} budget={a.budget_tokens}")
        print(f"restored_turns={restored} restored_kept={restored_kept}")
        cut = sum(1 for _, r in picked if TRUNC_MARKER.split("{n}")[1] in r)
        mt = a.max_turn_tokens if a.max_turn_tokens is not None else default_max_turn(a.budget_tokens)
        print(f"turns_truncated={cut} max_turn_tokens={mt} output_tokens_est={out_tokens} "
              f"within_budget={'yes' if within else 'NO'} (budget + {HEADER_TOKENS_MAX} header)")
        print(f"real_context_est={ctx} (last assistant usage: input+cache_read+cache_creation)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
