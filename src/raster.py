"""Render street names as text-on-path raster (PNG) tiles using Pillow.

Pure Python -- no native dependencies, runs the same on Windows and Linux.

A street name is drawn glyph-by-glyph along its (stitched) centreline: each
character is rendered to a small RGBA image with a white halo, rotated to the
local tangent of the path, and pasted at its position along the line. Names are
repeated along long streets and placed once globally per zoom (so a label that
straddles a tile seam is identical in both tiles), with collision avoidance.
"""

import bisect
import hashlib
import math
import multiprocessing
import os
import shutil
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed

from PIL import Image, ImageDraw, ImageFont

from src import config, stitch
from src.tilemath import TILE_SIZE, lonlat_to_pixel

FONT_PATH = os.path.join(config.ASSETS_DIR, "font", "DejaVuSans-Bold.ttf")
FONT_SIZE = 13
TEXT_COLOR = (40, 40, 40, 255)
HALO_COLOR = (255, 255, 255, 235)
HALO_WIDTH = 2
LINE_COLOR = (90, 90, 90, 150)  # fallback grey (single-street debug render)
LINE_WIDTH = 3
# Street lines are tinted by name: a stable hash of the name picks one of a
# fixed 12-colour, perceptually-spaced and mostly colour-vision-deficiency-safe
# palette, so adjacent streets stay distinguishable. Drawn semi-transparent; the
# white text halo keeps labels legible over any tint.
LINE_ALPHA = 200
# Paul Tol's CVD-safe "bright" set plus five "muted" hues -> 12 distinct tints.
LINE_PALETTE = (
    (0x44, 0x77, 0xAA),  # blue
    (0x66, 0xCC, 0xEE),  # cyan
    (0x44, 0xAA, 0x99),  # teal
    (0x22, 0x88, 0x33),  # green
    (0x99, 0x99, 0x33),  # olive
    (0xCC, 0xBB, 0x44),  # yellow
    (0xDD, 0xCC, 0x77),  # sand
    (0xEE, 0x66, 0x77),  # red
    (0xAA, 0x33, 0x77),  # purple
    (0x88, 0x22, 0x55),  # wine
    (0x33, 0x22, 0x88),  # indigo
    (0xBB, 0xBB, 0xBB),  # grey
)

# Repeat a street's name roughly every this many pixels along a long run.
REPEAT_SPACING = 500.0
# Spatial-hash cell size for label collision lookups (px).
GRID_CELL = 64
# When a run is too short to carry the name along its path, fall back to a
# horizontal label centred on it -- but only if the line is at least this
# fraction of the name's width, so micro-stubs don't sprout giant floating text.
H_FALLBACK_MIN_FRAC = 0.5
# Below this many tiles a zoom renders in-process: starting the pool costs a
# second or two, more than z14's 254 tiles take to draw.
POOL_MIN_TILES = 500


# --- per-name colour -------------------------------------------------------

_color_cache = {}


def _name_color(name):
    """Stable CVD-safe RGBA tint for a street name (same name -> same colour).

    Uses md5 (not the salted built-in hash) so colours are identical across
    rebuilds. The digest selects one of LINE_PALETTE's 12 tints.
    """
    cached = _color_cache.get(name)
    if cached is not None:
        return cached
    digest = hashlib.md5(name.encode("utf-8")).digest()
    r, g, b = LINE_PALETTE[digest[0] % len(LINE_PALETTE)]
    color = (r, g, b, LINE_ALPHA)
    _color_cache[name] = color
    return color


# --- path geometry ---------------------------------------------------------

def _project(poly, zoom):
    return [lonlat_to_pixel(lon, lat, zoom) for lon, lat in poly]


def _cumulative(poly_px):
    cum = [0.0]
    for (x0, y0), (x1, y1) in zip(poly_px, poly_px[1:]):
        cum.append(cum[-1] + math.hypot(x1 - x0, y1 - y0))
    return cum


def _point_angle(poly_px, cum, s):
    """Return (x, y, angle_rad) at arc-length s along the polyline."""
    k = bisect.bisect_right(cum, s) - 1
    k = max(0, min(k, len(poly_px) - 2))
    seg_len = (cum[k + 1] - cum[k]) or 1.0
    t = (s - cum[k]) / seg_len
    x0, y0 = poly_px[k]
    x1, y1 = poly_px[k + 1]
    return x0 + (x1 - x0) * t, y0 + (y1 - y0) * t, math.atan2(y1 - y0, x1 - x0)


def _layout_label(poly_px, cum, s_start, text, font):
    """Lay out `text` along the path starting at arc-length s_start.

    Returns [(char, cx, cy, angle_rad), ...] in world-pixel coords, or None if
    the text does not fit. Flips the walk direction so text reads left-to-right.
    """
    total = cum[-1]
    tw = font.getlength(text)
    if s_start < 0 or s_start + tw > total:
        return None

    x0, _, _ = _point_angle(poly_px, cum, s_start)
    x1, _, _ = _point_angle(poly_px, cum, s_start + tw)
    if x1 < x0:  # path heads left here -> reverse so glyphs stay upright
        poly_px = poly_px[::-1]
        cum = _cumulative(poly_px)
        s_start = total - (s_start + tw)

    glyphs = []
    s = s_start
    for ch in text:
        w = font.getlength(ch)
        cx, cy, ang = _point_angle(poly_px, cum, s + w / 2)
        glyphs.append((ch, cx, cy, ang))
        s += w
    return glyphs


def _layout_horizontal(cx0, cy0, text, font):
    """Lay out `text` horizontally, centred on (cx0, cy0). All glyphs upright.

    Used as a fallback for runs too short to carry the name along their path.
    Returns [(char, cx, cy, 0.0), ...] in world-pixel coords.
    """
    glyphs = []
    x = cx0 - font.getlength(text) / 2
    for ch in text:
        w = font.getlength(ch)
        glyphs.append((ch, x + w / 2, cy0, 0.0))
        x += w
    return glyphs


# --- glyph rendering -------------------------------------------------------

_glyph_cache = {}


def _glyph_image(ch, font):
    cached = _glyph_cache.get(ch)
    if cached is not None:
        return cached
    asc, desc = font.getmetrics()
    w = max(1, math.ceil(font.getlength(ch)))
    h = asc + desc
    pad = HALO_WIDTH + 1
    img = Image.new("RGBA", (w + 2 * pad, h + 2 * pad), (0, 0, 0, 0))
    ImageDraw.Draw(img).text(
        (pad, pad), ch, font=font, fill=TEXT_COLOR,
        stroke_width=HALO_WIDTH, stroke_fill=HALO_COLOR,
    )
    _glyph_cache[ch] = img
    return img


def _paste_glyph(canvas, glyph, font, origin):
    """Rotate a glyph to its tangent and alpha-composite it onto canvas.

    `glyph` is (char, cx, cy, angle); `origin` is the canvas top-left in world
    pixels. The path runs through the glyph's centre.
    """
    ch, cx, cy, ang = glyph
    g = _glyph_image(ch, font)
    rot = g.rotate(-math.degrees(ang), expand=True, resample=Image.BICUBIC)
    px = round(cx - origin[0] - rot.width / 2)
    py = round(cy - origin[1] - rot.height / 2)
    canvas.alpha_composite(rot, (px, py))


# --- M5b debug: render one street's label into a cropped image -------------

def debug_render(name, zoom, out_path):
    """Render the longest run of `name` with one centred label; save a PNG.

    Used for the M5b visual check -- not part of the tile pipeline.
    """
    font = ImageFont.truetype(FONT_PATH, FONT_SIZE)
    polys = [p for n, p in stitch.stitched_streets() if n == name]
    if not polys:
        raise SystemExit(f"no street named {name!r}")
    poly_px = _project(max(polys, key=len), zoom)
    cum = _cumulative(poly_px)

    tw = font.getlength(name)
    glyphs = _layout_label(poly_px, cum, max(0.0, (cum[-1] - tw) / 2), name, font)
    if glyphs is None:
        raise SystemExit(f"{name!r} does not fit at z{zoom}")

    # Crop region around the placed label (with margin).
    xs = [cx for _, cx, _, _ in glyphs]
    ys = [cy for _, _, cy, _ in glyphs]
    margin = 40
    minx, miny = min(xs) - margin, min(ys) - margin
    w = int(max(xs) - minx + margin)
    h = int(max(ys) - miny + margin)
    img = Image.new("RGBA", (w, h), (245, 245, 245, 255))
    draw = ImageDraw.Draw(img)
    draw.line([(x - minx, y - miny) for x, y in poly_px],
              fill=LINE_COLOR, width=LINE_WIDTH)
    for glyph in glyphs:
        _paste_glyph(img, glyph, font, (minx, miny))
    img.save(out_path)
    print(f"wrote {out_path} ({w}x{h}) for {name!r} at z{zoom}")


# --- global label placement ------------------------------------------------

def _label_starts(total, tw):
    """Arc-length start positions for repeated labels along a run of length total."""
    n = max(1, round(total / REPEAT_SPACING))
    starts = []
    for i in range(n):
        s0 = (i + 0.5) / n * total - tw / 2
        if 0 <= s0 <= total - tw:
            starts.append(s0)
    return starts


def _label_bbox(glyphs):
    """Coarse axis-aligned box covering a laid-out label (glyph centres + pad)."""
    xs = [cx for _, cx, _, _ in glyphs]
    ys = [cy for _, _, cy, _ in glyphs]
    pad = FONT_SIZE
    return (min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad)


def _cells(box):
    x0, y0, x1, y1 = box
    for cx in range(int(x0 // GRID_CELL), int(x1 // GRID_CELL) + 1):
        for cy in range(int(y0 // GRID_CELL), int(y1 // GRID_CELL) + 1):
            yield cx, cy


def _collides(grid, box):
    x0, y0, x1, y1 = box
    for key in _cells(box):
        for ox0, oy0, ox1, oy1 in grid.get(key, ()):
            if x0 < ox1 and x1 > ox0 and y0 < oy1 and y1 > oy0:
                return True
    return False


def _add(grid, box):
    for key in _cells(box):
        grid[key].append(box)


def _sweep_starts(total, tw):
    """Dense fallback start positions covering a run, for when ideal spots collide."""
    span = total - tw
    if span <= 0:
        return [0.0]
    step = max(tw * 0.75, 1.0)
    out = []
    s = 0.0
    while s < span:
        out.append(s)
        s += step
    out.append(span)
    return out


def _place_on_path(poly_px, cum, total, name, tw, font, grid, placements):
    """Place up to the target number of repeated labels along one run.

    Tries the ideal evenly-spaced positions first, then a denser sweep as
    fallback, so a run whose centre is blocked still gets labelled elsewhere
    rather than dropped entirely. Placed labels stay ~REPEAT_SPACING/2 apart.
    """
    ideal = _label_starts(total, tw)
    n_target = max(1, len(ideal))
    placed_s = []
    for s0 in ideal + _sweep_starts(total, tw):
        if len(placed_s) >= n_target:
            break
        if any(abs(s0 - ps) < REPEAT_SPACING * 0.6 for ps in placed_s):
            continue
        glyphs = _layout_label(poly_px, cum, s0, name, font)
        if glyphs is None:
            continue
        box = _label_bbox(glyphs)
        if _collides(grid, box):
            continue
        _add(grid, box)
        placements.append(glyphs)
        placed_s.append(s0)


def _place_all(projected, font):
    """Place labels for every street globally, longest streets first.

    `projected` is [(name, poly_px), ...]. Returns a list of laid-out labels
    (each a glyph list). Long runs carry the name along the path (repeated);
    runs too short for on-path text fall back to a horizontal label. Colliding
    labels are dropped.
    """
    grid = defaultdict(list)
    ordered = sorted(projected, key=lambda np: -_poly_len(np[1]))
    placements = []
    for name, poly_px in ordered:
        cum = _cumulative(poly_px)
        total = cum[-1]
        tw = font.getlength(name)
        if total >= tw:
            _place_on_path(poly_px, cum, total, name, tw, font, grid, placements)
        elif total >= tw * H_FALLBACK_MIN_FRAC:
            mx, my, _ = _point_angle(poly_px, cum, total / 2)
            glyphs = _layout_horizontal(mx, my, name, font)
            box = _label_bbox(glyphs)
            if not _collides(grid, box):
                _add(grid, box)
                placements.append(glyphs)
    return placements


def _poly_len(poly_px):
    return _cumulative(poly_px)[-1]


# --- tile bucketing + rendering --------------------------------------------

def _bucket_segments(tiles, poly_px, color):
    """Add each line segment (with its colour) to every tile its bbox touches."""
    for a, b in zip(poly_px, poly_px[1:]):
        tx0, tx1 = int(min(a[0], b[0]) // TILE_SIZE), int(max(a[0], b[0]) // TILE_SIZE)
        ty0, ty1 = int(min(a[1], b[1]) // TILE_SIZE), int(max(a[1], b[1]) // TILE_SIZE)
        for tx in range(tx0, tx1 + 1):
            for ty in range(ty0, ty1 + 1):
                tiles[(tx, ty)]["segs"].append((a, b, color))


def _bucket_glyph(tiles, glyph, font):
    """Add a glyph to every tile its rotated image overlaps."""
    ch, cx, cy, _ang = glyph
    w, h = _glyph_image(ch, font).size
    half = math.hypot(w, h) / 2  # safe over-estimate of the rotated extent
    tx0, tx1 = int((cx - half) // TILE_SIZE), int((cx + half) // TILE_SIZE)
    ty0, ty1 = int((cy - half) // TILE_SIZE), int((cy + half) // TILE_SIZE)
    for tx in range(tx0, tx1 + 1):
        for ty in range(ty0, ty1 + 1):
            tiles[(tx, ty)]["glyphs"].append(glyph)


def _render_tile(content, font, tx, ty):
    origin = (tx * TILE_SIZE, ty * TILE_SIZE)
    img = Image.new("RGBA", (TILE_SIZE, TILE_SIZE), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    for a, b, color in content["segs"]:
        draw.line(
            [(a[0] - origin[0], a[1] - origin[1]),
             (b[0] - origin[0], b[1] - origin[1])],
            fill=color, width=LINE_WIDTH,
        )
    for glyph in content["glyphs"]:
        _paste_glyph(img, glyph, font, origin)
    return img


def _render_zoom(streets, zoom, font, workers=1):
    """Render every tile for one zoom. Returns the tile count.

    Placement is global and stays serial. Once it is done every tile is
    independent: what it draws is fixed by its own bucketed segments and glyphs,
    in bucketing order. So the draw-and-encode loop, which is nearly all of the
    time, can run in ``workers`` processes and still write the bytes one process
    would.
    """
    projected = [(name, _project(poly, zoom)) for name, poly in streets]
    print(f"Raster z{zoom}: placing labels for {len(projected):,} runs ...")
    started = time.perf_counter()
    placements = _place_all(projected, font)
    print(f"Raster z{zoom}: {len(placements):,} labels placed in "
          f"{time.perf_counter() - started:.1f}s; bucketing ...")

    tiles = defaultdict(lambda: {"segs": [], "glyphs": []})
    for name, poly_px in projected:
        _bucket_segments(tiles, poly_px, _name_color(name))
    for glyphs in placements:
        for glyph in glyphs:
            _bucket_glyph(tiles, glyph, font)

    out_dir = os.path.join(config.RASTER_TILE_DIR, str(zoom))
    columns = defaultdict(list)
    for (tx, ty), content in tiles.items():
        columns[tx].append((ty, content["segs"], content["glyphs"]))
    jobs = [(tx, os.path.join(out_dir, str(tx)), column)
            for tx, column in columns.items()]

    started = time.perf_counter()
    if workers > 1 and len(tiles) >= POOL_MIN_TILES:
        used = min(workers, len(jobs))
        written = _render_columns(jobs, used)
    else:
        used = 1
        written = sum(_render_column(job, font) for job in jobs)
    if written != len(tiles):
        raise RuntimeError(f"Rendered {written:,} tiles of {len(tiles):,} planned "
                           f"under {out_dir}")
    print(f"Raster z{zoom}: wrote {written:,} tiles in "
          f"{time.perf_counter() - started:.1f}s "
          f"({used} worker{'' if used == 1 else 's'})")

    stale = _prune_tiles(out_dir, set(tiles))
    if stale:
        print(f"Raster z{zoom}: removed {stale:,} stale tiles")
    return written


def _render_column(job, font):
    """Draw and write one tile column (``<out_dir>/<x>/``); return its count."""
    tx, tdir, column = job
    os.makedirs(tdir, exist_ok=True)
    for ty, segs, glyphs in column:
        img = _render_tile({"segs": segs, "glyphs": glyphs}, font, tx, ty)
        # Palette-quantize (FASTOCTREE preserves alpha) -> ~1/3 smaller PNGs.
        quant = img.quantize(colors=256, method=Image.Quantize.FASTOCTREE)
        quant.save(os.path.join(tdir, f"{ty}.png"), optimize=True)
    return len(column)


_worker_font = None


def _worker_render(job):
    """Pool entry point: one column, with the font loaded once per process.

    A FreeType font is a handle on an open file and does not cross processes;
    loading the same file at the same size draws the same glyphs.
    """
    global _worker_font
    if _worker_font is None:
        _worker_font = ImageFont.truetype(FONT_PATH, FONT_SIZE)
    return _render_column(job, _worker_font)


def _render_columns(jobs, workers):
    """Render tile columns across a process pool; return the tile count.

    Work is split by column, so each process owns whole directories and no two
    write the same file. The heaviest columns go first, so a dense strip of
    downtown is not left running alone at the end. ``spawn`` is the only start
    method on Windows; naming it keeps a Linux run from forking a parent that
    holds a whole zoom's placement. ProcessPoolExecutor rather than
    multiprocessing.Pool: a worker that dies raises BrokenProcessPool instead
    of hanging the build until the task's time limit.
    """
    ordered = sorted(jobs, key=lambda job: -sum(len(s) + len(g) + 1
                                                for _, s, g in job[2]))
    ctx = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(workers, mp_context=ctx) as pool:
        futures = [pool.submit(_worker_render, job) for job in ordered]
        return sum(f.result() for f in as_completed(futures))


def _prune_tiles(out_dir, keys):
    """Delete tiles under ``out_dir`` this run did not write; return the count.

    Pruning after the write, rather than clearing the tree before it, costs one
    scandir instead of a minute of deleting 200k files -- and a crash mid-render
    leaves the previous zoom whole instead of half empty. Only ``<x>/<y>.png``
    is considered; anything else is left alone and keeps its column.
    """
    if not os.path.isdir(out_dir):
        return 0
    removed = 0
    with os.scandir(out_dir) as columns:
        for column in columns:
            if not (column.name.isdigit() and column.is_dir()):
                continue
            x = int(column.name)
            kept = 0
            with os.scandir(column.path) as entries:
                for tile in entries:
                    stem, ext = os.path.splitext(tile.name)
                    if ext != ".png" or not stem.isdigit() or not tile.is_file():
                        kept += 1
                    elif (x, int(stem)) in keys:
                        kept += 1
                    else:
                        os.remove(tile.path)
                        removed += 1
            if not kept:
                os.rmdir(column.path)
    return removed


def _prune_zooms(rendered):
    """Remove whole zoom directories this run did not render; return the count."""
    root = config.RASTER_TILE_DIR
    if not os.path.isdir(root):
        return 0
    removed = 0
    for name in sorted(os.listdir(root)):
        path = os.path.join(root, name)
        if name.isdigit() and int(name) not in rendered and os.path.isdir(path):
            shutil.rmtree(path)
            removed += 1
    return removed


def worker_count():
    """Raster processes: $STREETS_LAYER_WORKERS, else config, 0 = cores - 1."""
    env = os.environ.get("STREETS_LAYER_WORKERS", "").strip()
    n = int(env) if env else config.RASTER_WORKERS
    if n <= 0:
        n = (os.cpu_count() or 2) - 1
    return max(1, n)


def build_raster(slim_path=None):
    """Render PNG tiles for every zoom in config.RASTER_ZOOMS.

    Returns {zoom: tile_count}. Tiles are overwritten in place and whatever this
    run did not write is pruned afterwards, so a rebuild never leaves orphaned
    PNGs behind.
    """
    font = ImageFont.truetype(FONT_PATH, FONT_SIZE)
    streets = stitch.stitched_streets(slim_path)
    workers = worker_count()
    counts = {z: _render_zoom(streets, z, font, workers)
              for z in config.RASTER_ZOOMS}
    _prune_zooms(set(counts))
    return counts


# --- M5c debug: composite a lon/lat region's real tiles into one image ------

def debug_render_region(zoom, west, south, east, north, out_path):
    """Render the real tiles covering a lon/lat box and composite them.

    Tiles are produced by the actual pipeline (global placement), then stitched
    side by side over a light background with seam lines, so cross-tile
    continuity and collisions can be eyeballed. Used for the M5c visual check.
    """
    from src.tilemath import lonlat_to_tile

    font = ImageFont.truetype(FONT_PATH, FONT_SIZE)
    streets = stitch.stitched_streets()
    projected = [(name, _project(poly, zoom)) for name, poly in streets]
    placements = _place_all(projected, font)

    tiles = defaultdict(lambda: {"segs": [], "glyphs": []})
    for name, poly_px in projected:
        _bucket_segments(tiles, poly_px, _name_color(name))
    for glyphs in placements:
        for glyph in glyphs:
            _bucket_glyph(tiles, glyph, font)

    tx0, ty0 = lonlat_to_tile(west, north, zoom)
    tx1, ty1 = lonlat_to_tile(east, south, zoom)
    cols, rows = tx1 - tx0 + 1, ty1 - ty0 + 1
    canvas = Image.new(
        "RGBA", (cols * TILE_SIZE, rows * TILE_SIZE), (245, 245, 245, 255)
    )
    for tx in range(tx0, tx1 + 1):
        for ty in range(ty0, ty1 + 1):
            content = tiles.get((tx, ty))
            if content:
                tile = _render_tile(content, font, tx, ty)
                canvas.alpha_composite(
                    tile, ((tx - tx0) * TILE_SIZE, (ty - ty0) * TILE_SIZE)
                )
    # Seam lines so tile boundaries are visible in the check.
    draw = ImageDraw.Draw(canvas)
    for c in range(cols + 1):
        draw.line([(c * TILE_SIZE, 0), (c * TILE_SIZE, rows * TILE_SIZE)],
                  fill=(0, 120, 215, 90))
    for r in range(rows + 1):
        draw.line([(0, r * TILE_SIZE), (cols * TILE_SIZE, r * TILE_SIZE)],
                  fill=(0, 120, 215, 90))
    canvas.convert("RGB").save(out_path)
    print(f"wrote {out_path} ({cols}x{rows} tiles) z{zoom}")
