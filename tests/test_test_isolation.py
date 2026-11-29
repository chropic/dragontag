import json
import os
import subprocess
import sys
from pathlib import Path


def test_conftest_overrides_inherited_storage_paths(tmp_path):
    sentinels = {
        "DRAGONTAG_CONFIG_PATH": tmp_path / "sentinel-config",
        "DRAGONTAG_LIBRARY_PATH": tmp_path / "sentinel-library",
        "DRAGONTAG_DROP_PATH": tmp_path / "sentinel-drop",
    }
    env = os.environ.copy()
    env.update({key: str(path) for key, path in sentinels.items()})
    conftest = Path(__file__).with_name("conftest.py")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json, os, runpy; "
            f"runpy.run_path({str(conftest)!r}); "
            "print(json.dumps({k: os.environ[k] for k in "
            "('DRAGONTAG_CONFIG_PATH', 'DRAGONTAG_LIBRARY_PATH', 'DRAGONTAG_DROP_PATH')}))",
        ],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )

    isolated = json.loads(result.stdout)
    assert all(isolated[key] != str(path) for key, path in sentinels.items())
    assert not any(path.exists() for path in sentinels.values())
