const API = "/api";

async function request(path, options = {}) {
  const response = await fetch(`${API}${path}`, {
    ...options,
    headers: { ...(options.body ? { "Content-Type": "application/json" } : {}), ...options.headers },
  });
  const body = response.status === 204 ? null : await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(body?.detail || body?.error || `Request failed (${response.status})`);
  }
  return body;
}

const listFrom = (body, key) => Array.isArray(body) ? body : Array.isArray(body?.[key]) ? body[key] : [];
export const api = {
  async config() {
    const raw = await request("/config");
    return { providers: listFrom(raw, "providers").map(p => ({
      id: String(p.id ?? p.name ?? ""), label: p.label ?? p.name ?? p.id ?? "Provider",
      models: listFrom(p, "models").map(m => typeof m === "string" ? m : m.id ?? m.name).filter(Boolean),
      default_model: p.default_model ?? p.defaultModel ?? "", configured: Boolean(p.configured),
    })), default_provider: raw?.default_provider ?? raw?.defaultProvider ?? "", workspace: raw?.workspace ?? "Workspace", terminal_enabled: Boolean(raw?.terminal_enabled ?? raw?.terminalEnabled) };
  },
  async conversations() { return listFrom(await request("/conversations"), "conversations"); },
  selection() { return request("/selection"); },
  select(id) { return request("/selection", { method: "PUT", body: JSON.stringify({ conversation_id: id }) }); },
  async createConversation(title, mode) { const b = await request("/conversations", { method: "POST", body: JSON.stringify({ title, mode }) }); return b?.conversation ?? b; },
  async conversation(id) {
    const b = await request(`/conversations/${encodeURIComponent(id)}`);
    return { conversation: b?.conversation ?? {}, messages: listFrom(b, "messages"), runs: listFrom(b, "runs") };
  },
  async createRun(id, payload) { const b = await request(`/conversations/${encodeURIComponent(id)}/runs`, { method: "POST", body: JSON.stringify(payload) }); return b?.run ?? b; },
  events(id) { return new EventSource(`${API}/runs/${encodeURIComponent(id)}/events`); },
  async cancelRun(id) { return request(`/runs/${encodeURIComponent(id)}/cancel`, { method: "POST" }); },
  run(id) { return request(`/runs/${encodeURIComponent(id)}`); },
  artifact(id, step) { return request(`/runs/${encodeURIComponent(id)}/artifacts/${encodeURIComponent(step)}`); },
  resumeRun(id) { return request(`/runs/${encodeURIComponent(id)}/resume`, { method: "POST" }); },
  agents() { return request("/agents"); },
  repositories() { return request("/repositories"); },
  registerRepo(path) { return request("/repositories", { method: "POST", body: JSON.stringify({ path }) }); },
  createTask(repository_id) { return request("/coding/tasks", { method: "POST", body: JSON.stringify({ repository_id }) }); },
  task(id) { return request(`/coding/tasks/${encodeURIComponent(id)}`); },
  reviewTask(id) { return request(`/coding/tasks/${encodeURIComponent(id)}/review`); },
  decideTask(id, decision, digest) { return request(`/coding/tasks/${encodeURIComponent(id)}/decision`, {
    method: "POST", body: JSON.stringify({ decision, digest }),
  }); },
  async memories() { return listFrom(await request("/memories"), "memories"); },
  async createMemory(content, scope) { const b = await request("/memories", { method: "POST", body: JSON.stringify({ content, scope }) }); return b?.memory ?? b; },
  async updateMemory(id, content) { return request(`/memories/${encodeURIComponent(id)}`, { method: "PATCH", body: JSON.stringify({ content }) }); },
  async deleteMemory(id) { return request(`/memories/${encodeURIComponent(id)}`, { method: "DELETE" }); },
  async episodes(limit = 100, offset = 0) {
    const body = await request(`/episodes?limit=${encodeURIComponent(limit)}&offset=${encodeURIComponent(offset)}`);
    return { episodes: listFrom(body, "episodes"), total: Number(body?.total ?? 0), offset: Number(body?.offset ?? offset), limit: Number(body?.limit ?? limit) };
  },
  async episode(id) { const body = await request(`/episodes/${encodeURIComponent(id)}`); return body?.episode ?? body; },
  async runEpisode(id) { const body = await request(`/runs/${encodeURIComponent(id)}/episode`); return body?.episode ?? body; },
  async runOutcome(id, outcome) { return request(`/runs/${encodeURIComponent(id)}/outcome`, { method: "POST", body: JSON.stringify({ outcome }) }); },
  async skills(status) { return listFrom(await request(`/skills${status ? `?status=${encodeURIComponent(status)}` : ""}`), "skills"); },
  async skill(id) { const body = await request(`/skills/${encodeURIComponent(id)}`); return body?.skill ?? body; },
  async updateSkill(id, changes) { const body = await request(`/skills/${encodeURIComponent(id)}`, { method: "PATCH", body: JSON.stringify(changes) }); return body?.skill ?? body; },
  async files(path = ".") { return listFrom(await request(`/files?path=${encodeURIComponent(path)}`), "files"); },
  async fileContent(path) { return request(`/files/content?path=${encodeURIComponent(path)}`); },
};
