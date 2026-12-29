import { api } from "./api.js";
import { el, icon, segmented } from "./components.js";
import { markdown } from "./markdown.js";
import { button, card, pill } from "./tasks.js";

const WORDS = { queued: "waiting", working: "working", needs_you: "needs you", review: "to review", done: "done",
  failed: "not finished", stopped: "stopped", accepted: "changes accepted", discarded: "changes discarded" };
// What waits for the owner comes first, then what runs, then what is over.
const ORDER = ["needs_you", "review", "failed", "working", "queued", "done", "accepted", "discarded", "stopped"];
const ON_OWNER = ["needs_you", "review"];
const OPEN = ["queued", "working", "needs_you"];

/** Lead chats and their threads. The server runs the threads; this shows them and passes on what the owner decides. */
export function createLeadPanel({ changed, notice, getConversationId, openConversation, isRunning }) {
  let board = null, shown = null, pending = false;
  let threads = new Map();  // By conversation, each with the lead chat it belongs to.
  const announced = new Set();
  // Forms are kept between drawings, so a sync never takes away what someone is typing.
  const starters = new Map(), answers = new Map();

  const leadOf = id => board?.leads.find(lead => lead.conversation_id === id && (lead.enabled || lead.threads.length));
  const thread = id => threads.get(id) ?? null;
  const leading = id => Boolean(leadOf(id)?.enabled);
  /** The program that leads this chat, or null when Horizon does. */
  const program = id => leading(id) && leadOf(id).leader !== "horizon" ? leadOf(id).leader_label : null;
  const waiting = lead => lead.threads.filter(item => ON_OWNER.includes(item.status)).length;
  const news = item => `${item.id}:${item.status}:${item.updated_at}`;

  async function sync() {
    const next = await api.leads();
    if (next === shown) return;
    const first = board === null;
    board = shown = next;
    threads = new Map(board.leads.flatMap(lead => lead.threads.map(item => [item.conversation_id, { ...item, lead_id: lead.conversation_id }])));
    changed();
    for (const item of threads.values()) {
      if (!ON_OWNER.includes(item.status) || announced.has(news(item))) continue;
      announced.add(news(item));
      if (first || [item.conversation_id, item.lead_id].includes(getConversationId())) continue;
      notice(item.status === "review" ? `The thread "${item.title}" is ready: its changes wait for your review.` : `The thread "${item.title}" needs you: ${item.question ?? ""}`);
    }
  }

  async function act(action, failure) {
    if (pending) return false;
    pending = true; changed();
    let ok = true;
    try { await action(); } catch (error) { ok = false; notice(`${failure}: ${error.message}`); }
    pending = false; shown = null;
    await sync().catch(() => changed());
    return ok;
  }

  function answerForm(item) {
    const key = `${item.id}:${item.question}`;
    if (!answers.has(key)) {
      const input = el("input", { maxlength: "4000", placeholder: "Your answer…", "aria-label": `Answer thread ${item.number}` });
      const form = el("form", { class: "commitment-form" }, input, el("button", { class: "small-primary", type: "submit" }, "Answer"));
      form.addEventListener("submit", async event => {
        event.preventDefault();
        const text = input.value.trim();
        if (text && await act(() => api.changeThread(item.id, "message", { text, question: item.question ?? null }), "Could not answer the thread")) answers.delete(key);
      });
      answers.set(key, form);
    }
    return answers.get(key);
  }

  const workerLine = item => el("p", { class: "lead-thread-worker" }, [item.worker_label, item.repository, item.subagents ? "with subagents" : null].filter(Boolean).join(" · "));
  const stopButton = item => button("Stop", () => act(() => api.changeThread(item.id, "stop"), "Could not stop the thread"), pending);

  function reportNode(report) {
    if (report.length <= 260) return el("div", { class: "ws-note lead-thread-report is-rich" }, markdown(report));
    return el("details", { class: "ws-note lead-thread-long" }, el("summary", {}, el("span", {}, `${report.split(/\n\s*\n/)[0].slice(0, 200).replace(/\s+\S*$/, "").replace(/\*\*|`/g, "")}…`)),
      el("div", { class: "lead-thread-report is-rich" }, markdown(report)));
  }

  function renderThread(item) {
    const row = el("article", { class: `lead-thread is-${item.status}` },
      el("header", {}, el("strong", { title: item.title }, `${item.number}. ${item.title}`), pill(WORDS[item.status] ?? item.status, item.status)),
      workerLine(item));
    if (item.status === "needs_you") row.append(el("p", { class: "goal-question" }, item.question ?? "It asks you something."), answerForm(item));
    else if (item.activity) row.append(el("p", { class: "ws-note lead-thread-activity" }, item.activity));
    else if (item.note && item.status === "queued") row.append(el("p", { class: "ws-note" }, item.note));
    else if (item.report && !OPEN.includes(item.status)) row.append(reportNode(item.report));
    const actions = el("div", { class: "skill-actions" });
    if (OPEN.includes(item.status)) actions.append(stopButton(item));
    actions.append(button(item.status === "review" ? "Review changes" : "Open", () => openConversation(item.conversation_id)));
    row.append(actions);
    return row;
  }

  function usage(worker) {
    const parts = [`${worker.runs_today} of ${board.limits.runs_per_day} runs today`];
    const used = worker.usage?.utilization;  // A share or a percentage, depending on the program's version.
    if (Number.isFinite(used)) parts.push(`${Math.round(used > 1 ? used : used * 100)}% of its usage window used`);
    if (worker.held_until) parts.push(`waits until ${new Date(worker.held_until * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`);
    return `${worker.label}: ${parts.join(", ")}`;
  }

  function starter(leadId) {
    const options = JSON.stringify([board.workers.map(worker => worker.available), board.repositories]);
    const kept = starters.get(leadId);
    if (kept?.options === options) return kept.node;
    const task = el("textarea", { rows: "3", maxlength: "20000", placeholder: "What should it do?", "aria-label": "The new thread's task" });
    const worker = segmented("Who does the work", board.workers.filter(item => item.available).map(item => [item.id, item.label]), "horizon");
    const where = board.repositories.length
      ? segmented("Where it works", [["", "No repository"], ...board.repositories.map(name => [name, name])], "") : null;
    const helpers = el("input", { type: "checkbox" });
    const form = el("form", {}, task,
      el("div", { class: "ws-field" }, el("span", { class: "ws-label" }, "Who does the work"), worker),
      where && el("div", { class: "ws-field" }, el("span", { class: "ws-label" }, "Where it works"), where),
      el("label", { class: "lead-helpers" }, helpers, " May use subagents"),
      el("button", { class: "small-primary", type: "submit" }, "Start thread"));
    form.addEventListener("submit", async event => {
      event.preventDefault();
      const text = task.value.trim();
      if (!text) { task.focus(); return; }
      const payload = { task: text, worker: worker.value, subagents: helpers.checked, ...(where?.value ? { repository: where.value } : {}) };
      if (await act(() => api.startThread(leadId, payload), "Could not start the thread")) task.value = "";
    });
    const node = el("details", { class: "lead-starter" }, el("summary", {}, "Start a thread yourself"), form);
    if (kept) { node.open = kept.node.open; task.value = kept.node.querySelector("textarea").value; }
    starters.set(leadId, { options, node });
    return node;
  }

  function leaderChoice(lead) {
    const options = board.workers.filter(item => item.available || item.id === lead.leader).map(item => [item.id, item.label]);
    if (options.length < 2) return null;
    const choice = segmented("Who leads this chat", options, lead.leader, { disabled: pending || isRunning() });
    choice.addEventListener("change", () => void act(() => api.setLead(lead.conversation_id, true, choice.value), "Could not change who leads"));
    return el("div", { class: "ws-field" }, el("span", { class: "ws-label" }, "Who leads this chat"), choice,
      lead.leader === "horizon" ? null : el("p", { class: "ws-note" }, `${lead.leader_label} answers here. The model in the menu above is for Horizon threads.`));
  }

  function render(container) {
    const own = thread(getConversationId());
    if (own) { container.append(renderOwn(own)); return; }
    const lead = leadOf(getConversationId());
    if (!lead) return;
    const waits = waiting(lead);
    const section = card("Threads", { count: lead.threads.length });
    section.classList.add("lead-card");
    const choice = lead.enabled ? leaderChoice(lead) : null;
    if (choice) section.append(choice);
    if (waits) section.append(el("p", { class: "goal-question" }, waits === 1 ? "1 thread waits for you." : `${waits} threads wait for you.`));
    if (!lead.threads.length) section.append(el("p", { class: "ws-note" }, "This chat only coordinates. Say what you want done, and it starts threads that do the work and report back here."));
    const sorted = [...lead.threads].sort((a, b) => ORDER.indexOf(a.status) - ORDER.indexOf(b.status) || b.number - a.number);
    for (const item of sorted) section.append(renderThread(item));
    if (lead.enabled) section.append(starter(lead.conversation_id));
    const outside = board.workers.filter(worker => worker.available && worker.id !== "horizon");
    if (outside.length) section.append(el("p", { class: "ws-note" }, outside.map(usage).join(". ") + "."));
    container.append(section);
  }

  function renderOwn(item) {
    const section = card(`Thread ${item.number}`);
    section.querySelector("header").append(pill(WORDS[item.status] ?? item.status, item.status));
    section.append(workerLine(item));
    if (item.note && item.status === "queued") section.append(el("p", { class: "ws-note" }, item.note));
    if (item.status === "review") section.append(el("p", { class: "goal-question" }, "Its changes are in a separate copy. Look at them below, then accept or discard them."));
    if (OPEN.includes(item.status)) section.append(el("div", { class: "skill-actions" }, stopButton(item)));
    return section;
  }

  /** The threads to list under a lead chat in the sidebar: all of them while it, or one of them, is open. */
  function expanded(id, currentId) {
    const lead = leadOf(id);
    if (!lead || !(id === currentId || lead.threads.some(item => item.conversation_id === currentId))) return [];
    return lead.threads;
  }

  function decorate(node, id, item) {
    if (item) {
      node.classList.add("is-thread");
      node.firstElementChild.replaceWith(el("span", { class: `lead-dot is-${item.status}`, title: WORDS[item.status] ?? item.status }));
      return;
    }
    const lead = leadOf(id);
    if (!lead) return;
    node.firstElementChild.replaceWith(icon("lead", 16));
    if (waiting(lead)) node.append(el("span", { class: "tab-count", title: "Threads that wait for you" }, String(waiting(lead))));
  }

  /** What `decorate` shows for a chat, to tell whether its row has to be drawn again. */
  const mark = (id, item) => item ? item.status : leadOf(id) ? waiting(leadOf(id)) : null;

  const key = () => JSON.stringify(board?.leads.map(lead => [lead.conversation_id, lead.enabled, lead.leader, lead.threads.map(item => [item.conversation_id, item.status])]) ?? null);
  return { sync, render, thread, leading, program, leads: id => Boolean(leadOf(id)), expanded, decorate, mark, key, ready: () => board !== null };
}
