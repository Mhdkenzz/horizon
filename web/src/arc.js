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
const GOAL_FROM = { arc: "Arc put this together from what you wrote. Change it if it is not quite right.",
  file: "The goal file was changed outside Arc. Until you confirm it, Arc keeps to the goal you confirmed before.",
  missing: "The goal file is gone, or can't be read as the goal any more. Save it again, or drop this goal." };
const SHOWN = 1;  // One decision at a time.

/** Arc: the permanent chat above Recents, its proposals, and how it works. The server does the looking. */
export function createArc({ row, dock, notice, getConversationId, openConversation, changed, keepPlace }) {
  let state = null, pending = false, shown = null;
  let editing = null;  // The end goal while its owner rewrites it in the workspace panel.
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
    count.hidden = !waiting; count.textContent = String(waiting); count.title = waiting === 1 ? "1 thing waits for your decision" : `${waiting} things wait for your decision`;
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
    const draft = item.message ? el("textarea", { rows: "2", maxlength: "3900", "aria-label": `Message to ${item.title}` }) : null;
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

  const goalKey = asks => asks && `goal:${asks.from}:${asks.text}`;
  function goalCard(asks) {
    const key = goalKey(asks);
    if (cards.has(key)) return cards.get(key);
    const draft = el("textarea", { rows: "3", maxlength: "4000", "aria-label": "The end goal" });
    draft.value = asks.text;
    const size = () => { draft.style.height = "auto"; draft.style.height = `${Math.min(draft.scrollHeight + 2, 180)}px`; };
    draft.addEventListener("input", size);
    requestAnimationFrame(size);
    const answer = text => act(() => api.setArcGoal(text, asks), "Could not save the end goal");
    const node = el("article", { class: "arc-step arc-goal-ask", "aria-label": "Is this the end goal?" },
      el("header", {}, el("strong", {}, "Is this the end goal?")),
      el("p", { class: "ws-note" }, GOAL_FROM[asks.from]), draft,
      el("div", { class: "arc-actions" }, el("span", { class: "arc-gap" }),
        el("button", { class: "text-action", type: "button", onclick: () => void answer("") }, asks.from === "missing" ? "Drop this goal" : "No"),
        el("button", { class: "small-primary arc-send", type: "button", onclick: () => { if (draft.value.trim()) void answer(draft.value.trim()); else draft.focus(); } }, icon("check", 12), "Yes, save it")));
    cards.set(key, node);
    return node;
  }

  function drawDock() {
    const here = is(getConversationId()), asks = here ? state.goal?.asks : null;
    const steps = here ? [...(asks ? [asks] : []), ...opened().reverse()] : [];
    const nodes = steps.slice(0, SHOWN).map(item => item === asks ? goalCard(item) : stepCard(item));
    if (steps.length > SHOWN) nodes.push(el("p", { class: "ws-note arc-more" }, `${steps.length - SHOWN} more after this one.`));
    const focused = dock.contains(document.activeElement) ? document.activeElement : null;
    const sized = [...nodes].some((node, index) => node !== dock.children[index]) || nodes.length !== dock.children.length;
    if (sized || dock.hidden !== !steps.length) keepPlace(() => { dock.hidden = !steps.length; dock.replaceChildren(...nodes); });
    if (focused?.isConnected && document.activeElement !== focused) focused.focus({ preventScroll: true });
    for (const node of dock.querySelectorAll("button, textarea")) node.disabled = pending;
    const live = new Set([goalKey(state.goal?.asks), ...opened().map(item => `${item.id}:${item.revision}`)]);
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

  /** The end goal, as its file has it. What is being typed survives every redraw. */
  function goalSection() {
    const goal = state.goal, section = card("End goal", {});
    if (editing) { section.append(editing); return section; }
    const edit = () => {
      const draft = el("textarea", { rows: "5", maxlength: "4000", placeholder: "What is all of this work for, and when is it done?", "aria-label": "The end goal" });
      draft.value = goal.text ?? "";
      const close = () => { editing = null; changed(false); };
      editing = el("form", { class: "arc-goal-form" }, draft, el("div", { class: "skill-actions" },
        el("button", { class: "text-action", type: "button", onclick: close }, "Cancel"), el("button", { class: "small-primary", type: "submit" }, "Save")));
      editing.addEventListener("submit", event => {
        event.preventDefault();
        const text = draft.value.trim();
        if (text) void act(async () => { const next = await api.setArcGoal(text); editing = null; return next; }, "Could not save the end goal"); else draft.focus();
      });
      changed(false);
      draft.focus();
    };
    section.append(el("p", { class: goal.text ? "arc-goal" : "ws-note" }, goal.text ?? "None yet. Tell Arc what all of this is for, or write it here."),
      el("div", { class: "skill-actions" }, goal.text ? el("small", { class: "ws-note arc-goal-file" }, goal.file) : null, button(goal.text ? "Edit" : "Write it", edit, pending)));
    return section;
  }

  /** The Arc card under Workspace > Tasks, while its chat is open. */
  function render(container) {
    if (!is(getConversationId())) return;
    container.append(goalSection());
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
    const prompts = ["The end goal is that ", "What has stopped, and what needs me?", "From now on, always run the tests before you report"];
    return el("section", { class: "empty-state arc-empty", "aria-labelledby": "arc-title" }, orb(el, "large"),
      el("h1", { id: "arc-title" }, "I look after your threads."),
      el("p", { class: "empty-copy" }, "When one stops, I read it and bring you the next step here. You decide, and I learn how you like it done."),
      el("div", { class: "prompt-list", "aria-label": "Suggested ways to start" }, prompts.map(prompt => el("button", { class: "prompt-card", type: "button", onclick: () => onPrompt(prompt) },
        el("span", { class: "prompt-icon" }, icon("spark", 16)), el("span", {}, prompt), icon("arrow", 15)))));
  }

  return { sync, open, is, draw: () => { if (state) draw(); }, render, empty };
}
