const API = "/api";

async function request(path, options = {}) {
  const response = await fetch(`${API}${path}`, {
    ...options,
    headers: { ...(options.body ? { "Content-Type": "application/json" } : {}), ...options.headers },
  });
  return readBody(response);
}

async function readBody(response) {
  const body = response.status === 204 ? null : await response.json().catch(() => null);
  if (!response.ok) {
    const error = new Error(body?.detail || body?.error || `Request failed (${response.status})`);
    error.status = response.status;
    throw error;
  }
  return body;
}

const polled = new Map();
/** For what the page asks again and again. While nothing changed, the server sends nothing and this returns the same object. */
async function poll(path) {
  const known = polled.get(path);
  const response = await fetch(`${API}${path}`, { cache: "no-store", headers: known ? { "If-None-Match": known.tag } : {} });
  if (response.status === 304 && known) return known.body;
  const body = await readBody(response), tag = response.headers.get("ETag");
  if (tag) polled.set(path, { tag, body }); else polled.delete(path);
  return body;
}

const listFrom = (body, key) => Array.isArray(body) ? body : Array.isArray(body?.[key]) ? body[key] : [];
function normalizeConversation(body) {
  return {
    conversation: body?.conversation ?? {}, messages: listFrom(body, "messages"), runs: listFrom(body, "runs"),
    modelSelection: body?.model_selection ?? {}, hasMoreMessages: Boolean(body?.history?.has_more),
    nextMessageBefore: body?.history?.before ?? null, historyEventCursor: Number(body?.history?.event_cursor ?? 0),
    pagedMessages: body?.history != null,
  };
}
export const api = {
  async config(refresh = false) {
    const raw = await request(refresh ? "/config?refresh=true" : "/config", { cache: "no-store" });
    return { providers: listFrom(raw, "providers").map(p => ({
      id: String(p.id ?? p.name ?? ""), label: p.label ?? p.name ?? p.id ?? "Provider",
      models: listFrom(p, "models").map(m => typeof m === "string" ? m : m.id ?? m.name).filter(Boolean),
      default_model: p.default_model ?? p.defaultModel ?? "", configured: Boolean(p.configured),
      connection: p.connection ?? "", detail: p.detail ?? "",
      modelDetails: p.model_details ?? {}, usage: listFrom(p, "usage"),
    })), default_provider: raw?.default_provider ?? raw?.defaultProvider ?? "", workspace: raw?.workspace ?? "Workspace", terminal_enabled: Boolean(raw?.terminal_enabled ?? raw?.terminalEnabled) };
  },
  async conversations() { return listFrom(await poll("/conversations"), "conversations"); },
  async workspaceStartup() {
    const body = await request("/workspace/startup");
    return { conversations: listFrom(body, "conversations"), selected: body?.selected ? normalizeConversation(body.selected) : null };
  },
  selection() { return request("/selection"); },
  codexLogin() { return request("/providers/codex/login", { method: "POST" }); },
  codexLoginStatus() { return request("/providers/codex/login", { cache: "no-store" }); },
  select(id) { return request("/selection", { method: "PUT", body: JSON.stringify({ conversation_id: id }) }); },
  async createConversation(title, mode, { agents = [], reuseEmpty = true } = {}) { const b = await request("/conversations", { method: "POST", body: JSON.stringify({ title, mode, agents, reuse_empty: reuseEmpty }) }); return b?.conversation ?? b; },
  async conversation(id, { messageLimit, before } = {}) {
    const query = new URLSearchParams();
    if (messageLimit != null) query.set("message_limit", String(messageLimit));
    if (before != null) query.set("before_message", String(before));
    const suffix = query.size ? `?${query}` : "";
    return normalizeConversation(await request(`/conversations/${encodeURIComponent(id)}${suffix}`));
  },
  setConversationModel(id, provider, model) {
    return request(`/conversations/${encodeURIComponent(id)}/model`, {
      method: "PUT", body: JSON.stringify({ provider, model }),
    });
  },
  changeConversation(id, changes) { return request(`/conversations/${encodeURIComponent(id)}`, { method: "PATCH", body: JSON.stringify(changes) }); },
  async createRun(id, payload) { const b = await request(`/conversations/${encodeURIComponent(id)}/runs`, { method: "POST", body: JSON.stringify(payload) }); return b?.run ?? b; },
  events(id, after = 0) {
    const cursor = Number(after);
    const suffix = Number.isInteger(cursor) && cursor > 0 ? `?after=${cursor}` : "";
    return new EventSource(`${API}/runs/${encodeURIComponent(id)}/events${suffix}`);
  },
  async cancelRun(id) { return request(`/runs/${encodeURIComponent(id)}/cancel`, { method: "POST" }); },
  run(id) { return request(`/runs/${encodeURIComponent(id)}`); },
  async runSteps(id) { return listFrom(await request(`/runs/${encodeURIComponent(id)}/steps`), "steps"); },
  artifact(id, step) { return request(`/runs/${encodeURIComponent(id)}/artifacts/${encodeURIComponent(step)}`); },
  async conversationRuns(id) {
    const body = await request(`/conversations/${encodeURIComponent(id)}/runs`);
    const runs = listFrom(body, "runs");
    return { runs, total: Number(body?.total ?? runs.length) };
  },
  async uncertainSteps(id) {
    const body = await request(`/runs/${encodeURIComponent(id)}/uncertain`);
    if (!Array.isArray(body?.steps)) throw new Error("Unknown actions could not be read");
    return body.steps;
  },
  resolveStep(runId, stepId, outcome, note = "") {
    return request(`/runs/${encodeURIComponent(runId)}/steps/${encodeURIComponent(stepId)}/resolution`, {
      method: "POST", body: JSON.stringify({ outcome, note }),
    });
  },
  exportRun(id) { return request(`/runs/${encodeURIComponent(id)}/export`); },
  deleteAgent(name) { return request(`/agents/${encodeURIComponent(name)}`, { method: "DELETE" }); },
  resumeRun(id) { return request(`/runs/${encodeURIComponent(id)}/resume`, { method: "POST" }); },
  async agents() {
    const body = await request("/agents");
    return { agents: listFrom(body, "agents"), sources: body?.sources ?? {}, roomRoles: listFrom(body, "room_roles") };
  },
  saveAgent(name, config) { return request(`/agents/${encodeURIComponent(name)}`, { method: "PUT", body: JSON.stringify(config) }); },
  repositories() { return request("/repositories"); },
  task(id) { return request(`/coding/tasks/${encodeURIComponent(id)}`); },
  reviewTask(id) { return request(`/coding/tasks/${encodeURIComponent(id)}/review`); },
  decideTask(id, decision, digest) { return request(`/coding/tasks/${encodeURIComponent(id)}/decision`, {
    method: "POST", body: JSON.stringify({ decision, digest, ...(decision === "discarded" ? { confirm: true } : {}) }),
  }); },
  async memories(query = "") {
    const suffix = query.trim() ? `?q=${encodeURIComponent(query.trim())}` : "";
    return listFrom(await request(`/memories${suffix}`), "memories");
  },
  forgetMemory(id) { return request(`/memories/${encodeURIComponent(id)}`, { method: "DELETE" }); },
  async suggestions(status = "pending") {
    return listFrom(await request(`/suggestions?status=${encodeURIComponent(status)}`), "suggestions");
  },
  decideSuggestion(id, decision) { return request(`/suggestions/${encodeURIComponent(id)}/${encodeURIComponent(decision)}`, { method: "POST", body: "{}" }); },
  startSuggestion(id) { return request(`/suggestions/${encodeURIComponent(id)}/start`, { method: "POST", body: "{}" }); },
  async goals() { return listFrom(await poll("/goals?all=true"), "goals"); },
  async startGoal(payload) { return (await request("/goals", { method: "POST", body: JSON.stringify(payload) })).goal; },
  changeGoal(id, action, payload = {}) {
    return request(`/goals/${encodeURIComponent(id)}/${encodeURIComponent(action)}`, { method: "POST", body: JSON.stringify(payload) });
  },
  teamChat(before) { return before ? request(`/team-chat?before=${encodeURIComponent(before)}`, { cache: "no-store" }) : poll("/team-chat"); },
  pauseTeam(paused) { return request("/team-chat", { method: "PUT", body: JSON.stringify({ paused }) }); },
  writeToTeam(text, to) { return request("/team-chat/messages", { method: "POST", body: JSON.stringify({ text, to }) }); },
  leads() { return poll("/leads"); },
  setLead(id, enabled, choice) { return request(`/conversations/${encodeURIComponent(id)}/lead`, { method: "PUT", body: JSON.stringify({ enabled, ...(choice ? { choice } : {}) }) }); },
  workers() { return request("/workers", { cache: "no-store" }); },
  arc() { return poll("/arc"); },
  openArc() { return request("/arc/open", { method: "POST", body: "{}" }); },
  setArc(changes) { return request("/arc", { method: "PATCH", body: JSON.stringify(changes) }); },
  setArcGoal(text, asked) { return request("/arc/goal", { method: "PUT", body: JSON.stringify({ text, ...(asked ? { asked: { from: asked.from, text: asked.text } } : {}) }) }); },
  checkArc() { return request("/arc/check", { method: "POST", body: "{}" }); },
  decideArc(id, action, payload = {}) { return request(`/arc/steps/${encodeURIComponent(id)}/${action}`, { method: "POST", body: JSON.stringify(payload) }); },
  startThread(id, payload) { return request(`/conversations/${encodeURIComponent(id)}/threads`, { method: "POST", body: JSON.stringify(payload) }); },
  changeThread(id, action, payload = {}) {
    return request(`/threads/${encodeURIComponent(id)}/${encodeURIComponent(action)}`, { method: "POST", body: JSON.stringify(payload) });
  },
  memoryDocument(name) { return request(`/memory/documents/${encodeURIComponent(name)}`); },
  saveMemoryDocument(name, content) { return request(`/memory/documents/${encodeURIComponent(name)}`, {
    method: "PUT", body: JSON.stringify({ content }),
  }); },
  commitments(conversationId) { return request(`/conversations/${encodeURIComponent(conversationId)}/commitments`); },
  createCommitment(conversationId, text) { return request(`/conversations/${encodeURIComponent(conversationId)}/commitments`, { method: "POST", body: JSON.stringify({ text }) }); },
  updateCommitment(conversationId, commitmentId, changes) { return request(`/conversations/${encodeURIComponent(conversationId)}/commitments/${encodeURIComponent(commitmentId)}`, { method: "PATCH", body: JSON.stringify(changes) }); },
  async episodes(limit = 100, offset = 0) {
    const body = await request(`/episodes?limit=${encodeURIComponent(limit)}&offset=${encodeURIComponent(offset)}`);
    return { episodes: listFrom(body, "episodes"), total: Number(body?.total ?? 0), offset: Number(body?.offset ?? offset), limit: Number(body?.limit ?? limit) };
  },
  async episode(id) { const body = await request(`/episodes/${encodeURIComponent(id)}`); return body?.episode ?? body; },
  async runEpisode(id) { const body = await request(`/runs/${encodeURIComponent(id)}/episode`); return body?.episode ?? body; },
  async runOutcome(id, outcome) { return request(`/runs/${encodeURIComponent(id)}/outcome`, { method: "POST", body: JSON.stringify({ outcome }) }); },
  async skills(status) { return listFrom(await request(`/skills${status ? `?status=${encodeURIComponent(status)}` : ""}`), "skills"); },
  skillTests() { return request("/skills/tests"); },
  async updateSkill(id, changes) { const body = await request(`/skills/${encodeURIComponent(id)}`, { method: "PATCH", body: JSON.stringify(changes) }); return body?.skill ?? body; },
  schedules(id) { return request(`/conversations/${encodeURIComponent(id)}/schedules`, { cache: "no-store" }); },
  createSchedule(id, schedule) { return request(`/conversations/${encodeURIComponent(id)}/schedules`, { method: "POST", body: JSON.stringify(schedule) }); },
  scheduleAction(id, action, revision) { return request(`/schedules/${encodeURIComponent(id)}/${action}`, { method: "POST", body: JSON.stringify({ revision }) }); },
  async files(path = ".") { return listFrom(await request(`/files?path=${encodeURIComponent(path)}`), "files"); },
  async fileContent(path) { return request(`/files/content?path=${encodeURIComponent(path)}`); },
};
