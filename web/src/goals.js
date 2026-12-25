import { api } from "./api.js";
import { el } from "./components.js";
import { button, card } from "./tasks.js";

const ENDED = ["done", "stopped"];
const MARKS = { done: "✓", running: "▸", pending: "○", unfinished: "–" };
const NEEDS = { start: "Start", steps: "Keep going", access: "Go on without it", answer: "Use your judgment" };

/** The goals Horizon is working on. The server does the work; this shows it and passes on the owner's decisions. */
export function createGoalPanel({ changed, notice, getConversationId, openConversation }) {
  let goals = [], shown = "", pending = false;
  const announced = new Set();
  const drafts = new Map();
  let root = null;

  const question = goal => `${goal.id}:${goal.question}`;

  async function sync() {
    const next = await api.goals();
    const key = JSON.stringify(next);
    if (key === shown) return;
    const asking = next.filter(goal => goal.status === "waiting" && !announced.has(question(goal)));
    // Drawing the panel again would drop the cursor of someone who is typing in it.
    if (!root?.contains(document.activeElement) || !document.activeElement.matches("input")) {
      goals = next; shown = key; changed();
    }
    for (const goal of asking) {
      announced.add(question(goal));
      notice(`Your goal "${goal.text.split("\n")[0].slice(0, 80)}" needs you: ${goal.question} Answer it in the Tasks panel.`);
    }
  }

  async function act(goal, action, payload = {}) {
    // The answer is for the question on the screen, so the server can refuse it when another one came meanwhile.
    if (["answer", "resume"].includes(action) && goal.revision !== undefined) payload = { ...payload, revision: goal.revision };
    if (pending) return;
    pending = true; changed();
    try {
      await api.changeGoal(goal.id, action, payload);
      drafts.delete(question(goal));
    } catch (error) { notice(`Could not update the goal: ${error.message}`); }
    pending = false; shown = "";
    document.activeElement?.blur?.();
    await sync().catch(() => changed());
  }

  function renderGoal(goal) {
    const section = card("Goal", { status: goal.status });
    section.classList.add("goal-card");
    section.append(el("p", { class: "goal-text" }, goal.text));
    if (goal.steps.length) {
      const list = el("ol", { class: "goal-steps" });
      for (const step of goal.steps) {
        list.append(el("li", { class: `goal-step is-${step.status}`, title: step.learned || step.status },
          el("span", { "aria-hidden": "true" }, MARKS[step.status] ?? "✕"),
          el("span", {}, step.kind === "check" ? "Check that the goal is met" : step.text === goal.text ? "Do all of it in one go" : step.text)));
      }
      section.append(list);
    }
    const ended = ENDED.includes(goal.status);
    if (goal.question && !ended) section.append(el("p", { class: "goal-question" }, goal.question));
    if (goal.note && !ended) section.append(el("p", { class: "ws-note" }, goal.note));
    if (goal.result && ended) section.append(el("p", { class: "ws-note" }, goal.result));
    if (goal.status === "waiting" && ["answer", "access"].includes(goal.waiting_for)) {
      const form = el("form", { class: "commitment-form" });
      const input = el("input", { value: drafts.get(question(goal)) ?? "", maxlength: "4000", placeholder: "Your answer…", "aria-label": "Answer the goal's question", disabled: pending });
      input.addEventListener("input", () => drafts.set(question(goal), input.value));
      form.append(input, el("button", { class: "small-primary", type: "submit", disabled: pending }, "Answer"));
      form.addEventListener("submit", event => {
        event.preventDefault();
        if (input.value.trim()) void act(goal, "answer", { text: input.value.trim() });
      });
      section.append(form);
    }
    const actions = el("div", { class: "skill-actions" });
    if (goal.status === "waiting" && goal.waiting_for === "access" && goal.wants.length) {
      const names = goal.wants.map(name => name === "web" ? "web access" : "terminal commands").join(" and ");
      actions.append(button(`Allow ${names}`, () => act(goal, "answer", { access: goal.wants }), pending));
    }
    if (goal.status === "waiting") actions.append(button(NEEDS[goal.waiting_for] ?? "Go on", () => act(goal, "resume"), pending));
    if (goal.status === "paused") actions.append(button("Resume", () => act(goal, "resume"), pending));
    if (goal.status === "active") actions.append(button("Pause", () => act(goal, "pause"), pending));
    if (!ended) actions.append(button("Stop", () => act(goal, "stop"), pending));
    if (goal.conversation_id !== getConversationId()) actions.append(button("Open chat", () => openConversation(goal.conversation_id)));
    if (actions.childNodes.length) section.append(actions);
    return section;
  }

  function render(container) {
    root = container;
    const here = goals.filter(goal => goal.conversation_id === getConversationId());
    const open = goals.filter(goal => !ENDED.includes(goal.status));
    // The latest goal of the open chat stays visible after it ended, so its result can be read.
    for (const goal of here.length && ENDED.includes(here[0].status) ? [here[0], ...open] : open) container.append(renderGoal(goal));
  }

  const open = id => goals.some(goal => goal.conversation_id === id && !ENDED.includes(goal.status));
  return { sync, render, open };
}
