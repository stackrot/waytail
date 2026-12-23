from __future__ import annotations

import os
import stat
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from waytail import recent


class RecentExitTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name) / "state"
        self.file = self.state / "waytail" / "recent-exits.json"
        patcher = patch.dict(os.environ, {"XDG_STATE_HOME": str(self.state)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_latest_exit_comes_first_without_repeats(self) -> None:
        for key in ("london", "paris", "london", "oslo", "rome"):
            recent.remember_exit(key)

        self.assertEqual(recent.recent_exits(), ("rome", "oslo", "london"))

    def test_only_the_user_can_reach_the_list(self) -> None:
        recent.remember_exit("london")

        self.assertEqual(stat.S_IMODE(self.file.parent.stat().st_mode), 0o700)

    def test_remembering_the_latest_exit_again_writes_nothing(self) -> None:
        recent.remember_exit("london")

        with patch.object(Path, "write_text") as write:
            recent.remember_exit("london")

        write.assert_not_called()

    def test_damaged_list_reads_as_empty_and_is_replaced(self) -> None:
        self.file.parent.mkdir(parents=True)
        for content, expected in (
            (b"{broken", ()),
            (b"\xff\xfe", ()),
            (b'{"london": 1}', ()),
            (b'["london", 5, null]', ("london",)),
        ):
            with self.subTest(content=content):
                self.file.write_bytes(content)
                self.assertEqual(recent.recent_exits(), expected)
                recent.remember_exit("oslo")
                self.assertEqual(recent.recent_exits()[0], "oslo")

    def test_unwritable_state_directory_is_not_an_error(self) -> None:
        self.state.write_text("in the way", encoding="utf-8")

        recent.remember_exit("london")

        self.assertEqual(recent.recent_exits(), ())

    def test_state_defaults_to_the_home_directory(self) -> None:
        home = self.state / "home"
        with (
            patch.dict(os.environ, {"XDG_STATE_HOME": ""}),
            patch.object(Path, "home", return_value=home),
        ):
            recent.remember_exit("london")

        self.assertTrue((home / ".local/state/waytail/recent-exits.json").is_file())


if __name__ == "__main__":
    unittest.main()
