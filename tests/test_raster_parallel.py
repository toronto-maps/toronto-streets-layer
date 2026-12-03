"""The raster pool writes the same bytes as one process, and stale tiles go."""

import hashlib
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PIL import ImageFont  # noqa: E402

from src import config, raster  # noqa: E402

# Two named streets crossing downtown, long enough at z16 to carry labels and
# to span a few hundred tiles -- enough columns for the pool to split.
STREETS = [
    ("Yonge Street", [(-79.3870, 43.6400), (-79.3900, 43.6700), (-79.3950, 43.7000)]),
    ("Queen Street West", [(-79.4300, 43.6440), (-79.3900, 43.6520), (-79.3500, 43.6600)]),
]


def _tree(root):
    out = {}
    for d, _, files in os.walk(root):
        for f in files:
            p = os.path.join(d, f)
            with open(p, "rb") as fh:
                out[os.path.relpath(p, root)] = hashlib.sha1(fh.read()).hexdigest()
    return out


def _render(tmp_path, monkeypatch, name, workers):
    root = tmp_path / name
    monkeypatch.setattr(config, "RASTER_TILE_DIR", str(root))
    monkeypatch.setattr(raster, "POOL_MIN_TILES", 0)
    font = ImageFont.truetype(raster.FONT_PATH, raster.FONT_SIZE)
    n = raster._render_zoom(STREETS, 16, font, workers=workers)
    return n, _tree(root)


def test_pool_writes_the_same_bytes_as_one_process(tmp_path, monkeypatch):
    n1, serial = _render(tmp_path, monkeypatch, "serial", 1)
    n4, pooled = _render(tmp_path, monkeypatch, "pooled", 4)
    assert n1 == n4 == len(serial) > 20
    assert pooled == serial


def test_prune_removes_only_unwritten_tiles(tmp_path):
    out = tmp_path / "16"
    (out / "5").mkdir(parents=True)
    (out / "6").mkdir()
    for rel in ("5/1.png", "5/2.png", "6/1.png", "5/notes.txt"):
        (out / rel).write_bytes(b"x")
    removed = raster._prune_tiles(str(out), {(5, 1)})
    assert removed == 2
    assert sorted(_tree(out)) == [os.path.join("5", "1.png"), os.path.join("5", "notes.txt")]
    assert not (out / "6").exists()


def test_prune_zooms_drops_zooms_no_longer_rendered(tmp_path, monkeypatch):
    for z in ("14", "20", "debug"):
        (tmp_path / z).mkdir()
    monkeypatch.setattr(config, "RASTER_TILE_DIR", str(tmp_path))
    assert raster._prune_zooms({14}) == 1
    assert sorted(os.listdir(tmp_path)) == ["14", "debug"]


def test_worker_count_env_override(monkeypatch):
    monkeypatch.setenv("STREETS_LAYER_WORKERS", "3")
    assert raster.worker_count() == 3
    monkeypatch.setenv("STREETS_LAYER_WORKERS", "0")
    assert raster.worker_count() == max(1, (os.cpu_count() or 2) - 1)
