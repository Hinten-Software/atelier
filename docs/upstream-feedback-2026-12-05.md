# Feedback for claude-paint, from the disk-full incident of 2026-12-04 (draft, not sent)

Found while reviewing why a 460 GB disk filled during 4800 px paintings. All measured on engine 9 (4bbbbec).

1. **A snapshot of the whole canvas before every live chunk.** `CanvasSnapshot::take` (easel `session.rs:240-256`,
   called from `snap()` before every non-replay chunk and from `rest()`) packs the canvas through zstd into an
   unlinked temp file. At 4800 px one snapshot is 4.3-5.3 GB and takes about 10 s. From three studios' `server.log`
   ("canvas put aside"): 81 snapshots, 196 GB; 108 snapshots, 339 GB; 78 snapshots, 411 GB written per painting.
   The comment above it sizes it for 2400 px ("a few hundred MiB"). Ideas: snapshot only when the canvas changed
   since the last one, or only the dirty box, or keep it in memory when it fits.
2. **The replay clones the finished canvas.** `main.rs:2601`, `s.canvas()...?.clone()`: peak memory is twice the
   painting until the PNG is written. A borrow would do; the `drop(c)` further down already releases it.
3. **A failed save at close.** When `save_live` fails (here: disk full) it has already removed `live.txt`, and it
   removes the previous `live.ckpt`; the server keeps running (`close` only ends it on success). Nothing on disk says
   the canvas was not saved. Ideas: keep `live.png` with a `live.txt` that says the save failed, and exit after replying.
4. **The ground cache never evicts.** `~/.cache/claude-paint/grounds/<build>/<key>.ckpt`, 1-8 GB a file at 4800 px;
   folders of builds that no longer exist stay for ever (69 GB here). We now bound it ourselves and run the replay
   with `EASEL_GROUND_CACHE=off`. A size cap, or dropping other builds' folders on start, would help everyone.
