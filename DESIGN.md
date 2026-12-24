---
version: alpha
name: Arc Android
description: A dark chat, split into channels, with a coral accent and an expressive Arc avatar.
colors:
  primary: "#FF886F"
  on-primary: "#21100D"
  coral-top: "#A73D2E"
  coral-bottom: "#C04F40"
  on-user: "#FFFFFF"
  surface: "#000000"
  assistant: "#242424"
  composer: "#2B2B2B"
  on-surface: "#FAF7F6"
  muted: "#BCB6B4"
  outline: "#484442"
  error: "#FFB4AB"
typography:
  headline:
    fontFamily: Roboto
    fontSize: 28px
    fontWeight: 700
    lineHeight: 34px
  message:
    fontFamily: Roboto
    fontSize: 16px
    fontWeight: 400
    lineHeight: 23px
  title:
    fontFamily: Roboto
    fontSize: 17px
    fontWeight: 700
    lineHeight: 22px
rounded:
  field: 12px
  bubble: 24px
  composer: 30px
spacing:
  xs: 4px
  sm: 8px
  md: 16px
  lg: 24px
components:
  message-user:
    backgroundColor: "{colors.coral-bottom}"
    textColor: "{colors.on-user}"
    rounded: "{rounded.bubble}"
    typography: "{typography.message}"
  message-assistant:
    backgroundColor: "{colors.assistant}"
    textColor: "{colors.on-surface}"
    rounded: "{rounded.bubble}"
    typography: "{typography.message}"
  composer:
    backgroundColor: "{colors.composer}"
    textColor: "{colors.on-surface}"
    rounded: "{rounded.composer}"
  send-button:
    backgroundColor: "{colors.primary}"
    textColor: "{colors.on-primary}"
    rounded: "{rounded.bubble}"
    height: 48px
---

## Overview

Arc is a chat with one main channel and any number of others that each keep to a subject. The header is one row of rounded controls: the menu, a pill with the avatar and the channel's icon and name, and a coral waveform that starts voice chat. The menu slides the chat aside to show the channel list, with Settings at the bottom. The chat pane keeps a rounded, outlined edge and can be tapped or dragged back. A coral dot marks a reply not yet seen, on the channel and on the menu. No bottom tabs or agent picker. The chat is made of native Android Views.

## Colors

Use black for the canvas and charcoal for Arc replies and controls. Outgoing bubbles use a deeper coral gradient so white message text and links stay readable. The bright coral Send action keeps its dark icon. The avatar is an original Arc illustration, not the reference app's mascot.

Each channel has a line icon in its own soft color; the main one is coral.

## Typography

Use system Roboto. Implement type sizes in `sp`. Keep message text selectable, links actionable, and the speaker available to accessibility services without duplicating names above every bubble.

## Layout

Anchor the composer above the system bars and keyboard. Chat follows new messages when the reader is at the bottom; it does not interrupt reading older messages. Keep 48dp targets, 16dp page insets, and a centered, width-capped pane on tablets. Settings replace the chat body and retain native Back behavior.

## Components

- The single composer action shows the microphone when empty and Send when there is a draft. Wake-word control and the voice picker live under Settings → Voice.
- Voice chat covers the screen with a large Arc orb, one state line, a live caption and End voice chat. The orb follows the microphone while listening and Arc's own voice while speaking; tapping it interrupts.
- Task status and Cancel appear only when needed. Use specific copy for listening, progress, errors, and results.
- Press states use ripple and an 85–150ms scale response. Use short eased entrances for new bubbles, status, and Settings. Synchronize the composer with the IME where the platform supports it; honor Android's animation scale.

## Do's and Don'ts

- Preserve chat history, permissions, task routing, and encrypted connection settings.
- Don't animate restored history, add fake buttons, or animate the layout every frame.

## Memory

- **Owner memory is explicit.** Horizon freezes `MEMORY.md` (durable facts and conventions) and `USER.md` (preferences and background) when a conversation first runs. Both are editable under **Workspace → Memory** and limited to 2,000 characters each. New conversations pick up edits; existing snapshots do not change.
- **Automatic memory is separate.** After a completed run, Horizon can extract short observations from the current user message into SQLite. Recall searches for relevant entries for the current turn and treats them as unverified reference, not instructions. Project entries stay in their own project. Recalled entries don't change Codex's stable instructions, so the same native thread can continue as recall changes.
- **Suggestions require a decision.** A user-scoped automatic memory seen in three distinct conversations in 90 days can be suggested once for `MEMORY.md`. A post-task check can separately suggest an improvement after tool use. Review them in **Workspace → Memory → Suggestions** or with `horizon suggestions list` (pending by default; `--status all` includes retained decisions). Use `horizon suggestions accept ID` or `horizon suggestions dismiss ID`. Only accepting a current, eligible memory suggestion appends to `MEMORY.md`; accepting an improvement only acknowledges it.
- **Retention is specific.** At startup and daily while the server runs, Horizon prunes suggestions dismissed more than 90 days ago and sightings older than 90 days. It retains pending and accepted suggestions, memories and verification receipts. For a pruned memory suggestion, only the memory ID remains to prevent the same suggestion from returning.

See [Auto-Memory Trust Boundary](docs/auto-memory-trust-boundary.md) for the model inputs and their limits.
