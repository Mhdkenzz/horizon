import { api } from "./api.js";
import { el, segmented } from "./components.js";

const TONES = { verified: "ok", completed: "ok", succeeded: "ok", accepted: "ok", open: "warn", running: "live", working: "live",
  active: "live", waiting: "warn", done: "ok", needs_you: "warn", review: "warn",
  failed: "bad", interrupted: "bad", cancelled: "bad", incomplete: "warn", discarded: "bad" };
/** A small status pill; tone follows the status word. */
export function pill(text, status = text) {
  return el("span", { class: `ws-pill tone-${TONES[String(status).toLowerCase()] ?? "idle"}` }, text);
}
/** A titled card for one part of the workspace panel. */
export function card(title, { count = null, status = null } = {}, ...children) {
  const head = el("header", { class: "ws-card-head" }, el("h3", {}, title));
  if (count !== null) head.append(el("span", { class: "ws-count" }, String(count)));
  if (status) head.append(pill(status));
  return el("section", { class: "ws-card" }, head, ...children);
}

export function button(text, action, disabled = false) {
  const node = el("button", { class: "small-primary", type: "button", disabled }, text);
  node.addEventListener("click", action);
  return node;
}

function pretty(value) {
  return typeof value === "string" ? value : JSON.stringify(value, null, 2);
}

export function createTaskPanel({ changed, notice, resume, getConversationId = () => null,
  getDraftKey = getConversationId, canConfigureRun = () => true }) {
  let id = null, detail = null, checklist = null, review = null, task = null, pending = false, confirmingDiscard = false, discardTimer = null;
  let sequence = 0, agents = [], configurationPromise = null, configurationLoadedAt = 0, lastRunLoadAt = 0;
  let commitmentConversationId = null, commitments = [], commitmentsLoaded = false, commitmentLoading = false;
  let commitmentRequest = 0, commitmentError = "";
  let history = [], historyTotal = 0, historyConversationId = null, historyRequest = 0;
  let uncertain = [], uncertainRun = null, uncertainKnown = false;
  const draft = { agent: "" };
  let toolsOpen = { run: null, steps: new Set() }, advancedOpen = false;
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
      id = runId; confirmingDiscard = false; clearTimeout(discardTimer); detail = null; review = null; task = null; checklist = null;
      uncertain = []; uncertainRun = null; uncertainKnown = false;
      changed();
    }
    lastRunLoadAt = now;
    const version = ++sequence;
    if (!id) { changed(); return; }
    try {
      const result = await api.run(id);
      if (version !== sequence) return;
      let steps = [], known = true;
      if (result.run.status !== "running") {
        try { steps = await api.uncertainSteps(id); } catch { known = false; }
      }
      if (version !== sequence) return;
      detail = result;
      checklist = detail.criteria;
      // Unknown actions belong to the run they were loaded for; if they could not be loaded, Resume
      // stays disabled rather than assuming there are none.
      uncertain = steps; uncertainRun = id; uncertainKnown = known;
      loadHistory(getConversationId());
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

  async function loadHistory(conversationId) {
    const request = ++historyRequest;
    if (!conversationId) { history = []; historyConversationId = null; return; }
    try {
      const body = await api.conversationRuns(conversationId);
      if (request !== historyRequest) return;
      history = body.runs; historyTotal = body.total; historyConversationId = conversationId; changed();
    } catch { if (request === historyRequest) { history = []; historyConversationId = conversationId; changed(); } }
  }

  function downloadExport(runId) {
    return call(async () => {
      const data = await api.exportRun(runId);
      const link = document.createElement("a");
      link.href = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: "application/json" }));
      link.download = `horizon-run-${runId}.json`;
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    });
  }

  function renderUncertain(container, busy) {
    if (uncertainRun !== id) return;
    if (!uncertainKnown) {
      container.append(el("p", { class: "coverage-warning" }, "Could not check for actions with an unknown outcome. Reopen the run to try again."));
      return;
    }
    if (!uncertain.length) return;
    container.append(el("h3", { class: "task-subheading" }, "Actions with an unknown outcome"),
      el("p", { class: "context-intro" }, "Horizon stopped while these were running. Inspect the workspace, then say whether each took effect. Resume is blocked until every one is resolved."));
    for (const item of uncertain) {
      const paths = item.input?.paths ?? (item.input?.path ? [item.input.path] : []);
      const resolveAs = outcome => call(async () => {
        if (uncertainRun !== id) return;  // The panel moved to another run since this card was drawn.
        await api.resolveStep(item.run_id, item.step_id, outcome);
        uncertain = uncertain.filter(entry => entry.step_id !== item.step_id);
        await load(id, { force: true });
      });
      container.append(el("div", { class: "task-check uncertain" },
        el("strong", {}, item.name),
        el("span", {}, paths.length ? paths.join(", ") : "No file paths were recorded"),
        el("div", { class: "skill-actions" },
          button("It was applied", () => resolveAs("applied"), busy || pending),
          button("It was not applied", () => resolveAs("not_applied"), busy || pending))));
    }
  }

  function renderHistory(container) {
    const conversationId = getConversationId();
    if (!conversationId || historyConversationId !== conversationId || history.length < 1) return;
    const list = el("ol", { class: "run-history" });
    for (const run of history) {
      const when = new Date(run.created_at);
      const label = `${run.provider ? `${run.provider}:` : ""}${run.model}`;
      const open = el("button", { class: `run-history-item${run.id === id ? " is-current" : ""}`, type: "button",
        "aria-current": run.id === id ? "true" : "false" },
        run.goal ? el("span", { class: "run-history-goal", title: run.goal }, run.goal) : null,
        el("span", { class: "run-history-top" }, pill(run.status), el("span", { class: "run-history-model" }, label)),
        el("small", {}, `${Number.isNaN(when.valueOf()) ? "" : when.toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" })}`
          + (run.criteria ? ` · ${run.criteria_verified}/${run.criteria} verified` : "")
          + (run.parent_id ? " · resumed" : "")));
      open.addEventListener("click", () => load(run.id, { reset: true }));
      const exportButton = el("button", { class: "run-history-export", type: "button", "aria-label": `Export run ${run.id}` }, "Export");
      exportButton.addEventListener("click", () => downloadExport(run.id));
      list.append(el("li", {}, open, exportButton));
    }
    container.append(card("Run history", { count: historyTotal || history.length }, list,
      historyTotal > history.length ? el("p", { class: "ws-note" },
        `Showing the newest ${history.length}. Use horizon run export or the CLI for older runs.`) : null));
  }

  async function configuration(force = false) {
    if (!force && configurationPromise) return configurationPromise;
    if (!force && configurationLoadedAt && Date.now() - configurationLoadedAt < 15000) return;
    if (force) configurationLoadedAt = 0;
    const request = api.agents().then(profiles => {
      if (configurationPromise !== request) return;
      agents = profiles.agents;
      if (!agents.some(item => item.name === draft.agent)) draft.agent = "";
      configurationLoadedAt = Date.now();
      changed();
    }).finally(() => {
      if (configurationPromise === request) configurationPromise = null;
    });
    configurationPromise = request;
    return request;
  }

  async function prepare(mode, parentRunId = id) {
    if (mode === "coding") {
      if (!parentRunId) throw new Error("This coding conversation has no task-bound run to continue.");
      const current = detail?.run?.id === parentRunId ? detail : await api.run(parentRunId);
      if (current.run?.mode !== "coding" || !current.inputs?.task_id) {
        throw new Error("The latest run is not bound to a coding task.");
      }
      return { task_id: current.inputs.task_id, parent_id: parentRunId };
    }
    return draft.agent ? { agent: draft.agent } : {};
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
    trackCommitments(conversationId);
    const section = card("Commitments", { count: commitmentsLoaded ? commitments.filter(item => (item.status || "open") === "open").length : null });
    container.append(section);
    if (!conversationId) {
      section.append(el("p", { class: "ws-note" }, "Start a conversation to track open commitments."));
      return;
    }
    if (!commitmentsLoaded && !commitmentLoading && !commitmentError) {
      void loadCommitments(conversationId);
    }
    if (commitmentError) {
      section.append(el("p", { class: "context-error" }, commitmentError),
        button("Retry", () => loadCommitments(conversationId), pending));
    } else if (!commitmentsLoaded) {
      section.append(el("p", { class: "ws-note" }, "Loading commitments…"));
    } else {
      const open = commitments.filter(item => (item.status || "open") === "open");
      const resolved = commitments.filter(item => item.status !== "open");
      if (!open.length) section.append(el("p", { class: "ws-note" }, "No open commitments."));
      for (const item of [...open, ...resolved]) {
        const row = el("article", { class: `commitment-card${item.status !== "open" ? " is-resolved" : ""}` },
          el("p", {}, item.text || item.content || ""),
          el("div", { class: "memory-meta" }, pill(item.status === "completed" ? "Resolved" : item.status || "open", item.status || "open"), item.created_at ? el("time", {}, item.created_at) : null));
        if ((item.status || "open") === "open") row.append(button("Resolve", () => call(async () => {
          if (getConversationId() !== conversationId) return;
          await api.updateCommitment(conversationId, item.id, { status: "completed" });
          await loadCommitments(conversationId);
        }), busy || pending));
        section.append(row);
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
    section.append(form);
  }

  function render(container, busy) {
    const conversationId = getConversationId();
    renderHistory(container);
    const criteria = checklist ?? detail?.criteria ?? [];
    // An ordinary chat has no criteria, so there is nothing to say about them.
    if (id && (criteria.length || detail?.run?.mode === "coding")) {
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
          list.lastChild.querySelector("a")?.addEventListener("click", () => document.getElementById(`step-${item.evidence}`)?.setAttribute("open", ""));
        }
        container.append(list);
      } else container.append(el("p", { class: "context-intro" }, busy ? "Identifying acceptance criteria…" : "No acceptance criteria were saved."));
    }
    if (id || criteria.length) {
      for (const warning of detail?.coverage?.warnings ?? []) {
        container.append(el("p", { class: "coverage-warning" }, warning.message));
      }
      renderUncertain(container, busy);
      const steps = (detail?.steps ?? []).filter(item => item.kind === "tool");
      if (steps.length) {
        const results = card("Tool results", { count: steps.length });
        const kept = toolsOpen.run === id ? toolsOpen.steps : new Set();
        toolsOpen = { run: id, steps: kept };
        for (const step of steps) {
          const result = el("details", { class: "ws-tool", id: `step-${step.id}`, open: kept.has(step.id) },
            el("summary", {}, el("strong", {}, step.name), pill(step.status)),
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
          result.addEventListener("toggle", () => { if (result.open) kept.add(step.id); else kept.delete(step.id); });
          results.append(result);
        }
        container.append(results);
      }
      if (review) {
        const section = card("Review changes", { status: task?.status });
        if (review.diff) section.append(el("pre", { class: "tool-output task-diff" }, review.diff));
        else section.append(el("p", { class: "ws-note" }, "There are no file changes."));
        if (task.status === "open") {
          const change = decision => call(async () => {
            const value = await api.decideTask(task.id, decision, review.digest);
            task = value.task;
            if (decision === "discarded") review = null;
          });
          section.append(el("div", { class: "skill-actions" },
            button("Accept reviewed diff", () => change("accepted"), busy || pending || !review.diff),
            button(confirmingDiscard ? "Confirm discard" : "Discard changes", () => {
              if (confirmingDiscard) { confirmingDiscard = false; clearTimeout(discardTimer); change("discarded"); return; }
              confirmingDiscard = true;
              discardTimer = setTimeout(() => { confirmingDiscard = false; changed(); }, 5000);
              changed();
            }, busy || pending)));
        }
        container.append(section);
      }
      if (task && task.status !== "open") {
        container.append(el("p", { class: "context-intro" },
          task.commit_id ? `Accepted on ${task.branch}` : "Changes discarded."));
      }
      if (["incomplete", "failed", "interrupted", "cancelled"].includes(detail?.run.status)
          && detail.inputs && (!task || task.status === "open")) {
        // Only the thread's latest run can resume; an older one would fork the history.
        const known = historyConversationId === getConversationId() && history.length > 0;
        if (!known || history[0].id === id) container.append(button("Resume run", () => call(() => resume(id)),
          busy || pending || !known || uncertainRun !== id || !uncertainKnown || uncertain.length > 0));
      }
    }

    renderCommitments(container, conversationId, busy);
    const setup = card("Next run");
    setup.classList.add("task-setup");
    if (canConfigureRun() && agents.length) {
      const profile = segmented("Agent profile", [["", "Default"], ...agents.map(agent => [agent.name, agent.name])], draft.agent, { disabled: busy });
      profile.addEventListener("change", () => { draft.agent = profile.value; });
      setup.append(el("div", { class: "ws-field" }, el("span", { class: "ws-label" }, "Agent profile"), profile));
    }
    const key = getDraftKey();
    const overrides = el("input", { type: "text", value: overrideDrafts.get(key) ?? "", placeholder: "e.g. preferred_editor, deploy_target", "aria-label": "Memory keys to override for the next run", disabled: busy });
    overrides.addEventListener("input", () => overrideDrafts.set(key, overrides.value));
    const advanced = el("details", { class: "task-advanced", open: advancedOpen || Boolean(overrides.value) }, el("summary", {}, "Leave out some memories"),
      el("label", { class: "ws-field" }, el("span", { class: "ws-label" }, "Memory keys, separated by commas"), overrides),
      el("p", { class: "task-memory-override-help" }, "Your next message is answered without these memories. The Memory tab shows each memory's key."));
    advanced.addEventListener("toggle", () => { advancedOpen = advanced.open; });
    setup.append(advanced);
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
