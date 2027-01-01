import { api } from "./api.js";
import { el, icon, segmented, emptyState, messageNode, conversationButton, normalizeMessages, normalizeRunMode, sanitizedToolResult } from "./components.js";
import { markdown } from "./markdown.js";
import { createAgentPicker } from "./agentpicker.js";
import { createArc } from "./arc.js";
import { createGoalPanel } from "./goals.js";
import { createLeadPanel } from "./leads.js";
import { createTaskPanel } from "./tasks.js";
import { createTeamChat } from "./teamchat.js";
import { createModelPicker, createProviderSettings } from "./models.js";
import * as motion from "./motion.js";
import { createSchedulePanel } from "./schedules.js";

motion.installSprings();

const root = document.querySelector("#app");
const MESSAGE_PAGE_SIZE = 60;
const state = { config: null, conversations: [], conversationRenderKey: "", currentId: null, currentAgents: [], currentByView: { home: null, agents: null }, drafts: new Map(), messages: [], messageWindowStart: 0, historyHasMore: false, historyBefore: null, historyLoading: false, loadedOlderPages: 0, historyEventCursor: 0, historyButton: null, messageListNode: null, messageNodeCache: new Map(), provider: "", model: "", mode: "chat", view: "home", agents: [], agentSources: {}, agentsLoaded: false, agentsLoading: false, agentsError: "", agentsRefreshing: false, lastAgentRefresh: 0, selectedAgents: new Set(), expandedAgent: "", agentForm: { open: false, editingName: "", name: "", instructions: "", provider: "", model: "", gmail: false, github: false, interval: "0", config: null, feedback: "" }, running: false, sending: false, optimistic: null, selectionWritesPending: 0, selectionWriteRevision: 0, runId: null, runConversationId: null, activityRunId: null, activityConversationId: null, runEventCursor: 0, source: null, activity: null, activityHistory: [], activityRenderKey: "", completedRun: null, runGeneration: 0, feedbackPending: new Set(), roomAgents: [], contextTab: "tasks", files: [], filesLoaded: false, fileRequest: 0, memoryRequest: 0, memories: [], skillsLoaded: false, skillTesting: null, skillEdits: new Map(), episodes: [], skillSourceEpisodes: [], episodeOffset: 0, episodeTotal: 0, episodeLoading: false, skills: [], filePath: ".", filePreview: null, busy: false, navigationToken: 0, contextToken: 0, seenEventIds: new Set(), latestRun: null, unanswered: new Map(), sharedSync: false, slashOpen: false };
let memoryQuery = "";
let memoryRepositories = null;
const memoryNames = ["MEMORY.md", "USER.md"];
let memoryDocuments = [];
let memorySuggestions = [];
const suggestionPending = new Set();
const memoryDrafts = new Map();
const memorySaving = new Set();
// Motion bookkeeping: which messages, run steps and tabs were already on screen.
const messageMotion = { thread: "", seen: new Set(), ready: false, direction: 0 };
const activityMotion = { status: new Map() };
const contextMotion = { tab: "" };

let selectionWrites = Promise.resolve();
function writeSelection(id, navigationToken) {
  state.selectionWriteRevision += 1;
  state.selectionWritesPending += 1;
  const write = selectionWrites.catch(() => {}).then(async () => {
    if (navigationToken !== state.navigationToken) return false;
    await api.select(id);
    return true;
  });
  const settled = write.finally(() => {
    state.selectionWritesPending -= 1;
    state.selectionWriteRevision += 1;
  });
  selectionWrites = settled;
  return settled;
}
const agentPicker = createAgentPicker({ getProviders: () => state.config?.providers ?? [], notice: message => showNotice(message) });
const leadAgent = agentPicker.trigger(() => ({ heading: arc.is(state.currentId) ? "Agent for Arc" : "Agent for this lead chat",
  ...leads.agent(state.currentId), picked: choice => void chooseLeadAgent(choice) }));
const settings = createProviderSettings({
  getConfig: () => state.config,
  refreshConfig: async (refresh = true) => {
    state.config = await api.config(refresh);
    if (!state.provider || !state.model) restoreModel({ provider: state.provider });
    renderModelPicker();
  },
});
const picker = createModelPicker({ onSelect: selectModel, onManage: settings.open });

function buildShell() {
  const shell = el("div", { class: "app-shell" });
  const sidebar = el("aside", { class: "sidebar", id: "sidebar", "aria-label": "Conversations" });
  const brand = el("a", { class: "brand", href: "/", "aria-label": "Horizon home" }, el("span", { class: "brand-mark" }, el("span", {})), el("span", { class: "brand-word" }, "horizon"));
  const modeSwitch = el("div", { class: "mode-switch", role: "radiogroup", "aria-label": "Workspace view" });
  const homeMode = el("button", { class: "mode-option is-active", type: "button", role: "radio", "aria-checked": "true", tabindex: "0", "data-view": "home" }, icon("home", 15), "Home");
  const agentsMode = el("button", { class: "mode-option", type: "button", role: "radio", "aria-checked": "false", tabindex: "-1", "data-view": "agents" }, el("span", { class: "duet-mark", "aria-hidden": "true" }, ...Array.from({ length: 7 }, (_, index) => el("i", { style: `--dot:${index}` }))), "Agents");
  const modeTrack = el("span", { class: "mode-track", "aria-hidden": "true" }, el("span", { class: "mode-thumb" }));
  modeSwitch.append(modeTrack, homeMode, agentsMode);
  const newChat = el("button", { class: "new-chat", type: "button", id: "new-chat" }, icon("plus", 17), el("span", {}, "New conversation"), el("kbd", {}, /mac|iphone|ipad/i.test(navigator.platform) ? "⌘ K" : "Ctrl K"));
  const teamButton = el("button", { class: "team-button", type: "button", id: "team-button", hidden: true, "aria-pressed": "false" }, icon("chat", 16), el("span", {}, "Team chat"));
  const arcButton = el("button", { class: "team-button arc-button", type: "button", id: "arc-button", hidden: true, "aria-pressed": "false" });
  const sidebarHeading = el("div", { class: "sidebar-section-label", id: "sidebar-heading" }, "RECENT");
  const convList = el("nav", { class: "conversation-list", id: "conversation-list", "aria-label": "Recent conversations" });
  const workspaceToggle = el("button", { class: "workspace-chip", type: "button", id: "workspace-label", "aria-label": "Toggle workspace context" }, el("span", { class: "online-dot" }), el("span", {}, "Workspace"));
  const sideBottom = el("div", { class: "sidebar-bottom" }, workspaceToggle, el("button", { class: "provider-info", type: "button", id: "provider-info", "aria-label": "Provider configuration information" }, icon("settings", 17), el("span", {}, "Providers")));
  sidebar.append(brand, modeSwitch, newChat, teamButton, sidebarHeading, convList, sideBottom);

  const main = el("main", { class: "main-column" });
  const topbar = el("header", { class: "topbar" });
  const menuBtn = el("button", { class: "icon-button mobile-menu", type: "button", id: "menu-toggle", "aria-label": "Open conversations", "aria-controls": "sidebar", "aria-expanded": "false" }, icon("menu"));
  const breadcrumb = el("div", { class: "breadcrumb" }, el("span", { class: "breadcrumb-root" }, "Workspace"), icon("chevron", 14), el("span", { id: "current-title", class: "breadcrumb-current" }, "New conversation"));
  const topControls = el("div", { class: "top-controls" });
  const contextToggle = el("button", { class: "icon-button context-toggle", type: "button", id: "context-toggle", "aria-label": "Show context panel", "aria-expanded": "true" }, icon("folder"));
  const leadToggle = el("button", { class: "lead-toggle", type: "button", id: "lead-toggle", hidden: true });
  topControls.append(leadToggle, leadAgent.node, picker.node, contextToggle);
  topbar.append(menuBtn, breadcrumb, topControls);

  const notice = el("div", { class: "notice", id: "notice", role: "alert", hidden: true });
  const content = el("div", { class: "content-area" });
  const chat = el("section", { class: "chat-column", "aria-label": "Chat" });
  const scroll = el("div", { class: "chat-scroll", id: "chat-scroll", "aria-live": "polite", "aria-relevant": "additions text" });
  const activity = el("div", { class: "activity-area", id: "activity-area", "aria-live": "polite" });
  const thread = el("div", { class: "message-thread", id: "message-thread" });
  const thinking = el("div", { class: "thinking-row", id: "thinking-row", role: "status", hidden: true },
    el("div", { class: "message-avatar" }, motion.orb(el)),
    el("div", { class: "thinking-bubble" }, el("span", { class: "thinking-dots", "aria-hidden": "true" }, el("i", {}), el("i", {}), el("i", {})), el("span", { class: "thinking-label" }, "Thinking")));
  scroll.append(thread, activity, thinking);
  const jumpButton = el("button", { class: "jump-latest", type: "button", hidden: true, "aria-label": "Jump to latest message" }, icon("arrowDown", 15), el("span", {}, "Latest"));
  const composer = el("div", { class: "composer-wrap" });
  const slashMenu = el("div", { class: "slash-menu", id: "slash-menu", role: "listbox", "aria-label": "Commands", hidden: true });
  const composerCard = el("form", { class: "composer-card", id: "composer-form" });
  const textarea = el("textarea", { id: "composer-input", rows: "1", placeholder: "Ask anything, or bring an idea to explore…", "aria-label": "Message Horizon", autocomplete: "off" });
  const composerFoot = el("div", { class: "composer-footer" });
  const composerHint = el("div", { class: "composer-hint" }, icon("command", 14), el("span", {}, "Enter to send"), el("span", { class: "hint-sep" }, "·"), el("span", {}, "Shift + Enter for new line"));
  const sendButton = el("button", { class: "send-button", id: "send-button", type: "submit", "aria-label": "Send message" }, icon("send", 16));
  composerFoot.append(composerHint, sendButton);
  composerCard.append(textarea, composerFoot);
  const stopButton = el("button", { class: "stop-button", id: "stop-button", type: "button", hidden: true }, icon("stop", 15), el("span", {}, "Stop"));
  composer.append(stopButton, slashMenu, composerCard, el("p", { class: "composer-disclaimer" }, "Horizon can make mistakes. Review important details before acting."));
  const agentNote = el("div", { class: "agent-note", role: "status", hidden: true });
  const arcDock = el("div", { class: "arc-dock", "aria-label": "Waits for your decision", hidden: true });
  composer.prepend(agentNote, arcDock);
  chat.append(scroll, jumpButton, composer);

  const context = el("aside", { class: "context-panel", id: "context-panel", "aria-label": "Workspace context" });
  const contextHead = el("div", { class: "context-header" }, el("div", {}, el("p", { class: "eyebrow" }, "YOUR CONTEXT"), el("h2", {}, "Workspace")), el("button", { class: "icon-button context-close", id: "context-close", type: "button", "aria-label": "Hide context panel" }, icon("close", 16)));
  const tabs = el("div", { class: "context-tabs", role: "tablist", "aria-label": "Workspace context" });
  const tasksTab = el("button", { class: "context-tab is-selected", id: "tab-tasks", role: "tab", "aria-selected": "true", "aria-controls": "context-body", type: "button" }, icon("check", 15), "Tasks");
  const filesTab = el("button", { class: "context-tab", id: "tab-files", role: "tab", "aria-selected": "false", "aria-controls": "context-body", type: "button" }, icon("folder", 15), "Files");
  const memoriesTab = el("button", { class: "context-tab", id: "tab-memory", role: "tab", "aria-selected": "false", "aria-controls": "context-body", type: "button" }, icon("brain", 15), "Memory");
  const skillsTab = el("button", { class: "context-tab", id: "tab-skills", role: "tab", "aria-selected": "false", "aria-controls": "context-body", type: "button" }, icon("check", 15), "Skills", el("span", { class: "tab-count", hidden: true }));
  const tabInk = el("span", { class: "tab-ink", "aria-hidden": "true" });
  tabs.append(tabInk, tasksTab, filesTab, memoriesTab, skillsTab);
  const contextBody = el("div", { class: "context-body", id: "context-body", role: "tabpanel", tabindex: "0" });
  context.append(contextHead, tabs, contextBody);

  const teamPage = el("section", { class: "team-page", "aria-label": "Team chat", hidden: true });
  content.append(chat, teamPage, context);
  main.append(topbar, notice, content);
  shell.append(sidebar, main);
  sidebarHeading.before(arcButton);
  root.replaceChildren(shell, settings.node);
  return { sidebar, main, convList, notice, scroll, activity, thread, textarea, composerCard, slashMenu, sendButton, stopButton, menuBtn, modeSwitch, homeMode, agentsMode, newChat, teamButton, arcButton, arcDock, agentNote, teamPage, sidebarHeading, currentTitle: breadcrumb.lastChild, context, contextBody, tasksTab, filesTab, memoriesTab, skillsTab, workspace: workspaceToggle, workspaceText: workspaceToggle.lastChild, leadToggle, thinking, thinkingLabel: thinking.querySelector(".thinking-label"), jumpButton, tabInk };
}

const ui = buildShell();
function setSidebarOpen(open) {
  const mobile = window.innerWidth <= 760;
  ui.sidebar.classList.toggle("is-open", Boolean(open));
  ui.menuBtn.setAttribute("aria-expanded", String(Boolean(open)));
  ui.menuBtn.setAttribute("aria-label", open ? "Close conversations" : "Open conversations");
  ui.sidebar.inert = mobile && !open;
  ui.sidebar.setAttribute("aria-hidden", String(mobile && !open));
}
function draftKey(id = state.currentId, view = state.view) { return id ? `thread:${id}` : `view:${view}`; }
function rememberDraft() { state.drafts.set(draftKey(), ui.textarea.value); }
function restoreDraft() { ui.textarea.value = state.drafts.get(draftKey()) ?? ""; autoSize(); }
const goals = createGoalPanel({
  changed: () => { if (state.contextTab === "tasks") renderContext(); if (!state.messages.length) renderMessages(); },
  notice: message => showNotice(message, "info", { stays: true }),
  getConversationId: () => state.currentId,
  openConversation: id => openConversation(id, true),
});
const leads = createLeadPanel({
  changed: () => { renderLeadToggle(); renderConversations(); if (state.contextTab === "tasks") renderContext(); },
  notice: message => showNotice(message, "info", { stays: true }),
  getConversationId: () => state.currentId,
  openConversation: id => openConversation(id, true),
  picker: agentPicker,
});
const arc = createArc({
  row: ui.arcButton, dock: ui.arcDock, notice: showNotice,
  getConversationId: () => state.currentId,
  openConversation: async id => { team.close(); if (id !== state.currentId) await openConversation(id, true); setSidebarOpen(false); },
  // The proposal takes room from the chat, whose last message should stay in view.
  keepPlace: change => { const atEnd = nearMessageBottom(); change(); if (atEnd) requestAnimationFrame(() => { ui.scroll.scrollTop = ui.scroll.scrollHeight; }); },
  changed: moved => {
    if (moved) { state.conversationRenderKey = ""; state.messageNodeCache.clear(); renderMessages(); void leads.sync().catch(() => {}); }
    renderLeadToggle(); renderConversations();
    if (state.contextTab === "tasks") renderContext();
  },
});
ui.leadToggle.addEventListener("click", () => void toggleLead());
const schedulePanel = createSchedulePanel({
  conversation: () => ({ id: state.currentId, title: ui.currentTitle.textContent }),
  onRun: () => void syncWorkspace(true).catch(() => {}),
});
picker.node.before(schedulePanel.button);
root.append(schedulePanel.dialog);
const tasks = createTaskPanel({
  changed: () => { if (state.contextTab === "tasks") renderContext(); },
  notice: message => showNotice(message),
  getConversationId: () => state.currentId,
  getDraftKey: draftKey,
  canConfigureRun: () => state.view === "home",
  resume: async id => {
    if (state.running || state.busy) return;
    state.busy = true; renderActivity();
    try { reconnectRun((await api.resumeRun(id)).run); }
    finally { state.busy = false; renderActivity(); }
  },
});
const team = createTeamChat({
  button: ui.teamButton, page: ui.teamPage, notice: showNotice,
  openConversation: id => { team.close(); if (id !== state.currentId) void openConversation(id, true); },
  opened: on => { root.dataset.team = on ? "open" : ""; clearNotice(); if (on && window.innerWidth <= 760) setSidebarOpen(false); },
});
setContextOpen(window.innerWidth > 760);
setSidebarOpen(false);
let noticeTimer = null;
/** News goes away by itself. An error, or something that waits for an answer, stays until the next notice. */
function showNotice(message, kind = "error", { stays = kind !== "info" } = {}) {
  clearTimeout(noticeTimer);
  if (!stays && message) noticeTimer = setTimeout(clearNotice, 10_000);
  ui.notice.className = `notice ${kind}`; ui.notice.textContent = message; ui.notice.hidden = !message; }
function clearNotice() { clearTimeout(noticeTimer); ui.notice.hidden = true; ui.notice.textContent = ""; }
function currentProvider() { return state.config?.providers?.find(p => p.id === state.provider); }
function restoreModel(choice = {}) {
  if (!state.config) {
    state.provider = choice.provider ?? "";
    state.model = choice.model ?? "";
    renderModelPicker();
    return;
  }
  const providers = state.config?.providers ?? [];
  const provider = providers.find(p => p.id === choice.provider)
    ?? providers.find(p => p.id === state.config.default_provider && p.configured)
    ?? providers.find(p => p.configured) ?? providers[0];
  state.provider = provider?.id ?? "";
  state.model = (provider?.id === choice.provider ? choice.model : "") || provider?.default_model || provider?.models[0] || "";
  renderModelPicker();
}
/** In a thread the button leads back to its lead chat; in any other regular chat it switches coordinating on or off. */
function renderLeadToggle() {
  const thread = leads.thread(state.currentId), leading = leads.leading(state.currentId);
  schedulePanel.button.hidden = !state.currentId || state.currentAgents.length > 1 || Boolean(thread);
  ui.leadToggle.hidden = !leads.ready() || state.view !== "home" || (!thread && !leading && state.mode !== "chat");
  ui.leadToggle.disabled = state.running || state.busy || state.sending;
  ui.leadToggle.classList.toggle("is-on", leading);
  ui.leadToggle.textContent = thread ? "Back to lead" : "Lead chat";
  ui.leadToggle.title = thread ? "Open the chat that coordinates this thread"
    : leading ? "This chat only coordinates. Click to make it a normal chat again" : "Let this chat only coordinate threads that do the work";
  if (thread) ui.leadToggle.removeAttribute("aria-pressed");
  else ui.leadToggle.setAttribute("aria-pressed", String(leading));
  picker.node.hidden = Boolean(thread) || leading;  // A thread has its own agent, and so has a lead chat.
  const permanent = arc.is(state.currentId), agent = leads.agent(state.currentId);
  if (permanent) ui.leadToggle.hidden = true;
  leadAgent.node.hidden = !leading || state.view !== "home";
  if (agent) leadAgent.update(agent.choice, { why: agent.why, disabled: state.running || state.busy });
  renderAgentNote(state.view === "home" ? agent : null);
  if (state.view === "home") {
    ui.textarea.placeholder = permanent ? "Answer Arc, or tell it what to do from now on…" : leading ? `Say what you want done, and ${leads.program(state.currentId) ?? "the lead"} hands it out…`
      : thread ? `Write to this ${thread.worker_label} thread…` : "Ask anything, or bring an idea to explore…";
  }
}
/** Says that a lead's agent cannot run, who answers instead, and lets the owner pick another. */
function renderAgentNote(agent) {
  const text = agent?.why ? `${agent.why}. ${agent.standIn ? `${agent.standIn} answers for now.` : "Pick another agent to go on."}` : "";
  ui.agentNote.hidden = !text;
  if (agent?.standIn && !agent.unanswered && ui.notice.textContent.startsWith("Run failed:")) clearNotice();  // Someone else answers, so nothing is lost.
  if (ui.agentNote.dataset.text === text) return;
  ui.agentNote.dataset.text = text;
  ui.agentNote.replaceChildren(el("span", {}, text), el("button", { class: "text-action", type: "button", onclick: () => leadAgent.node.click() }, "Change agent"));
}
async function chooseLeadAgent(choice) {
  const id = state.currentId;
  if (!id || state.running || state.busy) return;
  try {
    await api.setLead(id, true, choice);
    if (choice.agent === "horizon" && choice.model && id === state.currentId) {
      const [provider, ...model] = choice.model.split(":");
      restoreModel({ provider, model: model.join(":") });
    }
  } catch (error) { showNotice(`Could not change the agent: ${error.message}`); }
  await leads.sync().catch(() => {});
}
async function toggleLead() {
  const thread = leads.thread(state.currentId);
  if (thread) { await openConversation(thread.lead_id, true); return; }
  if (state.running || state.busy) return;
  if (!state.currentId) await createConversation();
  const id = state.currentId;
  if (!id) return;
  const on = !leads.leading(id);
  try {
    await api.setLead(id, on);
    state.conversations = await api.conversations();
    if (state.currentId === id) ui.currentTitle.textContent = state.conversations.find(item => item.id === id)?.title ?? "Conversation";
  } catch (error) { showNotice(`Could not change this chat: ${error.message}`); return; }
  await leads.sync().catch(() => {});
  if (on && state.currentId === id) { state.contextTab = "tasks"; renderContext(); ui.textarea.focus(); }
}
function renderModelPicker() {
  renderLeadToggle();
  picker.update(state.config, state.provider, state.model, state.running || state.busy);
}
async function selectModel(provider, model) {
  if (state.running || state.busy || provider === state.provider && model === state.model) return;
  const conversationId = state.currentId;
  state.busy = true;
  renderActivity();
  clearNotice();
  try {
    if (conversationId) await api.setConversationModel(conversationId, provider, model);
    if (conversationId === state.currentId) restoreModel({ provider, model });
  } catch (error) {
    showNotice(`Could not select model: ${error.message}`);
  } finally {
    state.busy = false;
    renderActivity();
  }
}
function renderConversations() {
  const key = `${state.view}|${state.currentId ?? ""}|${leads.key()}|${[...state.selectedAgents].sort().join(",")}|${state.expandedAgent}|${state.agentsLoading}|${state.agentsError}|${JSON.stringify([state.agents, state.agentSources])}|${state.conversations.map(c => `${c.id}:${c.title ?? c.name ?? ""}:${c.updated_at ?? ""}`).join("|")}`;
  if (key === state.conversationRenderKey || state.renaming && state.view === "home") return;
  state.conversationRenderKey = key;
  const sameList = ui.convList.dataset.view === state.view;
  ui.convList.dataset.view = state.view;
  if (state.view === "agents") {
    conversationRows.clear();
    playListMoves(sameList);
    ui.convList.replaceChildren(); renderAgentSidebar(); return;
  }
  const homeConversations = state.conversations.filter(conversation => !arc.is(conversation.id) && !conversationAgents(conversation).length && !["room", "agent_room"].includes(conversation.mode));
  const rows = homeConversations.length ? [] : [el("p", { class: "sidebar-empty" }, "Your conversations will appear here.")];
  const byId = new Map(homeConversations.map(conversation => [conversation.id, conversation]));
  const add = (conversation, thread = null) => {
    const active = conversation.id === state.currentId;
    const signature = JSON.stringify([conversation.title, conversation.name, active, Boolean(thread), leads.mark(conversation.id, thread)]);
    let known = conversationRows.get(conversation.id);
    if (known?.signature !== signature) {
      const item = conversationButton(conversation, active, () => openConversation(conversation.id, true));
      leads.decorate(item, conversation.id, thread);
      const row = el("div", { class: "conversation-row", "data-key": String(conversation.id) }, item);
      if (!thread) row.append(conversationActions(conversation, row));  // A thread keeps the name its lead gave it.
      known = { signature, row };
      conversationRows.set(conversation.id, known);
    }
    rows.push(known.row);
  };
  for (const conversation of homeConversations) {
    const lead = leads.thread(conversation.id)?.lead_id;
    if (lead && !arc.is(lead)) continue;  // Listed under its lead chat. Arc's own row is above the list.
    add(conversation);
    for (const thread of leads.expanded(conversation.id, state.currentId)) {
      const own = byId.get(thread.conversation_id);
      if (own) add(own, thread);
    }
  }
  const shown = [...ui.convList.children];
  if (rows.length !== shown.length || rows.some((row, index) => row.dataset.key !== shown[index].dataset.key)) playListMoves(sameList);
  placeChildren(ui.convList, rows);
  if (conversationRows.size > rows.length) {
    const kept = new Set(rows.map(row => row.dataset.key));
    for (const id of conversationRows.keys()) if (!kept.has(String(id))) conversationRows.delete(id);
  }
}
const conversationRows = new Map();  // Rows of the Home list, kept while they look the same.
/** Call before the list changes: its rows then glide from where they are now to their new places. */
function playListMoves(sameList) {
  if (!sameList) return;
  const listKey = node => node.dataset?.key;
  const before = motion.measure(ui.convList.querySelectorAll("[data-key]"), listKey);
  queueMicrotask(() => motion.playMoves(before, ui.convList.querySelectorAll("[data-key]"), listKey));
}
/** Makes these nodes the children of `parent` and leaves alone what is in its place already. */
function placeChildren(parent, nodes) {
  const wanted = new Set(nodes);
  for (const child of [...parent.children]) if (!wanted.has(child)) child.remove();
  let at = parent.firstElementChild;
  for (const node of nodes) {
    if (node === at) at = at.nextElementSibling;
    else parent.insertBefore(node, at);
  }
}
function conversationActions(conversation, row) {
  const rename = el("button", { class: "conversation-action", type: "button", title: "Rename", "aria-label": `Rename ${conversation.title}` }, icon("pencil", 13));
  rename.addEventListener("click", () => renameConversation(conversation, row));
  const archive = el("button", { class: "conversation-action", type: "button", title: "Archive", "aria-label": `Archive ${conversation.title}` }, icon("archive", 13));
  archive.addEventListener("click", () => void archiveConversation(conversation));
  return el("div", { class: "conversation-actions" }, rename, leads.leads(conversation.id) ? null : archive);
}
function renameConversation(conversation, row) {
  const input = el("input", { class: "conversation-rename", value: conversation.title, maxlength: "300", "aria-label": "Conversation name" });
  conversationRows.delete(conversation.id);
  state.renaming = true;  // The list is not redrawn under someone who types in it.
  const close = async save => {
    if (!state.renaming) return;
    state.renaming = false;
    const title = input.value.trim();
    if (save && title && title !== conversation.title) {
      try {
        await api.changeConversation(conversation.id, { title });
        state.conversations = state.conversations.map(item => item.id === conversation.id ? { ...item, title } : item);
        if (state.currentId === conversation.id) ui.currentTitle.textContent = title;
      } catch (error) { showNotice(`Could not rename the conversation: ${error.message}`); }
    }
    state.conversationRenderKey = ""; renderConversations();
  };
  input.addEventListener("keydown", event => {
    if (event.isComposing) return;
    if (event.key === "Enter") void close(true);
    else if (event.key === "Escape") void close(false);
  });
  input.addEventListener("blur", () => void close(true));
  row.replaceChildren(input); input.focus(); input.select();
}
async function archiveConversation(conversation) {
  if (goals.open(conversation.id)) { showNotice("A goal in this conversation is still open. Stop it first.", "info"); return; }
  const isCurrent = state.currentId === conversation.id;
  if (isCurrent && (state.busy || state.sending)) return;
  try {
    await api.changeConversation(conversation.id, { archived: true });
    state.conversations = state.conversations.filter(item => item.id !== conversation.id);
    renderConversations();
    if (isCurrent) await createConversation();
    showNotice(`Archived "${conversation.title}".`, "info");
    const undo = el("button", { class: "text-action", type: "button" }, "Undo");
    undo.addEventListener("click", async () => {
      clearNotice();
      try { await api.changeConversation(conversation.id, { archived: false }); await openConversation(conversation.id, true); await syncWorkspace(true); }
      catch (error) { showNotice(`Could not bring the conversation back: ${error.message}`); }
    });
    ui.notice.append(" ", undo);
  } catch (error) { showNotice(`Could not archive the conversation: ${error.message}`); }
}
function conversationAgents(conversation) { return Array.isArray(conversation?.agents) ? conversation.agents : []; }
function isAgentConversation(conversation) { return conversationAgents(conversation).length > 0 || ["room", "agent_room"].includes(conversation?.mode); }
function historicalAgentNames() {
  const legacyRooms = state.conversations.some(conversation => !conversationAgents(conversation).length && ["room", "agent_room"].includes(conversation.mode)) ? ["Agent Room"] : [];
  return [...new Set([...state.agents.map(agent => agent.name), ...state.conversations.flatMap(conversationAgents), ...legacyRooms])].sort((a, b) => a.localeCompare(b));
}
function renderAgentSidebar() {
  if (state.agentsLoading) { ui.convList.append(el("p", { class: "sidebar-empty" }, "Loading agent profiles…")); return; }
  if (state.agentsError) ui.convList.append(el("p", { class: "agent-error" }, `Agent profiles are unavailable: ${state.agentsError}`));
  const formState = state.agentForm;
  const create = el("details", { class: "agent-create" }, el("summary", {}, icon("plus", 14), formState.editingName ? `Editing ${formState.editingName}` : "Create an agent"));
  create.open = Boolean(formState.open);
  create.addEventListener("toggle", () => { state.agentForm.open = create.open; });
  const form = el("form", { class: "agent-form" });
  const name = el("input", { name: "name", required: true, pattern: "[A-Za-z0-9_\\-]{1,60}", maxlength: "60", placeholder: "Name (letters, numbers, _ or -)", "aria-label": "Agent name" });
  const instructions = el("textarea", { name: "instructions", rows: "3", maxlength: "4000", placeholder: "What should this agent focus on?", "aria-label": "Agent instructions" });
  const provider = el("input", { name: "provider", maxlength: "100", placeholder: "Provider (optional)", "aria-label": "Agent provider" });
  const model = el("input", { name: "model", maxlength: "300", placeholder: "Model (optional)", "aria-label": "Agent model" });
  const sourceRow = el("div", { class: "agent-source-row" });
  const gmail = el("input", { type: "checkbox", name: "gmail" }); const github = el("input", { type: "checkbox", name: "github" });
  sourceRow.append(el("label", {}, gmail, " Gmail"), el("label", {}, github, " GitHub"));
  const interval = el("input", { name: "scan_interval_minutes", type: "number", min: "0", max: "1440", step: "1", value: "0", "aria-label": "Scan interval in minutes; zero pauses scanning" });
  const readOnly = el("input", { type: "checkbox", name: "read_only" });
  name.title = "Letters, numbers, _ or -";
  name.addEventListener("input", () => { if (/\s/.test(name.value.trimEnd())) name.value = name.value.replace(/\s+/g, "-"); });
  name.value = formState.name; name.disabled = Boolean(formState.editingName);
  instructions.value = formState.instructions; provider.value = formState.provider; model.value = formState.model;
  gmail.checked = formState.gmail; github.checked = formState.github; interval.value = formState.interval || "0";
  readOnly.checked = Boolean(formState.readOnly);
  const feedback = el("p", { class: "agent-form-feedback", role: "status" }, formState.feedback);
  const save = el("button", { class: "small-primary", type: "submit" }, "Save agent");
  const cancel = el("button", { class: "agent-form-cancel", type: "button" }, "Cancel");
  cancel.addEventListener("click", () => {
    state.agentForm = { open: false, editingName: "", name: "", instructions: "", provider: "", model: "", gmail: false, github: false, interval: "0", config: null, feedback: "" };
    state.conversationRenderKey = ""; renderConversations(); ui.convList.querySelector(".agent-create summary")?.focus();
  });
  if (formState.editingName) save.textContent = "Save changes";
  if (state.agentFormBusy) save.disabled = true;
  const remove = formState.editingName ? el("button", { class: "agent-form-cancel agent-form-delete", type: "button" }, "Delete") : null;
  if (remove && state.agentFormBusy) remove.disabled = true;
  remove?.addEventListener("click", async () => {
    if (state.agentFormBusy || !confirm(`Delete the agent profile ${formState.editingName}? Its past chats stay in history.`)) return;
    remove.disabled = true; save.disabled = true; cancel.disabled = true; state.agentFormBusy = true;
    try {
      await api.deleteAgent(formState.editingName);
      state.agentFormBusy = false;  // Done before the sidebar redraws, so the new form starts enabled.
      state.agentForm = { open: false, editingName: "", name: "", instructions: "", provider: "", model: "", gmail: false, github: false, interval: "0", readOnly: false, config: null, feedback: "" };
      state.agentsLoaded = false; await loadAgents(); showNotice("Agent profile deleted.", "info");
    } catch (error) { feedback.textContent = `Could not delete agent: ${error.message}`; remove.disabled = save.disabled = cancel.disabled = false; }
    finally {
      state.agentFormBusy = false;
      if (!form.isConnected) { state.conversationRenderKey = ""; renderConversations(); }
    }
  });
  form.append(name, instructions, provider, model, el("label", { class: "agent-readonly" }, readOnly, "Read-only: never edit files"), el("fieldset", { class: "agent-source-fieldset" }, el("legend", {}, "Read-only sources"), sourceRow), el("label", { class: "agent-interval" }, el("span", {}, "Scan interval · 0 pauses"), interval), feedback, el("div", { class: "agent-form-actions" }, remove, cancel, save));
  const rememberProfileFields = () => {
    Object.assign(state.agentForm, { name: name.value, instructions: instructions.value, provider: provider.value, model: model.value, gmail: gmail.checked, github: github.checked, interval: interval.value, readOnly: readOnly.checked });
  };
  form.addEventListener("input", rememberProfileFields); form.addEventListener("change", rememberProfileFields);
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (!name.value.trim()) return;
    const scanInterval = Number(interval.value || 0);
    if (scanInterval !== 0 && (!Number.isInteger(scanInterval) || scanInterval < 15 || scanInterval > 1440)) { feedback.textContent = formState.feedback = "Use 0 to pause, or a whole number from 15 to 1440 minutes."; return; }
    const sources = [gmail.checked ? "gmail" : null, github.checked ? "github" : null].filter(Boolean);
    if (scanInterval > 0 && !sources.length) { feedback.textContent = formState.feedback = "Choose Gmail or GitHub before enabling scheduled scans."; return; }
    if (state.agentFormBusy) return;  // A save or delete is already in flight, even from an earlier form.
    state.agentFormBusy = true;
    save.disabled = true; cancel.disabled = true; if (remove) remove.disabled = true;
    feedback.textContent = "Saving agent…"; formState.feedback = feedback.textContent;
    try {
      const config = { ...(formState.config ?? {}), sources, scan_interval_minutes: scanInterval };
      config.instructions = instructions.value.trim() || null;
      config.provider = provider.value.trim() || null;
      config.model = model.value.trim() || null;
      config.allow_writes = !readOnly.checked;
      const saveName = formState.editingName || name.value.trim();
      await api.saveAgent(saveName, config);
      state.agentFormBusy = false;
      state.agentForm = { open: false, editingName: "", name: "", instructions: "", provider: "", model: "", gmail: false, github: false, interval: "0", config: null, feedback: "" };
      state.agentsLoaded = false; state.agentsError = ""; await loadAgents();
      if (!formState.editingName && !state.currentId) { state.selectedAgents.add(saveName); state.conversationRenderKey = ""; renderConversations(); renderMessages(); }
      showNotice(`Agent ${saveName} saved.`, "info");
    } catch (error) { feedback.textContent = `Could not save agent: ${error.message}`; formState.feedback = feedback.textContent; }
    finally {
      state.agentFormBusy = false; save.disabled = false; cancel.disabled = false; if (remove) remove.disabled = false;
      if (!form.isConnected) { state.conversationRenderKey = ""; renderConversations(); }  // Redrawn meanwhile.
    }
  });
  create.append(form); ui.convList.append(create);
  const names = historicalAgentNames();
  if (!names.length && !state.agentsError) ui.convList.append(el("p", { class: "sidebar-empty" }, "Create an agent profile to begin."));
  for (const agentName of names) {
    const agent = state.agents.find(item => item.name === agentName);
    const saved = Boolean(agent);
    const section = el("section", { class: `agent-sidebar-card ${saved ? "" : "is-legacy"}` });
    const head = el("div", { class: "agent-sidebar-head" });
    const select = el("input", { type: "checkbox", checked: state.selectedAgents.has(agentName) && saved, disabled: !saved, "aria-label": `Select ${agentName} for a new chat` });
    select.addEventListener("change", () => { if (select.checked) state.selectedAgents.add(agentName); else state.selectedAgents.delete(agentName); syncAgentActions(); renderMessages(); });
    const nameButton = el("button", { class: "agent-name-button", type: "button", "aria-expanded": String(state.expandedAgent === agentName), "data-agent-name": agentName }, el("span", { class: "duet-mark small" }, ...Array.from({ length: 7 }, (_, index) => el("i", { style: `--dot:${index}` }))), el("span", {}, agentName));
    nameButton.addEventListener("click", () => { state.expandedAgent = state.expandedAgent === agentName ? "" : agentName; renderConversations(); ui.convList.querySelectorAll(".agent-name-button").forEach(button => { if (button.dataset.agentName === agentName) button.focus({ preventScroll: true }); }); });
    head.append(select, nameButton, saved ? el("button", { class: "agent-edit", type: "button", "aria-label": `Edit ${agentName}` }, "Edit") : el("span", { class: "agent-legacy-label" }, "History"));
    section.append(head);
    if (saved) {
      const sources = state.agentSources;
      const monitor = agent.monitor;
      const watches = Boolean(agent.config?.sources?.length);  // Says nothing about mail and GitHub to someone who uses neither.
      const monitorFallback = Number(agent.config?.scan_interval_minutes ?? 0) === 0 ? "Scanning paused." : "Monitoring status unavailable from this server.";
      if (watches) section.append(el("p", { class: "agent-monitor" }, monitor ? `${monitor.status || "Monitor"}${monitor.last_checked_at ? ` · checked ${formatDate(monitor.last_checked_at)}` : ""}${monitor.error ? ` · ${monitor.error}` : ""}` : monitorFallback));
      if (watches) section.append(el("p", { class: "agent-connections" }, `Gmail ${typeof sources.gmail === "boolean" ? sources.gmail ? "available" : "unavailable" : "availability unknown"} · GitHub ${typeof sources.github === "boolean" ? sources.github ? "available" : "unavailable" : "availability unknown"}`));
      head.querySelector(".agent-edit").addEventListener("click", () => {
        const configuredSources = Array.isArray(agent.config?.sources) ? agent.config.sources : [];
        state.agentForm = { open: true, editingName: agentName, name: agentName, instructions: agent.config?.instructions ?? "", provider: agent.config?.provider ?? "", model: agent.config?.model ?? "", gmail: configuredSources.includes("gmail"), github: configuredSources.includes("github"), interval: String(agent.config?.scan_interval_minutes ?? 0), readOnly: agent.config?.allow_writes === false, config: { ...agent.config }, feedback: "" };
        state.conversationRenderKey = ""; renderConversations();
        const editForm = ui.convList.querySelector(".agent-form");
        editForm?.scrollIntoView({ block: "nearest", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
        editForm?.querySelector("textarea")?.focus({ preventScroll: true });
      });
    }
    if (state.expandedAgent === agentName) {
      const history = state.conversations.filter(conversation => conversationAgents(conversation).includes(agentName) || agentName === "Agent Room" && !conversationAgents(conversation).length && ["room", "agent_room"].includes(conversation.mode));
      if (!history.length) section.append(el("p", { class: "agent-history-empty" }, "No chats with this agent yet."));
      for (const conversation of history) section.append(conversationButton(conversation, conversation.id === state.currentId, () => openConversation(conversation.id, true)));
    }
    ui.convList.append(section);
  }
  syncAgentActions();
}
function syncAgentActions() {
  if (state.view !== "agents") return;
  const count = state.selectedAgents.size;
  ui.newChat.querySelector("span").textContent = count > 1 ? `New group chat · ${count}` : count === 1 ? "New agent chat" : "New chat";
  ui.newChat.querySelector("kbd").hidden = true;
  ui.sidebarHeading.textContent = count > 1 ? "SELECTED PROFILES" : "AGENT HISTORY";
}
async function loadAgents({ refresh = false } = {}) {
  if (state.agentsLoading || state.agentsRefreshing) return;
  if (refresh) state.agentsRefreshing = true;
  else { state.agentsLoading = true; renderConversations(); }
  try {
    const data = await api.agents(); state.agents = data.agents; state.agentSources = data.sources; state.agentsLoaded = true; state.agentsError = "";
    state.lastAgentRefresh = Date.now();
    const current = state.conversations.find(item => item.id === state.currentId);
    if (current) state.selectedAgents = new Set(conversationAgents(current).filter(name => state.agents.some(agent => agent.name === name)));
  } catch (error) { state.agentsError = error.message; }
  finally { state.agentsLoading = false; state.agentsRefreshing = false; renderConversations(); if (state.view === "agents") renderMessages(); }
}
function setView(view, userInitiated = false) {
  if (state.sending || state.busy) { showNotice("Wait for the current action to finish before switching views."); return; }
  const nextView = view === "agents" ? "agents" : "home";
  if (nextView === state.view) return;
  leaveRun();
  rememberDraft();
  if (nextView !== state.view) state.navigationToken += 1;
  if (state.currentId) state.currentByView[state.view] = state.currentId;
  state.view = nextView;
  messageMotion.direction = nextView === "agents" ? 1 : -1;
  try { localStorage.setItem("horizon:view", state.view); } catch { /* Local view preference is optional. */ }
  root.dataset.view = state.view;
  for (const [button, key] of [[ui.homeMode, "home"], [ui.agentsMode, "agents"]]) {
    button.classList.toggle("is-active", state.view === key); button.setAttribute("aria-checked", String(state.view === key));
    button.tabIndex = state.view === key ? 0 : -1;
  }
  ui.newChat.querySelector("span").textContent = state.view === "home" ? "New conversation" : "New chat";
  ui.newChat.querySelector("kbd").hidden = state.view === "agents";
  ui.textarea.placeholder = state.view === "agents" ? "Message an agent or group…" : "Ask anything, or bring an idea to explore…";
  ui.textarea.setAttribute("aria-label", state.view === "agents" ? "Message an agent or group" : "Message Horizon");
  ui.sidebarHeading.textContent = state.view === "home" ? "RECENT" : "AGENT HISTORY";
  const active = state.conversations.find(item => item.id === state.currentId);
  let restoreId = active ? null : state.currentByView[state.view];
  if (active && (state.view === "agents" ? !isAgentConversation(active) : isAgentConversation(active))) {
    state.currentId = null; state.currentAgents = []; state.messages = []; state.messageNodeCache.clear(); state.mode = "chat"; state.latestRun = null; state.completedRun = null; state.activity = null; state.activityHistory = []; state.activityRunId = null; state.activityConversationId = null;
    state.roomAgents = []; tasks.load(null);
    restoreId = state.currentByView[state.view];
  }
  restoreDraft();
  ui.currentTitle.textContent = state.view === "agents" && !state.currentId ? "Agents" : state.conversations.find(item => item.id === state.currentId)?.title || "New conversation";
  renderConversations(); renderMessages({ scrollToBottom: true }); renderActivity();
  if (state.view === "agents" && !state.agentsLoaded) void loadAgents();
  const restore = state.conversations.find(item => item.id === restoreId && (state.view === "agents" ? isAgentConversation(item) : !isAgentConversation(item)));
  if (restore) void openConversation(restore.id, userInitiated);
  if (userInitiated && window.innerWidth <= 760) setSidebarOpen(false);
}
function renderMessages({ scrollToBottom = false } = {}) {
  if (!state.historyButton) {
    state.historyButton = el("button", { class: "history-load-more", type: "button", hidden: true }, "Load earlier messages");
    state.historyButton.addEventListener("click", loadOlderMessages);
    state.messageListNode = el("div", { class: "message-list" });
    ui.thread.append(state.historyButton, state.messageListNode);
  }
  state.historyButton.hidden = !state.messages.length || !(state.messageWindowStart > 0 || state.historyHasMore);
  state.historyButton.disabled = state.historyLoading;
  state.historyButton.textContent = state.historyLoading ? "Loading earlier messages…" : "Load earlier messages";
  const desired = [];
  const entering = [];
  const sameThread = messageMotion.thread === `${state.view}:${state.currentId ?? ""}`;
  if (!sameThread) { messageMotion.thread = `${state.view}:${state.currentId ?? ""}`; messageMotion.seen = new Set(); }
  if (!state.messages.length) {
    state.messageWindowStart = 0;
    if (!state.messageNodeCache.has("__empty__")) {
      state.messageNodeCache.set("__empty__", emptyState(value => { ui.textarea.value = value; ui.textarea.focus(); autoSize(); }));
    }
    if (state.view === "agents") {
      const intro = el("section", { class: "agents-empty", "aria-labelledby": "agents-empty-title" },
        el("span", { class: "duet-mark large", "aria-hidden": "true" }, ...Array.from({ length: 7 }, (_, index) => el("i", { style: `--dot:${index}` }))),
        el("h1", { id: "agents-empty-title" }, "Chat with your agents"),
        el("p", {}, state.selectedAgents.size ? `${[...state.selectedAgents].join(" · ")} selected. Your new chat will keep these profiles together.` : "Choose an agent for a focused chat, or select several profiles to start a group."));
      const choices = el("div", { class: "agents-empty-choices" });
      (state.currentId ? [] : state.agents.filter(agent => !state.selectedAgents.has(agent.name)).slice(0, 4)).forEach(agent => {
        const choose = el("button", { type: "button", class: "agent-choice" }, el("span", { class: "duet-mark small", "aria-hidden": "true" }, ...Array.from({ length: 7 }, (_, index) => el("i", { style: `--dot:${index}` }))), agent.name, icon("arrow", 14));
        choose.addEventListener("click", () => { state.selectedAgents.add(agent.name); renderConversations(); renderMessages(); }); choices.append(choose);
      });
      intro.append(choices); desired.push(intro);
    } else if (arc.is(state.currentId)) {
      if (!state.messageNodeCache.has("__arc__")) state.messageNodeCache.set("__arc__", arc.empty(value => { ui.textarea.value = value; ui.textarea.focus(); autoSize(); }));
      desired.push(state.messageNodeCache.get("__arc__"));
    } else if (goals.open(state.currentId)) {
      if (!state.messageNodeCache.has("__goal__")) state.messageNodeCache.set("__goal__", activityCard("Planning your goal", "The first step shows up here in a moment."));
      desired.push(state.messageNodeCache.get("__goal__"));
    } else desired.push(state.messageNodeCache.get("__empty__"));
  } else {
    const start = state.messageWindowStart;
    const visible = normalizeMessages(state.messages.slice(start));
    visible.forEach((message, index) => {
      const key = String(message.id ?? `${message.role}:${start + index}`);
      const signature = JSON.stringify(message);
      let cached = state.messageNodeCache.get(key);
      const fresh = !cached;
      if (!cached || cached.signature !== signature) {
        cached = { signature, node: messageNode(message, arc.is(state.currentId) ? "Arc" : undefined) };
        state.messageNodeCache.set(key, cached);
      }
      // Animate only messages that arrive while this thread is open, once each: the optimistic
      // copy of your message and its saved copy count as one.
      const identity = `${message.role}:${message.role === "tool_activity" ? key : message.content}`;
      if (fresh && sameThread && messageMotion.ready && !messageMotion.seen.has(identity)) entering.push(cached.node);
      messageMotion.seen.add(identity);
      desired.push(cached.node);
    });
  }
  placeChildren(state.messageListNode, desired);
  if (scrollToBottom) ui.scroll.scrollTop = ui.scroll.scrollHeight;
  const listTail = [...state.messageListNode.children].slice(-entering.length);
  const atTail = entering.every(node => listTail.includes(node));
  if (entering.length && atTail && entering.length <= 4) entering.forEach(motion.enterMessage);
  else if (state.messages.length && (!sameThread || (entering.length > 4 && atTail))) motion.swapIn(state.messageListNode, messageMotion.direction);
  messageMotion.direction = 0;
  messageMotion.ready = true;
  syncLatestMessage();
  syncJumpButton();
}
// The newest assistant message wears a gentle glow while it streams and for a few seconds after it lands.
const latestMark = { key: "", at: 0, timer: 0, row: null };
function syncLatestMessage() {
  const last = state.messages[state.messages.length - 1];
  const lastRow = state.messageListNode?.lastElementChild;
  const isLastAssistant = last && last.role !== "user" && last.role !== "tool_activity"
    && lastRow?.classList.contains("assistant-message") && !lastRow.querySelector(".tool-history");
  const key = isLastAssistant ? `${last.id}:${String(last.content ?? "").length}` : "";
  if (key && key !== latestMark.key) latestMark.at = Date.now();
  latestMark.key = key;
  const fresh = Boolean(key) && (state.running || Date.now() - latestMark.at < 6000);
  if (latestMark.row && (latestMark.row !== lastRow || !fresh)) latestMark.row.classList.remove("is-latest");
  latestMark.row = fresh ? lastRow : null;
  latestMark.row?.classList.add("is-latest");
  clearTimeout(latestMark.timer);
  if (fresh && !state.running) latestMark.timer = setTimeout(syncLatestMessage, 6100 - (Date.now() - latestMark.at));
}
function syncJumpButton() {
  const far = state.messages.length > 0 && ui.scroll.scrollHeight - ui.scroll.scrollTop - ui.scroll.clientHeight > 240;
  motion.presence(ui.jumpButton, far, { from: "translateY(12px) scale(.85)" });
}
function nearMessageBottom() { return ui.scroll.scrollHeight - ui.scroll.scrollTop - ui.scroll.clientHeight < 100; }
async function syncPersistedConversation(conversationId) {
  const known = new Set(state.messages.map(message => String(message.id))
    .filter(id => id && !id.startsWith("local-")));
  const latest = await api.conversation(conversationId, { messageLimit: MESSAGE_PAGE_SIZE });
  const pages = [latest.messages];
  let page = latest;
  let overlaps = page.messages.some(message => known.has(String(message.id)));
  while (known.size && !overlaps && page.hasMoreMessages && page.nextMessageBefore) {
    page = await api.conversation(conversationId, {
      messageLimit: MESSAGE_PAGE_SIZE, before: page.nextMessageBefore,
    });
    if (!page.messages.length) break;
    pages.unshift(page.messages);
    overlaps = page.messages.some(message => known.has(String(message.id)));
  }
  return { ...latest, messages: pages.flat() };
}
function mergePersistedMessages(incoming) {
  const merged = [...state.messages];
  const indexes = new Map(merged.map((message, index) => [String(message.id), index]));
  for (const message of incoming) {
    const id = message.id == null ? null : String(message.id);
    if (id && indexes.has(id)) {
      const index = indexes.get(id);
      if (JSON.stringify(merged[index]) !== JSON.stringify(message)) merged[index] = message;
      continue;
    }
    const optimistic = message.role === "user"
      ? merged.findIndex(item => String(item.id).startsWith("local-") && item.role === "user" && item.content === message.content)
      : -1;
    if (optimistic >= 0) {
      merged[optimistic] = message;
      if (id) indexes.set(id, optimistic);
    } else {
      merged.push(message);
      if (id) indexes.set(id, merged.length - 1);
    }
  }
  state.messages = merged;
}
async function loadOlderMessages() {
  if (state.historyLoading || !state.currentId) return;
  const conversationId = state.currentId;
  const navigationToken = state.navigationToken;
  const previousHeight = ui.scroll.scrollHeight;
  const previousTop = ui.scroll.scrollTop;
  const olderStart = Math.max(0, state.messageWindowStart - MESSAGE_PAGE_SIZE);
  if (olderStart < state.messageWindowStart) {
    state.messageWindowStart = olderStart;
    renderMessages();
    ui.scroll.scrollTop = previousTop + (ui.scroll.scrollHeight - previousHeight);
    return;
  }
  if (!state.historyHasMore) return;
  state.historyLoading = true;
  renderMessages();
  try {
    const page = await api.conversation(conversationId, { messageLimit: MESSAGE_PAGE_SIZE, before: state.historyBefore });
    if (conversationId !== state.currentId || navigationToken !== state.navigationToken) return;
    if (page.messages.length) {
      const existing = new Set(state.messages.map(message => String(message.id)));
      state.messages = [...page.messages.filter(message => !existing.has(String(message.id))), ...state.messages];
      state.historyBefore = page.nextMessageBefore ?? page.messages[0]?.id ?? state.historyBefore;
      state.historyHasMore = page.hasMoreMessages;
      state.messageWindowStart = 0;
      state.loadedOlderPages += 1;
    } else state.historyHasMore = false;
    renderMessages();
    ui.scroll.scrollTop = previousTop + (ui.scroll.scrollHeight - previousHeight);
  } catch (error) {
    showNotice(`Could not load earlier messages: ${error.message}`);
  } finally {
    if (conversationId === state.currentId && navigationToken === state.navigationToken) {
      state.historyLoading = false;
      renderMessages();
    }
  }
}
function activityCard(title, detail = "", status = "working") {
  const card = el("div", { class: `activity-card ${status}` });
  const spinner = status === "working" ? el("span", { class: "activity-spinner", "aria-hidden": "true" }) : icon(status === "done" ? "check" : "spark", 15);
  card.append(spinner, el("div", { class: "activity-copy" }, el("span", { class: "activity-title" }, title), detail ? el("span", { class: "activity-detail" }, detail) : null));
  return card;
}
function setRunActivity(next) {
  state.activity = next;
}
function upsertActivityStep(id, changes) {
  if (!id) return;
  const index = state.activityHistory.findIndex(item => item.id === id);
  if (index < 0) state.activityHistory.push({ id, ...changes });
  else state.activityHistory[index] = { ...state.activityHistory[index], ...changes };
  const active = state.activityHistory.filter(item => item.status === "working");
  const finished = state.activityHistory.filter(item => item.status !== "working").slice(-4);
  state.activityHistory = [...finished, ...active];
}
function finishActiveActivitySteps(status, suffix = "") {
  state.activityHistory = state.activityHistory.map(item => item.status === "working" ? {
    ...item, status, title: item.title.replace(/ · in progress$/, ""), detail: [item.detail, suffix].filter(Boolean).join(" · "),
  } : item);
}
function finishRoomAgents(status) {
  state.roomAgents = state.roomAgents.map(agent => agent.state === "Finished"
    ? agent : { ...agent, state: status });
}
function commandOutcomeFrom(result, tool) {
  if (result && typeof result === "object") {
    if (result.error || result.timed_out === true) return "failed";
    if (typeof result.returncode === "number") {
      if (result.returncode !== 0) return "failed";
      // A verification exit status counts as done only when the harness confirmed the command completed.
      return tool === "run_verification" && result.command_completed !== true ? "unknown" : "done";
    }
  }
  return "unknown";
}
async function recoverToolOutcome(runId, conversationId, stepId, activityId, tool) {
  try {
    const steps = (await api.runSteps(runId)).filter(item => item.name === tool);
    const step = stepId ? steps.find(item => item.id === stepId) : steps.length === 1 ? steps[0] : null;
    if (!step || state.activityRunId !== runId || state.currentId !== conversationId) return;
    const status = step.status === "succeeded" ? "done" : step.status === "failed" ? "failed" : "unknown";
    upsertActivityStep(activityId, {
      title: status === "unknown" ? `${tool} outcome unknown` : status === "failed" ? `${tool} failed` : `${tool} complete`,
      detail: status === "unknown" ? "Saved command receipt does not contain a final outcome" :
        status === "failed" ? "Saved command receipt records a failure" : "Saved command receipt records success",
      status,
    });
    renderActivity();
  } catch { /* Keep the outcome unknown when the saved receipt is unavailable. */ }
}
function resetRunActivityFor(runId, conversationId = state.currentId) {
  if (state.activityRunId !== runId || state.activityConversationId !== conversationId) {
    if (runId) state.runGeneration += 1;
    state.runEventCursor = 0;
    state.activityHistory = [];
    state.activity = null;
    state.completedRun = null;
    state.roomAgents = [];
  }
  state.activityRunId = runId;
  state.activityConversationId = conversationId;
}
/** Whether the newest request took enough work to learn from. Asking how a run went after "thanks" or one renamed file only
 * gets in the way, and a lead chat's work is done in its threads. */
function wasWork() {
  if (leads.leads(state.currentId)) return false;
  const asked = state.messages.findLastIndex(message => message.role === "user");
  return normalizeMessages(state.messages.slice(asked + 1)).filter(message => message.role === "tool_activity").length >= 3;
}
function renderActivity() {
  const keepActivityInView = (state.running || state.sending || state.busy) && nearMessageBottom();
  const activityKey = JSON.stringify([state.roomAgents, state.activityHistory, state.activity, state.completedRun, Boolean(state.completedRun) && wasWork()]);
  if (activityKey !== state.activityRenderKey) {
    state.activityRenderKey = activityKey;
    const previousStatus = activityMotion.status;
    activityMotion.status = new Map();
    const track = (node, key, status) => {
      node.dataset.key = key; activityMotion.status.set(key, status);
      if (!previousStatus.has(key)) node.classList.add("is-entering");
      else if (previousStatus.get(key) !== status) queueMicrotask(() => motion.pop(node.firstElementChild));
      return node;
    };
    ui.activity.replaceChildren();
    if (state.roomAgents.length) {
      const room = el("section", { class: "room-discussion", "aria-label": "Agent Room discussion" });
      room.append(el("div", { class: "room-discussion-head" }, el("span", { class: "live-dot" }), el("span", {}, "AGENT ROOM"), el("span", { class: "room-count" }, `${state.roomAgents.length} agents`)));
      state.roomAgents.forEach(agent => {
        const row = el("div", { class: "room-agent" });
        row.append(el("span", { class: `agent-orb orb-${state.roomAgents.indexOf(agent) % 3}`, "aria-hidden": "true" }, agent.name.slice(0, 1)), el("div", {}, el("div", { class: "room-agent-name" }, agent.name), el("div", { class: "room-agent-state" }, agent.state || "Thinking through the request…")));
        room.append(track(row, `room:${agent.name}`, agent.state));
      });
      ui.activity.append(room);
    }
    if (state.activityHistory.length) {
      const history = el("div", { class: "activity-history", "aria-label": "Recent run activity" });
      state.activityHistory.forEach(item => {
        const card = activityCard(item.title, item.detail, item.status);
        history.append(track(card, `step:${item.id}`, item.status));
      });
      ui.activity.append(history);
    }
    if (state.activity) {
      const card = activityCard(state.activity.title, state.activity.detail, state.activity.status);
      if (state.activity.output) card.append(el("pre", { class: "tool-output" }, state.activity.output));
      ui.activity.append(track(card, "current", `${state.activity.title}:${state.activity.status}`));
    }
    if (state.completedRun && wasWork()) {
      const feedback = el("section", { class: "run-feedback" });
      feedback.append(el("p", {}, "Did this run solve your task? Marking it succeeded creates an editable skill draft. You decide separately whether to activate it."));
      if (state.completedRun.outcome) feedback.append(el("span", { class: "feedback-status" }, `Marked ${state.completedRun.outcome}${state.completedRun.outcome === "succeeded" ? " · skill draft created" : ""}`));
      else {
        const success = el("button", { class: "small-primary", type: "button" }, "Succeeded · create draft");
        const failure = el("button", { class: "text-action", type: "button" }, "Did not succeed");
        success.addEventListener("click", () => submitOutcome("succeeded")); failure.addEventListener("click", () => submitOutcome("failed"));
        feedback.append(success, failure);
      }
      ui.activity.append(track(feedback, "feedback", state.completedRun.outcome ?? ""));
    }
  }
  const thinking = state.running || state.sending;
  const working = state.activityHistory.findLast?.(item => item.status === "working") ?? state.activity;
  ui.thinkingLabel.textContent = thinking ? String(working?.title || "Thinking").replace(/ · in progress$/, "").replace(/…$/, "") : "Thinking";
  motion.presence(ui.thinking, thinking, { from: "translateY(12px) scale(.9)" });
  document.body.classList.toggle("is-thinking", thinking);
  // Thinking and working are different orb states: working means a tool is running right now.
  ui.thinking.classList.toggle("is-working", thinking && state.activityHistory.some(item => item.status === "working" && String(item.id).startsWith("tool:")));
  syncLatestMessage();
  motion.presence(ui.stopButton, state.running, { from: "translateY(8px) scale(.8)" });
  ui.sendButton.disabled = state.running || state.busy;
  // Keep the composer available during a run so users can draft their next message.
  // Sending remains disabled until the active run finishes.
  ui.textarea.disabled = false;
  if (keepActivityInView) ui.scroll.scrollTop = ui.scroll.scrollHeight;
  renderModelPicker();
}
function setContextOpen(open) {
  ui.context.classList.toggle("is-hidden", !open); ui.context.inert = !open; ui.context.setAttribute("aria-hidden", String(!open));
  document.body.classList.toggle("context-hidden", !open);
  const toggle = document.querySelector("#context-toggle"); toggle.setAttribute("aria-expanded", String(open)); toggle.setAttribute("aria-label", open ? "Hide context panel" : "Show context panel");
  ui.workspace.setAttribute("aria-expanded", String(open));
  if (open) {
    renderContext();
    if (state.contextTab === "files" && !state.filesLoaded) void loadFiles(state.filePath);
    else if (state.contextTab === "memory") void loadMemories();
    else if (state.contextTab === "skills" && !state.skillsLoaded) void loadSkills();
  }
}

function renderContext() {
  const tabs = { tasks: ui.tasksTab, files: ui.filesTab, memory: ui.memoriesTab, skills: ui.skillsTab };
  for (const [name, tab] of Object.entries(tabs)) {
    tab.classList.toggle("is-selected", name === state.contextTab);
    tab.setAttribute("aria-selected", String(name === state.contextTab));
    tab.tabIndex = name === state.contextTab ? 0 : -1;
  }
  ui.contextBody.setAttribute("aria-labelledby", tabs[state.contextTab].id);
  const order = Object.keys(tabs);
  const direction = contextMotion.tab && contextMotion.tab !== state.contextTab ? Math.sign(order.indexOf(state.contextTab) - order.indexOf(contextMotion.tab)) : null;
  contextMotion.tab = state.contextTab;
  requestAnimationFrame(() => motion.moveInk(ui.tabInk, tabs[state.contextTab]));
  if (direction !== null) queueMicrotask(() => motion.swapIn(ui.contextBody, direction));
  const focused = ui.contextBody.contains(document.activeElement) ? document.activeElement : null;
  ui.contextBody.replaceChildren();
  if (state.contextTab === "tasks") { arc.render(ui.contextBody); leads.render(ui.contextBody); goals.render(ui.contextBody); tasks.render(ui.contextBody, state.running || state.busy); }
  else if (state.contextTab === "skills") renderSkills();
  else if (state.contextTab === "files") renderFiles();
  else renderMemories();
  // A form that is kept between drawings keeps the cursor too.
  if (focused?.isConnected && document.activeElement !== focused) focused.focus({ preventScroll: true });
}
async function loadFiles(path = ".") {
  const requestId = ++state.fileRequest;
  state.filePath = path;
  ui.contextBody.replaceChildren(el("div", { class: "context-loading" }, el("span", { class: "activity-spinner" }), "Loading files…"));
  try {
    const files = await api.files(path);
    if (requestId !== state.fileRequest || path !== state.filePath || state.contextTab !== "files") return;
    state.files = files; state.filesLoaded = true; renderContext();
  } catch (error) {
    if (requestId === state.fileRequest && state.contextTab === "files") ui.contextBody.replaceChildren(el("p", { class: "context-error" }, `Could not load files: ${error.message}`));
  }
}
function renderFiles() {
  const heading = el("div", { class: "panel-subhead" });
  if (state.filePath !== ".") heading.append(el("button", { class: "back-button", type: "button", onclick: () => loadFiles(state.filePath.split("/").slice(0, -1).join("/") || "."), "aria-label": "Go to parent folder" }, icon("back", 15)));
  heading.append(el("span", { class: "path-label" }, state.filePath === "." ? "WORKSPACE FILES" : state.filePath));
  ui.contextBody.append(heading);
  if (!state.files.length) ui.contextBody.append(el("div", { class: "context-empty" }, el("span", { class: "context-empty-mark" }, icon("folder", 19)), el("p", {}, "No files here yet.")));
  const list = el("div", { class: "file-list" });
  state.files.forEach(file => {
    const isDir = file.type === "directory" || file.type === "dir" || file.type === "folder";
    const button = el("button", { class: "file-row", type: "button", onclick: () => isDir ? loadFiles(file.path) : previewFile(file.path), "aria-label": `${isDir ? "Open folder" : "Preview file"} ${file.name}` });
    button.append(el("span", { class: `file-type-icon ${isDir ? "is-folder" : ""}` }, icon(isDir ? "folder" : "file", 15)), el("span", { class: "file-name" }, file.name));
    if (isDir) button.append(icon("chevron", 14));
    list.append(button);
  });
  ui.contextBody.append(list);
  if (state.filePreview) {
    const preview = el("section", { class: "file-preview" });
    preview.append(el("div", { class: "preview-head" }, el("div", {}, el("span", { class: "eyebrow" }, "FILE PREVIEW"), el("strong", {}, state.filePreview.path)), el("button", { class: "icon-button", type: "button", onclick: () => { state.filePreview = null; renderContext(); }, "aria-label": "Close file preview" }, icon("close", 15))));
    preview.append(el("pre", { class: "preview-content" }, state.filePreview.content)); ui.contextBody.append(preview);
  }
}
async function previewFile(path) {
  try { state.filePreview = await api.fileContent(path); renderContext(); }
  catch (error) { showNotice(`Could not open ${path}: ${error.message}`); }
}
async function loadMemories(query = memoryQuery, { focusSearch = false } = {}) {
  if (state.contextTab !== "memory") return;
  const requestId = ++state.memoryRequest;
  memoryQuery = query;
  ui.contextBody.replaceChildren(el("div", { class: "context-loading" }, el("span", { class: "activity-spinner" }), "Loading memory…"));
  try {
    const [memories, repositories, documents, suggestions] = await Promise.all([
      api.memories(query), api.repositories().catch(() => null), Promise.all(memoryNames.map(name => api.memoryDocument(name))),
      api.suggestions("pending").catch(() => []),
    ]);
    memorySuggestions = suggestions;
    if (requestId !== state.memoryRequest || state.contextTab !== "memory") return;
    if (repositories) memoryRepositories = repositories.repositories;
    memoryDocuments = documents;
    state.memories = memories; renderContext();
    if (focusSearch && !ui.context.inert) {
      const search = ui.contextBody.querySelector('input[type="search"]');
      search.focus();
      search.setSelectionRange(search.value.length, search.value.length);
    }
  } catch (error) {
    if (requestId === state.memoryRequest && state.contextTab === "memory") ui.contextBody.replaceChildren(el("p", { class: "context-error" }, `Could not load memory: ${error.message}`));
  }
}
function renderSuggestions() {
  if (!memorySuggestions.length) return;
  ui.contextBody.append(el("div", { class: "memory-list-heading" }, "SUGGESTIONS · NEED YOUR OK"));
  for (const suggestion of memorySuggestions) {
    const card = el("article", { class: "memory-card suggestion-card" });
    const label = suggestion.kind === "memory_md" ? "Add to MEMORY.md (came up in several chats)" : "Idea after a run";
    const accept = suggestion.kind === "memory_md" ? el("button", { class: "text-action", type: "button" }, "Add to MEMORY.md") : null;
    const dismiss = el("button", { class: "text-action", type: "button" }, "Dismiss");
    const start = suggestion.kind === "improvement" ? el("button", { class: "small-primary", type: "button" }, "Have Horizon do it") : null;
    const sync = () => { for (const control of [accept, dismiss, start]) if (control) control.disabled = suggestionPending.has(suggestion.id); };
    const decide = async decision => {
      if (suggestionPending.has(suggestion.id)) return;
      suggestionPending.add(suggestion.id); sync();
      try {
        await (decision === "start" ? api.startSuggestion(suggestion.id) : api.decideSuggestion(suggestion.id, decision));
        memorySuggestions = memorySuggestions.filter(item => item.id !== suggestion.id);
        if (decision === "accept" && suggestion.kind === "memory_md") {
          memoryDocuments = await Promise.all(memoryNames.map(name => api.memoryDocument(name)));
          showNotice("Added to MEMORY.md. Start a new conversation to use it.", "info");
        }
        if (decision === "start") {
          void goals.sync().catch(() => {});
          showNotice("Horizon is working on it. Follow it in the Tasks panel.", "info");
        }
      } catch (error) {
        showNotice(`Could not update suggestion: ${error.message}`);
      } finally {
        suggestionPending.delete(suggestion.id);
        if (state.contextTab === "memory") renderContext();
      }
    };
    accept?.addEventListener("click", () => void decide("accept"));
    dismiss.addEventListener("click", () => void decide("dismiss"));
    start?.addEventListener("click", () => void decide("start"));
    card.append(el("div", { class: "memory-content is-rich" }, markdown(suggestion.text || "")),
      el("div", { class: "memory-meta" }, el("span", {}, label), suggestion.created_at ? el("time", {}, formatDate(suggestion.created_at)) : null),
      el("div", { class: "memory-form-actions" }, start, accept, dismiss));
    sync(); ui.contextBody.append(card);
  }
}
function renderMemories() {
  renderSuggestions();
  ui.contextBody.append(el("p", { class: "context-intro" }, "Edit short owner memory files. Changes apply when a new conversation first runs, not to existing snapshots."));
  for (const document of memoryDocuments) {
    const name = document.name;
    const form = el("form", { class: "memory-form" });
    const input = el("textarea", { rows: "4", maxlength: document.max_chars, "aria-label": name });
    input.value = memoryDrafts.get(name) ?? document.content;
    const save = el("button", { class: "small-primary", type: "submit" }, `Save ${name}`);
    const sync = () => { save.disabled = memorySaving.has(name) || !memoryDrafts.has(name); };
    input.addEventListener("input", () => {
      const current = memoryDocuments.find(doc => doc.name === name);
      if (input.value === current?.content) memoryDrafts.delete(name);
      else memoryDrafts.set(name, input.value);
      sync();
    });
    form.append(el("strong", {}, name), input, el("div", { class: "memory-form-actions" },
      el("span", { class: "memory-form-hint" }, name === "USER.md" ? "Your preferences and background" : "Durable facts and conventions"), save));
    form.addEventListener("submit", async event => {
      event.preventDefault();
      if (memorySaving.has(name) || !memoryDrafts.has(name)) return;
      const content = memoryDrafts.get(name);
      memorySaving.add(name); sync();
      try {
        const updated = await api.saveMemoryDocument(name, content);
        memoryDocuments = memoryDocuments.map(doc => doc.name === name ? updated : doc);
        if (memoryDrafts.get(name) === content) memoryDrafts.delete(name);
        showNotice(`Saved ${name}. Start a new conversation to use it.`, "info");
      } catch (error) { showNotice(`Could not save ${name}: ${error.message}`); }
      finally {
        memorySaving.delete(name);
        if (state.contextTab === "memory" && !save.isConnected) renderContext();
        sync();
      }
    });
    sync(); ui.contextBody.append(form);
  }
  const search = el("form", { class: "memory-search" });
  const searchInput = el("input", { type: "search", value: memoryQuery, placeholder: "Search what Horizon remembers", "aria-label": "Search memory history" });
  search.append(searchInput, el("button", { class: "text-action", type: "submit" }, "Search"));
  search.addEventListener("submit", event => { event.preventDefault(); void loadMemories(searchInput.value, { focusSearch: true }); });
  ui.contextBody.append(el("div", { class: "memory-list-heading" }, "SAVED FROM YOUR CHATS"), search);
  if (!state.memories.length) ui.contextBody.append(el("div", { class: "context-empty" }, el("span", { class: "context-empty-mark" }, icon("brain", 19)), el("p", {}, memoryQuery ? "Nothing matches." : "Nothing saved yet.")));
  const old = el("details", { class: "memory-old" });
  state.memories.forEach(memory => {
    const card = el("article", { class: "memory-card" });
    const content = el("p", { class: "memory-content" }, memory.content || "");
    const status = memory.effective_status || memory.status || (memory.superseded_by === "forgotten" ? "forgotten" : memory.superseded_by || memory.superseded ? "replaced" : memory.stale ? "stale" : "current");
    const repositoryName = memory.repository_id ? memory.repository_name || memoryRepositories?.find(repo => repo.id === memory.repository_id)?.path || "Registered repository" : null;
    const automatic = memory.source === "repository_verification";
    const source = automatic ? "Automatic verification" : "";
    const checked = automatic ? "Check ran" : "User check recorded";
    const meta = el("div", { class: "memory-meta" }, memory.kind && memory.kind !== "note" ? el("span", {}, memory.kind) : null, repositoryName ? el("span", {}, repositoryName) : null, memory.key ? el("span", {}, `Key: ${memory.key}`) : null, status !== "current" ? el("span", { class: `memory-status is-${status}` }, status) : null, memory.stale_reason ? el("span", { class: "memory-status is-stale" }, memory.stale_reason.replaceAll("_", " ")) : null, source ? el("span", { title: memory.provenance?.receipt_step_id }, automatic && memory.provenance ? `${source} · ${memory.provenance.outcome} · receipt ${String(memory.provenance.receipt_step_id).slice(0, 8)}` : source) : null, memory.repo_revision ? el("span", { title: memory.repo_revision }, `Revision ${memory.repo_revision.slice(0, 8)}`) : null, memory.checked_at ? el("span", {}, `${checked} ${formatDateTime(memory.checked_at)}`) : null, memory.expires_at ? el("span", {}, `Expires ${formatDateTime(memory.expires_at)}`) : null, memory.created_at ? el("time", {}, formatDate(memory.created_at)) : null);
    card.append(content, meta);
    if (memory.source === "auto" && !memory.superseded_by) card.append(el("div", { class: "memory-form-actions" }, forgetButton(memory)));
    (memory.superseded_by || memory.superseded ? old : ui.contextBody).append(card);
  });
  if (old.childElementCount) {
    old.prepend(el("summary", {}, `No longer used (${old.childElementCount})`));
    old.open = Boolean(memoryQuery);
    ui.contextBody.append(old);
  }
}
function forgetButton(memory) {
  const button = el("button", { class: "text-action", type: "button", "aria-label": `Forget: ${memory.content}` }, "Forget");
  button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      await api.forgetMemory(memory.id);
      state.memories = state.memories.map(item => item.id === memory.id ? { ...item, superseded_by: "forgotten", superseded: true } : item);
      memorySuggestions = memorySuggestions.filter(item => item.memory_id !== memory.id);
      const kept = memoryDocuments.find(doc => doc.content?.includes(memory.content));
      showNotice(kept ? `Forgotten here, but ${kept.name} still says it. Remove it there too.` : "Forgotten. New replies won't use it.", "info");
      if (state.contextTab === "memory") renderContext();
    } catch (error) { button.disabled = false; showNotice(`Could not forget this: ${error.message}`); }
  });
  return button;
}
async function submitOutcome(outcome) {
  const run = state.completedRun;
  if (!run || run.busy) return;
  run.busy = true; renderActivity();
  try {
    const result = await api.runOutcome(run.id, outcome);
    if (state.completedRun?.id !== run.id) return;
    state.completedRun = { ...run, outcome: result.episode?.outcome ?? outcome };
    state.skillsLoaded = false;
    if (result.episode) {
      state.episodes = state.episodes.map(episode => episode.id === result.episode.id ? { ...episode, ...result.episode } : episode);
      state.skillSourceEpisodes = state.skillSourceEpisodes.map(episode => episode.id === result.episode.id ? { ...episode, ...result.episode } : episode);
    }
    if (state.contextTab === "skills") await loadSkills(true);
    renderActivity();
  } catch (error) { showNotice(`Could not save run feedback: ${error.message}`); }
  finally { if (state.completedRun?.id === run.id) { state.completedRun.busy = false; renderActivity(); } }
}
/** What the automatic test found, in words, or null for a skill that carries no result. */
function skillTestResult(skill) {
  let gate = null;
  try { gate = JSON.parse(skill.gate || "null"); } catch { /* An unreadable record is shown as not tested. */ }
  if (!gate) return skill.status === "draft" ? { text: state.skillTesting === skill.id ? "Testing now…" : "Not tested yet. Horizon tests new skills while it is idle." } : null;
  const on = gate.target ? ` on ${gate.target}` : "";
  if (gate.decision === "forced") return { text: "Activated without passing its test." };
  if (gate.decision === "rejected") return { text: `Tested${on}: did not help. ${gate.reason}` };
  if (gate.decision === "inconclusive") return { text: `Tested${on}: ${gate.reason}` };
  if (!["passed", "activated"].includes(gate.decision) || !gate.comparison?.raw_after) return null;
  const { raw_before: before, raw_after: after, fixed = [], median_seconds_before: slow, median_seconds_after: fast } = gate.comparison;
  const details = [`${gate.with_skill_summary?.candidate_exposed ?? 0} attempts used it`];
  // Rules in the skill for other tasks were never tried, so say where it was used before it is approved.
  const tasks = Object.entries(gate.with_skill_summary?.by_task ?? {});
  const used = tasks.filter(([, row]) => row.candidate_exposed).map(([name]) => name);
  if (used.length < tasks.length) details.push(`used only on ${used.join(", ")}`);
  if (typeof gate.luck === "number") details.push(`${gate.luck < .01 ? "under 1" : Math.round(gate.luck * 100)}% chance this is luck`);
  if (slow && fast) details.push(`${Math.round(slow)}s → ${Math.round(fast)}s per task`);
  return { passed: gate.decision === "passed", text: `Tested${on}: passes ${before[0]} → ${after[0]} of ${after[1]} attempts.`,
    details: details.join(" · "), better: fixed.join(", "), worse: [...(gate.regressed ?? []), ...(gate.slipped ?? [])].join(", ") };
}
async function syncSkillTests() {
  if (document.hidden) return;
  const { waiting, testing } = await api.skillTests();
  const count = ui.skillsTab.querySelector(".tab-count");
  count.hidden = !waiting; count.textContent = String(waiting);
  count.setAttribute("aria-label", `${waiting} waiting for approval`);
  state.skillTesting = testing;
}
async function loadSkills(force = false) {
  if (state.contextTab !== "skills") return;
  if (state.skillsLoaded && !force) { renderContext(); return; }
  const token = ++state.contextToken;
  ui.contextBody.replaceChildren(el("div", { class: "context-loading" }, el("span", { class: "activity-spinner" }), "Loading skills…"));
  try {
    const [skills, episodePage] = await Promise.all([api.skills(), api.episodes(), syncSkillTests().catch(() => {})]);
    if (token !== state.contextToken || state.contextTab !== "skills") return;
    const pageIds = new Set(episodePage.episodes.map(episode => episode.id));
    const sourceIds = [...new Set(skills.map(skill => skill.evidence_episode_id).filter(id => id && !pageIds.has(id)))];
    const sources = await Promise.all(sourceIds.map(id => api.episode(id).catch(() => null)));
    if (token !== state.contextToken || state.contextTab !== "skills") return;
    state.skills = skills;
    state.skillsLoaded = true;
    state.episodes = episodePage.episodes;
    state.skillSourceEpisodes = sources.filter(Boolean);
    state.episodeOffset = episodePage.episodes.length;
    state.episodeTotal = episodePage.total;
    renderContext();
  } catch (error) {
    if (token === state.contextToken && state.contextTab === "skills") ui.contextBody.replaceChildren(el("p", { class: "context-error" }, `Could not load skills: ${error.message}`));
  }
}
async function loadMoreEpisodes() {
  if (state.episodeLoading || state.episodeOffset >= state.episodeTotal || state.contextTab !== "skills") return;
  const token = state.contextToken;
  state.episodeLoading = true; renderContext();
  try {
    const page = await api.episodes(100, state.episodeOffset);
    if (token !== state.contextToken || state.contextTab !== "skills") return;
    const seen = new Set(state.episodes.map(episode => episode.id));
    state.episodes = [...state.episodes, ...page.episodes.filter(episode => !seen.has(episode.id))];
    state.episodeOffset += page.episodes.length;
    state.episodeTotal = page.total;
  } catch (error) {
    if (token === state.contextToken && state.contextTab === "skills") showNotice(`Could not load more episodes: ${error.message}`);
  } finally {
    state.episodeLoading = false;
    if (state.contextTab === "skills") renderContext();
  }
}
function renderSkills() {
  ui.contextBody.append(el("p", { class: "context-intro" }, "Skills are editable workflow advice. Horizon tests new ones on its eval tasks. A skill becomes active only when you approve it."));
  const sourceById = new Map([...state.skillSourceEpisodes, ...state.episodes].map(episode => [episode.id, episode]));
  for (const group of ["ready", "draft", "active", "paused", "rejected"]) {
    const status = group === "ready" ? "draft" : group;
    const items = state.skills.filter(skill => skill.status === status
      && (status !== "draft" || Boolean(skillTestResult(skill)?.passed) === (group === "ready")));
    if (!items.length && ["ready", "rejected"].includes(group)) continue;
    ui.contextBody.append(el("div", { class: "memory-list-heading" }, `${group === "ready" ? "READY FOR YOUR APPROVAL" : group.toUpperCase()} · ${items.length}`));
    if (!items.length) { ui.contextBody.append(el("p", { class: "skills-empty" }, status === "draft" ? "Successful runs you mark can create reviewable drafts." : `No ${status} skills.`)); continue; }
    for (const skill of items) {
      const card = el("article", { class: `skill-card${group === "ready" ? " is-ready" : ""}` });
      if (skill.builtin) {
        card.append(el("strong", {}, skill.title), el("p", {}, skill.description),
          el("pre", { class: "tool-output skill-instructions" }, skill.instructions));
        ui.contextBody.append(card);
        continue;
      }
      const edits = state.skillEdits.get(skill.id) || {};
      const title = el("input", { class: "skill-title", value: edits.title ?? skill.title ?? "", maxlength: "200", "aria-label": "Skill title" });
      const description = el("textarea", { rows: "2", maxlength: "2000", "aria-label": "Skill description" }); description.value = edits.description ?? skill.description ?? "";
      const instructions = el("textarea", { rows: "6", maxlength: "20000", "aria-label": "Skill instructions" }); instructions.value = edits.instructions ?? skill.instructions ?? "";
      const rememberEdits = () => state.skillEdits.set(skill.id, { title: title.value, description: description.value, instructions: instructions.value });
      title.addEventListener("input", rememberEdits); description.addEventListener("input", rememberEdits); instructions.addEventListener("input", rememberEdits);
      const episode = sourceById.get(skill.evidence_episode_id);
      card.append(el("label", {}, "Title", title), el("label", {}, "Description", description), el("label", {}, "Instructions", instructions));
      if (episode) card.append(el("p", { class: "skill-evidence" }, `Source: ${episode.goal || "Completed run"}`));
      const test = skillTestResult(skill);
      if (test) card.append(el("div", { class: "skill-test" }, el("p", {}, test.text), test.details ? el("p", {}, test.details) : null,
        test.better ? el("p", {}, `Better: ${test.better}`) : null, test.worse ? el("p", {}, `Worse: ${test.worse}`) : null));
      const actions = el("div", { class: "skill-actions" });
      const save = el("button", { class: "small-primary", type: "button" }, "Save edits");
      save.addEventListener("click", async () => {
        const submitted = { title: title.value.trim(), description: description.value.trim(), instructions: instructions.value.trim() };
        save.disabled = true;
        title.disabled = description.disabled = instructions.disabled = true;
        try { await api.updateSkill(skill.id, submitted); state.skillEdits.delete(skill.id); state.skillsLoaded = false; await loadSkills(true); }
        catch (error) { showNotice(`Could not save skill: ${error.message}`); save.disabled = false; title.disabled = description.disabled = instructions.disabled = false; }
      }); actions.append(save);
      if (status !== "active") {
        if (status === "draft") {
          const reject = el("button", { class: "text-action", type: "button" }, "Reject");
          reject.addEventListener("click", () => changeSkillStatus(skill.id, "rejected")); actions.append(reject);
        }
        const activate = el("button", { class: group === "ready" ? "small-primary" : "text-action", type: "button" }, group === "ready" ? "Approve" : "Activate");
        activate.addEventListener("click", () => changeSkillStatus(skill.id, "active")); actions.append(activate);
      } else {
        const pause = el("button", { class: "text-action", type: "button" }, "Pause");
        pause.addEventListener("click", () => changeSkillStatus(skill.id, "paused")); actions.append(pause);
      }
      card.append(actions); ui.contextBody.append(card);
    }
  }
  ui.contextBody.append(el("div", { class: "memory-list-heading" }, "RECENT EPISODES"));
  const displayEpisodes = [...new Map([...state.skillSourceEpisodes, ...state.episodes].map(episode => [episode.id, episode])).values()]
    .sort((a, b) => String(b.created_at || "").localeCompare(String(a.created_at || "")));
  if (!displayEpisodes.length) ui.contextBody.append(el("p", { class: "skills-empty" }, "Completed runs will appear here."));
  const unratedEpisodes = displayEpisodes.filter(episode => (episode.outcome || "unrated") === "unrated");
  const ratedEpisodes = displayEpisodes.filter(episode => (episode.outcome || "unrated") !== "unrated").slice(0, 10);
  [...unratedEpisodes, ...ratedEpisodes].forEach(episode => {
    const card = el("article", { class: "episode-card" }, el("strong", {}, episode.goal || "Task episode"), el("span", {}, episode.outcome || "unrated"), episode.result ? el("p", {}, episode.result) : null);
    if ((episode.outcome || "unrated") === "unrated") {
      const actions = el("div", { class: "skill-actions" });
      const pending = state.feedbackPending.has(episode.run_id);
      const success = el("button", { class: "small-primary", type: "button", disabled: pending }, pending ? "Saving…" : "Succeeded · create draft");
      const failure = el("button", { class: "text-action", type: "button", disabled: pending }, "Did not succeed");
      success.addEventListener("click", () => submitEpisodeOutcome(episode, "succeeded"));
      failure.addEventListener("click", () => submitEpisodeOutcome(episode, "failed"));
      actions.append(success, failure); card.append(actions);
    }
    ui.contextBody.append(card);
  });
  if (state.episodeOffset < state.episodeTotal) {
    const more = el("button", { class: "small-primary episode-load-more", type: "button", disabled: state.episodeLoading }, state.episodeLoading ? "Loading…" : `Load more episodes (${state.episodeOffset} of ${state.episodeTotal})`);
    more.addEventListener("click", loadMoreEpisodes);
    ui.contextBody.append(more);
  }
}
async function submitEpisodeOutcome(episode, outcome) {
  if (state.feedbackPending.has(episode.run_id)) return;
  state.feedbackPending.add(episode.run_id); renderContext();
  try {
    const result = await api.runOutcome(episode.run_id, outcome);
    state.skillsLoaded = false;
    state.episodes = state.episodes.map(item => item.id === episode.id ? { ...item, ...result.episode } : item);
    state.skillSourceEpisodes = state.skillSourceEpisodes.map(item => item.id === episode.id ? { ...item, ...result.episode } : item);
    if (state.completedRun?.id === episode.run_id) {
      state.completedRun = { ...state.completedRun, outcome: result.episode?.outcome ?? outcome };
      renderActivity();
    }
    if (state.contextTab === "skills") await loadSkills(true);
  } catch (error) { showNotice(`Could not save run feedback: ${error.message}`); }
  finally { state.feedbackPending.delete(episode.run_id); if (state.contextTab === "skills") renderContext(); }
}
async function changeSkillStatus(id, status) {
  try { await api.updateSkill(id, { status }); state.skillsLoaded = false; await loadSkills(true); }
  catch (error) {
    // A skill that has not passed the eval gate for its current text is refused with 409; activating it
    // anyway needs a deliberate override.
    if (status === "active" && error.status === 409 && window.confirm("This skill has not passed its test. Activate it anyway? The override is recorded on the skill.")) {
      try { await api.updateSkill(id, { status, force: true }); state.skillsLoaded = false; await loadSkills(true); return; }
      catch (forced) { showNotice(`Could not update skill status: ${forced.message}`); return; }
    }
    showNotice(`Could not update skill status: ${error.message}`);
  }
}
function formatDate(value) { const date = new Date(value); return Number.isNaN(date.valueOf()) ? "" : date.toLocaleDateString(undefined, { month: "short", day: "numeric" }); }
function formatDateTime(value) { const date = new Date(value); return Number.isNaN(date.valueOf()) ? "" : date.toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }); }

/** Stop following the open chat's run. The server keeps running it; opening the chat again picks it up. */
function leaveRun() {
  if (!state.running) return;
  state.source?.close(); state.source = null;
  state.running = false; state.runId = null; state.runConversationId = null;
  state.runGeneration += 1;
  state.sharedUpdated = null;
}
/** Chosen while a message is on its way: done as soon as that has started, with what was typed meanwhile. */
function afterSending(action) {
  state.afterSending = action;
}
function runAfterSending() {
  const action = state.afterSending;
  state.afterSending = null;
  if (action) void action();
}
async function createConversation() {
  ui.textarea.focus();  // Typing goes on at once, not into the button.
  if (window.innerWidth <= 760) setSidebarOpen(false);
  if (state.sending && state.busy) {
    afterSending(async () => {
      const typed = ui.textarea.value;
      ui.textarea.value = "";
      await createConversation();
      if (typed && !ui.textarea.value) { ui.textarea.value = typed; autoSize(); rememberDraft(); }
    });
    return;
  }
  if (state.busy) return;
  const active = state.conversations.find(item => item.id === state.currentId);
  if (state.view === "home" && active && (active.title || active.name) === "New conversation"
      && !isAgentConversation(active) && !state.messages.length && !state.latestRun) {
    return;
  }
  const starterDraftKey = state.currentId ? null : draftKey();
  const starterDraft = starterDraftKey ? ui.textarea.value : "";
  rememberDraft();
  const agentNames = state.view === "agents" ? [...state.selectedAgents].filter(name => state.agents.some(agent => agent.name === name)) : [];
  if (state.view === "agents" && !agentNames.length) { showNotice("Select at least one saved agent profile before starting an agent chat.", "info"); return; }
  leaveRun();
  const initialChoice = !agentNames.length && !state.currentId && currentProvider()?.configured && state.model
    ? { provider: state.provider, model: state.model } : {};
  const navigationToken = ++state.navigationToken;
  const conversationMode = agentNames.length > 1 ? "agent_room" : "chat";
  state.completedRun = null;
  clearNotice(); state.busy = true; renderActivity();
  if (state.currentId) { ui.textarea.value = ""; autoSize(); }  // What is typed from here on is for the new chat.
  try {
    const conversation = await api.createConversation("New conversation", conversationMode, { agents: agentNames, reuseEmpty: true });
    if (navigationToken !== state.navigationToken) return;
    if (!conversation?.id) throw new Error("The server did not return a conversation ID.");
    if (initialChoice.model) {
      await api.setConversationModel(conversation.id, initialChoice.provider, initialChoice.model);
    }
    if (navigationToken !== state.navigationToken) return;
    state.conversations = [conversation, ...state.conversations.filter(item => item.id !== conversation.id)];
    state.currentId = conversation.id; state.currentAgents = conversationAgents(conversation).length ? conversationAgents(conversation) : agentNames; state.currentByView[state.view] = conversation.id; state.sharedUpdated = conversation.updated_at; state.messages = state.optimistic ? [state.optimistic] : []; state.messageNodeCache.clear(); state.messageWindowStart = 0; state.historyHasMore = false; state.historyBefore = null; state.loadedOlderPages = 0; if (!state.sending) state.activity = null; state.activityHistory = []; state.activityRunId = null; state.activityConversationId = conversation.id; state.runEventCursor = 0; state.roomAgents = []; state.mode = normalizeRunMode(conversation.mode ?? conversationMode);
    if (!starterDraft) {
      const typed = ui.textarea.value;
      restoreDraft();
      if (typed) { ui.textarea.value = typed; autoSize(); rememberDraft(); }
    }
    else { state.drafts.set(draftKey(), starterDraft); ui.textarea.value = starterDraft; autoSize(); }
    if (starterDraftKey) tasks.moveMemoryOverrides(starterDraftKey, draftKey());
    state.drafts.delete(`view:${state.view}`);
    state.latestRun = null; tasks.load(null);
    restoreModel(initialChoice);
    ui.currentTitle.textContent = conversation.title || "New conversation"; renderConversations(); renderMessages({ scrollToBottom: true }); renderActivity();
    void writeSelection(conversation.id, navigationToken).catch(error => { if (navigationToken === state.navigationToken) showNotice(`Could not select conversation: ${error.message}`); });
    if (window.innerWidth <= 760) setSidebarOpen(false);
  } catch (error) {
    if (!ui.textarea.value) restoreDraft();
    showNotice(`Could not start a conversation: ${error.message}`);
  }
  finally { if (navigationToken === state.navigationToken) { state.busy = false; renderActivity(); } }
}
async function openConversation(id, publishSelection = false, preloadedData = null) {
  if (state.sending) { afterSending(() => openConversation(id, publishSelection)); return; }
  if (state.busy) return;
  leaveRun();
  rememberDraft();
  const navigationToken = ++state.navigationToken;
  const requestGeneration = state.runGeneration;
  state.completedRun = null;
  clearNotice(); state.busy = true; renderActivity();
  try {
    const data = preloadedData ?? await api.conversation(id, { messageLimit: MESSAGE_PAGE_SIZE });
    if (navigationToken !== state.navigationToken || requestGeneration !== state.runGeneration) return;
    state.currentId = id; state.currentAgents = []; state.sharedUpdated = state.conversations.find(c => c.id === id)?.updated_at ?? data.conversation.updated_at; state.messages = data.messages; state.messageNodeCache.clear(); state.loadedOlderPages = 0; state.activity = null; state.activityHistory = []; state.activityRunId = null; state.activityConversationId = id; state.runEventCursor = 0; state.roomAgents = [];
    state.messageWindowStart = data.pagedMessages ? 0 : Math.max(0, data.messages.length - MESSAGE_PAGE_SIZE);
    state.historyHasMore = data.pagedMessages && data.hasMoreMessages;
    state.historyBefore = data.nextMessageBefore ?? data.messages[0]?.id ?? null;
    state.historyEventCursor = data.historyEventCursor ?? 0;
    state.historyLoading = false;
    restoreModel(data.modelSelection);
    const item = state.conversations.find(c => c.id === id) || data.conversation;
    const members = conversationAgents(data.conversation).length ? conversationAgents(data.conversation) : conversationAgents(item);
    state.currentAgents = members;
    restoreDraft();
    state.view = members.length || ["room", "agent_room"].includes(data.conversation?.mode) ? "agents" : "home";
    root.dataset.view = state.view;
    try { localStorage.setItem("horizon:view", state.view); } catch { /* Local view preference is optional. */ }
    state.currentByView[state.view] = id;
    state.selectedAgents = new Set(members.filter(name => state.agents.some(agent => agent.name === name)));
    ui.homeMode.classList.toggle("is-active", state.view === "home"); ui.homeMode.setAttribute("aria-checked", String(state.view === "home"));
    ui.agentsMode.classList.toggle("is-active", state.view === "agents"); ui.agentsMode.setAttribute("aria-checked", String(state.view === "agents"));
    ui.homeMode.tabIndex = state.view === "home" ? 0 : -1; ui.agentsMode.tabIndex = state.view === "agents" ? 0 : -1;
    ui.newChat.querySelector("span").textContent = state.view === "home" ? "New conversation" : "New chat";
    ui.newChat.querySelector("kbd").hidden = state.view === "agents";
    ui.textarea.placeholder = state.view === "agents" ? "Message an agent or group…" : "Ask anything, or bring an idea to explore…";
    ui.textarea.setAttribute("aria-label", state.view === "agents" ? "Message an agent or group" : "Message Horizon");
    ui.sidebarHeading.textContent = state.view === "home" ? "RECENT" : "AGENT HISTORY";
    state.conversationRenderKey = "";
    ui.currentTitle.textContent = item?.title || data.conversation?.title || "Conversation";
    renderConversations(); renderMessages({ scrollToBottom: true }); arc.draw();
    if (publishSelection) void writeSelection(id, navigationToken).catch(error => { if (navigationToken === state.navigationToken) showNotice(`Could not select conversation: ${error.message}`); });
    if (publishSelection) setSidebarOpen(false);
    const runs = [...data.runs].sort((a, b) => new Date(b.created_at ?? b.started_at ?? 0) - new Date(a.created_at ?? a.started_at ?? 0));
    const latest = runs[0];
    state.latestRun = latest?.id ?? null;
    tasks.load(state.latestRun);
    state.mode = members.length > 1 ? "room" : normalizeRunMode(latest?.mode ?? data.conversation?.mode);
    if (state.view === "agents" && !state.agentsLoaded) void loadAgents();
    const latestKind = runStatusKind(latest?.status);
    if (latest && latestKind === "active") {
      reconnectRun(latest, { messageCursor: data.historyEventCursor });
    } else if (latest && latestKind !== "unknown") {
      const completedRunId = latest.id ?? latest.run_id;
      state.completedRun = latestKind === "completed" && completedRunId ? { id: completedRunId } : null;
      if (state.completedRun?.id) loadRunFeedback(completedRunId, () => navigationToken === state.navigationToken);
      state.activity = terminalActivity(latest, latestKind);
      renderActivity();
    }
  } catch (error) { showNotice(`Could not open conversation: ${error.message}`); }
  finally {
    if (navigationToken === state.navigationToken) {
      state.busy = false; renderActivity();
      if (state.contextTab === "tasks") renderContext();
    }
  }
}
function reconnectRun(run, { messageCursor = 0 } = {}) {
  const runId = run.id ?? run.run_id;
  if (!runId) return;
  if (state.runId === runId && state.runConversationId === state.currentId && state.running) return;
  resetRunActivityFor(runId, state.currentId);
  state.runId = runId; state.runConversationId = state.currentId; state.running = true;
  state.latestRun = runId;
  tasks.load(runId);
  state.mode = normalizeRunMode(run.mode);
  state.activity ??= { title: "Working…", detail: run.model || "Reconnected to the active run", status: "working" };
  attachRunStream(runId, state.currentId, messageCursor);
  renderActivity();
}
function normalizeEvent(event) {
  let envelope; try { envelope = JSON.parse(event.data); } catch { return null; }
  return { id: envelope?.id ?? event.lastEventId, kind: envelope?.kind ?? envelope?.type ?? "", data: envelope?.data ?? envelope ?? {} };
}
function seenEventsForRun(runId) {
  try {
    const stored = JSON.parse(sessionStorage.getItem(`horizon:events:${runId}`) || "[]");
    return new Set(Array.isArray(stored) ? stored.map(String) : []);
  } catch { return new Set(); }
}
let unsavedEvents = null;
/** Notes for a reload which events of the run were shown. A run has many, so they are saved together, a moment later. */
function rememberEvents(runId, ids) {
  if (unsavedEvents && unsavedEvents.ids !== ids) saveEvents();
  unsavedEvents ??= { runId, ids, timer: window.setTimeout(saveEvents, 300) };
}
function saveEvents() {
  if (!unsavedEvents) return;
  const { runId, ids, timer } = unsavedEvents;
  clearTimeout(timer); unsavedEvents = null;
  try { sessionStorage.setItem(`horizon:events:${runId}`, JSON.stringify([...ids])); } catch { /* event IDs are also deduplicated by persisted message ID */ }
}
window.addEventListener("pagehide", saveEvents);
let drawing = false, newMessages = false;
/** Draws what run events changed once per frame, however many of them arrive together. */
function drawSoon({ messages = false } = {}) {
  newMessages ||= messages;
  if (drawing) return;
  drawing = true;
  const draw = () => {
    const withMessages = newMessages;
    drawing = newMessages = false;
    if (withMessages) renderMessages({ scrollToBottom: nearMessageBottom() });
    renderActivity();
  };
  if (document.hidden) draw(); else requestAnimationFrame(draw);
}
const ACTIVITY_REPLAY_KINDS = new Set([
  "run_started", "model_started", "model_step", "model_failed", "agent_started", "agent_completed",
  "tool_started", "tool_result", "run_completed", "run_failed", "run_incomplete", "run_cancelled", "run_interrupted",
]);
function attachRunStream(runId, conversationId, messageCursor = 0, eventCursor = state.runId === runId ? state.runEventCursor : 0) {
  state.source?.close();
  saveEvents();
  state.seenEventIds = seenEventsForRun(runId);
  const source = api.events(runId, eventCursor);
  state.source = source;
  let reconnectTimer = null;
  source.onmessage = raw => {
    if (state.source !== source || state.runId !== runId || state.runConversationId !== conversationId || state.currentId !== conversationId) return;
    const event = normalizeEvent(raw); if (!event) return;
    const eventId = Number(event.id);
    if (Number.isFinite(eventId)) state.runEventCursor = Math.max(state.runEventCursor, eventId);
    if (event.kind === "message" && Number(messageCursor) > 0 && Number.isFinite(eventId) && eventId <= Number(messageCursor)) return;
    let wasSeen = false;
    if (event.id != null) {
      const id = String(event.id);
      wasSeen = state.seenEventIds.has(id);
      if (!wasSeen) {
        state.seenEventIds.add(id);
        rememberEvents(runId, state.seenEventIds);
      }
    }
    if (wasSeen && !ACTIVITY_REPLAY_KINDS.has(event.kind)) return;
    handleRunEvent(event);
  };
  source.onerror = async () => {
    if (state.source === source && state.runId === runId && state.runConversationId === conversationId && state.running) {
      state.activity = { title: "Reconnecting to run", detail: "Waiting for the event stream…", status: "working" };
      renderActivity();
      if (source.readyState === EventSource.CLOSED && reconnectTimer === null) {
        reconnectTimer = window.setTimeout(() => {
          if (state.source === source && state.runId === runId && state.running) {
            attachRunStream(runId, conversationId, messageCursor, state.runEventCursor);
          }
        }, 1000);
      }
      try {
        const { run } = await api.run(runId);
        if (state.source !== source || state.runId !== runId || !state.running) return;
        if (["completed", "incomplete", "failed", "interrupted", "cancelled"].includes(run.status)) {
          state.activity = { title: "Syncing final activity", detail: "Loading the saved events for this run…", status: "working" };
          renderActivity();
        }
      } catch { /* EventSource keeps trying while the API is unreachable. */ }
    }
  };
}
function handleRunEvent(event) {
  if (!event) return;
  const d = event.data ?? {};
  if (event.kind === "run_failed" && d.status === "interrupted") event = { ...event, kind: "run_interrupted" };
  switch (event.kind) {
    case "run_started": setRunActivity({ title: "Working…", detail: d.model || state.model, status: "working" }); break;
    case "model_started": {
      const phase = ({ plan: "Planning the task", act: "Thinking through your request", review: "Reviewing the finished work", summarize_budget: "Preparing a final answer" })[d.phase] || "Thinking through your request";
      upsertActivityStep(d.step_id, { title: `${phase} · in progress`, detail: `${d.agent ? `${d.agent} · ` : ""}${d.model || state.model}. The model response is being generated.`, status: "working" });
      setRunActivity(null); break;
    }
    case "model_step": {
      const phase = ({ plan: "Plan ready", act: "Thinking complete", review: "Review finished", summarize_budget: "Final answer ready" })[d.phase] || "Thinking complete";
      const elapsed = Number.isFinite(Number(d.duration_ms)) ? ` · ${(Number(d.duration_ms) / 1000).toFixed(1)}s` : "";
      upsertActivityStep(d.step_id, { title: phase, detail: `${d.agent ? `${d.agent} · ` : ""}${d.model || state.model}${elapsed}`, status: "done" });
      setRunActivity(null); break;
    }
    case "model_failed": {
      const elapsed = Number.isFinite(Number(d.duration_ms)) ? ` · ${(Number(d.duration_ms) / 1000).toFixed(1)}s` : "";
      upsertActivityStep(d.step_id, { title: "Model request failed", detail: `${d.error || "The model could not complete the request."}${elapsed}`, status: "failed" });
      setRunActivity(null); break;
    }
    case "checklist": tasks.update(d.criteria); break;
    case "agent_started": {
      const name = d.agent ?? d.name ?? "Agent";
      if (state.mode === "room" || state.currentAgents.length > 1) {
        const existing = state.roomAgents.find(a => a.name === name);
        if (existing) existing.state = d.status || "Working on the request…";
        else state.roomAgents.push({ name, state: d.status || "Working on the request…" });
      }
      upsertActivityStep(`agent:${name}`, { title: `${name} is working`, detail: d.task ?? d.status ?? "Working through the request", status: "working" });
      setRunActivity(null); break;
    }
    case "message": {
      const message = d.message && typeof d.message === "object" ? d.message : d;
      const content = message.content ?? message.text ?? "";
      if (content || message.role === "assistant_tool_call" || Array.isArray(message.tool_calls) || message.role === "tool") {
        const id = message.id ?? (event.id == null ? null : `live-${state.runId}-${event.id}`);
        const pendingLocal = id && message.role === "user" && !state.messages.some(m => String(m.id) === String(id))
          ? state.messages.findIndex(m => String(m.id).startsWith("local-") && m.role === "user" && m.content === content) : -1;
        if (pendingLocal >= 0) state.messages[pendingLocal] = { ...message, id, role: "user", content };
        else if (id && !state.messages.some(m => String(m.id) === String(id))) state.messages.push({ ...message, id, role: message.role || "assistant", content, agent: message.agent ?? d.agent });
        const agent = state.roomAgents.find(a => a.name === (message.agent ?? d.agent)); if (agent) { agent.content = content; agent.state = "Shared a perspective"; }
        if (id) drawSoon({ messages: true });
      }
      break;
    }
    case "tool_started": {
      const tool = d.tool ?? d.name ?? "a tool";
      const args = d.arguments == null ? "Working with workspace context" : typeof d.arguments === "string" ? d.arguments : JSON.stringify(d.arguments, null, 2);
      upsertActivityStep(`tool:${d.activity_id ?? `${d.agent ?? "chat"}:${d.tool_call_id ?? event.id ?? tool}`}`, { title: `Using ${tool}`, detail: d.description ?? args, status: "working" });
      setRunActivity(null); break;
    }
    case "tool_result": {
      const tool = d.tool ?? d.name;
      const result = d.result ?? d.output ?? d.content ?? d;
      const cleanResult = sanitizedToolResult(result);
      const legacyFailure = cleanResult && typeof cleanResult === "object" && (
        cleanResult.error || cleanResult.timed_out || Object.hasOwn(cleanResult, "returncode") && cleanResult.returncode !== 0
      );
      const activityId = `tool:${d.activity_id ?? `${d.agent ?? "chat"}:${d.tool_call_id ?? event.id ?? tool}`}`;
      const commandTool = ["run_command", "run_verification"].includes(tool);
      const status = d.status === "skipped" ? "skipped" : legacyFailure ? "failed" :
        commandTool && (d.status === "done" || d.status == null) ? commandOutcomeFrom(cleanResult, tool) : (d.status ?? "done");
      const title = status === "skipped" ? `${tool || "Tool"} skipped` : status === "failed" ? `${tool || "Tool"} failed` :
        status === "unknown" ? `${tool || "Tool"} outcome unknown` : `${tool || "Tool"} complete`;
      const detail = status === "skipped" ? "Tool was not started" : status === "failed" ? "Tool finished with an error" :
        status === "unknown" ? "The saved output does not show whether the command succeeded" : "";
      upsertActivityStep(activityId, { title, detail, status });
      const stepId = d.step_id ?? cleanResult?.step_id;
      if (commandTool && status === "unknown") void recoverToolOutcome(state.runId, state.currentId, stepId, activityId, tool);
      setRunActivity(null); break;
    }
    case "worker_activity":
      upsertActivityStep(`worker:${event.id}`, { title: `${leads.thread(state.currentId)?.worker_label ?? leads.program(state.currentId) ?? "Worker"} · ${d.tool}`, detail: d.detail ?? "", status: "done" });
      setRunActivity(null); break;
    case "agent_completed": {
      const name = d.agent ?? d.name; const agent = state.roomAgents.find(a => a.name === name); if (agent) agent.state = "Finished";
      upsertActivityStep(`agent:${name}`, { title: `${name || "Agent"} finished`, detail: "Perspective added to the discussion", status: "done" });
      setRunActivity(null); break;
    }
    case "run_completed": state.activityHistory = [];  // The conversation has the steps and the answer.
      finishRoomAgents("Stopped · Agent completion event was not received"); setRunActivity(null); state.completedRun = { id: state.runId }; finishRun(true); return;
    case "run_failed": state.completedRun = null; finishActiveActivitySteps("failed", "Run failed before this step finished"); finishRoomAgents("Stopped · Run failed"); setRunActivity({ title: "Run failed", detail: d.error ?? d.message ?? "The run could not be completed.", status: "failed" }); showNotice(`Run failed: ${d.error ?? d.message ?? "The server could not complete the request."}`); finishRun(false); return;
    case "run_incomplete": state.completedRun = null; finishActiveActivitySteps("failed", "Run ended before this step finished"); finishRoomAgents("Stopped · Run incomplete"); setRunActivity({ title: "Run incomplete", detail: d.error ?? "Review the acceptance criteria.", status: "failed" }); finishRun(false); return;
    case "run_cancelled": state.completedRun = null; state.activityHistory = []; finishRoomAgents("Stopped · Run cancelled"); setRunActivity({ title: "You stopped this", detail: "Write again to go on.", status: "skipped" }); finishRun(false); return;
    case "run_interrupted": {
      state.completedRun = null;
      const reason = d.error ?? d.message ?? "The run ended before it completed.";
      finishActiveActivitySteps("failed", "Run interrupted before this step finished");
      finishRoomAgents("Stopped · Run interrupted");
      setRunActivity({ title: "Run interrupted", detail: reason, status: "failed" });
      showNotice(`Run interrupted: ${reason}`); finishRun(false); return;
    }
    default: break;
  }
  drawSoon();
}
async function finishRun(refresh = true) {
  const conversationId = state.runConversationId;
  const runId = state.runId;
  const runGeneration = state.runGeneration;
  const navigationToken = state.navigationToken;
  state.running = false; renderActivity();
  if (state.source) { state.source.close(); state.source = null; }
  state.runId = null; state.runConversationId = null;
  if (runId) tasks.load(runId, { force: true });
  state.skillsLoaded = false;
  if (refresh && conversationId) {
    try {
      const [data, conversations] = await Promise.all([
        syncPersistedConversation(conversationId),
        api.conversations(),
      ]);
      if (runGeneration !== state.runGeneration || navigationToken !== state.navigationToken || state.currentId !== conversationId || state.completedRun?.id !== runId) return;
      mergePersistedMessages(data.messages);
      renderMessages({ scrollToBottom: nearMessageBottom() });
      state.conversations = conversations; renderConversations();
      const latest = [...data.runs].sort((a, b) => new Date(b.created_at ?? b.started_at ?? 0) - new Date(a.created_at ?? a.started_at ?? 0))[0];
      state.sharedUpdated = data.conversation?.updated_at ?? state.sharedUpdated;
      if (latest?.id && latest.id !== runId) {
        state.latestRun = latest.id;
        state.completedRun = null;
        reconnectRun(latest, { messageCursor: data.historyEventCursor });
        return;
      }
      {
        const item = state.conversations.find(c => c.id === conversationId);
        if (item?.title) ui.currentTitle.textContent = item.title;
        if (state.contextTab === "files") await loadFiles(state.filePath);
        else if (state.contextTab === "memory") await loadMemories();
        else if (state.contextTab === "skills") await loadSkills(true);
      }
    }
    catch { /* streamed content remains visible if refresh is temporarily unavailable */ }
  }
}

async function startGoal(text, rawText) {
  const draft = draftKey();
  state.busy = true; ui.textarea.value = ""; autoSize(); state.drafts.delete(draft); renderActivity();
  let goal = null;
  try {
    goal = await api.startGoal({ text, ...(state.currentId ? { conversation_id: state.currentId } : {}),
      ...(currentProvider()?.configured && state.model ? { provider: state.provider, model: state.model } : {}) });
    state.conversations = await api.conversations();
  } catch (error) {
    if (!goal) {
      state.drafts.set(draft, rawText);
      if (draft === draftKey() && !ui.textarea.value.trim()) { ui.textarea.value = rawText; autoSize(); }
      showNotice(`Could not start the goal: ${error.message}`);
    }
  } finally { state.busy = false; renderActivity(); }
  if (!goal) return;
  await openConversation(goal.conversation_id, true);
  state.contextTab = "tasks"; renderContext();
  await goals.sync().catch(() => {});
  showNotice("Horizon is working on this goal and will ask when it needs you. You can close this page.", "info");
}
async function submitMessage(event) {
  event.preventDefault();
  const rawText = ui.textarea.value.trim(); if (!rawText || state.running || state.busy) return;
  const startsGoal = /^\/goal(?:\s|$)/i.test(rawText);
  const text = startsGoal ? rawText.replace(/^\/goal\s*/i, "").trim() : rawText;
  if (!text) { showNotice("Add the goal after /goal.", "info"); return; }
  clearNotice();
  const activeConversation = state.conversations.find(item => item.id === state.currentId);
  const activeAgents = state.currentId === activeConversation?.id && state.currentAgents.length
    ? state.currentAgents
    : state.currentId ? conversationAgents(activeConversation)
      : state.view === "agents" ? [...state.selectedAgents].filter(name => state.agents.some(agent => agent.name === name)) : [];
  if (startsGoal && activeAgents.length) { showNotice("/goal runs in regular chats. Open a Home conversation to start one.", "info"); return; }
  if (startsGoal && leads.leading(state.currentId)) { showNotice("A lead chat does no work itself. Ask it to start a thread.", "info"); return; }
  if (startsGoal) { await startGoal(text, rawText); return; }
  const inThread = Boolean(leads.thread(state.currentId));
  if (activeAgents.length && (!state.agentsLoaded || activeAgents.some(name => !state.agents.some(agent => agent.name === name)))) {
    showNotice("A saved agent in this chat is unavailable. Recreate the profile before starting another run.", "info"); return;
  }
  if (!inThread && !leads.program(state.currentId) && !activeAgents.length && !tasks.profile() && (!currentProvider()?.configured || !state.model)) {
    showNotice("Select a configured provider and model, or a saved agent profile."); return;
  }
  // Optimistic send: clear the composer and show the message plus the thinking indicator right away.
  const optimisticId = `local-${crypto.randomUUID()}`;
  const optimistic = { id: optimisticId, role: "user", content: text };
  const sentDraftKey = draftKey();
  const restoreComposer = () => {
    state.messages = state.messages.filter(item => item.id !== optimisticId);
    if (state.optimistic?.id === optimisticId) state.optimistic = null;
    if (!ui.textarea.value.trim()) { ui.textarea.value = rawText; autoSize(); }
    state.drafts.set(draftKey(), ui.textarea.value);
    renderMessages();
  };
  state.activityHistory = [];
  state.activityRunId = null;
  state.activityConversationId = state.currentId;
  state.activity = { title: "Working…", detail: "Preparing your request", status: "working" };
  state.completedRun = null;
  state.runGeneration += 1;
  state.optimistic = optimistic;
  state.sending = true;
  ui.textarea.value = ""; autoSize();
  state.drafts.delete(sentDraftKey);
  if (state.currentId) state.messages.push(optimistic);
  renderMessages({ scrollToBottom: true });
  renderActivity();
  ui.scroll.scrollTop = ui.scroll.scrollHeight;
  motion.kick(ui.sendButton.querySelector("svg"), 9, -9);
  let conversationId = state.currentId;
  if (!conversationId) {
    await createConversation(); conversationId = state.currentId;
    if (!conversationId) {
      state.sending = false; state.afterSending = null; state.activity = null; restoreComposer(); renderActivity();
      return;
    }
    if (!state.messages.some(item => item.id === optimisticId)) state.messages.push(optimistic);
    renderMessages({ scrollToBottom: true });
  }
  const overrideDraftKey = draftKey();
  const memoryOverrides = tasks.memoryOverrides(overrideDraftKey);
  state.busy = true; state.sending = true; state.roomAgents = []; renderActivity();
  try {
    const setup = activeAgents.length || inThread ? {} : await tasks.prepare(state.mode, state.latestRun);
    if (activeAgents.length === 1) setup.agent = activeAgents[0];
    const model = activeAgents.length || setup.agent || inThread || !state.model ? {} : { provider: state.provider, model: state.model };
    const runPayload = activeAgents.length ? { content: text, ...setup } : inThread ? { content: text } : { content: text, ...model, mode: state.mode, ...setup };
    if (memoryOverrides.length) runPayload.memory_overrides = memoryOverrides;
    // When the answer to a send got lost, the run may have started. The same message sent again then finds that run.
    // The latest run may be that very one by now, so it does not make the message a new one, and what was sent is sent again.
    const { parent_id: _parent, ...same } = runPayload;
    const attempt = JSON.stringify([conversationId, same]);
    const before = state.unanswered.get(conversationId);
    const sent = before?.attempt === attempt && Date.now() - before.at < 600_000 ? before : { attempt, at: Date.now(), payload: { ...runPayload, request_id: crypto.randomUUID() } };
    state.unanswered.set(conversationId, sent);
    const run = await api.createRun(conversationId, sent.payload);
    const runId = run?.id ?? run?.run_id;
    if (!runId) throw new Error("The server did not return a run ID.");
    state.unanswered.delete(conversationId);
    tasks.clearMemoryOverrides(overrideDraftKey, memoryOverrides);
    state.drafts.delete(draftKey());
    if (state.optimistic?.id === optimisticId) state.optimistic = null;
    reconnectRun(run);
  } catch (error) {
    if (error.status >= 400 && error.status < 500) state.unanswered.delete(conversationId); // Refused, so nothing was started.
    restoreComposer();
    state.running = false; state.activity = { title: "Could not start run", detail: error.message, status: "failed" }; showNotice(`Could not send message: ${error.message}`); renderActivity();
  } finally {
    state.busy = false; state.sending = false; renderActivity();
    if (state.contextTab === "tasks") renderContext();
    runAfterSending();
  }
}
async function stopRun() {
  if (!state.runId) return;
  const runId = state.runId;
  ui.stopButton.disabled = true;
  try {
    await api.cancelRun(runId);
    if (state.runId === runId && state.running) {
      state.activity = { title: "Stopping run", detail: "Cancellation requested…", status: "working" };
      renderActivity();
    }
  }
  catch (error) { if (state.runId === runId && state.running) showNotice(`Could not stop the run: ${error.message}`); }
  finally { ui.stopButton.disabled = false; }
}
function autoSize() { ui.textarea.style.height = "auto"; ui.textarea.style.height = `${Math.min(ui.textarea.scrollHeight, 180)}px`; }
function updateSlashMenu() {
  const value = ui.textarea.value.trimStart();
  const show = value.length > 0 && "/goal".startsWith(value.toLowerCase()) && !state.running && !state.busy;
  state.slashOpen = show;
  ui.slashMenu.hidden = !show;
  if (!show) return;
  const goal = el("button", { class: "slash-option", type: "button", role: "option" },
    el("strong", {}, "/goal"), el("span", {}, "Plan it, do it step by step and check the result, without waiting for you"));
  goal.addEventListener("click", () => {
    ui.textarea.value = "/goal ";
    state.slashOpen = false; ui.slashMenu.hidden = true; autoSize(); rememberDraft(); ui.textarea.focus();
  });
  ui.slashMenu.replaceChildren(goal);
}
// Whatever else is chosen in the sidebar takes the place of the team chat.
for (const place of [ui.newChat, ui.modeSwitch, ui.convList]) place.addEventListener("click", () => team.close(), true);
document.querySelector("#new-chat").addEventListener("click", createConversation);
ui.homeMode.addEventListener("click", () => setView("home", true)); ui.agentsMode.addEventListener("click", () => setView("agents", true));
let switchPointer = null;
let suppressModeClick = false;
for (const button of [ui.homeMode, ui.agentsMode]) button.addEventListener("click", event => {
  if (!suppressModeClick) return;
  event.preventDefault(); event.stopImmediatePropagation(); suppressModeClick = false;
});
ui.modeSwitch.addEventListener("pointerdown", event => {
  if (event.button !== undefined && event.button !== 0) return;
  switchPointer = { id: event.pointerId, x: event.clientX, moved: false };
});
ui.modeSwitch.addEventListener("pointermove", event => {
  if (!switchPointer || switchPointer.id !== event.pointerId) return;
  const dx = event.clientX - switchPointer.x;
  if (Math.abs(dx) > 8 && !switchPointer.moved) {
    switchPointer.moved = true;
    ui.modeSwitch.setPointerCapture(event.pointerId);
  }
  if (!switchPointer.moved) return;
  const rect = ui.modeSwitch.getBoundingClientRect();
  setView(event.clientX < rect.left + rect.width / 2 ? "home" : "agents", true);
});
for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) ui.modeSwitch.addEventListener(type, event => {
  if (!switchPointer || event.pointerId !== switchPointer.id) return;
  if (type === "lostpointercapture" && event.target !== ui.modeSwitch) return;
  if (type === "pointerup" && switchPointer.moved) { suppressModeClick = true; setTimeout(() => { suppressModeClick = false; }, 0); }
  if (type !== "lostpointercapture" || switchPointer.moved) switchPointer = null;
});
ui.modeSwitch.addEventListener("keydown", event => {
  if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
  event.preventDefault(); setView(event.key === "ArrowLeft" || event.key === "Home" ? "home" : "agents", true);
  (state.view === "home" ? ui.homeMode : ui.agentsMode).focus();
});
ui.composerCard.addEventListener("submit", submitMessage);
ui.textarea.addEventListener("input", () => { autoSize(); rememberDraft(); updateSlashMenu(); });
ui.textarea.addEventListener("keydown", event => {
  if (event.key === "Escape" && state.slashOpen) { state.slashOpen = false; ui.slashMenu.hidden = true; return; }
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    if (state.slashOpen) { ui.slashMenu.querySelector("button")?.click(); return; }
    ui.composerCard.requestSubmit();
  }
});
ui.stopButton.addEventListener("click", stopRun);
ui.scroll.addEventListener("scroll", syncJumpButton, { passive: true });
ui.jumpButton.addEventListener("click", () => ui.scroll.scrollTo({ top: ui.scroll.scrollHeight, behavior: motion.reducedMotion() ? "auto" : "smooth" }));
window.addEventListener("resize", () => motion.moveInk(ui.tabInk, ui.context.querySelector(".context-tab.is-selected"), { instant: true }));
document.querySelector("#context-toggle").addEventListener("click", () => setContextOpen(ui.context.classList.contains("is-hidden")));
document.querySelector("#context-close").addEventListener("click", () => setContextOpen(false));
ui.workspace.addEventListener("click", () => { setContextOpen(ui.context.classList.contains("is-hidden")); if (window.innerWidth <= 760) setSidebarOpen(false); });
ui.tasksTab.addEventListener("click", () => { state.contextTab = "tasks"; renderContext(); tasks.configuration().catch(error => showNotice(error.message)); });
ui.filesTab.addEventListener("click", () => { state.contextTab = "files"; renderContext(); if (!state.filesLoaded) loadFiles(); });
ui.memoriesTab.addEventListener("click", () => { state.contextTab = "memory"; renderContext(); void loadMemories(); });
ui.skillsTab.addEventListener("click", () => { state.contextTab = "skills"; renderContext(); loadSkills(); });
ui.tasksTab.parentElement.addEventListener("keydown", event => {
  const tabs = [ui.tasksTab, ui.filesTab, ui.memoriesTab, ui.skillsTab];
  const index = tabs.indexOf(event.target);
  if (index < 0 || !["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
  event.preventDefault();
  const next = event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1
    : (index + (event.key === "ArrowRight" ? 1 : tabs.length - 1)) % tabs.length;
  tabs[next].focus();
  tabs[next].click();
});
document.querySelector("#provider-info").addEventListener("click", settings.open);
ui.menuBtn.addEventListener("click", () => setSidebarOpen(!ui.sidebar.classList.contains("is-open")));
document.addEventListener("click", event => { if (window.innerWidth <= 760 && ui.sidebar.classList.contains("is-open") && !event.target.closest("#sidebar") && !event.target.closest("#menu-toggle")) setSidebarOpen(false); });
window.addEventListener("resize", () => setSidebarOpen(ui.sidebar.classList.contains("is-open")));
document.addEventListener("keydown", event => { if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") { event.preventDefault(); createConversation(); } });

async function refreshCurrentConversation(item) {
  const id = item.id;
  const navigation = state.navigationToken;
  const runGeneration = state.runGeneration;
  try {
    const data = await syncPersistedConversation(id);
    if (navigation !== state.navigationToken || runGeneration !== state.runGeneration || state.currentId !== id || state.running || state.busy || state.sending) return;
    const stickToBottom = nearMessageBottom();
    mergePersistedMessages(data.messages);
    if (state.loadedOlderPages === 0) {
      state.historyHasMore = data.pagedMessages && data.hasMoreMessages;
      state.historyBefore = data.nextMessageBefore ?? data.messages[0]?.id ?? null;
    }
    state.historyEventCursor = data.historyEventCursor ?? state.historyEventCursor;
    state.sharedUpdated = data.conversation?.updated_at ?? state.sharedUpdated;
    state.skillsLoaded = false;
    restoreModel(data.modelSelection);
    ui.currentTitle.textContent = item.title || data.conversation?.title || "Conversation";
    renderMessages({ scrollToBottom: stickToBottom });
    const latest = data.runs[0];
    resetRunActivityFor(latest?.id ?? null, id);
    state.latestRun = latest?.id ?? null;
    const members = conversationAgents(data.conversation).length ? conversationAgents(data.conversation) : conversationAgents(item);
    state.currentAgents = members;
    state.mode = members.length > 1 ? "room" : normalizeRunMode(latest?.mode ?? data.conversation?.mode);
    const latestKind = runStatusKind(latest?.status);
    if (latest && latestKind === "active") {
      state.completedRun = null;
      reconnectRun(latest, { messageCursor: data.historyEventCursor });
    } else {
      if (latest?.id) tasks.load(latest.id, { force: true });
      state.completedRun = latestKind === "completed" && latest?.id ? { id: latest.id } : null;
      state.activity = !latest ? null : latestKind === "unknown"
        ? { title: "Run in progress", detail: "Run status refreshed.", status: "working" }
        : terminalActivity(latest, latestKind);
      if (state.completedRun) loadRunFeedback(state.completedRun.id, () => state.currentId === id);
      renderActivity();
    }
  } catch { /* Keep the current transcript visible during a temporary sync failure. */ }
}

const RUN_STATUS_KINDS = {
  queued: "active", pending: "active", running: "active", started: "active", in_progress: "active",
  completed: "completed", complete: "completed", succeeded: "completed",
  failed: "failed", incomplete: "failed", interrupted: "failed", abandoned: "failed",
  cancelled: "stopped", canceled: "stopped",
};
function runStatusKind(status) { return RUN_STATUS_KINDS[String(status ?? "").toLowerCase()] ?? "unknown"; }
function terminalActivity(run, kind) {
  if (kind === "failed") return { title: "Run did not complete", detail: run.error || "The previous run ended before it completed.", status: "failed" };
  if (kind === "stopped") return { title: "You stopped this", detail: "Write again to go on.", status: "skipped" };
  return null;  // The answer says it.
}
function loadRunFeedback(runId, stillCurrent) {
  api.runEpisode(runId).then(episode => {
    if (stillCurrent() && state.completedRun?.id === runId && episode.outcome !== "unrated") {
      state.completedRun.outcome = episode.outcome;
      renderActivity();
    }
  }).catch(() => {});
}

async function init() {
  let savedView = null;
  try { savedView = localStorage.getItem("horizon:view"); } catch { /* Local view preference is optional. */ }
  try {
    // Start provider discovery without holding the conversation list or first transcript paint.
    const configRequest = api.config();
    void tasks.configuration().catch(error => showNotice(`Could not load task setup: ${error.message}`));
    const startupNavigation = state.navigationToken;
    try {
      const startup = await api.workspaceStartup();
      if (startupNavigation === state.navigationToken) {
        state.conversations = startup.conversations;
        state.conversationRenderKey = "";
        const selectedId = startup.selected?.conversation?.id;
        if (selectedId) {
          await openConversation(selectedId, false, startup.selected);
        }
        else { renderConversations(); renderMessages({ scrollToBottom: true }); }
      }
    } catch (error) {
      if (startupNavigation === state.navigationToken) {
        if (error.status !== 404) throw error;
        await syncWorkspace(true);
      }
    }
    state.config = await configRequest;
    const workspace = state.config.workspace || "Workspace";
    ui.workspaceText.textContent = workspace.split(/[\\/]/).filter(Boolean).at(-1) || workspace;
    ui.workspace.title = workspace;
    ui.workspace.setAttribute("aria-label", `Toggle workspace context · ${workspace}`);
    restoreModel({ provider: state.provider, model: state.model });
    if (["home", "agents"].includes(savedView) && savedView !== state.view) setView(savedView);
  } catch (error) {
    renderMessages(); renderConversations();
    showNotice(`Horizon could not reach its API: ${error.message}. Check that the server is running and serves this page at /.`);
  }
}

async function syncWorkspace(force = false) {
  if (state.sharedSync || document.hidden && !force) return;
  state.sharedSync = true;
  const navigation = state.navigationToken;
  const runGeneration = state.runGeneration;
  const selectionRevision = state.selectionWriteRevision;
  const selectionPendingAtStart = state.selectionWritesPending > 0;
  try {
    const [conversations, selection] = await Promise.all([api.conversations(), api.selection()]);
    if (navigation !== state.navigationToken || runGeneration !== state.runGeneration || selectionPendingAtStart || selectionRevision !== state.selectionWriteRevision) return;
    state.conversations = conversations; renderConversations();
    if (state.view === "agents" && state.agentsLoaded && Date.now() - state.lastAgentRefresh > 15000) void loadAgents({ refresh: true });
    if (state.running || state.busy || state.selectionWritesPending) return;
    const compatible = conversations.filter(item => state.view === "agents" ? isAgentConversation(item) : !isAgentConversation(item));
    const desired = compatible.find(item => item.id === selection.conversation_id)
      ?? compatible.find(item => item.id === state.currentId)
      ?? compatible.find(item => item.id === state.currentByView[state.view]);
    if (!desired) {
      if (state.currentId) {
        state.currentId = null; state.currentAgents = []; state.messages = []; state.latestRun = null; state.completedRun = null; state.activityHistory = []; state.activityRunId = null; state.activityConversationId = null;
        restoreModel();
        state.activity = null; state.roomAgents = []; tasks.load(null); renderActivity();
        ui.currentTitle.textContent = state.view === "agents" ? "Agents" : "New conversation";
        renderConversations();
      }
      renderMessages(); return;
    }
    if (desired.id !== state.currentId) {
      await openConversation(desired.id);
    } else if (desired.updated_at !== state.sharedUpdated) {
      await refreshCurrentConversation(desired);
    } else {
      ui.currentTitle.textContent = desired.title;
    }
  } finally {
    state.sharedSync = false;
  }
}
init();
window.setInterval(() => syncWorkspace().catch(() => {}), 3000);
void goals.sync().catch(() => {});
void leads.sync().catch(() => {});
void agentPicker.load().catch(() => {});
void arc.sync().catch(() => {});
window.setInterval(() => { if (!document.hidden) arc.sync().catch(() => {}); }, 3000);
window.setInterval(() => { if (!document.hidden) leads.sync().catch(() => {}); }, 3000);
window.setInterval(() => { if (!document.hidden) goals.sync().catch(() => {}); }, 3000);
void syncSkillTests().catch(() => {});
window.setInterval(() => syncSkillTests().catch(() => {}), 60000);
