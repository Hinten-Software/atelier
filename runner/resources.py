"""The machine's own budget: free disk (and what is asked of it before a step starts). Money has budget.py; until
2026-12-05 the disk had nothing, and a full one (2026-12-04) orphaned iii-016, failed every export and silenced the
report. Nothing here writes to the disk it measures."""
import os
import shutil
from pathlib import Path

from config import DATA, ROOTS

# GB that must be free before a step starts. A 4800 px work takes about 55 GB at its peak (a ground, replay.ckpt,
# live.ckpt at close, the replay check's save); a sitting about 30; a replay check 15-20; "running": the floor a
# check under way is stopped at. ATELIER_FLOOR_<KIND> overrides one.
FLOORS = {"work": 60, "sitting": 40, "check": 30, "export": 5, "running": 8}
LOW_GB = 80  # the report and the heartbeat say so below this


def floor(kind: str) -> float:
    return float(os.environ.get(f"ATELIER_FLOOR_{kind.upper()}", FLOORS[kind]))


def free_gb() -> float:
    """Free space, in GB, on the volume(s) the store and the studios are on: the least of them."""
    if os.environ.get("ATELIER_TEST") == "1" and os.environ.get("ATELIER_FAKE_FREE_GB"):  # tests only
        return float(os.environ["ATELIER_FAKE_FREE_GB"])
    seen = []
    for p in (DATA, ROOTS, Path.home()):
        try:
            seen.append(shutil.disk_usage(p).free / 2**30)
        except OSError:
            pass
    return min(seen) if seen else 0.0


def short(kind: str) -> str | None:
    """Why this step can't start (too little free disk), or None if it can."""
    free, need = free_gb(), floor(kind)
    return None if free >= need else f"the disk has {free:.0f} GB free, less than the {need:.0f} GB a {kind} needs here"


def write_atomic(path: Path, text: str):
    """A control file written whole or not at all (a full disk truncated them in place: run/backup-at, 2026-12-05)."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)


GROUNDS_GB = float(os.environ.get("ATELIER_GROUNDS_GB", "16"))  # a studio's ground cache, at most


def trim_grounds(home: Path, cap_gb: float = GROUNDS_GB, delete: bool = True) -> int:
    """Bound one ground cache (<home>/.cache/claude-paint/grounds/<build>/<key>.ckpt, 1-8 GB a file; the engine
    never removes one): the folders of every build but the newest go (an easel only reads its own build's), then
    the oldest files until what is left is under the cap. Returns the bytes freed (or that would be)."""
    root = home / ".cache" / "claude-paint" / "grounds"
    builds = sorted((d for d in root.glob("*") if d.is_dir()), key=lambda d: d.stat().st_mtime)
    freed = 0
    for d in builds[:-1]:
        freed += sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
        if delete:
            shutil.rmtree(d, ignore_errors=True)
    files = sorted((f for f in builds[-1].iterdir() if f.is_file()), key=lambda f: f.stat().st_mtime) if builds else []
    total = sum(f.stat().st_size for f in files)
    for f in files:
        if total <= cap_gb * 2**30:
            break
        total -= f.stat().st_size
        freed += f.stat().st_size
        if delete:
            f.unlink(missing_ok=True)
    return freed
