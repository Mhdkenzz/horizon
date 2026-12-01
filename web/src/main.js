import { api } from "./api.js";
import { el, icon, emptyState, messageNode, conversationButton, normalizeMessages, normalizeRunMode, sanitizedToolResult } from "./components.js";
import { createTaskPanel } from "./tasks.js";

const root = document.querySelector("#app");
const state = { config: null, conversations: [], currentId: null, messages: [], provider: "", model: "", mode: "chat", running: false, runId: null, runConversationId: null, source: null, activity: null, completedRun: null, runGeneration: 0, feedbackPending: new Set(), roomAgents: [], contextTab: "tasks", files: [], memories: [], episodes: [], skillSourceEpisodes: [], episodeOffset: 0, episodeTotal: 0, episodeLoading: false, skills: [], filePath: ".", filePreview: null, busy: false, navigationToken: 0, contextToken: 0, seenEventIds: new Set(), latestRun: null, sharedSync: false };
const esc = s => String(s ?? "");

function buildShell() {
  const shell = el("div", { class: "app-shell" });
  const sidebar = el("aside", { class: "sidebar", id: "sidebar", "aria-label": "Conversations" });
  const brand = el("a", { class: "brand", href: "/", "aria-label": "Horizon home" }, el("span", { class: "brand-mark" }, el("span", {})), el("span", { class: "brand-word" }, "horizon"));
  const newChat = el("button", { class: "new-chat", type: "button", id: "new-chat" }, icon("plus", 17), el("span", {}, "New conversation"), el("kbd", {}, "⌘ K"));
  const sidebarHeading = el("div", { class: "sidebar-section-label" }, "RECENT");
  const convList = el("nav", { class: "conversation-list", id: "conversation-list", "aria-label": "Recent conversations" });
  const sideBottom = el("div", { class: "sidebar-bottom" }, el("div", { class: "workspace-chip" }, el("span", { class: "online-dot" }), el("span", { id: "workspace-label" }, "Workspace")), el("button", { class: "provider-info", type: "button", id: "provider-info", "aria-label": "Provider configuration information" }, icon("settings", 17), el("span", {}, "Providers")));
  sidebar.append(brand, newChat, sidebarHeading, convList, sideBottom);

  const main = el("main", { class: "main-column" });
  const topbar = el("header", { class: "topbar" });
  const menuBtn = el("button", { class: "icon-button mobile-menu", type: "button", id: "menu-toggle", "aria-label": "Open conversations" }, icon("menu"));
  const breadcrumb = el("div", { class: "breadcrumb" }, el("span", { class: "breadcrumb-root" }, "Workspace"), icon("chevron", 14), el("span", { id: "current-title", class: "breadcrumb-current" }, "New conversation"));
  const topControls = el("div", { class: "top-controls" });
  const providerWrap = el("label", { class: "select-wrap provider-select" }); providerWrap.append(el("span", { class: "sr-only" }, "Provider"));
  const providerSelect = el("select", { id: "provider-select", "aria-label": "Provider" }); providerWrap.append(providerSelect);
  const modelWrap = el("label", { class: "select-wrap model-select" }); modelWrap.append(el("span", { class: "sr-only" }, "Model"));
  const modelSelect = el("select", { id: "model-select", "aria-label": "Model" }); modelWrap.append(modelSelect);
  const roomLabel = el("label", { class: "room-toggle", title: "Ask three agents to discuss your request" });
  const roomCheck = el("input", { id: "room-toggle", type: "checkbox", role: "switch", "aria-label": "Agent Room" });
  roomLabel.append(roomCheck, el("span", { class: "room-switch" }), el("span", { class: "room-toggle-text" }, "Agent Room"));
  const contextToggle = el("button", { class: "icon-button context-toggle", type: "button", id: "context-toggle", "aria-label": "Show context panel", "aria-expanded": "true" }, icon("folder"));
  topControls.append(providerWrap, modelWrap, el("span", { class: "top-divider" }), roomLabel, contextToggle);
  topbar.append(menuBtn, breadcrumb, topControls);

  const notice = el("div", { class: "notice", id: "notice", role: "alert", hidden: true });
  const content = el("div", { class: "content-area" });
  const chat = el("section", { class: "chat-column", "aria-label": "Chat" });
  const scroll = el("div", { class: "chat-scroll", id: "chat-scroll", "aria-live": "polite", "aria-relevant": "additions text" });
  const activity = el("div", { class: "activity-area", id: "activity-area", "aria-live": "polite" });
  const thread = el("div", { class: "message-thread", id: "message-thread" });
  scroll.append(activity, thread);
  const composer = el("div", { class: "composer-wrap" });
  const composerCard = el("form", { class: "composer-card", id: "composer-form" });
  const textarea = el("textarea", { id: "composer-input", rows: "1", placeholder: "Ask anything, or bring an idea to explore…", "aria-label": "Message Horizon", autocomplete: "off" });
  const composerFoot = el("div", { class: "composer-footer" });
  const composerHint = el("div", { class: "composer-hint" }, icon("command", 14), el("span", {}, "Enter to send"), el("span", { class: "hint-sep" }, "·"), el("span", {}, "Shift + Enter for new line"));
  const sendButton = el("button", { class: "send-button", id: "send-button", type: "submit", "aria-label": "Send message" }, icon("send", 16));
  composerFoot.append(composerHint, sendButton);
  composerCard.append(textarea, composerFoot);
  const stopButton = el("button", { class: "stop-button", id: "stop-button", type: "button", hidden: true }, icon("stop", 15), el("span", {}, "Stop"));
  composer.append(stopButton, composerCard, el("p", { class: "composer-disclaimer" }, "Horizon can make mistakes. Review important details before acting."));
  chat.append(scroll, composer);

  const context = el("aside", { class: "context-panel", id: "context-panel", "aria-label": "Workspace context" });
  const contextHead = el("div", { class: "context-header" }, el("div", {}, el("p", { class: "eyebrow" }, "YOUR CONTEXT"), el("h2", {}, "Workspace")), el("button", { class: "icon-button context-close", id: "context-close", type: "button", "aria-label": "Hide context panel" }, icon("close", 16)));
  const tabs = el("div", { class: "context-tabs", role: "tablist", "aria-label": "Workspace context" });
  const tasksTab = el("button", { class: "context-tab is-selected", id: "tab-tasks", role: "tab", "aria-selected": "true", "aria-controls": "context-body", type: "button" }, icon("check", 15), "Tasks");
  const filesTab = el("button", { class: "context-tab", id: "tab-files", role: "tab", "aria-selected": "false", "aria-controls": "context-body", type: "button" }, icon("folder", 15), "Files");
  const memoriesTab = el("button", { class: "context-tab", id: "tab-memory", role: "tab", "aria-selected": "false", "aria-controls": "context-body", type: "button" }, icon("brain", 15), "Memory");
  const skillsTab = el("button", { class: "context-tab", id: "tab-skills", role: "tab", "aria-selected": "false", "aria-controls": "context-body", type: "button" }, icon("check", 15), "Skills");
  tabs.append(tasksTab, filesTab, memoriesTab, skillsTab);
  const contextBody = el("div", { class: "context-body", id: "context-body", role: "tabpanel", tabindex: "0" });
  context.append(contextHead, tabs, contextBody);

  content.append(chat, context);
  main.append(topbar, notice, content);
  shell.append(sidebar, main);
  root.replaceChildren(shell);
  return { sidebar, main, convList, notice, scroll, activity, thread, textarea, composerCard, sendButton, stopButton, providerSelect, modelSelect, roomCheck, currentTitle: breadcrumb.lastChild, context, contextBody, tasksTab, filesTab, memoriesTab, skillsTab, workspace: sideBottom.querySelector("#workspace-label") };
}

const ui = buildShell();
const tasks = createTaskPanel({
  changed: () => { if (state.contextTab === "tasks") renderContext(); },
  notice: message => showNotice(message),
  resume: async id => {
    if (state.running || state.busy) return;
    state.busy = true; renderActivity();
    try { reconnectRun((await api.resumeRun(id)).run); }
    finally { state.busy = false; renderActivity(); }
  },
});
setContextOpen(window.innerWidth > 760);
function showNotice(message, kind = "error") { ui.notice.className = `notice ${kind}`; ui.notice.textContent = message; ui.notice.hidden = !message; }
function clearNotice() { ui.notice.hidden = true; ui.notice.textContent = ""; }
function currentProvider() { return state.config?.providers?.find(p => p.id === state.provider); }
function setupProviderSelects() {
  const providers = state.config?.providers ?? [];
  ui.providerSelect.replaceChildren(...providers.map(p => el("option", { value: p.id }, p.label)));
  if (!providers.length) {
    ui.providerSelect.append(el("option", { value: "" }, "No providers"));
    ui.modelSelect.replaceChildren(el("option", { value: "" }, "Unavailable"));
    return;
  }
  const provider = providers.find(p => p.id === state.provider) || providers.find(p => p.id === state.config.default_provider && p.configured) || providers.find(p => p.configured) || providers[0];
  state.provider = provider.id; ui.providerSelect.value = state.provider;
  setupModels();
}
function setupModels() {
  const provider = currentProvider(); const models = provider?.models ?? [];
  state.model = models.includes(state.model) ? state.model : provider?.default_model && models.includes(provider.default_model) ? provider.default_model : (models[0] ?? "");
  ui.modelSelect.replaceChildren(...(models.length ? models.map(m => el("option", { value: m }, m)) : [el("option", { value: "" }, "No models available")]));
  ui.modelSelect.value = state.model;
}
function renderConversations() {
  ui.convList.replaceChildren();
  if (!state.conversations.length) ui.convList.append(el("p", { class: "sidebar-empty" }, "Your conversations will appear here."));
  for (const conversation of state.conversations) ui.convList.append(conversationButton(conversation, conversation.id === state.currentId, () => openConversation(conversation.id, true)));
}
function renderMessages() {
  ui.thread.replaceChildren();
  if (!state.messages.length) ui.thread.append(emptyState(value => { ui.textarea.value = value; ui.textarea.focus(); autoSize(); }));
  else normalizeMessages(state.messages).forEach(m => ui.thread.append(messageNode(m)));
  ui.scroll.scrollTop = ui.scroll.scrollHeight;
}
function activityCard(title, detail = "", status = "working") {
  const card = el("div", { class: `activity-card ${status}` });
  const spinner = status === "working" ? el("span", { class: "activity-spinner", "aria-hidden": "true" }) : icon(status === "done" ? "check" : "spark", 15);
  card.append(spinner, el("div", { class: "activity-copy" }, el("span", { class: "activity-title" }, title), detail ? el("span", { class: "activity-detail" }, detail) : null));
  return card;
}
function renderActivity() {
  ui.activity.replaceChildren();
  if (state.roomAgents.length) {
    const room = el("section", { class: "room-discussion", "aria-label": "Agent Room discussion" });
    room.append(el("div", { class: "room-discussion-head" }, el("span", { class: "live-dot" }), el("span", {}, "AGENT ROOM"), el("span", { class: "room-count" }, `${state.roomAgents.length} agents`)));
    state.roomAgents.forEach(agent => {
      const row = el("div", { class: "room-agent" });
      row.append(el("span", { class: `agent-orb orb-${state.roomAgents.indexOf(agent) % 3}`, "aria-hidden": "true" }, agent.name.slice(0, 1)), el("div", {}, el("div", { class: "room-agent-name" }, agent.name), el("div", { class: "room-agent-state" }, agent.state || "Thinking through the request…")));
      room.append(row);
    });
    ui.activity.append(room);
  }
  if (state.activity) {
    const card = activityCard(state.activity.title, state.activity.detail, state.activity.status);
    if (state.activity.output) card.append(el("pre", { class: "tool-output" }, state.activity.output));
    ui.activity.append(card);
  }
  if (state.completedRun) {
    const feedback = el("section", { class: "run-feedback" });
    feedback.append(el("p", {}, "Did this run solve your task? Marking it succeeded creates an editable skill draft. You decide separately whether to activate it."));
    if (state.completedRun.outcome) feedback.append(el("span", { class: "feedback-status" }, `Marked ${state.completedRun.outcome}${state.completedRun.outcome === "succeeded" ? " · skill draft created" : ""}`));
    else {
      const success = el("button", { class: "small-primary", type: "button" }, "Succeeded · create draft");
      const failure = el("button", { class: "text-action", type: "button" }, "Did not succeed");
      success.addEventListener("click", () => submitOutcome("succeeded")); failure.addEventListener("click", () => submitOutcome("failed"));
      feedback.append(success, failure);
    }
    ui.activity.append(feedback);
  }
  ui.stopButton.hidden = !state.running;
  ui.sendButton.disabled = state.running || state.busy;
  ui.textarea.disabled = state.running;
  ui.providerSelect.disabled = state.running;
  ui.modelSelect.disabled = state.running;
  ui.roomCheck.disabled = state.running;
}
function setContextOpen(open) { ui.context.classList.toggle("is-hidden", !open); ui.context.inert = !open; ui.context.setAttribute("aria-hidden", String(!open)); document.body.classList.toggle("context-hidden", !open); document.querySelector("#context-toggle").setAttribute("aria-expanded", String(open)); }

function renderContext() {
  const tabs = { tasks: ui.tasksTab, files: ui.filesTab, memory: ui.memoriesTab, skills: ui.skillsTab };
  for (const [name, tab] of Object.entries(tabs)) {
    tab.classList.toggle("is-selected", name === state.contextTab);
    tab.setAttribute("aria-selected", String(name === state.contextTab));
  }
  ui.contextBody.replaceChildren();
  if (state.contextTab === "tasks") tasks.render(ui.contextBody, state.running || state.busy);
  else if (state.contextTab === "skills") renderSkills();
  else if (state.contextTab === "files") renderFiles();
  else renderMemories();
}
async function loadFiles(path = ".") {
  state.filePath = path;
  ui.contextBody.replaceChildren(el("div", { class: "context-loading" }, el("span", { class: "activity-spinner" }), "Loading files…"));
  try { state.files = await api.files(path); renderContext(); }
  catch (error) { ui.contextBody.replaceChildren(el("p", { class: "context-error" }, `Could not load files: ${error.message}`)); }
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
async function loadMemories() {
  ui.contextBody.replaceChildren(el("div", { class: "context-loading" }, el("span", { class: "activity-spinner" }), "Loading memory…"));
  try { state.memories = await api.memories(); renderContext(); }
  catch (error) { ui.contextBody.replaceChildren(el("p", { class: "context-error" }, `Could not load memory: ${error.message}`)); }
}
function renderMemories() {
  ui.contextBody.append(el("p", { class: "context-intro" }, "Facts saved here can help Horizon understand your preferences and projects."));
  const addForm = el("form", { class: "memory-form", id: "memory-form" });
  const input = el("textarea", { rows: "2", placeholder: "Add something worth remembering…", "aria-label": "New memory" });
  const scope = el("select", { "aria-label": "Memory scope" }, el("option", { value: "project" }, "Project"), el("option", { value: "user" }, "Personal"));
  addForm.append(input, el("div", { class: "memory-form-actions" }, scope, el("button", { class: "small-primary", type: "submit" }, icon("plus", 14), "Save memory")));
  addForm.addEventListener("submit", async event => {
    event.preventDefault(); const content = input.value.trim(); if (!content) return;
    try { await api.createMemory(content, scope.value); await loadMemories(); }
    catch (error) { showNotice(`Could not save memory: ${error.message}`); }
  });
  ui.contextBody.append(addForm, el("div", { class: "memory-list-heading" }, "SAVED MEMORIES"));
  if (!state.memories.length) ui.contextBody.append(el("div", { class: "context-empty" }, el("span", { class: "context-empty-mark" }, icon("brain", 19)), el("p", {}, "No memories saved yet.")));
  state.memories.forEach(memory => {
    const card = el("article", { class: "memory-card" });
    const content = el("p", { class: "memory-content" }, memory.content || "");
    const meta = el("div", { class: "memory-meta" }, el("span", {}, memory.scope || "project"), memory.source ? el("span", {}, `Source: ${memory.source}`) : null, memory.created_at ? el("time", {}, formatDate(memory.created_at)) : null);
    const actions = el("div", { class: "memory-actions" });
    const edit = el("button", { class: "text-action", type: "button" }, "Edit");
    const del = el("button", { class: "text-action danger-action", type: "button", "aria-label": "Delete memory" }, icon("trash", 13), "Delete");
    edit.addEventListener("click", async () => {
      const replacement = window.prompt("Edit memory", memory.content || "");
      if (replacement == null || replacement.trim() === "") return;
      try { await api.updateMemory(memory.id, replacement.trim()); await loadMemories(); } catch (error) { showNotice(`Could not update memory: ${error.message}`); }
    });
    del.addEventListener("click", async () => {
      try { await api.deleteMemory(memory.id); await loadMemories(); } catch (error) { showNotice(`Could not delete memory: ${error.message}`); }
    });
    actions.append(edit, del); card.append(content, meta, actions); ui.contextBody.append(card);
  });
}
async function submitOutcome(outcome) {
  const run = state.completedRun;
  if (!run || run.busy) return;
  run.busy = true; renderActivity();
  try {
    const result = await api.runOutcome(run.id, outcome);
    if (state.completedRun?.id !== run.id) return;
    state.completedRun = { ...run, outcome: result.episode?.outcome ?? outcome };
    if (result.episode) {
      state.episodes = state.episodes.map(episode => episode.id === result.episode.id ? { ...episode, ...result.episode } : episode);
      state.skillSourceEpisodes = state.skillSourceEpisodes.map(episode => episode.id === result.episode.id ? { ...episode, ...result.episode } : episode);
    }
    if (state.contextTab === "skills") await loadSkills();
    renderActivity();
  } catch (error) { showNotice(`Could not save run feedback: ${error.message}`); }
  finally { if (state.completedRun?.id === run.id) { state.completedRun.busy = false; renderActivity(); } }
}
async function loadSkills() {
  if (state.contextTab !== "skills") return;
  const token = ++state.contextToken;
  ui.contextBody.replaceChildren(el("div", { class: "context-loading" }, el("span", { class: "activity-spinner" }), "Loading skills…"));
  try {
    const [skills, episodePage] = await Promise.all([api.skills(), api.episodes()]);
    if (token !== state.contextToken || state.contextTab !== "skills") return;
    const pageIds = new Set(episodePage.episodes.map(episode => episode.id));
    const sourceIds = [...new Set(skills.map(skill => skill.evidence_episode_id).filter(id => id && !pageIds.has(id)))];
    const sources = await Promise.all(sourceIds.map(id => api.episode(id).catch(() => null)));
    if (token !== state.contextToken || state.contextTab !== "skills") return;
    state.skills = skills;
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
  ui.contextBody.append(el("p", { class: "context-intro" }, "Skills are editable workflow advice. Drafts become active only when you choose Activate."));
  const sourceById = new Map([...state.skillSourceEpisodes, ...state.episodes].map(episode => [episode.id, episode]));
  for (const status of ["draft", "active", "paused"]) {
    const items = state.skills.filter(skill => skill.status === status);
    ui.contextBody.append(el("div", { class: "memory-list-heading" }, `${status.toUpperCase()} · ${items.length}`));
    if (!items.length) { ui.contextBody.append(el("p", { class: "skills-empty" }, status === "draft" ? "Successful runs you mark can create reviewable drafts." : `No ${status} skills.`)); continue; }
    for (const skill of items) {
      const card = el("article", { class: "skill-card" });
      if (skill.builtin) {
        card.append(el("strong", {}, skill.title), el("p", {}, skill.description),
          el("details", {}, el("summary", {}, "Read built-in skill"), el("pre", { class: "tool-output" }, skill.instructions)));
        ui.contextBody.append(card);
        continue;
      }
      const title = el("input", { class: "skill-title", value: skill.title || "", maxlength: "200", "aria-label": "Skill title" });
      const description = el("textarea", { rows: "2", maxlength: "2000", "aria-label": "Skill description" }); description.value = skill.description || "";
      const instructions = el("textarea", { rows: "6", maxlength: "20000", "aria-label": "Skill instructions" }); instructions.value = skill.instructions || "";
      const episode = sourceById.get(skill.evidence_episode_id);
      card.append(el("label", {}, "Title", title), el("label", {}, "Description", description), el("label", {}, "Instructions", instructions));
      if (episode) card.append(el("p", { class: "skill-evidence" }, `Source: ${episode.goal || "Completed run"}`));
      const actions = el("div", { class: "skill-actions" });
      const save = el("button", { class: "small-primary", type: "button" }, "Save edits");
      save.addEventListener("click", async () => {
        save.disabled = true;
        try { await api.updateSkill(skill.id, { title: title.value.trim(), description: description.value.trim(), instructions: instructions.value.trim() }); await loadSkills(); }
        catch (error) { showNotice(`Could not save skill: ${error.message}`); save.disabled = false; }
      }); actions.append(save);
      if (status !== "active") {
        const activate = el("button", { class: "text-action", type: "button" }, "Activate");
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
    state.episodes = state.episodes.map(item => item.id === episode.id ? { ...item, ...result.episode } : item);
    state.skillSourceEpisodes = state.skillSourceEpisodes.map(item => item.id === episode.id ? { ...item, ...result.episode } : item);
    if (state.completedRun?.id === episode.run_id) {
      state.completedRun = { ...state.completedRun, outcome: result.episode?.outcome ?? outcome };
      renderActivity();
    }
    if (state.contextTab === "skills") await loadSkills();
  } catch (error) { showNotice(`Could not save run feedback: ${error.message}`); }
  finally { state.feedbackPending.delete(episode.run_id); if (state.contextTab === "skills") renderContext(); }
}
async function changeSkillStatus(id, status) {
  try { await api.updateSkill(id, { status }); await loadSkills(); }
  catch (error) { showNotice(`Could not update skill status: ${error.message}`); }
}
function formatDate(value) { const date = new Date(value); return Number.isNaN(date.valueOf()) ? "" : date.toLocaleDateString(undefined, { month: "short", day: "numeric" }); }

async function createConversation() {
  if (state.running) { showNotice("Stop the current run before switching to a new conversation."); return; }
  const navigationToken = ++state.navigationToken;
  state.completedRun = null;
  clearNotice(); state.busy = true; renderActivity();
  try {
    const conversation = await api.createConversation("New conversation", state.mode);
    if (navigationToken !== state.navigationToken) return;
    if (!conversation?.id) throw new Error("The server did not return a conversation ID.");
    await api.select(conversation.id);
    if (navigationToken !== state.navigationToken) return;
    state.conversations = [conversation, ...state.conversations.filter(item => item.id !== conversation.id)];
    state.currentId = conversation.id; state.messages = []; state.activity = null; state.roomAgents = [];
    state.latestRun = null; tasks.load(null);
    ui.currentTitle.textContent = conversation.title || "New conversation"; renderConversations(); renderMessages(); renderActivity();
  } catch (error) { showNotice(`Could not start a conversation: ${error.message}`); }
  finally { if (navigationToken === state.navigationToken) { state.busy = false; renderActivity(); } }
}
async function openConversation(id, publishSelection = false) {
  if (state.running) { showNotice("Stop the current run before switching conversations."); return; }
  const navigationToken = ++state.navigationToken;
  state.completedRun = null;
  clearNotice(); state.busy = true; renderActivity();
  try {
    const data = await api.conversation(id);
    if (navigationToken !== state.navigationToken) return;
    if (publishSelection) await api.select(id);
    if (navigationToken !== state.navigationToken) return;
    state.currentId = id; state.messages = data.messages; state.activity = null; state.roomAgents = [];
    const item = state.conversations.find(c => c.id === id) || data.conversation;
    ui.currentTitle.textContent = item?.title || data.conversation?.title || "Conversation";
    renderConversations(); renderMessages();
    document.querySelector("#sidebar").classList.remove("is-open");
    const runs = [...data.runs].sort((a, b) => new Date(b.created_at ?? b.started_at ?? 0) - new Date(a.created_at ?? a.started_at ?? 0));
    const latest = runs[0];
    state.latestRun = latest?.id ?? null;
    tasks.load(state.latestRun);
    state.mode = normalizeRunMode(latest?.mode ?? data.conversation?.mode);
    ui.roomCheck.checked = state.mode === "room";
    if (latest && ["queued", "pending", "running", "started", "in_progress"].includes(String(latest.status ?? "").toLowerCase())) {
      reconnectRun(latest);
    } else if (latest && ["incomplete", "interrupted", "abandoned", "failed", "cancelled", "canceled", "completed", "complete", "succeeded"].includes(String(latest.status ?? "").toLowerCase())) {
      const status = String(latest.status).toLowerCase();
      const completedRunId = latest.id ?? latest.run_id;
      state.completedRun = ["completed", "complete", "succeeded"].includes(status) && completedRunId ? { id: completedRunId } : null;
      if (state.completedRun?.id) api.runEpisode(completedRunId).then(episode => {
        if (navigationToken === state.navigationToken && state.completedRun?.id === completedRunId && episode.outcome !== "unrated") {
          state.completedRun.outcome = episode.outcome; renderActivity();
        }
      }).catch(() => {});
      const failed = ["failed", "incomplete", "interrupted", "abandoned"].includes(status);
      const stopped = status === "cancelled" || status === "canceled";
      state.activity = { title: failed ? "Run did not complete" : stopped ? "Run stopped" : "Last run completed", detail: failed ? latest.error || "The previous run ended before it completed." : stopped ? "The previous run was cancelled." : "The previous run completed.", status: failed ? "failed" : "done" };
      renderActivity();
    }
  } catch (error) { showNotice(`Could not open conversation: ${error.message}`); }
  finally { if (navigationToken === state.navigationToken) { state.busy = false; renderActivity(); } }
}
function reconnectRun(run) {
  const runId = run.id ?? run.run_id;
  if (!runId) return;
  state.runId = runId; state.runConversationId = state.currentId; state.running = true;
  state.latestRun = runId;
  tasks.load(runId);
  state.mode = normalizeRunMode(run.mode); ui.roomCheck.checked = state.mode === "room";
  const runProvider = run.provider ?? run.provider_id;
  if (runProvider && state.config.providers.some(p => p.id === runProvider)) { state.provider = runProvider; ui.providerSelect.value = runProvider; setupModels(); }
  const runModel = run.model ?? run.model_id;
  if (runModel && currentProvider()?.models.includes(runModel)) { state.model = runModel; ui.modelSelect.value = runModel; }
  state.activity = { title: "Run in progress", detail: "Reconnected to the active run", status: "working" };
  attachRunStream(runId, state.currentId);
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
function attachRunStream(runId, conversationId) {
  state.source?.close();
  state.seenEventIds = seenEventsForRun(runId);
  state.source = api.events(runId);
  state.source.onmessage = raw => {
    if (state.runId !== runId || state.runConversationId !== conversationId || state.currentId !== conversationId) return;
    const event = normalizeEvent(raw); if (!event) return;
    if (event.id != null) {
      const id = String(event.id);
      if (state.seenEventIds.has(id)) return;
      state.seenEventIds.add(id);
      try { sessionStorage.setItem(`horizon:events:${runId}`, JSON.stringify([...state.seenEventIds])); } catch { /* event IDs are also deduplicated by persisted message ID */ }
    }
    handleRunEvent(event);
  };
  state.source.onerror = async () => {
    if (state.runId === runId && state.runConversationId === conversationId && state.running) {
      state.activity = { title: "Reconnecting to run", detail: "Waiting for the event stream…", status: "working" };
      renderActivity();
      try {
        const { run } = await api.run(runId);
        if (state.runId !== runId || !state.running) return;
        const terminal = { completed: "run_completed", incomplete: "run_incomplete", failed: "run_failed",
          interrupted: "run_interrupted", cancelled: "run_cancelled" }[run.status];
        if (terminal) handleRunEvent({ kind: terminal, data: run });
      } catch { /* EventSource keeps trying while the API is unreachable. */ }
    }
  };
}
function handleRunEvent(event) {
  if (!event) return;
  const d = event.data ?? {};
  switch (event.kind) {
    case "run_started": state.activity = { title: "Starting run", detail: state.model, status: "working" }; break;
    case "checklist": tasks.update(d.criteria); break;
    case "agent_started": {
      const name = d.agent ?? d.name ?? "Agent";
      if (state.mode === "room" || ui.roomCheck.checked) {
        const existing = state.roomAgents.find(a => a.name === name);
        if (existing) existing.state = d.status || "Working on the request…";
        else state.roomAgents.push({ name, state: d.status || "Working on the request…" });
      }
      state.activity = { title: `${name} is working`, detail: d.task ?? d.status ?? "Working through the request", status: "working" }; break;
    }
    case "message": {
      const message = d.message && typeof d.message === "object" ? d.message : d;
      const content = message.content ?? message.text ?? "";
      if (content || message.role === "assistant_tool_call" || Array.isArray(message.tool_calls) || message.role === "tool") {
        const id = message.id ?? (event.id == null ? null : `live-${state.runId}-${event.id}`);
        if (id && !state.messages.some(m => String(m.id) === String(id))) state.messages.push({ ...message, id, role: message.role || "assistant", content, agent: message.agent ?? d.agent });
        const agent = state.roomAgents.find(a => a.name === (message.agent ?? d.agent)); if (agent) { agent.content = content; agent.state = "Shared a perspective"; }
        if (id) renderMessages();
      }
      break;
    }
    case "tool_started": {
      const tool = d.tool ?? d.name ?? "a tool";
      const args = d.arguments == null ? "Working with workspace context" : typeof d.arguments === "string" ? d.arguments : JSON.stringify(d.arguments, null, 2);
      state.activity = { title: `Using ${tool}`, detail: d.description ?? args, status: "working" }; break;
    }
    case "tool_result": {
      const tool = d.tool ?? d.name;
      const result = d.result ?? d.output ?? d.content ?? d;
      const output = typeof sanitizedToolResult(result) === "string" ? sanitizedToolResult(result) : JSON.stringify(sanitizedToolResult(result), null, 2);
      state.activity = { title: tool ? `${tool} complete` : "Tool complete", detail: "Tool output", output, status: "done" }; break;
    }
    case "agent_completed": {
      const name = d.agent ?? d.name; const agent = state.roomAgents.find(a => a.name === name); if (agent) agent.state = "Finished";
      state.activity = { title: `${name || "Agent"} finished`, detail: "Perspective added to the discussion", status: "done" }; break;
    }
    case "run_completed": state.activity = null; state.completedRun = { id: state.runId }; finishRun(); return;
    case "run_failed": state.completedRun = null; state.activity = { title: "Run failed", detail: d.error ?? d.message ?? "The run could not be completed.", status: "failed" }; showNotice(`Run failed: ${d.error ?? d.message ?? "The server could not complete the request."}`); finishRun(false); return;
    case "run_incomplete": state.completedRun = null; state.activity = { title: "Run incomplete", detail: d.error ?? "Review the acceptance criteria.", status: "failed" }; finishRun(false); return;
    case "run_cancelled": state.completedRun = null; state.activity = { title: "Run stopped", detail: "The run was cancelled.", status: "done" }; finishRun(false); return;
    case "run_interrupted": {
      state.completedRun = null;
      const reason = d.error ?? d.message ?? "The run ended before it completed.";
      state.activity = { title: "Run interrupted", detail: reason, status: "failed" };
      showNotice(`Run interrupted: ${reason}`); finishRun(false); return;
    }
    default: break;
  }
  renderActivity();
}
async function finishRun(refresh = true) {
  const conversationId = state.runConversationId;
  const runId = state.runId;
  const runGeneration = state.runGeneration;
  const navigationToken = state.navigationToken;
  state.running = false; renderActivity();
  if (state.source) { state.source.close(); state.source = null; }
  state.runId = null; state.runConversationId = null;
  if (runId) tasks.load(runId);
  if (refresh && conversationId) {
    try {
      const data = await api.conversation(conversationId);
      if (runGeneration !== state.runGeneration || navigationToken !== state.navigationToken || state.currentId !== conversationId || state.completedRun?.id !== runId) return;
      state.messages = data.messages; renderMessages();
      const conversations = await api.conversations();
      if (runGeneration !== state.runGeneration || navigationToken !== state.navigationToken || state.currentId !== conversationId || state.completedRun?.id !== runId) return;
      state.conversations = conversations; renderConversations();
      {
        const item = state.conversations.find(c => c.id === conversationId);
        if (item?.title) ui.currentTitle.textContent = item.title;
        if (state.contextTab === "files") await loadFiles(state.filePath);
        else if (state.contextTab === "memory") await loadMemories();
        else if (state.contextTab === "skills") await loadSkills();
      }
    }
    catch { /* streamed content remains visible if refresh is temporarily unavailable */ }
  }
}
async function submitMessage(event) {
  event.preventDefault();
  const content = ui.textarea.value.trim(); if (!content || state.running || state.busy) return;
  clearNotice();
  if (!tasks.profile() && (!currentProvider()?.configured || !state.model)) {
    showNotice("Select a configured provider and model, or a saved agent profile."); return;
  }
  state.completedRun = null;
  state.runGeneration += 1;
  let conversationId = state.currentId;
  if (!conversationId) { await createConversation(); conversationId = state.currentId; if (!conversationId) return; }
  const text = ui.textarea.value.trim();
  const optimisticId = `local-${crypto.randomUUID()}`;
  state.busy = true; state.activity = { title: "Starting run", detail: "", status: "working" }; state.roomAgents = []; renderActivity();
  try {
    const setup = await tasks.prepare(state.mode);
    const model = setup.agent ? {} : { provider: state.provider, model: state.model };
    const run = await api.createRun(conversationId, { content: text, ...model, mode: state.mode, ...setup });
    const runId = run?.id ?? run?.run_id;
    if (!runId) throw new Error("The server did not return a run ID.");
    ui.textarea.value = ""; autoSize();
    state.messages.push({ id: optimisticId, role: "user", content: text });
    renderMessages();
    reconnectRun(run);
  } catch (error) {
    state.running = false; state.activity = { title: "Could not start run", detail: error.message, status: "failed" }; showNotice(`Could not send message: ${error.message}`); renderActivity();
  } finally {
    state.busy = false; renderActivity();
    if (state.contextTab === "tasks") renderContext();
  }
}
async function stopRun() {
  if (!state.runId) return;
  ui.stopButton.disabled = true;
  try { await api.cancelRun(state.runId); state.activity = { title: "Stopping run", detail: "Cancellation requested…", status: "working" }; renderActivity(); }
  catch (error) { showNotice(`Could not stop the run: ${error.message}`); }
  finally { ui.stopButton.disabled = false; }
}
function autoSize() { ui.textarea.style.height = "auto"; ui.textarea.style.height = `${Math.min(ui.textarea.scrollHeight, 180)}px`; }
function providerHelp() {
  const configured = state.config?.providers?.filter(p => p.configured).map(p => p.label) ?? [];
  const lines = ["Provider setup", "", configured.length ? `Ready: ${configured.join(", ")}` : "No provider is configured yet.", "", "Set provider profiles on the Horizon server, then restart it. Ollama uses OLLAMA_ENDPOINT. OpenAI-compatible providers use OPENAI_BASE_URL, OPENAI_MODEL, and OPENAI_API_KEY. Do not paste secrets into this page."];
  showNotice(lines.join(" "), "info");
}

document.querySelector("#new-chat").addEventListener("click", createConversation);
ui.providerSelect.addEventListener("change", () => { state.provider = ui.providerSelect.value; state.model = ""; setupModels(); });
ui.modelSelect.addEventListener("change", () => { state.model = ui.modelSelect.value; });
ui.roomCheck.addEventListener("change", () => { state.mode = ui.roomCheck.checked ? "room" : "chat"; });
ui.composerCard.addEventListener("submit", submitMessage);
ui.textarea.addEventListener("input", autoSize);
ui.textarea.addEventListener("keydown", event => { if (event.key === "Enter" && !event.shiftKey && !event.isComposing) { event.preventDefault(); ui.composerCard.requestSubmit(); } });
ui.stopButton.addEventListener("click", stopRun);
document.querySelector("#context-toggle").addEventListener("click", () => setContextOpen(ui.context.classList.contains("is-hidden")));
document.querySelector("#context-close").addEventListener("click", () => setContextOpen(false));
ui.tasksTab.addEventListener("click", () => { state.contextTab = "tasks"; renderContext(); tasks.configuration().catch(error => showNotice(error.message)); });
ui.filesTab.addEventListener("click", () => { state.contextTab = "files"; renderContext(); if (!state.files.length) loadFiles(); });
ui.memoriesTab.addEventListener("click", () => { state.contextTab = "memory"; renderContext(); loadMemories(); });
ui.skillsTab.addEventListener("click", () => { state.contextTab = "skills"; loadSkills(); });
document.querySelector("#provider-info").addEventListener("click", providerHelp);
document.querySelector("#menu-toggle").addEventListener("click", () => document.querySelector("#sidebar").classList.toggle("is-open"));
document.addEventListener("click", event => { if (window.innerWidth <= 760 && document.querySelector("#sidebar").classList.contains("is-open") && !event.target.closest("#sidebar") && !event.target.closest("#menu-toggle")) document.querySelector("#sidebar").classList.remove("is-open"); });
document.addEventListener("keydown", event => { if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") { event.preventDefault(); createConversation(); } });

async function init() {
  try {
    state.config = await api.config();
    const workspace = state.config.workspace || "Workspace";
    ui.workspace.textContent = workspace.split(/[\\/]/).filter(Boolean).at(-1) || workspace;
    ui.workspace.title = workspace;
    ui.workspace.setAttribute("aria-label", `Workspace path: ${workspace}`);
    setupProviderSelects();
    await syncWorkspace(true);
    await tasks.configuration();
    state.files = await api.files(".").catch(() => []); renderContext();
  } catch (error) {
    renderMessages(); renderConversations();
    showNotice(`Horizon could not reach its API: ${error.message}. Check that the server is running and serves this page at /.`);
  }
}

async function syncWorkspace(force = false) {
  if (state.sharedSync || document.hidden && !force) return;
  state.sharedSync = true;
  const navigation = state.navigationToken;
  try {
    const [conversations, selection] = await Promise.all([api.conversations(), api.selection()]);
    if (navigation !== state.navigationToken) return;
    state.conversations = conversations; renderConversations();
    if (state.running || state.busy) return;
    const desired = conversations.find(item => item.id === selection.conversation_id)
      ?? conversations.find(item => item.id === state.currentId) ?? conversations[0];
    if (!desired) {
      if (state.currentId) {
        state.currentId = null; state.messages = []; state.latestRun = null; state.completedRun = null;
        state.activity = null; state.roomAgents = []; tasks.load(null); renderActivity();
        ui.currentTitle.textContent = "New conversation";
      }
      renderMessages(); return;
    }
    if (desired.id !== state.currentId || desired.updated_at !== state.sharedUpdated) {
      state.sharedUpdated = desired.updated_at;
      await openConversation(desired.id);
    } else {
      ui.currentTitle.textContent = desired.title;
    }
  } finally {
    state.sharedSync = false;
  }
}
init();
window.setInterval(() => syncWorkspace().catch(() => {}), 3000);
