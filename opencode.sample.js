import { spawnSync } from "node:child_process"

const GUARD = ["python", "-I", "-S", "/path/to/agent-guard/guard.py", "opencode"]
const PERMISSION = { allow: "allow", ask: "ask", force_ask: "ask", deny: "deny" }

function guard(payload) {
  const run = spawnSync(GUARD[0], GUARD.slice(1), { input: JSON.stringify(payload), encoding: "utf-8" })
  try {
    return JSON.parse(run.stdout)
  } catch {
    return payload.event === "pre" ? { decision: "ask", reason: "agent-guard: hook failed; manual review required." } : {}
  }
}

async function lastReply(client, id) {
  const { data } = await client.session.messages({ path: { id } })
  const last = (data || []).filter((m) => m.info.role === "assistant").pop()
  return (last?.parts || []).filter((p) => p.type === "text").map((p) => p.text).join("\n")
}

export const AgentGuard = async ({ client, directory }) => {
  const calls = new Map()
  const seen = new Set()
  const prompted = new Set()
  return {
    "tool.execute.before": async (input, output) => {
      const out = guard({ event: "pre", tool: input.tool, args: output.args, session: input.sessionID, cwd: directory })
      if (out.decision === "deny") throw new Error(out.reason)
      calls.set(input.callID, out.decision === "pass" ? undefined : PERMISSION[out.decision] ?? "ask")
    },
    "permission.ask": async (input, output) => {
      const status = calls.get(input.callID)
      if (status) output.status = status
    },
    "tool.execute.after": async (input) => {
      calls.delete(input.callID)
      guard({ event: "post", tool: input.tool, args: input.args, session: input.sessionID, cwd: directory })
    },
    "experimental.chat.system.transform": async (input, output) => {
      const first = !seen.has(input.sessionID)
      seen.add(input.sessionID)
      const { text } = guard({ event: "context", session: input.sessionID, cwd: directory, first })
      if (text) output.system.push(text)
    },
    event: async ({ event }) => {
      if (event.type !== "session.idle") return
      const id = event.properties.sessionID
      const retry = prompted.delete(id)
      const reply = await lastReply(client, id)
      const out = guard({ event: "stop", session: id, cwd: directory, retry, reply })
      if (!out.block) return
      prompted.add(id)
      await client.session.prompt({ path: { id }, body: { parts: [{ type: "text", text: out.reason }] } })
    },
  }
}
