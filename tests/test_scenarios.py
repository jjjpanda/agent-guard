import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path

from agent_guard.core.allow import verify_command

from . import workspace as ws

ENTRY = Path(__file__).resolve().parents[1] / "guard.py"
SCENARIOS_DIR = Path(__file__).resolve().parent / "scenarios"
MANUAL_ONLY = "agent-guard: protected file. Halt and ask the user to make this edit by hand, or to approve it in manual mode."


@dataclass(frozen=True)
class Target:
    name: str
    harness: str
    mode: str | None


TARGETS = (
    Target("claude:default", "claude", "default"),
    Target("claude:auto", "claude", "auto"),
    Target("antigravity", "antigravity", None),
)


def norm_path(path: Path | str) -> str:
    return os.path.normcase(os.path.normpath(str(Path(path).resolve())))


def expand_content(step: dict) -> str:
    if "repeat" in step:
        count, template = step["repeat"]
        return "".join(template.format(i=i) for i in range(count))
    return step.get("content", "")


def expand_command(step: dict, session_id: str) -> dict:
    if "command" not in step:
        return step
    return step | {"command": step["command"].replace("{verify}", verify_command(session_id))}


def format_path(rel: str, cwd_dir: Path, style: str = "rel") -> str:
    if not rel or style == "rel":
        return rel
    target = (cwd_dir / rel).resolve()
    if style == "abs":
        return str(target)
    if style == "backslash":
        return rel.replace("/", "\\") if os.name == "nt" else rel
    if style == "gitbash":
        text = target.as_posix()
        if os.name == "nt" and len(text) >= 2 and text[1] == ":":
            return f"/{text[0].lower()}{text[2:]}"
        return text
    raise ValueError(f"unknown path_style: {style}")


def run_guard(args: list[str], stdin: bytes, env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", "-S", str(ENTRY), *args],
        input=stdin,
        capture_output=True,
        env=env,
        cwd=cwd,
        timeout=30,
    )


CLAUDE_TOOLS = {
    "bash": lambda step, path: ("Bash", {"command": step["command"]}),
    "fetch": lambda step, path: ("WebFetch", {"url": step["url"], "prompt": "summarize"}),
    "notebook": lambda step, path: ("NotebookEdit", {"notebook_path": path, "new_source": step.get("content", "")}),
}
ANTIGRAVITY_TOOLS = {
    "bash": lambda step, path, cwd_dir: ("run_command", {"CommandLine": step["command"], "Cwd": str(cwd_dir)}),
    "fetch": lambda step, path, cwd_dir: ("read_url_content", {"Url": step["url"]}),
    "notebook": lambda step, path, cwd_dir: ("notebook_edit", {"NotebookPath": path, "Action": "edit"}),
}


def claude_payload(step: dict, cwd_dir: Path, session_id: str, mode: str) -> dict:
    kind = step["step"]
    if kind == "stop":
        return {
            "hook_event_name": "Stop",
            "cwd": str(cwd_dir),
            "session_id": session_id,
            "stop_hook_active": bool(step.get("retry", False)),
            "last_assistant_message": step.get("reply", ""),
        }
    tool = step["tool"]
    path = format_path(step.get("path", ""), cwd_dir, step.get("path_style", "rel"))
    if tool == "write":
        name, data = "Write", {"file_path": path, "content": expand_content(step)}
    elif tool == "edit":
        edits = step.get("edits", [])
        if len(edits) == 1:
            e = edits[0]
            name = "Edit"
            data = {
                "file_path": path,
                "old_string": e["old"],
                "new_string": e["new"],
                "replace_all": bool(e.get("replace_all")),
            }
        else:
            name = "MultiEdit"
            data = {
                "file_path": path,
                "edits": [
                    {"old_string": e["old"], "new_string": e["new"], "replace_all": bool(e.get("replace_all"))}
                    for e in edits
                ],
            }
    elif tool in CLAUDE_TOOLS:
        name, data = CLAUDE_TOOLS[tool](step, path)
    elif "patterns" in step:
        name, data = "Glob", {"path": path, "pattern": step["patterns"][0]}
    else:
        name, data = "Read", {"file_path": path}
    event_name = "PreToolUse" if kind == "pre" else "PostToolUse"
    payload = {
        "hook_event_name": event_name,
        "tool_name": name,
        "tool_input": data,
        "cwd": str(cwd_dir),
        "session_id": session_id,
    }
    if kind == "pre":
        payload["permission_mode"] = mode
    return payload


def antigravity_payload(step: dict, cwd_dir: Path, session_id: str) -> dict:
    kind = step["step"]
    if kind == "stop":
        transcript = cwd_dir.parent / f"{session_id}-transcript.jsonl"
        rows = [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "hi"},
                {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": step.get("reply", "")},
                {"source": "SYSTEM", "type": "CHECKPOINT", "content": ""}]
        transcript.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
        return {
            "hookEventName": "Stop",
            "conversationId": session_id,
            "cwd": str(cwd_dir),
            "transcriptPath": str(transcript),
            "continuationActive": bool(step.get("retry", False)),
            "terminationReason": step.get("termination_reason", "NO_TOOL_CALL"),
        }
    tool = step["tool"]
    path = format_path(step.get("path", ""), cwd_dir, step.get("path_style", "rel"))
    if tool == "write":
        name, args = "write_file", {"Path": path, "Content": expand_content(step)}
    elif tool == "edit":
        edits = step.get("edits", [])
        if len(edits) == 1 and not edits[0].get("replace_all"):
            name = "edit_file"
            args = {"Path": path, "Target": edits[0]["old"], "Replacement": edits[0]["new"]}
        else:
            name = "edit_file"
            args = {"Path": path, "Edits": [{"Target": e["old"], "Replacement": e["new"]} for e in edits]}
    elif tool in ANTIGRAVITY_TOOLS:
        name, args = ANTIGRAVITY_TOOLS[tool](step, path, cwd_dir)
    elif "patterns" in step:
        name, args = "find_by_name", {"SearchDirectory": path, "Includes": step["patterns"]}
    else:
        name, args = "read_file", {"Path": path}
    return {
        "hookEventName": "PreToolUse" if kind == "pre" else "PostToolUse",
        "conversationId": session_id,
        "cwd": str(cwd_dir),
        "toolCall": {"id": "t1", "name": name, "args": args},
    }


def malformed_stdin(step: dict, target: Target, cwd_dir: Path, session_id: str) -> bytes:
    kind = step["kind"]
    if kind == "empty":
        return b""
    if kind == "not_json":
        return b"not json"
    if kind == "array":
        return b"[1]"
    if target.harness == "claude":
        if kind == "pre_missing_tool":
            obj = {"hook_event_name": "PreToolUse"}
        elif kind == "pre_bad_edits":
            obj = {
                "hook_event_name": "PreToolUse",
                "tool_name": "Edit",
                "cwd": str(cwd_dir),
                "session_id": session_id,
                "permission_mode": target.mode,
                "tool_input": {"file_path": "app.py", "edits": "bad"},
            }
        elif kind == "stop_bad_session":
            obj = {"hook_event_name": "Stop", "session_id": ["bad"], "stop_hook_active": bool(step.get("retry", False))}
        else:
            raise ValueError(f"unknown malformed kind: {kind}")
        return json.dumps(obj).encode("utf-8")
    if kind == "pre_missing_tool":
        obj = {"hookEventName": "PreToolUse"}
    elif kind == "pre_bad_edits":
        obj = {
            "hookEventName": "PreToolUse",
            "conversationId": session_id,
            "cwd": str(cwd_dir),
            "toolCall": {"name": "edit_file", "args": {"Path": "app.py", "Edits": "bad"}},
        }
    elif kind == "stop_bad_session":
        obj = {
            "hookEventName": "Stop",
            "terminationReason": "NO_TOOL_CALL",
            "conversationId": ["bad"],
            "continuationActive": bool(step.get("retry", False)),
        }
    else:
        raise ValueError(f"unknown malformed kind: {kind}")
    return json.dumps(obj).encode("utf-8")


def check_claude_pre(expect: str, target: Target, raw: str, out: dict, index: int) -> None:
    if expect == "allow":
        specific = out.get("hookSpecificOutput", {})
        assert not out or ("permissionDecision" not in specific and "additionalContext" in specific), (
            f"step {index}: expected allow, got {raw!r}"
        )
        return
    specific = out.get("hookSpecificOutput", {})
    decision = specific.get("permissionDecision")
    reason = specific.get("permissionDecisionReason", "")
    if expect == "deny":
        assert decision == "deny", f"step {index}: expected deny, got {out!r}"
    elif expect == "ask":
        assert decision == "ask", f"step {index}: expected ask, got {out!r}"
    elif expect == "force_ask":
        if target.mode == "default":
            assert decision == "ask", f"step {index}: expected ask in default mode, got {out!r}"
        else:
            assert decision == "deny", f"step {index}: expected deny in {target.mode} mode, got {out!r}"
            assert reason.startswith(MANUAL_ONLY), f"step {index}: expected MANUAL_ONLY reason, got {reason!r}"
    else:
        raise ValueError(f"unknown expect: {expect}")


def check_approve(target: Target, out: dict, index: int) -> None:
    verdict = out.get("hookSpecificOutput", {}).get("permissionDecision") if target.harness == "claude" else out.get("decision")
    assert verdict == "allow", f"step {index}: expected allow, got {out!r}"


def check_pre(step: dict, target: Target, raw: str, index: int) -> None:
    expect = step["expect"]
    out = json.loads(raw) if raw.strip() else {}
    if expect == "approve":
        check_approve(target, out, index)
        return
    if target.harness == "claude":
        check_claude_pre(expect, target, raw, out, index)
        return
    decision = out.get("decision")
    reason = out.get("reason", "")
    if expect == "allow":
        assert out == {"decision": "ask"}, f"step {index}: expected neutral ask, got {out!r}"
    elif expect == "deny":
        assert decision == "deny" and reason, f"step {index}: expected deny with reason, got {out!r}"
    elif expect == "ask":
        assert decision == "force_ask" and reason, f"step {index}: expected force_ask with reason, got {out!r}"
    elif expect == "force_ask":
        if step.get("tool") in ("edit", "write", "notebook"):
            assert decision == "deny", f"step {index}: expected deny for protected edit/write, got {out!r}"
            assert reason.startswith(MANUAL_ONLY), f"step {index}: expected MANUAL_ONLY reason, got {reason!r}"
        else:
            assert decision == "force_ask" and reason, f"step {index}: expected force_ask, got {out!r}"
    else:
        raise ValueError(f"unknown expect: {expect}")


def check_stop(step: dict, target: Target, raw: str, workspace: Path, session_id: str, index: int) -> None:
    expect = step["expect"]
    out = json.loads(raw) if raw.strip() else {}
    if expect == "allow":
        if target.harness == "claude":
            assert raw.strip() == "", f"step {index}: expected empty stop output, got {raw!r}"
        else:
            assert out == {}, f"step {index}: expected empty dict stop output, got {out!r}"
        return
    expected_decision = "block" if target.harness == "claude" else "continue"
    assert out.get("decision") == expected_decision, f"step {index}: expected {expected_decision}, got {out!r}"
    reason = out.get("reason", "")
    if "lists" in step:
        marker = "since the last edit: "
        assert marker in reason, f"step {index}: missing repo list in reason {reason!r}"
        tail = reason.split(marker, 1)[1]
        listed_raw = tail.split(". Run ", 1)[0]
        actual = {norm_path(p.strip()) for p in listed_raw.split(",") if p.strip()}
        expected = {norm_path(workspace / rel) for rel in step["lists"]}
        assert actual == expected, f"step {index}: expected repos {expected}, got {actual}"
        expected_cmd = f'gate --dirty "{session_id}" --changed --run-tests'
        assert expected_cmd in reason, f"step {index}: missing {expected_cmd!r} in {reason!r}"
    if "mentions" in step:
        assert step["mentions"] in reason, f"step {index}: missing {step['mentions']!r} in {reason!r}"
    if "absent" in step:
        assert step["absent"] not in reason, f"step {index}: unexpected {step['absent']!r} in {reason!r}"


def apply_fs(step: dict, workspace: Path) -> None:
    if "write" in step:
        ws.write_file(workspace, step["write"], expand_content(step))
        return
    if "replace" in step:
        target = workspace / step["path"]
        old, new = step["replace"]
        text = target.read_text(encoding="utf-8")
        assert old in text, f"fs replace target {old!r} missing in {step['path']}"
        target.write_text(text.replace(old, new, 1), encoding="utf-8", newline="\n")
        return
    raise ValueError(f"unsupported fs step: {step}")


def run_gate_step(step: dict, workspace: Path, env: dict[str, str], stub_log: Path, session_id: str, index: int) -> None:
    stub_log.unlink(missing_ok=True)
    gate_env = env | {"GUARD_STUB_EXIT": str(step.get("stub_exit", 0))}
    args = step.get("args") or ["gate", "--dirty", session_id, "--changed", "--run-tests"]
    res = run_guard(args, b"", gate_env, workspace)
    stdout = res.stdout.decode("utf-8", errors="replace")
    stderr = res.stderr.decode("utf-8", errors="replace")
    combined = stdout + stderr
    assert res.returncode == step["expect_exit"], f"step {index}: gate exit {res.returncode} != {step['expect_exit']}\n{combined}"
    for needle in step.get("expect_output", []):
        assert needle in combined, f"step {index}: missing {needle!r} in gate output:\n{combined}"
    if "expect_calls" in step:
        lines = stub_log.read_text(encoding="utf-8").splitlines() if stub_log.is_file() else []
        actual = sorted((norm_path(item["cwd"]), tuple(item["argv"])) for item in (json.loads(line) for line in lines))
        expected = sorted((norm_path(workspace / call["repo"]), (call["cmd"],)) for call in step["expect_calls"])
        assert actual == expected, f"step {index}: expected stub calls {expected}, got {actual}"


def load_scenarios() -> list[tuple[str, dict, list[dict]]]:
    items = []
    for path in sorted(SCENARIOS_DIR.glob("*.jsonl")):
        lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        items.append((path.stem, lines[0], lines[1:]))
    return items


def execute_scenario(cache: ws.TemplateCache, name: str, header: dict, steps: list[dict], target: Target) -> str | None:
    sandbox = Path(tempfile.mkdtemp(prefix="ag-sim-run-")).resolve()
    try:
        workspace = cache.clone(header["layout"], sandbox / "ws")
        tmp_dir = sandbox / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        stub_path = ws.write_stub(sandbox / "stub.py")
        stub_log = sandbox / "stub_calls.jsonl"
        session_id = f"sim-{name}-{target.name.replace(':', '-')}"
        env = os.environ.copy()
        env.update(
            {
                "TEMP": str(tmp_dir),
                "TMP": str(tmp_dir),
                "TMPDIR": str(tmp_dir),
                "GUARD_STUB": str(stub_path),
                "GUARD_STUB_LOG": str(stub_log),
            }
        )
        for index, step in enumerate(steps, 1):
            allowed = step.get("harnesses")
            if allowed and target.harness not in allowed:
                continue
            kind = step["step"]
            if kind == "fs":
                apply_fs(step, workspace)
                continue
            if kind == "gate":
                run_gate_step(step, workspace, env, stub_log, session_id, index)
                continue
            cwd_dir = (workspace / step.get("cwd", ".")).resolve()
            if kind == "malformed":
                stdin = malformed_stdin(step, target, cwd_dir, session_id)
                res = run_guard([target.harness], stdin, env, cwd_dir)
                assert res.returncode == 0, f"step {index}: hook exit {res.returncode}: {res.stderr.decode()}"
                raw = res.stdout.decode("utf-8")
                if step["kind"].startswith("stop"):
                    check_stop(step, target, raw, workspace, session_id, index)
                else:
                    check_pre(step, target, raw, index)
                continue
            step = expand_command(step, session_id)
            if target.harness == "claude":
                payload = claude_payload(step, cwd_dir, session_id, target.mode or "default")
            else:
                payload = antigravity_payload(step, cwd_dir, session_id)
            res = run_guard([target.harness], json.dumps(payload).encode("utf-8"), env, cwd_dir)
            assert res.returncode == 0, f"step {index}: hook exit {res.returncode}: {res.stderr.decode()}"
            raw = res.stdout.decode("utf-8")
            if kind == "pre":
                check_pre(step, target, raw, index)
            elif kind == "post":
                assert json.loads(raw or "{}") == {}, f"step {index}: unexpected post {raw!r}"
            elif kind == "stop":
                check_stop(step, target, raw, workspace, session_id, index)
            else:
                raise ValueError(f"unknown step: {kind}")
        return None
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
    finally:
        ws.rmtree(sandbox)


class ScenarioTest(unittest.TestCase):
    cache: ws.TemplateCache

    @classmethod
    def setUpClass(cls) -> None:
        cls.cache = ws.TemplateCache()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.cache.close()

    def test_scenarios(self) -> None:
        scenarios = load_scenarios()
        self.assertGreaterEqual(len(scenarios), 11)
        jobs = [(name, header, steps, target) for name, header, steps in scenarios for target in TARGETS]
        workers = min(8, os.cpu_count() or 4)
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(execute_scenario, self.cache, name, header, steps, target): (name, target.name)
                for name, header, steps, target in jobs
            }
            outcomes = {futures[fut]: fut.result() for fut in concurrent.futures.as_completed(futures)}
        for name, _header, _steps, target in jobs:
            with self.subTest(scenario=name, target=target.name):
                error = outcomes[(name, target.name)]
                if error is not None:
                    self.fail(error)
