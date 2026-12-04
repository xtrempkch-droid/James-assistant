import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from audio.pipewire import PipeWireError, require_tmpfs


class TmpfsGuardTests(unittest.TestCase):
    def test_refuses_non_tmpfs_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch("audio.pipewire.Path.read_text", return_value="36 25 0:32 / / ext4 rw - ext4 /dev/root rw\n"):
                with self.assertRaises(PipeWireError):
                    require_tmpfs(directory)


if __name__ == "__main__":
    unittest.main()
