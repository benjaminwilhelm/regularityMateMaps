#!/usr/bin/env python3
"""Two countries in one folder on the phone: python3 -m unittest test_country_folder.py"""

import json
import unittest

import merge_manifest
import repack_v3


def index(build: str, content: str, size: int = 5000) -> dict:
    return {"build": build, "tiles": {"2/790000": {"u": size, "h": content}}}


class CountryFolderTest(unittest.TestCase):
    def check(self, *indexes: dict) -> None:
        seen: dict = {}
        for n, i in enumerate(indexes):
            merge_manifest.require_own_folder(f"c{n}", i, seen)

    def test_sharing_a_folder_and_a_tile_is_refused(self) -> None:
        with self.assertRaises(SystemExit):
            self.check(index("v3", "a"), index("v3", "b"))

    def test_own_folders_equal_tiles_and_empty_tiles_are_fine(self) -> None:
        self.check(index("v-a", "a"), index("v-b", "b"))
        self.check(index("v3", "a"), index("v3", "a"))
        self.check(index("v3", "a"), index("v3", "b", size=512))

    def test_every_country_has_its_own_folder_unless_it_stays(self) -> None:
        ids = [b["build"] for b in json.loads(merge_manifest.SPEC.read_text())["builds"]]
        named = [repack_v3.country_build(i) for i in ids if i not in repack_v3.FIRST_FOLDER]
        self.assertEqual(len(named), len(set(named)))
        self.assertNotIn(repack_v3.BUILD_ID, named)
        # Behind every cluster's name, before the shared folder: how the apps break a tie.
        self.assertTrue(all("us_" < n < repack_v3.BUILD_ID for n in named))


if __name__ == "__main__":
    unittest.main()
