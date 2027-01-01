import { api } from "./api.js";
import { el, icon } from "./components.js";

const TYPES = { chat: "Send a chat message", goal: "Start a goal", lead: "Send a lead message" };
const STATUS = { completed: "Completed", done: "Completed", active: "Running", waiting: "Needs you", paused: "Paused",
  running: "Running", incomplete: "Incomplete", failed: "Failed", interrupted: "Interrupted", cancelled: "Cancelled", stopped: "Stopped" };
const localTime = date => new Date(date - date.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
const option = (value, label) => el("option", { value }, label);
const field = (label, input) => el("label", { class: "schedule-field" }, el("span", {}, label), input);
const button = (label, run, attrs = {}) => el("button", { class: "schedule-action", type: "button", onclick: run, ...attrs }, label);

function dateLabel(value, timeZone) {
  if (!value) return null;
  return el("time", { datetime: value }, new Intl.DateTimeFormat(undefined, {
    month: "short", day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit", timeZone, timeZoneName: "short",
  }).format(new Date(value)));
}

export function createSchedulePanel({ conversation, onRun }) {
  let target = null, data = null, busy = false, poll = null, fetchRevision = 0;
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  const clock = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  for (const [name, value] of Object.entries({ viewBox: "0 0 24 24", width: 16, height: 16, fill: "none", stroke: "currentColor",
    "stroke-width": 1.7, "stroke-linecap": "round", "aria-hidden": "true" })) clock.setAttribute(name, value);
  for (const [tag, attrs] of [["circle", { cx: 12, cy: 12, r: 8 }], ["path", { d: "M12 8v4l3 2" }]]) {
    const part = document.createElementNS(clock.namespaceURI, tag);
    for (const [name, value] of Object.entries(attrs)) part.setAttribute(name, value);
    clock.append(part);
  }
  const trigger = el("button", { class: "icon-button context-toggle schedule-trigger", type: "button", hidden: true,
    "aria-label": "Schedules", "aria-haspopup": "dialog", title: "Schedules", onclick: open }, clock);
  const title = el("h2", { id: "schedule-title" }, "Scheduled jobs");
  const subtitle = el("p", { class: "schedule-subtitle", id: "schedule-conversation" });
  const close = el("button", { class: "icon-button", type: "button", "aria-label": "Close schedules", onclick: () => dialog.close() }, icon("close", 16));
  const list = el("ul", { class: "schedule-list", "aria-label": "Saved schedules" });
  const empty = el("p", { class: "schedule-empty", role: "status" });
  const feedback = el("p", { class: "schedule-feedback", role: "alert", hidden: true });
  const create = button("New schedule", openForm, { class: "schedule-action small-primary", "aria-expanded": "false", "aria-controls": "schedule-form" });
  const kind = el("select", {}), kindField = field("Run type", kind);
  const content = el("textarea", { required: true, rows: 3, maxlength: 100000, placeholder: "What should Horizon do?" });
  kind.addEventListener("change", () => { content.maxLength = kind.value === "goal" ? 20000 : 100000; });
  const cadence = el("select", { onchange: () => { hoursField.hidden = hours.disabled = cadence.value !== "interval"; } },
    option("once", "Once"), option("daily", "Daily"), option("interval", "Every few hours"));
  const hours = el("input", { type: "number", min: 1, max: 23, value: 4, required: true, disabled: true });
  const hoursField = field("Hours between runs", hours); hoursField.hidden = true;
  const start = el("input", { type: "datetime-local", required: true });
  const save = button("Save schedule", null, { class: "schedule-action small-primary", type: "submit" });
  const form = el("form", { id: "schedule-form", class: "schedule-form", hidden: true, onsubmit: saveJob },
    kindField, field("Instructions", content), el("div", { class: "schedule-fields" }, field("Repeat", cadence), hoursField),
    field("First run", start), el("p", { class: "schedule-timezone" }, `Time zone: ${zone}`),
    el("div", { class: "schedule-actions" }, save, button("Cancel", () => { closeForm(); create.focus(); })));
  const dialog = el("dialog", { class: "provider-settings schedule-dialog", "aria-labelledby": title.id, "aria-describedby": subtitle.id,
    onclose: () => { if (!dialog.open) { clearInterval(poll); target = null; } } },
    el("header", { class: "provider-settings-heading" }, el("div", {}, title, subtitle), close),
    el("div", { class: "schedule-body" }, feedback, empty, list, el("div", { class: "schedule-form-area" }, create, form)));

  function report(message = "") {
    feedback.textContent = message;
    feedback.hidden = !message;
  }

  function draw(job) {
    const repeat = job.cadence === "interval" ? `Every ${job.hours} ${job.hours === 1 ? "hour" : "hours"}` : job.cadence === "daily" ? "Daily" : "Once";
    const type = job.kind === "goal" ? "Goal" : job.kind === "lead" ? "Lead chat" : "Chat";
    const status = STATUS[job.last_status];
    const actions = el("div", { class: "schedule-actions" });
    const action = (label, name) => button(label, () => change(job, name), { "data-job": job.id, "data-action": name });
    if (!job.finished) actions.append(action(job.paused ? "Resume" : "Pause", job.paused ? "resume" : "pause"), action("Run now", "run-now"));
    actions.append(action("Delete", "delete"));
    return el("li", { class: "schedule-row" },
      el("div", { class: "schedule-row-heading" }, el("p", { class: "schedule-prompt" }, job.content), el("span", {}, `${type} · ${repeat}`)),
      el("dl", { class: "schedule-times" },
        el("dt", {}, "Next run"), el("dd", {}, job.paused ? "Paused" : dateLabel(job.next_run_at, job.timezone) ?? "No further runs"),
        el("dt", {}, "Last run"), el("dd", {}, dateLabel(job.last_run_at, job.timezone) ?? "Not yet run",
          status ? el("span", { class: "schedule-status", "data-status": job.last_status }, status) : null)),
      job.note ? el("p", { class: "schedule-note" }, job.note) : null,
      actions);
  }

  async function sync(current = target) {
    if (!current) return;
    const revision = ++fetchRevision;
    const next = await api.schedules(current.id);
    if (target !== current || revision !== fetchRevision || JSON.stringify(data) === JSON.stringify(next)) return;
    const active = list.contains(document.activeElement) ? document.activeElement.dataset : null;
    data = next;
    list.replaceChildren(...data.schedules.map(draw));
    const earlier = kind.value;
    kind.replaceChildren(...data.kinds.map(value => option(value, TYPES[value])));
    if (data.kinds.includes(earlier)) kind.value = earlier;
    kindField.hidden = data.kinds.length <= 1;
    kind.dispatchEvent(new Event("change"));
    if (!data.kinds.length) closeForm();
    create.hidden = !data.kinds.length || !form.hidden;
    empty.hidden = Boolean(data.schedules.length);
    empty.textContent = data.kinds.length ? "No schedules for this conversation yet." : "This conversation cannot be scheduled.";
    if (active) {
      const actions = [...list.querySelectorAll("button")].filter(node => node.dataset.job === active.job);
      (actions.find(node => node.dataset.action === active.action) || actions[0] || (create.hidden ? close : create)).focus();
    }
  }

  async function open() {
    if (busy || dialog.open) return;
    const current = target = conversation();
    if (!current.id) return;
    clearInterval(poll);
    subtitle.textContent = target.title;
    data = null; list.replaceChildren(); closeForm(); create.hidden = true;
    empty.hidden = false; empty.textContent = "Loading schedules…"; report();
    dialog.showModal();
    try { await sync(); } catch (error) { if (target === current) { empty.hidden = true; report(error.message); } }
    if (dialog.open && target === current) poll = setInterval(() => { if (!busy && !document.hidden) void sync().catch(() => {}); }, 3000);
  }

  function openForm() {
    form.reset();
    cadence.dispatchEvent(new Event("change")); kind.dispatchEvent(new Event("change"));
    const tomorrow = new Date(); tomorrow.setDate(tomorrow.getDate() + 1); tomorrow.setHours(9, 0, 0, 0);
    start.min = localTime(new Date()); start.value = localTime(tomorrow);
    form.hidden = false; create.setAttribute("aria-expanded", "true"); create.hidden = true;
    report(); (kindField.hidden ? content : kind).focus();
  }

  function closeForm() {
    form.hidden = true;
    create.hidden = !data?.kinds.length;
    create.setAttribute("aria-expanded", "false");
  }

  async function saveJob(event) {
    event.preventDefault();
    if (busy || !target) return;
    const first = new Date(start.value);
    if (!content.value.trim() || !Number.isFinite(+first) || localTime(first) !== start.value || first <= new Date()) {
      report("Enter instructions and a valid first run in the future."); return;
    }
    const current = target;
    await write(async () => {
      await api.createSchedule(current.id, { kind: kind.value, content: content.value, cadence: cadence.value,
        start_at: first.toISOString(), timezone: zone, ...(cadence.value === "interval" ? { hours: Number(hours.value) } : {}) });
      if (target === current) { closeForm(); create.focus(); }
    });
  }

  async function change(job, action) {
    if (busy || action === "delete" && !window.confirm("Delete this schedule? Past runs will stay in the conversation.")) return;
    await write(async () => {
      await api.scheduleAction(job.id, action, job.revision);
      if (action === "run-now") onRun();
    });
  }

  async function write(mutate) {
    const current = target;
    busy = save.disabled = true;
    report();
    try { await mutate(); }
    catch (error) { if (target === current) report(error.message); }
    finally {
      if (target === current) await sync(current).catch(error => report(error.message));
      busy = save.disabled = false;
    }
  }

  return { button: trigger, dialog };
}
