---
version: alpha
name: Arc Android
description: A dark, single-thread conversation with a coral accent and an expressive Arc avatar.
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

Arc is one conversation. The avatar and name sit in the center of the header; the left menu opens Settings. No call button, bottom tabs, or agent picker. The chat is made of native Android Views.

## Colors

Use black for the canvas and charcoal for Arc replies and controls. Outgoing bubbles use a deeper coral gradient so white message text and links stay readable. The bright coral Send action keeps its dark icon. The avatar is an original Arc illustration, not the reference app's mascot.

## Typography

Use system Roboto. Implement type sizes in `sp`. Keep message text selectable, links actionable, and the speaker available to accessibility services without duplicating names above every bubble.

## Layout

Anchor the composer above the system bars and keyboard. Chat follows new messages when the reader is at the bottom; it does not interrupt reading older messages. Keep 48dp targets, 16dp page insets, and a centered, width-capped pane on tablets. Settings replace the chat body and retain native Back behavior.

## Components

- The single composer action shows the microphone when empty and Send when there is a draft. Wake-word control lives under Settings → Voice.
- Task status and Cancel appear only when needed. Use specific copy for listening, progress, errors, and results.
- Press states use ripple and an 85–150ms scale response. Use short eased entrances for new bubbles, status, and Settings. Synchronize the composer with the IME where the platform supports it; honor Android's animation scale.

## Do's and Don'ts

- Preserve chat history, permissions, task routing, and encrypted connection settings.
- Don't animate restored history, add fake buttons, or animate the layout every frame.
