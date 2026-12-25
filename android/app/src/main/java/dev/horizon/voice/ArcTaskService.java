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
import java.util.concurrent.CopyOnWriteArrayList;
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
    // What Arc asked before doing something in its own app that can't be undone.
    private static final String APP_QUESTION = "app_question_v1";
    private static final long APP_QUESTION_AGE = 10 * 60_000L;
    static final String DEFAULT_MODEL = "nvidia/nemotron-3-ultra-550b-a55b:free";
    private static final long SPECS_AGE = 7 * 24 * 60 * 60_000L;
    private static final long LESSON_AGE = 24 * 60 * 60_000L;
    private static volatile boolean active;
    private static volatile String activeTurn = "";
    // The messages the active turn answers, and those sent since. TRANSCRIPT guards moving one from waiting to saved,
    // so the chat never shows it twice or not at all.
    static final Object TRANSCRIPT = new Object();
    private static volatile List<ArcInbox.Item> current = Collections.emptyList();
    private static final List<ArcInbox.Item> inbox = new CopyOnWriteArrayList<>();
    private static final String INBOX = "inbox_v1";
    // Whether the database holds the current messages. Until then they stay in the journal, so a crash can't lose them.
    private static volatile boolean currentSaved;
    // Who the active turn has messaged, to warn about asking twice if Android kills Arc before the answer.
    static final String HANDED_OFF = "handed_off";
    // How long Arc waits for the rest of a thought before it starts, and at most while the user is still typing.
    private static final long SETTLE_MS = 700, TYPING_MS = 1500, MAX_SETTLE_MS = 6000;
    private static volatile long typedAt;
    // What Arc is doing now, for the chat: empty while it is only thinking.
    private static volatile String step = "";
    private static volatile long stepAt;
    // A step is news, not a status line: the chat shows it this long, then goes back to typing dots.
    private static final long STEP_NOTICE_MS = 5000;
    // A follow-up offered under the last reply, tied to its turn.
    private static final String SUGGESTION = "suggestion_v1";
    // The sentence being read aloud, or empty while speech is starting. Null when Arc is not speaking.
    private static String speaking;
    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private final Handler main = new Handler(Looper.getMainLooper());
    private final AtomicBoolean cancelled = new AtomicBoolean();
    // The thread waiting for the model, if any. Guarded by cancelled.
    private Thread thinker;
    // Agent results already saved to this turn. Only the worker thread touches it.
    private final List<ArcDelivery.Shown> delivered = new ArrayList<>();
    // True while the turn asks for latest, current or today's information, whether or not it is graded, so a Boris
    // answer is labelled unchecked even when grading is skipped. Only the worker thread uses it.
    private boolean currentTurn;
    // The turn's evidence check found a shown Boris answer unsupported.
    private boolean evidenceFailed;
    // The planner finished and nothing was withheld, so its reply can stand in for the results it was based on.
    private boolean answered;
    // What the user might ask next, taken from the planner's reply.
    private String suggestion = "";
    // The reply is the harness fallback, which appends raw agent output.
    private boolean rawFallback;
    private SharedPreferences journal;
    private NotificationManager notifications;
    private ArcVoice.Speech speech;
    private boolean hushed;
    // Only a voice chat turn is read aloud. Typed and dictated messages get a silent reply.
    private boolean aloud;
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


    // Only called by an Activity on the main thread. Never dispatch twice on recreation.
    /** Sends a typed message. If Arc is busy it waits its turn, and Arc stops reading the last reply aloud. */
    static boolean submit(Context context, String prompt) {
        if (!active) return submit(context, prompt, false);
        if (inbox.size() >= ArcInbox.MAX_WAITING) return false;
        inbox.add(new ArcInbox.Item(prompt, System.currentTimeMillis(), ArcChannels.currentId(context)));
        sentLast = SystemClock.elapsedRealtime();
        saveInbox(context);
        if (speaking != null) hush(context);
        // Waiting its turn would be no use: the user wants what is running now to end.
        else if (ArcAppControl.stops(prompt)) cancel(context);
        return true;
    }

    /** The user is still writing, so Arc gives them a moment to finish before it starts. */
    static void typing() { typedAt = SystemClock.elapsedRealtime(); }

    /** What Arc is doing right now in a few words, or empty while it is thinking. */
    static String step() { return active ? step : ""; }

    /** How much longer the chat should show the current step, in milliseconds. "Stopping" stays until it's done. */
    static long stepNoticeLeft() {
        return STOPPING.equals(step) ? STEP_NOTICE_MS : stepAt + STEP_NOTICE_MS - SystemClock.elapsedRealtime();
    }

    /** The channel Arc is answering in, or 0 when it isn't working. */
    static long channel() {
        List<ArcInbox.Item> answering = current;
        return active && !answering.isEmpty() ? answering.get(0).channel : 0;
    }

    /** Whether Arc has read everything sent so far in the channel it is answering in. */
    static boolean seen() { return active && pending(channel()).stream().noneMatch(message -> message.getTurnId().startsWith(WAITING)); }

    /** A message the user might send next, or empty. Only offered under the reply it came with. */
    static String suggestion(Context context, String turnId) {
        String[] saved = journal(context).getString(SUGGESTION, "").split("\n", 2);
        return !active && saved.length == 2 && saved[0].equals(turnId) ? saved[1] : "";
    }

    /** One channel's messages that its transcript doesn't hold yet. Once the active turn is saved, its own carry the same turn ID. */
    static List<ChatMemoryStore.Message> pending(long channel) {
        List<ChatMemoryStore.Message> messages = new ArrayList<>();
        if (!active) return messages;
        String turn = activeTurn;
        for (ArcInbox.Item item : current) if (item.channel == channel) messages.add(new ChatMemoryStore.Message("user", item.text, WAITING, turn, item.sentAt));
        for (ArcInbox.Item item : inbox) {
            if (item.channel == channel) messages.add(new ChatMemoryStore.Message("user", item.text, WAITING, WAITING + item.sentAt, item.sentAt));
        }
        return messages;
    }

    static final String WAITING = "waiting:";
    private static final String STOPPING = "Stopping";
    private static volatile long sentLast;

    /**
     * Messages that never got a turn because Arc was stopped, so the user can send them again. They are never replayed
     * on their own: one could be a laptop action.
     */
    static String takeUnsent(Context context) {
        String saved = active ? "" : journal(context).getString(INBOX, "");
        if (saved.isEmpty()) return "";
        inbox.clear();
        journal(context).edit().remove(INBOX).apply();
        return saved;
    }

    private static void saveInbox(Context context) {
        synchronized (inbox) {
            List<ArcInbox.Item> unsaved = new ArrayList<>();
            if (!currentSaved) unsaved.addAll(current);
            unsaved.addAll(inbox);
            journal(context).edit().putString(INBOX, ArcInbox.join(unsaved)).apply();
        }
    }

    /** @param voiceChat the answer will be heard in a live conversation, so it is phrased for speech */
    static boolean submit(Context context, String prompt, boolean voiceChat) {
        if (active) return false;
        active = true;
        sentLast = SystemClock.elapsedRealtime();
        step = "";
        activeTurn = UUID.randomUUID().toString();
        current = Collections.singletonList(new ArcInbox.Item(prompt, System.currentTimeMillis(), ArcChannels.currentId(context)));
        currentSaved = false;
        inbox.clear();
        try {
            context.startForegroundService(new Intent(context, ArcTaskService.class)
                    .putExtra("turn", activeTurn).putExtra("prompt", prompt)
                    .putExtra("voice_chat", voiceChat));
            saveInbox(context);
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
                    if (CANCEL.equals(intent.getAction())) {
                        stopWork();
                        // Someone who pressed Stop doesn't want to hear about it.
                        hushed = true;
                        step = STOPPING;
                        changed();
                    }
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
        notifications.cancel(RESULT_ID);
        begin(intent.getBooleanExtra("voice_chat", false));
        return START_NOT_STICKY;
    }

    /** Runs the current messages as one turn. Returns false if Android wouldn't let the work start. */
    private boolean begin(boolean voiceChat) {
        ending = false;
        answerSaved = false;
        hushed = false;
        aloud = voiceChat;
        cancelled.set(false);
        try { startProgress("On it", true, false); }
        catch (RuntimeException unavailable) {
            journal.edit().putBoolean("service_failed", true).apply();
            end();
            return false;
        }
        String turnId = activeTurn;
        boolean interrupted = journal.getBoolean("in_flight", false);
        journal.edit().putBoolean("in_flight", true).putBoolean("service_failed", false).remove(HANDED_OFF).apply();
        worker.execute(() -> {
            if (interrupted) record("HARNESS", Update.problem(State.FAILED, "", "", Cause.INTERRUPTED));
            execute(turnId, voiceChat);
        });
        return true;
    }

    // Waits for the rest of a thought sent as several messages, then takes them all.
    private List<ArcInbox.Item> settle(boolean voiceChat) {
        long start = SystemClock.elapsedRealtime();
        while (!voiceChat && !cancelled.get()) {
            long now = SystemClock.elapsedRealtime();
            long quiet = Math.max(sentLast + SETTLE_MS, typedAt > sentLast ? typedAt + TYPING_MS : 0);
            if (now >= quiet || now - start >= MAX_SETTLE_MS) break;
            try { Thread.sleep(Math.min(100, quiet - now)); }
            catch (InterruptedException stopped) { Thread.currentThread().interrupt(); break; }
        }
        absorb(null, null);
        return current;
    }

    /** Moves waiting messages that belong to this turn into it, and returns them. Worker thread only. */
    private List<String> absorb(ChatMemoryStore memory, ChatMemoryStore.Turn turn) {
        if (inbox.isEmpty() || cancelled.get() || !active) return Collections.emptyList();
        List<ArcInbox.Item> joining = ArcInbox.joining(current, inbox, this::handledLocally, turn != null);
        if (joining.isEmpty()) return Collections.emptyList();
        synchronized (TRANSCRIPT) {
            if (turn != null) memory.addMessages(turn, ArcInbox.texts(joining), System.currentTimeMillis());
            List<ArcInbox.Item> all = new ArrayList<>(current);
            all.addAll(joining);
            current = all;
            inbox.removeAll(joining);
        }
        main.post(() -> {
            saveInbox(this);
            changed();
        });
        return ArcInbox.texts(joining);
    }

    private boolean handledLocally(String text) {
        return ArcDelegationSkills.localOverride(text, loadLessons()) != null
                || !ArcAppControl.parse(text, ArcAppActions.channelNames(this)).isEmpty()
                || object(APP_QUESTION).length() > 0 && (ArcAppControl.yes(text) || ArcAppControl.no(text));
    }

    /** Puts a "stop" that ended this turn into it, so it isn't answered again on its own. Worker thread only. */
    private void absorbStop(ChatMemoryStore memory, ChatMemoryStore.Turn turn) {
        ArcInbox.Item next = cancelled.get() && !inbox.isEmpty() ? inbox.get(0) : null;
        if (next == null || next.channel != channel() || !ArcAppControl.stops(next.text)) return;
        synchronized (TRANSCRIPT) {
            memory.addMessages(turn, Collections.singletonList(next.text), System.currentTimeMillis());
            List<ArcInbox.Item> all = new ArrayList<>(current);
            all.add(next);
            current = all;
            inbox.remove(next);
        }
        main.post(() -> saveInbox(this));
    }

    /**
     * What Arc asked about in its last reply. Only the next message in that channel can answer, so this forgets it.
     *
     * @param sentAt when the user sent the message; one typed before the question appeared can't answer it
     */
    private List<ArcAppControl.Action> takeAppQuestion(long sentAt, long channel) {
        JSONObject pending = object(APP_QUESTION);
        long asked = pending.optLong("time");
        // A "yes" in another channel is about something else, and leaves the question standing.
        if (!pending.optString("binding").equals(Long.toString(channel))) return Collections.emptyList();
        // Forgotten before anything is done, so a crash can't make one yes count twice.
        if (pending.length() == 0 || sentAt < asked || !journal.edit().remove(APP_QUESTION).commit()
                || sentAt - asked >= APP_QUESTION_AGE) return Collections.emptyList();
        return ArcAppControl.read(pending.optString("detail"));
    }

    /** Stops the turn, ending a model request in progress instead of waiting for it. */
    private void stopWork() {
        synchronized (cancelled) {
            cancelled.set(true);
            if (thinker != null) thinker.interrupt();
        }
    }

    /** Runs a model request that {@link #stopWork} may interrupt. Agent handoffs watch the flag themselves. */
    private <T> T thinking(java.util.concurrent.Callable<T> request) throws Exception {
        synchronized (cancelled) {
            if (cancelled.get()) throw new InterruptedException();
            thinker = Thread.currentThread();
        }
        try { return request.call(); }
        finally {
            synchronized (cancelled) {
                thinker = null;
                // The interrupt was for that request only; saving the turn still has to work.
                if (cancelled.get()) Thread.interrupted();
            }
        }
    }

    private void step(String doing) {
        if (!cancelled.get() && !doing.equals(step)) {
            stepAt = SystemClock.elapsedRealtime();
            step = doing;
        }
        publish();
    }

    private void execute(String turnId, boolean voiceChat) {
        List<ArcInbox.Item> messages = settle(voiceChat);
        String prompt = ArcInbox.join(messages);
        String reply = "Sorry, I couldn't get that done.";
        boolean saved = false;
        delivered.clear();
        evidenceFailed = false;
        rawFallback = false;
        answered = false;
        // Labelling only: the planner may shorten the query it sends ("price of gold"), so the prompt's own wording
        // ("right now") decides too. The answer gate stays the narrower isCurrentResearch.
        currentTurn = timeSensitive(ArcInbox.texts(messages));
        suggestion = "";
        String spoken = ArcDelivery.speakable(reply);
        try (ChatMemoryStore memory = new ChatMemoryStore(this)) {
            ArcDelegationSkills.Lessons lessons = loadLessons();
            SharedPreferences settings = getSharedPreferences("settings", MODE_PRIVATE);
            String repairThread = consumeApproval(prompt, messages.get(messages.size() - 1).sentAt, messages.get(0).channel, settings);
            boolean diagnostics = ArcInbox.asksForFailures(prompt);
            boolean showLearning = ArcInbox.asksForLearning(prompt);
            boolean resetLearning = ArcInbox.resetsLearning(prompt);
            ArcOrchestrator.Plan local = ArcDelegationSkills.localOverride(prompt, lessons);
            saveLessons(lessons);
            boolean approval = !repairThread.isEmpty() || (ArcHarness.approvesRepair(prompt) && prompt.toLowerCase(Locale.ROOT).contains("hermes"));
            ArcAppActions app = new ArcAppActions(this, memory, messages.get(0).channel, voiceChat);
            List<ArcAppControl.Action> asked = takeAppQuestion(messages.get(messages.size() - 1).sentAt, messages.get(0).channel);
            boolean confirmed = !asked.isEmpty() && ArcAppControl.yes(prompt), declined = !asked.isEmpty() && ArcAppControl.no(prompt);
            List<ArcAppControl.Action> told = local != null ? Collections.emptyList()
                    : ArcAppControl.parse(prompt, ArcAppActions.channelNames(this));
            boolean privateTurn = confirmed || declined || !told.isEmpty() || local != null || diagnostics || approval || showLearning || resetLearning || ArcHarness.privateRequest(prompt);
            boolean liveLaptop = ArcHarness.liveLaptopRequest(prompt);
            ChatMemoryStore.Turn turn = memory.beginTurn(ArcInbox.texts(messages), privateTurn || liveLaptop ? "arc-private" : "openrouter",
                    System.currentTimeMillis(), turnId, messages.get(0).channel);
            currentSaved = true;
            saveInbox(this);
            try {
                if (confirmed) {
                    reply = app.runConfirmed(asked);
                } else if (declined) {
                    reply = "Okay, I left it as it was.";
                } else if (approval) {
                    reply = repairThread.isEmpty() ? "There's nothing waiting on a yes from you right now."
                            : runRepair(repairThread, memory, turn, lessons);
                } else if (diagnostics) {
                    reply = diagnosticSummary(false);
                } else if (showLearning) {
                    reply = loadRoutingLearning(learningBinding(settings)).summary(System.currentTimeMillis());
                } else if (resetLearning) {
                    reply = journal.edit().remove(LEARNING).commit() ? "Done, I've cleared what I learned about research."
                            : "I couldn't clear that, sorry.";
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
                } else if (!told.isEmpty()) {
                    reply = app.run(told);
                } else if (privateTurn) {
                    // Straight to Boris: neither the question nor the answer goes to the online model.
                    ArcOrchestrator.Plan account = ArcHarness.accountPlan(prompt);
                    reply = account.jobs.isEmpty() ? account.reply
                            : ArcOrchestrator.report(account.jobs.get(0), runJob(account.jobs.get(0), memory, turn, lessons));
                } else if (ArcInbox.greeting(prompt)) {
                    reply = "Hey! What's up?";
                } else {
                    reply = runHarness(ArcInbox.texts(messages), voiceChat, settings, memory, turn, lessons, app);
                }
            } catch (Exception failure) {
                record("HARNESS", Update.problem(State.FAILED, "", "", Cause.UNKNOWN));
                reply = "Sorry, something went wrong on my side. Check your connection and try me again.";
            }
            absorbStop(memory, turn);
            if (answered) reply = ArcDelivery.withSources(reply, delivered);
            boolean replace = answered && ArcDelivery.standsAlone(reply, delivered);
            ArcDelivery.Reply last = ArcDelivery.finalReply(reply, replace ? Collections.emptyList() : delivered);
            // The evidence gate used to withhold a reply grading skipped as sensitive. Now that Boris's result is
            // shown, keep such a reply on this device only and give model history a placeholder instead.
            // After a failed check, model history keeps the warning and any new text but not Boris's raw answer, as
            // the evidence gate did before results were shown early.
            // A fallback reply likewise keeps only its status text: the raw agent output it appends stays on the device.
            String recall = !evidenceFailed && !rawFallback ? reply : last.saved != null ? last.saved
                    : evidenceFailed ? ArcDelivery.UNVERIFIED_NOTE : ArcDelivery.SHOWN_RECALL;
            if (ArcDelivery.borisShown(delivered) && ArcRoutingLearning.sensitiveText(recall)) recall = ArcDelivery.SENSITIVE_RECALL;
            if (replace) memory.completeTurnReplacingResults(turn, last.saved, recall, System.currentTimeMillis());
            else memory.completeTurn(turn, last.saved, recall, System.currentTimeMillis());
            // "Now in Work" is said in the channel being left, where it would look like a new reply.
            if (app.acted()) memory.markRead(messages.get(0).channel);
            boolean repairOffered = !object(APPROVAL).optString("detail").isEmpty() && last.saved != null && last.saved.endsWith(REPAIR_OFFER);
            if (!app.unconfirmed().isEmpty()) saveObject(APP_QUESTION, Long.toString(messages.get(0).channel), ArcAppControl.write(app.unconfirmed()));
            String next = !app.unconfirmed().isEmpty() ? "Yes, do it" : repairOffered ? "Yes, ask Hermes" : answered ? suggestion : "";
            journal.edit().putString(SUGGESTION, next.isEmpty() ? "" : turnId + "\n" + next).apply();
            spoken = last.spoken;
            saved = true;
        } catch (Exception storageFailure) {
            journal.edit().remove(APPROVAL).apply();
            reply = "I couldn't save that. If it was something on the laptop, check there before asking again.";
            spoken = ArcDelivery.speakable(reply);
        }
        journal.edit().putBoolean("in_flight", false).remove(HANDED_OFF).apply();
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

    private String runHarness(List<String> messages, boolean voiceChat, SharedPreferences settings, ChatMemoryStore memory,
                              ChatMemoryStore.Turn turn, ArcDelegationSkills.Lessons lessons, ArcAppActions app) throws Exception {
        String prompt = String.join("\n", messages);
        String key = new SecretStore(this).get("openrouter_key");
        String model = settings.getString("model", DEFAULT_MODEL).trim();
        if (key.isEmpty() || model.isEmpty()) {
            record("HARNESS", Update.problem(State.BLOCKED, "", "", Cause.MODEL_UNAVAILABLE));
            return "I need an OpenRouter key and a tool-capable model first. You can add both in Settings.";
        }
        EnumSet<ArcHarness.Tool> tools = EnumSet.of(ArcHarness.Tool.WEB_LOOKUP);
        SlackClient slack = new SlackClient(this, new SecretStore(this));
        if (slack.isConnectedAsArc()) {
            if (SlackTaskClient.configured(settings, false)) tools.add(ArcHarness.Tool.BORIS_LOOKUP);
            if (SlackTaskClient.configured(settings, true)) tools.addAll(EnumSet.of(ArcHarness.Tool.HERMES_REQUEST,
                    ArcHarness.Tool.HERMES_SPECS, ArcHarness.Tool.HERMES_HEALTH));
        }
        // Offered only when it could be needed: some models can chat but not call tools.
        if (ArcAppControl.mentionsApp(prompt)) tools.add(ArcHarness.Tool.ARC_APP);
        String binding = binding(settings);
        String learningTarget = learningBinding(settings);
        ArcRoutingLearning learning = loadRoutingLearning(learningTarget);
        boolean gradeResearch = tools.contains(ArcHarness.Tool.BORIS_LOOKUP);
        JSONObject specs = object(SPECS);
        boolean savedSpecs = binding.equals(specs.optString("binding")) && fresh(specs.optLong("time"), SPECS_AGE)
                && prompt.matches("(?is).*\\b(?:laptop|computer|hardware|cpu|gpu|ram|vram|specs|models?)\\b.*");
        String hints = ArcChannels.focus(this, channel()) + (savedSpecs ? "Recent Hermes laptop specs: " + specs.optString("detail") + "\n" : "")
                + (tools.contains(ArcHarness.Tool.HERMES_REQUEST) ? "" : "Hermes handoffs are not configured.\n")
                + (tools.contains(ArcHarness.Tool.BORIS_LOOKUP) ? "" : "Boris handoffs are not configured.\n")
                + "Recent tool problems:\n" + diagnosticSummary(true);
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
        List<String> asked = new ArrayList<>(messages);
        String reply = ArcHarness.run(messages, tools, new ArcHarness.Planner() {
            @Override public void heard(List<String> added) {
                asked.addAll(added);
                currentTurn |= timeSensitive(added);
                planner.heard(added);
            }

            @Override public ArcHarness.Step decide(List<ArcHarness.Result> results) throws Exception {
                step("");
                // An earlier answer that was dropped because the user added something doesn't count.
                finishedAnswer[0] = false;
                suggestion = "";
                ArcHarness.Step next = thinking(() -> planner.decide(results));
                if (next.answer != null) {
                    suggestion = ArcDelivery.suggestionIn(next.answer);
                    String said = String.join("\n", asked);
                    next = ArcHarness.Step.answer(ArcDelivery.withoutFalseCredit(
                            ArcDelivery.withoutOffer(ArcDelivery.withoutSuggestion(next.answer)), said, results));
                    // The model sometimes says it ended the call or made a channel without calling the tool.
                    if (ArcAppControl.mentionsApp(said) && !app.used() && ArcAppControl.claimsAction(next.answer)) {
                        next = ArcHarness.Step.answer(ArcAppControl.NOT_DONE);
                    } else if (results.isEmpty() && ArcRoutingLearning.needsLookup(said)
                            && !ArcHarness.liveLaptopRequest(said) && !ArcHarness.privateRequest(said)) {
                        // The model answered from memory what only the web can know, so Arc looks first and asks it again.
                        String query = said.replaceAll("\\s+", " ").trim();
                        suggestion = "";
                        next = ArcHarness.Step.call(new ArcHarness.Call("arc-looks-first", ArcHarness.Tool.WEB_LOOKUP.id,
                                query.substring(0, Math.min(query.length(), 200))));
                    }
                }
                finishedAnswer[0] = next.answer != null && !next.answer.trim().isEmpty();
                return next;
            }
        }, (tool, input) -> {
            started[0] = SystemClock.elapsedRealtime();
            switch (tool) {
                case WEB_LOOKUP: return lookUp(input);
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
                case ARC_APP: return app.run(ArcAppControl.command(input), false);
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
        }, () -> absorb(memory, turn));
        // Judged on everything the turn ended up answering, not only what it began with.
        String question = ArcInbox.research(asked);
        // What Arc read itself is behind its answer. Boris's word is checked as before, and with neither, facts that
        // change are not guessed.
        boolean web = ArcHarness.readTheWeb(steps);
        if (web && outcomes.stream().noneMatch(result -> result.update.state == State.COMPLETED)) lookups.clear();
        boolean askedBoris = !lookups.isEmpty();
        boolean currentResearch = !(web && !askedBoris)
                && (askedBoris ? ArcRoutingLearning.isCurrentResearch(question) : ArcRoutingLearning.needsLookup(question))
                && !ArcHarness.privateRequest(question) && !ArcHarness.liveLaptopRequest(question);
        // Grading scores the first eligible answer, so time-sensitive lookups go first: a background answer such as
        // "who wrote Hamlet" must not take the only grade from "the time in Paris". The sort is stable.
        Collections.sort(outcomes, (a, b) -> Boolean.compare(timeMarked(b), timeMarked(a)));
        String[] grades = {null};
        if (gradeResearch && finishedAnswer[0] && !cancelled.get()
                && learningTarget.equals(learningBinding(settings))) {
            String before = learning.snapshot();
            if (!outcomes.isEmpty()) step("Reading over what Boris found");
            grades[0] = learning.learn(question, outcomes,
                    answers -> thinking(() -> OpenRouterClient.gradeResearch(key, model, answers)), System.currentTimeMillis());
            String after = learning.snapshot();
            if (!cancelled.get() && learningTarget.equals(learningBinding(settings)) && !before.equals(after)) {
                saveObject(LEARNING, learningTarget, after);
            }
        }
        // A shown answer labelled unchecked needs the evidence result too, even when the prompt's own wording didn't
        // mark the turn as time-sensitive (e.g. "look up the time in Paris").
        boolean uncheckedShown = ArcDelivery.hasUnchecked(delivered);
        rawFallback = !finishedAnswer[0] || cancelled.get();
        answered = !rawFallback;
        if (cancelled.get() && finishedAnswer[0] && !uncheckedShown
                && (currentResearch || !lookups.isEmpty() && ArcRoutingLearning.asksForPresentFacts(question))) {
            // Stopped before the answer passed the check it needs, so it isn't shown or read out.
            reply = "Okay, I stopped before I could check that answer.";
        } else if (!uncheckedShown && !currentResearch && !lookups.isEmpty() && !ArcDelivery.borisShown(delivered)
                && ArcRoutingLearning.asksForPresentFacts(question) && finishedAnswer[0] && !cancelled.get()) {
            // A live-fact question Boris returned nothing for: no unchecked summary, only the gate's message and
            // each step's final status.
            answered = false;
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
                    ? ArcRoutingLearning.mayPublishCurrentAnswerWithEvidence(question, outcomes, grades[0])
                    : grades[0] == null || !ArcDelivery.scoresUnchecked(delivered, eligible, currentTurn)
                            || ArcRoutingLearning.citedClaimsSupported(grades[0], eligible);
            // Diagnostics record the gate's decision for gated turns only, exactly as before this change.
            if (currentResearch) {
                record("CURRENT_EVIDENCE", sourceSupported ? Update.of(State.COMPLETED, "")
                        : Update.problem(State.BLOCKED, "", "", Cause.INVALID_RESULT));
            }
            evidenceFailed = !sourceSupported;
            answered &= sourceSupported;
            // A failed check withholds the planner's synthesis where the turn or a lookup itself asks for time-sensitive
            // facts, since it may add claims Boris never made. A lookup labelled only because of incidental wording
            // elsewhere in the prompt ("I installed Python yesterday") keeps its synthesis, after the warning.
            boolean withhold = !sourceSupported && (currentResearch || ArcRoutingLearning.asksForPresentFacts(question)
                    || ArcDelivery.timeSensitiveLookupShown(delivered));
            // Withholding the synthesis must not drop another step's final status, such as a Hermes or Boris timeout,
            // which is only reported in the reply.
            reply = !askedBoris && withhold ? ArcDelivery.NOT_LOOKED_UP
                    : ArcDelivery.afterEvidenceCheck(withhold ? unfinishedSteps(steps) : reply, sourceSupported, delivered);
        }
        if (repair[0] != null) reply = offerRepair(reply, repair[0].tool, repair[0].update, binding, settings);
        if (app.unconfirmed().isEmpty()) return reply;
        // A yes must answer the app's own question, never the model's wording of it.
        StringBuilder done = new StringBuilder();
        for (ArcHarness.Result result : steps) {
            if (result.tool != ArcHarness.Tool.ARC_APP) return reply + "\n\n" + app.questions();
            if (result.update.state == State.COMPLETED) done.append(result.update.detail).append(' ');
        }
        return done + app.questions();
    }

    private Update lookUp(String query) {
        step("Looking that up");
        try {
            return Update.of(State.COMPLETED, thinking(() -> ArcWebLookup.find(query, java.time.ZoneId.systemDefault().getId(), ArcWebLookup::fetch)));
        } catch (Exception failed) {
            // Nothing was changed anywhere, so a second try with other words is safe.
            return Update.problem(cancelled.get() ? State.CANCELLED : State.BLOCKED, "", "I couldn't look that up on the web.", Cause.CONNECTION);
        } finally {
            step("");
        }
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
            text.append(step.tool.outcome(detail));
        }
        return text.toString();
    }

    private static final String REPAIR_OFFER =
            "Hermes got back to me, but I couldn't confirm it. Want me to ask Hermes to look into it?";

    private static boolean timeSensitive(List<String> messages) {
        for (String message : messages) if (ArcRoutingLearning.isTimeSensitiveLookup(message)) return true;
        return false;
    }

    private String offerRepair(String reply, ArcHarness.Tool tool, Update update, String binding, SharedPreferences settings) {
        if (!ArcHarness.repairable(tool, update) || cancelled.get() || !binding.equals(binding(settings))) return reply;
        saveObject(APPROVAL, offerBinding(binding, channel()), update.remoteId);
        return reply + "\n\n" + REPAIR_OFFER;
    }

    private Update runJob(ArcOrchestrator.Job job, ChatMemoryStore memory, ChatMemoryStore.Turn turn,
                          ArcDelegationSkills.Lessons lessons) {
        step("Messaging " + (job.capability.desktop() ? "Hermes" : "Boris"));
        Update result;
        try {
            result = delegate(job, update -> {
                if (update.state == State.SENT) {
                    journal.edit().putString(HANDED_OFF, job.capability.desktop() ? "Hermes" : "Boris").apply();
                }
                if (!update.terminal()) step(job.capability.doing());
            }, cancelled::get);
        } catch (Exception failed) {
            result = Update.problem(State.FAILED, "", "I couldn't confirm that went through.", Cause.UNKNOWN);
        }
        if (result.needsClarification) {
            lessons.observe(job, result);
            saveLessons(lessons);
        }
        deliver(memory, turn, ArcDelivery.immediate(job, result, currentTurn, ArcDelivery.borisShown(delivered)));
        step("");
        return result;
    }

    private String runRepair(String thread, ChatMemoryStore memory, ChatMemoryStore.Turn turn, ArcDelegationSkills.Lessons lessons) {
        Update result = runJob(new ArcOrchestrator.Job(Capability.HERMES_REPAIR, thread), memory, turn, lessons);
        record("HERMES_REPAIR", result);
        return result.detail;
    }

    /** @param sentAt when the user sent the message; one typed before the offer appeared can't answer it */
    private String consumeApproval(String prompt, long sentAt, long channel, SharedPreferences settings) {
        JSONObject pending = object(APPROVAL);
        if (pending.length() == 0 || sentAt < pending.optLong("time")) return "";
        // A "yes" in another channel is about something else, and leaves the offer standing.
        if (!pending.optString("binding").endsWith(offerBinding("", channel))) return "";
        String thread = pending.optString("detail");
        // Timed from when it was sent, so an approval that waited behind another message still counts.
        boolean approved = ArcHarness.repairApproved(prompt, thread, pending.optString("binding"), offerBinding(binding(settings), channel),
                pending.optLong("time"), sentAt);
        // Persist consumption before sending the follow-up so process death can't replay an approval.
        return journal.edit().remove(APPROVAL).commit() && approved ? thread : "";
    }

    private static String offerBinding(String binding, long channel) { return binding + "#" + channel; }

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
                if (state == State.CANCELLED || state == State.COMPLETED) continue;
                if (hints && (!fresh(Long.parseLong(fields[0]), LESSON_AGE) || perTool.getOrDefault(fields[1], 0) >= 3)) continue;
                perTool.merge(fields[1], 1, Integer::sum);
                Cause cause = Cause.valueOf(fields[3]);
                text.append("- ").append(fields[1]).append(": ").append(state.name().toLowerCase(Locale.ROOT))
                        .append(" (").append(cause.name()).append("). ").append(cause.next);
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
        String doing = step;
        main.post(() -> {
            if (ending) return;
            notifications.notify(PROGRESS_ID, notification(doing.isEmpty() ? "On it" : doing, true, true));
            changed();
        });
    }

    private void changed() { changed(this); }

    /** Tells the screen to read the conversation, the channels and Arc's progress again. */
    static void changed(Context context) {
        context.sendBroadcast(new Intent(CHANGED).setPackage(context.getPackageName()), "dev.horizon.voice.permission.INTERNAL");
    }

    private Notification notification(String text, boolean ongoing, boolean canCancel) {
        PendingIntent open = PendingIntent.getActivity(this, 0, new Intent(this, MainActivity.class)
                .putExtra(MainActivity.EXTRA_CHANNEL, current.isEmpty() ? ArcChannels.MAIN : current.get(0).channel),
                PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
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
        // Someone who has already moved on doesn't want the last answer read out first.
        if (!aloud || hushed || result.isEmpty() || !inbox.isEmpty()) { finish(); return; }
        String turn = activeTurn;
        speaking = "";
        try { startProgress("Reading my reply", false, true); }
        catch (RuntimeException unavailable) { finish(); return; }
        // finalReply already rendered this for speech; rendering again could expand literal table text.
        String text = result.length() <= ArcDelivery.SPEECH_LIMIT ? result
                : result.substring(0, ArcDelivery.SPEECH_LIMIT) + ". See Arc for the full result.";
        // Far longer than any real reading, in case audio output stalls.
        main.postDelayed(speechLimit, 30_000 + text.length() * 150L);
        changed();
        speech = ArcVoice.speak(this, text, new ArcVoice.Listener() {
            @Override public void onSentence(String sentence) {
                if (ending || !turn.equals(activeTurn)) return;
                speaking = sentence;
                changed();
            }
            @Override public void onDone() { if (turn.equals(activeTurn)) finish(); }
        });
    }

    /** Closes the turn, then answers what was sent meanwhile. The turn's work must be over. */
    private void finish() {
        if (ending) return;
        if (inbox.isEmpty()) { end(); return; }
        if (!answerSaved) notifyResult();
        List<ArcInbox.Item> batch = ArcInbox.joining(Collections.emptyList(), inbox, this::handledLocally, false);
        // A new ID first, so stopping speech can't close the turn that follows, nor can an old Cancel button.
        activeTurn = UUID.randomUUID().toString();
        currentSaved = false;
        current = batch;
        speaking = null;
        main.removeCallbacks(speechLimit);
        ArcVoice.stop(speech);
        speech = null;
        step = "";
        inbox.removeAll(batch);
        // This stays in the running foreground service: Android wouldn't allow a new one from the background.
        if (!begin(false)) return;
        saveInbox(this);
        changed();
    }

    /** Stops the service. Messages still waiting stay in the journal for {@link #takeUnsent}. */
    private void end() {
        if (ending) return;
        ending = true;
        active = false;
        speaking = null;
        main.removeCallbacks(speechLimit);
        ArcVoice.stop(speech);
        stopForeground(STOP_FOREGROUND_REMOVE);
        if (!answerSaved) notifyResult();
        if (ArcAppActions.deleteLeftChannel(this)) notifications.cancel(RESULT_ID);
        stopSelf(turnStartId);
        changed();
    }

    private void notifyResult() {
        notifications.notify(RESULT_ID, notification(answerSaved ? "I've got an answer for you" : "I couldn't save that one", false, false));
    }

    @Override public void onTimeout(int startId, int foregroundServiceType) {
        stopWork();
        end();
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
