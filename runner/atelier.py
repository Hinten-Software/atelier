#!/usr/bin/env python3
"""The atelier's runner (requirements 5.10). Started by a person (Q1); carries a work through its sittings.

    atelier birth                              a new artist (after the probe suite has passed: RUN-16)
    atelier birth --commission                 ... who paints what the owner asks for, in private (commission.py)
    atelier birth --local MODEL                a painter on a local model in LM Studio, in a private store
                                               (tools/local.sh birth --local MODEL: never pushed to the NAS)
    atelier now [studio] [--model M] [--effort E] [--theme TEXT] [--box BOX]
                                               the owner's manual run: one work now, at any hour and outside the daily
                                               cap, for the studio named or the next in the lineup; on the painter's
                                               own model and effort unless given (e.g. --model fable-5.2 --effort medium)
    atelier now <studio> --after               ... once the open work has ended (run/after; the tick starts it)
    atelier paint <artist> [--theme TEXT] [--model M] [--effort E] --by owner|operator
                                               start a work; the runner continues in the background
    atelier commissions [studio]               what a commission studio will paint next (DATA/commissions/<studio>/;
                                               runner/commission.py); `now` and `paint` take --commission NAME for one
                                               out of turn, or --theme "words" for one written on the spot
    atelier status                             the artists, and the open work and its state
    atelier resume [--clear REASON]            continue an interrupted work (a person, after a reboot or a crash);
                                               --clear: continue a work the white-room audit stopped (logged)
    atelier next                               whose night is next
    atelier withdraw --why TEXT                end the open work stopped by the audit as not finished, private (logged)
    atelier tick                               (launchd, every 10 minutes) the owner's standing go: resume or start
    atelier export                             export the site now (the runner does every 2 minutes during a work)
    atelier boxes                              the tube boxes a work can be given (--box)
    atelier sync                               the site to the NAS now (tools/push.sh does it every 2 minutes)
    atelier backup                             the site and the backup to the NAS now
    atelier serve [--host H] [--port P]        serve the export on the LAN
    atelier run <work>                         (internal) the runner itself
"""
import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from config import CLAUDE, DATA, EFFORTS, LOCAL_URL, REPO, model_id  # noqa: E402
import catalog  # noqa: E402
import resources  # noqa: E402
from studio import Artist, birth, close_easel, registry  # noqa: E402
from works import (CURRENT, EXPORT_FAILED, RUN, STANDING, STARTS_LEFT, TERMINAL, Work, event, export_now, log,  # noqa: E402
                   settle_check)


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def open_work() -> Work | None:
    try:
        return Work(CURRENT.read_text().strip()) if CURRENT.exists() else None
    except (OSError, ValueError, KeyError) as e:  # an empty or broken run/current or state: said, not a traceback a tick
        log(f"run/current or its work's state can't be read ({type(e).__name__}: {e}); it needs a person")
        raise SystemExit(1)


def orphans() -> list[str]:
    """Works that have not ended and that run/current doesn't name (iii-016, 2026-12-04): newest first."""
    cur = CURRENT.read_text().strip() if CURRENT.exists() else None
    out = []
    for f in sorted(RUN.glob("*/state.json"), key=lambda f: f.stat().st_mtime, reverse=True):
        try:
            st = json.loads(f.read_text()).get("state")
        except (OSError, ValueError):
            continue
        if st not in TERMINAL and f.parent.name != cur:
            out.append(f.parent.name)
    return out


def adopt_orphan():
    """With no open work, the newest work that hasn't ended becomes the open one again (the tick)."""
    if not CURRENT.exists() and (o := orphans()):
        resources.write_atomic(CURRENT, o[0])
        log(f"tick: {o[0]} had not ended but was no longer the open work; it is again")
        event(f"work {o[0]}: found open with no run/current; taken up again by the tick")


RESUME_WAITS = (10, 30, 120)  # minutes before the tick's 2nd, 3rd try and after the 3rd: then it waits for a person


def may_auto_resume(w: Work) -> bool:
    """The tick's own resumes of one work, bounded: three tries without progress (the same state, sittings and
    finish steps), further apart each time, then parked for a person (2026-12-04: ten resumes of iii-016 in a day,
    each a 26-minute replay onto a full disk). A resume by a person (`atelier resume`) clears it."""
    sig = f"{w.state['state']}:{len(w.state['sittings'])}:{len(w.state.get('finish_done', []))}"
    r = w.state.get("auto_resume") or {}
    if r.get("sig") != sig:
        r = {"sig": sig, "n": 0, "next": None}
    if r["n"] >= len(RESUME_WAITS):
        if not r.get("parked"):
            r["parked"] = datetime.now().isoformat(timespec="seconds")
            w.state["auto_resume"] = r
            w.save()
            log(f"tick: {w.id} was resumed {r['n']} times in {w.state['state']} without progress; it waits for a person")
            event(f"work {w.id}: parked after {r['n']} resumes without progress; it needs a person (atelier status)")
        return False
    if r["next"] and datetime.now().astimezone() < datetime.fromisoformat(r["next"]):
        return False
    r["next"] = (datetime.now().astimezone() + timedelta(minutes=RESUME_WAITS[r["n"]])).isoformat(timespec="seconds")
    r["n"] += 1
    w.state["auto_resume"] = r
    w.save()
    return True


def runner_alive(w: Work) -> bool:
    """The runner of this work is running: its pid is alive, the machine hasn't restarted since it was recorded, and
    the process is that runner (a pid can be reused after a reboot, QA Q15)."""
    from works import boot_time
    f = w.run / "runner.pid"
    if not f.exists():
        return False
    rec = json.loads(f.read_text())
    if rec.get("boot") != boot_time() or not alive(rec["pid"]):
        return False
    cmd = subprocess.run(["/bin/ps", "-o", "command=", "-p", str(rec["pid"])], capture_output=True, text=True).stdout
    return f"run {w.id}" in cmd


def detach(w: Work):
    """The runner as its own process, so the work goes on when the terminal that started it closes."""
    out = open(w.run / "runner.out", "a")
    subprocess.Popen([sys.executable, __file__, "run", w.id], stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                     start_new_session=True, cwd=str(DATA))
    print(f"{w.id}: the runner is painting with {w.artist.name}; `atelier status` shows how it goes")


def cmd_birth(a):
    from config import local_ready
    from probes import probe_ok
    local = {"url": a.local_url, "model": a.local} if a.local else None
    if local and (DATA / "nas.json").exists():
        raise SystemExit("a painter on a local model is born in a private store, not one pushed to the NAS: "
                         "tools/local.sh birth --local MODEL")
    if local and isinstance(ready := local_ready(local), str):
        raise SystemExit(ready)
    if not probe_ok(local).exists() and not a.without_probes:
        raise SystemExit("the probe suite hasn't passed for this harness yet (RUN-16): run runner/probes.py"
                         + (f" --local {a.local}" if local else "") + " first")
    walls = Path(a.walls).expanduser() if a.walls else None
    if walls and not (walls.is_dir() and any(walls.iterdir())):
        raise SystemExit(f"--walls {walls}: no paintings there")
    temperament = None
    if a.temperament:
        temperament = Path(a.temperament).expanduser().read_text()
        if not temperament.strip():
            raise SystemExit(f"--temperament {a.temperament}: the file is empty")
    note = Path(a.temperament_note).expanduser().read_text() if a.temperament_note else None
    if note is not None and not temperament:
        raise SystemExit("--temperament-note goes with --temperament")
    if a.commission and local:
        raise SystemExit("--commission is for a painter in this store; a local painter's store is private already")
    artist = birth(studio=a.studio, walls=walls, temperament=temperament, temperament_note=note, local=local,
                   commission=a.commission,
                   **({"model": a.local} if local else {}))
    rec = json.loads((artist.home / "birth.json").read_text())
    hung = rec["walls_at_birth"]
    event(f"{artist.name} born ({artist.id}), model and effort in the birth record"
          + (f"; {hung} paintings hung before their first work (the owner's, recreated from recollection)" if hung else "")
          + ("; given a temperament by the owner, the first page of their notebook" if rec.get("temperament_note") else "")
          + (f"; on the local model {a.local}" if local else "")
          + ("; a commission studio: it paints what the owner asks for (DATA/commissions), its canvas's shape is given, "
             "its brief is held to the private words only, and nothing of it is exported" if a.commission else ""))
    print(f"{artist.name} ({artist.id}) is born")


def cmd_paint(a):
    if not CLAUDE.exists():
        raise SystemExit(f"no pinned Claude Code at {CLAUDE} (RUN-15)")
    from config import DEFAULT_BOX, boxes
    box = getattr(a, "box", None) or DEFAULT_BOX  # (the tick gives no box: the default)
    if box not in boxes():
        raise SystemExit(f"no box {box!r}; the boxes: {', '.join(boxes())} (tools/build-engine.sh builds them)")
    w = Work.create(Artist(a.artist), a.theme, a.by, box, *given(a), commission_name=getattr(a, "commission", None))
    detach(w)
    return w


def given(a) -> tuple[str | None, str | None]:
    """The model and effort the owner gave for this work (None: the painter's own)."""
    model, effort = getattr(a, "model", None), getattr(a, "effort", None)
    if effort and effort not in EFFORTS:
        raise SystemExit(f"no effort {effort!r}; the efforts: {', '.join(EFFORTS)}")
    return (model_id(model) if model else None), effort


def cmd_now(a):
    """The owner's manual run (2026-11-10): one work now, at any hour and outside the daily cap (DATA/run/open, which
    names the work; the tick removes it once that work has ended), for the studio named or the next in the lineup.
    The weekly nights are unchanged, but a studio that painted in the last 5 days skips its night (started_lately)."""
    import budget
    if a.after:
        # ... once the open work has ended (the owner, 2026-11-23: Studio IV's first, behind i-014): the tick starts it
        if not open_work() and not budget.OPEN.exists():
            raise SystemExit("no work is open: atelier now, without --after")
        if AFTER.exists():
            raise SystemExit(f"a run is already waiting for the open work to end ({AFTER}: {AFTER.read_text().strip()}); remove the file to drop it")
        if a.studio not in registry():
            raise SystemExit(f"--after takes a studio; the studios: {', '.join(registry())}")
        if Artist(a.studio).paused:
            raise SystemExit(f"{Artist(a.studio).name} is on pause ({Artist(a.studio).home / 'paused'}); remove the file to end it")
        given(a)
        AFTER.write_text(json.dumps({k: getattr(a, k) for k in ("studio", "theme", "box", "commission", "model", "effort")}) + "\n")
        event(f"the owner's run for {Artist(a.studio).name} waits for the open work to end (run/after); then it starts at any "
              f"hour and outside the daily cap")
        print(f"{Artist(a.studio).name} starts once the open work has ended ({AFTER})")
        return
    if w := open_work():
        raise SystemExit(f"a work is open: {w.id} (atelier status; --after: start once it has ended)")
    if budget.OPEN.exists():
        raise SystemExit(f"the studios are already open for a run ({budget.OPEN}); atelier status")
    id = a.studio or lineup()[0][1]
    if id not in registry():
        raise SystemExit(f"no studio {id!r}; the studios: {', '.join(registry())}")
    if Artist(id).paused:
        raise SystemExit(f"{Artist(id).name} is on pause ({Artist(id).home / 'paused'}); remove the file to end it")
    if not CLAUDE.exists():
        raise SystemExit(f"no pinned Claude Code at {CLAUDE} (RUN-15)")
    from config import DEFAULT_BOX, boxes
    box = a.box or DEFAULT_BOX
    if box not in boxes():
        raise SystemExit(f"no box {box!r}; the boxes: {', '.join(boxes())} (tools/build-engine.sh builds them)")
    w = Work.create(Artist(id), a.theme, "owner", box, *given(a), commission_name=a.commission)
    budget.OPEN.write_text(w.id + "\n")
    event(f"the owner's run: {w.id} for {w.artist.name} now, on {w.model()}, effort {w.effort()}, at any hour and outside "
          f"the daily cap (run/open); the open flag is removed when it ends and the weekly schedule is unchanged")
    detach(w)
    print(f"{w.id} started for {w.artist.name} on {w.model()}, effort {w.effort()} (atelier status)")


AFTER = RUN / "after"  # the owner's run that waits for the open work to end (atelier now --after)


def start_after() -> bool:
    """The run that waited (atelier now --after), once no work is open. Used up before the start, so one that fails
    is not tried every 10 minutes: the log names why."""
    import budget
    if not AFTER.exists() or open_work() or budget.OPEN.exists():
        return False
    a = argparse.Namespace(**json.loads(AFTER.read_text()), after=False)
    AFTER.unlink()
    log(f"tick: the open work has ended; starting the owner's run that waited for it ({a.studio})")
    try:
        cmd_now(a)
    except SystemExit as e:
        event(f"the owner's run that waited ({a.studio}) did not start: {e}")
    return True


def close_run():
    """The work the studios were opened for (atelier now) has ended: the night window and the daily cap again."""
    import budget
    id = budget.OPEN.read_text().strip() if budget.OPEN.exists() else ""
    st = RUN / id / "state.json"
    if id and (not st.exists() or json.loads(st.read_text())["state"] in TERMINAL):
        budget.OPEN.unlink()
        event(f"the owner's run is done ({id}): painting window {budget.WINDOW} and ${budget.DAILY_USD:.0f} a day again; "
              f"the weekly nights unchanged")


def cmd_run(a):
    w = Work(a.work)
    w.go()


def cmd_status(a):
    reg = registry()
    for id in reg:
        art = Artist(id)
        print(f"{art.name} ({id}): {len(art.finished())} finished, {len(art.works())} works")
    import budget
    print(f"today: ${budget.spent_today():.2f} of ${budget.daily_cap():.0f}; painting window {budget.window()} "
          f"({'open' if budget.in_window() else 'closed'})")
    print(f"disk: {resources.free_gb():.0f} GB free" + (f" (LOW: a new work needs {resources.floor('work'):.0f})" if resources.short("work") else ""))
    for o in orphans():
        print(f"NOT ENDED and not the open work: {o} (the tick takes it up again; `atelier recheck {o}` if its check failed on the machine)")
    w = open_work()
    if not w:
        print("no open work")
        return
    if (w.state.get("auto_resume") or {}).get("parked"):
        print(f"PARKED: the tick resumed {w.id} three times without progress; `atelier resume` once the cause is gone")
    print(f"this work: ${budget.spent_on(w.id):.2f} of ${budget.WORK_USD:.0f}"
          + (f"; studio closed until {w.state.get('closed_until')} ({w.state.get('closed_why')})" if w.state["state"] == "closed" else ""))
    st = w.state["state"]
    if st not in TERMINAL and st != "stopped" and not runner_alive(w):
        st = f"{st} -> interrupted (no runner: `atelier resume` continues it)"
    s = w.state["sittings"]
    print(f"open work {w.id} ({w.artist.name}, {w.state['mode']}): {st}; {len(s)} sittings"
          + (f", last ended {s[-1]['how']}" if s and s[-1].get("how") else ""))
    if w.state.get("hits"):
        print("audit:", *w.state["hits"][:5], sep="\n  ")


def cmd_resume(a):
    w = open_work()
    if not w:
        raise SystemExit("no open work")
    if runner_alive(w):
        raise SystemExit(f"{w.id}: the runner is still going")
    if getattr(a, "by", None) is None:  # a person's resume: the tick's count of its own starts again
        w.state.pop("auto_resume", None)
    st = w.state["state"]
    if st == "stopped":
        if not a.clear:
            raise SystemExit(f"{w.id} was stopped by the white-room audit; continue with --clear 'reason' (logged)")
        event(f"work {w.id}: operator cleared the audit stop: {a.clear}")
    elif st in TERMINAL:
        raise SystemExit(f"{w.id} is {st}")
    elif st == "finishing":  # the artist had finished: finish it, never a new sitting (QA Q8)
        event(f"work {w.id}: finishing resumed by {getattr(a, 'by', 'a person')}")
        detach(w)
        return
    elif st in ("sitting", "interrupted"):
        last = w.state["sittings"][-1] if w.state["sittings"] else None
        if last and not last.get("how"):  # the sitting the reboot or the runner's death cut off
            last.update(how="interrupted", end=last.get("end") or "unknown")
        w.state["involuntary"] += 1
        event(f"work {w.id} resumed by {getattr(a, 'by', 'a person')} after an interruption")
    w.set("resumed")
    detach(w)


def cmd_serve(a):
    """The export, served on this machine's network (M1: the live view on the LAN)."""
    import functools
    import http.server
    site = DATA / "site"
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(site))
    print(f"serving {site} on http://{a.host}:{a.port}/studio/")
    http.server.ThreadingHTTPServer((a.host, a.port), handler).serve_forever()


def cmd_export(a):
    export_now()


def cmd_sync(a):
    """The site to the NAS now (tools/push.sh does it every 2 minutes); from a terminal, which may reach the NAS."""
    subprocess.run(["/bin/bash", str(REPO / "tools" / "push.sh")])
    print(subprocess.run(["tail", "-1", str(DATA / "run" / "nas.log")], capture_output=True, text=True).stdout.strip())


def cmd_backup(a):
    """The site and the backup to the NAS now."""
    subprocess.run(["/bin/bash", str(REPO / "tools" / "push.sh"), "backup"])
    print(subprocess.run(["tail", "-4", str(DATA / "run" / "nas.log")], capture_output=True, text=True).stdout.strip())


def cmd_tick(a):
    """The owner's standing go (2026-10-07; since 2026-10-13 one studio a night, NIGHTS: within the budget, until the
    time in DATA/run/until). Run every 10 minutes by launchd (deploy/mac/): resumes a work a reboot cut off, else starts the
    next studio's work when the window is open and today's budget allows. A work under way that the audit stopped
    for something of the harness's own goes on by itself (carry_on, twice at most); any other audit stop is not cleared:
    in the window it is set aside (withdrawn) so the night goes on, else it waits for a person. No new work starts on
    less than START_USD of the day's budget. A failed export is tried again."""
    import budget
    if EXPORT_FAILED.exists() and not ((w := open_work()) and runner_alive(w)):  # a running work exports on its own
        export_now()
    close_run()
    settle_check()
    adopt_orphan()
    if start_after():
        return
    if not STANDING.exists() or datetime.now().astimezone() >= datetime.fromisoformat(STANDING.read_text().strip()):
        if budget.OPEN.exists():  # the go the studios were opened for has ended: the night window and the cap again
            budget.OPEN.unlink()
            event(f"the owner's go has ended: painting window {budget.WINDOW} and ${budget.DAILY_USD:.0f} a day again")
        return
    w = open_work()
    if w:
        if runner_alive(w) or w.state["state"] in TERMINAL:
            return
        if w.state["state"] == "stopped":
            if classifier_misfire(w) and len(w.state.get("restarted") or []) < RESTARTS:
                # Claude's own safety classifier stopped the painter's first reply before any paint was laid: its notice
                # reached the model, so the audit stopped the sitting. Nothing of the work exists yet, so the same work
                # starts afresh in a new session that has seen none of it (the owner, 2026-10-12: about 1 start in 60,
                # runner/startprobe.py)
                restart(w)
                return
            if classifier_misfire(w) and auto_withdrawn_today() < 3:
                # ... and stopped again after RESTARTS fresh starts: withdrawn (logged, private) and the next work starts
                # (the owner, 2026-10-10; at most 3 a day)
                cmd_withdraw(argparse.Namespace(why="auto: Claude's safety classifier stopped the painter's first reply, "
                                                    "before any paint was laid"))
                return
            if under_way(w) and not leak(new_hits(w)) and len(w.state.get("continued") or []) < CONTINUES:
                carry_on(w)
                return
            if budget.in_window() and auto_withdrawn_today() < 3:
                # any other stop, once the night's painting time has come: set aside (withdrawn, never public) so the
                # night goes on with the next studio; the morning report names it (the owner, 2026-10-11, after ii-007
                # held the queue from midnight to the end). Outside the window it waits for a person, as before.
                hit = (w.state.get("hits") or ["?"])[0]
                cmd_withdraw(argparse.Namespace(why=f"auto: set aside so the night goes on; the audit had stopped it: {hit[:200]}"))
                return
            log(f"tick: {w.id} was stopped by the white-room audit; it waits for a person")
            return
        if resources.short("check" if w.state["state"] == "finishing" else "sitting") or not may_auto_resume(w):
            return  # no room for it now (the report says so), or parked for a person
        log(f"tick: {w.id} has no runner; resuming it")
        cmd_resume(argparse.Namespace(clear=None, by="the tick"))
        return
    starts = int(STARTS_LEFT.read_text().strip()) if STARTS_LEFT.exists() else None
    if starts is not None and starts <= 0:  # the open work, if any, goes on; nothing new starts
        if budget.OPEN.exists():  # the run the studios were opened for is done: the night window and the cap again
            budget.OPEN.unlink()
            event(f"the owner's run is done: painting window {budget.WINDOW} and ${budget.DAILY_USD:.0f} a day again")
        return
    if not budget.in_window() or budget.spent_today() >= budget.daily_cap():
        return
    if budget.daily_cap() - budget.spent_today() < START_USD:
        # no new work on what is left of a day's budget when it can't carry one (ii-015, 2026-11-25: started at 02:36
        # on $10.38 after ii-014 was set aside, closed unfinished at the cap); the open work, if any, goes on regardless
        return
    if budget.window() != "always":  # no new work in a night's last 90 minutes: it would straddle into the next night
        now, end = datetime.now(), int(budget.window().split("-")[1])
        left = (now.replace(hour=end, minute=0, second=0, microsecond=0) - now).total_seconds()
        if 0 < left < 90 * 60:
            return
    id = tonights_studio()
    if id is None or id not in registry() or Artist(id).paused or started_lately(id):
        return
    if (why := resources.short("work")) or (why := "; ".join(doctor())):
        flag = RUN / "no-start"  # said once a night, not every 10 minutes
        if not flag.exists() or flag.read_text().strip() != f"{datetime.now():%F} {why}":
            log(f"tick: no new work tonight yet: {why}")
            event(f"no work started for {Artist(id).name}: {why}")
            try:
                resources.write_atomic(flag, f"{datetime.now():%F} {why}\n")
            except OSError:
                pass
        return
    (RUN / "no-start").unlink(missing_ok=True)
    n = len(Artist(id).works())
    log(f"tick: starting {Artist(id).name}'s work {n + 1} (the owner's standing go until {STANDING.read_text().strip()}"
        + (f", {starts - 1} more after this)" if starts is not None else ")"))
    if starts is not None:
        STARTS_LEFT.write_text(f"{starts - 1}\n")  # used up before the start: a start that fails is not retried forever
    cmd_paint(argparse.Namespace(artist=id, theme=None, by="owner"))


# what a new work needs left of the day's budget to start: about what one costs (2026-11: $9.36 to $16.51)
START_USD = float(os.environ.get("ATELIER_START_USD", "12"))
# a work under way that the audit stopped goes on by itself, this often at most; then it is set aside as before
CONTINUES = 2


def under_way(w: Work) -> bool:
    """Whether paint has been laid: the painting's log holds a chunk."""
    painted = w.artist.studio / "paintings" / "lua" / "painting.lua"
    return painted.exists() and "--@ chunk" in painted.read_text()


def new_hits(w: Work) -> list[str]:
    """The hits of the stop that holds the work now: those since the tick last let it go on."""
    done = (w.state.get("continued") or [{}])[-1].get("hits", 0)
    return (w.state.get("hits") or [])[done:]


def leak(hits: list[str]) -> bool:
    """Whether a hit says something of the owner's reached the painter (audit.private_hits: a private word, an email
    address, a home path). Those wait for a person or are set aside, as every stop did before."""
    return not hits or any(k in h for h in hits for k in ("private word", "an email address", "a home path"))


def carry_on(w: Work):
    """A work under way that the audit stopped for something of the harness's own (a text or tool result the audit
    doesn't know; nothing of the owner's, see leak) goes on in a new sitting, by itself, and may hang (the owner,
    2026-11-25, after ii-014 was set aside 3 h in for a notice of Claude Code's: "the process should be resilient
    enough to finish", getting it done before purity). The new sitting is a fresh session: what the stopped one was
    shown is not in it, and its writes to the notebook, toolkit and journal were rolled back. The hits stay in the
    work's record (state, manifest) and in history.md."""
    s = w.state
    hit = new_hits(w)[0]
    s.setdefault("continued", []).append({"at": datetime.now().astimezone().isoformat(timespec="seconds"), "hits": len(s["hits"])})
    s["contaminated"] = False
    event(f"work {w.id} goes on by the tick after an audit stop ({len(s['continued'])} of {CONTINUES}); it was under way "
          f"and the stop was the harness's own: {hit[:200]}")
    w.set("resumed")
    detach(w)


def classifier_misfire(w: Work) -> bool:
    """Stopped only because Claude's safety classifier's notice reached the model, in its first sitting, no chunk run."""
    hits, sittings = w.state.get("hits") or [], w.state.get("sittings") or []
    painted = (w.artist.studio / "paintings" / "lua" / "painting.lua")
    return (len(sittings) == 1 and bool(hits) and all("safety classifier" in h for h in hits)
            and not (painted.exists() and "--@ chunk" in painted.read_text()))


# each studio's night of the week: runner/catalog.py (a record's own "night" in artists.json, else its default)
def studio_nights() -> dict:
    return catalog.nights(registry())


def tonights_studio(t: datetime | None = None) -> str | None:
    """The studio whose night this is: the evening's weekday (after midnight, the night still belongs to the evening)."""
    t = t or datetime.now()
    evening = (t - timedelta(hours=12)).weekday() if t.hour < 12 else t.weekday()
    return next((a for a, d in studio_nights().items() if d == evening), None)


def last_start(id: str) -> datetime | None:
    """When the studio's newest work began, unless it was set aside (withdrawn): that leaves the night free."""
    works = Artist(id).works()
    if not works:
        return None
    w = works[-1]
    man = json.loads((w / "manifest.json").read_text()) if (w / "manifest.json").exists() else {}
    if str(man.get("why") or "").startswith("withdrawn"):
        return None
    st = RUN / w.name / "state.json"
    start = man.get("start") or (json.loads(st.read_text()).get("created") if st.exists() else None)
    return datetime.fromisoformat(start.replace("Z", "+00:00")) if start else None


def started_lately(id: str, at: datetime | None = None) -> bool:
    """Whether the studio's newest work began in the 5 days before `at` (now) and wasn't set aside: one work a
    week, and its night free again for another start if the first was set aside."""
    began = last_start(id)
    return began is not None and (at or datetime.now(began.tzinfo)) - began < timedelta(days=5)


RESTARTS = 2  # fresh starts for a work whose first reply Claude's classifier stopped, before it is set aside


def restart(w: Work):
    """A work whose first sitting Claude's classifier stopped before any paint was laid (classifier_misfire) starts
    afresh: a new session and the first message, as if the stopped sitting had not been. Nothing of it reaches the new
    one: the sitting's writes to the notebook, toolkit and journal were rolled back when it stopped, and no chunk ran.
    The stopped sitting and its hits are kept in state["restarted"], the manifest and history.md."""
    close_easel(w.artist.studio, w.artist.root)
    s = w.state
    s.setdefault("restarted", []).append({"sittings": s["sittings"], "hits": s["hits"]})
    s.update(sittings=[], hits=[], contaminated=False)
    w.set("prepared")
    event(f"work {w.id} started afresh by the tick (fresh start {len(s['restarted'])} of {RESTARTS}): Claude's safety "
          "classifier had stopped the painter's first reply, before any paint was laid")
    detach(w)


def auto_withdrawn_today() -> int:
    from datetime import date
    h = DATA / "history.md"
    return sum(1 for l in (h.read_text().splitlines() if h.exists() else [])
               if l.startswith(f"- {date.today():%Y-%m-%d}") and "withdrawn by the tick, not finished: auto:" in l)


def doctor() -> list[str]:
    """What a night needs and doesn't have (the tick asks before a new work; `atelier doctor` prints it). Each of
    these has stopped a night before: Pillow gone after a brew upgrade (2026-11-15), a full disk (2026-12-04)."""
    from config import CLAUDE, EASEL_MCP, NODE, PAINTER_EASEL, REPLAY_EASEL, TOKEN
    bad = []
    if why := resources.short("work"):
        bad.append(why)
    try:
        import PIL  # noqa: F401  (the export's web copies)
    except ImportError:
        bad.append(f"Pillow is missing from {sys.executable} (the export needs it)")
    for what, p in (("Claude Code", CLAUDE), ("node", NODE), ("the easel's MCP server", EASEL_MCP),
                    ("the painter's easel", PAINTER_EASEL), ("the replay easel", REPLAY_EASEL)):
        if not Path(p).exists():
            bad.append(f"{what} is missing ({p})")
    if not (TOKEN.exists() and TOKEN.read_text().strip()):
        bad.append(f"no login token ({TOKEN}: tools/save-token.sh)")
    return bad


def cmd_doctor(a):
    bad = doctor()
    print(f"disk: {resources.free_gb():.0f} GB free (a new work needs {resources.floor('work'):.0f})")
    for o in orphans():
        print(f"open with no run/current: {o} (the tick takes the newest up again)")
    print("\n".join(f"MISSING: {b}" for b in bad) if bad else "a night can start")
    raise SystemExit(1 if bad else 0)


def cmd_gc(a):
    """What can go, and how much it frees; `--delete` removes it. Ground caches (every studio's and the owner's:
    since 2026-12-05 the replay check writes none), what ended works left in studios and run folders, cargo's
    build output in other checkouts of this repository, and empty probe folders."""
    import shutil
    from config import ROOTS
    total = 0

    def size(p: Path) -> int:
        return int(subprocess.run(["/usr/bin/du", "-sk", str(p)], capture_output=True, text=True).stdout.split()[0]) * 1024 if p.exists() else 0

    def go(what: str, n: int, do=None, least: int = 50 * 2**20):
        nonlocal total
        if n >= least:
            total += n
            print(f"{n / 2**30:7.1f} GB  {what}")
            if a.delete and do:
                do()
    for id in registry():
        art = Artist(id)
        go(f"{art.name}: ground cache over {resources.GROUNDS_GB:.0f} GB or of older builds", resources.trim_grounds(art.root, delete=a.delete))
    own = Path.home() / ".cache" / "claude-paint" / "grounds"
    go("the owner's ground cache (the replay check no longer uses one)", size(own), lambda: shutil.rmtree(own, ignore_errors=True))
    o = open_work()
    for f in sorted(RUN.glob("*/state.json")):
        if o and o.id == f.parent.name:
            continue
        try:
            w = Work(f.parent.name)
        except (OSError, ValueError, KeyError, SystemExit):
            continue
        latest = max(w.artist.works(), default=None, key=lambda p: int(Path(p).name.split("-")[1])) if w.artist.works() else None
        mine = latest is not None and Path(latest).name == w.id  # the studio still holds this work
        left = [w.run / "check", w.run / "replay-target"] + ([*(w.artist.studio / "out" / "easel").glob("*/*.ckpt*")] if mine else [])
        if w.state["state"] in TERMINAL and "check" in w.state.get("finish_done", []):
            go(f"{w.id}: saves and check folder of a work that has ended and been checked", sum(size(p) for p in left), w.sweep if mine else
               lambda w=w: [shutil.rmtree(w.run / d, ignore_errors=True) for d in ("check", "replay-target")])
        if w.state["state"] in TERMINAL:  # the sittings' raw streams: the package's transcript is the record kept
            raw = [*w.run.glob("*.stream.jsonl")] + [s for s in (DATA / "works" / w.id / "sessions").glob("*.stream.jsonl")
                                                     if s.with_name(s.name.replace(".stream.jsonl", ".jsonl")).exists()]
            go(f"{w.id}: raw streams of its sittings", sum(size(p) for p in raw), lambda raw=raw: [p.unlink(missing_ok=True) for p in raw], least=1)
    r = subprocess.run(["git", "-C", str(REPO), "worktree", "list", "--porcelain"], capture_output=True, text=True).stdout
    trees = [Path(l.removeprefix("worktree ")) for l in r.splitlines() if l.startswith("worktree ")]
    for tree in trees[1:]:  # never the main checkout's (the first listed): the atelier runs on that build
        t = tree / "engine" / "target"
        if tree != REPO and t.is_dir() and not t.is_symlink():
            go(f"cargo's build output in {t.parent.parent}", size(t), lambda t=t: shutil.rmtree(t, ignore_errors=True))
    for p in sorted(ROOTS.glob("probe*")):
        if p.is_dir() and not any(f.is_file() for f in p.rglob("*")):
            if a.delete:
                shutil.rmtree(p, ignore_errors=True)
            print(f"    empty  {p}")
    print(f"{total / 2**30:7.1f} GB  in all" + ("" if a.delete else "  (nothing removed: `atelier gc --delete` does)"))
    print(f"disk: {resources.free_gb():.0f} GB free")


def cmd_recheck(a):
    """Run a work's replay check again (one the machine kept from running, or whose verdict a full disk made):
    a work in finishing goes on from the check; one that has ended gets its record made again, while its studio
    still holds it (the studio's next work clears it)."""
    try:
        w = Work(a.work)
    except (OSError, ValueError):
        raise SystemExit(f"no work {a.work!r}")
    if (o := open_work()) and (o.id != w.id or runner_alive(o)):
        raise SystemExit(f"a work is open ({o.id}): a replay beside a painter's easel outgrows the machine")
    if why := resources.short("check"):
        raise SystemExit(f"no check now: {why}")
    log_, pkg_log = w.artist.studio / "paintings" / "lua" / "painting.lua", w.pkg / "painting.lua"
    if not log_.exists() or (pkg_log.exists() and log_.read_bytes() != pkg_log.read_bytes()):
        raise SystemExit(f"{w.artist.name}'s studio no longer holds {w.id} (its log there differs from the work's)")
    done = w.state.setdefault("finish_done", [])
    old = w.state.get("verdict")
    if "check" in done:
        done.remove("check")
    w.state.pop("auto_resume", None)
    w.save()
    event(f"work {w.id}: replay check run again by a person (it was: {old})")
    if w.state["state"] == "finishing":
        if not CURRENT.exists():
            resources.write_atomic(CURRENT, w.id)
        detach(w)
    elif w.state["state"] in TERMINAL:
        w.check()
        w.sweep()
        export_now()
        event(f"work {w.id}: replay {w.state['verdict']}")
        print(f"{w.id}: {w.state['verdict']}")
    else:
        raise SystemExit(f"{w.id} is {w.state['state']}: `atelier resume` continues it")


def cmd_withdraw(a):
    """A work the audit stopped, ended by a person instead of resumed: not finished, contaminated (never public), its
    reason in its manifest and in history.md. Its notebook edits were rolled back when it stopped."""
    from works import now
    w = open_work()
    if not w:
        raise SystemExit("no open work")
    if w.state["state"] != "stopped":
        raise SystemExit(f"{w.id} is {w.state['state']}: only a work the audit stopped is withdrawn")
    close_easel(w.artist.studio, w.artist.root)
    s = w.state
    manifest = {"id": w.id, "artist": s["artist"], "studio": w.artist.name, "number": s["number"], "title": None,
                "mode": s["mode"], "theme": s["theme"], "box": s.get("box"), "started_by": s["started_by"],
                "start": s["created"], "end": now(), "pauses": s.get("pauses", []),
                "sittings": [{k: r.get(k) for k in ("n", "start", "end", "how")} for r in s["sittings"]],
                "audit_hits": s["hits"], "contaminated": True, "restarted": s.get("restarted", []), "replay": None, "replay_verified": False,
                "finished": False, "why": f"withdrawn: {a.why}"}
    (w.pkg / "manifest.json").write_text(json.dumps(manifest, indent=1))
    w.set("not-finished", why=f"withdrawn: {a.why}")
    CURRENT.unlink(missing_ok=True)
    event(f"work {w.id} withdrawn by {'the tick' if a.why.startswith('auto:') else 'a person'}, not finished: {a.why}")
    print(f"{w.id} withdrawn; the next work can start")


def cmd_boxes(a):
    from config import DEFAULT_BOX, PAINTER_BOXES, boxes
    for b in boxes():
        n = sum(1 for l in (PAINTER_BOXES / b / "tubes.md").read_text().splitlines()[2:] if l.startswith("|"))
        print(f"{b}: {n} tubes{' (default)' if b == DEFAULT_BOX else ''}")


def cmd_commissions(a):
    import commission
    ids = [a.studio] if a.studio else [id for id in registry() if Artist(id).commissioned]
    if not ids:
        raise SystemExit("no commission studio yet (atelier birth --commission)")
    for id in ids:
        if not Artist(id).commissioned:
            raise SystemExit(f"{Artist(id).name} takes no commissions")
        print(f"{Artist(id).name}: {commission.listing(id)}")


def cmd_next(a):
    """Each studio's next night (NIGHTS): its weekday, and not within 5 days of its last start (started_lately)."""
    tonight = this_evening()
    for night, id in lineup():
        when = "tonight" if night.date() == tonight else f"{night:%A} night, {night:%-d %B}"
        print(f"{Artist(id).name}: {when} ({len(Artist(id).works())} works so far)")
    for id in (x for x in registry() if Artist(x).paused):
        print(f"{Artist(id).name}: on pause")


def this_evening():
    t = datetime.now()
    return ((t - timedelta(hours=12)) if t.hour < 12 else t).date()


def lineup() -> list[tuple[datetime, str]]:
    """The studios in the order of their next nights: (the night's 23:00, the studio)."""
    reg = registry()
    if not reg:
        raise SystemExit("no artists yet")
    tonight, nights = this_evening(), []
    for id in (x for x in reg if x in studio_nights() and not Artist(x).paused):
        night = datetime.combine(tonight + timedelta(days=(studio_nights()[id] - tonight.weekday()) % 7), datetime.min.time()).replace(hour=23).astimezone()
        while started_lately(id, night):  # painted this week: its night next week
            night += timedelta(days=7)
        nights.append((night, id))
    return sorted(nights)


def main():
    p = argparse.ArgumentParser(prog="atelier", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("birth")
    b.add_argument("--without-probes", action="store_true", help=argparse.SUPPRESS)
    b.add_argument("--studio", help="which studio to birth (i, ii, iii); default the first not yet born")
    b.add_argument("--commission", action="store_true",
                   help="a studio that paints what the owner asks for, in private (runner/commission.py)")
    b.add_argument("--walls", help="a folder of paintings named 1, 2, ... to hang before the first work")
    b.add_argument("--temperament", help="a text file: the owner's temperament for the painter, their notebook's first page")
    b.add_argument("--temperament-note", help="a text file: what visitors read about the temperament (first line: its heading)")
    b.add_argument("--local", metavar="MODEL", help="a painter on this model in LM Studio (its id, as `lms ls` gives it)")
    b.add_argument("--local-url", default=LOCAL_URL, help=f"LM Studio's server (default {LOCAL_URL})")
    pp = sub.add_parser("paint")
    pp.add_argument("artist")
    pp.add_argument("--theme")
    pp.add_argument("--box", help="the tube box this work is painted from (default: every; `atelier boxes` lists them)")
    pp.add_argument("--by", required=True, choices=["owner", "operator"])
    nw = sub.add_parser("now")
    nw.add_argument("studio", nargs="?", help="i, ii or iii (default: the next in the lineup, `atelier next`)")
    nw.add_argument("--theme")
    nw.add_argument("--after", action="store_true", help="start once the open work has ended (the tick does), not now")
    nw.add_argument("--box", help="the tube box this work is painted from (default: every)")
    for x in (pp, nw):
        x.add_argument("--commission", metavar="NAME", help="a commission studio: this file of DATA/commissions/<studio>/, out of turn")
    cm = sub.add_parser("commissions")
    cm.add_argument("studio", nargs="?")
    for x in (pp, nw):
        x.add_argument("--model", help="this work's model, e.g. fable-5.2, opus-5.5, sonnet-5.5 (default: the painter's own)")
        x.add_argument("--effort", choices=EFFORTS, help="this work's effort (default: the painter's own)")
    r = sub.add_parser("run")
    r.add_argument("work")
    sub.add_parser("status")
    rs = sub.add_parser("resume")
    rs.add_argument("--clear")
    sub.add_parser("next")
    sub.add_parser("tick")
    sv = sub.add_parser("serve")
    sv.add_argument("--host", default="0.0.0.0")
    sv.add_argument("--port", type=int, default=8800)
    sub.add_parser("export")
    sub.add_parser("boxes")
    wd = sub.add_parser("withdraw")
    wd.add_argument("--why", required=True)
    sub.add_parser("doctor")
    gc = sub.add_parser("gc")
    gc.add_argument("--delete", action="store_true")
    rc = sub.add_parser("recheck")
    rc.add_argument("work")
    sub.add_parser("sync")
    sub.add_parser("backup")
    a = p.parse_args()
    DATA.mkdir(parents=True, exist_ok=True)
    DATA.chmod(0o700)
    globals()[f"cmd_{a.cmd}"](a)


if __name__ == "__main__":
    main()
