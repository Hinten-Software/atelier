# Operations

## Source: Gitea master, GitHub mirror

- **Gitea** on the NAS (`atelier`) is the only remote of every clone (`origin`, the SSH host
  alias `gitea`). All pushes go there.
- **GitHub** `Hinten-Software/atelier` (public) is a push mirror written by Gitea and nothing else.
  No machine pushes to GitHub; the mirror deletes GitHub branches Gitea does not have, so
  nothing is ever committed on GitHub directly.
- **Mirror token:** `gitea-mirror-atelier-Hinten`, a fine-grained GitHub token, resource owner
  the Hinten-Software organization, access to `Hinten-Software/atelier` only, repository permission **Contents: Read and write** (Metadata: Read
  is added automatically), expiring on the shared date of the other mirror tokens. It lives only
  in the Gitea push mirror; a lost token is regenerated, never recovered.
- **Gitea settings:** repo > Settings > Repository > Mirror Settings > Push Mirror: URL
  `https://github.com/Hinten-Software/atelier.git`, username the token owner's GitHub account,
  password the token,
  **Sync when commits are pushed** on.
- **Check:** the mirror row's "Last update" is recent with no error, and GitHub's `main` is the
  same commit as Gitea's.

The same rule as the owner's other repositories.

## Running the atelier (runbook)

Everything below runs on the painter host (the Mac). `atelier` is `python3 ~/atelier-release/runner/atelier.py`.

**The release (since 2026-12-05).** The atelier runs from `~/atelier-release`, a checkout of one commit with its
engine installed under `DATA/engines/<id>/`; launchd's jobs (`deploy/mac/`) point there. The working tree
(`~/dev/atelier`) is for changes only: nothing in it paints. After a commit (and after `tools/build-engine.sh`, if
the engine changed), `tools/release.sh` puts it into service; it refuses with uncommitted changes or an open work.

**The runner's Python:** the LaunchAgents (deploy/mac/) run Homebrew's `python@3.13`,
`/opt/homebrew/opt/python@3.13/libexec/bin/python3`. The runner needs one module beyond the standard library:
Pillow, for the export (runner/export.py). Install it into that Python itself, not with Homebrew's `pillow` formula:
`/opt/homebrew/opt/python@3.13/libexec/bin/python3 -m pip install --break-system-packages pillow`. The formula ships
only for the Python versions Homebrew currently favours: on 2026-11-15 a `brew upgrade` took it to 13.0.0 (3.14 and
3.15 only), Pillow left 3.13, and i-013 was painted and verified that night but not exported until the next morning.
**After any Homebrew upgrade**, check: `/opt/homebrew/opt/python@3.13/libexec/bin/python3 -c "import PIL"` (silent
when well), `tail ~/atelier-data/run/tick.log` (no traceback) and no `~/atelier-data/run/export-failed`. Node
(`/opt/homebrew/bin/node`, the easel's MCP server) is Homebrew's too; the easels and the pinned Claude Code are not.

**Once, before the first artist (and after any harness change):**
1. `tools/build-engine.sh`: both easels, no local paths inside.
2. `~/atelier-data/bin/claude-<version>`: a copy of the Claude Code version the atelier pins
   (requirements RUN-15); the runner never uses the auto-updating install.
3. The login: `claude setup-token` by the owner in Terminal, then `bash tools/save-token.sh`, which
   waits, takes the token from the clipboard (copied only then: copying the command would replace
   it), joins wrapped lines and saves it to `~/.atelier/secrets/claude-oauth-token`, mode 600.
   Nobody else reads or prints it. The same for a renewal (the token lasts a year).
4. `python3 runner/probes.py`: context, tools and long-chunk probes on the production setup. All
   must pass; the pass is recorded and `atelier birth` requires it.
5. `atelier birth`: Studio I (then II, III, each after the probes pass for the harness it will use).

**A work (requirements Q1: a person starts it):**
- `atelier next`: whose turn it is.
- `atelier paint <i|ii|iii> --by owner [--theme "..."]`: prepares the studio, scans it (NFR-9),
  starts the runner in the background. The terminal can close.
- `atelier status`: the open work, its state, how its sittings ended, any audit hits.
- The runner exports the site every 2 minutes; `atelier serve` shows it on the LAN at
  `http://<mac>:8800/studio/`.
- `tools/push.sh` (LaunchAgent `atelier.push`, deploy/mac, every 2 minutes) copies the site to the NAS, and the
  store and the roots to the backup every 30 minutes; `run/nas.log` says how each went. `atelier sync` and
  `atelier backup` run it at once. It is a shell script with Apple's `/usr/bin/rsync` on purpose (tested 2026-10-10):
  under launchd, macOS lets Apple's own programs reach the home network, but not Homebrew's python or rsync, and a
  connection counts as the program's that started it. So nothing in python may connect to the NAS.

**Guardrails (requirements RUN-17):** USD 20 a day for all artists together (40 until 2026-10-07), USD 60 per work,
painting only 23:00-07:00. A work started in the day waits for the window; a sitting that reaches the
end of the window or of today's budget ends at a safe point and the work goes on the next night. Change
them with ATELIER_DAILY_USD, ATELIER_WORK_USD, ATELIER_WINDOW (e.g. "23-7") in the runner's environment;
any change is an atelier event (history.md).

**When something happens:**
- *Usage limit:* nothing to do; the runner waits for the reset and starts a fresh sitting.
- *Crash:* nothing to do; the runner retries after 90 s, 3, 5, 10, 15, 20 min, then stops the
  work as not finished.
- *Reboot or runner crash:* `atelier status` says `interrupted`; `atelier resume` continues it.
- *The window closes during a sitting:* nothing to do; the runner ends the sitting once every call the painter sent
  has its answer, and the work goes on in the next window. (Until 2026-11-23 a look sent along with a paint could be
  cut off, and Claude Code's "Connection closed" for it stopped the work as an audit hit: i-014.)
- *The API's stream breaks off in a reply:* nothing to do; Claude Code tells the painter its reply was cut off and
  to go on, and the audit accepts that sentence (since 2026-11-25; ii-014 was stopped for it 3 hours in).
- *An audit stop while a work is under way* (paint laid), for something of the harness's own (a text or a tool
  result the audit doesn't know): nothing to do; the tick lets the work go on in a new sitting, twice at most, and it
  may hang; history.md and the work's manifest keep the hits (the owner, 2026-11-25: getting a work done comes
  before purity). A stop for a private word, an email address or a home path is not continued.
- *White-room audit stop* (any other): `atelier status` lists the hits. Read the transcript in the work's run
  folder. Fix the cause (it is ours, not the artist's), log it, then either
  `atelier resume --clear "what was found and fixed"` (the work stays contaminated: not hung, not
  exported) or leave it. The artist's notebook edits from that sitting are already rolled back.

## Disk, and what to do when something is stuck (since 2026-12-05)

On 2026-12-04 the Mac's disk filled: ground caches, easel saves and check folders that nothing removed. A work was
orphaned, every export failed and the report could not be written. Since then (`runner/resources.py`):

| Step | Needs free | Else |
|---|---|---|
| a new work | 60 GB | the tick starts none (`run/no-start`, history.md, the report); `atelier paint/now` refuse |
| a sitting | 40 GB | the runner stops, the work stays open; the tick resumes it when there is room |
| a replay check | 30 GB | `check: not run: the machine: ...`; not marked done; `atelier recheck <work>` |
| an export | 5 GB | not run; `run/export-failed`; the tick tries again |

A replay under way is stopped when 8 GB are left. `ATELIER_FLOOR_WORK` etc. override a floor.

What grows, and what removes it:

- the easel's saves in a studio (`out/easel/*/live.ckpt` 9-16 GB, `replay.ckpt` 4-6 GB): removed when the work has
  ended and its check has a verdict (`Work.sweep`); kept while a check is still to run (it compares with the save);
- the check's folder (`run/<work>/check`) and `replay-target`: the same;
- a sitting's raw stream (`run/<work>/<session>.stream.jsonl`, 40-50 MB): removed when the work ends and not kept
  in its package (since 2026-12-05); the transcript in `works/<work>/sessions/` is the record. `atelier gc` removes
  the ones older works left;
- the replay's ground cache: none any more (`EASEL_GROUND_CACHE=off` for the check);
- the painters' ground caches (`<root>/.cache/claude-paint/grounds/<build>/`): trimmed when the studio's next work
  starts, to the newest build's folder and 16 GB (`resources.trim_grounds`, `ATELIER_GROUNDS_GB`);
- `engine/target` in worktrees and other checkouts, the owner's own ground cache, leftovers of ended works:
  `atelier gc` lists them with their sizes, `atelier gc --delete` removes them. It never touches the main
  checkout's build. Run it after a merge of an engine sync;
- checkpoints and caches are not backed up (`tools/push.sh`: `*.ckpt`, `/.cache/`, nothing over 2 GB).

Seeing it: `atelier status` and `atelier doctor` print the free space, works that have not ended, and what a night
lacks. The morning report has a Machine section and notifies before it writes its file. `tools/push.sh` sends
`heartbeat.txt` to the backup share every 2 minutes (time, free GB, open work): a time more than a few minutes old
means the Mac or its disk is in trouble. Under 40 GB it shows a notification, at most every 6 hours.

Stuck work:

- **parked** (`atelier status` says PARKED): the tick resumed it three times (after 10, 30, 120 minutes) without
  progress. Remove the cause (see `run/<work>/runner.out`), then `atelier resume`.
- **in finishing, check not run for the machine**: make room, then `atelier recheck <work>`.
- **ended, but its verdict came from a full disk** ("the log doesn't replay" with `replay complete: N/N`):
  `atelier recheck <work>`, before the studio's next work clears the studio.
- **not ended and not the open work** (no `run/current`): the tick takes the newest such work up again by itself.
- **`atelier now` asks for probes** after any change to the runner: as before (`--without-probes` or run them).
- **export failing**: `run/export-failed` holds the end of the error; `atelier export` runs it by hand.

## Taking a newer claude-paint

Alice develops claude-paint actively; syncing is routine: UPSTREAM.md "Taking a newer claude-paint" (import onto the
branch `upstream`, merge, build, tests, the white room, the live check, probes, then `main` between works).
`atelier boxes` lists the tube boxes a work can be given (`atelier paint <studio> --by owner --box <box>`; default
every); the painter is never told a box's name.

## Later (noted 2026-10-06)

- **Cache Rule for pages and data** (Cloudflare): HTML and JSON are "dynamic" by default, so every page view
  reaches the NAS. One Cache Rule ("eligible for cache", edge TTL from the origin's Cache-Control; /api/notes
  excluded) would let the NAS serve each page about once per 5 minutes per data center.
- **Traffic review**, after the first weeks: the NAS's outbound traffic (DSM Resource Monitor -> Network,
  with history on), the home line's upload (router), Cloudflare's data transfer for notart.fyi and www only
  (filter out other hosts in the zone), and the cache hit rate. Expected: little; worth seeing.
- **GitHub identity**: issues and comments show a personal username, never the organisation; decide how the
  atelier speaks on GitHub.
- **Present the repository**: README for visitors, screenshots, a first release.
- **Optional WAF rule** against scanner noise (.env, wp-, .php paths), if the stats get too noisy.

## The standing go (since 2026-10-07; renewed 2026-10-11 until 2026-11-01)

`atelier tick` (deploy/mac/atelier.tick.plist, a LaunchAgent, every 10 minutes and at login) carries the owner's
standing go: until the time in DATA/run/until, it resumes a work a reboot cut off, and otherwise starts the next
studio's work when it is that studio's night (one a week: Studio I Sunday, II Tuesday, III Thursday night, so a new
painting hangs Monday, Wednesday and Friday morning; Studio IV, the commission studio, Saturday night; NIGHTS in runner/catalog.py, or a studio's own "night" in artists.json; the owner, 2026-10-13) and the night
window is open and today's budget allows (a new work needs $12 of it left, ATELIER_START_USD: about what one costs). A studio that began a work in the last 5 days waits for its next night; a
work set aside leaves the night free for another start. `atelier next` lists the nights. If Claude's safety classifier stopped a work's
first reply before any paint was laid, the same work starts afresh in a new session (twice at most; then it is set
aside). A work under way that the audit stopped for the harness's own goes on by itself (above). It never clears any other audit
stop: in the painting window it sets the stopped work aside (withdrawn, never public, at most 3 a day) so the night
goes on; outside the window the stop waits for a person. A failed export (DATA/run/export-failed) is tried again. If DATA/run/starts-left holds a number, the tick starts only that many new works and counts down (the
open work goes on regardless). To end it early: `launchctl unload ~/Library/LaunchAgents/atelier.tick.plist` (or delete DATA/run/until).

A painting on demand, at any hour: `touch DATA/run/open`, then `atelier paint <studio> --by owner` (optionally
`--theme "..."` or `--box <box>`). While DATA/run/open is there the studios paint at any hour and without the daily cap
(each work's own cap stays; runner/budget.py OPEN); the tick removes it once the standing go's count of new works is
used up and nothing is open, or delete it yourself to return to the night window.

## Studio IV: commissions for the Frame (the owner, 2026-11-23)

A fourth studio that paints what the owner asks for, for the Frame (the 31.5" six-ink e-paper panel;
docs/frame-picture-specs.md). The same easel, engine and runner as Studios I-III; four rules differ
(runner/commission.py):

- **Art direction reaches the painter.** Theme, subject, a painter of the past and their way of working, technical
  wishes: whatever the owner writes, as written, and it may speak of composition. Studios I-III stay as they are.
- **The canvas's shape is given** (16:9), and its size if the owner sets one. The easel's tools refuse any other
  `canvas{}` before it reaches the easel (studio/bin/canvas, easel-mcp/src/canvas-rule.ts), so nothing is lost. At
  4800 pixels wide a 16:9 canvas is 4800 × 2700, the panel's shape at 1.9 times its pixels.
- **The brief is held to the private words only**, not the white room's word list: the owner's words may speak of
  screens, viewers and painters. The live audit of every sitting is unchanged.
- **Private.** Nothing of the studio is exported (`private` in its birth record; export.py). Each finished picture
  is also written whole to DATA/frame/<work>.jpg (JPEG, quality 92), which the backup carries to the NAS.

The owner writes in DATA/commissions/iv/:

- `standing.md`: for every picture of the studio: the shape, and what the panel does to a painting (the inks, what
  carries, what is lost, contrast). Seeded from deploy/commissions/standing.md; edit it freely.
- `direction.md`: the art direction in force. Every work is painted under it until the owner changes or removes
  the file; the brief tells the painter it holds for more than one picture and to let each differ from the last.
- one file per commission, any name ending in `.md` (deploy/commissions/example.md is one to write from), for one
  work in place of the direction. The next work takes the first by name; once the work exists the file moves to
  `done/` under the work's id.

The painter's notebook, toolkit and journal are the studio's and go on from work to work, also when the direction
changes: nothing is reset, and what to keep is the painter's own. The brief of each work (run/<work>/) keeps the
direction it was painted under.

A file may open with settings, one a line (`aspect: 16:9`, `size: 700` for the canvas's width in mm, `box: <box>`),
then the words the painter reads. Headings such as Theme, Subject, After and Technical are a habit, not a format.

    atelier birth --studio iv --commission     once (after runner/probes.py, as every birth)
    atelier commissions                        the standing settings and what is waiting
    atelier now iv                             the next commission now (or --commission NAME, or --theme "words")
    atelier now iv --after                     ... once the open work has ended: the tick starts it then, at any hour
                                               and outside the daily cap (run/after; remove the file to drop it)

Its night is Saturday (NIGHTS in runner/catalog.py, or a studio's own "night" in artists.json), so a picture is there on Sunday morning. A night with nothing
waiting is painted free, in the standing shape and with the standing requirements.

## The owner's essays

Written as plain text files in DATA/essays/<name>.md: a `# Title` line, then `frontispiece: <work id>` (optional: the
finished work shown above it) and `published: <YYYY-MM-DD>`, then paragraphs separated by an empty line (`## ` for a
heading, `*words*` for italics). Without a `published` date, or with one still to come, an essay is a draft and
nothing of it leaves this machine. `python3 runner/essays.py` lists them; `python3 runner/essays.py preview <name>`
shows one as it will read. The site has no Essays page and no link to one until the first is published; then the
footer of every page says Essays, and the frontispiece painting's page has one quiet line pointing to its essay.
The essays are never in a studio: the white room holds for the owner's words too.

## The morning report

`runner/report.py` (deploy/mac/atelier.report.plist, a LaunchAgent, 07:30) reads what the runner wrote in the last
24 hours and changes nothing: the works that ended (title, replay check, cost), the stops and set-asides, the open
work, the standing go's end, the spend, the site sync and the backup. It ends with "Needs a person": nothing, or a
short list (an untitled or unverified painting, a set-aside to judge, a stop waiting, a failing export or NAS copy,
a go about to end). It is saved as DATA/run/reports/<date>.md and shown as a macOS notification. On demand:
`python3 runner/report.py`. If no report came (no DATA/run/reports/<today>.md), the agent did not start:
`launchctl print gui/$(id -u)/atelier.report` shows why, and `launchctl kickstart gui/$(id -u)/atelier.report` runs it
now (2026-11-16: it did not start at 07:30, "OS_REASON_CODESIGNING", the morning after Homebrew replaced the Python;
started by hand at 08:23 it ran; the cause was not found).
