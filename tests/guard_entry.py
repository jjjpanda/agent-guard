import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_guard.cli import main
from agent_guard.core import guard

guard.TIMEOUT = 60
raise SystemExit(main(sys.argv[1:]))
