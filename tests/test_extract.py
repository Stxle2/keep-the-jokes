"""Run from the project root: python3 -m unittest -v"""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from rolling_context import extract  # noqa: E402

META = (
    'Conversation info (untrusted metadata):\n```json\n{\n  "chat_id": "chat:1",\n'
    '  "message_id": "9"\n}\n```\n\n'
    'Sender (untrusted metadata):\n```json\n{\n  "name": "Ada L."\n}\n```\n\n'
    'Conversation context (untrusted, chronological, selected for current message):\n'
    '#1 Tue 2026-12-01 10:00:00 UTC Ada L.: OLD REPEATED MESSAGE\n'
    '#session:abc Tue 2026-12-01 10:00:05 UTC OpenClaw: OLD REPEATED REPLY\n\n'
)


def u(ts, content, **kw):
    return {"type": "user", "timestamp": ts, "message": {"role": "user", "content": content}, **kw}


def a(ts, parts):
    return {"type": "assistant", "timestamp": ts, "message": {"role": "assistant", "content": parts}}


def fixture():
    return [
        u("2026-12-01T09:00:00Z", "before boundary, must not appear"),
        a("2026-12-01T09:00:01Z", [{"type": "text", "text": "old reply, must not appear"}]),
        {"type": "system", "subtype": "compact_boundary", "timestamp": "2026-12-01T09:30:00Z"},
        u("2026-12-01T09:30:01Z", "This session is being continued... SUMMARY", isCompactSummary=True),
        u("2026-12-01T10:00:00Z", "first turn " + "x" * 700),                                  # T1 user
        a("2026-12-01T10:00:02Z", [{"type": "thinking", "thinking": "SECRET THOUGHTS"},
                                   {"type": "text", "text": "answer one " + "y" * 700}]),       # T2 asst
        u("2026-12-01T10:01:00Z", META + "fix it, my api_key=sk-test-not-a-real-key"),                 # T3 user
        a("2026-12-01T10:01:02Z", [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}]),
        u("2026-12-01T10:01:03Z", [{"type": "tool_result", "tool_use_id": "t1", "content": "R" * 500}]),
        a("2026-12-01T10:01:04Z", [{"type": "tool_use", "id": "t2", "name": "Read", "input": {}}]),
        u("2026-12-01T10:01:05Z", [{"type": "text", "text": "<task-notification>\n<summary>Agent done</summary>\n</task-notification>"}]),
        a("2026-12-01T10:01:06Z", [{"type": "text", "text": "Done. Bearer FAKEtoken0000 used."}]),  # T4 asst
        u("2026-12-01T10:02:00Z", "last question"),                                            # T5 user
        a("2026-12-01T10:02:01Z", [{"type": "text", "text": "last answer"}]),                  # T6 asst
    ]


class ExtractTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "s.jsonl")
        with open(self.path, "w") as fh:
            for r in fixture():
                fh.write(json.dumps(r) + "\n")
            fh.write("{not json\n")
        self.names = {"user": "Ada", "assistant": "Zoë"}

    def tearDown(self):
        self.dir.cleanup()

    def turns(self, **kw):
        recs, _ = extract.load_records(self.path)
        tail, had = extract.after_last_boundary(recs)
        self.assertTrue(had)
        return extract.build_turns(tail, **kw)

    def test_boundary_and_summary_skipped(self):
        md = extract.render_markdown(*extract.select_hot_window(self.turns(), 100000, self.names))
        self.assertNotIn("must not appear", md)
        self.assertNotIn("SUMMARY", md)
        self.assertEqual(len(self.turns()), 6)

    def test_budget_keeps_whole_turns(self):
        turns = self.turns()
        rendered = [extract.render_turn(t, self.names) for t in turns]
        costs = [extract.est_tokens(r) + 1 for r in rendered]
        budget = sum(costs[2:]) + costs[1] // 2  # T2 only half fits
        picked, used = extract.select_hot_window(turns, budget, self.names)
        self.assertEqual(len(picked), 4)
        self.assertEqual(picked[0][0]["role"], "user")
        self.assertIn("fix it", picked[0][1])
        self.assertLessEqual(used, budget)
        self.assertTrue(rendered[-1].endswith("last answer"))  # never cut mid-turn

    def test_newest_turn_kept_even_over_budget(self):
        picked, _ = extract.select_hot_window(self.turns(), 1, self.names)
        self.assertEqual(len(picked), 1)
        self.assertIn("last answer", picked[0][1])

    def test_metadata_stripped(self):
        t3 = self.turns()[2]
        self.assertEqual(t3["role"], "user")
        text = t3["chunks"][0]
        self.assertTrue(text.startswith("fix it"), text)
        for noise in ("untrusted", "OLD REPEATED", "chat_id", "```"):
            self.assertNotIn(noise, text)

    def test_strip_leaves_plain_text_alone(self):
        s = "hello\n\n#hashtag line stays\n```json\n{}\n```"
        self.assertEqual(extract.strip_openclaw_metadata(s), s)

    def test_redaction(self):
        md = extract.render_markdown(*extract.select_hot_window(self.turns(), 100000, self.names))
        self.assertNotIn("sk-test-not-a-real-key", md)
        self.assertNotIn("FAKEtoken0000", md)
        self.assertIn("[REDACTED:token-assignment]", md)
        self.assertIn("[REDACTED:bearer]", md)
        txt, hits = extract.redact_secrets("see https://x.io/a?pw=zzzz&b=1 and\nFOO_SECRET=abc")
        self.assertIn("?pw=[REDACTED:url-password]&b=1", txt)
        self.assertIn("env-secret", hits)

    def test_tool_markers_and_thinking(self):
        md = extract.render_markdown(*extract.select_hot_window(self.turns(), 100000, self.names))
        self.assertIn("[tool: Bash] [tool: Read] [task-notification: Agent done]", md)
        self.assertNotIn("SECRET THOUGHTS", md)
        self.assertNotIn("RRRR", md)  # tool results skipped by default
        md2 = extract.render_markdown(*extract.select_hot_window(self.turns(include_tool_results=True), 100000, self.names))
        self.assertIn("[result: " + "R" * 200 + "…]", md2)

    def test_header_and_names(self):
        md = extract.render_markdown(*extract.select_hot_window(self.turns(), 100000, self.names))
        first = md.splitlines()[0]
        self.assertTrue(first.startswith("## Recent conversation (verbatim, restored after compaction) — from 2026-12-01 10:00:00 UTC to 2026-12-01 10:02:01 UTC, 6 turns, ~"))
        self.assertIn("**Ada** (2026-12-01 10:02:00 UTC): last question", md)
        self.assertIn("**Zoë** (2026-12-01 10:02:01 UTC): last answer", md)

    def test_cli_stats_and_out(self):
        out = os.path.join(self.dir.name, "hot.md")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = extract.main([self.path, "--budget-tokens", "40000", "--out", out, "--print-stats",
                               "--user-name", "M", "--assistant-name", "K"])
        self.assertEqual(rc, 0)
        s = buf.getvalue()
        self.assertIn("records_total=14 malformed=1", s)
        self.assertIn("records_after_boundary=11", s)
        with open(out) as fh:
            self.assertIn("**M** (", fh.read())

    def test_default_names(self):
        self.assertEqual(extract.DEFAULT_NAMES, {"user": "User", "assistant": "Assistant"})
        md = extract.render_markdown(*extract.select_hot_window(
            extract.build_turns(extract.after_last_boundary(fixture())[0]), 100000, extract.DEFAULT_NAMES))
        self.assertIn("**User** (2026-12-01 10:02:00 UTC): last question", md)
        self.assertIn("**Assistant** (2026-12-01 10:02:01 UTC): last answer", md)

    def test_context_estimate(self):
        recs = [a("t", [{"type": "text", "text": "x"}])]
        recs[0]["message"]["usage"] = {"input_tokens": 2, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 5}
        self.assertEqual(extract.context_estimate(recs), 107)


NAMES = {"user": "Ada", "assistant": "Zoë"}


def hot_md(records, budget=100000):
    tail, _ = extract.after_last_boundary(records)
    return extract.render_markdown(*extract.select_hot_window(
        extract.build_turns(tail, names=NAMES), budget, NAMES))


def roll(records, hot, ts, new_records):
    """Append what a roll leaves in the jsonl: boundary, summary, restore turn
    (preamble + hot.md, as reinject.md step c sends it), the OK reply, new turns."""
    return records + [
        {"type": "system", "subtype": "compact_boundary", "timestamp": ts + ":00Z"},
        u(ts + ":01Z", "This session is being continued... SUMMARY", isCompactSummary=True),
        u(ts + ":02Z", extract.RESTORE_PREAMBLE + "\n\n" + hot),
        a(ts + ":03Z", [{"type": "text", "text": "OK"}]),
    ] + new_records


def new_turns(prefix, hour):
    return [
        u(f"2026-12-01T{hour}:00:00Z", f"{prefix} question A"),
        a(f"2026-12-01T{hour}:00:01Z", [{"type": "text", "text": f"{prefix} answer A\nsecond line"}]),
        u(f"2026-12-01T{hour}:01:00Z", f"{prefix} question B"),
    ]


class RollTest(unittest.TestCase):
    def setUp(self):
        self.roll1 = fixture()
        self.hot1 = hot_md(self.roll1)
        self.roll2 = roll(self.roll1, self.hot1, "2026-12-01T11:00", new_turns("R2", "12"))
        self.hot2 = hot_md(self.roll2)
        self.roll3 = roll(self.roll2, self.hot2, "2026-12-01T13:00", new_turns("R3", "14"))
        self.hot3 = hot_md(self.roll3)

    def speakers_and_heads(self, md):
        return [(m.group("name"), md[m.end():m.end() + 20])
                for m in extract._EMBEDDED_TURN.finditer(md)]

    def test_marker_in_header(self):
        lines = self.hot1.splitlines()
        self.assertTrue(lines[0].startswith(extract.HOT_HEADER))
        self.assertEqual(lines[1], extract.RESTORE_MARKER)
        self.assertTrue(extract.is_restore_text(self.hot1))
        self.assertTrue(extract.is_restore_text(extract.RESTORE_PREAMBLE + "\n\nx"))
        self.assertFalse(extract.is_restore_text("please read the Context restore notes"))

    def test_second_roll(self):
        md = self.hot2
        self.assertNotIn("Context restore", md)
        self.assertNotIn("SUMMARY", md)
        self.assertNotIn("\n**Zoë** (2026-12-01 11:00:03 UTC): OK", md)
        self.assertEqual(md.count(extract.RESTORE_MARKER), 1)
        sp = self.speakers_and_heads(md)
        self.assertEqual([n for n, _ in sp],
                         ["Ada", "Zoë", "Ada", "Zoë", "Ada", "Zoë", "Ada", "Zoë", "Ada"])
        for needle in ("first turn", "answer one", "fix it", "Done.", "last question", "last answer",
                       "R2 question A", "R2 answer A\nsecond line", "R2 question B"):
            self.assertEqual(md.count(needle), 1, needle)
        order = [md.index(n) for n in ("first turn", "last answer", "R2 question A", "R2 question B")]
        self.assertEqual(order, sorted(order))
        self.assertIn("**Ada** (2026-12-01 10:02:00 UTC): last question", md)
        first = md.splitlines()[0]
        self.assertIn("from 2026-12-01 10:00:00 UTC to 2026-12-01 12:01:00 UTC, 9 turns", first)

    def test_third_roll(self):
        md = self.hot3
        self.assertNotIn("Context restore", md)
        self.assertEqual(md.count(extract.RESTORE_MARKER), 1)
        self.assertNotIn("): OK", md)
        for needle in ("first turn", "last answer", "R2 question A", "R2 question B", "R3 question A", "R3 question B"):
            self.assertEqual(md.count(needle), 1, needle)
        order = [md.index(n) for n in ("first turn", "last answer", "R2 question A", "R2 question B",
                                       "R3 question A", "R3 question B")]
        self.assertEqual(order, sorted(order))
        self.assertIn("12 turns", md.splitlines()[0])
        self.assertIn("from 2026-12-01 10:00:00 UTC to 2026-12-01 14:01:00 UTC", md.splitlines()[0])
        # restored turns carry original speakers
        self.assertIn("**Zoë** (2026-12-01 12:00:01 UTC): R2 answer A\nsecond line", md)

    def test_budget_drops_oldest_restored(self):
        tail, _ = extract.after_last_boundary(self.roll3)
        turns = extract.build_turns(tail, names=NAMES)
        self.assertEqual(len(turns), 12)
        self.assertEqual(sum(1 for t in turns if t.get("restored")), 9)
        costs = [extract.est_tokens(extract.render_turn(t, NAMES)) + 1 for t in turns]
        budget = sum(costs[-5:])  # 3 new + 2 newest restored
        picked, used = extract.select_hot_window(turns, budget, NAMES)
        md = extract.render_markdown(picked, used)
        self.assertEqual(len(picked), 5)
        self.assertNotIn("first turn", md)
        self.assertNotIn("R2 question A", md)
        self.assertIn("R2 answer A", md)
        self.assertIn("R3 question B", md)
        self.assertTrue(md.splitlines()[0].startswith(extract.HOT_HEADER + " — from 2026-12-01 12:00:01 UTC"))

    def test_old_format_nested_restore_flattened(self):
        # buggy pre-fix hot.md: roll-1 restore rendered as a Ada turn, no marker
        old_hot1 = self.hot1.replace(extract.RESTORE_MARKER + "\n", "")
        bad = ("## Recent conversation (verbatim, restored after compaction) — from x to y, 3 turns, ~9 tokens\n\n"
               "**Ada** (2026-12-01 11:00:02 UTC): " + extract.RESTORE_PREAMBLE + "\n\n" + old_hot1 + "\n"
               "**Zoë** (2026-12-01 11:00:03 UTC): OK\n\n"
               "**Ada** (2026-12-01 12:00:00 UTC): R2 question A\n")
        recs = roll(self.roll1, bad, "2026-12-01T13:00", new_turns("R3", "14"))
        md = hot_md(recs)
        self.assertNotIn("Context restore", md)
        self.assertNotIn("): OK", md)
        self.assertEqual(md.count("last answer"), 1)
        self.assertEqual(md.count("R2 question A"), 1)
        self.assertIn("10 turns", md.splitlines()[0])

    def test_ok_kept_without_restore(self):
        recs = [u("2026-12-01T10:00:00Z", "say OK"), a("2026-12-01T10:00:01Z", [{"type": "text", "text": "OK"}])]
        self.assertEqual(len(extract.build_turns(recs, names=NAMES)), 2)

    def test_newest_turn_over_budget_is_cut(self):
        body = "HEADSTART " + "h" * 6000 + " MIDDLE-GONE " + "t" * 6000 + " TAILEND"
        recs = self.roll1 + [u("2026-12-01T15:00:00Z", "paste this"),
                             a("2026-12-01T15:00:01Z", [{"type": "text", "text": body}])]
        budget = 500
        tail, _ = extract.after_last_boundary(recs)
        picked, used = extract.select_hot_window(extract.build_turns(tail, names=NAMES), budget, NAMES,
                                                 max_turn_tokens=10000)
        md = extract.render_markdown(picked, used)
        self.assertLessEqual(used, budget)
        self.assertLessEqual(extract.est_tokens(md), budget + extract.HEADER_TOKENS_MAX)
        last = picked[-1][1]
        self.assertTrue(last.startswith("**Zoë** (2026-12-01 15:00:01 UTC): HEADSTART"), last[:60])
        self.assertTrue(last.endswith(" TAILEND"))
        self.assertRegex(last, r"\n\[… \d+ chars omitted by hotwindow \(turn exceeded budget\) …\]\n")
        self.assertNotIn("MIDDLE-GONE", last)
        head, tl = last.split("\n[…")[0], last.split("…]\n")[1]
        self.assertGreater(len(head), len(tl))  # ~60/40 split
        # CLI stats assert the budget
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        path = os.path.join(td.name, "s.jsonl")
        with open(path, "w") as fh:
            fh.write("\n".join(json.dumps(r) for r in recs) + "\n")
        buf = io.StringIO()
        with redirect_stdout(buf):
            extract.main([path, "--budget-tokens", str(budget), "--max-turn-tokens", "10000",
                          "--print-stats", "--out", path + ".md"])
        self.assertIn("within_budget=yes", buf.getvalue())
        self.assertIn("turns_truncated=1", buf.getvalue())

    def test_giant_middle_turn_capped(self):
        giant = "DOCSTART " + "d" * 20000 + " DOCEND"
        recs = self.roll1 + [u("2026-12-01T15:00:00Z", giant),
                             a("2026-12-01T15:00:01Z", [{"type": "text", "text": "read it"}])] + new_turns("R9", "16")
        tail, _ = extract.after_last_boundary(recs)
        turns = extract.build_turns(tail, names=NAMES)
        budget = 40000  # giant (~5.7k tokens) fits the budget but not the cap
        picked, used = extract.select_hot_window(turns, budget, NAMES, max_turn_tokens=1000)
        md = extract.render_markdown(picked, used)
        self.assertEqual(len(picked), len(turns))  # nothing crowded out
        g = [r for _, r in picked if "DOCSTART" in r][0]
        self.assertLessEqual(extract.est_tokens(g) + 1, 1000)
        self.assertTrue(g.endswith("DOCEND"))
        self.assertIn("chars omitted by hotwindow", g)
        order = [md.index(n) for n in ("last answer", "DOCSTART", "DOCEND", "R9 question A", "R9 question B")]
        self.assertEqual(order, sorted(order))
        # default cap = budget/4: an 8000 budget caps the giant at 2000
        p2, _ = extract.select_hot_window(turns, 8000, NAMES)
        g2 = [r for _, r in p2 if "DOCSTART" in r][0]
        self.assertLessEqual(extract.est_tokens(g2) + 1, 2000)
        self.assertGreater(extract.est_tokens(g2), 1900)
        # restored on the next roll: same speaker/ts, cap still applies, no double marker growth
        recs2 = roll(recs, md, "2026-12-01T17:00", new_turns("R10", "18"))
        tail2, _ = extract.after_last_boundary(recs2)
        p3, _ = extract.select_hot_window(extract.build_turns(tail2, names=NAMES), budget, NAMES,
                                          max_turn_tokens=1000)
        g3 = [r for t, r in p3 if "DOCSTART" in r][0]
        self.assertTrue(g3.startswith("**Ada** (2026-12-01 15:00:00 UTC): DOCSTART"))
        self.assertLessEqual(extract.est_tokens(g3) + 1, 1000)
        self.assertTrue(g3.endswith("DOCEND"))

    def test_restored_turn_capped(self):
        big = "RSTART " + "r" * 8000 + " REND"
        hot = extract.render_markdown(*extract.select_hot_window(
            [{"role": "user", "ts_first": "2026-12-01T15:00:00Z", "ts_last": "2026-12-01T15:00:00Z",
              "chunks": [big]}], 100000, NAMES, max_turn_tokens=100000))
        self.assertNotIn("omitted", hot)
        recs = roll(self.roll1, hot, "2026-12-01T17:00", new_turns("R11", "18"))
        tail, _ = extract.after_last_boundary(recs)
        turns = extract.build_turns(tail, names=NAMES)
        self.assertTrue(turns[0].get("restored"))
        picked, _ = extract.select_hot_window(turns, 2000, NAMES)
        r = picked[0][1]
        self.assertTrue(r.startswith("**Ada** (2026-12-01 15:00:00 UTC): RSTART"))
        self.assertTrue(r.endswith("REND"))
        self.assertIn("chars omitted by hotwindow", r)
        self.assertLessEqual(extract.est_tokens(r) + 1, extract.MIN_MAX_TURN_TOKENS)  # default cap floor

    def test_print_preamble(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(extract.main(["--print-preamble"]), 0)
        self.assertEqual(buf.getvalue(), extract.RESTORE_PREAMBLE + "\n\n")


if __name__ == "__main__":
    unittest.main()
