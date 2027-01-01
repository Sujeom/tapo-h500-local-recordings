"""Propose a stable PyTapo pin without installing it in Home Assistant."""
import json
from pathlib import Path
import re
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = Path("custom_components/tapo_h500")
MANIFEST = COMPONENT / "manifest.json"


def newer(current: str, info: dict) -> bool:
    version = info["version"]
    if info.get("yanked") or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        return False
    return tuple(map(int, version.split("."))) > tuple(map(int, current.split(".")))


def update(root: Path, info: dict) -> str:
    pins = json.loads((root / MANIFEST).read_text())["requirements"]
    current, = [pin.removeprefix("pytapo==") for pin in pins if pin.startswith("pytapo==")]
    if not newer(current, info):
        return ""
    version = info["version"]
    changes = {}
    for file, prefix in ((MANIFEST, "pytapo=="), (COMPONENT / "quality_scale.yaml", "pytapo "),
                         (Path("docs/recording-fixes.md"), "PyTapo to ")):
        path = root / file
        content = path.read_text()
        if prefix + current not in content:
            raise ValueError(f"Missing current version in {file}")
        changes[path] = content.replace(prefix + current, prefix + version)
    for path, content in changes.items():
        path.write_text(content)
    return version


if __name__ == "__main__":
    with urlopen("https://pypi.org/pypi/pytapo/json", timeout=15) as response:
        print(update(ROOT, json.load(response)["info"]))
