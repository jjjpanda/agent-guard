import { spawnSync } from "node:child_process"
import { Plugin } from "@opencode/plugin"

const GUARD = ["python", "-I", "-S", "/path/to/agent-guard/guard.py", "opencode"]
const EFFECT = { allow: "allow", ask: "ask", force_ask: "ask", deny: "deny" }
const ACTION = { bash: "shell", write: "edit", patch: "edit", apply_patch: "edit" }

function guard(payload) {
  const run = spawnSync(GUARD[0], GUARD.slice(1), { input: JSON.stringify(payload), encoding: "utf-8" })
  try {
    return JSON.parse(run.stdout)
  } catch {
    return payload.event === "pre" ? { decision: "ask", reason: "agent-guard: hook failed; manual review required." } : {}
  }
}

async function sessionDir(ctx, sessionID) {
  if (sessionID) {
    try {
      const session = await ctx.session.get({ sessionID })
      if (session?.directory) return session.directory
    } catch {}
  }
  return ctx.location.directory
}

async function lastReply(ctx, sessionID) {
  const data = await ctx.session.context({ sessionID })
  const messages = Array.isArray(data) ? data : data?.messages || []
  const last = messages.filter((m) => m.type === "assistant").pop()
  if (typeof last?.content === "string") return last.content
  return (last?.content || []).filter((p) => p.type === "text").map((p) => p.text).join("\n")
}

export default Plugin.define({
  id: "agent-guard",
  async setup(ctx) {
    const calls = new Map()
    const seen = new Set()
    const prompted = new Set()

    await ctx.tool.hook("execute.before", async (event) => {
      const cwd = await sessionDir(ctx, event.sessionID)
      const out = guard({ event: "pre", tool: event.tool, args: event.input, session: event.sessionID, cwd })
      if (out.decision === "deny") throw new Error(out.reason)
      const action = ACTION[event.tool] ?? event.tool
      if (out.decision !== "pass") {
        calls.set(event.id, { action, effect: EFFECT[out.decision] ?? "ask", message: out.reason })
      }
    })

    await ctx.permission.hook("evaluate", (event) => {
      if (event.source?.type !== "tool") return
      const verdict = calls.get(event.source.id)
      if (!verdict || event.action !== verdict.action || event.effect === "deny") return
      event.effect = verdict.effect
      if (verdict.message) event.message = verdict.message
    })

    await ctx.tool.hook("execute.after", async (event) => {
      calls.delete(event.id)
      const error = event.status !== "completed"
      if (error && (ACTION[event.tool] ?? event.tool) !== "shell") return
      const cwd = await sessionDir(ctx, event.sessionID)
      guard({ event: "post", tool: event.tool, args: event.input, session: event.sessionID, cwd, error })
    })

    await ctx.session.hook("context", async (event) => {
      const first = !seen.has(event.sessionID)
      seen.add(event.sessionID)
      const cwd = await sessionDir(ctx, event.sessionID)
      const { text } = guard({ event: "context", session: event.sessionID, cwd, first })
      if (text) event.system.push({ type: "text", text })
    })

    await ctx.session.hook("experimental.idle", async (event) => {
      const id = event.sessionID
      const retry = prompted.delete(id)
      const cwd = await sessionDir(ctx, id)
      const reply = await lastReply(ctx, id)
      const out = guard({ event: "stop", session: id, cwd, retry, reply })
      if (!out.block) return
      prompted.add(id)
      await ctx.session.synthetic({ sessionID: id, text: out.reason })
    })
  },
})
