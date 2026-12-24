"use strict";

const main = document.querySelector("main");
const statusLine = document.querySelector("#status");
let previous;

function node(tag, text, className) {
    const el = document.createElement(tag);
    if (text != null) el.textContent = text;
    if (className) el.className = className;
    return el;
}

function repo(path) {
    return path.split(/[\\/]/).pop() || path;
}

function row(id, title, meta, state, fields) {
    const item = node("details");
    item.id = id;
    const summary = node("summary");
    const label = node("span", null, "item");
    label.append(node("b", title), node("small", meta));
    summary.append(label, node("em", state, state));
    const details = node("dl");
    for (const [key, value] of Object.entries(fields)) {
        if (value) details.append(node("dt", key), node("dd", value));
    }
    item.append(summary, details);
    return item;
}

function section(title, items, empty, history = []) {
    const heading = node("h2", title);
    heading.append(node("span", items.length));
    const box = node("section");
    box.append(...items);
    if (!items.length) box.append(node("div", empty, "empty"));
    if (history.length) {
        const past = node("details");
        past.id = "past-" + title.split(" ")[0];
        past.append(node("summary", "History (" + history.length + ")", "history"), ...history);
        box.append(past);
    }
    return [heading, box];
}

function goalRows(data, alerts) {
    const rows = [], history = [];
    for (const g of data.goals) {
        const target = g.state === "done" ? history : rows;
        const title = "Goal #" + g.id + " · " + g.title;
        const goal = row("goal-" + g.id, title, repo(g.repo) + " · " + g.head, g.state,
            {Goal: g.title, Repo: g.repo, "Done when": g.done_when});
        target.push(goal);
        const tasks = data.tasks.filter(t => t.goal_id === g.id);
        if (g.state === "stopped") alerts.push(link(goal.id, "Stopped · " + title));
        const work = tasks.filter(t => t.state !== "split");
        if (g.state === "active" && work.length && work.every(t => t.state === "merged")) {
            alerts.push(link(goal.id, "All tasks merged · " + title));
        }
        for (const t of tasks) {
            const path = t.task_repo || g.repo;
            const taskTitle = "Task #" + t.id + " · " + t.title;
            const task = row("task-" + t.id, taskTitle, repo(path) + " · " + (t.worker || "Unassigned"),
                t.state, {Task: t.title, Repo: path, "Done when": t.done_when, Note: t.note, Result: t.result,
                          "Updated (UTC)": t.changed_at, "Last seen (UTC)": t.last_seen, "Past workers": t.past});
            task.className = "task";
            if (t.state === "done") alerts.push(link(task.id, "Awaiting merge · " + taskTitle));
            if (t.state === "back" && g.state !== "done") alerts.push(link(task.id, "Handed back · " + taskTitle));
            target.push(task);
        }
    }
    return section("Goals and tasks", rows, "No active goals", history);
}

function reviewRows(data, alerts) {
    const rows = [], history = [];
    for (const r of data.reviews) {
        const title = "Review #" + r.id + " · " + repo(r.repo) + " / " + r.branch;
        const meta = r.author + " → " + (r.reviewer || "Unassigned") + " · " + r.commit_sha.slice(0, 8);
        const pending = r.current && !r.result;
        const state = r.result || (!r.current ? "superseded" : r.reviewer ? "in review" : "waiting");
        const item = row("review-" + r.id, title, meta, state, {
            Repo: r.repo, Branch: r.branch, Remote: r.remote, Commit: r.commit_sha, Base: r.base_sha,
            Brief: r.brief, Findings: r.findings, "Updated (UTC)": r.changed_at
        });
        if (pending && !r.reviewer) alerts.push(link(item.id, "Needs a reviewer · " + title));
        (pending ? rows : history).push(item);
    }
    return section("Reviews", rows, "No pending reviews", history);
}

function link(id, text) {
    const a = node("a");
    a.append(node("b", text));
    a.href = "#" + id;
    a.onclick = () => {
        const target = document.getElementById(id);
        target.open = true;
        requestAnimationFrame(() => target.firstChild.focus({preventScroll: true}));
    };
    return a;
}

function render(data) {
    const alerts = [];
    const reviews = reviewRows(data, alerts);
    const goals = goalRows(data, alerts);
    const attention = section("Needs your attention", alerts, "Nothing needs your attention");
    if (alerts.length) attention[0].className = "alert";

    const feedback = [], closed = [];
    for (const f of data.feedback) {
        const target = f.state === "open" ? feedback : closed;
        target.push(row("feedback-" + f.id, "#" + f.id + " · " + f.title, repo(f.repo) + " · " + f.author, f.state,
            {Title: f.title, Repo: f.repo, "How to repeat": f.reproduce, Impact: f.impact, "Filed (UTC)": f.created_at}));
    }
    const messages = data.messages.map(m => row("message-" + m.id, m.text,
        m.author + " → " + m.audience + " · " + m.created_at + " UTC", "#" + m.id, {Message: m.text}));
    const agents = data.agents.map(a => {
        const task = data.tasks.find(t => t.state === "claimed" && t.worker === a.name);
        const state = task ? "Task #" + task.id : a.idle_since ? "Idle" : a.app;
        return row("agent-" + a.name, a.name, repo(a.repo) + " · Last seen " + a.last_seen + " UTC", state,
            {App: a.app, Repo: a.repo, "Idle since (UTC)": a.idle_since, Task: task?.title});
    });

    const open = new Set(Array.from(main.querySelectorAll("details[open]"), el => el.id));
    const visible = new Set(Array.from(main.querySelectorAll("section > details[open]"), el => el.id));
    const focused = document.activeElement.closest("details")?.id;
    const alertTarget = document.activeElement.closest("a")?.hash;
    main.replaceChildren(...attention, ...goals, ...reviews,
        ...section("Feedback", feedback, "No open feedback", closed),
        ...section("Recent messages", messages, "No messages yet"), ...section("Agents", agents, "No agents yet"));
    for (const el of main.querySelectorAll("details")) {
        el.open = open.has(el.id);
        if (visible.has(el.id) && el.parentElement.matches("details")) el.parentElement.open = true;
    }
    if (focused) document.getElementById(focused)?.firstChild.focus({preventScroll: true});
    if (alertTarget) {
        const next = alerts.find(a => a.hash === alertTarget) || alerts[0] || document.getElementById(alertTarget.slice(1))?.firstChild;
        next?.focus({preventScroll: true});
    }
}

async function refresh() {
    try {
        const response = await fetch("/data");
        if (!response.ok) throw new Error();
        const text = await response.text();
        if (!window.getSelection().isCollapsed) {
            statusLine.textContent = "Paused while text is selected";
            statusLine.className = "";
            return;
        }
        if (previous !== text) render(JSON.parse(text));
        previous = text;
        statusLine.textContent = "Live · " + new Date().toLocaleTimeString();
        statusLine.className = "live";
    } catch {
        statusLine.textContent = "No data · Retrying…";
        statusLine.className = "";
    } finally {
        setTimeout(refresh, 3000);
    }
}

refresh();
