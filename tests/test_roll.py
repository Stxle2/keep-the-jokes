"""Run from the project root: python3 -m unittest -v
Uses a temp workdir, temp projects/state dirs, a temp sessions.json and a fake CLI.
Never touches a real session."""
import fcntl
import glob
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from rolling_context import roll  # noqa: E402

ROLL = os.path.join(ROOT, "rolling_context", "roll.py")
KEY = "agent:test:direct:1"
NO_TOOLS = ["--tools", "", "--strict-mcp-config"]

# The fake writes to <FAKE_PROJECT_DIR>/<resumed id>.jsonl, like the real CLI.
FAKE_CLI = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
sid = args[args.index("--resume") + 1]
target = os.path.join(os.environ["FAKE_PROJECT_DIR"], sid + ".jsonl")
prompt = sys.stdin.read()
with open(os.environ["FAKE_LOG"], "a") as fh:
    fh.write(json.dumps({"args": args, "cwd": os.getcwd(), "prompt": prompt[:80]}) + "\n")
if not os.path.exists(target):
    sys.stderr.write("No conversation found\n"); sys.exit(1)
compact = prompt.startswith("/compact")
if compact and os.environ.get("FAKE_TOUCH"):  # an incoming turn lands on the live transcript
    with open(os.environ["FAKE_TOUCH"], "a") as fh:
        fh.write(json.dumps({"type": "user", "message": {"role": "user", "content": "late msg"}}) + "\n")
if compact and os.environ.get("FAKE_COMPACT_EXIT"):
    with open(target, "a") as fh:
        fh.write(json.dumps({"type": "system", "subtype": "fake_partial"}) + "\n")
    sys.stderr.write("fake compact failure\n")
    sys.exit(int(os.environ["FAKE_COMPACT_EXIT"]))
def usage(n):
    return {"input_tokens": 1, "cache_read_input_tokens": n, "cache_creation_input_tokens": 0}
reply = os.environ.get("FAKE_REPLY", "OK")
with open(target, "a") as fh:
    if compact:
        if not os.environ.get("FAKE_NO_BOUNDARY"):
            fh.write(json.dumps({"type": "system", "subtype": "compact_boundary"}) + "\n")
        fh.write(json.dumps({"type": "user", "isCompactSummary": True,
                             "message": {"role": "user", "content": "SUMMARY of tool work"}}) + "\n")
    else:
        fh.write(json.dumps({"type": "user", "message": {"role": "user", "content": prompt}}) + "\n")
        ctx = int(os.environ.get("FAKE_CTX", "30000"))
        fh.write(json.dumps({"type": "assistant", "message": {"role": "assistant",
                             "content": [{"type": "text", "text": reply}], "usage": usage(ctx - 1)}}) + "\n")
print(json.dumps({"type": "result", "is_error": False, "result": reply if not compact else "done"}))
'''


def u(ts, text):
    return {"type": "user", "timestamp": ts, "message": {"role": "user", "content": text}}


def a(ts, text, ctx):
    return {"type": "assistant", "timestamp": ts, "message": {
        "role": "assistant", "content": [{"type": "text", "text": text}],
        "usage": {"input_tokens": 2, "cache_read_input_tokens": ctx - 2, "cache_creation_input_tokens": 0}}}


class RollTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.workdir = os.path.join(root, "work", "my_project")
        self.projects = os.path.join(root, "projects")
        self.state = os.path.join(root, "state")
        self.sid = str(uuid.uuid4())
        os.makedirs(self.workdir)
        self.pdir = os.path.join(self.projects, roll.project_dir_name(self.workdir))
        os.makedirs(self.pdir)
        self.jsonl = os.path.join(self.pdir, f"{self.sid}.jsonl")
        with open(self.jsonl, "w") as fh:
            for i in range(6):
                rec = u(f"2026-12-01T10:0{i}:00Z", f"question {i} " + "q" * 300)
                rec["sessionId"] = self.sid
                fh.write(json.dumps(rec) + "\n")
                rec = a(f"2026-12-01T10:0{i}:05Z", f"answer {i} " + "a" * 300, 500000)
                rec["sessionId"] = self.sid
                fh.write(json.dumps(rec) + "\n")
        self.set_age(3600)
        self.oc_sessions = os.path.join(root, "sessions.json")
        self.write_store({
            KEY: {"sessionId": "oc-1", "updatedAt": 1000,
                  "cliSessionIds": {"claude-cli": self.sid, "other": "keep-me"},
                  "cliSessionBindings": {"claude-cli": {"sessionId": self.sid, "authEpoch": 7, "model": "m"}}},
            "agent:test:nocli": {"sessionId": "y"}})
        self.cli = os.path.join(root, "fake-cli")
        with open(self.cli, "w") as fh:
            fh.write(FAKE_CLI)
        os.chmod(self.cli, 0o755)
        self.log = os.path.join(root, "cli.log")
        self.env = dict(os.environ, FAKE_PROJECT_DIR=self.pdir, FAKE_LOG=self.log)

    def tearDown(self):
        self.tmp.cleanup()

    # --- helpers
    def write_store(self, store):
        with open(self.oc_sessions, "w") as fh:
            json.dump(store, fh)

    def store(self):
        with open(self.oc_sessions) as fh:
            return json.load(fh)

    def bound(self, key=KEY, backend="claude-cli"):
        e = self.store()[key]
        return e["cliSessionIds"][backend], e["cliSessionBindings"][backend]["sessionId"]

    def set_age(self, secs):
        old = time.time() - secs
        os.utime(self.jsonl, (old, old))

    def oc(self, key=KEY):
        return ["--openclaw-sessions", self.oc_sessions, "--session-key", key]

    def run_roll(self, *extra, env=None, session=None):
        session = session if session is not None else ["--session-id", self.sid]
        cmd = [sys.executable, "-I", ROLL, *session, "--workdir", self.workdir,
               "--projects-dir", self.projects, "--state-dir", self.state, "--cli", self.cli,
               "--threshold", "400000", "--budget-tokens", "5000", *extra]
        return subprocess.run(cmd, capture_output=True, text=True, env=env or self.env, timeout=60)

    def run_raw(self, *args):
        cmd = [sys.executable, "-I", ROLL, "--state-dir", self.state, *args]
        return subprocess.run(cmd, capture_output=True, text=True, env=self.env, timeout=60)

    def cli_calls(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as fh:
            return [json.loads(line) for line in fh]

    def read(self, p):
        with open(p, "rb") as fh:
            return fh.read()

    def session_files(self):
        return sorted(os.listdir(self.pdir))

    def new_sid(self, out):
        lines = [ln for ln in out.splitlines() if ln.startswith("new_session_id=")]
        self.assertEqual(len(lines), 1, out)
        return lines[0].split("=", 1)[1]

    def manifest(self):
        m = glob.glob(os.path.join(self.state, "slices", "*", "manifest.json"))
        self.assertEqual(len(m), 1)
        return m[0]

    def rollback_entries(self):
        return glob.glob(os.path.join(self.state, "rollback", "*.json"))

    def backups(self):
        return glob.glob(os.path.join(self.state, "backups", "*.jsonl"))

    def rolling_log(self):
        with open(os.path.join(self.state, "rolling.log")) as fh:
            return fh.read()

    def assert_original_intact(self, before_bytes, before_store):
        self.assertEqual(self.read(self.jsonl), before_bytes)
        self.assertEqual(self.store(), before_store)
        self.assertEqual(self.session_files(), [f"{self.sid}.jsonl"])

    # --- guards
    def test_threshold_skip(self):
        r = self.run_roll("--threshold", "600000")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("no roll needed (500000 tokens", r.stdout)
        self.assertEqual(self.cli_calls(), [])
        self.assertEqual(self.session_files(), [f"{self.sid}.jsonl"])

    def test_busy_recent_mtime(self):
        self.set_age(120)  # inside the default 600 s idle window
        before = self.read(self.jsonl)
        r = self.run_roll()
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("busy, retry later", r.stderr)
        self.assertIn("<600s idle window", r.stderr)
        self.assertEqual(self.cli_calls(), [])
        self.assertEqual(self.read(self.jsonl), before)
        self.assertEqual(self.session_files(), [f"{self.sid}.jsonl"])

    def test_idle_window_configurable(self):
        self.set_age(120)
        r = self.run_roll("--idle-secs", "60")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(self.cli_calls()), 2)

    def test_lock_held(self):
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, f"roll.{self.sid}.lock"), "w") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            r = self.run_roll()
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn(".lock", r.stderr)
        self.assertEqual(self.cli_calls(), [])

    # --- copy-and-swap (default)
    def test_default_copy_leaves_original_untouched(self):
        notes = os.path.join(self.tmp.name, "notes")
        before, store_before = self.read(self.jsonl), self.store()
        r = self.run_roll("--notes-dir", notes, "--user-name", "Ada", "--assistant-name", "Zoë")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        new = self.new_sid(r.stdout)
        self.assertNotEqual(new, self.sid)
        self.assertIn("rolled copy 500000 -> 30000 tokens", r.stdout)
        self.assertEqual(self.read(self.jsonl), before)          # original byte-identical
        self.assertEqual(self.store(), store_before)
        self.assertEqual(self.session_files(), sorted([f"{self.sid}.jsonl", f"{new}.jsonl"]))
        copy = self.read(os.path.join(self.pdir, f"{new}.jsonl"))
        self.assertNotIn(self.sid.encode(), copy)                # id rewritten in the copy
        self.assertIn(new.encode(), copy)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.pdir, f"{new}.jsonl")).st_mode), 0o600)
        calls = self.cli_calls()
        self.assertEqual(len(calls), 2)
        for c in calls:
            self.assertEqual(c["args"], ["-p", "--resume", new, "--output-format", "json", *NO_TOOLS])
            self.assertEqual(os.path.realpath(c["cwd"]), os.path.realpath(self.workdir))
        self.assertTrue(calls[0]["prompt"].startswith("/compact Summarize ONLY tool work"))
        self.assertTrue(calls[1]["prompt"].startswith("Context restore after compaction"))
        hot = glob.glob(os.path.join(self.state, "slices", "*", "hot.md"))
        with open(hot[0], encoding="utf-8") as fh:
            self.assertIn("**Zoë** (2026-12-01 10:05:05 UTC): answer 5", fh.read())
        with open(self.manifest()) as fh:
            m = json.load(fh)
        self.assertEqual((m["source_sid"], m["new_sid"], m["openclaw"]), (self.sid, new, None))
        self.assertEqual(self.backups(), [])
        self.assertIn("exit=0", self.rolling_log())
        daily = glob.glob(os.path.join(notes, "????-??-??.md"))
        with open(daily[0], encoding="utf-8") as fh:
            self.assertIn("rolling compaction: 500000 → 30000 tokens, hot window", fh.read())

    def test_no_tools_args_configurable(self):
        r = self.run_roll("--no-tools-args", "")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(self.cli_calls()[0]["args"]), 5)

    def test_openclaw_without_swap_leaves_binding(self):
        before, store_before = self.read(self.jsonl), self.store()
        r = self.run_roll(session=self.oc())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.new_sid(r.stdout)
        self.assertEqual(self.store(), store_before)
        self.assertEqual(self.read(self.jsonl), before)
        self.assertIn(f"session={KEY}", self.rolling_log())

    def test_compact_failure_leaves_original_and_binding(self):
        before, store_before = self.read(self.jsonl), self.store()
        r = self.run_roll("--swap", session=self.oc(), env=dict(self.env, FAKE_COMPACT_EXIT="1"))
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertIn("compact failed on the copy", r.stderr)
        self.assertIn("original transcript and binding untouched", r.stderr)
        self.assertEqual(len(self.cli_calls()), 1)  # no re-inject
        self.assert_original_intact(before, store_before)
        self.assertEqual(len(glob.glob(os.path.join(self.state, "slices", "*", "copy.failed.jsonl"))), 1)
        self.assertEqual(self.rollback_entries(), [])
        self.assertIn("exit=4", self.rolling_log())

    def test_compact_without_boundary_aborts(self):
        before, store_before = self.read(self.jsonl), self.store()
        r = self.run_roll("--swap", session=self.oc(), env=dict(self.env, FAKE_NO_BOUNDARY="1"))
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertIn("no new compact_boundary", r.stderr)
        self.assertEqual(len(self.cli_calls()), 1)
        self.assert_original_intact(before, store_before)

    def test_reinject_failure_leaves_original_and_binding(self):
        before, store_before = self.read(self.jsonl), self.store()
        r = self.run_roll("--swap", session=self.oc(), env=dict(self.env, FAKE_REPLY="Sure, what next?"))
        self.assertEqual(r.returncode, 5, r.stdout + r.stderr)
        self.assertIn("re-inject failed on the copy", r.stderr)
        self.assert_original_intact(before, store_before)
        self.assertNotIn("new_session_id=", r.stdout)

    def test_reply_must_be_exactly_ok(self):
        for reply, code in (("OK, got it, and also...", 5), ("OK.", 0)):
            with self.subTest(reply=reply):
                r = self.run_roll(env=dict(self.env, FAKE_REPLY=reply))
                self.assertEqual(r.returncode, code, r.stdout + r.stderr)

    def test_context_must_drop(self):
        before, store_before = self.read(self.jsonl), self.store()
        r = self.run_roll("--swap", session=self.oc(), env=dict(self.env, FAKE_CTX="600000"))
        self.assertEqual(r.returncode, 5, r.stdout + r.stderr)
        self.assertIn("context not lower", r.stderr)
        self.assert_original_intact(before, store_before)

    def test_over_budget_aborts_before_compact(self):
        before = self.read(self.jsonl)
        r = self.run_roll("--budget-tokens", "1")
        self.assertEqual(r.returncode, 6, r.stdout + r.stderr)
        self.assertIn("over budget", r.stderr)
        self.assertEqual(self.cli_calls(), [])
        self.assertEqual(self.read(self.jsonl), before)
        self.assertEqual(self.session_files(), [f"{self.sid}.jsonl"])

    def test_dry_run(self):
        before = self.read(self.jsonl)
        r = self.run_roll("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("would copy", r.stdout)
        self.assertIn("within_budget=yes", r.stdout)
        self.assertEqual(self.cli_calls(), [])
        self.assertEqual(self.read(self.jsonl), before)
        self.assertEqual(self.session_files(), [f"{self.sid}.jsonl"])
        self.assertEqual(len(glob.glob(os.path.join(self.state, "slices", "*", "hot.md"))), 1)
        self.assertFalse(os.path.exists(os.path.join(self.state, "rolling.log")))

    # --- OpenClaw swap
    def test_swap_updates_both_fields_together(self):
        before = self.read(self.jsonl)
        r = self.run_roll("--swap", session=self.oc())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        new = self.new_sid(r.stdout)
        self.assertIn("swap ok", r.stdout)
        self.assertEqual(self.bound(), (new, new))
        e = self.store()[KEY]
        self.assertEqual(e["cliSessionBindings"]["claude-cli"]["authEpoch"], 7)  # metadata kept
        self.assertEqual(e["cliSessionIds"]["other"], "keep-me")
        self.assertEqual((e["sessionId"], e["updatedAt"]), ("oc-1", 1000))
        self.assertIn("agent:test:nocli", self.store())
        self.assertEqual(self.read(self.jsonl), before)  # old transcript kept for rollback
        rb = self.rollback_entries()
        self.assertEqual(len(rb), 1)
        self.assertEqual(stat.S_IMODE(os.stat(rb[0]).st_mode), 0o600)
        with open(rb[0]) as fh:
            entry = json.load(fh)
        self.assertEqual((entry["old_sid"], entry["new_sid"]), (self.sid, new))

    def test_stale_snapshot_aborts_swap(self):
        # an incoming turn appends to the live transcript while the copy is compacted
        r = self.run_roll("--swap", session=self.oc(), env=dict(self.env, FAKE_TOUCH=self.jsonl))
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        self.assertIn("source transcript changed since the snapshot", r.stderr)
        self.assertEqual(self.bound(), (self.sid, self.sid))
        self.assertEqual(self.rollback_entries(), [])

    def test_swap_manifest_then_rollback(self):
        r = self.run_roll(session=self.oc())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        new = self.new_sid(r.stdout)
        self.assertEqual(self.bound(), (self.sid, self.sid))
        r = self.run_raw("--swap-manifest", self.manifest())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.bound(), (new, new))
        r = self.run_raw("--rollback", self.rollback_entries()[0])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.bound(), (self.sid, self.sid))
        self.assertEqual(self.store()[KEY]["cliSessionBindings"]["claude-cli"]["authEpoch"], 7)
        r = self.run_raw("--rollback", self.rollback_entries()[0])  # second time: refused
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)

    def test_swap_manifest_stale_source(self):
        r = self.run_roll(session=self.oc())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(self.jsonl, "a") as fh:
            fh.write(json.dumps(u("2026-12-01T11:00:00Z", "new turn")) + "\n")
        self.set_age(3600)
        r = self.run_raw("--swap-manifest", self.manifest())
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        self.assertEqual(self.bound(), (self.sid, self.sid))

    def test_swap_manifest_activity_changed(self):
        r = self.run_roll(session=self.oc())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        s = self.store()
        s[KEY]["updatedAt"] = 2000
        self.write_store(s)
        r = self.run_raw("--swap-manifest", self.manifest())
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        self.assertIn("last activity (updatedAt) changed", r.stderr)
        self.assertEqual(self.bound(), (self.sid, self.sid))
        self.assertEqual(self.rollback_entries(), [])

    def test_swap_refused_when_binding_moved(self):
        r = self.run_roll(session=self.oc())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        s = self.store()
        s[KEY]["cliSessionBindings"]["claude-cli"]["sessionId"] = "someone-else"
        self.write_store(s)
        r = self.run_raw("--swap-manifest", self.manifest())
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        self.assertEqual(self.store(), s)

    def test_swap_refused_without_bindings_field(self):
        s = self.store()
        del s[KEY]["cliSessionBindings"]
        self.write_store(s)
        r = self.run_roll("--swap", session=self.oc())
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        self.assertIn("lacks cliSessionIds/cliSessionBindings", r.stderr)
        self.assertEqual(self.store(), s)

    def test_disagreeing_binding_fields_refused(self):
        s = self.store()
        s[KEY]["cliSessionBindings"]["claude-cli"]["sessionId"] = str(uuid.uuid4())
        self.write_store(s)
        r = self.run_roll("--dry-run", session=self.oc())
        self.assertEqual(r.returncode, 2)
        self.assertIn("disagree", r.stderr)

    def test_swap_needs_openclaw(self):
        r = self.run_roll("--swap")
        self.assertEqual(r.returncode, 2)
        self.assertIn("--swap needs the OpenClaw adapter", r.stderr)
        self.assertEqual(self.cli_calls(), [])

    def test_openclaw_missing_backend_id(self):
        r = self.run_roll("--dry-run", session=self.oc("agent:test:nocli"))
        self.assertEqual(r.returncode, 2)
        self.assertIn("no cliSessionIds", r.stderr)
        r = self.run_roll("--dry-run", session=[*self.oc(), "--backend", "nope"])
        self.assertEqual(r.returncode, 2)

    # --- in-place (unsafe, opt-in)
    def test_in_place_unsafe(self):
        before = self.read(self.jsonl)
        r = self.run_roll("--in-place-unsafe")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("WARNING", r.stdout)
        self.assertIn("rolled in place 500000 -> 30000 tokens", r.stdout)
        self.assertEqual(self.session_files(), [f"{self.sid}.jsonl"])
        self.assertTrue(self.read(self.jsonl).startswith(before))
        b = self.backups()
        self.assertEqual(len(b), 1)
        self.assertEqual(self.read(b[0]), before)
        self.assertEqual(stat.S_IMODE(os.stat(b[0]).st_mode), 0o600)
        self.assertEqual(self.cli_calls()[0]["args"][2], self.sid)

    def test_in_place_reinject_failure(self):
        r = self.run_roll("--in-place-unsafe", env=dict(self.env, FAKE_REPLY="Sure, what next?"))
        self.assertEqual(r.returncode, 5, r.stdout + r.stderr)
        self.assertIn("RE-INJECT FAILED", r.stderr)
        self.assertIn("cp -p ", r.stderr)

    def test_in_place_backups_pruned_to_ten(self):
        bdir = os.path.join(self.state, "backups")
        os.makedirs(bdir)
        for i in range(12):
            open(os.path.join(bdir, f"{self.sid}.20260101T0000{i:02d}Z.jsonl"), "w").close()
        r = self.run_roll("--in-place-unsafe", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.backups()), 10)

    def test_swap_with_in_place_refused(self):
        r = self.run_roll("--in-place-unsafe", "--swap", session=self.oc())
        self.assertEqual(r.returncode, 2)

    # --- setup
    def test_setup_errors(self):
        r = self.run_roll(session=[])
        self.assertEqual(r.returncode, 2)
        self.assertIn("need --session-id", r.stderr)
        r = self.run_roll(session=["--session-id", "../../etc/passwd"])
        self.assertEqual(r.returncode, 2)
        self.assertIn("not a session id", r.stderr)
        cmd = [sys.executable, "-I", ROLL, "--session-id", self.sid, "--workdir", self.tmp.name,
               "--projects-dir", self.projects, "--state-dir", self.state, "--cli", self.cli]
        r = subprocess.run(cmd, capture_output=True, text=True, env=self.env, timeout=60)
        self.assertEqual(r.returncode, 2)
        self.assertIn("pass the --workdir", r.stderr)

    def test_project_dir_name(self):
        self.assertEqual(roll.project_dir_name("/home/me/my_app"), "-home-me-my-app")
        self.assertEqual(roll.project_dir_name("/srv/apps/__lib/My.Proj"), "-srv-apps---lib-My-Proj")


if __name__ == "__main__":
    unittest.main(verbosity=2)
