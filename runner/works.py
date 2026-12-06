"""A work, from its brief to the walls (requirements 5.10, RUN-5..9, NFR-9, NFR-10, REC-1, REC-4).

States are kept in DATA/run/<work>/state.json, written atomically on every transition, so a runner that dies
(or a reboot) leaves the work in a state `atelier status` can name and `atelier resume` (a person) can continue.
"""
import base64
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import audit
import budget
import resources
import commission
from config import (CHECK_PAINTING, CLAUDE, CLAUDE_VERSION, CONTEXT_LIMIT, CRASH_WAITS, DATA, EASEL_MCP, LIMIT_GIVE_UP_S,
                    LIMIT_RETRY_S, LOCAL_MAX_SITTINGS, LOCAL_UNPAINTED, LOCAL_NOT_READY_RETRY_S, MAX_INVOLUNTARY, NODE, DEFAULT_BOX,
                    REPLAY_EASEL, REPO, TEXTS, TOOLS, artist_env, local_context_limit, local_ready, painter_easel)
from studio import BRIEF, JOURNAL, NOTEBOOK, NOTES, PACKAGE_NAMES, TOOLKIT, Artist, close_easel, hang, next_wall_number, now, prepare, sha256

# claude-paint's viewer (its transcript parser and title rule), loaded by path: it is also called studio.py
_spec = importlib.util.spec_from_file_location("viewer_studio", REPO / "viewer" / "studio.py")
viewer = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(viewer)

TERMINAL = {"finished", "not-finished"}
RUN = DATA / "run"
CURRENT = RUN / "current"
TRANSCRIPT_GRACE = 90  # seconds: a sitting whose transcript hasn't appeared by then can't be audited (QA Q6)
KILL_GRACE = 30        # seconds between SIGTERM and SIGKILL (QA Q21)


STANDING = DATA / "run" / "until"  # the owner's standing go: an ISO time until which the studios paint in turn
# ... and, if this file is there, how many new works it may still start (the owner, 2026-10-10: "iii-003 plus one")
STARTS_LEFT = DATA / "run" / "starts-left"
# there while the last export failed: the tick tries again, the morning report tells (runner/report.py)
EXPORT_FAILED = DATA / "run" / "export-failed"


def standing_until() -> datetime | None:
    try:
        return datetime.fromisoformat(STANDING.read_text().strip())
    except (OSError, ValueError):
        return None


def log(msg: str):
    line = f"{time.strftime('%F %T')} {msg}"
    print(line, flush=True)
    try:  # never raises: a log that can't be written (a full disk) must not end what it reports on (iii-016)
        RUN.mkdir(parents=True, exist_ok=True)
        with open(RUN / "runner.log", "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def event(msg: str):
    """A dated atelier event (history.md: ENG-5, EXP-10)."""
    try:  # never raises (as log)
        with open(DATA / "history.md", "a") as f:
            f.write(f"- {time.strftime('%F %H:%M')} {msg}\n")
    except OSError as e:
        log(f"history.md could not be written ({e}): {msg}")


def messages() -> dict:
    return json.loads((TEXTS / "messages.json").read_text())


def slug(path: Path) -> str:
    """Claude Code's folder name for a working directory's transcripts."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def transcript_of(config: Path, studio: Path, sid: str) -> Path:
    """Where Claude Code writes a session's transcript: <config>/projects/<studio's slug>/<session id>.jsonl."""
    return config / "projects" / slug(studio) / f"{sid}.jsonl"


def boot_time() -> str:
    """When the machine last started: a pid recorded before a reboot names some other process after it."""
    return subprocess.run(["/usr/sbin/sysctl", "-n", "kern.boottime"], capture_output=True, text=True).stdout.strip()


def repo_commit() -> str:
    r = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True)
    dirty = subprocess.run(["git", "-C", str(REPO), "status", "--porcelain"], capture_output=True, text=True).stdout.strip()
    return r.stdout.strip() + ("+uncommitted" if dirty else "")


def engine_upstream() -> str:
    """The claude-paint commit the engine was last merged from (tools/upstream/import.sh records it)."""
    f = REPO / "tools" / "upstream" / "commit"
    return f"claude-paint {f.read_text().strip()}" if f.exists() else "claude-paint a198dd055964b77882b42925ff949043d5e334e5"


def archive_engines(box: str = DEFAULT_BOX) -> dict:
    """Both easels, kept by hash, so any work replays with the binaries that painted it (ENG-3). Since claude-paint
    fea9aa6 the painter's easel is one binary for every box: a studio's bin/ holds it with `studio` ("painter <box>",
    the box in the work's manifest) and `width` (4800), which tools/build-engine.sh writes; without `studio` the binary
    is a developer's easel."""
    out = {}
    for name, path in (("painter", painter_easel(box)), ("replay", REPLAY_EASEL)):
        h = sha256(path)
        dest = DATA / "archive" / "engines" / h / name
        if not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest)
        out[f"{name}_easel"] = h
    return out


def replay_env(h: str | None, target: Path) -> tuple[dict, str | None]:
    """What check_painting needs to replay with the replay easel archived at the work's start (hash h), and the hash
    of the one at REPLAY_EASEL now when that isn't h ("missing" if there's none). A cargo test, finish_painting or a
    plain build in the checkout overwrites that file during a work; the work's manifest names h, so h is the one that
    checks (ENG-3). It goes in through CARGO_TARGET_DIR, which scripts/replay_easel names the easel from: the engine
    is hers."""
    now_h = sha256(REPLAY_EASEL) if REPLAY_EASEL.exists() else "missing"
    if not h or now_h == h:
        return {}, None
    archived = DATA / "archive" / "engines" / h / "replay"
    if not archived.exists() or sha256(archived) != h:
        # no copy to check with: the check below uses the checkout's, and its verdict must not pass for h's
        raise RuntimeError(f"the replay easel is {now_h}, not {h} as at the work's start, and {archived} is not {h}")
    shutil.rmtree(target, ignore_errors=True)
    (target / "release").mkdir(parents=True)
    shutil.copy2(archived, target / "release" / "easel")  # a copy, not a link: the easel canonicalizes its own path
    return {"CARGO_TARGET_DIR": str(target)}, now_h


# The replay check runs after the work hangs (the owner, 2026-11-11: ii-012's replay held the painting and the
# studios for six hours, at 60 GB on a 24 GB machine), and within limits: so long, and so much memory, and it is set
# aside when the next work starts. A check that stops is recorded as not run to the end; the canvas hangs all the same.
CHECK_MAX_S = float(os.environ.get("ATELIER_CHECK_MAX_H", "6")) * 3600
CHECK_POLL_S = 15 * float(os.environ.get("ATELIER_WAIT_SCALE", "1"))  # (tests: shorter waits)
CHECK_RUNNING = RUN / "check.json"   # the check running now: its work, its process group, the runner's pid
CHECK_STOP = RUN / "check-stop"      # why it was stopped from outside (stop_check)


# a check that a fault of the machine kept from running (a full disk, a result that couldn't be written): it says
# nothing about the painting, is not marked done, and `atelier recheck` runs it again
NOT_RUN = "check: not run: the machine: "


def check_max_gb() -> float:
    """The most memory a replay may take: ATELIER_CHECK_MAX_GB, else one and a half times the machine's own."""
    if os.environ.get("ATELIER_CHECK_MAX_GB"):
        return float(os.environ["ATELIER_CHECK_MAX_GB"])
    r = subprocess.run(["/usr/sbin/sysctl", "-n", "hw.memsize"], capture_output=True, text=True).stdout.strip()
    return 1.5 * int(r) / 2**30 if r.isdigit() else 36.0


def footprint_gb(pgid: int) -> float:
    """The memory a process group holds, in GB, as Activity Monitor counts it (compressed and swapped pages too:
    a replay that has outgrown the machine shows little resident memory). 0 if it can't be told."""
    pids = subprocess.run(["/usr/bin/pgrep", "-g", str(pgid)], capture_output=True, text=True).stdout.split()
    if not pids:
        return 0.0
    r = subprocess.run(["/usr/bin/top", "-l", "1", "-stats", "pid,mem", *[x for p in pids for x in ("-pid", p)]],
                       capture_output=True, text=True).stdout
    unit = {"B": 2**-30, "K": 2**-20, "M": 2**-10, "G": 1.0, "T": 1024.0}
    return sum(float(m[2]) * unit[m[3]] for m in re.finditer(r"^(\d+)\s+([\d.]+)([BKMGT])[+-]?\s*$", r, re.M) if m[1] in pids)


def run_check(cmd: list[str], env: dict, work: str) -> tuple[str, str | None]:
    """check_painting within the limits: its output, and why it was stopped (a verdict line) if it was."""
    out = RUN / work / "check.out"
    CHECK_STOP.unlink(missing_ok=True)
    with open(out, "w") as f:
        p = subprocess.Popen(cmd, stdout=f, stderr=subprocess.STDOUT, env=env, start_new_session=True)
    resources.write_atomic(CHECK_RUNNING, json.dumps({"work": work, "pgid": p.pid, "runner": os.getpid(), "boot": boot_time()}))
    t0, stopped, polls = time.time(), None, 0
    try:
        while True:
            try:
                p.wait(timeout=CHECK_POLL_S)
                break
            except subprocess.TimeoutExpired:
                polls += 1
            if time.time() - t0 > CHECK_MAX_S:
                stopped = f"check: not run to the end: stopped after {CHECK_MAX_S / 3600:.0f} h (the limit)"
            elif polls % 4 == 0 and (gb := footprint_gb(p.pid)) > check_max_gb():
                stopped = (f"check: not run to the end: the replay held {gb:.0f} GB of memory after "
                           f"{(time.time() - t0) / 3600:.1f} h, more than the {check_max_gb():.0f} GB it may here")
            elif polls % 4 == 0 and (why := resources.short("running")):
                stopped = f"{NOT_RUN}{why}"
            if stopped:
                end_check(p.pid)
                p.wait()
                break
        if not stopped and CHECK_STOP.exists():
            stopped = f"check: not run to the end: {CHECK_STOP.read_text().strip()}"
    finally:
        CHECK_RUNNING.unlink(missing_ok=True)
        CHECK_STOP.unlink(missing_ok=True)
    text = out.read_text(errors="replace")
    out.unlink(missing_ok=True)
    return text, stopped


def end_check(pgid: int):
    """SIGTERM to the check's process group, SIGKILL after KILL_GRACE. A group of which only an unreaped process is
    left answers "not permitted" on macOS: it is gone."""
    try:
        os.killpg(pgid, signal.SIGTERM)
        for _ in range(KILL_GRACE * 4):
            time.sleep(0.25)
            os.killpg(pgid, 0)
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def stop_check(why: str):
    """Set a running replay check aside (a new work is starting: two easels at once outgrow the machine)."""
    if not CHECK_RUNNING.exists():
        return
    rec = json.loads(CHECK_RUNNING.read_text())
    CHECK_STOP.write_text(why + "\n")
    log(f"{rec['work']}: its replay check is set aside: {why}")
    end_check(rec["pgid"])


def settle_check():
    """A replay check whose runner is gone (a restart, a killed runner): recorded as not run to the end (the tick)."""
    if not CHECK_RUNNING.exists():
        return
    rec = json.loads(CHECK_RUNNING.read_text())
    try:
        os.kill(rec["runner"], 0)
        if rec.get("boot") == boot_time():
            return
    except ProcessLookupError:
        pass
    except PermissionError:
        return
    try:
        os.killpg(rec["pgid"], signal.SIGKILL) if rec.get("boot") == boot_time() else None
    except (ProcessLookupError, PermissionError):
        pass
    CHECK_RUNNING.unlink(missing_ok=True)
    if (RUN / rec["work"] / "state.json").exists():
        w = Work(rec["work"])
        w.record_check("check: not run to the end: its runner stopped (a restart?)", "")
        shutil.rmtree(w.run / "check", ignore_errors=True)
        event(f"work {w.id}: replay {w.state['verdict']}")


def canvas_setup(studio: Path) -> str | None:
    """The canvas the painter set up ("size=600, aspect=0.8, linen={14, 12}, seed=41"), from the save the easel wrote
    at close: what check_painting reads from the replay's (runner/export.py canvas_of shows it on the site)."""
    ckpt = studio / "out" / "easel" / "painting" / "live.ckpt"
    if not ckpt.exists():
        return None
    with open(ckpt, "rb") as f:
        m = re.search(rb"^setup=(.*)$", f.read(1 << 20), re.M)
    return m[1].decode(errors="replace").strip() if m else None


class Work:
    def __init__(self, id: str):
        self.id = id
        self.run = RUN / id
        self.pkg = DATA / "works" / id
        self.state = json.loads((self.run / "state.json").read_text())
        self.artist = Artist(self.state["artist"])

    @classmethod
    def create(cls, artist: Artist, theme: str | None, started_by: str, box: str = DEFAULT_BOX,
               model: str | None = None, effort: str | None = None, commission_name: str | None = None) -> "Work":
        if CURRENT.exists():
            raise SystemExit(f"a work is open: {CURRENT.read_text().strip()} (atelier status)")
        if why := resources.short("work"):
            raise SystemExit(f"no new work: {why}")
        # a studio that paints what the owner asks for: the commission named, the words given (--theme), the first
        # one waiting, or none (runner/commission.py); in any other studio a commission is refused
        com = None
        if artist.commissioned:
            com = commission.take(artist.id, theme, commission_name)
            theme, box = None, com.get("box") or box
        elif commission_name:
            raise SystemExit(f"{artist.name} takes no commissions (a studio born with `atelier birth --commission` does)")
        if not painter_easel(box).exists():
            raise SystemExit(f"no painter's easel for the box {box!r} (tools/build-engine.sh builds one per box)")
        stop_check("set aside for the next work")
        resources.trim_grounds(artist.root)  # the studio's ground cache: this build's only, 16 GB at most
        number = len(artist.works()) + 1
        id = f"{artist.id}-{number:03d}"
        run, pkg = RUN / id, DATA / "works" / id
        run.mkdir(parents=True)
        pkg.mkdir(parents=True)
        befores = {}
        for f in (NOTEBOOK, TOOLKIT):  # as they were before this work (ART-7)
            src = artist.studio / f
            befores[f] = src.read_bytes() if src.exists() else b""
        hashes = prepare(artist, theme, box, com)
        mcp = {"mcpServers": {"easel": {"command": str(NODE), "args": [str(EASEL_MCP), "<studio>", "<reply log>"]}}}
        hashes |= {"system_prompt": sha256(TEXTS / "system_prompt.md"), "settings": sha256(TEXTS / "settings.json"),
                   "messages": sha256(TEXTS / "messages.json"), "brief_template": sha256(TEXTS / "brief.md"),
                   "easel_mcp": sha256(EASEL_MCP), "easel_client": sha256(REPO / "easel-mcp/src/upstream/easel-client.ts"),
                   "mcp_config": __import__("hashlib").sha256(json.dumps(mcp, sort_keys=True).encode()).hexdigest(),
                   "repo_commit": repo_commit(), "engine_upstream": engine_upstream()}
        hashes |= archive_engines(box)
        # NFR-9 before anything is recorded as a work: a failed scan leaves nothing behind but the reason (QA Q5)
        hits = whiteroom(artist)
        if hits:
            shutil.rmtree(run)
            shutil.rmtree(pkg)
            raise SystemExit("white-room scan of the prepared studio failed (NFR-9); fix the cause and start again:\n  "
                             + "\n  ".join(hits))
        for f, data in befores.items():
            name = PACKAGE_NAMES[f]
            (pkg / f"{Path(name).stem}.before{Path(name).suffix}").write_bytes(data)
        shutil.copy2(artist.studio / BRIEF, pkg / "brief.md")
        mode = ("commission" if com["words"] else "free") if com else "themed" if theme else "free"
        state = {"id": id, "artist": artist.id, "number": number, "theme": theme, "box": box, "mode": mode,
                 "started_by": started_by, "created": now(), "state": "prepared", "sittings": [], "crashes": 0,
                 "involuntary": 0, "limit_since": None, "pauses": [], "hashes": hashes, "hits": []}
        # this work's own model and effort, if the owner gave them: else the painter's, from their birth record
        state |= {k: v for k, v in (("model", model), ("effort", effort)) if v}
        if com:
            state["commission"] = commission.record(com)
        resources.write_atomic(run / "state.json", json.dumps(state, indent=1))
        resources.write_atomic(CURRENT, id)
        if com:
            commission.done(artist.id, com, id)
        log(f"{id}: prepared for {artist.name} ({state['mode']}), started by {started_by}")
        event(f"work {id} started for {artist.name} ({state['mode']}{': ' + theme if theme else ''}"
              f"{': ' + com['file'] if com and com['file'] else ''}"
              f"{'' if box == DEFAULT_BOX else ', the box ' + box}), by {started_by}"
              + (f"; this work on {model or a_model(artist)}, effort {effort or a_effort(artist)}" if model or effort else ""))
        return cls(id)

    def model(self) -> str:
        return self.state.get("model") or a_model(self.artist)

    def effort(self) -> str:
        return self.state.get("effort") or a_effort(self.artist)

    # -- state ------------------------------------------------------------------------------------------------
    def save(self):
        tmp = self.run / "state.json.tmp"
        tmp.write_text(json.dumps(self.state, indent=1))
        tmp.replace(self.run / "state.json")

    def set(self, state: str, **extra):
        self.state.update(state=state, **extra)
        self.save()
        log(f"{self.id}: {state}")

    # -- the loop -----------------------------------------------------------------------------------------------
    def go(self):
        """Carry the work through its sittings to the walls (5.10). Returns when it is finished, not finished, or
        stopped for the operator."""
        resources.write_atomic(self.run / "runner.pid", json.dumps({"pid": os.getpid(), "boot": boot_time()}))
        subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())])  # OPS-6
        exporter = Exporter()
        exporter.start()
        try:
            self._loop()
        finally:
            exporter.stop()
            (self.run / "runner.pid").unlink(missing_ok=True)

    def _loop(self):
        while self.state["state"] not in TERMINAL | {"stopped"}:
            st = self.state["state"]
            if st in ("prepared", "between", "interrupted", "resumed", "closed"):
                why = budget.may_paint(self.id)
                if why == "work":
                    event(f"work {self.id} reached its ceiling of ${budget.WORK_USD:.0f}")
                    self.set("not-finished", why="the work's budget ceiling")
                elif why:
                    self.close(why)
                elif (until := standing_until()) and datetime.now().astimezone() >= until:
                    # the owner's go has ended: no new sitting (one already going finishes); the work stays open
                    log(f"{self.id}: the standing go ended {until:%F %H:%M}; no new sitting, the runner stops, the work stays open")
                    raise SystemExit(0)
                elif why := resources.short("sitting"):
                    # the work stays open as it is; the tick resumes it once there is room (atelier.py auto_resume)
                    log(f"{self.id}: no sitting: {why}; the runner stops, the work stays open")
                    raise SystemExit(0)
                else:
                    self.sitting()
            elif st == "limit-wait":
                self.wait_limit()
            elif st == "crash-wait":
                k = 0 if a_local(self.artist) else min(self.state["crashes"], len(CRASH_WAITS)) - 1  # local: 90 s
                self.sleep(CRASH_WAITS[k], "crash-wait")
                self.set("between")
            elif st == "finishing":
                self.finish()
            elif st == "sitting":  # found mid-sitting with no process: a reboot or a runner crash
                self.set("interrupted")
                return
            else:
                raise SystemExit(f"{self.id}: unknown state {st!r}")

    def sleep(self, seconds: float, why: str):
        """A wait; one that would end after the owner's standing go (DATA/run/until) ends the runner instead: the
        work stays open, as it is, for a person to decide (the owner, 2026-10-07: nothing paints after Sunday 08:00)."""
        until = standing_until()
        if until and datetime.now().astimezone() + timedelta(seconds=seconds) >= until:
            log(f"{self.id}: {why}, but the standing go ends {until:%F %H:%M}; the runner stops, the work stays open")
            raise SystemExit(0)
        log(f"{self.id}: {why}, {int(seconds)} s")
        time.sleep(seconds)

    def close(self, why: str):
        """The studio is closed (outside the painting window, or today's budget spent) until it may open again; the
        work goes on in a fresh sitting then, like a painter's next working day. The artist never hears why."""
        until = budget.next_open()
        start = now()
        self.set("closed", closed_until=until.strftime("%F %T"), closed_why=why)
        self.sleep(max(1.0, (until - datetime.now()).total_seconds()), f"studio closed ({why}) until {until:%F %H:%M}")
        self.state["pauses"].append({"from": start, "to": now(), "why": "painting window" if why == "window" else "daily budget"})
        self.save()

    def wait_limit(self):
        since = self.state["limit_since"] or time.time()
        if time.time() - since > LIMIT_GIVE_UP_S:
            return self.set("not-finished", why="the usage limit held for 7 days")
        until = self.state.get("limit_until") or time.time() + LIMIT_RETRY_S
        start = now()
        why = self.state.get("waiting_for") or "usage limit"
        self.sleep(max(min(60, LIMIT_RETRY_S), until - time.time()), why)
        self.state["pauses"].append({"from": start, "to": now(), "why": why})
        self.set("between")  # a fresh sitting: no limit message ever enters the artist's history (RUN-6)

    # -- one sitting --------------------------------------------------------------------------------------------
    def kill_leftover(self):
        """A Claude Code that outlived its runner (kill -9 of the runner, QA Q9): stop it before another sitting."""
        last = self.state["sittings"][-1] if self.state["sittings"] else None
        if not last or not last.get("pgid"):
            return
        ps = subprocess.run(["/bin/ps", "-o", "pid=,command=", "-g", str(last["pgid"])], capture_output=True, text=True).stdout
        if last["session"] in ps:  # the process group is still that sitting's Claude Code
            log(f"{self.id}: stopping the previous sitting's Claude Code (pgid {last['pgid']})")
            stop_group(last["pgid"])

    def sitting(self):
        a, n = self.artist, len(self.state["sittings"]) + 1
        self.kill_leftover()
        local, limit = a_local(a), CONTEXT_LIMIT
        if local:  # a local painter's server and model must be up, with room enough: else no sitting, and a wait as
            ready = local_ready(local)  # for a usage limit (given up after 7 days), not a crash
            if isinstance(ready, str):
                self.state["not_ready"] = f"{now()} {ready}"  # no sitting began: nothing in "sittings"
                log(f"{self.id}: no sitting: {ready}")
                self.state["limit_since"] = self.state["limit_since"] or time.time()
                self.state["limit_until"] = time.time() + LOCAL_NOT_READY_RETRY_S
                self.state["waiting_for"] = "the local model"
                return self.set("limit-wait")
            self.state["waiting_for"] = None
            if n > LOCAL_MAX_SITTINGS:
                # finish() closes it: packaged, not hung (no sitting ended of the painter's own accord), and no longer open
                event(f"work {self.id} reached the local ceiling of {LOCAL_MAX_SITTINGS} sittings")
                return self.set("finishing")
            limit = local_context_limit(ready)
        msgs = messages()
        painted = (a.studio / "paintings" / "lua" / "painting.lua").exists()
        message = msgs["again"] if painted else msgs["first"]  # "as you left it" only if there is a painting (QA Q19)
        sid = str(uuid.uuid4())
        snap = self.run / f"sitting-{n}-before"  # the artist's own files, to roll back after an audit hit (NFR-10)
        snap.mkdir(exist_ok=True)
        for f in (NOTEBOOK, TOOLKIT, JOURNAL):
            if (a.studio / f).exists():
                (snap / Path(f).name).write_bytes((a.studio / f).read_bytes())
        replies = self.run / f"{sid}.replies.jsonl"
        cmd = claude_cmd(a.studio, self.run, message, sid, self.model(), self.effort(), replies)
        strip_profile(a.config)
        transcript = transcript_of(a.config, a.studio, sid)
        rec = {"n": n, "session": sid, "message": message, "start": now(), "end": None, "how": None,
               "transcript": str(transcript), "date_shown": None, "exit": None, "pgid": None}
        self.state["sittings"].append(rec)
        self.set("sitting")
        stream, errf = self.run / f"{sid}.stream.jsonl", self.run / f"{sid}.stderr.txt"
        with open(stream, "w") as out, open(errf, "w") as err:
            proc = subprocess.Popen(cmd, cwd=a.studio, env=artist_env(a.config, a.root, local), stdin=subprocess.DEVNULL,
                                    stdout=out, stderr=err, start_new_session=True)
            rec["pgid"] = proc.pid
            self.save()
            accepted = set(msgs.values()) | (audit.LOCAL_NUDGES if local else set())
            watch = Watcher(proc, transcript, accepted, a.config, replies, self.id, limit, free=bool(local))
            watch.start()
            rc = proc.wait()
            watch.stop()
        rec.update(end=now(), exit=rc, date_shown=watch.date_shown, usd=round(watch.meter.usd, 4), peak_gb=round(watch.peak_gb, 1))
        budget.spend(watch.meter.usd, self.id)
        result = last_result(stream)
        text = ((result or {}).get("result") or "") + "\n" + errf.read_text(errors="replace")
        if watch.hits:
            rec["how"] = "audit"
            self.state["hits"] += watch.hits
            for f in (NOTEBOOK, TOOLKIT, JOURNAL):  # this sitting's writes to the artist's files are rolled back
                if (snap / Path(f).name).exists():
                    (a.studio / f).write_bytes((snap / Path(f).name).read_bytes())
            self.state["contaminated"] = True
            event(f"work {self.id} sitting {n} stopped by the white-room audit: {watch.hits[0]}")
            return self.set("stopped")
        if watch.budget_end:  # the window closed or a budget ran out: planned, not counted as involuntary
            rec["how"] = f"closed ({watch.budget_end})"
            if watch.budget_end == "work":
                event(f"work {self.id} reached its ceiling of ${budget.WORK_USD:.0f}")
                return self.set("not-finished", why="the work's budget ceiling")
            return self.set("closed", closed_why=watch.budget_end)
        if (local and result and result.get("subtype") == "success" and not watch.context_end
                and not (a.studio / "paintings" / "lua" / "painting.lua").exists()):
            # a local model that stops before laying any paint (iv-001, 2026-10-22: it read the brief, then asked for
            # an assignment) has misread its turn, not finished: a fresh sitting, as the first, a few times
            rec["how"] = "unpainted"
            self.state["unpainted"] = self.state.get("unpainted", 0) + 1
            if self.state["unpainted"] > LOCAL_UNPAINTED:  # finish() closes it: no picture, so not hung
                event(f"work {self.id}: {self.state['unpainted']} sittings ended before any paint was laid")
                return self.set("finishing")
            return self.set("between")
        if result and result.get("subtype") == "success" and not result.get("is_error") and not watch.context_end:
            rec["how"] = "voluntary"
            self.state["reply"] = result.get("result", "")
            self.state["limit_since"] = None
            return self.set("finishing")
        if watch.context_end:
            rec["how"] = "context"
        elif is_limit(text):
            rec["how"] = "limit"
            self.state["limit_since"] = self.state["limit_since"] or time.time()
            self.state["limit_until"] = reset_time(text)
            return self.set("limit-wait")
        else:
            rec["how"] = "crash"
            rec["error"] = text.strip()[-2000:]
            return self.crashed()
        self.state["limit_since"] = None  # a limit counts from the last unbroken run of limits (QA Q10)
        if local and rec["how"] == "context":  # a local sitting's usual end: its ceiling is LOCAL_MAX_SITTINGS
            return self.set("between")
        self.state["involuntary"] += 1
        if self.state["involuntary"] > MAX_INVOLUNTARY:
            return self.set("not-finished", why="too many involuntary ends")
        self.set("between")

    def crashed(self):
        self.state["crashes"] += 1
        self.state["limit_since"] = None
        # a local model errs now and then (the owner, 2026-10-22: "shouldn't abort the session"): its work goes on, to
        # its ceiling of sittings; the audit still stops anything that reached the model from outside
        if self.state["crashes"] > len(CRASH_WAITS) and not a_local(self.artist):
            return self.set("not-finished", why="crashed too often")
        return self.set("crash-wait")

    # -- finishing ----------------------------------------------------------------------------------------------
    def finish(self):
        """Close the easel, write the work package, hang it, then check the replay (REC-1, REC-4, ART-10). Safe to run
        again after a failure midway (QA Q8): every step either repeats harmlessly or is skipped once done.
        What hangs is the painter's own canvas as it was when the easel closed (the owner, 2026-10-21): whatever
        happened in the room is part of it. The replay check is a record kept with the work, not a condition for
        hanging, so it runs after the work hangs and within limits (the owner, 2026-11-11; run_check); only a work
        whose canvas wasn't saved whole waits for it, since its picture is the replay's. The work's easels are
        archived (archive_engines), so it can be painted again on its own engine."""
        a, pkg, s = self.artist, self.pkg, self.artist.studio
        done = self.state.setdefault("finish_done", [])
        if "canvas" not in done and "check" not in done:
            close_easel(s, a.root)
            # the painter's canvas, saved when the easel closed, if it holds every chunk of the log (a close that never
            # came leaves an earlier one's)
            live = s / "out" / "easel" / "painting" / "live.png"
            lua = s / "paintings" / "lua" / "painting.lua"
            held = re.search(r"^chunks (\d+)$", (live.with_suffix(".txt").read_text() if live.with_suffix(".txt").exists() else ""), re.M)
            if held and lua.exists() and int(held[1]) == len(re.findall(r"^--@ chunk", lua.read_text(), re.M)) and live.exists():
                shutil.copy2(live, pkg / "final.png")
                self.state["final_from"] = "live"
            self.state["canvas_setup"] = canvas_setup(s)
            done.append("canvas")
            self.save()
        if "check" not in done and not self.state.get("final_from"):
            # no canvas of the painter's: the picture is the canvas painted again from the log
            if not self.check():  # the machine kept it from running: the work waits as it is, never "not finished"
                log(f"{self.id}: {self.state['verdict']}; the runner stops, the work stays in finishing")
                raise SystemExit(0)
            if (self.run / "check" / "replayed.png").exists():
                shutil.copy2(self.run / "check" / "replayed.png", pkg / "final.png")
                self.state["final_from"] = "replay"
                self.save()
        if "package" not in done:
            copies = {"paintings/lua/painting.lua": "painting.lua", JOURNAL: "journal.md",
                      "out/easel/journal-revisions.jsonl": "journal-revisions.jsonl",
                      "out/easel/write-revisions.jsonl": "write-revisions.jsonl",
                      NOTEBOOK: "notebook.after.md", TOOLKIT: "toolkit.after.lua"}
            for src, dst in copies.items():
                if (s / src).exists():
                    shutil.copy2(s / src, pkg / dst)
            sessions = pkg / "sessions"
            sessions.mkdir(exist_ok=True)
            for rec in self.state["sittings"]:
                # not the raw stream (run/<id>/<session>.stream.jsonl): the transcript holds the same sitting, and
                # nothing reads the stream once the sitting's result is taken (sweep removes it)
                for p in (Path(rec["transcript"]), self.run / f"{rec['session']}.replies.jsonl"):
                    if p.exists():
                        shutil.copy2(p, sessions / p.name)
            write_timeline(pkg, [Path(r["transcript"]) for r in self.state["sittings"]])
            if (self.run / "check.txt").exists():  # the replay check, kept with the work (REC-4)
                shutil.copy2(self.run / "check.txt", pkg / "check.txt")
            (pkg / "reply.md").write_text(self.state.get("reply", ""))
            hist = a.home / "history"
            hist.mkdir(parents=True, exist_ok=True)
            for src, dst in ((NOTEBOOK, f"{self.state['number']:03d}-notebook.md"), (TOOLKIT, f"{self.state['number']:03d}-toolkit.lua")):
                if (s / src).exists():
                    shutil.copy2(s / src, hist / dst)
            done.append("package")
            self.save()
        reply = self.state.get("reply", "")
        title = viewer.title_of(reply)
        voluntary = any(r["how"] == "voluntary" for r in self.state["sittings"])
        finished = (pkg / "final.png").exists() and voluntary and not self.state.get("contaminated")
        why = None if finished else unfinished_why(self.state, voluntary)
        if finished and "hung" not in done:
            self.state["wall"] = next_wall_number(a)  # the painter's own number for it: theirs on their walls
            hang(a, self.state["wall"], pkg / "final.png", title, reply)
            done.append("hung")
            self.save()
        manifest = {
            "id": self.id, "artist": a.id, "studio": a.name, "number": self.state["number"], "title": title,
            "mode": self.state["mode"], "theme": self.state["theme"], "box": self.state.get("box", DEFAULT_BOX),
            "started_by": self.state["started_by"],
            "start": self.state["created"], "end": now(), "pauses": self.state.get("pauses", []),
            "sittings": [{k: r.get(k) for k in ("n", "start", "end", "how", "date_shown", "message")} for r in self.state["sittings"]],
            "model": self.model(), "model_seen": model_seen(self.state["sittings"]), "effort": self.effort(),
            "claude_code": CLAUDE_VERSION, "hashes": self.state["hashes"], "audit_hits": self.state["hits"],
            "contaminated": bool(self.state.get("contaminated")), "restarted": self.state.get("restarted", []), "replay": self.state.get("verdict") or "check: not yet run (it follows the hanging)",
            "replay_verified": self.state.get("verified", False),  # a record (REC-4), not what hangs it
            "final_from": self.state.get("final_from"),
            "wall": self.state.get("wall"),  # its number on the painter's walls (after any hung at their birth)  # "live": the painter's canvas at close; "replay": from the log
            "final_sha256": sha256(pkg / "final.png") if (pkg / "final.png").exists() else None,
            **({"commission": self.state["commission"]} if "commission" in self.state else {}),
            "finished": finished,  # written last: only once it hangs (QA Q8)
        }
        if "replay_easel_swapped" in self.state:  # checked with hashes.replay_easel, the archived copy (replay_env)
            manifest["replay_easel_at_finish"] = self.state["replay_easel_swapped"]
        if why:
            manifest["why"] = why  # the morning report's reason (report.py)
        tmp = pkg / "manifest.json.tmp"
        tmp.write_text(json.dumps(manifest, indent=1))
        tmp.replace(pkg / "manifest.json")
        # the terminal state first, then run/current: a runner that dies after this line leaves a work that has ended
        # and no open one; one that dies before it leaves an open work the tick resumes (2026-12-04: the other order,
        # and an export that raised, left iii-016 in "finishing" with no run/current)
        if finished:
            self.set("finished")
        else:
            self.set("not-finished", why=why)
        CURRENT.unlink(missing_ok=True)
        event(f"work {self.id} {'finished' if finished else 'ended unfinished'}: {title or 'untitled'} "
              f"({self.state.get('verdict') or 'the replay check follows'})")
        try:
            if finished and a.commissioned:
                frame_copy(pkg, self.id)
            export_now()  # the finished work on the site at once; tools/push.sh takes it to the NAS (OPS-2, OPS-9)
        except Exception as e:  # noqa: BLE001  (the work has ended; the tick exports again)
            log(f"{self.id}: after the end: {type(e).__name__}: {e}")
        if "check" not in done:  # the work hangs and the studios are free: now the record of its replay
            self.check()
            export_now()
            event(f"work {self.id}: replay {self.state['verdict']}")
        self.sweep()

    def sweep(self):
        """What a work that has ended and been checked leaves in the studio and the run folder, in gigabytes: the
        easel's saves (live.ckpt 9-16 GB, replay.ckpt 4-6 GB) and the check's folder. Until 2026-12-05 they stayed
        until the studio's next work, a week on. Kept while the check has yet to run: it compares with the save."""
        if self.state["state"] not in TERMINAL:
            return
        for f in self.run.glob("*.stream.jsonl"):  # a sitting's raw output (40-50 MB): read once, for its result
            f.unlink(missing_ok=True)
        if "check" not in self.state.get("finish_done", []):
            return
        easel = self.artist.studio / "out" / "easel"
        for f in [*easel.glob("*/live.ckpt*"), *easel.glob("*/replay.ckpt*")]:
            f.unlink(missing_ok=True)
        shutil.rmtree(self.run / "check", ignore_errors=True)
        shutil.rmtree(self.run / "replay-target", ignore_errors=True)

    def check(self) -> bool:
        """The replay check (engine/scripts/check_painting), within the limits; its verdict and report kept with the
        work. False if the machine kept it from running (NOT_RUN): then it is not marked done and can run again."""
        check = self.run / "check"
        shutil.rmtree(check, ignore_errors=True)
        h = self.state["hashes"].get("replay_easel")
        swapped, text = None, ""
        if why := resources.short("check"):
            verdict = f"{NOT_RUN}{why}"
        else:
            try:
                env, swapped = replay_env(h, self.run / "replay-target")
            except RuntimeError as e:  # no copy of the work's replay easel: no check, and the canvas hangs all the same
                verdict, env = f"check: not run: {e}", None
        if not why and env is not None:
            # EASEL_GROUND_CACHE=off: the replay's own copy of each ground (4-8 GB a work, under the owner's
            # ~/.cache) was written and almost never read again; nothing removed it (69 GB by 2026-12-05)
            out, stopped = run_check([str(CHECK_PAINTING), str(self.artist.studio), str(check)],
                                     os.environ | {"EASEL_NO_BUILD": "1", "EASEL_GROUND_CACHE": "off",
                                                   "PATH": f"/opt/homebrew/opt/rustup/bin:{os.environ.get('PATH', '')}"} | env,
                                     self.id)
            shutil.rmtree(self.run / "replay-target", ignore_errors=True)
            verdict = stopped or next((l for l in reversed(out.splitlines()) if l.startswith("check:")), "check: no verdict")
            note = f"replay easel: {REPLAY_EASEL} is {swapped}, not {h} as at the work's start; checked with the archived {h}\n"
            text = (note if swapped else "") + out
            if stopped:
                shutil.rmtree(check, ignore_errors=True)  # a replay cut off leaves gigabytes of a save half written
        if swapped:
            self.state["replay_easel_swapped"] = swapped
        self.record_check(verdict, text)
        if verdict.startswith(NOT_RUN):
            shutil.rmtree(check, ignore_errors=True)  # whatever it wrote before the machine stopped it
            return False
        if "check" not in self.state.setdefault("finish_done", []):
            self.state["finish_done"].append("check")
        self.save()
        return True

    def record_check(self, verdict: str, text: str):
        """The check's verdict in the work's state, its report (check.txt) in the run folder and the package, and
        the manifest, if the work already has one (a check that ran after the work hung)."""
        if not text.rstrip().endswith(verdict):
            text = text.rstrip("\n") + ("\n" if text.strip() else "") + verdict + "\n"
        if "\nreplayed: " not in "\n" + text and self.state.get("canvas_setup"):  # the site's size caption (canvas_of)
            text = f"the painter's canvas at close · {self.state['canvas_setup']}\n" + text
        self.state.update(verdict=verdict, verified=verdict.startswith("check: ok"))
        self.save()
        (self.run / "check.txt").write_text(text)
        man = self.pkg / "manifest.json"
        if man.exists():
            shutil.copy2(self.run / "check.txt", self.pkg / "check.txt")  # kept with the work (REC-4)
            m = json.loads(man.read_text())
            m |= {"replay": verdict, "replay_verified": self.state["verified"]}
            if "replay_easel_swapped" in self.state:
                m["replay_easel_at_finish"] = self.state["replay_easel_swapped"]
            tmp = self.pkg / "manifest.json.tmp"
            tmp.write_text(json.dumps(m, indent=1))
            tmp.replace(man)


def unfinished_why(state: dict, voluntary: bool) -> str:
    """Why a work that went through finish() isn't hung: the first that holds of contamination, no picture of the
    canvas (neither the painter's at close nor a replay), and no sitting that ended of the painter's own accord."""
    if state.get("contaminated"):
        return "contaminated: the white-room audit stopped a sitting"
    if not state.get("final_from"):
        return f"no picture of the canvas ({state.get('verdict') or 'check: no verdict'})"
    if not voluntary:
        return "no sitting ended of the painter's own accord"
    return "not finished"


def write_timeline(pkg: Path, transcripts: list[Path]):
    """timeline.json and looks/: the work replays in the viewer from its package alone (REC-1, M1 check 8)."""
    files = [str(p) for p in transcripts if p.exists()]
    if not files:
        return
    st = viewer.stream(f"pkg:{pkg}", files)
    looks = pkg / "looks"
    looks.mkdir(exist_ok=True)
    n = sum(len(viewer._cache[f]["images"]) for f in files)
    exts = []
    for i in range(n):
        im = viewer.image(st, i)
        ext = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}.get(im[0], "bin") if im else "bin"
        exts.append(ext)
        if im:
            (looks / f"{i}.{ext}").write_bytes(base64.b64decode(im[1]))
    (pkg / "timeline.json").write_text(json.dumps({"events": st["events"], "imgext": exts}))


EXPORT_EVERY = 120  # seconds (OPS-4, REC-3)
FRAME = DATA / "frame"  # a commission studio's finished pictures, for the Frame to collect: never on the site


def frame_copy(pkg: Path, id: str):
    """A finished commission as the Frame takes it: the whole canvas as a JPEG (quality 92, sRGB), in DATA/frame/.
    The studio is private, so the site's final-f.jpg is never made for it; the backup carries this folder to the NAS."""
    FRAME.mkdir(exist_ok=True)
    r = subprocess.run(["/usr/bin/sips", "-s", "format", "jpeg", "-s", "formatOptions", "92", str(pkg / "final.png"),
                        "--out", str(FRAME / f"{id}.jpg")], capture_output=True, text=True)
    if r.returncode:
        log(f"{id}: no copy for the Frame: {(r.stderr or r.stdout).strip()[:300]}")


def export_now():
    """The public export (runner/export.py), with Pillow for the web copies of looks. The NAS's copy is tools/push.sh's
    (launchd, every 2 minutes): under launchd macOS lets Apple's rsync reach the NAS, not this python or what it starts."""
    # the runner's own Python (Homebrew's, with Pillow): a bare "python3" on a LaunchAgent's PATH is macOS's 3.9
    if why := resources.short("export"):  # it copies the whole site (1.5 GB): on a full disk it only fails
        r = subprocess.CompletedProcess([], 1, "", f"export: not run: {why}")
    else:
        r = subprocess.run([sys.executable, str(REPO / "runner" / "export.py")],
                           capture_output=True, text=True, env=os.environ | {"ATELIER_DATA": str(DATA)})
    if r.returncode:
        err = (r.stderr or r.stdout).strip()
        err = err[:150] + " ... " + err[-350:] if len(err) > 500 else err  # a traceback's last lines say what failed
        log(f"export failed ({r.returncode}): {err}")
        try:
            resources.write_atomic(EXPORT_FAILED, f"{time.strftime('%F %T')} {err}\n")
        except OSError:
            pass
    else:
        EXPORT_FAILED.unlink(missing_ok=True)


class Exporter(threading.Thread):
    """Exports while a work is open, and once more when the runner stops."""

    def __init__(self):
        super().__init__(daemon=True)
        self._stop = threading.Event()

    def run(self):
        last = None
        while not self._stop.wait(EXPORT_EVERY):
            sig = self.signature()
            if sig != last or EXPORT_FAILED.exists():  # nothing new to show (the hours of a replay check): no export
                export_now()
                last = sig

    @staticmethod
    def signature() -> tuple:
        """What the open work has to show: its state and how far its transcripts have grown."""
        try:
            cur = CURRENT.read_text().strip() if CURRENT.exists() else ""
            if not cur:
                return ("",)
            sf = RUN / cur / "state.json"
            sizes = [Path(r["transcript"]).stat().st_size if Path(r["transcript"]).exists() else 0
                     for r in json.loads(sf.read_text())["sittings"]]
            return (cur, sf.stat().st_mtime_ns, *sizes)
        except (OSError, ValueError, KeyError):
            return (time.time(),)  # can't tell: export

    def stop(self):
        self._stop.set()
        export_now()


class Watcher(threading.Thread):
    """Tails a sitting's transcript: the live white-room audit (NFR-10) and the context threshold (RUN-7).
    It fails closed: a line it can't check, or a transcript that never appears, is a hit (QA Q6)."""

    def __init__(self, proc, transcript: Path, messages: set[str], config: Path, replies: Path, work: str = "",
                 limit: int = CONTEXT_LIMIT, free: bool = False):
        super().__init__(daemon=True)
        self.work, self.meter, self.budget_end, self.limit = work, budget.Meter(free), None, limit
        self.proc, self.path, self.messages, self.config = proc, transcript, messages, config
        self.replies = audit.Replies(replies)
        self.hits: list[str] = []
        self.context_end = False
        self.date_shown = None
        self.offset = 0
        self.started = time.time()
        self._stop = threading.Event()
        self._over = False
        self.pending: set[str] = set()  # tool calls the model has sent that have no result yet
        self._ending = False            # the runner has ended the sitting itself (window, budget or context)
        self.peak_gb, self._ticks = 0.0, 0  # the most memory the sitting's processes held (the easel grows: 16-60 GB)

    def stop(self):
        self._stop.set()
        self.join(timeout=10)
        self.scan()  # whatever arrived last
        if not self.path.exists():
            self.hits.append("the sitting left no transcript where the audit looks for it")

    def run(self):
        while not self._stop.is_set():
            try:
                self.scan()
            except Exception as e:  # noqa: BLE001  (a watcher that dies would let everything through)
                self.hits.append(f"the audit failed: {type(e).__name__}: {e}")
                self.kill()
                return
            if not self.path.exists() and time.time() - self.started > TRANSCRIPT_GRACE and self.proc.poll() is None:
                self.hits.append("no transcript appeared to audit")
                self.kill()
                return
            self._ticks += 1
            if self._ticks % 120 == 0:  # about every 2 minutes: measured and kept with the sitting, nothing stopped on it
                try:
                    gb = footprint_gb(self.proc.pid)
                    if gb > check_max_gb() >= self.peak_gb:
                        log(f"{self.work}: the sitting holds {gb:.0f} GB of memory, more than a replay may here ({check_max_gb():.0f})")
                    self.peak_gb = max(self.peak_gb, gb)
                except Exception:  # noqa: BLE001  (a measurement, never a reason to stop a sitting)
                    pass
            self._stop.wait(1.0)

    def scan(self):
        if not self.path.exists():
            return
        with open(self.path, "rb") as fh:
            fh.seek(self.offset)
            data = fh.read()
        end = data.rfind(b"\n")
        if end < 0:
            return
        self.offset += end + 1
        stop = False
        for line in data[: end + 1].splitlines():  # every line is checked, even after a reason to stop (QA Q6)
            if not line.strip():
                continue
            if self._ending:  # Claude Code's own answer to a call our stop cut off: not from outside
                try:
                    if audit.closed_as_we_stopped(json.loads(line)):
                        continue
                except ValueError:
                    pass
            hits = audit.check_entry(line, self.messages, self.config, self.replies)
            if hits:
                self.hits += hits
                stop = True
                continue
            d = json.loads(line)
            content = (d.get("message") or {}).get("content")
            for x in content if isinstance(content, list) else []:
                if isinstance(x, dict) and d.get("type") == "assistant" and x.get("type") == "tool_use":
                    self.pending.add(x.get("id"))
                elif isinstance(x, dict) and d.get("type") == "user" and x.get("type") == "tool_result":
                    self.pending.discard(x.get("tool_use_id"))
            if d.get("type") == "attachment" and (d.get("attachment") or {}).get("type") == "date":
                m = re.search(r"\d{4}-\d{2}-\d{2}", "".join(x.get("content", "") for x in d.get("rendered") or []))
                self.date_shown = m.group(0) if m else None
            self.meter.add(d)
            if self.work and not self.budget_end:
                self.budget_end = budget.may_paint(self.work, self.meter.usd)
            usage = (d.get("message") or {}).get("usage") if d.get("type") == "assistant" else None
            if usage:
                ctx = sum(usage.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
                self._over = self._over or ctx > self.limit
            # right after a tool result, and only once every call the model sent has its result (it may send a paint
            # and a look together: the look waits for the paint): nothing half done
            if (self._over or self.budget_end) and d.get("type") == "user" and not self.pending:
                self.context_end = self._over and not self.budget_end
                stop = self._ending = True
        if stop:
            self.kill()

    def kill(self):
        if self.proc.poll() is None:
            threading.Thread(target=stop_group, args=(self.proc.pid,), daemon=True).start()


def stop_group(pgid: int):
    """SIGTERM to a process group, then SIGKILL if it is still there after KILL_GRACE (QA Q21)."""
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return
    for _ in range(KILL_GRACE):
        time.sleep(1)
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def claude_cmd(studio: Path, run: Path, message: str, sid: str, model: str, effort: str, replies: Path) -> list[str]:
    """Claude Code for one sitting, isolated (RUN-13, RUN-14); its MCP config is written to the run folder."""
    mcp = run / "mcp.json"
    mcp.write_text(json.dumps({"mcpServers": {"easel": {"command": str(NODE), "args": [str(EASEL_MCP), str(studio), str(replies)]}}}))
    return [str(CLAUDE), "-p", message, "--session-id", sid, "--model", model, "--effort", effort,
            "--system-prompt", (TEXTS / "system_prompt.md").read_text().strip(),
            "--tools", "", "--allowedTools", ",".join(f"mcp__easel__{t}" for t in TOOLS),
            "--strict-mcp-config", "--mcp-config", str(mcp),
            "--setting-sources", "", "--settings", str(TEXTS / "settings.json"),
            "--disable-slash-commands", "--thinking-display", "summarized",
            "--output-format", "stream-json", "--verbose"]


def whiteroom(artist: Artist) -> list[str]:
    """NFR-9: the prepared studio, the messages and the system prompt. Our texts get the full word list; the
    artist's own (notebook, toolkit, its wall cards and the index made from its titles) only private words (QA Q5)."""
    ours = {BRIEF, JOURNAL, *NOTES.values()}
    if artist.commissioned:
        # the owner's own words to this painter may speak of screens, viewers and painters of the past: a commission
        # studio's brief is held to the private words only (the owner, 2026-11-23). What we wrote of it (texts/) is
        # checked with the full list by tools/whiteroom.py, as every text is
        ours -= {BRIEF}
    hits = audit.scan_studio(artist.studio, ours)
    for name, text in messages().items():
        hits += audit.scan_text(f"messages.{name}", text, True)
    hits += audit.scan_text("system_prompt", (TEXTS / "system_prompt.md").read_text(), True)
    return hits


def a_model(a: Artist) -> str:
    return json.loads((a.home / "birth.json").read_text())["model"]


def a_local(a: Artist) -> dict | None:
    """The local model's server, for a painter born on one (config.artist_env); None for one on Claude."""
    return json.loads((a.home / "birth.json").read_text()).get("local")


def a_effort(a: Artist) -> str:
    return json.loads((a.home / "birth.json").read_text())["effort"]


def model_seen(sittings: list[dict]) -> list[str]:
    seen = []
    for rec in sittings:
        p = Path(rec["transcript"])
        if not p.exists():
            continue
        for line in p.read_text().splitlines():
            try:
                m = (json.loads(line).get("message") or {}).get("model")
            except (ValueError, AttributeError):
                continue
            if m and not m.startswith("<") and m not in seen:  # not Claude Code's own "<synthetic>" entries
                seen.append(m)
    return seen


def strip_profile(config: Path):
    """Claude Code shows the model the account's email as "the user's email" when its stored profile has one
    (spike section 3). Removed before every launch; NFR-10 catches it if Claude Code puts it back mid-sitting."""
    p = config / ".claude.json"
    if not p.exists():
        return
    d = json.loads(p.read_text())
    acct = d.get("oauthAccount") or {}
    keys = [k for k in ("emailAddress", "displayName", "fullName", "organizationName") if k in acct]
    if keys:
        for k in keys:
            acct.pop(k)
        p.write_text(json.dumps(d, indent=2))


def last_result(stream: Path) -> dict | None:
    res = None
    if stream.exists():
        for line in stream.read_text(errors="replace").splitlines():
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if isinstance(d, dict) and d.get("type") == "result":
                res = d
    return res


# a usage limit, not a transient rate limit (a 429 is a crash: retried soon, QA Q10)
LIMIT_RE = re.compile(r"(session|weekly|usage|5-hour|opus) limit|limit reached", re.I)


def is_limit(text: str) -> bool:
    return bool(LIMIT_RE.search(text))


def reset_time(text: str, now_: datetime | None = None) -> float | None:
    """The epoch of "resets 3pm" / "resets 3:30pm" / "resets Mon 9am" in a limit message (local time), or None.
    A time up to two hours past (the message read just after the hour) means "now", not a day or a week later."""
    m = re.search(r"resets?\s+(?:at\s+)?(?:(Mon|Tue|Wed|Thu|Fri|Sat|Sun)\w*\s+)?(\d{1,2})(?::(\d{2}))?\s*([ap]m)", text, re.I)
    if not m:
        return None
    ref = now_ or datetime.now()
    day, h, mi, ap = m.group(1), int(m.group(2)) % 12, int(m.group(3) or 0), m.group(4).lower()
    h += 12 if ap == "pm" else 0
    t = ref.replace(hour=h, minute=mi, second=0, microsecond=0)
    if day:
        days = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
        t += timedelta(days=(days.index(day.lower()[:3]) - t.weekday()) % 7)
    if timedelta(0) <= ref - t <= timedelta(hours=2):
        return ref.timestamp() + 60
    while t <= ref:
        t += timedelta(days=7 if day else 1)
    return t.timestamp() + 60  # a minute's grace
