#!/usr/bin/env python3
"""
Recreates the mistake of 2026-08: maps whose every junction is left-hand.

Each test is one way such a map could reach a phone again. No map data, network
or Valhalla needed:  python3 -m unittest test_driving_side.py
"""

import contextlib
import io
import json
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path

import driving_side
import merge_manifest
import repack_v3

KEY = "2/786992"


def tile(right: int, left: int, key: str = KEY) -> bytes:
    """A tile with the given junctions, every other bit of them set."""
    level, tile_id = map(int, key.split("/"))
    head = bytearray(272)
    struct.pack_into("<Q", head, 0, level | tile_id << 3)
    head[16:21] = b"3.6.3"
    struct.pack_into("<Q", head, 40, right + left)
    node = bytearray(b"\xff" * 32)
    other = bytearray(node)
    other[21] &= ~0x08
    return bytes(head) + bytes(node) * right + bytes(other) * left + b"edges"


class DrivingSideTest(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def tree(self, raw: bytes) -> Path:
        path = self.root / "tiles" / repack_v3.member_name(KEY).removesuffix(".gz")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        return self.root / "tiles"

    def pack(self, region: str, raw: bytes) -> dict:
        source = self.root / "in.zip"
        with zipfile.ZipFile(source, "w") as zf:
            zf.writestr(repack_v3.member_name(KEY).removesuffix(".gz"), raw)
        return repack_v3.repack(source, region, self.root / "out")

    def test_everyMapDeclaresASide(self) -> None:
        spec = json.loads(driving_side.SPEC.read_text())
        for entry in spec["builds"]:
            driving_side.declared_side(entry["build"])
        for entry in spec["clusters"]:
            driving_side.declared_side(entry["cluster"])

    def test_aClusterNeverMixesSides(self) -> None:
        spec = json.loads(driving_side.SPEC.read_text())
        side_of = {i: b["driving_side"] for b in spec["builds"] for i in b["ids"]}
        for cluster in spec["clusters"]:
            sides = {side_of[i] for i in cluster["ids"] if i in side_of}
            self.assertEqual(sides, {cluster["driving_side"]}, cluster["cluster"])

    def test_packingACountryRefusesTheWrongSide(self) -> None:
        with self.assertRaises(SystemExit):
            self.pack("fr_full", tile(right=0, left=5))
        with self.assertRaises(SystemExit):
            self.pack("uk_full", tile(right=5, left=0))

    def test_oneWrongJunctionIsEnoughToRefuse(self) -> None:
        with self.assertRaises(SystemExit):
            self.pack("fr_full", tile(right=99, left=1))

    def test_packingAClusterRefusesTheWrongSide(self) -> None:
        with self.assertRaises(SystemExit):
            repack_v3.slice_cluster(self.tree(tile(0, 5)), "eu_alps", self.root / "out", "b")

    def test_packedMapsSayWhichSideWasChecked(self) -> None:
        self.assertEqual(self.pack("fr_full", tile(5, 0))["drivingSide"], "right")
        self.assertEqual(self.pack("uk_full", tile(0, 5))["drivingSide"], "left")

    def test_theListRefusesAMapNobodyChecked(self) -> None:
        with self.assertRaises(SystemExit):
            merge_manifest.require_side("fr_full", {"tiles": {}})
        with self.assertRaises(SystemExit):
            merge_manifest.require_side("fr_full", {"drivingSide": "left"})
        with self.assertRaises(SystemExit):
            merge_manifest.require_side("eu_alps.00", {"cluster": "eu_alps"})
        merge_manifest.require_side("eu_alps.00", {"cluster": "eu_alps", "drivingSide": "right"})

    def test_correctingChangesOnlyTheSide(self) -> None:
        wrong = tile(right=0, left=5)
        self.assertEqual(driving_side.with_side(wrong, KEY, "right"), tile(right=5, left=0))
        self.assertEqual(driving_side.with_side(tile(5, 0), KEY, "left"), wrong)

    def test_aTreeIsCorrectedInPlace(self) -> None:
        root = self.tree(tile(right=1, left=4))
        driving_side.fix_tree(root, "right")
        driving_side.check(root, "right")

    def test_anUnknownTileLayoutIsRefused(self) -> None:
        future = bytearray(tile(5, 0))
        future[16:21] = b"4.0.0"
        for raw, key in ((bytes(future), KEY), (tile(5, 0), "2/1")):
            with self.assertRaises(SystemExit):
                driving_side.count(raw, key)

    def test_anEmptyMapDoesNotPass(self) -> None:
        with self.assertRaises(SystemExit):
            self.pack("fr_full", tile(0, 0))


if __name__ == "__main__":
    unittest.main()
