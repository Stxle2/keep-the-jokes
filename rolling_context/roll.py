#!/usr/bin/env python3
"""Rolling compaction for a Claude Code CLI session (stdlib only).

    ktj-roll --session-id <uuid> --workdir <project dir> [--dry-run] [--force]
    ktj-roll --openclaw-sessions <sessions.json> --session-key <key> --workdir <dir> [--swap]
    ktj-roll --openclaw-sessions <sessions.json> --session-key <key> --swap-manifest <manifest.json>
    ktj-roll --rollback <rollback.json>

Default mode is copy-and-swap. The original transcript is never written:

  1. resolve the session jsonl, measure the real context, skip below --threshold
  2. refuse while a turn may be running (idle window + process scan), take a lock
  3. snapshot: read the source once, record its SHA-256 (and, for OpenClaw, the
     entry's session id, last activity and binding)
  4. copy it under a fresh UUID in the same project dir, rewriting the session id
     in the copy only
  5. extract the hot window from the copy (extract.py)
  6. resume ONLY the copy with tools disabled, native /compact, require a new
     compact_boundary; re-inject the hot window, require an exact "OK" and a lower
     measured context
  7. print the verified new session id and write a manifest

The caller then points its own binding at the new id. For OpenClaw, --swap (same
run) or --swap-manifest (later, after you paused input) does it: re-check source
SHA-256, entry session id, last activity and both binding fields, write a rollback
entry, change cliSessionIds[backend] and cliSessionBindings[backend].sessionId
together, read back. The old transcript stays untouched as the rollback target.

--in-place-unsafe keeps the old behaviour (compact and re-inject the live
transcript). An incoming turn can collide with it, and a failed re-inject leaves
the session compacted without its hot window. Do not use it unattended.

Exit codes: 0 ok / no roll needed, 2 setup error, 3 busy, 4 compact failed,
5 re-inject or verification failed, 6 hot window over budget (aborted before
compact), 7 swap refused (stale snapshot or binding changed; nothing written),
8 swap written but read-back failed (use the rollback entry).
In copy mode, 4/5/6 leave the original transcript and binding untouched.
"""
import argparse
import contextlib
import datetime
import fcntl
import glob
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

if __package__ in (None, ""):  # run as a plain script: make the package importable
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from rolling_context import NAME, extract  # noqa: E402

DEFAULT_IDLE_SECS = 600
DEFAULT_THRESHOLD = 150000
DEFAULT_BUDGET = 40000
DEFAULT_TIMEOUT = 600
DEFAULT_BACKEND = "claude-cli"
DEFAULT_ACTIVITY_FIELD = "updatedAt"
# no built-in tools, no MCP servers while the copy is compacted and re-injected
DEFAULT_NO_TOOLS_ARGS = '--tools "" --strict-mcp-config'
KEEP_BACKUPS = 10
COMPACT_PROMPT = ("/compact Summarize ONLY tool work and file contents (what was done, results, paths). "
                  "Keep names, dates, decisions and open tasks verbatim. "
                  "The conversation itself will be restored verbatim right after this.")
SID_RE = re.compile(r"[0-9a-fA-F-]{8,64}")
EXACT_OK = re.compile(r"^\s*OK[.!]?\s*$")
MANIFEST_VERSION = 1

(EXIT_OK, EXIT_SETUP, EXIT_BUSY, EXIT_COMPACT, EXIT_REINJECT, EXIT_BUDGET,
 EXIT_SWAP_REFUSED, EXIT_SWAP_VERIFY) = 0, 2, 3, 4, 5, 6, 7, 8


class Abort(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code, self.msg = code, msg


def default_projects_dir():
    if os.environ.get("KTJ_PROJECTS_DIR"):
        return os.environ["KTJ_PROJECTS_DIR"]
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join("~", ".claude")
    return os.path.expanduser(os.path.join(base, "projects"))


def default_state_dir():
    if os.environ.get("KTJ_STATE_DIR"):
        return os.environ["KTJ_STATE_DIR"]
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser(os.path.join("~", ".local", "state"))
    return os.path.join(base, NAME)


def project_dir_name(path):
    """Claude Code's project dir name: every non-alphanumeric char of the absolute
    working directory becomes '-' (/home/me/my_app -> -home-me-my-app)."""
    return re.sub(r"[^A-Za-z0-9]", "-", os.path.abspath(path))


def utc_stamp():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def write_private(path, data, excl=False):
    flags = os.O_WRONLY | os.O_CREAT | (os.O_EXCL if excl else os.O_TRUNC)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "wb" if isinstance(data, bytes) else "w") as fh:
        fh.write(data)
    os.chmod(path, 0o600)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# --- OpenClaw session store ----------------------------------------------------
def load_store(sessions_file):
    try:
        with open(sessions_file, encoding="utf-8") as fh:
            store = json.load(fh)
    except (OSError, ValueError) as e:
        raise Abort(EXIT_SETUP, f"cannot read {sessions_file}: {e}")
    if not isinstance(store, dict):
        raise Abort(EXIT_SETUP, f"{sessions_file} is not a JSON object")
    return store


def get_entry(store, key, sessions_file):
    entry = store.get(key)
    if not isinstance(entry, dict):
        raise Abort(EXIT_SETUP, f"session key {key!r} not in {sessions_file}")
    return entry


def binding_ids(entry, backend):
    """(cliSessionIds[backend], cliSessionBindings[backend].sessionId); None where missing."""
    ids = entry.get("cliSessionIds")
    a = ids.get(backend) if isinstance(ids, dict) else None
    b = entry.get("cliSessionBindings")
    b = b.get(backend) if isinstance(b, dict) else None
    b = b.get("sessionId") if isinstance(b, dict) else None
    return (str(a) if a else None), (str(b) if b else None)


def sid_from_openclaw(sessions_file, key, backend):
    """Optional adapter: read the Claude session id OpenClaw stores for a session key."""
    entry = get_entry(load_store(sessions_file), key, sessions_file)
    sid, bound = binding_ids(entry, backend)
    if not sid:
        raise Abort(EXIT_SETUP, f"no cliSessionIds[{backend!r}] for {key!r} (got {sid!r})")
    if bound and bound != sid:
        raise Abort(EXIT_SETUP, f"cliSessionIds[{backend!r}] and cliSessionBindings[{backend!r}].sessionId "
                                f"disagree for {key!r}; fix the store before rolling")
    return sid


def openclaw_snapshot(a, sid):
    entry = get_entry(load_store(a.openclaw_sessions), a.session_key, a.openclaw_sessions)
    return {"sessions_file": a.openclaw_sessions, "session_key": a.session_key, "backend": a.backend,
            "entry_session_id": entry.get("sessionId"), "activity_field": a.activity_field,
            "activity": entry.get(a.activity_field), "bound_sid": sid}


@contextlib.contextmanager
def store_lock(sessions_file):
    """Excludes other ktj runs only. OpenClaw's own store writes are not covered:
    pause input before a swap (see README)."""
    lf = open(sessions_file + ".ktj.lock", "w")
    try:
        fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lf.close()
        raise Abort(EXIT_BUSY, f"busy, another ktj run holds {sessions_file}.ktj.lock")
    try:
        yield
    finally:
        fcntl.flock(lf, fcntl.LOCK_UN)
        lf.close()


def write_store_atomic(sessions_file, store):
    d = os.path.dirname(os.path.abspath(sessions_file))
    mode = stat_mode(sessions_file)
    fd, tmp = tempfile.mkstemp(prefix=".sessions.", suffix=".ktj.tmp", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(store, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, sessions_file)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


def stat_mode(path):
    return os.stat(path).st_mode & 0o7777


def set_binding(entry, backend, sid, binding=None):
    """Change both binding fields together; keep the binding's other metadata."""
    entry["cliSessionIds"][backend] = sid
    b = dict(binding if binding is not None else entry["cliSessionBindings"][backend])
    b["sessionId"] = sid
    entry["cliSessionBindings"][backend] = b


def swap_binding(m, state_dir, say, idle_secs=0):
    """Point the OpenClaw binding from m['source_sid'] to m['new_sid'] after re-checking
    the snapshot. Returns the rollback entry path."""
    oc = m.get("openclaw")
    if not oc:
        raise Abort(EXIT_SETUP, "manifest has no OpenClaw snapshot; swap needs the OpenClaw adapter")
    old, new, src = m["source_sid"], m["new_sid"], m["source_jsonl"]
    if not os.path.isfile(m["new_jsonl"]):
        raise Abort(EXIT_SWAP_REFUSED, f"swap refused: rolled copy missing: {m['new_jsonl']}")
    if not os.path.isfile(src) or sha256_file(src) != m["source_sha256"]:
        raise Abort(EXIT_SWAP_REFUSED, "swap refused: source transcript changed since the snapshot "
                                       "(a turn ran during the roll); roll again")
    reason = busy_reason(src, old, idle_secs)
    if reason:
        raise Abort(EXIT_BUSY, f"swap refused, busy ({reason})")

    sf, key, backend = oc["sessions_file"], oc["session_key"], oc["backend"]
    with store_lock(sf):
        store = load_store(sf)
        entry = get_entry(store, key, sf)
        problems = []
        if entry.get("sessionId") != oc["entry_session_id"]:
            problems.append("entry sessionId changed")
        if entry.get(oc["activity_field"]) != oc["activity"]:
            problems.append(f"last activity ({oc['activity_field']}) changed")
        ids = entry.get("cliSessionIds")
        bindings = entry.get("cliSessionBindings")
        if not (isinstance(ids, dict) and isinstance(bindings, dict) and isinstance(bindings.get(backend), dict)):
            problems.append(f"entry lacks cliSessionIds/cliSessionBindings[{backend!r}]")
        elif binding_ids(entry, backend) != (old, old):
            problems.append(f"binding is no longer {old} in both fields (now {binding_ids(entry, backend)})")
        if problems:
            raise Abort(EXIT_SWAP_REFUSED, "swap refused, nothing written: " + "; ".join(problems))

        rdir = os.path.join(state_dir, "rollback")
        os.makedirs(rdir, mode=0o700, exist_ok=True)
        rb = {"version": MANIFEST_VERSION, "created": utc_stamp(), "sessions_file": sf, "session_key": key,
              "backend": backend, "old_sid": old, "new_sid": new,
              "old_binding": bindings[backend], "manifest": m.get("manifest_path")}
        rb_path = os.path.join(rdir, f"{old}.{rb['created']}.json")
        write_private(rb_path, json.dumps(rb, indent=2), excl=True)

        set_binding(entry, backend, new)
        write_store_atomic(sf, store)
        back = binding_ids(get_entry(load_store(sf), key, sf), backend)
    if back != (new, new):
        raise Abort(EXIT_SWAP_VERIFY, f"swap written but read-back shows {back}, expected {new} twice; "
                                      f"roll back with: ktj-roll --rollback {rb_path}")
    say(f"swap ok: {key} [{backend}] {old} -> {new} (both fields, read back); rollback entry {rb_path}")
    return rb_path


def rollback_binding(rb_path, say):
    try:
        with open(rb_path, encoding="utf-8") as fh:
            rb = json.load(fh)
    except (OSError, ValueError) as e:
        raise Abort(EXIT_SETUP, f"cannot read rollback entry {rb_path}: {e}")
    sf, key, backend, old, new = rb["sessions_file"], rb["session_key"], rb["backend"], rb["old_sid"], rb["new_sid"]
    with store_lock(sf):
        store = load_store(sf)
        entry = get_entry(store, key, sf)
        if binding_ids(entry, backend) != (new, new):
            raise Abort(EXIT_SWAP_REFUSED, f"rollback refused, binding is {binding_ids(entry, backend)}, "
                                           f"not {new} in both fields; nothing written")
        set_binding(entry, backend, old, binding=rb["old_binding"])
        write_store_atomic(sf, store)
        back = binding_ids(get_entry(load_store(sf), key, sf), backend)
    if back != (old, old):
        raise Abort(EXIT_SWAP_VERIFY, f"rollback written but read-back shows {back}")
    say(f"rollback ok: {key} [{backend}] {new} -> {old}")


# --- session file ----------------------------------------------------------------
def resolve_session(a):
    if a.session_id:
        sid = a.session_id
    elif a.openclaw_sessions and a.session_key:
        sid = sid_from_openclaw(a.openclaw_sessions, a.session_key, a.backend)
    else:
        raise Abort(EXIT_SETUP, "need --session-id, or --openclaw-sessions with --session-key")
    if not SID_RE.fullmatch(sid):
        raise Abort(EXIT_SETUP, f"not a session id: {sid!r}")
    jsonl = os.path.join(a.projects_dir, project_dir_name(a.workdir), f"{sid}.jsonl")
    if not os.path.isfile(jsonl):
        elsewhere = glob.glob(os.path.join(glob.escape(a.projects_dir), "*", f"{sid}.jsonl"))
        hint = (f"; found under {os.path.dirname(elsewhere[0])}, pass the --workdir that session "
                f"was started in" if elsewhere else "")
        raise Abort(EXIT_SETUP, f"session jsonl missing: {jsonl}{hint}")
    return sid, jsonl


def measure(jsonl):
    """(real context tokens or None, compact_boundary count)."""
    recs, _ = extract.load_records(jsonl)
    tail, _ = extract.after_last_boundary(recs)
    ctx = extract.context_estimate(tail) or extract.context_estimate(recs)
    return ctx, sum(1 for r in recs if extract.is_boundary(r))


def busy_reason(jsonl, sid, idle_secs, now=None):
    """A reason string if the session may be in use, else None. The jsonl mtime
    covers interactive sessions; the /proc scan (Linux only) catches `--resume <sid>`
    processes that are thinking without writing."""
    age = (now or time.time()) - os.stat(jsonl).st_mtime
    if age < idle_secs:
        return f"jsonl modified {age:.0f}s ago (<{idle_secs}s idle window)"
    needle, me = sid.encode(), os.getpid()
    for p in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            pid = int(p.split("/")[2])
            if pid == me:
                continue
            with open(p, "rb") as fh:
                if needle in fh.read():
                    return f"pid {pid} has the session id on its command line"
        except (OSError, ValueError):
            continue
    return None


def prune(pattern, keep):
    files = sorted(glob.glob(pattern))
    for old in files[:-keep] if keep > 0 else files:
        if os.path.isdir(old):
            shutil.rmtree(old, ignore_errors=True)
        else:
            with contextlib.suppress(OSError):
                os.remove(old)


def backup(jsonl, sid, state_dir, stamp):
    bdir = os.path.join(state_dir, "backups")
    os.makedirs(bdir, mode=0o700, exist_ok=True)
    dst = os.path.join(bdir, f"{sid}.{stamp}.jsonl")
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with open(jsonl, "rb") as src, os.fdopen(fd, "wb") as out:
        shutil.copyfileobj(src, out)
    os.chmod(dst, 0o600)
    prune(os.path.join(bdir, f"{sid}.*.jsonl"), KEEP_BACKUPS)
    return dst


def make_copy(jsonl, sid):
    """Read the source once; write a copy under a fresh UUID next to it with the
    session id rewritten in the copy only. Returns (new_sid, new_jsonl, source_sha256, size)."""
    with open(jsonl, "rb") as fh:
        data = fh.read()
    digest = hashlib.sha256(data).hexdigest()
    pdir = os.path.dirname(jsonl)
    for _ in range(5):
        new = str(uuid.uuid4())
        dst = os.path.join(pdir, f"{new}.jsonl")
        try:
            write_private(dst, data.replace(sid.encode(), new.encode()), excl=True)
            return new, dst, digest, len(data)
        except FileExistsError:
            continue
    raise Abort(EXIT_SETUP, "could not allocate a fresh session id")


def extract_hot(jsonl, work, a):
    hot = os.path.join(work, "hot.md")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
        extract.main([jsonl, "--budget-tokens", str(a.budget_tokens), "--out", hot, "--print-stats",
                      "--user-name", a.user_name, "--assistant-name", a.assistant_name])
    stats = buf.getvalue()
    os.chmod(hot, 0o600)
    write_private(os.path.join(work, "stats.before.txt"), stats)
    kv = dict(re.findall(r"(\w+)=(\S+)", stats))
    return hot, stats, kv


def run_cli(cli, sid, prompt, cwd, timeout, extra=()):
    """Returns (ok, parsed_json_or_None, detail). The prompt goes on stdin."""
    cmd = [cli, "-p", "--resume", sid, "--output-format", "json", *extra]
    try:
        p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, cwd=cwd, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, None, f"timeout after {timeout}s"
    except OSError as e:
        return False, None, f"cannot run {cli}: {e}"
    if p.returncode != 0:
        return False, None, f"exit {p.returncode}: {(p.stderr or p.stdout).strip()[-300:]}"
    try:
        data = json.loads(p.stdout)
    except ValueError:
        return False, None, f"non-JSON output: {p.stdout.strip()[:300]!r}"
    if not isinstance(data, dict) or data.get("is_error"):
        return False, data, f"is_error: {str(data)[:300]}"
    return True, data, "ok"


def append_line(path, line):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def compact_and_restore(a, sid, jsonl, boundaries, reinject_prompt):
    """Native /compact, then the hot window. Returns (ok, exit_code, detail)."""
    extra = shlex.split(a.no_tools_args)
    ok, _, detail = run_cli(a.cli, sid, COMPACT_PROMPT, a.workdir, a.timeout, extra)
    if ok:
        _, b2 = measure(jsonl)
        if b2 <= boundaries:
            ok, detail = False, f"no new compact_boundary in jsonl ({boundaries} -> {b2})"
    if not ok:
        return False, EXIT_COMPACT, detail
    ok, data, detail = run_cli(a.cli, sid, reinject_prompt, a.workdir, a.timeout, extra)
    if ok and not EXACT_OK.match(str((data or {}).get("result", ""))):
        ok, detail = False, f"reply is not exactly OK: {str(data.get('result'))[:200]!r}"
    if not ok:
        return False, EXIT_REINJECT, detail
    return True, EXIT_OK, "ok"


# --- roll ------------------------------------------------------------------------
def roll(a, say):
    sid, jsonl = resolve_session(a)
    say(f"session {sid} -> {jsonl} ({os.path.getsize(jsonl)} bytes)")

    before, boundaries = measure(jsonl)
    if (before or 0) < a.threshold and not a.force:
        return EXIT_OK, f"no roll needed ({before} tokens < {a.threshold})", {}
    say(f"real context {before} tokens (threshold {a.threshold}{', forced' if a.force else ''})")

    reason = busy_reason(jsonl, sid, a.idle_secs)
    if reason:
        if not a.dry_run:
            raise Abort(EXIT_BUSY, f"busy, retry later ({reason})")
        say(f"BUSY: {reason} -> a real run would exit {EXIT_BUSY}; dry-run continues read-only")

    os.makedirs(a.state_dir, mode=0o700, exist_ok=True)
    lock_path = os.path.join(a.state_dir, f"roll.{sid}.lock")
    lockf = open(lock_path, "w")
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lockf.close()
        raise Abort(EXIT_BUSY, f"busy, retry later (another roll holds {lock_path})")
    try:
        if a.in_place_unsafe:
            return _in_place(a, say, sid, jsonl, before, boundaries)
        return _copy_and_swap(a, say, sid, jsonl, before, boundaries)
    finally:
        fcntl.flock(lockf, fcntl.LOCK_UN)
        lockf.close()


def _workdir_slice(a, sid, stamp):
    sdir = os.path.join(a.state_dir, "slices")
    work = os.path.join(sdir, f"{sid}.{stamp}")
    os.makedirs(work, mode=0o700)
    prune(os.path.join(sdir, f"{sid}.*"), KEEP_BACKUPS)
    return work


def _hot_window(a, say, jsonl, work):
    hot, stats, kv = extract_hot(jsonl, work, a)
    turns = kv.get("turns_kept", "?")
    say(f"hot window {hot}: {os.path.getsize(hot)} bytes, {turns} turns, "
        f"~{kv.get('output_tokens_est', '?')} tokens, within_budget={kv.get('within_budget')}")
    if kv.get("within_budget") != "yes":
        raise Abort(EXIT_BUDGET, f"hot window over budget, aborted before compact:\n{stats}")
    with open(hot, encoding="utf-8") as fh:
        return extract.RESTORE_PREAMBLE + "\n\n" + fh.read(), turns


def _copy_and_swap(a, say, sid, jsonl, before, boundaries):
    stamp = utc_stamp()
    work = _workdir_slice(a, sid, stamp)
    if a.dry_run:
        reinject_prompt, turns = _hot_window(a, say, jsonl, work)
        say(f"would copy {jsonl} to a fresh session id (session id rewritten in the copy only)")
        say(f"would run on the copy: {a.cli} -p --resume <new-id> --output-format json {a.no_tools_args}  "
            f"(cwd={a.workdir}) stdin={len(COMPACT_PROMPT)} chars: {COMPACT_PROMPT[:60]}…")
        say(f"would run on the copy: same, stdin={len(reinject_prompt)} chars "
            f"(~{extract.est_tokens(reinject_prompt)} tokens, preamble + hot.md), expect exactly 'OK'")
        return EXIT_OK, f"dry-run: would roll {before} tokens, hot window {turns} turns", {}

    snap = openclaw_snapshot(a, sid) if a.openclaw_sessions else None
    new_sid, new_jsonl, digest, size = make_copy(jsonl, sid)
    say(f"copy {new_jsonl} (source sha256 {digest[:12]}…, {size} bytes; original untouched)")

    def discard(why, code):
        kept = os.path.join(work, "copy.failed.jsonl")
        with contextlib.suppress(OSError):
            shutil.move(new_jsonl, kept)
        raise Abort(code, f"{why}; original transcript and binding untouched; failed copy kept at {kept}")

    try:
        reinject_prompt, turns = _hot_window(a, say, new_jsonl, work)
    except Abort as e:
        discard(e.msg, e.code)
    ok, code, detail = compact_and_restore(a, new_sid, new_jsonl, boundaries, reinject_prompt)
    if not ok:
        discard(f"{'compact' if code == EXIT_COMPACT else 're-inject'} failed on the copy: {detail}", code)
    after, _ = measure(new_jsonl)
    if not after or not before or after >= before:
        discard(f"verification failed: context not lower after roll ({before} -> {after})", EXIT_REINJECT)
    write_private(os.path.join(work, "stats.after.txt"), f"real_context_est={after}\n")

    manifest = {"version": MANIFEST_VERSION, "created": stamp, "workdir": a.workdir,
                "source_sid": sid, "source_jsonl": jsonl, "source_sha256": digest, "source_size": size,
                "new_sid": new_sid, "new_jsonl": new_jsonl, "before": before, "after": after,
                "turns": turns, "openclaw": snap}
    mpath = os.path.join(work, "manifest.json")
    manifest["manifest_path"] = mpath
    write_private(mpath, json.dumps(manifest, indent=2))
    say(f"verified copy: {before} -> {after} tokens, hot window {turns} turns")
    say(f"manifest {mpath}")
    print(f"new_session_id={new_sid}", flush=True)

    info = {"before": before, "after": after, "turns": turns, "new_sid": new_sid, "manifest": mpath}
    if a.swap:
        swap_binding(manifest, a.state_dir, say)
        return EXIT_OK, f"rolled {before} -> {after} tokens, hot window {turns} turns, binding swapped to {new_sid}", info
    return EXIT_OK, (f"rolled copy {before} -> {after} tokens, hot window {turns} turns; new session id "
                     f"{new_sid}; original untouched, point your binding at the new id"), info


def _in_place(a, say, sid, jsonl, before, boundaries):
    """UNSAFE: compacts the live transcript. Only behind --in-place-unsafe."""
    say("WARNING: --in-place-unsafe compacts the live transcript; an incoming turn can collide")
    stamp = utc_stamp()
    bak = backup(jsonl, sid, a.state_dir, stamp)
    say(f"backup {bak} ({os.path.getsize(bak)} bytes, 0600, keep last {KEEP_BACKUPS})")
    work = _workdir_slice(a, sid, stamp)
    reinject_prompt, turns = _hot_window(a, say, jsonl, work)
    if a.dry_run:
        say(f"would run: {a.cli} -p --resume {sid} --output-format json {a.no_tools_args}  (cwd={a.workdir}) "
            f"compact, then re-inject {len(reinject_prompt)} chars, expect exactly 'OK'")
        return EXIT_OK, f"dry-run: would roll {before} tokens in place, hot window {turns} turns", {}
    ok, code, detail = compact_and_restore(a, sid, jsonl, boundaries, reinject_prompt)
    if not ok and code == EXIT_COMPACT:
        raise Abort(EXIT_COMPACT, f"compact failed, nothing else changed, backup {bak}: {detail}")
    if not ok:
        raise Abort(EXIT_REINJECT, f"RE-INJECT FAILED after a successful compact. Hot window NOT restored. "
                                   f"Restore by hand (no turn running): cp -p {bak} {jsonl}  | {detail}")
    after, _ = measure(jsonl)
    write_private(os.path.join(work, "stats.after.txt"), f"real_context_est={after}\n")
    return EXIT_OK, f"rolled in place {before} -> {after} tokens, hot window {turns} turns", \
        {"before": before, "after": after, "turns": turns}


def swap_from_manifest(a, say):
    try:
        with open(a.swap_manifest, encoding="utf-8") as fh:
            m = json.load(fh)
    except (OSError, ValueError) as e:
        raise Abort(EXIT_SETUP, f"cannot read manifest {a.swap_manifest}: {e}")
    oc = m.get("openclaw") or {}
    if a.openclaw_sessions and os.path.abspath(a.openclaw_sessions) != os.path.abspath(oc.get("sessions_file", "")):
        raise Abort(EXIT_SETUP, "--openclaw-sessions does not match the manifest")
    if a.session_key and a.session_key != oc.get("session_key"):
        raise Abort(EXIT_SETUP, "--session-key does not match the manifest")
    rb = swap_binding(m, a.state_dir, say, idle_secs=0)
    return EXIT_OK, f"binding swapped {m['source_sid']} -> {m['new_sid']}; rollback entry {rb}", {}


def parse_args(argv):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    g = ap.add_argument_group("session")
    g.add_argument("--session-id", help="Claude Code session id to roll")
    g.add_argument("--workdir", default=os.getcwd(),
                   help="directory the session was started in; the CLI runs here (default: current dir)")
    g.add_argument("--projects-dir", default=default_projects_dir(),
                   help="Claude Code projects dir (default: $KTJ_PROJECTS_DIR, else "
                        "$CLAUDE_CONFIG_DIR/projects, else ~/.claude/projects)")
    o = ap.add_argument_group("OpenClaw adapter (instead of --session-id)")
    o.add_argument("--openclaw-sessions", metavar="FILE", help="OpenClaw sessions.json")
    o.add_argument("--session-key", help="OpenClaw session key")
    o.add_argument("--backend", default=DEFAULT_BACKEND,
                   help="provider key in cliSessionIds / cliSessionBindings (default: %(default)s)")
    o.add_argument("--activity-field", default=DEFAULT_ACTIVITY_FIELD,
                   help="entry field re-checked as 'last activity' before a swap (default: %(default)s)")
    o.add_argument("--swap", action="store_true",
                   help="after a verified roll, swap the binding to the new id in the same run")
    o.add_argument("--swap-manifest", metavar="FILE",
                   help="swap only, using the manifest of an earlier verified roll (no CLI calls)")
    o.add_argument("--rollback", metavar="FILE", help="restore the old binding from a rollback entry")
    r = ap.add_argument_group("roll")
    r.add_argument("--threshold", type=int, default=DEFAULT_THRESHOLD,
                   help="roll only at or above this many context tokens (default: %(default)s)")
    r.add_argument("--budget-tokens", type=int, default=DEFAULT_BUDGET,
                   help="hot window size re-injected after compact (default: %(default)s)")
    r.add_argument("--idle-secs", type=int, default=DEFAULT_IDLE_SECS,
                   help="refuse if the session jsonl changed within this window (default: %(default)s)")
    r.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT,
                   help="seconds per CLI call (default: %(default)s)")
    r.add_argument("--cli", default=os.environ.get("KTJ_CLI", "claude"),
                   help="Claude Code CLI binary or wrapper (default: $KTJ_CLI or 'claude')")
    r.add_argument("--no-tools-args", default=DEFAULT_NO_TOOLS_ARGS,
                   help="extra CLI args that disable tools during the roll (default: %(default)s; '' for none)")
    r.add_argument("--user-name", default=extract.DEFAULT_NAMES["user"])
    r.add_argument("--assistant-name", default=extract.DEFAULT_NAMES["assistant"])
    r.add_argument("--state-dir", default=default_state_dir(),
                   help=f"locks, slices, manifests, rollback entries, rolling.log (default: $KTJ_STATE_DIR, "
                        f"else $XDG_STATE_HOME/{NAME}, else ~/.local/state/{NAME})")
    r.add_argument("--notes-dir", help="optional: append a one-line result to <dir>/YYYY-MM-DD.md")
    r.add_argument("--dry-run", action="store_true", help="measure and extract; copy nothing, call no CLI")
    r.add_argument("--force", action="store_true", help="ignore --threshold")
    r.add_argument("--in-place-unsafe", action="store_true",
                   help="compact the live transcript instead of a copy (unsafe, see README)")
    a = ap.parse_args(argv)
    a.workdir = os.path.abspath(os.path.expanduser(a.workdir))
    a.projects_dir = os.path.abspath(os.path.expanduser(a.projects_dir))
    a.state_dir = os.path.abspath(os.path.expanduser(a.state_dir))
    if a.openclaw_sessions:
        a.openclaw_sessions = os.path.abspath(os.path.expanduser(a.openclaw_sessions))
    return a


def check_flags(a):
    if a.swap and not a.openclaw_sessions:
        raise Abort(EXIT_SETUP, "--swap needs the OpenClaw adapter; without it, use the printed new session id")
    if a.swap and (a.in_place_unsafe or a.dry_run):
        raise Abort(EXIT_SETUP, "--swap cannot be combined with --in-place-unsafe or --dry-run")
    if a.swap_manifest and a.rollback:
        raise Abort(EXIT_SETUP, "--swap-manifest and --rollback are separate actions")


def main(argv=None):
    a = parse_args(argv)

    def say(msg):
        print(f"roll: {msg}", flush=True)

    try:
        check_flags(a)
        if a.rollback:
            rollback_binding(a.rollback, say)
            code, msg, info = EXIT_OK, "rollback done", {}
        elif a.swap_manifest:
            code, msg, info = swap_from_manifest(a, say)
        else:
            code, msg, info = roll(a, say)
    except Abort as e:
        code, msg, info = e.code, e.msg, {}
    print(f"roll: {msg}" if code == EXIT_OK else f"roll: ERROR {msg}",
          file=sys.stdout if code == EXIT_OK else sys.stderr)

    if not a.dry_run:
        ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        one = msg.replace("\n", " | ")[:500]
        label = a.session_key or a.session_id or "-"
        with contextlib.suppress(OSError):
            append_line(os.path.join(a.state_dir, "rolling.log"), f"{ts} exit={code} session={label} {one}")
        if a.notes_dir:
            daily = os.path.join(os.path.abspath(os.path.expanduser(a.notes_dir)), time.strftime("%Y-%m-%d") + ".md")
            with contextlib.suppress(OSError):
                if code == EXIT_OK and info.get("before"):
                    append_line(daily, f"\n- {time.strftime('%H:%M')} rolling compaction: {info['before']} → "
                                       f"{info['after']} tokens, hot window {info['turns']} turns")
                elif code in (EXIT_COMPACT, EXIT_REINJECT, EXIT_SWAP_REFUSED, EXIT_SWAP_VERIFY):
                    append_line(daily, f"\n- {time.strftime('%H:%M')} rolling compaction FAILED (exit {code}): {one[:200]}")
    return code


if __name__ == "__main__":
    sys.exit(main())
