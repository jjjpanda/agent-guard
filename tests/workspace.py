import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

IDENTITY = {"name": "Sim Tester", "email": "sim-tester@example.invalid"}
LAYOUTS = ("single", "super", "nongit", "ignored")
PY = "python" if shutil.which("python") else "python3"
STUB_SOURCE = (
    "import json, os, sys\n"
    "with open(os.environ['GUARD_STUB_LOG'], 'a', encoding='utf-8') as fh:\n"
    "    fh.write(json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd()}) + '\\n')\n"
    "raise SystemExit(int(os.environ.get('GUARD_STUB_EXIT', '0')))\n"
)


def stub_command(tag: str) -> str:
    return f'{PY} -I -S -c "import os,runpy;runpy.run_path(os.environ[\'GUARD_STUB\'],run_name=\'__main__\')" {tag}'


def write_stub(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(STUB_SOURCE, encoding="utf-8", newline="\n")
    return path


def _clear_readonly(func, path, _exc):
    os.chmod(path, stat.S_IWRITE)
    func(path)


def rmtree(path: Path) -> None:
    if not path.exists():
        return
    kw = {"onexc": _clear_readonly} if sys.version_info >= (3, 12) else {"onerror": _clear_readonly}
    shutil.rmtree(path, **kw)


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def write_file(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def init_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q")
    git(root, "config", "user.email", IDENTITY["email"])
    git(root, "config", "user.name", IDENTITY["name"])


def commit_all(root: Path, message: str = "base") -> None:
    git(root, "add", "-A")
    git(root, "commit", "-q", "--no-verify", "-m", message)


def _single_toml() -> str:
    return (
        'leak_patterns = ["\\\\bSIMLEAK\\\\b"]\n'
        f"test_command = '''{stub_command('single-tests')}'''\n"
    )


def _build_single(dest: Path, guard_toml: str | None) -> None:
    init_repo(dest)
    write_file(dest, "app.py", "x = 1\ny = 2\n")
    write_file(dest, "legacy.py", "# legacy comment\nx = 1\ny = 2\n")
    write_file(dest, "long_legacy.py", "".join(f"v{i} = {i}\n" for i in range(900)))
    write_file(dest, "AGENTS.md", "# Rules\n")
    toml = _single_toml() if guard_toml is None else guard_toml
    if toml:
        write_file(dest, ".agents/guard.toml", toml)
    commit_all(dest)


def _build_super(dest: Path) -> None:
    init_repo(dest)
    write_file(dest, ".gitignore", "child-a/\nchild-b/\n")
    write_file(
        dest,
        ".agents/guard.toml",
        'firewall = ["child-a/sealed", "child-b/sealed", "sealed"]\n'
        'protected = ["docs/policy.md", "child-a/docs/spec.md", "child-b/docs/spec.md"]\n'
        'leak_patterns = ["\\\\bSIMLEAK\\\\b"]\n'
        f"test_command = '''{stub_command('root-tests')}'''\n",
    )
    write_file(dest, "root_app.py", "root = 1\n")
    write_file(dest, "docs/policy.md", "policy\n")
    write_file(dest, "sealed/root_secret.txt", "secret\n")
    commit_all(dest)

    child_a = dest / "child-a"
    init_repo(child_a)
    write_file(
        child_a,
        ".agents/guard.toml",
        'protected = ["local_rules.md"]\n'
        f"test_command = '''{stub_command('child-a-tests')}'''\n",
    )
    write_file(child_a, "a.py", "a = 1\n")
    write_file(child_a, "sealed/data.csv", "k,v\n1,2\n")
    write_file(child_a, "docs/spec.md", "spec\n")
    write_file(child_a, "local_rules.md", "local\n")
    write_file(child_a, "AGENTS.md", "# Child A rules\n")
    commit_all(child_a)

    child_b = dest / "child-b"
    init_repo(child_b)
    write_file(child_b, ".gitignore", ".agents/\n")
    write_file(child_b, "b.py", "b = 1\n")
    write_file(child_b, "docs/spec.md", "spec\n")
    write_file(child_b, "extra.md", "extra\n")
    write_file(child_b, "AGENTS.md", "# Child B rules\n")
    commit_all(child_b)
    write_file(child_b, ".agents/guard.toml", 'protected = ["extra.md"]\n')


def _build_nongit(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    write_file(dest, "note.py", "x = 1\n")
    write_file(dest, "plain.txt", "hello\n")


def _build_ignored(dest: Path) -> None:
    init_repo(dest)
    write_file(dest, ".gitignore", "ignored.py\nignored.txt\nignored_dir/\n")
    write_file(
        dest,
        ".agents/guard.toml",
        'leak_patterns = ["\\\\bSIMLEAK\\\\b"]\n'
        f"test_command = '''{stub_command('ignored-tests')}'''\n",
    )
    write_file(dest, "tracked.py", "x = 1\n")
    commit_all(dest)
    write_file(dest, "ignored.py", "x = 1\n")
    write_file(dest, "ignored.txt", "clean\n")
    write_file(dest, "ignored_dir/scratch.txt", "clean\n")
    write_file(dest, "ignored_dir/scratch.py", "x = 1\n")


def build(layout: str, dest: Path, *, guard_toml: str | None = None) -> Path:
    if layout == "single":
        _build_single(dest, guard_toml)
    elif layout == "super":
        _build_super(dest)
    elif layout == "nongit":
        _build_nongit(dest)
    elif layout == "ignored":
        _build_ignored(dest)
    else:
        raise ValueError(f"unknown layout: {layout}")
    return dest


class TemplateCache:
    def __init__(self) -> None:
        self._dir = Path(tempfile.mkdtemp(prefix="ag-sim-tpl-")).resolve()
        self._templates = {name: build(name, self._dir / name) for name in LAYOUTS}

    def clone(self, layout: str, dest: Path) -> Path:
        if layout not in self._templates:
            raise ValueError(f"unknown layout: {layout}")
        shutil.copytree(self._templates[layout], dest)
        return dest

    def close(self) -> None:
        rmtree(self._dir)
