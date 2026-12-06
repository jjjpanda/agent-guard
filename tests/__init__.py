import os
import tempfile
from pathlib import Path

os.environ["GIT_CONFIG_GLOBAL"] = str(Path(tempfile.mkdtemp(prefix="ag-gitconfig-")) / "gitconfig")
