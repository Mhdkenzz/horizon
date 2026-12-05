---
version: alpha
name: Arc Android
description: Material 3 chat for quick, focused conversations on Android.
colors:
  primary: "#3F5F90"
  on-primary: "#FFFFFF"
  primary-container: "#D9E2FF"
  on-primary-container: "#1B3A66"
  secondary-container: "#DCE2F4"
  on-secondary-container: "#252B3A"
  surface: "#F9F9FF"
  surface-container: "#EFF0F7"
  on-surface: "#191C22"
  on-surface-variant: "#44474F"
  error: "#B3261E"
  dark-primary: "#B0C8F9"
  dark-on-primary: "#1F3555"
  dark-primary-container: "#354A6B"
  dark-on-primary-container: "#D9E2FF"
  dark-secondary-container: "#3D4355"
  dark-on-secondary-container: "#E1E2F2"
  dark-surface: "#111318"
  dark-surface-container: "#1E222A"
  dark-on-surface: "#E2E2E9"
  dark-on-surface-variant: "#C4C6D0"
  dark-error: "#FFB4AB"
typography:
  title-large:
    fontFamily: Roboto
    fontSize: 24px
    fontWeight: 700
    lineHeight: 32px
  title-medium:
    fontFamily: Roboto
    fontSize: 22px
    fontWeight: 700
    lineHeight: 28px
  body-large:
    fontFamily: Roboto
    fontSize: 16px
    fontWeight: 400
    lineHeight: 24px
  label-medium:
    fontFamily: Roboto
    fontSize: 12px
    fontWeight: 500
    lineHeight: 16px
rounded:
  sm: 8px
  md: 12px
  lg: 20px
  pill: 24px
spacing:
  xs: 4px
  sm: 8px
  md: 16px
  lg: 24px
  xl: 32px
components:
  button-primary:
    backgroundColor: "{colors.primary}"
    textColor: "{colors.on-primary}"
    rounded: "{rounded.pill}"
    height: 48px
  button-primary-dark:
    backgroundColor: "{colors.dark-primary}"
    textColor: "{colors.dark-on-primary}"
    rounded: "{rounded.pill}"
    height: 48px
  route-selected:
    backgroundColor: "{colors.primary-container}"
    textColor: "{colors.on-primary-container}"
    rounded: "{rounded.pill}"
    height: 48px
  route-selected-dark:
    backgroundColor: "{colors.dark-primary-container}"
    textColor: "{colors.dark-on-primary-container}"
    rounded: "{rounded.pill}"
    height: 48px
  route-unselected:
    backgroundColor: "{colors.surface-container}"
    textColor: "{colors.on-surface-variant}"
    rounded: "{rounded.pill}"
    height: 48px
  route-unselected-dark:
    backgroundColor: "{colors.dark-surface-container}"
    textColor: "{colors.dark-on-surface-variant}"
    rounded: "{rounded.pill}"
    height: 48px
  message-user:
    backgroundColor: "{colors.primary-container}"
    textColor: "{colors.on-primary-container}"
    rounded: "{rounded.lg}"
    padding: 14px
  message-user-dark:
    backgroundColor: "{colors.dark-primary-container}"
    textColor: "{colors.dark-on-primary-container}"
    rounded: "{rounded.lg}"
    padding: 14px
  message-assistant:
    backgroundColor: "{colors.secondary-container}"
    textColor: "{colors.on-secondary-container}"
    rounded: "{rounded.lg}"
    padding: 14px
  message-assistant-dark:
    backgroundColor: "{colors.dark-secondary-container}"
    textColor: "{colors.dark-on-secondary-container}"
    rounded: "{rounded.lg}"
    padding: 14px
  composer-field:
    backgroundColor: "{colors.surface-container}"
    textColor: "{colors.on-surface}"
    rounded: "{rounded.pill}"
    height: 52px
  composer-field-dark:
    backgroundColor: "{colors.dark-surface-container}"
    textColor: "{colors.dark-on-surface}"
    rounded: "{rounded.pill}"
    height: 52px
  status-error:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.error}"
  status-error-dark:
    backgroundColor: "{colors.dark-surface}"
    textColor: "{colors.dark-error}"
---

## Overview

Arc is a task-first voice and chat client. Material 3 supplies the familiar
navigation, touch behavior, type scale, tonal surfaces, and state language.
Android 12+ wallpaper colors personalize the palette; the values above are
fallbacks for platforms without system dynamic color.

The app is implemented with native Android Views in Java. Compose is not part
of the project, so this system follows Material 3 conventions without adding a
second UI framework or changing conversation behavior.

## Colors

Color names are Material roles, not decoration. Use primary for send and active
progress; primary-container for selected routes and user messages;
secondary-container for assistant messages and secondary actions. Surface and
surface-container distinguish the page, composer, and settings fields. Reserve
error for recoverable failures. Light and dark roles are separate and must not
be inverted mechanically.

On Android 12+, resolve roles from the platform dynamic accent and neutral
palettes. On older versions, use the fallback values in the token block.

## Typography

Use the Android system Roboto family and Material title, body, and label roles.
The token dimensions are CSS-pixel equivalents; native controls use `sp` so
text follows the user's accessibility font scale. Do not transform button text
to all caps. Keep message text selectable and links actionable.

## Layout

Chat is the primary screen. Keep destinations horizontally scrollable and the
composer anchored above system navigation and the IME. Settings replace chat
content rather than compressing it into a short inline panel. On wide screens,
center the work column and cap its width; allow conversation bubbles to grow
wider on tablets than phones.

Use a 4px spacing base (4dp in Android), 16dp page gutters, and at least 8dp
between adjacent controls. Interactive targets are at least 48dp. Apply
status-bar, navigation-bar, cutout, and IME insets before laying out content.

## Shapes

Use 24dp pills for route choices and the primary composer action, 20dp message
bubbles and buttons, and 12dp filled settings fields. Avoid arbitrary shadows;
tonal surfaces provide hierarchy.

## Components

- Route choices behave as horizontally scrollable Material filter chips.
- The bottom composer keeps wake, voice input, and send separate, accessible,
  and thumb-reachable. Send is the only filled primary action.
- User and assistant messages use distinct tonal containers, readable role
  labels, selectable text, and smooth scrolling.
- Settings are a secondary screen with an in-context Back action and system
  Back support. Secret entry remains masked and is excluded from view state.
- Listening, loading, and error feedback use concise status copy and role colors.

## Do's and Don'ts

- Do support dynamic color, dark theme, system font scaling, edge-to-edge insets,
  and compact-to-expanded width changes.
- Do keep routing, local conversation storage, speech, wake-word controls, and
  encrypted credential flows connected to their existing handlers.
- Don't add Compose or Material dependencies without a deliberate migration
  decision; this app currently uses Java Views.
- Don't use emoji or Unicode glyphs as icons; use the authored vector assets.
- Don't hide primary actions behind settings or let the IME cover the composer.
