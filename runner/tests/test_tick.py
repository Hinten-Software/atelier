#!/usr/bin/env python3
"""The tick's count of new works (DATA/run/starts-left, the owner 2026-10-10): with 1 left it starts one work and
leaves 0; with 0 it starts none; without the file it starts as before. Nothing paints: the start is recorded only.

    python3 runner/tests/test_tick.py
"""
import argparse, os, shutil, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = Path(f"/Users/Shared/atelier/t{os.getpid() % 10000}")
os.environ |= {"ATELIER_DATA": str(DATA), "ATELIER_SECRETS": str(DATA / "secrets"), "ATELIER_WINDOW": "always"}
sys.path.insert(0, str(HERE.parent))
import atelier  # noqa: E402
import budget  # noqa: E402

atelier.doctor = lambda: []  # the night's preconditions (token, easels, Pillow): not this test's

failed = 0
started = []


def check(what, cond, detail=""):
    global failed
    failed += not cond
    print(f"{'ok  ' if cond else 'FAIL'} {what}{'' if cond else ': ' + str(detail)}")


class FakeArtist:
    def __init__(self, id):
        self.name = f"Studio {id}"
        self.paused = False

    def works(self):
        return []


def tick():
    started.clear()
    atelier.cmd_tick(argparse.Namespace())
    return list(started)


def main():
    shutil.rmtree(DATA, ignore_errors=True)
    (DATA / "run").mkdir(parents=True)
    atelier.open_work = lambda: None
    atelier.registry = lambda: {"i": {}}
    atelier.Artist = FakeArtist
    atelier.cmd_paint = lambda a: started.append(a.artist)
    budget.spent_today = lambda: 0.0
    # the pace (2026-10-13): a studio's own night of the week, one work a week
    from datetime import datetime
    night = lambda t: atelier.tonights_studio(datetime.fromisoformat(t))
    check("Sunday night is Studio I's, also after midnight", night("2026-10-18 23:30") == "i" and night("2026-10-19 03:00") == "i")
    check("Tuesday night is II's, Thursday night III's", night("2026-10-20 23:30") == "ii" and night("2026-10-22 23:10") == "iii")
    check("Monday night is no one's", night("2026-10-19 23:30") is None and night("2026-10-20 06:00") is None)
    atelier.tonights_studio = lambda: None
    check("no studio's night: nothing starts", tick() == [])
    atelier.tonights_studio = lambda: "i"
    atelier.started_lately = lambda id: True
    check("a studio that painted this week: nothing starts", tick() == [])
    atelier.started_lately = lambda id: False
    try:
        (DATA / "run" / "until").write_text("2099-01-01T00:00:00+00:00\n")
        left = DATA / "run" / "starts-left"
        left.write_text("1\n")
        check("one left: one work starts", tick() == ["i"])
        check("... and none is left", left.read_text().strip() == "0")
        check("none left: nothing starts", tick() == [] and left.read_text().strip() == "0")
        left.unlink()
        check("no count: starts as before", tick() == ["i"] and not left.exists())
        # the studios opened for the run: any hour, no daily cap; once the count is used up and nothing is open,
        # the night window and the cap again
        budget.WINDOW = "23-7"
        opened = DATA / "run" / "open"
        opened.touch()
        check("open: any hour, no daily cap", budget.window() == "always" and budget.daily_cap() == float("inf"))
        left.write_text("0\n")
        check("run done: nothing starts, the night window and the cap again", tick() == [] and not opened.exists()
              and budget.window() == "23-7" and budget.daily_cap() == budget.DAILY_USD, budget.window())
        # the owner's manual run (atelier now): the open flag names its work, and goes when that work has ended
        import json
        st = DATA / "run" / "ii-012" / "state.json"
        st.parent.mkdir(parents=True)
        st.write_text(json.dumps({"state": "sitting"}))
        opened.write_text("ii-012\n")
        atelier.close_run()
        check("a manual run's work is painting: the studios stay open", opened.exists() and budget.window() == "always")
        st.write_text(json.dumps({"state": "finished"}))
        left.write_text("0\n")
        check("... and it has ended: the night window and the cap again, nothing starts", tick() == [] and not opened.exists()
              and budget.window() == "23-7")
        left.unlink()
        check("a model as the owner writes it", [atelier.model_id(x) for x in ("fable-5.2", "Opus 5.5", "claude-sonnet-5-5")]
              == ["claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5"])
        check("... with its effort", atelier.given(argparse.Namespace(model="fable-5.2", effort="medium"))
              == ("claude-fable-5-2", "medium"))
        left.write_text("0\n")
        budget.WINDOW = "always"
        (DATA / "run" / "until").write_text("2000-01-01T00:00:00+00:00\n")
        opened.touch()
        check("the go ended: the studios are closed again", tick() == [] and not opened.exists())
        left.write_text("1\n")
        check("after the standing go: nothing starts, the count is kept", tick() == [] and left.read_text().strip() == "1")
        left.unlink()
        (DATA / "run" / "until").write_text("2099-01-01T00:00:00+00:00\n")
        # a work the audit stopped (not Claude's classifier): in the window it is set aside so the night goes on,
        # outside it waits for a person (the owner, 2026-10-11)
        stopped = type("W", (), {"id": "ii-007", "state": {"state": "stopped", "hits": ["attachment 'date' differs"]},
                                 "artist": type("A", (), {"studio": DATA / "no-studio"})()})()
        withdrawn = []
        atelier.open_work = lambda: stopped
        atelier.runner_alive = lambda w: False
        atelier.classifier_misfire = lambda w: False
        atelier.cmd_withdraw = lambda a: withdrawn.append(a.why)
        budget.WINDOW = "always"
        check("a stop in the window is set aside", tick() == [] and len(withdrawn) == 1
              and withdrawn[0].startswith("auto: set aside") and "date" in withdrawn[0], withdrawn)
        budget.in_window = lambda: False
        withdrawn.clear()
        check("a stop outside the window waits for a person", tick() == [] and not withdrawn)
        # Claude's classifier stopped the first reply: the same work starts afresh, twice at most, then is set aside
        studio = DATA / "studio"
        (studio / "bin").mkdir(parents=True)
        (studio / "bin" / "easel").write_text("#!/bin/sh\n")
        (studio / "bin" / "easel").chmod(0o755)
        events, detached = [], []
        misfit = type("W", (), {"id": "iii-007", "artist": type("A", (), {"studio": studio, "root": studio.parent})(),
                                "set": lambda self, st: self.state.update(state=st)})()
        misfit.state = {"state": "stopped", "sittings": [{"n": 1, "how": "audit"}], "hits": ["a safety classifier's notice"],
                        "contaminated": True}
        atelier.open_work = lambda: misfit
        atelier.classifier_misfire = lambda w: True
        atelier.event = events.append
        atelier.detach = detached.append
        budget.in_window = lambda: True
        withdrawn.clear()
        tick()
        s = misfit.state
        check("a classifier stop starts the work afresh", s["state"] == "prepared" and detached == [misfit] and not withdrawn
              and s["sittings"] == [] and s["hits"] == [] and not s["contaminated"], s)
        check("... the stopped sitting is kept, and logged", len(s["restarted"]) == 1
              and s["restarted"][0]["hits"] == ["a safety classifier's notice"] and "afresh" in events[-1], events)
        s.update(state="stopped", sittings=[{"n": 1, "how": "audit"}], hits=["a safety classifier's notice"])
        tick()
        check("a second one: afresh again", s["state"] == "prepared" and len(s["restarted"]) == 2 and not withdrawn)
        s.update(state="stopped", sittings=[{"n": 1, "how": "audit"}], hits=["a safety classifier's notice"])
        tick()
        check("a third: set aside", len(withdrawn) == 1 and "classifier" in withdrawn[0] and len(s["restarted"]) == 2, withdrawn)
        # a work under way that the audit stopped for the harness's own goes on by itself, twice; a leak never does
        (studio / "paintings" / "lua").mkdir(parents=True)
        (studio / "paintings" / "lua" / "painting.lua").write_text("--@ chunk 1\nwait(1)\n")
        atelier.classifier_misfire = lambda w: False
        withdrawn.clear(); detached.clear()
        s.pop("continued", None)
        s.update(state="stopped", sittings=[{"n": 1, "how": "audit"}], hits=["text the runner didn't send: 'x'"], contaminated=True)
        budget.in_window = lambda: False
        tick()
        check("a stop under way, the harness's own: the work goes on, at any hour", s["state"] == "resumed" and detached == [misfit]
              and not withdrawn and not s["contaminated"] and s["hits"] and len(s["continued"]) == 1 and "goes on" in events[-1], s)
        s.update(state="stopped", contaminated=True, hits=s["hits"] + ["line 9: private word 'x'"])
        tick()
        check("a leak waits for a person outside the window", s["state"] == "stopped" and s["contaminated"] and len(detached) == 1 and not withdrawn, s)
        budget.in_window = lambda: True
        tick()
        check("... and is set aside in it", len(withdrawn) == 1, withdrawn)
        withdrawn.clear()
        s.update(state="stopped", contaminated=True, hits=s["hits"][:1] + ["a tool result the easel didn't send: 'y'"])
        tick()
        check("a second stop of the harness's own: on again", s["state"] == "resumed" and len(s["continued"]) == 2 and not withdrawn, s)
        s.update(state="stopped", contaminated=True, hits=s["hits"] + ["text the runner didn't send: 'z'"])
        tick()
        check("a third: set aside", len(withdrawn) == 1 and s["state"] == "stopped" and len(s["continued"]) == 2, withdrawn)
        (studio / "paintings" / "lua" / "painting.lua").unlink()
        s.pop("continued", None)
        s.update(state="stopped", sittings=[{"n": 1, "how": "audit"}], hits=["text the runner didn't send: 'x'"], contaminated=True)
        withdrawn.clear()
        tick()
        check("a stop before any paint is set aside as before", len(withdrawn) == 1 and "continued" not in s, s)
        atelier.classifier_misfire = lambda w: True
        # no new work on less of the day's budget than a work costs
        keep = atelier.open_work, budget.spent_today, budget.daily_cap, atelier.started_lately, atelier.tonights_studio
        atelier.open_work, atelier.started_lately, atelier.tonights_studio = (lambda: None), (lambda id: False), (lambda: "i")
        budget.daily_cap = lambda: 20.0
        budget.spent_today = lambda: 9.62
        check("$10.38 left of the day: nothing starts", tick() == [])
        budget.spent_today = lambda: 7.0
        check("$13 left: the work starts", tick() == ["i"])
        # no new work on a disk without room for one (2026-12-04: a full disk orphaned iii-016)
        os.environ |= {"ATELIER_TEST": "1", "ATELIER_FAKE_FREE_GB": "20"}
        check("20 GB free: nothing starts", tick() == [])
        os.environ.pop("ATELIER_FAKE_FREE_GB"), os.environ.pop("ATELIER_TEST")
        check("... and with room it starts", tick() == ["i"])

        class W:  # the tick's own resumes of one work are bounded
            id = "x-001"
            state = {"state": "finishing", "sittings": [], "finish_done": []}

            def save(self):
                pass
        w, n = W(), 0
        for _ in range(6):
            (w.state.get("auto_resume") or {}).update(next=None)  # as if the wait had passed
            n += atelier.may_auto_resume(w)
        check("a work resumed three times without progress is parked", n == 3 and w.state["auto_resume"].get("parked"), w.state)
        w.state["finish_done"].append("canvas")
        check("... progress starts the count again", atelier.may_auto_resume(w))
        atelier.open_work, budget.spent_today, budget.daily_cap, atelier.started_lately, atelier.tonights_studio = keep
        # a failed export is tried again by the tick
        exported = []
        atelier.export_now = lambda: exported.append(1)
        (DATA / "run" / "export-failed").write_text("x\n")
        tick()
        check("a failed export is tried again", exported == [1])
        (DATA / "run" / "export-failed").unlink()
        tick()
        check("... and not when the last one went well", exported == [1])
        # a run that waits for the open work to end (atelier now --after, 2026-11-23)
        ran, real_now, opened = [], atelier.cmd_now, [object()]
        atelier.open_work = lambda: opened[0] if opened else None
        atelier.runner_alive = lambda w: True
        atelier.registry = lambda: {"i": {}, "iv": {}}
        ns = lambda **k: argparse.Namespace(**({"studio": "iv", "theme": None, "box": None, "commission": None, "model": None, "effort": None, "after": True} | k))
        real_now(ns())
        check("now --after: the run waits", '"studio": "iv"' in atelier.AFTER.read_text())
        try:
            real_now(ns()); again = ""
        except SystemExit as e:
            again = str(e)
        check("... and a second one is refused", "already waiting" in again, again)
        atelier.cmd_now = lambda a: ran.append((a.studio, a.after))
        tick()
        check("while the work is open nothing starts", ran == [] and atelier.AFTER.exists())
        opened.clear()
        tick()
        check("once it has ended the tick starts the run, as the owner's own", ran == [("iv", False)] and not atelier.AFTER.exists(), ran)
        tick()
        check("... once", ran == [("iv", False)])
        atelier.cmd_now = real_now
    finally:
        shutil.rmtree(DATA, ignore_errors=True)
    print("all passed" if not failed else f"{failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
