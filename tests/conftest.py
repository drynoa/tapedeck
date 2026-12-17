import os
import sys
import tempfile
from pathlib import Path

_tmp = tempfile.mkdtemp(prefix="tapedeck-test-")
os.environ["TAPEDECK_DATA"] = _tmp
os.environ["TAPEDECK_CONFIG"] = str(Path(_tmp) / "none.toml")
os.environ["TAPEDECK_ENV_FILE"] = str(Path(_tmp) / "none.env")
os.environ["TAPEDECK_IMPORT"] = str(Path(_tmp) / "import")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
