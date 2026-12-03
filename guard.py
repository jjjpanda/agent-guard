import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_guard.cli import main

raise SystemExit(main(sys.argv[1:]))
