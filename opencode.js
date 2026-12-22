import { spawn } from "node:child_process";
import { accessSync, constants, statSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const GUARD = fileURLToPath(new URL("guard.py", import.meta.url));
const GUARD_DIR = fileURLToPath(new URL(".", import.meta.url));
const USER = "agent-guard: this needs the user. Don't work around it. Ask, and go on with other work.";
const TIMEOUT_MS = 15000;
const STOP_TIMEOUT_MS = 30000;

function isRunnable(file) {
  try {
    if (!statSync(file).isFile()) return false;
    if (process.platform !== "win32") accessSync(file, constants.X_OK);
    return true;
  } catch {
    return false;
  }
}

function resolvePython(cmd) {
  if (path.isAbsolute(cmd) || cmd.includes("/") || cmd.includes("\\")) {
    return path.resolve(GUARD_DIR, cmd);
  }
  const exts = process.platform === "win32" && !/\.(com|exe)$/i.test(cmd) ? [".com", ".exe"] : [""];
  for (const rawDir of (process.env.PATH || "").split(path.delimiter)) {
    const dir = rawDir.replace(/^"|"$/g, "");
    if (!dir || !path.isAbsolute(dir)) continue;
    for (const ext of exts) {
      const candidate = path.join(dir, cmd + ext);
      if (isRunnable(candidate)) return candidate;
    }
  }
  return cmd;
}

const PYTHON = resolvePython(process.env.AGENT_GUARD_PYTHON || "python");
const ACTION = { bash: "shell", write: "edit", patch: "edit", apply_patch: "edit" };
const READS = new Set(["read", "glob", "grep"]);
const EDITS = new Set(["edit", "write", "patch", "apply_patch"]);
const SHELLS = new Set(["shell", "bash"]);

function runGuard(payload) {
  return new Promise((resolve, reject) => {
    const child = spawn(PYTHON, ["-I", "-S", GUARD, "opencode"], { cwd: GUARD_DIR, windowsHide: true });
    const timer = setTimeout(() => {
      reject(Object.assign(new Error("agent-guard hung"), { hung: true }));
      child.kill();
    }, payload.event === "stop" ? STOP_TIMEOUT_MS : TIMEOUT_MS);
    let out = "";
    child.stdout.on("data", (chunk) => (out += chunk));
    child.on("error", reject);
    child.on("close", (code) => {
      clearTimeout(timer);
      if (code !== 0) return reject(new Error(`agent-guard exited with ${code}`));
      try {
        resolve(JSON.parse(out));
      } catch (error) {
        reject(error);
      }
    });
    child.stdin.on("error", () => {});
    child.stdin.end(JSON.stringify(payload));
  });
}

function isGuarded(tool) {
  return READS.has(tool) || EDITS.has(tool) || SHELLS.has(tool);
}

function sessionInfo(state, sessionID) {
  return Promise.resolve()
    .then(() => state.ctx.session.get({ sessionID }))
    .catch(() => null);
}

async function sessionCwd(state, sessionID) {
  const info = await sessionInfo(state, sessionID);
  return info?.location?.directory || state.cwd;
}

async function rootSession(state, sessionID) {
  if (!state.roots.has(sessionID)) {
    const lookup = sessionInfo(state, sessionID).then((info) =>
      info?.parentID ? rootSession(state, info.parentID) : sessionID,
    );
    state.roots.set(sessionID, lookup);
  }
  return state.roots.get(sessionID);
}

function verdict(result) {
  const decision = result?.decision ?? "ask";
  return { decision, reason: result?.reason || `agent-guard: ${decision}` };
}

function failedPre(error) {
  if (error.hung) return { decision: "pass" };
  return { decision: "ask", reason: `${USER} The hook failed (${error.message}).` };
}

async function pre(state, event) {
  if (!isGuarded(event.tool)) return;
  const cwd = await sessionCwd(state, event.sessionID);
  const session = await rootSession(state, event.sessionID);
  const payload = { event: "pre", tool: event.tool, args: event.input ?? {}, session, cwd, codemode: !!event.codemode };
  const result = await runGuard(payload).catch(failedPre);
  const { decision, reason } = verdict(result);
  const asks = decision === "ask" || decision === "force_ask";
  if (decision === "deny" || (asks && event.codemode)) throw new Error(reason);
  const action = ACTION[event.tool] ?? event.tool;
  if (decision === "allow") state.pending.set(event.id, { action, effect: "allow", reason });
  else if (asks) state.pending.set(event.id, { action, effect: "ask", reason });
}

function evaluatePermission(state, event) {
  if (event.source?.type !== "tool" || event.effect === "deny") return;
  const entry = state.pending.get(event.source.id);
  if (!entry || (entry.effect === "allow" && event.action !== entry.action)) return;
  event.effect = entry.effect;
  if (entry.effect !== "allow" && entry.reason) event.message = entry.reason;
}

async function post(state, event) {
  state.pending.delete(event.id);
  const error = event.status !== "completed";
  if (!SHELLS.has(event.tool) && (error || !EDITS.has(event.tool))) return;
  const session = await rootSession(state, event.sessionID);
  const cwd = await sessionCwd(state, event.sessionID);
  const payload = { event: "post", tool: event.tool, args: event.input ?? {}, session, cwd, error };
  const result = await runGuard(payload).catch(failedPre);
  if (!result || (result.decision && result.decision !== "pass")) state.unrecorded.set(session, verdict(result).reason);
}

async function addContext(state, event) {
  const first = !state.seen.has(event.sessionID);
  state.seen.add(event.sessionID);
  const cwd = await sessionCwd(state, event.sessionID);
  const payload = { event: "context", session: event.sessionID, cwd, first };
  const result = await runGuard(payload).catch(() => ({}));
  if (result?.text) event.system.push({ type: "text", text: result.text });
}

function textOf(message) {
  if (typeof message?.content === "string") return message.content;
  return (message?.content ?? [])
    .filter((part) => part.type === "text")
    .map((part) => part.text)
    .join("\n");
}

async function lastReply(ctx, sessionID) {
  const data = await ctx.session.context({ sessionID });
  const messages = Array.isArray(data) ? data : (data?.messages ?? []);
  return textOf(messages.filter((message) => message.type === "assistant").at(-1));
}

function failedStop(error, retry) {
  return retry || error.hung ? {} : { block: true, reason: `agent-guard: hook failed (${error.message}); manual review required.` };
}

function takeUnrecorded(state, sessionID, retry) {
  const reason = state.unrecorded.get(sessionID);
  if (retry || !reason) return "";
  state.unrecorded.delete(sessionID);
  const guard = GUARD.replaceAll("\\", "/");
  if (!path.isAbsolute(PYTHON)) {
    return `${reason} An edit may be unrecorded; set AGENT_GUARD_PYTHON to a trusted Python path and run \`<python> -I -S "${guard}" gate --changed --run-tests\` in each edited repo before you stop.`;
  }
  const exe = PYTHON.replaceAll("\\", "/");
  const python = exe.includes(" ") ? `"${exe}"` : exe;
  return `${reason} An edit may be unrecorded; run \`${python} -I -S "${guard}" gate --changed --run-tests\` in each edited repo before you stop.`;
}

async function stop(state, event) {
  if ((event.background ?? []).some((item) => item.kind === "subagent" && item.sessionID === event.sessionID)) return;
  if ((await rootSession(state, event.sessionID)) !== event.sessionID) return;
  const retry = state.blocked.has(event.sessionID);
  const cwd = await sessionCwd(state, event.sessionID);
  const reply = await lastReply(state.ctx, event.sessionID).catch(() => "");
  const payload = { event: "stop", session: event.sessionID, cwd, reply, retry };
  const result = await runGuard(payload).catch((error) => failedStop(error, retry));
  const reasons = [takeUnrecorded(state, event.sessionID, retry), result?.block ? result.reason : ""].filter(Boolean);
  if (!reasons.length) {
    state.blocked.delete(event.sessionID);
    return;
  }
  state.blocked.add(event.sessionID);
  await state.ctx.session.synthetic({ sessionID: event.sessionID, text: reasons.join("\n") });
}

function watchInterrupts(state, controller) {
  void (async () => {
    for await (const event of state.ctx.event.subscribe({
      types: ["session.execution.interrupted", "session.execution.failed"],
      signal: controller.signal,
    })) {
      state.blocked.delete(event?.data?.sessionID);
    }
  })().catch(() => {});
}

export const plugin = {
  id: "agent-guard",
  async setup(ctx) {
    const state = {
      ctx,
      cwd: ctx.location.directory,
      roots: new Map(),
      pending: new Map(),
      seen: new Set(),
      blocked: new Set(),
      unrecorded: new Map(),
    };
    const controller = new AbortController();
    watchInterrupts(state, controller);
    await ctx.tool.hook("execute.before", (event) => pre(state, event));
    await ctx.permission.hook("evaluate", (event) => evaluatePermission(state, event));
    await ctx.tool.hook("execute.after", (event) => post(state, event));
    await ctx.session.hook("context", (event) => addContext(state, event));
    await ctx.session.hook("experimental.idle", (event) => stop(state, event));
    return () => controller.abort();
  },
};
