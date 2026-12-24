package dev.horizon.voice;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.ServiceInfo;
import android.net.Uri;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.os.SystemClock;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.Collections;
import java.util.EnumSet;
import java.util.Iterator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;

import static dev.horizon.voice.ArcOrchestrator.State;
import static dev.horizon.voice.ArcOrchestrator.Cause;
import static dev.horizon.voice.ArcOrchestrator.Capability;
import static dev.horizon.voice.ArcOrchestrator.Update;

/** Owns the turn, progress and local voice independently of the Activity. */
public final class ArcTaskService extends Service {
    static final String CHANGED = "dev.horizon.voice.ARC_TASK_CHANGED";
    private static final String CANCEL = "dev.horizon.voice.ARC_TASK_CANCEL";
    private static final String HUSH = "dev.horizon.voice.ARC_TASK_HUSH";
    private static final String CHANNEL = "arc_activity";
    private static final int PROGRESS_ID = 420;
    private static final int RESULT_ID = 421;
    private static final String DIAGNOSTICS = "harness_diagnostics_v1";
    private static final String LEARNING = "harness_routing_learning_v2";
    private static final String APPROVAL = "harness_approval_v1";
    private static final String SPECS = "harness_specs_v1";
    private static final String DEFAULT_MODEL = "nvidia/nemotron-3-ultra-550b-a55b:free";
    private static final long SPECS_AGE = 7 * 24 * 60 * 60_000L;
    private static final long LESSON_AGE = 24 * 60 * 60_000L;
    private static volatile boolean active;
    private static String activeTurn = "";
    // The sentence being read aloud, or empty while speech is starting. Null when Arc is not speaking.
    private static String speaking;
    private static long startedAt;
    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private final Handler main = new Handler(Looper.getMainLooper());
    private final AtomicBoolean cancelled = new AtomicBoolean();
    private final Map<ArcOrchestrator.Job, Update> jobs = new LinkedHashMap<>();
    // Agent results already saved to this turn. Only the worker thread touches it.
    private final List<ArcDelivery.Shown> delivered = new ArrayList<>();
    // True while the turn asks for latest, current or today's information, whether or not it is graded, so a Boris
    // answer is labelled unchecked even when grading is skipped. Only the worker thread uses it.
    private boolean currentTurn;
    // The turn's evidence check found a shown Boris answer unsupported.
    private boolean evidenceFailed;
    // The reply is the harness fallback, which appends raw agent output.
    private boolean rawFallback;
    private SharedPreferences journal;
    private NotificationManager notifications;
    private ArcVoice.Speech speech;
    private boolean hushed;
    private final Runnable speechLimit = this::finish;
    private int turnStartId;
    private boolean ending;
    private boolean answerSaved;

    static SharedPreferences journal(Context context) {
        return context.getSharedPreferences("arc_task_journal", MODE_PRIVATE);
    }

    static boolean isActive() { return active; }

    /** Main thread only. The sentence being read aloud, or null when Arc is not speaking. */
    static String speaking() { return speaking; }

    /** How long the current turn has been running. */
    static long elapsed() { return active ? SystemClock.elapsedRealtime() - startedAt : 0; }

    // Only called by an Activity on the main thread. Never dispatch twice on recreation.
    static boolean submit(Context context, String prompt) { return submit(context, prompt, false); }

    /** @param voiceChat the answer will be heard in a live conversation, so it is phrased for speech */
    static boolean submit(Context context, String prompt, boolean voiceChat) {
        if (active) return false;
        active = true;
        startedAt = SystemClock.elapsedRealtime();
        activeTurn = UUID.randomUUID().toString();
        try {
            context.startForegroundService(new Intent(context, ArcTaskService.class)
                    .putExtra("turn", activeTurn).putExtra("prompt", prompt)
                    .putExtra("voice_chat", voiceChat));
            return true;
        } catch (RuntimeException unavailable) {
            active = false;
            return false;
        }
    }

    static void cancel(Context context) {
        if (active) context.startService(cancelIntent(context));
    }

    /** Stops reading the current turn aloud, or keeps it silent if it is still being worked on. */
    static void hush(Context context) {
        if (active) context.startService(turnIntent(context, HUSH));
    }

    private static Intent cancelIntent(Context context) { return turnIntent(context, CANCEL); }

    private static Intent turnIntent(Context context, String action) {
        return new Intent(context, ArcTaskService.class).setAction(action)
                .setData(Uri.fromParts("arc-task", activeTurn, null));
    }

    @Override public void onCreate() {
        super.onCreate();
        journal = journal(this);
        notifications = getSystemService(NotificationManager.class);
        notifications.createNotificationChannel(new NotificationChannel(CHANNEL, "Arc activity", NotificationManager.IMPORTANCE_LOW));
    }

    @Override public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent != null && (CANCEL.equals(intent.getAction()) || HUSH.equals(intent.getAction()))) {
            if (turnStartId != 0) {
                turnStartId = startId;
                if (ending) stopSelf(startId);
                else if (intent.getData() != null && activeTurn.equals(intent.getData().getSchemeSpecificPart())) {
                    if (CANCEL.equals(intent.getAction())) cancelled.set(true);
                    else {
                        hushed = true;
                        if (speaking != null) finish();
                    }
                }
            } else {
                stopSelf(startId);
            }
            return START_NOT_STICKY;
        }
        String prompt = intent == null ? null : intent.getStringExtra("prompt");
        if (prompt == null || prompt.trim().isEmpty() || !activeTurn.equals(intent.getStringExtra("turn"))) {
            active = false;
            stopSelf(startId);
            return START_NOT_STICKY;
        }
        turnStartId = startId;
        ending = false;
        answerSaved = false;
        hushed = false;
        boolean voiceChat = intent.getBooleanExtra("voice_chat", false);
        cancelled.set(false);
        notifications.cancel(RESULT_ID);
        try { startProgress("Working on your request", true, false); }
        catch (RuntimeException unavailable) {
            journal.edit().putBoolean("service_failed", true).apply();
            finish();
            return START_NOT_STICKY;
        }
        boolean interrupted = journal.getBoolean("in_flight", false);
        journal.edit().putBoolean("in_flight", true).putBoolean("service_failed", false).putString("rows", "[]").apply();
        worker.execute(() -> {
            if (interrupted) record("HARNESS", Update.problem(State.FAILED, "", "", Cause.INTERRUPTED));
            execute(prompt, voiceChat);
        });
        return START_NOT_STICKY;
    }

    private void execute(String prompt, boolean voiceChat) {
        String reply = "Arc couldn't complete the request.";
        boolean saved = false;
        jobs.clear();
        delivered.clear();
        evidenceFailed = false;
        rawFallback = false;
        // Labelling only: the planner may shorten the query it sends ("price of gold"), so the prompt's own wording
        // ("right now") decides too. The answer gate stays the narrower isCurrentResearch.
        currentTurn = ArcRoutingLearning.isTimeSensitiveLookup(prompt);
        String spoken = ArcDelivery.speakable(reply);
        try (ChatMemoryStore memory = new ChatMemoryStore(this)) {
            ArcDelegationSkills.Lessons lessons = loadLessons();
            SharedPreferences settings = getSharedPreferences("settings", MODE_PRIVATE);
            String repairThread = consumeApproval(prompt, settings);
            boolean diagnostics = prompt.trim().matches("(?i)(?:show|list)(?: me)? (?:arc |recent )?(?:failures|diagnostics)[.!?]?");
            boolean showLearning = prompt.trim().matches("(?i)show(?: me)? arc learning[.!?]?");
            boolean resetLearning = prompt.trim().matches("(?i)(?:reset|forget) arc learning[.!?]?");
            ArcOrchestrator.Plan local = ArcDelegationSkills.localOverride(prompt, lessons);
            saveLessons(lessons);
            boolean approval = !repairThread.isEmpty() || (ArcHarness.approvesRepair(prompt) && prompt.toLowerCase(Locale.ROOT).contains("hermes"));
            boolean privateTurn = local != null || diagnostics || approval || showLearning || resetLearning || ArcHarness.privateRequest(prompt);
            boolean liveLaptop = ArcHarness.liveLaptopRequest(prompt);
            ChatMemoryStore.Turn turn = memory.beginTurn(prompt, privateTurn || liveLaptop ? "arc-private" : "openrouter",
                    System.currentTimeMillis());
            try {
                if (approval) {
                    reply = repairThread.isEmpty() ? "There's no current Hermes follow-up to approve."
                            : runRepair(repairThread, memory, turn, lessons);
                } else if (diagnostics) {
                    reply = diagnosticSummary(false);
                } else if (showLearning) {
                    reply = loadRoutingLearning(learningBinding(settings)).summary(System.currentTimeMillis());
                } else if (resetLearning) {
                    reply = journal.edit().remove(LEARNING).commit() ? "I cleared learned research preferences."
                            : "Arc couldn't clear learned research preferences.";
                } else if (local != null) {
                    reply = local.reply;
                    if (!local.jobs.isEmpty()) {
                        ArcOrchestrator.Job job = local.jobs.get(0);
                        String target = binding(settings);
                        Update result = runJob(job, memory, turn, lessons);
                        record(job.capability.name(), result);
                        reply = ArcOrchestrator.report(job, result);
                        // A learned shortcut runs no evidence check, so close any unchecked label it showed.
                        if (ArcDelivery.hasUnchecked(delivered)) reply = ArcDelivery.afterEvidenceCheck(reply, true, delivered);
                        reply = offerRepair(reply, ArcHarness.Tool.HERMES_REQUEST, result, target, settings);
                    }
                } else if (privateTurn) {
                    reply = "Arc doesn't have private account tools for this request. Nothing was sent.";
                } else if (prompt.trim().matches("(?i)(?:hey|hi|hello)(?:[, ]+arc)?[.!? ]*")) {
                    reply = "Hey! What can I help with?";
                } else {
                    reply = runHarness(prompt, voiceChat, settings, memory, turn, lessons);
                }
            } catch (Exception failure) {
                record("HARNESS", Update.problem(State.FAILED, "", "", Cause.UNKNOWN));
                reply = "Arc couldn't complete the request. Check your connection and settings, then try again.";
            }
            ArcDelivery.Reply last = ArcDelivery.finalReply(reply, delivered);
            // The evidence gate used to withhold a reply grading skipped as sensitive. Now that Boris's result is
            // shown, keep such a reply on this device only and give model history a placeholder instead.
            // After a failed check, model history keeps the warning and any new text but not Boris's raw answer, as
            // the evidence gate did before results were shown early.
            // A fallback reply likewise keeps only its status text: the raw agent output it appends stays on the device.
            String recall = !evidenceFailed && !rawFallback ? reply : last.saved != null ? last.saved
                    : evidenceFailed ? ArcDelivery.UNVERIFIED_NOTE : ArcDelivery.SHOWN_RECALL;
            if (ArcDelivery.borisShown(delivered) && ArcRoutingLearning.sensitiveText(recall)) recall = ArcDelivery.SENSITIVE_RECALL;
            memory.completeTurn(turn, last.saved, recall, System.currentTimeMillis());
            spoken = last.spoken;
            saved = true;
        } catch (Exception storageFailure) {
            journal.edit().remove(APPROVAL).apply();
            reply = "Arc couldn't save this exchange. Check the laptop before retrying any desktop request.";
            spoken = ArcDelivery.speakable(reply);
        }
        journal.edit().putBoolean("in_flight", false).apply();
        String finalReply = spoken;
        boolean finalSaved = saved;
        main.post(() -> {
            answerSaved = finalSaved;
            notifyResult();
            changed();
            speak(finalReply);
        });
    }

    // Shows a finished agent result now, before any planner or grading call that could delay or replace it.
    private void deliver(ChatMemoryStore memory, ChatMemoryStore.Turn turn, ArcDelivery.Shown result) {
        if (result == null) return;
        try {
            memory.addLocalResult(turn, result.message, System.currentTimeMillis());
            delivered.add(result);
        } catch (RuntimeException ignored) { /* The final reply still carries the result if this save fails. */ }
    }

    private void saveDelivery(ChatMemoryStore memory, ChatMemoryStore.Turn turn, Update update) {
        if (update.state != State.SENT) return;
        try { memory.completeTurn(turn, update.detail, System.currentTimeMillis()); }
        catch (RuntimeException ignored) { /* A storage error must not interrupt reply tracking. */ }
    }

    private String runHarness(String prompt, boolean voiceChat, SharedPreferences settings, ChatMemoryStore memory,
                              ChatMemoryStore.Turn turn, ArcDelegationSkills.Lessons lessons) throws Exception {
        String key = new SecretStore(this).get("openrouter_key");
        String model = settings.getString("model", DEFAULT_MODEL).trim();
        if (key.isEmpty() || model.isEmpty()) {
            record("HARNESS", Update.problem(State.BLOCKED, "", "", Cause.MODEL_UNAVAILABLE));
            return "Set an OpenRouter API key and tool-capable model in Settings to use Arc.";
        }
        EnumSet<ArcHarness.Tool> tools = EnumSet.noneOf(ArcHarness.Tool.class);
        SlackClient slack = new SlackClient(this, new SecretStore(this));
        if (slack.isConnectedAsArc()) {
            if (SlackTaskClient.configured(settings, false)) tools.add(ArcHarness.Tool.BORIS_LOOKUP);
            if (SlackTaskClient.configured(settings, true)) tools.addAll(EnumSet.of(ArcHarness.Tool.HERMES_REQUEST,
                    ArcHarness.Tool.HERMES_SPECS, ArcHarness.Tool.HERMES_HEALTH));
        }
        String binding = binding(settings);
        String learningTarget = learningBinding(settings);
        ArcRoutingLearning learning = loadRoutingLearning(learningTarget);
        boolean gradeResearch = tools.contains(ArcHarness.Tool.BORIS_LOOKUP);
        boolean currentResearch = ArcRoutingLearning.isCurrentResearch(prompt)
                && !ArcHarness.privateRequest(prompt) && !ArcHarness.liveLaptopRequest(prompt);
        JSONObject specs = object(SPECS);
        boolean savedSpecs = binding.equals(specs.optString("binding")) && fresh(specs.optLong("time"), SPECS_AGE)
                && prompt.matches("(?is).*\\b(?:laptop|computer|hardware|cpu|gpu|ram|vram|specs|models?)\\b.*");
        String hints = (savedSpecs ? "Recent Hermes laptop specs: " + specs.optString("detail") + "\n" : "")
                + (tools.contains(ArcHarness.Tool.HERMES_REQUEST) ? "" : "Hermes handoffs are not configured.\n")
                + (tools.contains(ArcHarness.Tool.BORIS_LOOKUP) ? "" : "Boris handoffs are not configured.\n")
                + "Recent delivery and completion outcomes:\n" + diagnosticSummary(true);
        // Keep live laptop observations in the local transcript, not recallable model history.
        ChatMemoryStore.ContextSnapshot context = ArcHarness.liveLaptopRequest(prompt) ? null : memory.buildContext(turn, prompt);
        ArcHarness.Planner planner = OpenRouterClient.planner(key, model, prompt, context, tools, hints,
                voiceChat ? ArcVoiceChat.STYLE : "");
        boolean[] finishedAnswer = {false};
        List<ArcHarness.Result> outcomes = new ArrayList<>();
        List<ArcHarness.Result> steps = new ArrayList<>();
        List<String> lookups = new ArrayList<>();
        ArcHarness.Result[] repair = {null};
        long[] started = {SystemClock.elapsedRealtime()};
        String reply = ArcHarness.run(prompt, tools, results -> {
            ArcHarness.Step next = planner.decide(results);
            finishedAnswer[0] = next.answer != null && !next.answer.trim().isEmpty();
            return next;
        }, (tool, input) -> {
            started[0] = SystemClock.elapsedRealtime();
            switch (tool) {
                case BORIS_LOOKUP:
                    String publicQuery = input.replaceFirst("(?i)^(?:please )?(?:look up|search (?:the web|online)(?: for)?) +", "");
                    // The approved query, as sent to Boris, is what evidence decisions check for time wording.
                    lookups.add("Look up " + publicQuery);
                    // A time-sensitive turn keeps its freshness requirement as a flag, even if the planner shortened the
                    // query away from it, without changing the request that channel authorization checks.
                    return runJob(new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up " + publicQuery, true,
                            currentTurn), memory, turn, lessons);
                case HERMES_SPECS:
                    return runJob(new ArcOrchestrator.Job(Capability.LAPTOP_SPECS, ""), memory, turn, lessons);
                case HERMES_HEALTH:
                    return runJob(new ArcOrchestrator.Job(Capability.LAPTOP_HEALTH, ""), memory, turn, lessons);
                case HERMES_REQUEST:
                    ArcOrchestrator.Plan plan = ArcDelegationSkills.plan(input, lessons);
                    ArcOrchestrator.Job job = ArcHarness.supportedDesktop(plan);
                    return job == null ? Update.clarification("", plan.reply == null ? "Use an explicit laptop target." : plan.reply)
                            : runJob(job, memory, turn, lessons);
                default: throw new IllegalStateException("Unsupported tool");
            }
        }, cancelled::get, result -> {
            if (result.tool == ArcHarness.Tool.BORIS_LOOKUP) outcomes.add(result);
            if (result.tool != null) steps.add(result);
            record(result.tool == null ? "HARNESS" : result.tool.name(), result.update,
                    Math.max(0L, SystemClock.elapsedRealtime() - started[0]));
            started[0] = SystemClock.elapsedRealtime();
            if (result.tool == ArcHarness.Tool.HERMES_SPECS && result.update.state == State.COMPLETED) {
                saveObject(SPECS, binding, result.update.detail);
            }
            if (ArcHarness.repairable(result.tool, result.update)) repair[0] = result;
        });
        // Grading scores the first eligible answer, so time-sensitive lookups go first: a background answer such as
        // "who wrote Hamlet" must not take the only grade from "the time in Paris". The sort is stable.
        Collections.sort(outcomes, (a, b) -> Boolean.compare(timeMarked(b), timeMarked(a)));
        String[] grades = {null};
        if (gradeResearch && finishedAnswer[0] && !cancelled.get()
                && learningTarget.equals(learningBinding(settings))) {
            String before = learning.snapshot();
            grades[0] = learning.learn(prompt, outcomes,
                    answers -> OpenRouterClient.gradeResearch(key, model, answers), System.currentTimeMillis());
            String after = learning.snapshot();
            if (!cancelled.get() && learningTarget.equals(learningBinding(settings)) && !before.equals(after)) {
                saveObject(LEARNING, learningTarget, after);
            }
        }
        // A shown answer labelled unchecked needs the evidence result too, even when the prompt's own wording didn't
        // mark the turn as time-sensitive (e.g. "look up the time in Paris").
        boolean uncheckedShown = ArcDelivery.hasUnchecked(delivered);
        rawFallback = !finishedAnswer[0] || cancelled.get();
        if (!uncheckedShown && !currentResearch && !lookups.isEmpty() && !ArcDelivery.borisShown(delivered)
                && ArcRoutingLearning.asksForPresentFacts(prompt) && finishedAnswer[0] && !cancelled.get()) {
            // A live-fact question Boris returned nothing for: no unchecked summary, only the gate's message and
            // each step's final status.
            String statuses = unfinishedSteps(steps);
            reply = statuses.isEmpty() ? ArcDelivery.UNSUPPORTED_CURRENT : ArcDelivery.UNSUPPORTED_CURRENT + "\n\n" + statuses;
        } else if (uncheckedShown && (!finishedAnswer[0] || cancelled.get())) {
            // Planning failed, hit its limit or was cancelled, so no check will run: close the label offline.
            reply = ArcDelivery.afterEvidenceCheck(reply, true, delivered);
        } else if ((currentResearch || uncheckedShown) && finishedAnswer[0] && !cancelled.get()) {
            List<ArcHarness.Result> eligible = ArcRoutingLearning.eligibleResearchAnswers(outcomes);
            // A gated turn keeps its original gate: publication needs a passing grade, and a skipped grade (e.g. the
            // reply held an email address) blocks it. Outside a gated turn, a grade that scored an unchecked answer
            // shown can fail it, even if another went ungraded; without one, the note says Arc can't confirm it.
            boolean sourceSupported = currentResearch
                    ? ArcRoutingLearning.mayPublishCurrentAnswerWithEvidence(prompt, outcomes, grades[0])
                    : grades[0] == null || !ArcDelivery.scoresUnchecked(delivered, eligible, currentTurn)
                            || ArcRoutingLearning.citedClaimsSupported(grades[0], eligible);
            // Diagnostics record the gate's decision for gated turns only, exactly as before this change.
            if (currentResearch) {
                record("CURRENT_EVIDENCE", sourceSupported ? Update.of(State.COMPLETED, "")
                        : Update.problem(State.BLOCKED, "", "", Cause.INVALID_RESULT));
            }
            evidenceFailed = !sourceSupported;
            // A failed check withholds the planner's synthesis where the turn or a lookup itself asks for time-sensitive
            // facts, since it may add claims Boris never made. A lookup labelled only because of incidental wording
            // elsewhere in the prompt ("I installed Python yesterday") keeps its synthesis, after the warning.
            boolean withhold = !sourceSupported && (currentResearch || ArcRoutingLearning.asksForPresentFacts(prompt)
                    || ArcDelivery.timeSensitiveLookupShown(delivered));
            // Withholding the synthesis must not drop another step's final status, such as a Hermes or Boris timeout,
            // which is only reported in the reply.
            reply = ArcDelivery.afterEvidenceCheck(withhold ? unfinishedSteps(steps) : reply, sourceSupported, delivered);
        }
        return repair[0] == null ? reply : offerRepair(reply, repair[0].tool, repair[0].update, binding, settings);
    }

    private static boolean timeMarked(ArcHarness.Result result) {
        return result.call != null && ArcRoutingLearning.isTimeSensitiveLookup(result.call.input);
    }

    // Final statuses of agent steps that didn't complete; completed ones were already shown as they arrived.
    private static String unfinishedSteps(List<ArcHarness.Result> steps) {
        StringBuilder text = new StringBuilder();
        for (ArcHarness.Result step : steps) {
            if (step.update.state == State.COMPLETED) continue;
            String detail = step.update.detail == null || step.update.detail.trim().isEmpty()
                    ? "didn't complete (" + step.update.state.name().toLowerCase(java.util.Locale.ROOT) + ")."
                    : step.update.detail.trim();
            if (text.length() > 0) text.append("\n\n");
            // Only the agent and its status: the planner's call may hold text the tool policy rejected.
            text.append(step.tool == ArcHarness.Tool.BORIS_LOOKUP ? "Boris: " : "Hermes: ").append(detail);
        }
        return text.toString();
    }

    private String offerRepair(String reply, ArcHarness.Tool tool, Update update, String binding, SharedPreferences settings) {
        if (!ArcHarness.repairable(tool, update) || cancelled.get() || !binding.equals(binding(settings))) return reply;
        saveObject(APPROVAL, binding, update.remoteId);
        return reply + "\n\nHermes replied, but Arc couldn't verify the result. Can I ask Hermes to diagnose it and send corrected evidence?";
    }

    private Update runJob(ArcOrchestrator.Job job, ChatMemoryStore memory, ChatMemoryStore.Turn turn,
                          ArcDelegationSkills.Lessons lessons) {
        jobs.put(job, Update.of(State.QUEUED, ""));
        publish();
        Update result;
        try {
            result = delegate(job, update -> {
                jobs.put(job, update);
                saveDelivery(memory, turn, update);
                publish();
            }, cancelled::get);
        } catch (Exception failed) {
            result = Update.problem(State.FAILED, "", "The handoff could not be confirmed.", Cause.UNKNOWN);
        }
        jobs.put(job, result);
        if (result.needsClarification) {
            lessons.observe(job, result);
            saveLessons(lessons);
        }
        deliver(memory, turn, ArcDelivery.immediate(job, result, currentTurn));
        publish();
        return result;
    }

    private String runRepair(String thread, ChatMemoryStore memory, ChatMemoryStore.Turn turn, ArcDelegationSkills.Lessons lessons) {
        Update result = runJob(new ArcOrchestrator.Job(Capability.HERMES_REPAIR, thread), memory, turn, lessons);
        record("HERMES_REPAIR", result);
        return result.detail;
    }

    private String consumeApproval(String prompt, SharedPreferences settings) {
        JSONObject pending = object(APPROVAL);
        if (pending.length() == 0) return "";
        String thread = pending.optString("detail");
        boolean approved = ArcHarness.repairApproved(prompt, thread, pending.optString("binding"), binding(settings),
                pending.optLong("time"), System.currentTimeMillis());
        // Persist consumption before sending the follow-up so process death can't replay an approval.
        return journal.edit().remove(APPROVAL).commit() && approved ? thread : "";
    }

    private static String binding(SharedPreferences settings) {
        return settings.getString("slack_channel", "") + ":" + settings.getString("slack_hermes_member", "")
                + ":" + settings.getString("slack_bot_user_id", "");
    }

    private static String learningBinding(SharedPreferences settings) {
        return settings.getString("slack_channel", "") + ":" + settings.getString("slack_bot_user_id", "")
                + ":" + settings.getString("slack_boris_member", "") + ":" + settings.getString("model", DEFAULT_MODEL).trim();
    }

    private ArcRoutingLearning loadRoutingLearning(String binding) {
        JSONObject saved = object(LEARNING);
        return ArcRoutingLearning.restore(binding.equals(saved.optString("binding")) ? saved.optString("detail") : "");
    }

    private static boolean fresh(long time, long age) {
        long elapsed = System.currentTimeMillis() - time;
        return time > 0 && elapsed >= 0 && elapsed < age;
    }

    private JSONObject object(String key) {
        try { return new JSONObject(journal.getString(key, "{}")); }
        catch (JSONException invalid) { return new JSONObject(); }
    }

    private void saveObject(String key, String binding, String detail) {
        try {
            String value = new JSONObject().put("time", System.currentTimeMillis()).put("binding", binding)
                    .put("detail", detail).toString();
            journal.edit().putString(key, value).apply();
        } catch (JSONException invalid) { /* No unverified memory or approval is saved. */ }
    }

    private void record(String tool, Update update) { record(tool, update, 0); }

    private void record(String tool, Update update, long elapsedMs) {
        String old = journal.getString(DIAGNOSTICS, "");
        String[] lines = old.split("\n");
        StringBuilder value = new StringBuilder();
        for (int i = Math.max(0, lines.length - 39); i < lines.length; i++) {
            if (!lines[i].isEmpty()) value.append(lines[i]).append('\n');
        }
        value.append(ArcHarness.logEntry(tool, update, System.currentTimeMillis(), elapsedMs));
        journal.edit().putString(DIAGNOSTICS, value.toString()).apply();
    }

    private String diagnosticSummary(boolean hints) {
        String[] lines = journal.getString(DIAGNOSTICS, "").split("\n");
        StringBuilder text = new StringBuilder();
        Map<String, Integer> perTool = new LinkedHashMap<>();
        int limit = hints ? 10 : 6;
        for (int i = lines.length - 1; i >= 0 && limit > 0; i--) {
            String[] fields = lines[i].split("\\|", -1);
            if (fields.length != 5) continue;
            try {
                State state = State.valueOf(fields[2]);
                if (state == State.CANCELLED || (!hints && state == State.COMPLETED)) continue;
                if (hints && (!fresh(Long.parseLong(fields[0]), LESSON_AGE) || perTool.getOrDefault(fields[1], 0) >= 3)) continue;
                perTool.merge(fields[1], 1, Integer::sum);
                Cause cause = Cause.valueOf(fields[3]);
                text.append("- ").append(fields[1]).append(": ").append(state.name().toLowerCase(Locale.ROOT));
                if (state != State.COMPLETED) text.append(" (").append(cause.name()).append("). ").append(cause.next);
                text.append('\n');
                limit--;
            } catch (IllegalArgumentException ignored) { /* Ignore malformed local rows. */ }
        }
        return text.length() == 0 ? (hints ? "None." : "No recent failures recorded.") : text.toString().trim();
    }

    private ArcDelegationSkills.Lessons loadLessons() {
        Map<String, String> entries = new LinkedHashMap<>();
        try {
            JSONObject data = new JSONObject(journal.getString("delegation_lessons_v1", "{}"));
            Iterator<String> keys = data.keys();
            while (keys.hasNext()) {
                String key = keys.next();
                entries.put(key, data.getString(key));
            }
        } catch (JSONException unreadable) {
            entries.clear();
        }
        return ArcDelegationSkills.Lessons.restore(entries);
    }

    private void saveLessons(ArcDelegationSkills.Lessons lessons) {
        String snapshot = new JSONObject(lessons.snapshot()).toString();
        if (!snapshot.equals(journal.getString("delegation_lessons_v1", "{}"))) {
            journal.edit().putString("delegation_lessons_v1", snapshot).apply();
        }
    }

    private Update delegate(ArcOrchestrator.Job job, java.util.function.Consumer<Update> progress,
                            java.util.function.BooleanSupplier stop) throws Exception {
        SharedPreferences settings = getSharedPreferences("settings", MODE_PRIVATE);
        return new SlackTaskClient(settings, new SlackClient(this, new SecretStore(this))).delegate(job, progress, stop);
    }

    private void publish() {
        JSONArray rows = new JSONArray();
        boolean running = false;
        for (Map.Entry<ArcOrchestrator.Job, Update> entry : jobs.entrySet()) {
            ArcOrchestrator.Job job = entry.getKey();
            Update update = entry.getValue();
            running |= !update.terminal();
            try {
                rows.put(new JSONObject().put("id", job.id).put("capability", job.capability.name())
                        .put("remote_id", update.remoteId).put("agent", job.capability.agent)
                        .put("state", update.state.name()).put("timeout_ms", job.timeoutMs));
            } catch (JSONException invalid) {
                throw new IllegalStateException("Could not encode Arc task state", invalid);
            }
        }
        journal.edit().putString("rows", rows.toString()).apply();
        boolean pending = running;
        main.post(() -> {
            if (ending) return;
            notifications.notify(PROGRESS_ID, notification(pending ? "Delegated work in progress" : "Working on your request",
                    true, true));
            changed();
        });
    }

    private void changed() { sendBroadcast(new Intent(CHANGED).setPackage(getPackageName()), "dev.horizon.voice.permission.INTERNAL"); }

    private Notification notification(String text, boolean ongoing, boolean canCancel) {
        PendingIntent open = PendingIntent.getActivity(this, 0, new Intent(this, MainActivity.class), PendingIntent.FLAG_IMMUTABLE);
        Notification.Builder builder = new Notification.Builder(this, CHANNEL)
                .setSmallIcon(android.R.drawable.ic_dialog_info).setContentTitle("Arc").setContentText(text)
                .setContentIntent(open).setOngoing(ongoing).setOnlyAlertOnce(true)
                .setVisibility(Notification.VISIBILITY_PRIVATE).setAutoCancel(!ongoing);
        if (canCancel) {
            PendingIntent stop = PendingIntent.getService(this, 1, cancelIntent(this), PendingIntent.FLAG_IMMUTABLE);
            builder.addAction(new Notification.Action.Builder(null, "Cancel task", stop).build());
            builder.setProgress(0, 0, true);
        } else if (speaking != null) {
            PendingIntent hush = PendingIntent.getService(this, 2, turnIntent(this, HUSH), PendingIntent.FLAG_IMMUTABLE);
            builder.addAction(new Notification.Action.Builder(null, "Stop reading", hush).build());
        }
        return builder.build();
    }

    private void startProgress(String text, boolean canCancel, boolean playback) {
        Notification notification = notification(text, true, canCancel);
        if (Build.VERSION.SDK_INT >= 29) startForeground(PROGRESS_ID, notification, playback
                ? ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK : ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC);
        else startForeground(PROGRESS_ID, notification);
    }

    private void speak(String result) {
        if (ending) return;
        if (hushed || result.isEmpty()) { finish(); return; }
        speaking = "";
        try { startProgress("Reading your result", false, true); }
        catch (RuntimeException unavailable) { finish(); return; }
        // finalReply already rendered this for speech; rendering again could expand literal table text.
        String text = result.length() <= ArcDelivery.SPEECH_LIMIT ? result
                : result.substring(0, ArcDelivery.SPEECH_LIMIT) + ". See Arc for the full result.";
        // Far longer than any real reading, in case audio output stalls.
        main.postDelayed(speechLimit, 30_000 + text.length() * 150L);
        changed();
        speech = ArcVoice.speak(this, text, new ArcVoice.Listener() {
            @Override public void onSentence(String sentence) {
                if (ending) return;
                speaking = sentence;
                changed();
            }
            @Override public void onDone() { finish(); }
        });
    }

    private void finish() {
        if (ending) return;
        ending = true;
        active = false;
        speaking = null;
        main.removeCallbacks(speechLimit);
        ArcVoice.stop(speech);
        stopForeground(STOP_FOREGROUND_REMOVE);
        if (!answerSaved) notifyResult();
        stopSelf(turnStartId);
        changed();
    }

    private void notifyResult() {
        notifications.notify(RESULT_ID, notification(answerSaved ? "Arc has an update" : "Arc couldn't save the result", false, false));
    }

    @Override public void onTimeout(int startId, int foregroundServiceType) {
        cancelled.set(true);
        finish();
    }

    @Override public IBinder onBind(Intent intent) { return null; }

    @Override public void onDestroy() {
        if (!ending) {
            ending = true;
            active = false;
            speaking = null;
            ArcVoice.stop(speech);
            changed();
        }
        main.removeCallbacksAndMessages(null);
        worker.shutdownNow();
        super.onDestroy();
    }
}
