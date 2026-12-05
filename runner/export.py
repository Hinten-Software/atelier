#!/usr/bin/env python3
"""The public export (requirements REC-3, REC-7, REC-8): WORK/site/ (WORK is the store, DATA, unless ATELIER_WORK
names another folder: the NAS's publisher reads the store read-only and builds in a folder of its own).

    python3 runner/export.py

Builds a session farm (WORK/run/farm/w-<work>/, links to each sitting's transcript: finished works' copies in their
packages, the open work's live transcripts), runs claude-paint's static exporter over it, adds data/works.json
(the public fields of each work and the birth records), then scans everything it wrote for private strings. A hit
removes nothing and publishes nothing: the export stops with the reason.
"""
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from audit import private_hits  # noqa: E402
from config import DATA, PRIVATE_WORDS, REPO, WORK  # noqa: E402

SITE = WORK / "site"            # what is served and pushed: only ever a clean export (QA Q13)
STAGE = WORK / "run" / "stage"  # where the export is built and scanned
BLOCKED = WORK / "run" / "export-blocked.txt"
FARM = WORK / "run" / "farm"
# what may be published (REC-8): the viewer, its data per work (events, looks and their web copies, the painting's
# log), the final renders, works.json
ALLOWED = re.compile(r"^(studio/(index\.html|data/sessions\.json|data/w-[a-z]+-\d{3}/(events\.json|"
                     r"(img|t|v)/\d+\.(png|jpg|webp)|file/paintings/lua/painting\.lua|final(-t|-m|-f)?\.jpg)|viewer-\d+\.js|data/walls-[a-z]+/\d+\.jpg))$|^data/(works|essays)\.json$"
                     # the atelier's own pages (site/ in the repository)
                     r"|^(index\.html|robots\.txt|favicon\.(png|ico)|apple-touch-icon\.png|(about|walls|work|notes|essays)/index\.html|assets/atelier\.(css|js))$"
                     # their pages of their own, the site's map and its summary for language models (runner/pages.py)
                     r"|^((walls/[a-z]+|work/[a-z]+-\d{3}|essays/[a-z0-9]+(-[a-z0-9]+)*)/index\.html|sitemap\.xml|llms\.txt)$")
NOTES_SETTINGS = DATA / "notes.json"  # {"sitekey": "<the Turnstile widget's public site key>"} (deploy/notes)
PAGES = REPO / "site"
# the walls' and the door's copies of a finished painting, and its full size (None) for a close look: a JPEG of the
# whole painting, a fifth to a tenth of the PNG (2026-10-13: 0.8-2.6 MB at 4800 px)
# final-m.jpg (since 2026-12-05): between the page's 1600 px and the whole 4800, for dense screens
FINAL_WEB = {"final.jpg": 1600, "final-t.jpg": 640, "final-m.jpg": 2880, "final-f.jpg": None}
PUBLIC_MANIFEST = ("id", "studio", "number", "title", "mode", "theme", "box", "start", "end", "model", "effort", "claude_code",
                   "replay_verified", "finished", "contaminated")
CANARY = "35396958-eb10-44fe-8f7d-0720fe551f10"  # public on purpose (README, every page: REC-9)
# a NAS's own folders beside files written to it (DSM: metadata, recycle bin, snapshots): never read, never published
NAS_OWN = ("@eaDir", "#recycle", "#snapshot")
UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
IP_RE = re.compile(r"\b(?:10|192\.168|172\.(?:1[6-9]|2\d|3[01]))(?:\.\d{1,3}){2,3}\b")  # 127.x (loopback) names no machine


def private_artists() -> set[str]:
    """Painters on a local model (the owner, 2026-10-22: tried in private first), in a store pushed to the NAS: none
    of theirs is exported there. They belong in a store of their own (tools/local.sh), whose export stays on the Mac."""
    births = {p.parent.name: json.loads(p.read_text()) for p in (DATA / "artists").glob("*/birth.json")}
    # ... and a studio born private (a commission studio, the owner 2026-11-23): never exported, with or without a NAS
    nas = (DATA / "nas.json").exists()
    return {id for id, b in births.items() if b.get("private") or (nas and b.get("local"))}


def hidden(rel: Path) -> bool:
    """A dot-file or a NAS's own folder, anywhere in the path: not ours, never published."""
    return any(part.startswith(".") or part in NAS_OWN for part in rel.parts)


def farm():
    """Each work's transcripts, in sitting order, as the viewer's per-painter session folders."""
    for old in FARM.glob("w-*/*"):
        old.unlink()
    works, private = [], private_artists()
    for w in sorted((DATA / "works").glob("*-[0-9][0-9][0-9]")):
        if w.name.split("-")[0] in private:
            continue
        sf = DATA / "run" / w.name / "state.json"
        state = json.loads(sf.read_text()) if sf.exists() else {}
        man = json.loads((w / "manifest.json").read_text()) if (w / "manifest.json").exists() else {}
        if state.get("contaminated") or man.get("contaminated") or (not state and not man):
            continue  # stopped by the white-room audit: private unless the operator releases it (QA Q20)
        works.append(w)
        d = FARM / f"w-{w.name}"
        d.mkdir(parents=True, exist_ok=True)
        for rec in state.get("sittings", []):
            packaged = w / "sessions" / f"{rec['session']}.jsonl"
            src = packaged if packaged.exists() else Path(rec["transcript"])
            if src.exists():
                (d / f"{rec['n']:03d}-{rec['session']}.jsonl").symlink_to(src)
    return works


def canvas_of(w: Path) -> dict:
    """The canvas the painter set up, as the replay check's reopen line reports it ("size=600, aspect=1.3333334,
    linen={16, 16}"): width and height in cm (one decimal) and what the paint lies on. Nothing when there is no check."""
    for check in (w / "check.txt", DATA / "run" / w.name / "check.txt"):
        if check.exists():
            m = re.search(r"· size=([\d.]+), aspect=([\d.]+), (\w+)=(\S+)", check.read_text())
            if m:
                cm = lambda mm: float(f"{mm / 10:.1f}")
                size, aspect = float(m[1]), float(m[2])
                raw = re.search(r'raw="([^"]+)"', check.read_text()) if m[3] == "raw" else None
                support = raw[1] if raw else "linen"  # primed linen, or the bare cloth: "cotton duck" or "linen"
                return {"cm": [cm(size), cm(size / aspect)], "support": support}
    return {}


def wall_numbers(works) -> dict:
    """Each hung work's number on its painter's walls: the painter's own count, the one their walls, notebook and
    words use. A manifest has it since 2026-10-21; for earlier works, the hung ones of each artist in order, numbered
    on after the paintings hung at their birth, each checked against the wall card's title."""
    out, by_artist = {}, {}
    for w in sorted(works, key=lambda w: (w.name.split("-")[0], int(w.name.split("-")[1]))):
        m = w / "manifest.json"
        if m.exists() and (man := json.loads(m.read_text())).get("finished"):
            by_artist.setdefault(w.name.split("-")[0], []).append((w.name, man))
    for artist, hung in by_artist.items():
        cards = {int(c.stem): json.loads(c.read_text()) for c in (DATA / "artists" / artist / "walls").glob("*.json")}
        n = sum(1 for c in cards.values() if c.get("at_birth"))
        for id, man in hung:
            n = man.get("wall") or n + 1
            if cards.get(n, {}).get("title") == man.get("title"):  # the card on the wall under that number is this work
                out[id] = n
    return out


def works_json(works):
    walls = wall_numbers(works)
    out = []
    for w in works:
        m = w / "manifest.json"
        state = DATA / "run" / w.name / "state.json"
        if m.exists():
            man = json.loads(m.read_text())
            pub = {k: man.get(k) for k in PUBLIC_MANIFEST}
            pub["reply"] = (w / "reply.md").read_text() if (w / "reply.md").exists() else ""
            # their notebook as they left it after this work (shown in full: "their notebook ... their own")
            pub["notebook"] = (w / "notebook.after.md").read_text() if (w / "notebook.after.md").exists() else ""
            # the date of the painting as the atelier's calendar has it (the last sitting's day), not a visitor's
            pub["date"] = (man.get("sittings") or [{}])[-1].get("date_shown")
            if w.name in walls:
                pub["wall"] = walls[w.name]
            # its physical size and support, as a museum label gives them (ATL-14)
            pub.update(canvas_of(w))
            # its width in pixels, so a browser knows what the full-size copy holds (srcset)
            if (w / "final.png").exists():
                from PIL import Image
                with Image.open(w / "final.png") as im:
                    pub["px"] = im.width
        elif state.exists():  # the open work
            st = json.loads(state.read_text())
            pub = {"id": w.name, "number": st["number"], "mode": st["mode"], "theme": st["theme"], "start": st["created"],
                   "state": st["state"], "finished": False}
        else:
            continue
        pub["viewer"] = f"w-{w.name}"
        pub["artist"] = w.name.split("-")[0]
        out.append(pub)
    private = private_artists()
    births = [json.loads(p.read_text()) for p in sorted((DATA / "artists").glob("*/birth.json")) if p.parent.name not in private]
    from catalog import LABELS
    return {"works": out, "artists": births, "models": LABELS}  # the models' names: one table (catalog.py)


def externalize_scripts(page: Path):
    """The viewer's inline scripts as files beside it: the site's Content-Security-Policy allows no inline
    script (ATL-13), so a page with one shows nothing. Order and behaviour are kept (classic scripts, in place)."""
    html = page.read_text()
    n = 0

    def out(m):
        nonlocal n
        n += 1
        (page.parent / f"viewer-{n}.js").write_text(m.group(1))
        return f'<script src="viewer-{n}.js"></script>'
    html = re.sub(r"<script>(.*?)</script>", out, html, flags=re.S)
    page.write_text(html)


def web_finals(png: Path, data: Path):
    """JPEG copies of a finished painting for the pages, made once per painting."""
    try:
        from PIL import Image
    except ImportError:
        return
    for name, size in FINAL_WEB.items():
        out = data / name
        if out.exists() and out.stat().st_mtime >= png.stat().st_mtime:
            continue
        im = Image.open(png).convert("RGB")
        if size:
            im.thumbnail((size, size), Image.LANCZOS)
        im.save(out, "JPEG", quality=86 if size else 88, optimize=True, progressive=True)


def scan(site: Path) -> list[str]:
    hits = []
    for f in site.rglob("*"):
        if hidden(f.relative_to(site)):
            continue
        if f.is_file() and f.suffix in (".json", ".html", ".css", ".js", ".md", ".txt", ".lua", ".xml"):
            text = f.read_text(errors="replace")
            for h in private_hits(text):
                hits.append(f"{f.relative_to(site)}: {h}")
            if "/Users/" in text:
                hits.append(f"{f.relative_to(site)}: a local path")
            for rx, what in ((UUID_RE, "a session id"), (IP_RE, "a local IP")):
                for m in rx.finditer(text):
                    if m.group(0) != CANARY and not text.startswith(".png", m.end()):  # a look's file name
                        hits.append(f"{f.relative_to(site)}: {what} {m.group(0)!r}")
                        break
    return hits


def redact(hit: str) -> str:
    """A hit as the block report gives it: what and where, never the private text itself."""
    return re.sub(r"'[^']*'", "'…'", hit)


def blocked(hits: list[str]) -> int:
    BLOCKED.parent.mkdir(parents=True, exist_ok=True)
    BLOCKED.write_text("\n".join(redact(h) for h in hits) + "\n")
    print("export: private strings in the export (REC-7); the site is left as it was:", *[redact(h) for h in hits[:20]],
          sep="\n  ", file=sys.stderr)
    return 2


def clone(src, dst):
    """A copy that shares the file's blocks (macOS clonefile); an ordinary copy anywhere else (the NAS's publisher)."""
    try:
        import ctypes
        import os
        if ctypes.CDLL(None, use_errno=True).clonefile(os.fsencode(src), os.fsencode(dst), 0) == 0:
            return dst
    except (AttributeError, OSError):
        pass
    return shutil.copy2(src, dst)


def publish():
    """Swap the scanned stage in as the site, without its dot-files (the exporter's file list)."""
    new = WORK / "site.new"
    shutil.rmtree(new, ignore_errors=True)
    # by clone where the file system has one (APFS): no bytes are copied, so an export no longer rewrites the whole
    # site (1.5 GB every 2 minutes while a runner lived)
    shutil.copytree(STAGE, new, ignore=shutil.ignore_patterns(".*", *NAS_OWN), copy_function=clone)
    old = WORK / "site.old"
    shutil.rmtree(old, ignore_errors=True)
    if SITE.exists():
        SITE.rename(old)
    new.rename(SITE)
    shutil.rmtree(old, ignore_errors=True)


def main() -> int:
    works = farm()
    STAGE.mkdir(parents=True, exist_ok=True)
    r = subprocess.run([sys.executable, str(REPO / "viewer" / "export_static.py"), str(STAGE / "studio"),
                        "--sessions", str(FARM), "--private-words", str(PRIVATE_WORDS)], capture_output=True, text=True)
    if r.returncode:  # the exporter stops on a private word: nothing of this run is published
        return blocked([l for l in (r.stdout + r.stderr).splitlines() if l.strip()][-3:])
    externalize_scripts(STAGE / "studio" / "index.html")
    for w in works:
        data = STAGE / "studio" / "data" / f"w-{w.name}"
        if not data.exists():
            continue
        log = w / "painting.lua"  # a finished work's painting is its package's log, not the studio's current one
        if log.exists():
            (data / "file" / "paintings" / "lua").mkdir(parents=True, exist_ok=True)
            (data / "file" / "paintings" / "lua" / "painting.lua").write_bytes(log.read_bytes())
        if (w / "final.png").exists():
            # the lossless original stays in the package: no page links it (451 MB of the site until 2026-12-05);
            # final-f.jpg is the whole painting in public
            (data / "final.png").unlink(missing_ok=True)
            web_finals(w / "final.png", data)
        ev = data / "events.json"  # the studio's path names its root on this machine: published as "studio"
        ev.write_text(re.sub(r"/Users/Shared/[a-z0-9]+/studio", "studio", ev.read_text()))
    keep = {f"w-{w.name}" for w in works}
    for stale in (STAGE / "studio" / "data").glob("w-*"):
        if stale.name not in keep:
            shutil.rmtree(stale)
    for stale in (STAGE / "studio" / "data").glob("walls-*"):  # a private painter's walls an earlier export staged
        if stale.name.removeprefix("walls-") in private_artists():
            shutil.rmtree(stale)
    for born in sorted((DATA / "artists").glob("*/walls-at-birth")):  # paintings hung before a studio's first work
        if born.parent.name in private_artists():
            continue
        dst = STAGE / "studio" / "data" / f"walls-{born.parent.name}"
        dst.mkdir(parents=True, exist_ok=True)
        for png in born.glob("*.png"):
            out = dst / f"{png.stem}.jpg"
            if not out.exists() or out.stat().st_mtime < png.stat().st_mtime:
                from PIL import Image
                Image.open(png).convert("RGB").save(out, "JPEG", quality=88, optimize=True, progressive=True)
    import essays
    shown = essays.published()  # the owner's essays: the page and its data only once one is published
    for f in PAGES.rglob("*"):  # the atelier's own pages, scanned and allowlisted like everything else
        if f.is_file() and not hidden(f.relative_to(PAGES)) and (shown or f.relative_to(PAGES).parts[0] != "essays"):
            dst = STAGE / f.relative_to(PAGES)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, dst)
            if f.suffix == ".html":  # assets by content version: an update never shows next to a cached old script
                html = dst.read_text()
                for asset in ("atelier.js", "atelier.css"):
                    v = __import__("hashlib").sha256((PAGES / "assets" / asset).read_bytes()).hexdigest()[:10]
                    html = html.replace(f"/assets/{asset}\"", f"/assets/{asset}?v={v}\"")
                dst.write_text(html)
            if f.suffix == ".html" and NOTES_SETTINGS.exists():  # the bot check's public key, where a note can be left
                key = json.loads(NOTES_SETTINGS.read_text()).get("sitekey", "")
                if re.fullmatch(r"[0-9A-Za-z_-]{10,64}", key):
                    dst.write_text(dst.read_text().replace("TURNSTILE_SITE_KEY", key))
    (STAGE / "data").mkdir(exist_ok=True)
    published = works_json(works)
    (STAGE / "data" / "works.json").write_text(json.dumps(published, indent=1))
    # always there (empty until one is published), so no page asks for it in vain
    (STAGE / "data" / "essays.json").write_text(json.dumps({"essays": shown}, indent=1))
    if not shown:  # the stage is reused: a page from an earlier export goes when no essay is published
        shutil.rmtree(STAGE / "essays", ignore_errors=True)
    import pages
    pages.build(STAGE, published, shown)  # the pages' text in their HTML, for readers that run no script
    hits = scan(STAGE)
    for f in STAGE.rglob("*"):  # REC-8: nothing outside the allowlist (the exporter's own list file stays behind)
        rel = str(f.relative_to(STAGE))
        if f.is_file() and not ALLOWED.match(rel) and not hidden(f.relative_to(STAGE)):
            hits.append(f"{rel}: not on the export allowlist")
    if hits:
        return blocked(hits)
    publish()
    BLOCKED.unlink(missing_ok=True)
    print(r.stdout.strip().splitlines()[-1] if r.stdout.strip() else "exported")
    return 0


if __name__ == "__main__":
    sys.exit(main())
