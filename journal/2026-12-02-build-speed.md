# 2026-12-02 — Why kk-TorontoStreetsLayer takes 40 min

Investigation only, for task-beholder. No code changed.

Run studied: `20261201T090000220-46364` (2026-12-01 09:00, wall 2393 s, exit 0).
The log has no timestamps, so phases are pinned by the mtimes of what each step
writes (data/, build/streets.mbtiles, build/site/tiles/*), checked against the
task-beholder CPU samples.

The task is **monthly** (1st, 09:00), and `update` stops after the HEAD check
when the release is already published. It isn't a daily job.

## Phase table

| t (s)       | min  | phase                                                         | CPU in job |
|-------------|------|---------------------------------------------------------------|-----------|
| 0–7         | 0.1  | git-lock sweep, HEAD, download 88 MB (~20 MB/s)               | ~1 core   |
| 7–10        | 0.05 | slim                                                          | 1 core    |
| 10–12       | 0.04 | history                                                       | 1 core    |
| 12–677      | 11.1 | **tippecanoe in WSL, writing streets.mbtiles on /mnt/c**      | none (WSL) |
| 677–~737    | 1.0  | rmtree old vector tree (Windows)                              | 1 core    |
| ~737–823    | 1.4  | tile-join -e into /tmp (reading the mbtiles over /mnt/c)      | none (WSL) |
| 823–1554    | 12.2 | **cp -r 186,437 .pbf /tmp → /mnt/c**                          | none (WSL) |
| 1554–1625   | 1.2  | os.walk count, stitch, rmtree old raster tree                 | 1 core    |
| 1625–2328   | 11.7 | **raster z14–z19** (z18 2.6 min, z19 7.2 min; placement is a few s per zoom) | 1 core |
| 2328–2393   | 1.1  | site + publish (force-push gh-pages)                          | 1–2 cores |

The 25 CPU-idle minutes are exactly the two WSL windows: tippecanoe, then explode + copy.

## Measurements (2026-12-02 ~01:00, idle machine, 24 threads, WSL Ubuntu)

- tippecanoe, same flags, input and output in WSL `/tmp`: **34.8 s** wall
  (56 s user, 19 s sys). Same command writing to /mnt/c had only 11 of 68 MB
  written after 60 s. SQLite over 9P is what costs the 11 min.
- `cp` of the finished 68 MB .mbtiles from /tmp to /mnt/c: 1.1 s.
- `tile-join -e` inside /tmp: 14 s.
- Windows-side explode (python sqlite3 + gunzip + TMS y-flip) into build/:
  119 s serial, **50 s with 16 threads**. 186,437 files, 1,522 dirs.
- rmtree of that tree on Windows: 46–54 s.

## Fixes, ranked

1. **Windows-side explode** (replaces tile-join + cp -r): 13.6 min → ~0.8 min. **Saves ~12.8 min.** Measured.
2. **tippecanoe on WSL's /tmp, then copy one .mbtiles out**: 11.1 → ~0.6 min. **Saves ~10.5 min.** Measured.
3. **Raster across a process pool** (placement stays serial; per-tile draw and
   encode run in parallel): 11.7 → ~1.5–2 min. **Saves ~10 min.** Estimated,
   not measured here; placement + bucketing look like ≤ 1 min of the 11.7.
4. **No up-front rmtree**: overwrite in place and prune the stale files (address-layerist
   does this for vector). Saves ~1 min for vector and ~1 min for raster.
5. Not worth it: incremental raster (global label collision means a change can
   move labels anywhere; after fix 3 it is at most ~1 min), download caching (5 s),
   Overpass (this layer has none).

Expected total: 40 min → ~6–7 min.

address-layerist already has 1, 2 and 4 (vector) and 3, on branch
`perf/parallel-build` (worktree `~/Code/address-layerist-perf`, commits 2e82bf5
and 895b060, unmerged as of 01:06). This repo's `src/vector.py` is a copy of the
old shape, with tippecanoe → /mnt/c, tile-join and cp -r. The explode could live
in layerkit.wsl for both projects. That widens the scope, so it's the user's call.

## Risks

- Explode: rows must be gunzipped (tile-join `--no-tile-compression` served
  plain .pbf to gh-pages) and y flipped from TMS. tile-join also writes
  `metadata.json`. Diff a full tree against today's build before switching.
- Staged tippecanoe: /tmp is in the WSL VM, which shuts down after ~60 s idle.
  Run tippecanoe and the copy out in one `wsl` call. 68 MB of /tmp is fine.
- Raster pool: Windows spawns its worker processes. That costs per-worker
  startup and pickling of tile content, and the module-level glyph cache is
  rebuilt in each worker. Check that output is byte-identical: hash one zoom
  before and after. Memory: peak WS was 0.8 GB, and N workers add their own.
- The machine is shared at 09:00 with other kk-* layer tasks. A 24-way burst
  for ~2 min is fine but not free; cap the workers (e.g. cpu_count − 1 or a config value).

## Aside

data/ keeps every release: 16 × ~89 MB ≈ 1.4 GB. Only the newest is read. Old ones are
only used by `backfill`.

## Result (2026-12-03, ~02:00–02:15)

- The vector fixes (1, 2, and 4 for vector tiles) had already landed on
  2026-12-02 in 4b7258bb73, from the layer-kit session (`layerkit.wsl.tippecanoe`,
  `layerkit.mbtiles.explode`).
- Raster pool + prune-after landed in 80c307454a. On the 2026-11-30 release, all
  213,539 tiles were byte-identical to the serial build. Raster went from
  11.7 min to 1.6 min (23 workers).
- Two full `python run.py update --force` runs, both exit 0, both published:
  - run 1: 3 min 24 s. It picked up a new City release, 2026-12-02
    (61,716 features, +0/-0 streets), which is now live.
  - run 2: 3 min 22 s, same release. The history row was replaced, not duplicated.
  - In both: tippecanoe 18 s, explode 30 s, raster ~80 s, rest ~1 min.
- Live check: page says "last changed: 2026-12-02". Vector and raster tiles
  serve 200, and a fetched raster tile matches the build byte for byte.
- Not yet seen: a run started by Task Scheduler itself. The next one is
  2027-01-01 09:00, and it builds only if the City has published by then.
