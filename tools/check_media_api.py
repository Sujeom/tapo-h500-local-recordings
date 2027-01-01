"""Load the H500 media client with the real PyTapo dependency, offline."""
from importlib.metadata import version
import json
from pathlib import Path
import sys
import types

component = Path(__file__).resolve().parents[1] / "custom_components/tapo_h500"
manifest = json.loads((component / "manifest.json").read_text())
assert "pytapo==" + version("pytapo") in manifest["requirements"]
package = types.ModuleType("tapo_h500")
package.__path__ = [str(component)]
sys.modules["tapo_h500"] = package
from tapo_h500.api import H500Client, HttpMediaSession, Tapo

assert callable(HttpMediaSession._start)
assert callable(Tapo.performRequest)
assert callable(Tapo.executeFunction)
assert callable(H500Client.iter_recording)
print("PyTapo media API import OK", version("pytapo"))
