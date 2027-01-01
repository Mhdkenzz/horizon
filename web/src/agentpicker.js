import { api } from "./api.js";
import { el, icon, segmented } from "./components.js";

const ICONS = { hermes: "spark", "claude-code": "command", horizon: "home" };
const EFFORTS = { low: "Low", medium: "Medium", high: "High", xhigh: "Extra high", max: "Max" };
export const agentName = { hermes: "Hermes", "claude-code": "Claude Code", horizon: "Horizon" };
const symbol = agent => el("span", { class: `provider-symbol${agent === "hermes" ? " provider-symbol-codex" : ""}` }, icon(ICONS[agent] ?? "spark", 15));

/** One panel for agent, model, effort and who stands in. The top bar, new threads and thread cards all open it. */
export function createAgentPicker({ getProviders, notice }) {
  let agents = [], remembered = {}, first = null, open = null, modelsOf = "";
  const title = el("h2", { id: "agent-picker-title" });
  const agentList = el("div", { class: "model-picker-providers", role: "group", "aria-label": "Agents" });
  const search = el("input", { type: "search", class: "model-picker-search", placeholder: "Find a model…", "aria-label": "Find a model", autocomplete: "off" });
  const modelList = el("div", { class: "model-picker-models", role: "group", "aria-label": "Models" });
  const more = el("div", { class: "agent-picker-more" });
  const panel = el("section", { id: "agent-picker", class: "model-picker-panel agent-picker", popover: "auto", role: "dialog", "aria-labelledby": title.id },
    el("header", { class: "model-picker-heading" }, title),
    el("div", { class: "model-picker-columns" }, agentList, el("div", { class: "model-picker-results" }, search, modelList)), more);
  document.body.append(panel);

  const offer = id => agents.find(item => item.id === id);
  const labelOf = choice => choice.agent === "horizon"
    ? own().find(item => item.id === choice.model)?.label ?? choice.model?.replace(/^[^:]*:/, "") ?? "The chat's model"
    : offer(choice.agent)?.models.find(item => item.id === choice.model)?.label ?? choice.model_label ?? choice.model ?? "";
  const own = () => getProviders().filter(item => item.configured).flatMap(provider => provider.models.map(id => ({
    id: `${provider.id}:${id}`, label: provider.modelDetails[id]?.label || (id === "default" ? "Codex default" : id), from: provider.label })));

  async function load() {
    ({ agents, remembered, start: first } = await api.workers());
  }
  /** What a new thread in this project starts with. */
  const startFor = repository => remembered[`thread:${repository || ""}`] ?? first ?? { agent: "horizon", model: null, effort: null, fallback: "auto" };

  function pick(changes) {
    const { agent, model, effort, fallback } = { ...open.choice, ...changes };
    open.choice = { agent, model, effort, fallback: fallback === agent ? "auto" : fallback };
    draw();
    open.picked({ ...open.choice });
  }

  function drawAgents() {
    agentList.replaceChildren(...agents.map(item => el("button", {
      class: "model-picker-provider", type: "button", "aria-pressed": String(item.id === open.choice.agent), disabled: !item.available,
      onclick: () => { if (item.id !== open.choice.agent) { search.value = ""; pick({ ...item.start, fallback: open.choice.fallback }); } },
    }, symbol(item.id), el("span", { class: "model-picker-row-copy" }, el("strong", {}, item.label),
      el("small", {}, item.available ? { hermes: "Your Hermes sign-in", "claude-code": "Your Claude plan", horizon: "Horizon's own models" }[item.id] : "Not installed")))));
  }

  function drawModels() {
    const query = search.value.trim().toLowerCase(), { agent, model } = open.choice;
    const all = agent === "horizon" ? own() : offer(agent)?.models ?? [];
    const found = all.filter(item => `${item.id} ${item.label}`.toLowerCase().includes(query));
    search.hidden = all.length < 8;
    const top = modelsOf === agent ? modelList.scrollTop : 0;
    modelsOf = agent;
    modelList.replaceChildren(...(found.length ? found.map(item => {
      const selected = item.id === model;
      return el("button", { class: "model-picker-model", type: "button", "aria-pressed": String(selected), title: item.id, onclick: () => pick({ model: item.id }) },
        el("span", { class: "model-picker-row-copy" }, el("strong", {}, item.label), item.from ? el("small", {}, item.from) : null),
        selected ? icon("check", 15) : null);
    }) : [el("p", { class: "model-picker-empty" }, query ? "No matching models." : "No model is set up. Add one under Providers.")]));
    modelList.scrollTop = top;
  }

  function field(name, options, value, change) {
    const choice = segmented(name, options, value);
    choice.addEventListener("change", () => change(choice.value));
    return el("div", { class: "ws-field" }, el("span", { class: "ws-label" }, name), choice);
  }

  function draw() {
    const { agent, effort, fallback } = open.choice, efforts = offer(agent)?.efforts ?? [];
    drawAgents(); drawModels();
    const why = open.why && open.choice.agent === open.wanted ? open.why : offer(agent)?.available === false ? offer(agent).why : null;
    more.replaceChildren(...[
      why ? el("p", { class: "agent-picker-why", role: "status" }, `${why}.`) : null,
      efforts.length ? field("Effort", [[null, "Default"], ...efforts.map(id => [id, EFFORTS[id] ?? id])], effort ?? null, value => pick({ effort: value })) : null,
      field("If it can't run or hits its limit", [["auto", "Next available"], ...agents.filter(item => item.id !== agent && item.available).map(item => [item.id, item.label]), ["none", "Wait"]],
        fallback, value => pick({ fallback: value })),
    ].filter(Boolean));
  }

  function position() {
    if (!open || !panel.matches(":popover-open")) return;
    const box = open.anchor.getBoundingClientRect(), below = window.innerHeight - box.bottom - 19;
    panel.style.left = `${Math.max(10, Math.min(box.right - panel.offsetWidth, window.innerWidth - panel.offsetWidth - 10))}px`;
    panel.style.maxHeight = `${Math.min(window.innerHeight - 20, Math.max(below, 420))}px`;
    panel.style.top = `${Math.max(10, Math.min(box.bottom + 9, window.innerHeight - panel.offsetHeight - 10))}px`;
  }

  /** Let the owner choose for what `anchor` belongs to. Every choice is passed to `picked` at once. */
  async function show(anchor, { heading, choice, why = null, picked }) {
    try { await load(); } catch (error) { notice(`Could not load the agents: ${error.message}`); return; }
    if (!anchor.isConnected) return;
    open = { anchor, choice, why, picked, wanted: choice.agent };
    title.textContent = heading;
    search.value = ""; modelsOf = "";
    draw();
    panel.showPopover();
    anchor.setAttribute("aria-expanded", "true");
    position();
    modelList.querySelector('[aria-pressed="true"]')?.scrollIntoView({ block: "nearest" });
  }

  panel.addEventListener("toggle", event => { if (event.newState === "closed") open?.anchor.setAttribute("aria-expanded", "false"); });
  window.addEventListener("resize", position);
  search.addEventListener("input", drawModels);
  panel.addEventListener("keydown", event => {
    if (!["ArrowUp", "ArrowDown"].includes(event.key)) return;
    const items = [...(event.target.closest(".model-picker-providers") ?? modelList).querySelectorAll("button:not(:disabled)")];
    const next = items.indexOf(document.activeElement) + (event.key === "ArrowDown" ? 1 : -1);
    if (items[next]) { event.preventDefault(); items[next].focus(); }
  });

  /** A button that shows a choice and opens the panel. `ask` gives what `show` needs. */
  function trigger(ask) {
    const node = el("button", { class: "model-picker-trigger agent-trigger", type: "button", "aria-haspopup": "dialog", "aria-expanded": "false" });
    node.addEventListener("click", () => {
      if (open?.anchor === node && panel.matches(":popover-open")) { panel.hidePopover(); return; }
      void show(node, ask());
    });
    let drawn = "";
    return { node, update(choice, { why = null, disabled = false } = {}) {
      node.disabled = disabled;
      const key = JSON.stringify([choice, why, agents.length]);
      if (key === drawn) return;
      drawn = key;
      const model = labelOf(choice), effort = EFFORTS[choice.effort];
      node.classList.toggle("has-problem", Boolean(why));
      node.title = why ?? "";
      node.setAttribute("aria-label", `Agent, model and effort. ${[agentName[choice.agent], model, effort].filter(Boolean).join(", ")}`);
      node.replaceChildren(symbol(choice.agent), el("span", { class: "model-picker-current" }, model),
        el("span", { class: "model-picker-current-provider" }, [agentName[choice.agent], effort].filter(Boolean).join(" · ")), icon("chevronDown", 13));
    } };
  }
  return { load, show, trigger, startFor, ready: () => first !== null };
}
