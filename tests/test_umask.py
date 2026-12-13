import os
import pathlib
import subprocess
import tempfile
import unittest

class UmaskTests(unittest.TestCase):
    def test_creation_permissions(self):
        entrypoint = (pathlib.Path(__file__).resolve().parents[1] / "entrypoint.sh").read_text()
        prefix = entrypoint.split("echo '[kodi-arr] Initializing", 1)[0]
        self.assertIn('umask "$UMASK"', prefix)
        for value, directory, file in [(None, 0o775, 0o664), ("027", 0o750, 0o640)]:
            with tempfile.TemporaryDirectory() as tmp:
                env = os.environ.copy()
                env.pop("UMASK", None)
                if value is not None:
                    env["UMASK"] = value
                subprocess.run(["sh", "-c", prefix + '\nmkdir "$1/dir"\ntouch "$1/file"', "test", tmp], env=env, check=True)
                self.assertEqual((pathlib.Path(tmp)/"dir").stat().st_mode & 0o777, directory)
                self.assertEqual((pathlib.Path(tmp)/"file").stat().st_mode & 0o777, file)
        result = subprocess.run(["sh", "-c", prefix], env=dict(os.environ, UMASK="999"), capture_output=True)
        self.assertNotEqual(result.returncode, 0)
