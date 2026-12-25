package dev.horizon.voice;

import java.io.IOException;
import java.util.ArrayList;
import java.util.EnumSet;
import java.util.List;

import static dev.horizon.voice.ArcOrchestrator.Capability;
import static dev.horizon.voice.ArcOrchestrator.Cause;
import static dev.horizon.voice.ArcOrchestrator.State;
import static dev.horizon.voice.ArcOrchestrator.Update;

public final class ArcDeliveryTest {
    private static final ArcOrchestrator.Job LOOKUP =
            new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up latest official python version today", true);
    private static final String ANSWER = "The latest stable release is Python 3.15.3, released on December 8, 2026.";
    private static final Update DONE = Update.of(State.COMPLETED, ANSWER);

    public static void main(String[] args) {
        completedResultIsShownImmediately();
        currentClaimIsLabelledUncheckedWhenShown();
        unfinishedOrEmptyResultsAreNotShown();
        unmatchedLayoutIsShownWithoutClaimingCompletion();
        plannerFailureKeepsAnswerWithoutRepeatingIt();
        repairResultIsNotRepeated();
        failedEvidenceAddsNoteInsteadOfHidingAnswer();
        warningIsSpokenBeforeTheClaim();
        passedEvidenceIsNeverCalledVerified();
        borisWarningNeedsABorisResult();
        repeatedReportIsNotSavedTwiceButIsSpoken();
        followUpIsSpokenWithTheAnswer();
        newPlannerTextIsStillSaved();
        lookupRequestAloneTriggersUncheckedLabel();
        clippingKeepsTheResultLabel();
        retoldAnswerKeepsItsSourceAndReplacesTheResult();
        agentsAreCreditedOnlyWhenTheyAnswered();
        plannerProseEndingInAColonIsKept();
        resultsAreSpokenInChatOrder();
        noGradeMeansNoCheckedNote();
        followUpWithoutTheResultStillSpeaksIt();
        repeatedClaimIsSpokenAfterItsLabel();
        labelThatCannotFitOmitsTheResult();
        finalAnswerAlwaysFitsInSpeech();
        asOfLookupIsLabelledUnchecked();
        codeBlockReplyKeepsItsFirstLine();
        tableWithoutLeadingPipeKeepsItsHeader();
        rightNowIsTimeSensitive();
        longFinalAnswerTakesPriorityInSpeech();
        resultAfterLeadInIsNotRepeated();
        backgroundTimePhrasesAreNotTimeSensitive();
        recommendationBeforeAResultIsKept();
        partialCheckWarningIsSpokenBeforeTheSynthesis();
        speechBudgetCountsRenderedTables();
        requestToActRightNowIsNotGated();
        caveatNamingAnAgentIsKept();
        timeLookupIsLabelledUnchecked();
        fencedTableIsRenderedOnceForSpeech();
        evidenceAppliesToEveryUncheckedLookup();
        adviceRightNowIsNotGated();
        clippingKeepsEvidencePreamble();
        unverifiedWarningKeepsUnrelatedAdvice();
        incidentalTimeWordingIsIgnored();
        gateIsUnchangedForOrdinaryAdvice();
        explicitAsOfDateLabelsLookup();
        partialCheckNoteIsSpokenBeforeBorisResults();
        emphasisOnlyRepeatIsNotSavedTwice();
        spareSpeechBudgetKeepsResultsWhole();
        promptIntentLabelsShortenedQuery();
        codeCorrectionIsNotADuplicate();
        shortenedSpokenResultSaysSo();
        codeExampleKeepsRepeatedCommand();
        correctedLinkIsNotADuplicate();
        omittedResultGetsAPointer();
        fallbackClosesTheUncheckedLabel();
        freshLookupKeepsChannelEligibility();
        innerBackticksDoNotCloseTildeFence();
        linkWithParenthesesIsProtected();
        quotedClaimBeingCorrectedIsKept();
        sensitiveResultIsDetectedAnywhere();
        otherAgentsLabelIsNotARepeat();
        gradeCoversOnlyTheResultItScored();
        multilineLeadInMustNameTheAgent();
        repeatsAreRemovedInAnyOrder();
        presentFactsInThePromptWithholdOnFailure();
        eachBorisResultNamesItsLookup();
        clockFormsMatchSlack();
        unrelatedGradeDecidesNothing();
        leadingTimingIsNotAFact();
        clockQuestionsOnly();
        leadInLineGoesWithItsRepeat();
        asOfInTheQuestionWithholds();
        technicalTimeWordingIsNotClockTime();
        withheldSynthesisKeepsOnlyTheNote();
        quotedRepeatInTheMiddleIsKept();
        tomorrowIsTimeSensitive();
        emailTopicIsNotSensitive();
        failingGradeCountsDespiteAnUngradedLookup();
        standaloneNowIsTimeSensitive();
        repeatAfterArcsNoteIsRemoved();
        standaloneAttributionGoesWithItsRepeat();
        noteLetsUncheckedHeadsYieldToTheAnswer();
        attributedRepeatBeforeANewlineFollowUp();
        incidentalWordingDoesNotWithholdSynthesis();
        continuedBlockIsNotDeduplicated();
        System.out.println("Arc delivery tests passed");
    }

    private static void completedResultIsShownImmediately() {
        ArcOrchestrator.Job plain = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up the population of Oslo", true);
        ArcDelivery.Shown shown = ArcDelivery.immediate(plain, DONE, false);
        check(shown != null && ("Boris says: (the population of Oslo) " + ANSWER).equals(shown.message),
                "A completed Boris result must be shown as soon as Arc reads it");
    }

    private static void currentClaimIsLabelledUncheckedWhenShown() {
        ArcDelivery.Shown shown = ArcDelivery.immediate(LOOKUP, DONE, true);
        check(shown.message.equals(ArcDelivery.UNCHECKED_LABEL + "(latest official python version today) " + ANSWER),
                "A current claim must say it is not yet source-checked in the same message");
        ArcOrchestrator.Job specs = new ArcOrchestrator.Job(Capability.LAPTOP_SPECS, "");
        check(!ArcDelivery.immediate(specs, Update.of(State.COMPLETED, "16 GiB RAM"), true).message
                .contains("source-checked"), "Only Boris research carries the source-check label");
    }

    private static void unfinishedOrEmptyResultsAreNotShown() {
        check(ArcDelivery.immediate(LOOKUP, Update.of(State.SENT, "I messaged Boris"), false) == null, "Progress is not a result");
        check(ArcDelivery.immediate(LOOKUP, Update.of(State.TIMED_OUT, "No reply"), false) == null, "A timeout is not a result");
        check(ArcDelivery.immediate(LOOKUP, Update.of(State.COMPLETED, "  "), false) == null, "An empty result is not shown");
        check(ArcDelivery.immediate(null, DONE, false) == null, "A result needs its job");
    }

    private static void unmatchedLayoutIsShownWithoutClaimingCompletion() {
        ArcOrchestrator.Job job = new ArcOrchestrator.Job(Capability.WINDOWS, "Move VS Code to HDMI-1");
        Update unmatched = Update.problem(State.FAILED, "100.01",
                ArcDelivery.UNMATCHED_LAYOUT_HEAD + "Visual Studio Code is on HDMI-1 (windowed).", Cause.INVALID_RESULT);
        ArcDelivery.Shown shown = ArcDelivery.immediate(job, unmatched, false);
        check(shown != null && shown.update == unmatched && shown.message.equals(unmatched.detail),
                "Show the actual layout and its warning without waiting for the planner or changing the failed state");
        check(ArcDelivery.finalReply(unmatched.detail, list(shown)).saved == null, "Don't save the same layout twice");
        Update malformed = Update.problem(State.FAILED, "100.01", "No verifiable layout", Cause.INVALID_RESULT);
        check(ArcDelivery.immediate(job, malformed, false) == null, "Malformed evidence is not shown as a layout");
    }

    // The Dec 8 failure: Boris answered, then the planner stalled or failed. The answer must already be on screen,
    // and the harness fallback, which lists tool results, must not show it a second time.
    private static void plannerFailureKeepsAnswerWithoutRepeatingIt() {
        List<ArcDelivery.Shown> shown = new ArrayList<>();
        String fallback = ArcHarness.run(LOOKUP.request, EnumSet.of(ArcHarness.Tool.BORIS_LOOKUP), results -> {
            if (results.isEmpty()) return ArcHarness.Step.call(new ArcHarness.Call("1", "boris_lookup", LOOKUP.request));
            throw new IOException("planner unavailable");
        }, (tool, input) -> {
            shown.add(ArcDelivery.immediate(LOOKUP, DONE, true));
            return DONE;
        }, () -> false);
        check(fallback.contains("Boris: " + ANSWER), "The fallback lists the tool result");
        ArcDelivery.Reply last = ArcDelivery.finalReply(fallback, shown);
        check(last.saved != null && last.saved.startsWith("I couldn't reach my model") && !last.saved.contains(ANSWER),
                "The planner failure is saved once, without repeating the shown answer");
        check(last.spoken.contains(ANSWER), "Speech still includes the answer, which was never read out");
    }

    private static void repairResultIsNotRepeated() {
        ArcOrchestrator.Job repair = new ArcOrchestrator.Job(Capability.HERMES_REPAIR, "1796751382.737969");
        Update repaired = Update.of(State.COMPLETED, "Hermes reported: The observation is now confirmed.");
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(repair, repaired, false));
        check(ArcDelivery.finalReply(repaired.detail, shown).saved == null, "A raw repair result must not be saved twice");
    }

    private static void failedEvidenceAddsNoteInsteadOfHidingAnswer() {
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(LOOKUP, DONE, true));
        String reply = ArcDelivery.afterEvidenceCheck("Python 3.15.3 is the latest.", false, shown);
        ArcDelivery.Reply last = ArcDelivery.finalReply(reply, shown);
        check(last.saved != null && last.saved.startsWith(ArcDelivery.UNVERIFIED_NOTE)
                        && last.saved.endsWith("Python 3.15.3 is the latest."),
                "A failed source check adds a warning before the answer instead of replacing it");
    }

    private static void warningIsSpokenBeforeTheClaim() {
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(LOOKUP, DONE, true));
        ArcDelivery.Reply last = ArcDelivery.finalReply(ArcDelivery.afterEvidenceCheck("", false, shown), shown);
        check(last.spoken.startsWith(ArcDelivery.UNVERIFIED_NOTE) && last.spoken.contains(ANSWER),
                "The warning must be read first, so speech truncation can never drop it");
    }

    private static void passedEvidenceIsNeverCalledVerified() {
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(LOOKUP, DONE, true));
        String reply = ArcDelivery.afterEvidenceCheck("Python 3.15.3 is the latest.", true, shown);
        check(reply.equals(ArcDelivery.NOT_CHECKED_NOTE + "\n\nPython 3.15.3 is the latest."),
                "Even a passing grade only closes the label: the grader can't open sources, so currency isn't confirmed");
        check("Hi".equals(ArcDelivery.afterEvidenceCheck("Hi", true, new ArrayList<>())),
                "Without a shown Boris result, a passed check adds nothing");
        // As the harness reports a stop: its own line, then each result.
        String stopped = ArcDelivery.afterEvidenceCheck(ArcHarness.STOPPED + "\n\nBoris: " + ANSWER, true, shown);
        check(ArcDelivery.STOPPED_UNCHECKED_NOTE.equals(ArcDelivery.finalReply(stopped, shown).saved),
                "Stopping after an unchecked result is said in one sentence, without repeating the result");
        String timedOut = ArcDelivery.afterEvidenceCheck(ArcHarness.STOPPED + "\n\nHermes timed out.", true, shown);
        check((ArcDelivery.STOPPED_UNCHECKED_NOTE + "\n\nHermes timed out.").equals(ArcDelivery.finalReply(timedOut, shown).saved),
                "What happened to the other steps is still said");
    }

    private static void borisWarningNeedsABorisResult() {
        ArcOrchestrator.Job specs = new ArcOrchestrator.Job(Capability.LAPTOP_SPECS, "");
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(specs, Update.of(State.COMPLETED, "16 GiB RAM"), true));
        String reply = ArcDelivery.afterEvidenceCheck("Latest model fits.", false, shown);
        check(ArcDelivery.UNSUPPORTED_CURRENT.equals(reply), "A Hermes result must not be described as Boris's answer");
        String spoken = ArcDelivery.finalReply(reply, shown).spoken;
        check(spoken.contains("16 GiB RAM") && !spoken.contains(ArcDelivery.UNVERIFIED_NOTE),
                "The Hermes result is read, without the warning that would qualify a Boris answer");
    }

    private static void repeatedReportIsNotSavedTwiceButIsSpoken() {
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(LOOKUP, DONE, false));
        ArcDelivery.Reply last = ArcDelivery.finalReply(shown.get(0).message, shown);
        check(last.saved == null, "The same report must not be saved twice");
        check(shown.get(0).message.equals(last.spoken), "Arc still reads out the shown answer once");
    }

    private static void followUpIsSpokenWithTheAnswer() {
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(LOOKUP, DONE, false));
        ArcDelivery.Reply last = ArcDelivery.finalReply(shown.get(0).message + "\n\nWould you like more details?", shown);
        check("Would you like more details?".equals(last.saved), "Only the new follow-up text is saved");
        check(last.spoken.contains(ANSWER) && last.spoken.endsWith("Would you like more details?"),
                "Speech keeps the answer before the follow-up");
    }

    private static void newPlannerTextIsStillSaved() {
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(LOOKUP, DONE, false));
        ArcDelivery.Reply last = ArcDelivery.finalReply("Python 3.15.3 is the latest release.", shown);
        check("Python 3.15.3 is the latest release.".equals(last.saved), "A new final answer is saved");
        ArcDelivery.Reply plain = ArcDelivery.finalReply("Hey! What can I help with?", new ArrayList<>());
        check("Hey! What can I help with?".equals(plain.saved) && plain.saved.equals(plain.spoken),
                "Turns without agent results are unchanged");
    }

    private static void lookupRequestAloneTriggersUncheckedLabel() {
        check(ArcDelivery.immediate(LOOKUP, DONE, false).message.startsWith(ArcDelivery.UNCHECKED_LABEL),
                "A current lookup is labelled unchecked even when the turn is not graded, such as a mixed laptop turn");
        ArcOrchestrator.Job plain = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up the population of Oslo", true);
        check(ArcDelivery.immediate(plain, DONE, false).message.startsWith("Boris says: "),
                "A lookup that isn't about current information keeps the plain label");
    }

    private static void clippingKeepsTheResultLabel() {
        StringBuilder long_ = new StringBuilder(ArcDelivery.UNCHECKED_LABEL);
        for (int i = 0; i < 400; i++) long_.append("word ");
        String clipped = ArcDelivery.clipKeepingLabel(long_.toString(), 1200, "…");
        check(clipped.startsWith(ArcDelivery.UNCHECKED_LABEL + "…") && clipped.length() == 1200,
                "Clipping keeps the unchecked label and stays within its limit");
        check("…ef".equals(ArcDelivery.clipKeepingLabel("abcdef", 3, "…")), "Other text is clipped to its tail as before");
        check("abc".equals(ArcDelivery.clipKeepingLabel("abc", 3, "…")), "Short text is unchanged");
    }

    private static void retoldAnswerKeepsItsSourceAndReplacesTheResult() {
        ArcOrchestrator.Job job = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up what Kotlin 2.4 adds", true);
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(job, Update.of(State.COMPLETED,
                "Kotlin 2.4 adds context parameters and explicit backing fields. [Kotlin](https://www.kotlinlang.org/docs/whatsnew24.html)"), false));
        String retold = "Kotlin 2.4 brings context parameters and explicit backing fields.";
        check(!ArcDelivery.standsAlone(retold, shown), "a reply without the source can't replace the result");
        String sourced = ArcDelivery.withSources(retold, shown);
        check(sourced.equals(retold + " ([kotlinlang.org](https://www.kotlinlang.org/docs/whatsnew24.html))")
                && ArcDelivery.standsAlone(sourced, shown), "the source is added, so the answer shows once");
        check(sourced.equals(ArcDelivery.withSources(sourced, shown)), "a source already there isn't repeated");
        check("Done.".equals(ArcDelivery.withSources("Done.", shown)), "a reply that doesn't retell the result gets no source");
    }

    private static void agentsAreCreditedOnlyWhenTheyAnswered() {
        ArcHarness.Result boris = new ArcHarness.Result(null, ArcHarness.Tool.BORIS_LOOKUP, DONE);
        String claimed = "Tokyo. (Boris confirms.)";
        check("Tokyo.".equals(ArcDelivery.withoutFalseCredit(claimed, "capital of Japan", List.of())), "false credit goes");
        check("Tokyo.".equals(ArcDelivery.withoutFalseCredit("Tokyo. Boris confirmed it.", "capital of Japan", List.of())), "as a sentence too");
        check(claimed.equals(ArcDelivery.withoutFalseCredit(claimed, "capital of Japan", List.of(boris))), "earned credit stays");
        ArcHarness.Result web = new ArcHarness.Result(null, ArcHarness.Tool.WEB_LOOKUP, DONE);
        check("Tokyo.".equals(ArcDelivery.withoutFalseCredit(claimed, "capital of Japan", List.of(web))), "Arc's own search isn't Boris's word");
        check(claimed.equals(ArcDelivery.withoutFalseCredit(claimed, "what did boris say", List.of())), "so does an answer about Boris");
    }

    private static void plannerProseEndingInAColonIsKept() {
        Update brief = Update.of(State.COMPLETED, "Python 3.15.3.");
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(LOOKUP, brief, false));
        ArcDelivery.Reply last = ArcDelivery.finalReply("Avoid upgrading to: Python 3.15.3.", shown);
        check("Avoid upgrading to: Python 3.15.3.".equals(last.saved), "Only Arc's own result labels are stripped");
    }

    private static void resultsAreSpokenInChatOrder() {
        ArcOrchestrator.Job specs = new ArcOrchestrator.Job(Capability.LAPTOP_SPECS, "");
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(LOOKUP, DONE, true));
        shown.add(ArcDelivery.immediate(specs, Update.of(State.COMPLETED, "16 GiB RAM"), true));
        String spoken = ArcDelivery.finalReply(ArcDelivery.afterEvidenceCheck("", false, shown), shown).spoken;
        int hermes = spoken.indexOf("16 GiB RAM"), warning = spoken.indexOf(ArcDelivery.UNVERIFIED_NOTE), claim = spoken.indexOf(ANSWER);
        check(warning == 0 && warning < claim && claim < hermes,
                "Speech reads the warning first, then the results as they appeared in the chat");
    }

    // Grading can be skipped, e.g. for a prompt containing an email address, while publication is still allowed.
    private static void noGradeMeansNoCheckedNote() {
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(LOOKUP, DONE, true));
        String reply = ArcDelivery.afterEvidenceCheck("Python 3.15.3 is the latest.", true, shown);
        check(reply.equals(ArcDelivery.NOT_CHECKED_NOTE + "\n\nPython 3.15.3 is the latest."),
                "Without a grade, Arc must not claim a source check ran, and the paraphrase carries the unchecked note");
        ArcOrchestrator.Job plain = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up the population of Oslo", true);
        check("Oslo has 700,000 people.".equals(ArcDelivery.afterEvidenceCheck("Oslo has 700,000 people.", true,
                list(ArcDelivery.immediate(plain, DONE, false)))), "A plain result needs no note");
    }

    private static void followUpWithoutTheResultStillSpeaksIt() {
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(LOOKUP, DONE, false));
        ArcDelivery.Reply last = ArcDelivery.finalReply("Want me to check the release notes too?", shown);
        check(last.spoken.contains(ANSWER) && last.spoken.endsWith("Want me to check the release notes too?"),
                "A follow-up that doesn't repeat the result must not hide it from speech");
    }

    private static void repeatedClaimIsSpokenAfterItsLabel() {
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(LOOKUP, DONE, true));
        String spoken = ArcDelivery.finalReply("Python 3.15.3 is the latest release.", shown).spoken;
        check(spoken.startsWith(ArcDelivery.UNCHECKED_LABEL), "The unchecked label is read before the planner restates the claim");
    }

    private static void labelThatCannotFitOmitsTheResult() {
        String text = ArcDelivery.UNCHECKED_LABEL + "The figure is 42 and more words follow here.";
        check(ArcDelivery.clipKeepingLabel(text, 10, "").isEmpty(), "A result that can't keep its label is omitted");
    }

    private static void finalAnswerAlwaysFitsInSpeech() {
        StringBuilder long_ = new StringBuilder();
        while (long_.length() < 3000) long_.append("Benchmark detail for this model. ");
        ArcOrchestrator.Job research = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up the best 1B model", true);
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(research, Update.of(State.COMPLETED, long_.toString()), false));
        String conclusion = "This model won't fit in your laptop's RAM.";
        String spoken = ArcDelivery.finalReply(conclusion, shown).spoken;
        check(spoken.length() <= ArcDelivery.SPEECH_LIMIT && spoken.endsWith(conclusion) && spoken.contains("Boris says:"),
                "The final answer is read first and long results are shortened after it");
    }

    private static void asOfLookupIsLabelledUnchecked() {
        ArcOrchestrator.Job fed = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up the Fed rate as of this morning", true);
        check(ArcDelivery.immediate(fed, DONE, false).message.startsWith(ArcDelivery.UNCHECKED_LABEL),
                "An as-of lookup is time-sensitive, like SlackTaskClient treats it");
        check(ArcRoutingLearning.isTimeSensitiveLookup("What was the Fed rate as of this morning?"),
                "Boris is asked for dated sources for the same wording");
    }

    private static void codeBlockReplyKeepsItsFirstLine() {
        Update code = Update.of(State.COMPLETED, "```python\nimport asyncio\n```\n[Docs](https://docs.python.org)");
        ArcDelivery.Shown shown = ArcDelivery.immediate(LOOKUP, code, false);
        check(shown.message.startsWith(ArcDelivery.UNCHECKED_HEAD + " (latest official python version today)\n```python"),
                "A fenced reply starts on its own line");
        check(ArcDelivery.finalReply(shown.message, list(shown)).saved == null, "The fenced form is still recognised as shown");
        check(ArcDelivery.clipKeepingLabel(shown.message + " padding padding padding padding", 140, "…").startsWith(ArcDelivery.UNCHECKED_HEAD + " (latest official python version today)\n"),
                "Clipping keeps a head, with its lookup, followed by a line break");
    }

    private static void tableWithoutLeadingPipeKeepsItsHeader() {
        Update table = Update.of(State.COMPLETED, "Version | Released\n--- | ---\n3.15.3 | 2026-12-08");
        String message = ArcDelivery.immediate(LOOKUP, table, false).message;
        check(message.startsWith(ArcDelivery.UNCHECKED_HEAD + " (latest official python version today)\nVersion | Released"),
                "A table header starts on its own line");
        String rendered = ArcReplyFormat.parse(message).text;
        check(rendered.startsWith(ArcDelivery.UNCHECKED_HEAD) && rendered.contains("• 3.15.3: Released: 2026-12-08"),
                "The label survives formatting and the table still renders");
    }

    private static void rightNowIsTimeSensitive() {
        check(ArcRoutingLearning.isTimeSensitiveLookup("What is the Fed interest rate right now?"),
                "Explicit present-time wording counts as time-sensitive");
        check(!ArcRoutingLearning.isCurrentResearch("Look up the population of Oslo"), "Ordinary lookups are not time-sensitive");
    }

    private static void longFinalAnswerTakesPriorityInSpeech() {
        boolean headAlone = false;
        for (int size = 900; size <= ArcDelivery.SPEECH_LIMIT; size += 7) {
            StringBuilder answer = new StringBuilder();
            while (answer.length() < size) answer.append('a');
            String finalText = answer.toString();
            // A plain result shrinks or drops so the final answer always fits.
            ArcOrchestrator.Job plain = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up the population of Oslo", true);
            String plainSpoken = ArcDelivery.finalReply(finalText, list(ArcDelivery.immediate(plain, DONE, false))).spoken;
            // Results come before the final answer, but never push its end past what TTS reads.
            int answerEnd = plainSpoken.indexOf(finalText) + finalText.length();
            check(plainSpoken.contains(finalText) && answerEnd <= ArcDelivery.SPEECH_LIMIT,
                    "A final answer that fits on its own is never cut off by plain agent excerpts (" + size + ")");
            // An unchecked label is never dropped; it is read first, so only the synthesis's end can meet the cap.
            String spoken = ArcDelivery.finalReply(finalText, list(ArcDelivery.immediate(LOOKUP, DONE, true))).spoken;
            check(spoken.startsWith(ArcDelivery.UNCHECKED_HEAD.substring(0, 27)) && spoken.endsWith(finalText),
                    "The unchecked label is always read before the synthesis (" + size + ")");
            headAlone |= spoken.startsWith("Boris says (not checked yet): (latest official python version today), it's in our chat.");
        }
        check(headAlone, "With room only for the head, the head alone is read");
    }

    private static void resultAfterLeadInIsNotRepeated() {
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(LOOKUP, DONE, true));
        ArcDelivery.Reply last = ArcDelivery.finalReply("Here's what Boris found:\n" + ANSWER + "\n\nWant the release notes?", shown);
        check("Want the release notes?".equals(last.saved), "A verbatim result after a one-line lead-in isn't saved twice");
        ArcDelivery.Reply quote = ArcDelivery.finalReply("Here's what Boris found:\nPython 3.15.3, released on December 8.", shown);
        check(quote.saved != null && quote.saved.contains("Python 3.15.3"), "Prose that only quotes part of the result is kept");
    }

    private static void backgroundTimePhrasesAreNotTimeSensitive() {
        check(!ArcRoutingLearning.isCurrentResearch("I installed Python yesterday. How do I create a virtual environment?"),
                "A time phrase in the user's background doesn't trigger the evidence gate");
    }

    private static void recommendationBeforeAResultIsKept() {
        Update brief = Update.of(State.COMPLETED, "Python 3.15.3");
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(LOOKUP, brief, false));
        ArcDelivery.Reply last = ArcDelivery.finalReply("Do not install this release:\nPython 3.15.3", shown);
        check(last.saved != null && last.saved.startsWith("Do not install this release:"),
                "Prose ending in a colon that doesn't name an agent is kept");
    }

    private static void partialCheckWarningIsSpokenBeforeTheSynthesis() {
        ArcOrchestrator.Job second = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up latest Java version", true);
        Update java = Update.of(State.COMPLETED, "Java 27 is the latest release.");
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(LOOKUP, DONE, true));
        shown.add(ArcDelivery.immediate(second, java, true));
        StringBuilder synthesis = new StringBuilder();
        while (synthesis.length() < 1400) synthesis.append("Both releases are relevant for your setup. ");
        String reply = ArcDelivery.afterEvidenceCheck(synthesis.toString().trim(), true, shown);
        String spoken = ArcDelivery.finalReply(reply, shown).spoken;
        int warning = spoken.indexOf(ArcDelivery.NOT_CHECKED_NOTE), body = spoken.indexOf("Both releases");
        check(warning >= 0 && warning < Math.min(ArcDelivery.SPEECH_LIMIT, body),
                "The not-confirmed note is read before the synthesis, within the speech limit");
    }

    private static void speechBudgetCountsRenderedTables() {
        StringBuilder table = new StringBuilder("Model | Parameters | Context | License\n--- | --- | --- | ---\n");
        for (int i = 0; i < 12; i++) table.append("m").append(i).append(" | 1B | 8k | Apache\n");
        ArcOrchestrator.Job research = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up small open models", true);
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(research, Update.of(State.COMPLETED, table.toString().trim()), false));
        StringBuilder conclusion = new StringBuilder();
        while (conclusion.length() < 700) conclusion.append("Pick the smallest one for your laptop. ");
        String finalText = conclusion.toString().trim();
        String spoken = ArcDelivery.finalReply(finalText, shown).spoken;
        check(spoken.length() <= ArcDelivery.SPEECH_LIMIT && spoken.endsWith(finalText),
                "After rendering, the table excerpt still leaves the conclusion within the speech limit");
    }

    private static void requestToActRightNowIsNotGated() {
        check(!ArcRoutingLearning.isCurrentResearch("Can you draft a thank-you note for me right now?"),
                "A request for Arc to act now doesn't need source evidence");
        check(ArcRoutingLearning.isTimeSensitiveLookup("Is the Fed rate rising right now?"),
                "A question about a fact right now does");
    }

    private static void caveatNamingAnAgentIsKept() {
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(LOOKUP, DONE, true));
        ArcDelivery.Reply last = ArcDelivery.finalReply("Do not rely on Boris's estimate:\n" + ANSWER, shown);
        check(last.saved != null && last.saved.startsWith("Do not rely on Boris's estimate:"),
                "A caveat that names an agent is not treated as attribution");
        ArcDelivery.Reply said = ArcDelivery.finalReply("Boris said:\n" + ANSWER, shown);
        check(said.saved == null, "An exact attribution line still goes with the repeated result");
    }

    private static void timeLookupIsLabelledUnchecked() {
        ArcOrchestrator.Job time = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up the time in Paris", true);
        check(ArcDelivery.immediate(time, Update.of(State.COMPLETED, "It's 14:05 in Paris."), false).message
                .startsWith(ArcDelivery.UNCHECKED_LABEL), "A live-time lookup is labelled unchecked on delivery");
        check(!ArcRoutingLearning.isCurrentResearch("Look up the time in Paris"),
                "Labelling a lookup doesn't widen the answer gate");
    }

    private static void fencedTableIsRenderedOnceForSpeech() {
        StringBuilder rows = new StringBuilder("```\nModel | Parameters | Context | License\n--- | --- | --- | ---\n");
        for (int i = 0; i < 12; i++) rows.append("m").append(i).append(" | 1B | 8k | Apache\n");
        rows.append("```");
        ArcOrchestrator.Job research = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up small open models", true);
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(research, Update.of(State.COMPLETED, rows.toString()), false));
        StringBuilder conclusion = new StringBuilder();
        while (conclusion.length() < 900) conclusion.append("Pick the smallest one for your laptop. ");
        String finalText = conclusion.toString().trim();
        String spoken = ArcDelivery.finalReply(finalText, shown).spoken;
        check(spoken.length() <= ArcDelivery.SPEECH_LIMIT && spoken.endsWith(finalText),
                "Speech is final as returned, so TTS never re-renders it past the limit");
    }

    private static void evidenceAppliesToEveryUncheckedLookup() {
        ArcOrchestrator.Job time = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up the time in Paris", true);
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(time, Update.of(State.COMPLETED, "It's 14:05."), false));
        check(ArcDelivery.hasUnchecked(shown), "A time lookup's answer is unchecked, so the service applies the evidence result");
        check(!ArcDelivery.hasUnchecked(list(ArcDelivery.immediate(
                new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up the population of Oslo", true), DONE, false))),
                "A plain lookup isn't");
    }

    private static void adviceRightNowIsNotGated() {
        check(!ArcRoutingLearning.isCurrentResearch("What should I write in a birthday card right now?"),
                "Advice or drafting phrased as a question isn't a current-fact request");
        check(ArcRoutingLearning.isTimeSensitiveLookup("What is the Fed interest rate right now?"), "A fact question still is");
    }

    private static void clippingKeepsEvidencePreamble() {
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(LOOKUP, DONE, true));
        ArcOrchestrator.Job second = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up latest Java version", true);
        Update java = Update.of(State.COMPLETED, "Java 27 is the latest release.");
        shown.add(ArcDelivery.immediate(second, java, true));
        StringBuilder synthesis = new StringBuilder();
        while (synthesis.length() < 2000) synthesis.append("Ungraded claim about both releases. ");
        String reply = ArcDelivery.afterEvidenceCheck(synthesis.toString().trim(), true, shown);
        String clipped = ArcDelivery.clipKeepingLabel(reply, 1200, "…");
        check(clipped.length() <= 1200 && clipped.startsWith(ArcDelivery.NOT_CHECKED_NOTE),
                "Recall clipping keeps the evidence note that qualifies the synthesis");
        String warned = ArcDelivery.UNVERIFIED_NOTE + "\n\n" + synthesis;
        check(ArcDelivery.clipKeepingLabel(warned, 1200, "…").startsWith(ArcDelivery.UNVERIFIED_NOTE), "And the unverified warning");
    }

    private static void unverifiedWarningKeepsUnrelatedAdvice() {
        ArcOrchestrator.Job time = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up the time in Paris", true);
        ArcOrchestrator.Job health = new ArcOrchestrator.Job(Capability.LAPTOP_HEALTH, "");
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(health, Update.of(State.COMPLETED, "CPU at 92 °C"), false));
        shown.add(ArcDelivery.immediate(time, Update.of(State.COMPLETED, "It's 14:05 in Paris."), false));
        String advice = "Raise the back of the laptop and clean the vents.";
        ArcDelivery.Reply last = ArcDelivery.finalReply(ArcDelivery.afterEvidenceCheck(advice, false, shown), shown);
        check(last.saved.startsWith(ArcDelivery.UNVERIFIED_NOTE) && last.saved.endsWith(advice),
                "The Boris warning doesn't discard unrelated advice");
        int hermes = last.spoken.indexOf("92"), warning = last.spoken.indexOf(ArcDelivery.UNVERIFIED_NOTE),
                claim = last.spoken.indexOf("14:05"), tip = last.spoken.indexOf("Raise the back");
        check(warning == 0 && warning < hermes && hermes < claim && claim < tip,
                "Speech: warning, the results as they appeared, then the advice");
    }

    private static void incidentalTimeWordingIsIgnored() {
        check(!ArcRoutingLearning.isCurrentResearch("As of Monday I have Python installed. How do I create a virtual environment?"),
                "An incidental as-of date doesn't trigger the evidence gate");
        check(ArcRoutingLearning.isTimeSensitiveLookup("What was the Fed rate as of this morning?"), "A present-time as-of still does");
        check(!ArcRoutingLearning.isTimeSensitiveLookup("Look up where Shakespeare did live"),
                "\"live\" as a verb doesn't make a lookup time-sensitive");
    }

    private static void gateIsUnchangedForOrdinaryAdvice() {
        check(!ArcRoutingLearning.isCurrentResearch("What is a good way to relax right now?"),
                "Advice phrased with right now is not gated");
    }

    private static void explicitAsOfDateLabelsLookup() {
        ArcOrchestrator.Job fed = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up the Fed rate as of December 11, 2026", true);
        check(ArcDelivery.immediate(fed, DONE, false).message.startsWith(ArcDelivery.UNCHECKED_LABEL),
                "A lookup with an explicit as-of date is labelled unchecked");
    }

    private static void partialCheckNoteIsSpokenBeforeBorisResults() {
        ArcOrchestrator.Job time = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up the time in Paris", true);
        ArcOrchestrator.Job oslo = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up the population of Oslo", true);
        Update clock = Update.of(State.COMPLETED, "It's 14:05 in Paris.");
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(time, clock, false));
        shown.add(ArcDelivery.immediate(oslo, Update.of(State.COMPLETED, "Oslo has 700,000 residents."), false));
        String spoken = ArcDelivery.finalReply(ArcDelivery.afterEvidenceCheck("Done.", true, shown), shown).spoken;
        int note = spoken.indexOf(ArcDelivery.NOT_CHECKED_NOTE), figure = spoken.indexOf("700,000");
        check(note >= 0 && note < figure, "The not-confirmed note is read before the unchecked figure");
    }

    private static void emphasisOnlyRepeatIsNotSavedTwice() {
        ArcOrchestrator.Job oslo = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up the population of Oslo", true);
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(oslo, Update.of(State.COMPLETED, "Oslo has 700,000 residents."), false));
        // Emphasis isn't normalised: an occasional duplicate bubble is cheaper than dropping a real correction.
        check(ArcDelivery.finalReply("Oslo has **700,000** residents.", shown).saved != null,
                "An emphasis-only change is kept rather than risk discarding a correction");
        check("Use `__init__`.".equals(ArcDelivery.finalReply("Use `__init__`.", list(ArcDelivery.immediate(oslo,
                Update.of(State.COMPLETED, "Use `init`."), false))).saved), "A literal identifier correction is kept");
        ArcDelivery.Reply cited = ArcDelivery.finalReply("Oslo has **700,000** residents ([SSB](https://ssb.no)).", shown);
        check(cited.saved != null && cited.saved.contains("SSB"), "A repeat with a new citation is kept");
    }

    private static void spareSpeechBudgetKeepsResultsWhole() {
        StringBuilder long_ = new StringBuilder();
        while (long_.length() < 900) long_.append("Detailed public answer. ");
        ArcOrchestrator.Job research = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up the best 1B model", true);
        ArcOrchestrator.Job specs = new ArcOrchestrator.Job(Capability.LAPTOP_SPECS, "");
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(research, Update.of(State.COMPLETED, long_.toString().trim()), false));
        shown.add(ArcDelivery.immediate(specs, Update.of(State.COMPLETED, "16 GiB RAM"), false));
        String spoken = ArcDelivery.finalReply("It fits.", shown).spoken;
        check(spoken.length() <= ArcDelivery.SPEECH_LIMIT && spoken.contains(long_.toString().trim()) && spoken.endsWith("It fits."),
                "When everything fits, no result is shortened");
    }

    private static void promptIntentLabelsShortenedQuery() {
        ArcOrchestrator.Job gold = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up price of gold", true);
        boolean turn = ArcRoutingLearning.isTimeSensitiveLookup("What is the price of gold right now?");
        check(turn && ArcDelivery.immediate(gold, Update.of(State.COMPLETED, "$2,710 per ounce."), turn).message
                .startsWith(ArcDelivery.UNCHECKED_LABEL), "The prompt's own wording labels a shortened query's answer");
        check(!ArcRoutingLearning.isCurrentResearch("What is the price of gold right now?"), "Without widening the answer gate");
    }

    private static void codeCorrectionIsNotADuplicate() {
        ArcOrchestrator.Job calc = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up 2 to the 8th in Python", true);
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(calc, Update.of(State.COMPLETED, "Use `28`."), false));
        ArcDelivery.Reply last = ArcDelivery.finalReply("Use `2**8`.", shown);
        check("Use `2**8`.".equals(last.saved), "Emphasis marks inside inline code are literal, so a correction is kept");
    }

    private static void shortenedSpokenResultSaysSo() {
        StringBuilder long_ = new StringBuilder();
        while (long_.length() < 1500) long_.append("Detailed public answer. ");
        ArcOrchestrator.Job research = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up the best 1B model", true);
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(research, Update.of(State.COMPLETED, long_.toString().trim()), false));
        String spoken = ArcDelivery.finalReply("Pick the smallest.", shown).spoken;
        check(spoken.length() <= ArcDelivery.SPEECH_LIMIT && spoken.contains("… The rest is in our chat.")
                && spoken.endsWith("Pick the smallest."), "A result shortened for speech tells the listener more is in Arc");
    }

    private static void codeExampleKeepsRepeatedCommand() {
        ArcOrchestrator.Job venv = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up how to make a Python venv", true);
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(venv, Update.of(State.COMPLETED, "python -m venv .venv"), false));
        String example = "```sh\npython -m venv .venv\n\nsource .venv/bin/activate\n```";
        check(example.equals(ArcDelivery.finalReply(example, shown).saved), "A code example is never cut, even around a repeated line");
    }

    private static void correctedLinkIsNotADuplicate() {
        ArcOrchestrator.Job docs = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up the guide", true);
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(docs,
                Update.of(State.COMPLETED, "[Docs](https://example.com/newguide)"), false));
        String fixed = "[Docs](https://example.com/new__guide)";
        check(fixed.equals(ArcDelivery.finalReply(fixed, shown).saved), "A corrected link destination is kept");
    }

    private static void omittedResultGetsAPointer() {
        ArcOrchestrator.Job specs = new ArcOrchestrator.Job(Capability.LAPTOP_SPECS, "");
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(specs, Update.of(State.COMPLETED, "32 GiB RAM, RTX 4070 with 8 GiB VRAM"), false));
        StringBuilder answer = new StringBuilder();
        while (answer.length() < 1150) answer.append('a');
        String spoken = ArcDelivery.finalReply(answer.toString(), shown).spoken;
        check(spoken.endsWith("There's more in our chat.") && !spoken.contains("RTX"),
                "A result left out of speech is pointed to");
    }

    private static void fallbackClosesTheUncheckedLabel() {
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(LOOKUP, DONE, true));
        String reply = ArcDelivery.afterEvidenceCheck("Arc couldn't finish planning.", true, shown);
        check(reply.startsWith(ArcDelivery.NOT_CHECKED_NOTE), "When planning fails, the reply says no check will run");
    }

    private static void freshLookupKeepsChannelEligibility() {
        ArcOrchestrator.Job oslo = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up population of Oslo", true,
                ArcRoutingLearning.isTimeSensitiveLookup("What is the population of Oslo today?"));
        check(oslo.fresh && SlackTaskSession.publicTask(oslo),
                "The freshness flag doesn't change the request, so a limited-channel city lookup is still allowed");
    }

    private static void innerBackticksDoNotCloseTildeFence() {
        ArcOrchestrator.Job venv = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up how to make a Python venv", true);
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(venv, Update.of(State.COMPLETED, "python -m venv .venv"), false));
        String example = "~~~markdown\n```sh\n\npython -m venv .venv\n\n```\n~~~";
        check(example.equals(ArcDelivery.finalReply(example, shown).saved), "Text inside an outer tilde fence is never cut");
    }

    private static void linkWithParenthesesIsProtected() {
        ArcOrchestrator.Job docs = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up the guide", true);
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(docs,
                Update.of(State.COMPLETED, "[Guide](https://example.com/Guide_(v2)/setup)"), false));
        String fixed = "[Guide](https://example.com/Guide_(v2)/__setup)";
        check(fixed.equals(ArcDelivery.finalReply(fixed, shown).saved), "A corrected link with parentheses is kept");
    }

    private static void quotedClaimBeingCorrectedIsKept() {
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(LOOKUP, DONE, false));
        String reply = "The following claim is false:\n\n" + ANSWER + "\n\nThe latest release is actually Python 3.15.4.";
        check(reply.equals(ArcDelivery.finalReply(reply, shown).saved), "A repeat that a colon paragraph introduces is kept");
    }

    private static void sensitiveResultIsDetectedAnywhere() {
        StringBuilder long_ = new StringBuilder();
        while (long_.length() < 5000) long_.append("Public text. ");
        check(ArcRoutingLearning.sensitiveText(long_ + "key sk-or-v1-abcdefghijklmnopqrstuvwxyz"),
                "A credential past the planner's 4,096-character view still keeps the result on the device");
        check(!ArcRoutingLearning.sensitiveText(ANSWER), "A public answer joins history for follow-ups");
    }

    private static void otherAgentsLabelIsNotARepeat() {
        ArcOrchestrator.Job oslo = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up whether Oslo is a capital", true);
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(oslo, Update.of(State.COMPLETED, "No."), false));
        check("Hermes replied: No.".equals(ArcDelivery.finalReply("Hermes replied: No.", shown).saved),
                "A Hermes outcome isn't removed as a repeat of Boris's identical text");
        check(ArcDelivery.finalReply("Boris replied: No.", shown).saved == null, "Boris's own label still is");
    }

    private static void gradeCoversOnlyTheResultItScored() {
        ArcOrchestrator.Job oslo = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up the population of Oslo", true);
        Update background = Update.of(State.COMPLETED, "Oslo has 700,000 residents.");
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(oslo, background, false));
        shown.add(ArcDelivery.immediate(LOOKUP, DONE, false));
        List<ArcHarness.Result> graded = new ArrayList<>();
        graded.add(new ArcHarness.Result(new ArcHarness.Call("1", "boris_lookup", "population of Oslo"), ArcHarness.Tool.BORIS_LOOKUP, background));
        check(!ArcDelivery.scoresUnchecked(shown, graded, false), "A grade for the background lookup doesn't cover the unchecked one");
        graded.set(0, new ArcHarness.Result(new ArcHarness.Call("1", "boris_lookup", "latest python"), ArcHarness.Tool.BORIS_LOOKUP, DONE));
        check(ArcDelivery.scoresUnchecked(shown, graded, false), "A grade for the unchecked lookup does");
    }

    private static void multilineLeadInMustNameTheAgent() {
        ArcOrchestrator.Job calc = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up whether Calculator is open", true);
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(calc, Update.of(State.COMPLETED, "Calculator is not open."), false));
        String hermes = "Hermes replied:\nCalculator is not open.";
        check(hermes.equals(ArcDelivery.finalReply(hermes, shown).saved), "A Hermes lead-in doesn't go with Boris's repeat");
        check(ArcDelivery.finalReply("Boris replied:\nCalculator is not open.", shown).saved == null, "Boris's does");
    }

    // The service passes an empty synthesis when a gated turn's check fails: only the note is added.
    private static void withheldSynthesisKeepsOnlyTheNote() {
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(LOOKUP, DONE, true));
        ArcDelivery.Reply last = ArcDelivery.finalReply(ArcDelivery.afterEvidenceCheck("", false, shown), shown);
        check(ArcDelivery.UNVERIFIED_NOTE.equals(last.saved) && last.spoken.contains(ANSWER),
                "The guessed synthesis is withheld; the shown Boris result and the warning remain");
        check(ArcDelivery.UNSUPPORTED_CURRENT.equals(ArcDelivery.afterEvidenceCheck("", false, new ArrayList<>())),
                "Without a shown result, the original gate message is used");
    }

    private static void quotedRepeatInTheMiddleIsKept() {
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(LOOKUP, DONE, false));
        String reply = "Boris got this wrong. Here is what he said.\n\n" + ANSWER + "\n\nThe latest is actually 3.15.4.";
        check(reply.equals(ArcDelivery.finalReply(reply, shown).saved), "A quoted repeat inside prose is kept");
        check("Want more?".equals(ArcDelivery.finalReply(ANSWER + "\n\nWant more?", shown).saved),
                "A repeat opening the reply is still removed");
        check("Done.".equals(ArcDelivery.finalReply("Done.\n\nboris_lookup: " + ANSWER, shown).saved),
                "The fallback's labelled raw output is still removed");
    }

    private static void tomorrowIsTimeSensitive() {
        ArcOrchestrator.Job sunset = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up the sunset in Paris tomorrow", true);
        check(ArcDelivery.immediate(sunset, DONE, false).message.startsWith(ArcDelivery.UNCHECKED_LABEL),
                "A lookup about tomorrow is labelled unchecked");
        check(!ArcRoutingLearning.isCurrentResearch("Look up the sunset in Paris tomorrow"), "without widening the gate");
    }

    private static void emailTopicIsNotSensitive() {
        check(!ArcRoutingLearning.sensitiveText("Tuition is $500. You can email the admissions office."),
                "Mentioning email isn't sensitive text");
        check(ArcRoutingLearning.sensitiveText("Write to admissions@example.edu."), "An actual address is");
    }

    private static void failingGradeCountsDespiteAnUngradedLookup() {
        ArcOrchestrator.Job javaJob = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up latest Java version", true);
        Update javaDone = Update.of(State.COMPLETED, "Java 27.");
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(LOOKUP, DONE, false));
        shown.add(ArcDelivery.immediate(javaJob, javaDone, false));
        List<ArcHarness.Result> graded = new ArrayList<>();
        graded.add(new ArcHarness.Result(new ArcHarness.Call("1", "boris_lookup", "latest python"), ArcHarness.Tool.BORIS_LOOKUP, DONE));
        check(ArcDelivery.scoresUnchecked(shown, graded, false),
                "A grade for one of two unchecked lookups still counts, so a failure isn't lost");
    }

    private static void standaloneNowIsTimeSensitive() {
        check(ArcRoutingLearning.isTimeSensitiveLookup("Look up the gold price now"), "Standalone 'now' labels a lookup");
        check(!ArcRoutingLearning.isCurrentResearch("Look up the gold price now"), "without widening the gate");
    }

    private static void repeatAfterArcsNoteIsRemoved() {
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(LOOKUP, DONE, false));
        String reply = ArcDelivery.afterEvidenceCheck(ANSWER + "\n\nWant more?", true, shown);
        check((ArcDelivery.NOT_CHECKED_NOTE + "\n\nWant more?").equals(ArcDelivery.finalReply(reply, shown).saved),
                "The paragraph after Arc's note opens the planner reply, so a verbatim repeat there is removed");
    }

    private static void standaloneAttributionGoesWithItsRepeat() {
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(LOOKUP, DONE, false));
        check("Want more?".equals(ArcDelivery.finalReply("Boris said:\n\n" + ANSWER + "\n\nWant more?", shown).saved),
                "An attribution paragraph is removed with the repeat it introduces");
    }

    private static void noteLetsUncheckedHeadsYieldToTheAnswer() {
        StringBuilder answer = new StringBuilder();
        while (answer.length() < ArcDelivery.SPEECH_LIMIT - ArcDelivery.NOT_CHECKED_NOTE.length() - 120) answer.append("Final answer words. ");
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(LOOKUP, DONE, false));
        ArcOrchestrator.Job java = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up latest Java version", true);
        shown.add(ArcDelivery.immediate(java, Update.of(State.COMPLETED, "Java 27 is the latest release, see the notes."), false));
        String spoken = ArcDelivery.finalReply(ArcDelivery.afterEvidenceCheck(answer.toString().trim(), true, shown), shown).spoken;
        check(spoken.length() <= ArcDelivery.SPEECH_LIMIT && spoken.contains(answer.toString().trim()),
                "With the note already warning, unchecked heads that don't fit give way to the final answer");
    }

    private static void attributedRepeatBeforeANewlineFollowUp() {
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(LOOKUP, DONE, false));
        check("Want more?".equals(ArcDelivery.finalReply("Boris replied: " + ANSWER + "\nWant more?", shown).saved),
                "An attributed repeat is removed even with its follow-up on the next line");
    }

    private static void incidentalWordingDoesNotWithholdSynthesis() {
        ArcOrchestrator.Job venv = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up how to create a virtual environment", true);
        check(!ArcDelivery.timeSensitiveLookupShown(list(ArcDelivery.immediate(venv, DONE, true))),
                "A lookup labelled only by the prompt's incidental wording doesn't withhold the synthesis");
        check(ArcDelivery.timeSensitiveLookupShown(list(ArcDelivery.immediate(LOOKUP, DONE, false))), "A time-sensitive lookup does");
    }

    private static void continuedBlockIsNotDeduplicated() {
        ArcOrchestrator.Job venv = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up how to activate a venv", true);
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(venv, Update.of(State.COMPLETED, "- Activate it."), false));
        String reply = "Boris replied: - Activate it.\n  On Windows, run Scripts\\activate instead.";
        check(reply.equals(ArcDelivery.finalReply(reply, shown).saved), "A caveat continuing the repeated block keeps it attached");
    }

    private static void repeatsAreRemovedInAnyOrder() {
        ArcOrchestrator.Job specs = new ArcOrchestrator.Job(Capability.LAPTOP_SPECS, "");
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(specs, Update.of(State.COMPLETED, "16 GiB RAM"), false));
        shown.add(ArcDelivery.immediate(LOOKUP, DONE, false));
        check("Want more?".equals(ArcDelivery.finalReply(ANSWER + "\n\n16 GiB RAM\n\nWant more?", shown).saved),
                "Removing Boris's opening repeat exposes the Hermes repeat, which is then removed too");
    }

    private static void presentFactsInThePromptWithholdOnFailure() {
        check(ArcRoutingLearning.asksForPresentFacts("What is the gold price right now?"),
                "A present-facts prompt withholds a failed synthesis even if the lookup was shortened");
        check(!ArcRoutingLearning.asksForPresentFacts("I installed Python yesterday. How do I create a venv?"),
                "Incidental past wording doesn't");
    }

    private static void technicalTimeWordingIsNotClockTime() {
        check(!ArcRoutingLearning.asksForPresentFacts("How do I measure elapsed time in Python?")
                        && !ArcRoutingLearning.isTimeSensitiveLookup("measure elapsed time in Python"),
                "A technical use of 'time in' is neither labelled nor withheld");
        check(ArcRoutingLearning.asksForPresentFacts("What time is it in Tokyo?")
                        && ArcRoutingLearning.isTimeSensitiveLookup("Look up the time in Paris"), "Clock-time questions still are");
    }

    private static void eachBorisResultNamesItsLookup() {
        ArcOrchestrator.Job paris = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up weather in Paris today", true);
        ArcOrchestrator.Job london = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up weather in London today", true);
        Update sunny = Update.of(State.COMPLETED, "Sunny, 12 °C.");
        check(ArcDelivery.immediate(paris, sunny, false).message.contains("(weather in Paris today)")
                        && ArcDelivery.immediate(london, sunny, false).message.contains("(weather in London today)"),
                "Two forecasts that don't name their city still say which lookup they answer");
        StringBuilder long_ = new StringBuilder(ArcDelivery.immediate(paris, sunny, false).message);
        while (long_.length() < 400) long_.append(" more");
        check(ArcDelivery.clipKeepingLabel(long_.toString(), 120, "…").startsWith(ArcDelivery.UNCHECKED_HEAD + " (weather in Paris today) …"),
                "Clipping keeps the lookup with the head");
    }

    private static void clockFormsMatchSlack() {
        check(ArcRoutingLearning.isTimeSensitiveLookup("Look up time in Paris")
                        && ArcRoutingLearning.asksForPresentFacts("time in Paris?"),
                "The article-free form Slack accepts is a clock query");
        check(ArcRoutingLearning.asksForPresentFacts("What is the gold price now?")
                        && !ArcRoutingLearning.asksForPresentFacts("Now look up who wrote Hamlet"),
                "'now' qualifying a fact counts; a leading 'Now' only says when to act");
    }

    // The service grades time-sensitive lookups first, so a background answer is graded only when no marked one finished.
    private static void unrelatedGradeDecidesNothing() {
        ArcOrchestrator.Job hamlet = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up who wrote Hamlet", true);
        Update shakespeare = Update.of(State.COMPLETED, "Shakespeare.");
        List<ArcHarness.Result> graded = new ArrayList<>();
        graded.add(new ArcHarness.Result(new ArcHarness.Call("1", "boris_lookup", "who wrote Hamlet"), ArcHarness.Tool.BORIS_LOOKUP, shakespeare));
        check(!ArcDelivery.scoresUnchecked(list(ArcDelivery.immediate(hamlet, shakespeare, false)), graded, false),
                "Outside a time-sensitive turn, an unmarked lookup's grade decides nothing");
        ArcOrchestrator.Job gold = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up price of gold", true);
        ArcOrchestrator.Job paris = new ArcOrchestrator.Job(Capability.CLOUD_LOOKUP, "Look up time in Paris", true);
        Update price = Update.of(State.COMPLETED, "$2,000.");
        List<ArcDelivery.Shown> shortened = list(ArcDelivery.immediate(gold, price, true));
        shortened.add(ArcDelivery.immediate(paris, Update.of(State.COMPLETED, "14:05."), true));
        List<ArcHarness.Result> goldGrade = new ArrayList<>();
        goldGrade.add(new ArcHarness.Result(new ArcHarness.Call("1", "boris_lookup", "price of gold"), ArcHarness.Tool.BORIS_LOOKUP, price));
        check(ArcDelivery.scoresUnchecked(shortened, goldGrade, true),
                "A shortened live lookup keeps the turn's freshness even beside a marked one");
    }

    private static void leadingTimingIsNotAFact() {
        check(!ArcRoutingLearning.asksForPresentFacts("Right now, look up who wrote Hamlet")
                        && !ArcRoutingLearning.isTimeSensitiveLookup("Right now, look up who wrote Hamlet"),
                "A leading 'Right now,' only says when to act");
        check(ArcRoutingLearning.isTimeSensitiveLookup("What is the gold price at the moment?"),
                "'At the moment' labels a lookup as well as withholding on failure");
    }

    private static void clockQuestionsOnly() {
        check(!ArcRoutingLearning.isTimeSensitiveLookup("What time complexity does binary search have?")
                        && !ArcRoutingLearning.asksForPresentFacts("What time complexity does binary search have?"),
                "'What time complexity' isn't a clock question");
        check(ArcRoutingLearning.isTimeSensitiveLookup("what time is sunset in Paris"), "'What time is sunset' is");
        check(ArcRoutingLearning.isTimeSensitiveLookup("Look up the sunset in Paris tomorrow")
                        && !ArcRoutingLearning.asksForPresentFacts("I'm setting up a Python project tomorrow; look up how to create a venv"),
                "'tomorrow' marks a lookup, but in the prompt it may only describe the user's plans");
    }

    private static void leadInLineGoesWithItsRepeat() {
        List<ArcDelivery.Shown> shown = list(ArcDelivery.immediate(LOOKUP, DONE, false));
        check("I found the answer.\n\nWant more?".equals(
                        ArcDelivery.finalReply("I found the answer.\nBoris said:\n\n" + ANSWER + "\n\nWant more?", shown).saved),
                "A lead-in line under other prose is removed with its repeat");
    }

    private static void asOfInTheQuestionWithholds() {
        check(ArcRoutingLearning.asksForPresentFacts("What was the gold price as of December 1?"),
                "An as-of date in the question withholds a failed summary");
        check(!ArcRoutingLearning.asksForPresentFacts("As of Monday I have Python installed. How do I create a venv?"),
                "An opening as-of that sets the scene doesn't");
    }

    private static List<ArcDelivery.Shown> list(ArcDelivery.Shown shown) {
        List<ArcDelivery.Shown> list = new ArrayList<>();
        list.add(shown);
        return list;
    }

    private static void check(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }
}
