import { api } from "./api.js";
import { el } from "./components.js";

function button(text, action, disabled = false) {
  const node = el("button", { class: "small-primary", type: "button", disabled }, text);
  node.addEventListener("click", action);
  return node;
}

function pretty(value) {
  return typeof value === "string" ? value : JSON.stringify(value, null, 2);
}

export function createTaskPanel({ changed, notice, resume, getConversationId = () => null,
  getDraftKey = getConversationId, canConfigureRun = () => true }) {
  let id = null, detail = null, checklist = null, review = null, task = null, pending = false;
  let sequence = 0, repositories = [], agents = [], configurationPromise = null, configurationLoadedAt = 0, lastRunLoadAt = 0;
  let commitmentConversationId = null, commitments = [], commitmentsLoaded = false, commitmentLoading = false;
  let commitmentRequest = 0, commitmentError = "";
  const draft = { repository: "", directory: "", verification: "", agent: "" };
  const commitmentDrafts = new Map();
  const overrideDrafts = new Map();

  function memoryOverrides(key) {
    return [...new Set((overrideDrafts.get(key) ?? "").split(",").map(value => value.trim()).filter(Boolean))];
  }

  async function call(action) {
    if (pending) return;
    pending = true;
    changed();
    try { await action(); } catch (error) { notice(error.message); }
    finally { pending = false; changed(); }
  }

  async function load(runId, { reset = false, force = false } = {}) {
    trackCommitments(getConversationId());
    const now = Date.now();
    if (!force && !reset && runId === id && runId && now - lastRunLoadAt < 750) return;
    if (runId !== id || reset) {
      id = runId; detail = null; review = null; task = null; checklist = null;
      changed();
    }
    lastRunLoadAt = now;
    const version = ++sequence;
    if (!id) { changed(); return; }
    try {
      const result = await api.run(id);
      if (version !== sequence) return;
      detail = result;
      checklist = detail.criteria;
      if (detail.run.status !== "running" && detail.inputs?.task_id) {
        try {
          const entry = await api.task(detail.inputs.task_id);
          if (version !== sequence) return;
          task = entry.task;
          if (task.status === "discarded") { review = null; changed(); return; }
          const value = await api.reviewTask(detail.inputs.task_id);
          if (version !== sequence) return;
          review = value; task = value.task;
        } catch {
          if (version !== sequence) return;
          review = null;
        }
      }
      changed();
    } catch (error) { if (version === sequence) notice(error.message); }
  }

  async function configuration(force = false) {
    if (!force && configurationPromise) return configurationPromise;
    if (!force && configurationLoadedAt && Date.now() - configurationLoadedAt < 15000) return;
    if (force) configurationLoadedAt = 0;
    const request = Promise.all([api.repositories(), api.agents()]).then(([repos, profiles]) => {
      if (configurationPromise !== request) return;
      repositories = repos.repositories;
      agents = profiles.agents;
      if (!agents.some(item => item.name === draft.agent)) draft.agent = "";
      if (!repositories.some(item => item.id === draft.repository)) draft.repository = "";
      configurationLoadedAt = Date.now();
      changed();
    }).finally(() => {
      if (configurationPromise === request) configurationPromise = null;
    });
    configurationPromise = request;
    return request;
  }

  async function prepare(mode) {
    const payload = draft.agent ? { agent: draft.agent } : {};
    if (!draft.repository || mode === "room") return payload;
    if (draft.verification.trim()) {
      let argv;
      try { argv = JSON.parse(draft.verification); }
      catch { throw new Error("Enter the verification command as a JSON array of arguments."); }
      if (!Array.isArray(argv) || !argv.length || argv.some(value => typeof value !== "string" || !value.trim())) {
        throw new Error("Enter a non-empty verification command as a JSON array of strings.");
      }
      payload.verification = argv;
    }
    payload.mode = "coding";
    payload.task_id = (await api.createTask(draft.repository)).task.id;
    return payload;
  }

  function trackCommitments(conversationId) {
    if (commitmentConversationId === conversationId) return;
    commitmentConversationId = conversationId;
    commitmentRequest += 1;
    commitments = [];
    commitmentsLoaded = false;
    commitmentLoading = false;
    commitmentError = "";
  }

  async function loadCommitments(conversationId) {
    if (!conversationId || getConversationId() !== conversationId) return;
    const requestId = ++commitmentRequest;
    commitmentLoading = true;
    commitmentError = "";
    try {
      const result = await api.commitments(conversationId);
      if (requestId !== commitmentRequest || getConversationId() !== conversationId) return;
      commitments = result.commitments;
      commitmentsLoaded = true;
    } catch (error) {
      if (requestId === commitmentRequest && getConversationId() === conversationId) {
        commitmentError = `Could not load commitments: ${error.message}`;
      }
    } finally {
      if (requestId === commitmentRequest && getConversationId() === conversationId) {
        commitmentLoading = false;
        changed();
      }
    }
  }

  function renderCommitments(container, conversationId, busy) {
    container.append(el("section", { class: "commitment-section" }, el("h3", {}, "Commitments")));
    trackCommitments(conversationId);
    if (!conversationId) {
      container.append(el("p", { class: "context-intro" }, "Start a conversation to track open commitments."));
      return;
    }
    if (!commitmentsLoaded && !commitmentLoading && !commitmentError) {
      void loadCommitments(conversationId);
    }
    if (commitmentError) {
      container.append(el("p", { class: "context-error" }, commitmentError),
        button("Retry", () => loadCommitments(conversationId), pending));
    } else if (!commitmentsLoaded) {
      container.append(el("p", { class: "context-intro" }, "Loading commitments…"));
    } else {
      const open = commitments.filter(item => (item.status || "open") === "open");
      const resolved = commitments.filter(item => item.status !== "open");
      if (!open.length) container.append(el("p", { class: "context-intro" }, "No open commitments."));
      for (const item of [...open, ...resolved]) {
        const row = el("article", { class: `commitment-card${item.status !== "open" ? " is-resolved" : ""}` },
          el("p", {}, item.text || item.content || ""),
          el("div", { class: "memory-meta" }, el("span", {}, item.status === "completed" ? "Resolved" : item.status || "open"), item.created_at ? el("time", {}, item.created_at) : null));
        if ((item.status || "open") === "open") row.append(button("Resolve", () => call(async () => {
          if (getConversationId() !== conversationId) return;
          await api.updateCommitment(conversationId, item.id, { status: "completed" });
          await loadCommitments(conversationId);
        }), busy || pending));
        container.append(row);
      }
    }
    const form = el("form", { class: "commitment-form" });
    const input = el("input", { value: commitmentDrafts.get(conversationId) ?? "", placeholder: "Add a commitment…", "aria-label": "New commitment", disabled: busy || pending });
    input.addEventListener("input", () => commitmentDrafts.set(conversationId, input.value));
    form.append(input, el("button", { class: "small-primary", type: "submit", disabled: busy || pending || !commitmentsLoaded || Boolean(commitmentError) }, "Add"));
    form.addEventListener("submit", event => {
      event.preventDefault();
      const content = input.value.trim();
      if (!content || getConversationId() !== conversationId) return;
      void call(async () => {
        await api.createCommitment(conversationId, content);
        commitmentDrafts.delete(conversationId);
        await loadCommitments(conversationId);
      });
    });
    container.append(form);
  }

  function render(container, busy) {
    const conversationId = getConversationId();
    renderCommitments(container, conversationId, busy);
    const criteria = checklist ?? detail?.criteria ?? [];
    if (id || criteria.length) {
      const heading = el("div", { class: "task-heading" },
        el("h3", {}, "Acceptance criteria"),
        detail?.run ? el("span", {}, detail.run.status) : null);
      container.append(heading);
      if (criteria.length) {
        const list = el("ol", { class: "task-checklist" });
        for (const item of criteria) {
          list.append(el("li", { class: `task-check ${item.status}` },
            el("strong", {}, item.status === "verified" ? "Verified" : "Pending"),
            el("span", {}, item.description),
            item.note ? el("small", {}, item.note) : null,
            item.evidence ? el("a", { href: `#step-${item.evidence}` }, "View evidence") : null));
        }
        container.append(list);
      } else container.append(el("p", { class: "context-intro" }, busy ? "Identifying acceptance criteria…" : "No acceptance criteria were saved."));
      const steps = (detail?.steps ?? []).filter(item => item.kind === "tool");
      if (steps.length) {
        container.append(el("h3", { class: "task-subheading" }, "Tool results"));
        for (const step of steps) {
          const result = el("details", { class: "task-result", id: `step-${step.id}` },
            el("summary", {}, `${step.name} · ${step.status}`),
            el("pre", { class: "tool-output" }, pretty(step.result ?? step.input)));
          if (step.result?.artifact) {
            result.append(button("Load full output", async event => {
              const control = event.currentTarget;
              control.disabled = true;
              try { const value = await api.artifact(id, step.id); result.querySelector("pre").textContent = pretty(value.artifact); }
              catch (error) { notice(error.message); }
              finally { control.disabled = false; }
            }));
          }
          container.append(result);
        }
      }
      if (review) {
        container.append(el("h3", { class: "task-subheading" }, "Review changes"));
        if (review.diff) container.append(el("pre", { class: "tool-output task-diff" }, review.diff));
        else container.append(el("p", { class: "context-intro" }, "There are no file changes."));
        if (task.status === "open") {
          const change = decision => call(async () => {
            const value = await api.decideTask(task.id, decision, review.digest);
            task = value.task;
            if (decision === "discarded") review = null;
          });
          container.append(el("div", { class: "skill-actions" },
            button("Accept reviewed diff", () => change("accepted"), busy || pending || !review.diff),
            button("Discard changes", () => change("discarded"), busy || pending)));
        }
      }
      if (task && task.status !== "open") {
        container.append(el("p", { class: "context-intro" },
          task.commit_id ? `Accepted on ${task.branch}` : "Changes discarded."));
      }
      if (["incomplete", "failed", "interrupted", "cancelled"].includes(detail?.run.status)
          && detail.inputs && (!task || task.status === "open")) {
        container.append(button("Resume run", () => call(() => resume(id)), busy || pending));
      }
    }

    const setup = el("section", { class: "task-setup" }, el("h3", {}, "Next run"));
    if (canConfigureRun()) {
      const select = el("select", { "aria-label": "Repository", disabled: busy },
        el("option", { value: "" }, "Chat workspace"),
        ...repositories.map(repo => el("option", { value: repo.id }, repo.path)));
      select.value = draft.repository;
      select.addEventListener("change", () => { draft.repository = select.value; changed(); });
      setup.append(el("label", {}, "Repository", select));
      const path = el("input", { "aria-label": "Repository path", placeholder: "/path/to/repo", value: draft.directory, disabled: busy });
      path.addEventListener("input", () => { draft.directory = path.value; });
      setup.append(el("div", { class: "task-repo-add" }, path,
        button("Add", () => call(async () => {
          const value = await api.registerRepo(draft.directory.trim());
          draft.repository = value.repository.id;
          draft.directory = "";
          repositories = [...repositories.filter(repo => repo.id !== value.repository.id), value.repository];
          changed();
          await configuration(true);
        }), busy || pending)));
      if (draft.repository) {
        const verify = el("input", { "aria-label": "Verification command", placeholder: '["python3", "-m", "unittest"]',
          value: draft.verification, disabled: busy });
        verify.addEventListener("input", () => { draft.verification = verify.value; });
        setup.append(el("label", {}, "Verification command (JSON arguments)", verify));
      }
      if (agents.length) {
        const profile = el("select", { "aria-label": "Agent profile", disabled: busy },
          el("option", { value: "" }, "Default agent"),
          ...agents.map(agent => el("option", { value: agent.name }, agent.name)));
        profile.value = draft.agent;
        profile.addEventListener("change", () => { draft.agent = profile.value; });
        setup.append(el("label", {}, "Agent profile", profile));
      }
    }
    const key = getDraftKey();
    const overrides = el("input", { type: "text", value: overrideDrafts.get(key) ?? "", placeholder: "e.g. preferred_editor, deploy_target", "aria-label": "Memory keys to override for the next run", disabled: busy });
    overrides.addEventListener("input", () => overrideDrafts.set(key, overrides.value));
    setup.append(el("label", {}, "Ignore memory keys for next run (comma separated)", overrides),
      el("p", { class: "task-memory-override-help" }, "Use canonical memory keys. To resolve a conflict, replace the entry in Memory or list its key here and state the intended value in your message."));
    container.append(setup);
  }

  return { load, configuration, prepare, render, profile: () => draft.agent,
    memoryOverrides,
    moveMemoryOverrides(from, to) {
      const draft = overrideDrafts.get(from);
      if (draft) overrideDrafts.set(to, draft);
      overrideDrafts.delete(from);
    },
    clearMemoryOverrides(key, submitted) {
      const pending = memoryOverrides(key);
      if (pending.length === submitted.length && pending.every((value, index) => value === submitted[index])) {
        overrideDrafts.delete(key);
      }
    },
    update(criteria) { checklist = criteria; changed(); } };
}
