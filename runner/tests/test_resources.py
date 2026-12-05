#!/usr/bin/env python3
"""The machine's budget (runner/resources.py) and the paths a full disk broke on 2026-12-04: the floors, the bound on
a ground cache, a log that can't be written, an export with no room. Nothing paints.

    python3 runner/tests/test_resources.py
"""
import os, shutil, sys, tempfile, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = Path(tempfile.mkdtemp(prefix="atelier-test-"))
os.environ |= {"ATELIER_DATA": str(DATA), "ATELIER_SECRETS": str(DATA / "secrets"), "ATELIER_TEST": "1"}
sys.path.insert(0, str(HERE.parent))
import resources  # noqa: E402
import works  # noqa: E402

failed = 0


def check(what, cond, detail=""):
    global failed
    failed += not cond
    print(f"{'ok  ' if cond else 'FAIL'} {what}{'' if cond else ': ' + str(detail)}")


try:
    os.environ["ATELIER_FAKE_FREE_GB"] = "35"
    check("35 GB free: no new work", "60 GB" in (resources.short("work") or ""))
    check("... no sitting", resources.short("sitting"))
    check("... but a check and an export", not resources.short("check") and not resources.short("export"))
    os.environ["ATELIER_FLOOR_WORK"] = "30"
    check("a floor can be set", not resources.short("work"))
    del os.environ["ATELIER_FLOOR_WORK"]

    # a ground cache: older builds go, then the oldest files over the cap
    g = DATA / "home" / ".cache" / "claude-paint" / "grounds"
    for build, names in (("old", "a"), ("new", "bcd")):
        (g / build).mkdir(parents=True)
        for i, n in enumerate(names):
            f = g / build / f"{n}.ckpt"
            f.write_bytes(b"x" * 1000)
            t = time.time() - (1000 if build == "old" else 100 - i)
            os.utime(f, (t, t))
        t = time.time() - (1000 if build == "old" else 10)
        os.utime(g / build, (t, t))
    check("a dry run removes nothing", resources.trim_grounds(DATA / "home", cap_gb=2500 / 2**30, delete=False) == 2000
          and (g / "old" / "a.ckpt").exists())
    freed = resources.trim_grounds(DATA / "home", cap_gb=2500 / 2**30)
    left = sorted(p.name for p in g.rglob("*.ckpt"))
    check("older builds and the oldest file over the cap go", freed == 2000 and left == ["c.ckpt", "d.ckpt"], (freed, left))
    check("no cache: nothing to do", resources.trim_grounds(DATA / "nobody") == 0)

    resources.write_atomic(DATA / "f", "x")
    check("a control file is written whole", (DATA / "f").read_text() == "x" and not (DATA / "f.tmp").exists())

    # an export with no room is not run, is flagged, and raises nothing
    os.environ["ATELIER_FAKE_FREE_GB"] = "1"
    works.RUN.mkdir(parents=True, exist_ok=True)
    works.export_now()
    check("1 GB free: the export is not run and says so", "not run" in works.EXPORT_FAILED.read_text())

    # a log and a history that can't be written end nothing (iii-016: the export's own failure report raised)
    keep = works.RUN, works.DATA, works.EXPORT_FAILED
    works.RUN = works.DATA = Path("/dev/null/nowhere")
    works.EXPORT_FAILED = works.RUN / "export-failed"
    try:
        works.log("a line")
        works.event("an event")
        works.export_now()
        check("log, event and a failed export's flag never raise", True)
    except Exception as e:  # noqa: BLE001
        check("log, event and a failed export's flag never raise", False, repr(e))
    works.RUN, works.DATA, works.EXPORT_FAILED = keep
finally:
    shutil.rmtree(DATA, ignore_errors=True)
print("all passed" if not failed else f"{failed} failed")
sys.exit(1 if failed else 0)
