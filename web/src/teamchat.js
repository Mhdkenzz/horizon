import { api } from "./api.js";
import { el, icon } from "./components.js";
import { markdown } from "./markdown.js";
import { pill } from "./tasks.js";

const WORDS = { working: "started", done: "done", needs_you: "needs you", failed: "not finished", stopped: "stopped", paused: "paused", refused: "not delivered" };
const STATES = { ...WORDS, working: "working", queued: "waiting" };
const POLL = 1500;

/** The room where agents show their status and write to each other, and the owner to them. The server posts and delivers. */
export function createTeamChat({ button, page, notice: showNotice, openConversation, opened }) {
  let data = null, older = [], more = false, shown = "", isOpen = false, sending = false, choice = 0;
  const count = el("span", { class: "tab-count", hidden: true });
  button.append(count);

  const strip = el("div", { class: "team-agents", role: "list", "aria-label": "Agents" });
  const list = el("div", { class: "team-messages", role: "log", "aria-label": "Team chat messages", tabindex: "0" });
  const menu = el("div", { class: "slash-menu team-names", role: "listbox", "aria-label": "Agents to write to", hidden: true });
  const input = el("textarea", { rows: "1", maxlength: "4200", "aria-label": "Message the team chat", autocomplete: "off",
    placeholder: "Write to everyone who is working, or start with @ to pick one…" });
  const send = el("button", { class: "send-button", type: "submit", "aria-label": "Send to the team chat" }, icon("send", 16));
  const form = el("form", { class: "composer-card" }, input, el("div", { class: "composer-footer" },
    el("div", { class: "composer-hint" }, el("span", {}, "Enter to send")), send));
  const pause = el("button", { class: "team-pause", type: "button" });
  page.append(el("div", { class: "team-top" }, strip, pause), list, el("div", { class: "composer-wrap" }, menu, form));

  /** A notice above the room. It takes space, so the latest message is kept in view. */
  function notice(message, kind) {
    const atEnd = list.scrollHeight - list.scrollTop - list.clientHeight < 60;
    showNotice(message, kind);
    if (atEnd) list.scrollTop = list.scrollHeight;
  }

  const agents = () => data?.agents ?? [];
  /** The agent a text starts with, by the longest name that fits, and the text after it. */
  function addressed(text) {
    if (!text.startsWith("@")) return { text };
    const said = text.slice(1).toLowerCase();
    const agent = [...agents()].sort((a, b) => b.name.length - a.name.length)
      .find(item => said.startsWith(item.name.toLowerCase()) && !/^[\p{L}\p{N}]/u.test(said.slice(item.name.length)));
    if (agent) return { agent, text: text.slice(1 + agent.name.length).replace(/^\s*[:,]?\s*/, "") };
    return /^everyone\b/.test(said) ? { text: text.slice(9).replace(/^\s*[:,]?\s*/, "") } : { unknown: true, text };
  }

  function mention(name) {
    const rest = addressed(input.value);
    input.value = `@${name}: ${rest.unknown ? "" : rest.text}`;
    menu.hidden = true; size(); input.focus();
  }

  function size() { input.style.height = "auto"; input.style.height = `${Math.min(input.scrollHeight, 180)}px`; }

  const time = value => { const date = new Date(value), today = date.toDateString() === new Date().toDateString();
    return date.toLocaleString(undefined, { ...(today ? {} : { month: "short", day: "numeric" }), hour: "numeric", minute: "2-digit" }); };

  function name(text, conversation, title) {
    if (!conversation) return el("strong", {}, text);
    const node = el("button", { class: "team-name", type: "button", title }, text);
    node.addEventListener("click", () => openConversation(conversation));
    return node;
  }

  function row(item) {
    const mine = !item.sender && item.sender_name === "You";
    const head = el("header", {}, name(item.sender_name, item.sender, "Open this agent's chat"));
    if (item.status) head.append(pill(WORDS[item.status] ?? item.status, item.status === "refused" ? "failed" : item.status));
    if (item.kind === "message") head.append(el("span", { class: "team-to" }, "to"), item.target_name ? name(item.target_name === "You" ? "you" : item.target_name, item.target, "Open this agent's chat") : el("strong", {}, "everyone"));
    if (item.waiting) head.append(el("span", { class: "team-to" }, "· not read yet"));
    head.append(el("time", { datetime: item.created_at }, time(item.created_at)));
    const node = el("article", { class: `team-message is-${item.kind}${mine ? " is-mine" : ""}` }, head,
      // What the owner wrote, also as a task, shows as it was typed.
      mine || item.status === "working" ? el("p", {}, item.text) : el("div", { class: "team-text is-rich" }, markdown(item.text)));
    // Only the latest question of an agent that still waits can be answered.
    const agent = agents().find(entry => entry.conversation_id === item.sender);
    if (item.status === "needs_you" && agent?.status === "needs_you" && agent.updated_at <= item.created_at) {
      const answer = el("button", { class: "small-primary", type: "button" }, "Answer");
      answer.addEventListener("click", () => mention(agent.name));
      node.append(answer);
    }
    return node;
  }

  function chip(agent) {
    const node = el("button", { class: "team-agent", type: "button", title: `${agent.detail}\nClick to write to this agent` },
      el("span", { class: `lead-dot is-${agent.status}`, "aria-hidden": "true" }), el("span", { class: "team-agent-name" }, agent.name),
      el("small", {}, `${agent.worker} · ${STATES[agent.status] ?? agent.status}`));
    node.addEventListener("click", () => mention(agent.name));
    return el("div", { role: "listitem" }, node);
  }

  function draw() {
    const waiting = agents().filter(agent => agent.status === "needs_you").length;
    count.hidden = !waiting; count.textContent = String(waiting);
    count.setAttribute("aria-label", `${waiting} need you`);
    if (!isOpen || !data) return;
    const atEnd = list.scrollHeight - list.scrollTop - list.clientHeight < 60, below = list.scrollHeight - list.scrollTop;
    const messages = [...older, ...data.messages];
    strip.replaceChildren(...agents().map(chip));
    strip.hidden = !agents().length;
    pause.textContent = data.paused ? "Resume talk" : "Pause talk";
    pause.title = data.paused ? "Let the agents write to each other again" : "Stop the agents from writing to each other. Their work goes on, and you can still write to them";
    pause.classList.toggle("is-on", data.paused);
    const nodes = messages.map(row);
    if (more) {
      const button = el("button", { class: "small-primary team-older", type: "button" }, "Show older messages");
      button.addEventListener("click", loadOlder);
      nodes.unshift(button);
    }
    if (!messages.length) nodes.push(el("div", { class: "team-empty" }, icon("chat", 26), el("h2", {}, "No agents at work yet"),
      el("p", {}, "Start a goal, a thread, code work, or a chat that uses tools. It shows up here by itself.")));
    list.replaceChildren(...nodes);
    list.scrollTop = atEnd || !shown ? list.scrollHeight : list.scrollHeight - below;
  }

  async function loadOlder() {
    const first = older[0] ?? data.messages[0];
    try {
      const page = await api.teamChat(first.id);
      older = [...page.messages, ...older]; more = page.more; draw();
    } catch (error) { notice(`Could not load older messages: ${error.message}`); }
  }

  async function sync() {
    const next = await api.teamChat();
    if (next === shown) return;
    if (data && older.length) {  // What slid out of the latest page stays where it was.
      const kept = new Set([...older, ...next.messages].map(item => item.id));
      older = [...older, ...data.messages.filter(item => !kept.has(item.id))];
    } else more = next.more;
    data = next; draw(); shown = next;
  }

  function suggest() {
    const typed = /^@([^:\n]*)$/.exec(input.value)?.[1].toLowerCase();
    const found = typed == null ? [] : [...agents().map(agent => agent.name), "everyone"].filter(item => item.toLowerCase().includes(typed)).slice(0, 7);
    menu.hidden = !found.length; choice = Math.min(choice, Math.max(0, found.length - 1));
    menu.replaceChildren(...found.map((item, index) => {
      const option = el("button", { class: "team-option", type: "button", role: "option", "aria-selected": String(index === choice) }, `@${item}`);
      option.addEventListener("click", () => mention(item));
      return option;
    }));
  }

  async function submit(event) {
    event?.preventDefault();
    const { agent, text, unknown } = addressed(input.value.trim());
    if (sending || !text.trim()) return;
    if (unknown) { notice("No agent has that name. Type @ and pick one from the list."); return; }
    sending = true; send.disabled = true;
    try {
      await api.writeToTeam(text.trim(), agent?.conversation_id ?? null);
      input.value = ""; menu.hidden = true; size(); notice("");
      await sync(); list.scrollTop = list.scrollHeight;
    } catch (error) { if (error.status === 409) notice(error.message, "info"); else notice(`Could not send: ${error.message}`); }
    finally { sending = false; send.disabled = false; }
  }

  async function togglePause() {
    pause.disabled = true;
    try { await api.pauseTeam(!data?.paused); await sync(); }
    catch (error) { notice(`Could not change the team chat: ${error.message}`); }
    finally { pause.disabled = false; }
  }

  function open(on) {
    if (on === isOpen) return;
    isOpen = on; page.hidden = !on;
    button.classList.toggle("is-on", on); button.setAttribute("aria-pressed", String(on));
    if (on) { shown = ""; draw(); void sync().catch(error => notice(`Could not load the team chat: ${error.message}`)); input.focus(); }
    opened(on);
  }

  input.addEventListener("input", () => { choice = 0; size(); suggest(); });
  input.addEventListener("keydown", event => {
    if (event.isComposing) return;
    const options = [...menu.querySelectorAll(".team-option")];
    if (!menu.hidden && ["ArrowDown", "ArrowUp"].includes(event.key)) {
      event.preventDefault(); choice = (choice + (event.key === "ArrowDown" ? 1 : options.length - 1)) % options.length; suggest();
    } else if (!menu.hidden && ["Enter", "Tab"].includes(event.key)) { event.preventDefault(); options[choice]?.click();
    } else if (event.key === "Escape") menu.hidden = true;
    else if (event.key === "Enter" && !event.shiftKey) void submit(event);
  });
  form.addEventListener("submit", submit);
  pause.addEventListener("click", togglePause);
  button.addEventListener("click", () => open(!isOpen));

  const start = async () => {
    try { if (button.hidden || !document.hidden) await sync(); button.hidden = false; } catch (error) { if (error.status === 404) return; }  // Switched off on this server.
    window.setTimeout(start, isOpen && !document.hidden ? POLL : POLL * 4);
  };
  button.hidden = true;
  void start();
  return { close: () => open(false) };
}
