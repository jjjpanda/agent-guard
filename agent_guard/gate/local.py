import json
import subprocess
import sys
from pathlib import Path

RUNNER = """
import importlib.util, json, sys
from pathlib import Path
try:
    spec = importlib.util.spec_from_file_location(Path(sys.argv[1]).stem, sys.argv[1])
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    result = list(module.check(Path(sys.argv[2]), json.loads(sys.stdin.read())))
except Exception as error:
    result = {"crash": f"{type(error).__name__}: {error}"}
print(json.dumps(result))
"""


def run(name: str, root: Path, cfg: dict) -> tuple[list[str], list[str]]:
    if not Path(name).is_file():
        return [f"unknown plugin: {name}"], []
    out = subprocess.run([sys.executable, "-I", "-c", RUNNER, name, str(root)], input=json.dumps(cfg, default=str),
                         capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=root)
    try:
        result = json.loads(out.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        return [f"plugin {name} crashed: {(out.stderr.strip().splitlines() or ['no output'])[-1]}"], []
    if isinstance(result, dict):
        return [f"plugin {name} crashed: {result['crash']}"], []
    return result[0], result[1]
