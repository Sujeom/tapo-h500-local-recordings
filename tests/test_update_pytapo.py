import json
from pathlib import Path
import tempfile
import unittest
import sys

sys.path.insert(0, str(Path(__file__).parents[1] / "tools"))
import update_pytapo as updater


class PinUpdate(unittest.TestCase):
    def test_skip(self):
        for v in ("1.0.0", "1.1.0", "1.1.1rc1", "1.2.0+local", "2.0.0; echo"):
            self.assertFalse(updater.newer("1.1.0", dict(version=v)))
        self.assertFalse(updater.newer("1.1.0", dict(version="2.0.0", yanked=True)))

    def test_update_once(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            component = root / updater.COMPONENT
            component.mkdir(parents=True)
            (root / "docs").mkdir()
            (root / updater.MANIFEST).write_text(json.dumps({"requirements":["pytapo==1.9.9"]}))
            (component / "quality_scale.yaml").write_text("pytapo 1.9.9")
            doc = root / "docs/recording-fixes.md"
            doc.write_text("PyTapo to 1.9.9")
            self.assertEqual(updater.update(root, dict(version="1.10.0")), "1.10.0")
            self.assertEqual(doc.read_text(), "PyTapo to 1.10.0")
            self.assertEqual((component / "quality_scale.yaml").read_text(), "pytapo 1.10.0")
            self.assertEqual(updater.update(root, dict(version="1.10.0")), "")
