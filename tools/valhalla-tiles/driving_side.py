#!/usr/bin/env python3
"""
State, on purpose, which side of the road each map drives on -- and prove it.

Why this exists
---------------

Valhalla marks every junction with the driving side of the country it lies in,
and reads that from an admin database. We never build one. With the default
settings a missing database is only a log line, and the builder then marks
**every junction in the world as left-hand traffic**. Nothing fails: routes look
right, but roundabout exits are counted the wrong way round (a first exit is
announced as the second), and turns are weighted as if crossing traffic came
from the other side. Every map published before 2026-12-27 has that defect.

An admin database is not needed. Every build and every cluster lies wholly on
one side, so ``regions.v3.json`` declares ``driving_side`` for each, and this
script writes that into the finished tiles. It changes one bit per junction:
no id, size, road or connection moves, so a corrected tile is interchangeable
with the original on a phone that already holds its neighbours, and the build
id must NOT be bumped for it.

Usage
-----

    # after valhalla_build_tiles: write the side and verify it
    python3 driving_side.py tree --map fr_full ./out/tiles

    # fail unless every junction has the declared side
    python3 driving_side.py check --map fr_full ./packed/fr_full.vtar

    # correct a published map without rebuilding it
    python3 driving_side.py repack --map fr_full --idx fr_full.idx.json \\
        --vtar fr_full.vtar --out ./fixed --revision 2

    # an old map that is already right: check it and say so in its index
    python3 driving_side.py label --map uk_full --idx uk_full.idx.json --vtar uk_full.vtar

    # what phones really get: sample every map on the live release
    python3 driving_side.py live

``repack`` writes the tiles under a **new** ``.vtar`` name and keeps the index
name. Phones fetch byte ranges of a .vtar while driving, so the old file has to
stay on the release next to the new one; and they look a held map's index up by
name when offline, so that name has to stay the same.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import struct
import sys
import tarfile
import time
import urllib.request
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

from repack_v3 import add_tile, gzip_blob, id_of, level_of, tile_key

RELEASE = "https://github.com/benjaminwilhelm/regularityMateMaps/releases/download/maps-v3/"

SPEC = Path(__file__).resolve().parent / "regions.v3.json"

# Valhalla 3.x: a 272-byte GraphTileHeader, then 32 bytes per NodeInfo. The
# driving side is bit 43 of a node's third 64-bit word, i.e. bit 3 of byte 21.
HEADER_BYTES = 272
NODE_BYTES = 32
SIDE_BYTE = 21
SIDE_MASK = 0x08

SET = {
    "right": bytes(i | SIDE_MASK for i in range(256)),
    "left": bytes(i & ~SIDE_MASK for i in range(256)),
}
IS_RIGHT = bytes(1 if i & SIDE_MASK else 0 for i in range(256))


def declared_side(map_id: str) -> str:
    """The side ``regions.v3.json`` declares for a build or a cluster."""
    spec = json.loads(SPEC.read_text())
    for kind, name in (("builds", "build"), ("clusters", "cluster")):
        for entry in spec.get(kind, []):
            if entry[name] == map_id:
                side = entry.get("driving_side")
                if side not in SET:
                    raise SystemExit(f"{map_id}: driving_side must be 'left' or 'right', got {side!r}")
                return side
    raise SystemExit(f"{map_id} is not a build or cluster in {SPEC.name}")


def side_slice(tile: bytes, key: str) -> slice:
    """Where the side bytes of a tile's junctions are.

    The layout is Valhalla's private one, so a future version could move it and
    this would then quietly corrupt every junction. The checks refuse anything
    that is not a 3.x tile carrying the id its file name promises.
    """
    if len(tile) < HEADER_BYTES:
        raise SystemExit(f"{key}: {len(tile)} bytes is not a tile")
    graph_id = struct.unpack_from("<Q", tile, 0)[0]
    found = (graph_id & 0x7, (graph_id >> 3) & 0x3FFFFF)
    if found != (level_of(key), id_of(key)):
        raise SystemExit(f"{key}: header says {found[0]}/{found[1]}; unknown tile layout")
    version = tile[16:32].split(b"\0")[0]
    if not version.startswith(b"3."):
        raise SystemExit(f"{key}: Valhalla {version!r}; check NodeInfo's layout before using this")
    nodes = struct.unpack_from("<Q", tile, 40)[0] & 0x1FFFFF
    end = HEADER_BYTES + NODE_BYTES * nodes
    if end > len(tile):
        raise SystemExit(f"{key}: {nodes} junctions do not fit in {len(tile)} bytes")
    return slice(HEADER_BYTES + SIDE_BYTE, end, NODE_BYTES)


def count(tile: bytes, key: str) -> tuple[int, int]:
    """(junctions marked right-hand, all junctions)."""
    sides = bytes(tile[side_slice(tile, key)])
    return sides.translate(IS_RIGHT).count(1), len(sides)


def with_side(tile: bytes, key: str, side: str) -> bytes:
    out = bytearray(tile)
    where = side_slice(tile, key)
    out[where] = bytes(out[where]).translate(SET[side])
    return bytes(out)


def judge(name: str, side: str, right: int, total: int) -> None:
    good = right if side == "right" else total - right
    print(f"  {name}: {good} of {total} junctions are {side}-hand")
    if total == 0 or good != total:
        raise SystemExit(f"{name}: declared {side}-hand, but {total - good} junction(s) are not")


def tiles_of(source: Path):
    """Every (key, raw tile) of a tile tree or a .vtar."""
    if source.is_dir():
        for path in source.rglob("*.gph"):
            if key := tile_key(str(path)):
                yield key, path.read_bytes()
    else:
        with tarfile.open(source) as tf:
            for member in tf:
                key = tile_key(member.name.removesuffix(".gz"))
                yield key, gzip.decompress(tf.extractfile(member).read())


def check(source: Path, side: str) -> None:
    right = total = 0
    for key, tile in tiles_of(source):
        r, t = count(tile, key)
        right, total = right + r, total + t
    judge(source.name, side, right, total)


def fix_tree(root: Path, side: str) -> None:
    for path in root.rglob("*.gph"):
        key = tile_key(str(path))
        if not key:
            continue
        old = path.read_bytes()
        new = with_side(old, key, side)
        if new != old:
            # Renamed into place, so an interrupted run never leaves half a tile.
            temp = path.with_suffix(".tmp")
            temp.write_bytes(new)
            os.replace(temp, path)
    check(root, side)


def _fix_one(job: tuple[str, str, int, int, str, str]) -> tuple[str, bytes, bytes, int, int]:
    vtar, key, offset, size, expected, side = job
    with open(vtar, "rb") as f:
        f.seek(offset)
        old = gzip.decompress(f.read(size))
    if "sha256:" + hashlib.sha256(old).hexdigest() != expected:
        raise SystemExit(f"{key}: the original does not match its index")
    new = with_side(old, key, side)
    right, total = count(new, key)
    return key, gzip_blob(new, 6), new, right, total


def in_order(pool: ProcessPoolExecutor, jobs: list, ahead: int):
    """``pool.map`` with a bound on finished tiles waiting in memory."""
    waiting = []
    for job in jobs:
        waiting.append(pool.submit(_fix_one, job))
        if len(waiting) >= ahead:
            yield waiting.pop(0).result()
    for future in waiting:
        yield future.result()


def repack(vtar: Path, idx: Path, side: str, out: Path, revision: int, workers: int) -> None:
    doc = json.loads(idx.read_text())
    asset = idx.name.removesuffix(".idx.json")
    new_name = f"{asset}.r{revision}.vtar"
    out.mkdir(parents=True, exist_ok=True)
    order = sorted(doc["tiles"], key=lambda k: doc["tiles"][k]["o"])
    jobs = [(str(vtar), k, doc["tiles"][k]["o"], doc["tiles"][k]["c"], doc["tiles"][k]["h"], side) for k in order]

    started = time.time()
    index, right, total = {}, 0, 0
    part = out / (new_name + ".part")
    with ProcessPoolExecutor(workers) as pool, tarfile.open(part, "w", format=tarfile.GNU_FORMAT) as tf:
        for key, blob, raw, r, t in in_order(pool, jobs, workers * 3):
            index[key] = add_tile(tf, key, blob, raw)
            if index[key]["u"] != doc["tiles"][key]["u"]:
                raise SystemExit(f"{key}: size changed; phones would discard the tile they hold")
            right, total = right + r, total + t
    judge(asset, side, right, total)
    if part.stat().st_size >= 2 * 1024**3:
        raise SystemExit(f"{new_name} is over GitHub's 2 GiB asset limit")
    os.replace(part, out / new_name)
    # ``vtar`` names the file these offsets belong to; merge_manifest.py reads it.
    new_doc = {**doc, "tiles": index, "vtar": new_name, "vtarBytes": (out / new_name).stat().st_size,
               "drivingSide": side}
    (out / idx.name).write_text(json.dumps(new_doc, separators=(",", ":"), sort_keys=True))
    print(f"  {new_name}: {len(index)} tiles, {new_doc['vtarBytes']/1e6:.0f} MB, {time.time()-started:.0f} s")


def label(vtar: Path, idx: Path, side: str) -> None:
    check(vtar, side)
    doc = json.loads(idx.read_text())
    if doc["vtarBytes"] != vtar.stat().st_size:
        raise SystemExit(f"{idx.name} does not describe {vtar.name}")
    idx.write_text(json.dumps({**doc, "drivingSide": side}, separators=(",", ":"), sort_keys=True))


def _download(name: str, first: int | None = None, last: int | None = None) -> bytes:
    request = urllib.request.Request(RELEASE + name)
    if first is not None:
        request.add_header("Range", f"bytes={first}-{last}")
    with urllib.request.urlopen(request, timeout=60) as response:
        if first is not None and response.status != 206:
            raise SystemExit(f"{name}: ranged reads are not served")
        return response.read()


def _live_one(job: tuple[str, str, str]) -> str | None:
    """Fetches three tiles of a published map as a phone does. None when right."""
    map_id, idx_name, vtar = job
    try:
        side = declared_side(map_id)
        tiles = json.loads(_download(idx_name))["tiles"]
        # Small ones with roads in them; stubs hold no junctions to look at.
        keys = sorted((k for k, e in tiles.items() if e["u"] > 20_000), key=lambda k: tiles[k]["c"])
        right = total = 0
        for key in keys[len(keys) // 4 :: max(1, len(keys) // 4)][:3]:
            entry = tiles[key]
            raw = gzip.decompress(_download(vtar, entry["o"], entry["o"] + entry["c"] - 1))
            if "sha256:" + hashlib.sha256(raw).hexdigest() != entry["h"]:
                return f"{idx_name}: {key} does not match its checksum in {vtar}"
            r, t = count(raw, key)
            right, total = right + r, total + t
        good = right if side == "right" else total - right
        return None if total and good == total else f"{vtar}: {good} of {total} junctions are {side}-hand"
    except (Exception, SystemExit) as error:
        return f"{idx_name}: {error}"


def live() -> None:
    manifest = json.loads(_download("regions-v3.json"))
    # One asset can serve several region ids, so the asset name names the build.
    jobs = {(r["idx"].removesuffix(".idx.json"), r["idx"], r["vtar"]) for r in manifest["regions"]}
    jobs |= {(c["id"], a["idx"], a["vtar"]) for c in manifest["clusters"] for a in c["assets"]}
    with ThreadPoolExecutor(8) as pool:
        wrong = [answer for answer in pool.map(_live_one, sorted(jobs)) if answer]
    print(f"{len(jobs) - len(wrong)} of {len(jobs)} published maps are right")
    if wrong:
        raise SystemExit("\n".join(wrong))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("live")
    for name in ("tree", "check", "repack", "label"):
        p = sub.add_parser(name)
        p.add_argument("--map", required=True, help="build or cluster id in regions.v3.json")
        if name in ("repack", "label"):
            p.add_argument("--vtar", type=Path, required=True)
            p.add_argument("--idx", type=Path, required=True)
        if name == "repack":
            p.add_argument("--out", type=Path, required=True)
            p.add_argument("--revision", type=int, default=2)
            p.add_argument("--workers", type=int, default=5)
        elif name != "label":
            p.add_argument("path", type=Path)
    args = ap.parse_args()
    if args.command == "live":
        live()
        return 0
    side = declared_side(args.map)
    if args.command == "tree":
        fix_tree(args.path, side)
    elif args.command == "check":
        check(args.path, side)
    elif args.command == "label":
        label(args.vtar, args.idx, side)
    else:
        repack(args.vtar, args.idx, side, args.out, args.revision, args.workers)
    return 0


if __name__ == "__main__":
    sys.exit(main())
