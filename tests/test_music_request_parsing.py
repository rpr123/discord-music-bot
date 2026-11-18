import ast
import unittest
from pathlib import Path

import music_request_parsing


class MusicRequestParsingTests(unittest.TestCase):
    def test_module_depends_only_on_the_standard_library(self) -> None:
        source = Path(music_request_parsing.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported_modules = {
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module
        }
        imported_modules.update(
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        )

        self.assertEqual(
            imported_modules,
            {"__future__", "re", "urllib.parse"},
        )

    def test_auto_count_is_clamped_to_the_supplied_limit(self) -> None:
        self.assertEqual(music_request_parsing.clamp_auto_count(0, 25), 1)
        self.assertEqual(music_request_parsing.clamp_auto_count(999, 25), 25)

    def test_direct_playlist_url_is_bulk_but_video_url_is_not(self) -> None:
        playlist = "https://www.youtube.com/playlist?list=PL123"
        video = "https://www.youtube.com/watch?v=abcdefghijk&list=PL123"

        self.assertTrue(music_request_parsing.is_bulk_youtube_url(playlist))
        self.assertFalse(music_request_parsing.is_bulk_youtube_url(video))
