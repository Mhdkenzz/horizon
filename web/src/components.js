import { markdown } from "./markdown.js";
import { orb } from "./motion.js";

export function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key.startsWith("on") && typeof value === "function") node.addEventListener(key.slice(2).toLowerCase(), value);
    else if (value != null && value !== false) node.setAttribute(key, value === true ? "" : String(value));
  }
  for (const child of children.flat(Infinity)) if (child != null) node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  return node;
}

const ICONS = { home: '<path d="m3 10 9-7 9 7v10a1 1 0 0 1-1 1h-6v-7h-4v7H4a1 1 0 0 1-1-1z"/>',
    pencil: '<path d="M4 20h4L19 9l-4-4L4 16z"/>', archive: '<path d="M3 5h18v4H3zM5 9v10h14V9M10 13h4"/>',
    plus: '<path d="M12 5v14M5 12h14"/>', lead: '<circle cx="12" cy="5" r="2.5"/><circle cx="5" cy="19" r="2.5"/><circle cx="19" cy="19" r="2.5"/><path d="M12 7.5V12M5 16.5V12h14v4.5"/>', chat: '<path d="M21 11.5a8.4 8.4 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 8.4 8.4 0 0 1-3.8-.9L3 21l1.9-5.7a8.4 8.4 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 8.4 8.4 0 0 1 3.8-.9h.5a8.5 8.5 0 0 1 8 8v.5z"/>', folder: '<path d="M3 7a2 2 0 0 1 2-2h5l2 2h7a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>', brain: '<path d="M12 18V5a3 3 0 0 0-5.8-1A4 4 0 0 0 4 11a4 4 0 0 0 2 7.5M12 18V5a3 3 0 0 1 5.8-1A4 4 0 0 1 20 11a4 4 0 0 1-2 7.5M8 13a3 3 0 0 1-3-3M16 13a3 3 0 0 0 3-3"/>', settings: '<circle cx="12" cy="12" r="3"/><path d="m19.4 15 .1.1 1.4 1.1-1.4 2.4-1.7-.6a7.8 7.8 0 0 1-1.5.9l-.3 1.8h-2.8l-.3-1.8a7.8 7.8 0 0 1-1.5-.9l-1.7.6-1.4-2.4L7.7 15a7.8 7.8 0 0 1 0-1.8l-1.4-1.1 1.4-2.4 1.7.6a7.8 7.8 0 0 1 1.5-.9l.3-1.8H14l.3 1.8a7.8 7.8 0 0 1 1.5.9l1.7-.6 1.4 2.4-1.4 1.1a7.8 7.8 0 0 1-.1 1.8z"/>', menu: '<path d="M4 6h16M4 12h16M4 18h16"/>', close: '<path d="m18 6-12 12M6 6l12 12"/>', chevron: '<path d="m9 18 6-6-6-6"/>', send: '<path d="m22 2-7 20-4-9-9-4Z"/><path d="M22 2 11 13"/>', stop: '<rect x="6" y="6" width="12" height="12" rx="2"/>', more: '<circle cx="5" cy="12" r="1"/><circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/>', file: '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6M8 13h8M8 17h8"/>', check: '<path d="m5 12 4 4L19 6"/>', spark: '<path d="m12 3 1.9 5.8L20 11l-6.1 2.2L12 19l-2-5.8L4 11l6-2.2zM19 14l1 3 3 1-3 1-1 3-1-3-3-1 3-1z"/>', arrow: '<path d="M7 17 17 7M7 7h10v10"/>', trash: '<path d="M3 6h18M8 6V4h8v2m3 0-1 14H6L5 6M10 11v6m4-6v6"/>', back: '<path d="m15 18-6-6 6-6"/>', chevronDown: '<path d="m6 9 6 6 6-6"/>', copy: '<rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h10a1 1 0 0 1 1 1v1"/>', arrowDown: '<path d="M12 5v14M6 13l6 6 6-6"/>', command: '<rect x="3" y="3" width="18" height="18" rx="4"/><path d="M9 8v8m6-8v8M8 9h8m-8 6h8"/>'
};
const drawnIcons = new Map();  // Each is read from its text once and copied from then on.

function drawIcon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24"); svg.setAttribute("fill", "none"); svg.setAttribute("stroke", "currentColor"); svg.setAttribute("stroke-width", "1.7"); svg.setAttribute("stroke-linecap", "round"); svg.setAttribute("stroke-linejoin", "round"); svg.setAttribute("aria-hidden", "true");
  const parsed = new DOMParser().parseFromString(`<svg xmlns="http://www.w3.org/2000/svg">${ICONS[name] ?? ICONS.spark}</svg>`, "image/svg+xml");
  for (const child of parsed.documentElement.children) svg.append(document.importNode(child, true));
  return svg;
}

export function icon(name, size = 18) {
  if (!drawnIcons.has(name)) drawnIcons.set(name, drawIcon(name));
  const svg = drawnIcons.get(name).cloneNode(true);
  svg.setAttribute("width", size); svg.setAttribute("height", size);
  return svg;
}

export function emptyState(onPrompt) {
  const wrap = el("section", { class: "empty-state", "aria-labelledby": "welcome-title" });
  wrap.append(el("div", { class: "sunrise-mark", "aria-hidden": "true" }, el("span", { class: "sunrise-core" }), el("span", { class: "sunrise-line" })));
  wrap.append(el("p", { class: "eyebrow" }, "YOUR WORKSPACE, IN FOCUS"));
  wrap.append(el("h1", { id: "welcome-title" }, "A clear horizon\nstarts here."));
  wrap.append(el("p", { class: "empty-copy" }, "Bring a question, a file, or an idea. Your agents will help you find the next step."));
  const prompts = ["Help me think through a problem", "Review a file in my workspace", "Turn an idea into a plan"];
  const list = el("div", { class: "prompt-list", "aria-label": "Suggested ways to start" });
  prompts.forEach((prompt, i) => list.append(el("button", { class: "prompt-card", type: "button", onclick: () => onPrompt(prompt) }, el("span", { class: "prompt-icon" }, icon(i === 1 ? "file" : i === 2 ? "check" : "spark", 16)), el("span", {}, prompt), icon("arrow", 15))));
  wrap.append(list); return wrap;
}

const SERVER_NOTE = /^\[(?:Thread update|Arc check)\] /;  // Written by the server into a lead chat when a thread has news.
const FROM_ARC = /^\[(From the user, through Horizon|Go-ahead that the user lets Horizon give)\] /;  // What Arc sent to a thread, once the owner agreed or by itself.

export function messageNode(message, speaker = message.agent) {
  const user = message.role === "user";
  const reference = message.role === "reference";
  const toolData = message.role === "tool_activity" ? message : null;
  const update = user && SERVER_NOTE.test(String(message.content ?? ""));
  const arc = user && FROM_ARC.test(String(message.content ?? ""));
  const row = el("article", { class: `message-row ${update ? "update-message " : arc ? "arc-message " : ""}${user ? "user-message" : "assistant-message"}${reference ? " reference-message" : ""}` });
  if (!user) row.append(el("div", { class: "message-avatar", "aria-hidden": "true" }, orb(el)));
  const body = el("div", { class: "message-body" });
  if (toolData) {
    const details = el("details", { class: "tool-history" });
    const summary = el("summary", { class: "tool-history-title" }, icon("command", 15), el("span", {}, toolData.title || "Tool activity"));
    const teaser = toolTeaser(toolData.arguments);
    if (teaser) summary.append(el("span", { class: "tool-history-teaser" }, teaser));
    details.append(summary);
    if (toolData.arguments != null) details.append(el("div", { class: "tool-history-section" }, el("span", { class: "tool-history-label" }, "Arguments"), el("pre", { class: "tool-history-detail" }, pretty(toolData.arguments))));
    if (toolData.output != null) details.append(el("div", { class: "tool-history-section" }, el("span", { class: "tool-history-label" }, "Result"), el("pre", { class: "tool-history-output" }, pretty(toolData.output))));
    body.append(details);
  } else {
    if (!user) body.append(el("div", { class: "message-meta" }, el("span", {}, reference ? "External reference" : speaker || "Horizon"), speaker && speaker === message.agent && !reference ? el("span", { class: "agent-tag" }, "AGENT") : null));
    const text = String(message.content ?? "");
    if (arc) body.append(el("div", { class: "arc-sender" }, orb(el), text.startsWith("[From the user") ? "Arc, for you" : "Arc"));
    body.append(user || reference ? el("div", { class: "message-content" }, update ? text.replace(SERVER_NOTE, "") : arc ? text.replace(FROM_ARC, "") : text)
      : el("div", { class: "message-content is-rich" }, markdown(text, { copy: code => copyButton(() => code, "Copy code") })));
    if (String(message.content ?? "").trim()) body.append(copyButton(() => String(message.content ?? "")));
  }
  row.append(body); return row;
}

function copyButton(text, label = "Copy message") {
  const button = el("button", { class: "copy-button", type: "button", "aria-label": label, title: "Copy" }, icon("copy", 14), icon("check", 14));
  button.addEventListener("click", async () => {
    try { await navigator.clipboard.writeText(text()); }
    catch { return; }
    button.classList.add("is-copied"); button.setAttribute("aria-label", "Copied");
    clearTimeout(button.copiedTimer);
    button.copiedTimer = setTimeout(() => { button.classList.remove("is-copied"); button.setAttribute("aria-label", label); }, 1400);
  });
  return button;
}

function pretty(value) { return typeof value === "string" ? value : JSON.stringify(value, null, 2); }
function parseObject(value) {
  if (value && typeof value === "object") return value;
  if (typeof value !== "string" || !/^[\s]*\{/.test(value)) return null;
  try { const parsed = JSON.parse(value); return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : null; }
  catch { return null; }
}
function parseNested(value) { return typeof value === "string" ? parseObject(value) ?? value : value; }
export function sanitizedToolResult(value) {
  let result = parseNested(value);
  // Providers sometimes persist the whole protocol message inside content.
  for (let depth = 0; depth < 3; depth++) {
    const object = parseObject(result);
    if (!object) break;
    if ("content" in object) { result = parseNested(object.content); continue; }
    if ("result" in object) { result = parseNested(object.result); continue; }
    if ("output" in object) { result = parseNested(object.output); continue; }
    const cleaned = Object.fromEntries(Object.entries(object).filter(([key]) => !["role", "id", "tool_call_id", "name", "type", "tool_calls", "function_call"].includes(key)));
    return Object.keys(cleaned).length ? cleaned : "Tool completed.";
  }
  return result;
}
function toolTeaser(value) {
  const args = parseObject(value);
  if (!args) return typeof value === "string" ? value.slice(0, 70) : "";
  return args.path ?? args.file_path ?? args.command ?? args.query ?? "";
}

export function normalizeMessages(messages = []) {
  const visible = [];
  const pendingByCallId = new Map();
  const pendingByName = new Map();
  for (const message of messages) {
    const content = message.content ?? "";
    const protocol = message.role === "assistant_tool_call" ? parseObject(content) ?? message : null;
    const calls = protocol?.tool_calls ?? (message.role === "assistant" ? message.tool_calls : null);
    if (Array.isArray(calls)) {
      const text = typeof protocol?.content === "string" ? protocol.content : typeof message.content === "string" && message.role === "assistant" ? message.content : "";
      if (text.trim()) visible.push({ ...message, content: text });
      calls.forEach((call, index) => {
        const fn = call.function ?? call;
        const name = fn.name ?? "Tool activity";
        const args = parseNested(fn.arguments ?? call.arguments ?? null);
        const item = { id: `${message.id ?? "assistant"}:tool:${index}`, role: "tool_activity", title: name, arguments: args, output: fn.result ?? null };
        visible.push(item);
        if (call.id) pendingByCallId.set(call.id, item);
        pendingByName.set(name, item);
      });
      continue;
    }
    if (message.role === "assistant_tool_call") {
      // Older stored envelopes can describe one call without the OpenAI tool_calls array.
      const fn = protocol?.function ?? protocol ?? {};
      const name = fn.name ?? fn.tool ?? "Tool activity";
      const item = { id: `${message.id ?? "assistant"}:tool`, role: "tool_activity", title: name, arguments: parseNested(fn.arguments ?? null), output: fn.result ?? fn.output ?? null };
      visible.push(item);
      if (protocol?.tool_call_id ?? protocol?.id) pendingByCallId.set(protocol.tool_call_id ?? protocol.id, item);
      pendingByName.set(name, item);
      continue;
    }
    if (message.role === "tool") {
      const envelope = parseObject(content);
      const callId = message.tool_call_id ?? envelope?.tool_call_id;
      const name = message.name ?? message.tool_name ?? envelope?.name ?? "Tool activity";
      const item = (callId && pendingByCallId.get(callId)) || pendingByName.get(name);
      const result = sanitizedToolResult(envelope?.content ?? envelope?.result ?? envelope?.output ?? content);
      if (item) item.output = result;
      else visible.push({ id: `${message.id ?? "tool"}:activity`, role: "tool_activity", title: name, output: result });
      continue;
    }
    visible.push(message);
  }
  return visible;
}

export function normalizeRunMode(mode) { return mode === "coding" ? "coding" : mode === "room" || mode === "agent_room" ? "room" : "chat"; }

export function conversationButton(conversation, active, onClick) {
  const name = conversation.title || conversation.name || "New conversation";
  return el("button", { class: `conversation-item ${active ? "is-active" : ""}`, type: "button", "aria-current": active ? "page" : null, onclick: onClick }, icon("chat", 16), el("span", { class: "conversation-title", title: name }, name));
}

/** An always-visible choice between a few options, in place of a dropdown. Behaves like a form control: `.value` and "change". */
export function segmented(label, options, value, { disabled = false } = {}) {
  const group = el("div", { class: "segmented", role: "radiogroup", "aria-label": label });
  let current = value;
  const buttons = options.map(([optionValue, text]) => {
    const button = el("button", { class: "segmented-option", type: "button", role: "radio", disabled }, text);
    button.addEventListener("click", () => {
      if (current === optionValue) return;
      current = optionValue; sync(); group.dispatchEvent(new Event("change"));
    });
    return [optionValue, button];
  });
  const sync = () => buttons.forEach(([optionValue, button]) => {
    button.setAttribute("aria-checked", String(optionValue === current)); button.classList.toggle("is-on", optionValue === current);
  });
  Object.defineProperty(group, "value", { get: () => current, set: next => { current = next; sync(); } });
  group.append(...buttons.map(([, button]) => button)); sync();
  return group;
}
