import os
import pathlib
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
PATCHER = ROOT / "integrations/chorus2/99-kodi-arr-shortcut.sh"
SETUP = ROOT / "integrations/chorus2/setup.sh"

class ChorusInstallerTests(unittest.TestCase):
    def test_embedded_patcher_matches(self):
        self.assertIn(PATCHER.read_text(), SETUP.read_text())
        for path in (PATCHER, SETUP):
            subprocess.run(["bash", "-n", str(path)], check=True)
        self.assertNotIn('docker exec "$container" test -f', SETUP.read_text())
        self.assertNotIn('docker exec "$name" test -f', SETUP.read_text())

    def test_install_repair_repeat_remove(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "js").mkdir()
            bundle = root / "js/kodi-webinterface.js"
            bundle.write_text("// original")
            html = '<html><body><script src="js/kodi-webinterface.js"></script></body></html>'
            index = root / "index.html"
            index.write_text(html)
            saved = root / "profile/userdata/kodi-arr-shortcut-url.txt"
            saved.parent.mkdir(parents=True)
            url = "http://192.168.1.15:18790/"
            saved.write_text(url + r"\n")
            env = dict(os.environ, KODI_ARR_CHORUS_ROOT=str(root),
                       KODI_ARR_URL_FILE=str(saved), KODI_ARR_SHORTCUT_URL="")
            for args in ([], [url], []):
                subprocess.run(["bash", str(PATCHER), *args], env=env, check=True)
                self.assertEqual(saved.read_text(), url + "\n")
                self.assertEqual(index.read_text().count("js/kodi-arr-shortcut.js"), 1)
                self.assertIn('</script>\n        <script src="js/kodi-arr-shortcut.js"', index.read_text())
                self.assertIn('"' + url + '"', (root / "js/kodi-arr-shortcut.js").read_text())
                self.assertEqual(bundle.read_text(), "// original")
            subprocess.run(["bash", str(PATCHER), "--remove"], env=env, check=True)
            self.assertFalse(saved.exists())
            self.assertNotIn("js/kodi-arr-shortcut.js", index.read_text())
            self.assertNotIn(r"\n", index.read_text())
            self.assertEqual(bundle.read_text(), "// original")

    def test_host_setup_explicit_native_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            root = base / "custom chorus"
            (root / "js").mkdir(parents=True)
            (root / "index.html").write_text('<script src="js/kodi-webinterface.js"></script>')
            (root / "js/kodi-webinterface.js").write_text("// original")
            profile = base / "custom profile"
            (profile / "userdata").mkdir(parents=True)
            url = "http://example.invalid:18790/"
            args = ["bash", str(SETUP), "--native", "--root", str(root), "--profile", str(profile)]
            subprocess.run(args + ["--url", url], check=True, stdin=subprocess.DEVNULL)
            self.assertEqual((profile / "userdata/kodi-arr-shortcut-url.txt").read_text(), url + "\n")
            subprocess.run(args + ["--remove"], check=True, stdin=subprocess.DEVNULL)
            self.assertFalse((root / "js/kodi-arr-shortcut.js").exists())
