import { api } from "./api.js";
import { el, icon, segmented } from "./components.js";
import { orb } from "./motion.js";
import { button, card, pill } from "./tasks.js";

const STOPPED = { needs_you: "has a question", failed: "did not finish", review: "changes to review" };
const MODES = [["off", "Off"], ["ask", "Ask first"], ["auto", "Act alone"]];
const ABOUT = { off: "Arc only answers when you write to it.",
  ask: "Arc looks for stopped threads and proposes the next step. You approve each one, and Arc learns from it.",
  auto: "Arc sends routine steps itself. Merges, deploys, deletions, spending, access and product choices still come to you." };
const EVERY = [[10, "10 min"], [30, "30 min"], [60, "1 h"], [180, "3 h"]];
const SHOWN = 1;  // One decision at a time.

/** Arc: the permanent chat above Recents, its proposals, and how it works. The server does the looking. */
export function createArc({ row, dock, notice, getConversationId, openConversation, changed, keepPlace }) {
  let state = null, pending = false, shown = null;
  const cards = new Map();  // Kept between drawings, so a sync never takes away what someone is typing.
  const count = el("span", { class: "tab-count", hidden: true });
  const doing = el("small", {});
  row.append(orb(el), el("span", {}, "Arc"), doing, count);

  const is = id => Boolean(id) && state?.conversation_id === id;
  const opened = () => state?.steps?.filter(item => item.status === "open") ?? [];

  async function sync() {
    let next;
    try { next = await api.arc(); }
    catch (error) { if (error.status === 404) row.hidden = true; throw error; }  // Arc is switched off on the server.
    if (next !== shown) { shown = next; take(next); }
  }
  function take(next) {
    const known = state?.conversation_id;
    state = next;
    draw();
    changed(known !== state.conversation_id);
  }
  function draw() {
    const waiting = state.waiting ?? 0, here = is(getConversationId());
    row.hidden = false;
    row.classList.toggle("is-on", here);
    row.classList.toggle("is-looking", Boolean(state.working));
    row.setAttribute("aria-pressed", String(here));
    row.title = "One chat that looks after all your stopped threads";
    doing.textContent = state.working ? "Working…" : state.conversation_id && state.mode === "auto" ? "Acts alone" : state.conversation_id && state.mode === "off" ? "Off" : "";
    count.hidden = !waiting; count.textContent = String(waiting); count.title = waiting === 1 ? "1 thread waits for your decision" : `${waiting} threads wait for your decision`;
    drawDock();
  }

  async function act(action, failure) {
    if (pending) return;
    pending = true; draw();
    try {
      const next = await action();
      if (next.said) notice(next.said, "info");
      take(next);
    } catch (error) { notice(`${failure}: ${error.message}`); }
    pending = false; shown = null;
    await sync().catch(() => {});
    draw();
  }

  async function open() {
    try { if (!state?.conversation_id) take(await api.openArc()); }
    catch (error) { notice(`Could not open Arc: ${error.message}`); return; }
    await openConversation(state.conversation_id);
    draw();
  }
  row.addEventListener("click", () => void open());

  function stepCard(item) {
    const key = `${item.id}:${item.revision}`;  // A changed proposal gets a new card, so nobody sends one they did not see.
    if (cards.has(key)) return cards.get(key);
    const draft = item.message ? el("textarea", { rows: "2", maxlength: "4000", "aria-label": `Message to ${item.title}` }) : null;
    const rule = el("input", { maxlength: "400", placeholder: "For example: always run the tests first", "aria-label": "A rule for Arc from now on" });
    const ruleRow = el("label", { class: "arc-rule", hidden: true }, el("span", { class: "ws-label" }, "From now on"), rule);
    const teach = el("button", { class: "text-action", type: "button", "aria-expanded": "false", onclick: () => {
      ruleRow.hidden = !ruleRow.hidden; teach.setAttribute("aria-expanded", String(!ruleRow.hidden));
      if (!ruleRow.hidden) rule.focus();
    } }, "Teach Arc");
    const extra = () => rule.value.trim() ? { rule: rule.value.trim() } : {};
    const decide = action => act(() => api.decideArc(item.id, action, { ...(action === "send" ? { revision: item.revision } : {}),
      ...(action === "send" && draft.value.trim() !== item.message ? { message: draft.value.trim() } : {}), ...extra() }), action === "send" ? "Could not send it" : "Could not close it");
    const send = draft && el("button", { class: "small-primary arc-send", type: "button", onclick: () => void decide("send") }, icon("send", 12), "Send");
    const node = el("article", { class: `arc-step${item.held ? " is-yours" : ""}`, "aria-label": `Next step for ${item.title}` },
      el("header", {}, el("strong", { title: item.title }, item.title), pill(STOPPED[item.stopped] ?? item.stopped, item.stopped === "failed" ? "failed" : "needs_you")),
      item.question ? el("p", { class: "arc-question" }, item.question) : null,
      el("p", { class: "ws-note" }, item.reason),
      item.held ? el("p", { class: "arc-held" }, `${item.held}.`) : null,
      draft, ruleRow,
      el("div", { class: "arc-actions" }, teach, el("span", { class: "arc-gap" }),
        el("button", { class: "text-action", type: "button", onclick: () => void openConversation(item.conversation_id) }, "Open thread"),
        el("button", { class: "text-action", type: "button", onclick: () => void decide("skip") }, draft ? "Skip" : "Done"), send));
    if (draft) {
      draft.value = item.message;
      const size = () => { draft.style.height = "auto"; draft.style.height = `${Math.min(draft.scrollHeight + 2, 150)}px`; send.lastChild.textContent = draft.value.trim() === item.message ? "Send" : "Send my version"; };
      draft.addEventListener("input", size);
      requestAnimationFrame(size);
    }
    cards.set(key, node);
    return node;
  }

  function drawDock() {
    const steps = is(getConversationId()) ? opened().reverse() : [];
    const nodes = steps.slice(0, SHOWN).map(stepCard);
    if (steps.length > SHOWN) nodes.push(el("p", { class: "ws-note arc-more" }, `${steps.length - SHOWN} more after this one.`));
    const focused = dock.contains(document.activeElement) ? document.activeElement : null;
    const sized = [...nodes].some((node, index) => node !== dock.children[index]) || nodes.length !== dock.children.length;
    if (sized || dock.hidden !== !steps.length) keepPlace(() => { dock.hidden = !steps.length; dock.replaceChildren(...nodes); });
    if (focused?.isConnected && document.activeElement !== focused) focused.focus({ preventScroll: true });
    for (const node of dock.querySelectorAll("button, textarea")) node.disabled = pending;
    const live = new Set(opened().map(item => `${item.id}:${item.revision}`));
    for (const id of cards.keys()) if (!live.has(id)) cards.delete(id);
  }

  function logLine(item) {
    const what = { sent: item.decided_by === "arc" ? "Arc sent" : item.sent === item.message ? "You approved" : "You changed", skipped: "You skipped",
      seen: "You looked", left: "Arc left it", passed: "It went on by itself" }[item.status];
    const at = new Date(item.decided_at ?? item.created_at);
    return el("li", {}, el("button", { class: "arc-log-title", type: "button", onclick: () => void openConversation(item.conversation_id) }, item.title),
      el("time", { datetime: at.toISOString() }, at.toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })),
      el("p", {}, el("b", {}, what), item.sent ? `: ${item.sent}` : item.status === "passed" ? "" : `: ${item.reason}`));
  }

  /** The Arc card under Workspace > Tasks, while its chat is open. */
  function render(container) {
    if (!is(getConversationId())) return;
    const section = card("Arc", {});
    section.classList.add("arc-card");
    const mode = segmented("How Arc works", MODES, state.mode, { disabled: pending });
    mode.addEventListener("change", () => void act(() => api.setArc({ mode: mode.value }), "Could not change how Arc works"));
    section.append(mode, el("p", { class: "ws-note" }, ABOUT[state.mode]));
    if (state.mode !== "off") {
      const every = segmented("How often Arc looks", EVERY.some(([value]) => value === state.minutes) ? EVERY : [...EVERY, [state.minutes, `${state.minutes} min`]], state.minutes, { disabled: pending });
      every.addEventListener("change", () => void act(() => api.setArc({ minutes: every.value }), "Could not change how often Arc looks"));
      section.append(el("div", { class: "ws-field" }, el("span", { class: "ws-label" }, "Looks for stopped threads every"), every));
    }
    if (state.note) section.append(el("p", { class: "goal-question" }, `${state.note}.`.replace(/([.!?])\.$/, "$1")));
    section.append(el("div", { class: "skill-actions" }, button(state.checking ? "Looking…" : "Look now", () => void act(() => api.checkArc(), "Could not look"), pending || state.working)));
    container.append(section);

    const rules = card("What Arc learned", { count: state.rules.length });
    if (!state.rules.length) rules.append(el("p", { class: "ws-note" }, "Nothing yet. Tell Arc how to handle something from now on, or use Teach Arc on a proposal."));
    else rules.append(el("ul", { class: "arc-rules" }, state.rules.map(item => el("li", {}, el("span", {}, item.text, item.scope === "project" ? el("small", {}, " · one project") : null),
      el("button", { class: "text-action", type: "button", disabled: pending, "aria-label": `Forget: ${item.text}`, onclick: () => void act(async () => { await api.forgetMemory(item.id); return api.arc(); }, "Could not forget it") }, "Forget")))));
    container.append(rules);

    const done = state.steps.filter(item => item.status !== "open");
    if (done.length) container.append(el("details", { class: "ws-card arc-log" }, el("summary", {}, "What Arc did"), el("ul", {}, done.slice(0, 20).map(logLine))));
  }

  function empty(onPrompt) {
    const prompts = ["What has stopped, and what needs me?", "From now on, always run the tests before you report", "Start a thread that tidies up the docs"];
    return el("section", { class: "empty-state arc-empty", "aria-labelledby": "arc-title" }, orb(el, "large"),
      el("h1", { id: "arc-title" }, "I look after your threads."),
      el("p", { class: "empty-copy" }, "When one stops, I read it and bring you the next step here. You decide, and I learn how you like it done."),
      el("div", { class: "prompt-list", "aria-label": "Suggested ways to start" }, prompts.map(prompt => el("button", { class: "prompt-card", type: "button", onclick: () => onPrompt(prompt) },
        el("span", { class: "prompt-icon" }, icon("spark", 16)), el("span", {}, prompt), icon("arrow", 15)))));
  }

  return { sync, open, is, draw: () => { if (state) draw(); }, render, empty };
}
