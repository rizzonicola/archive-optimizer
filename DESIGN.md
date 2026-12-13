---
name: Archive Optimizer
description: A local worksheet for shrinking photo and video archives without touching the originals.
colors:
  goldenrod-bed: "#e6b653"
  bed-highlight: "#f1cc7c"
  bed-shadow: "#dba63f"
  bible-ivory: "#fbf6e7"
  ivory-sunk: "#f3ebd6"
  carbon-ink: "#211f18"
  warm-graphite: "#4a4232"
  faded-ink: "#73664d"
  rule: "#dbc9a4"
  rule-strong: "#c2aa7d"
  bottle-green: "#1f5a43"
  bottle-green-deep: "#164331"
  green-wash: "#e6efe4"
  vermilion: "#a63a29"
  vermilion-wash: "#f7e2da"
typography:
  display:
    fontFamily: "Adwaita Sans, Noto Sans, system-ui, -apple-system, Segoe UI, sans-serif"
    fontSize: "clamp(2.25rem, 4.4vw, 3.35rem)"
    fontWeight: 690
    lineHeight: 1.03
    letterSpacing: "-0.035em"
  title:
    fontFamily: "Adwaita Sans, Noto Sans, system-ui, -apple-system, Segoe UI, sans-serif"
    fontSize: "1.05rem"
    fontWeight: 660
    lineHeight: 1.4
    letterSpacing: "-0.01em"
  body:
    fontFamily: "Adwaita Sans, Noto Sans, system-ui, -apple-system, Segoe UI, sans-serif"
    fontSize: "0.98rem"
    fontWeight: 400
    lineHeight: 1.6
  label:
    fontFamily: "Adwaita Sans, Noto Sans, system-ui, -apple-system, Segoe UI, sans-serif"
    fontSize: "0.8rem"
    fontWeight: 600
    lineHeight: 1.4
  mono:
    fontFamily: "Adwaita Mono, DejaVu Sans Mono, ui-monospace, monospace"
    fontSize: "0.82rem"
    fontWeight: 400
    lineHeight: 1.4
rounded:
  panel: "14px"
  card: "11px"
  control: "9px"
  button: "10px"
  alert: "8px"
  pill: "999px"
spacing:
  block: "38px"
  field: "18px"
  card-gap: "10px"
  panel-pad: "21px"
components:
  button-primary:
    backgroundColor: "{colors.bottle-green}"
    textColor: "{colors.bible-ivory}"
    rounded: "{rounded.button}"
    padding: "13px 15px 13px 18px"
  button-stop:
    backgroundColor: "transparent"
    textColor: "{colors.vermilion}"
    rounded: "{rounded.alert}"
    padding: "6px 10px"
  input:
    backgroundColor: "{colors.bible-ivory}"
    textColor: "{colors.carbon-ink}"
    rounded: "{rounded.control}"
    padding: "10px 12px"
  preset-card:
    backgroundColor: "{colors.bible-ivory}"
    textColor: "{colors.carbon-ink}"
    rounded: "{rounded.card}"
    padding: "13px 13px 12px"
  preset-card-selected:
    backgroundColor: "{colors.green-wash}"
    textColor: "{colors.carbon-ink}"
    rounded: "{rounded.card}"
  run-panel:
    backgroundColor: "{colors.bible-ivory}"
    textColor: "{colors.carbon-ink}"
    rounded: "{rounded.panel}"
    padding: "{spacing.panel-pad}"
---

# Design System: Archive Optimizer

## Overview

**Creative North Star: "The Archive Ledger"**

The interface is a worksheet laid on a lit light table: warm goldenrod around the edges, opaque ivory sheets for anything the user reads or fills in, and dark green ink for the actions that move the work forward. It should feel like a careful archival tool, not a media player or a cloud dashboard: the archive is a body of records, and the screen is the ledger that proves each record was handled.

The surface is quiet by default. One green accent carries action, progress, and success; vermilion appears only where something failed or could destroy data. The live ledger on the right stays visible while the user sets up the job, so the page has one hand on the controls and one on the record of what happened.

**Key Characteristics:**
- Saturated goldenrod ground against opaque ivory work surfaces.
- Carbon text, warm graphite secondary text, hairline tan rules.
- One sans family with tabular figures and a mono face for paths.
- A single sticky run panel that turns into the progress and audit surface.
- Flat surfaces with depth carried by tone and rules, not card shadows.

## Colors

A committed warm ground with one ink-green action color and one vermilion failure color.

### Primary
- **Bottle Green** (#1f5a43): primary button, selected preset border, progress fill, success state, brand mark. Use it for action and confirmation only.
- **Bottle Green Deep** (#164331): hover and pressed state of the primary button.

### Neutral
- **Goldenrod Bed** (#e6b653): page ground, with **Bed Highlight** (#f1cc7c) at the top and **Bed Shadow** (#dba63f) at the bottom.
- **Bible Ivory** (#fbf6e7): cards, inputs, the run panel, and any surface that holds prose.
- **Ivory Sunk** (#f3ebd6): metadata strip and other secondary insets.
- **Carbon Ink** (#211f18): headings and primary values.
- **Warm Graphite** (#4a4232): body copy, hints, and labels that are not headings.
- **Faded Ink** (#73664d): tertiary labels and scales on ivory.
- **Rule** (#dbc9a4) and **Rule Strong** (#c2aa7d): hairlines and input borders.

### Secondary
- **Vermilion** (#a63a29): failure and destructive affordance only.
- **Vermilion Wash** (#f7e2da): error alert background.
- **Green Wash** (#e6efe4): selected preset background.

### Named Rules
**The One Accent Rule.** Bottle green owns action, progress, and success. It does not decorate headings, rules, or idle surfaces.

**The Failure Only Rule.** Vermilion is reserved for errors, failed files, and the overwrite warning. It never marks a normal state.

**The Light Table Rule.** The saturated goldenrod belongs to the page ground. Any content the user reads closely sits on opaque ivory.

## Typography

**Display Font:** Adwaita Sans (with Noto Sans, system-ui, and the platform sans fallback)
**Body Font:** Adwaita Sans (same stack)
**Label/Mono Font:** Adwaita Mono (with DejaVu Sans Mono and ui-monospace)

**Character:** A workhorse UI sans with slightly tightened display tracking, paired with a mono face for filesystem paths. Nothing decorative; the typography should disappear into the task.

### Hierarchy
- **Display** (690, clamp(2.25rem, 4.4vw, 3.35rem), 1.03): the page title only. Balanced line breaks.
- **Title** (660, 1.05rem, 1.4): section headings and the run panel title.
- **Body** (400, 0.98rem, 1.6, max 58ch): the lede and explanations. Hints drop to 0.76rem.
- **Label** (600, 0.8rem, 1.4): field labels and tuner labels.
- **Mono** (400, 0.82rem, 1.4): source and destination paths, current file, and any filename in the log.

### Named Rules
**The Tabular Rule.** Percentages, counts, sizes, speeds, and times use tabular numerals so they do not jitter while the job runs.

**The Path Rule.** Filesystem paths are always monospaced and may wrap anywhere. Never set a path in the proportional face.

## Layout

A single worksheet, not a navigation system. The desktop shell is a 1240px maximum-width two-column grid: a flexible form column and a 390px sticky run panel, separated by 44px. The page title and lede sit above the form; settings are divided by hairline rules into path, quality, advanced, and action blocks.

Blocks start 38px apart with 26px of top padding above the rule. Fields sit 18px apart; preset cards and stat cells use a 10px gap. Body copy stays near 58ch. The run panel sticks 24px from the top while the form scrolls.

At 1080px the grid collapses to one column and the run panel becomes static below the form. At 720px the shell loses 16px of each side margin, presets and tuners stack, the advanced grid becomes one column, stats become a 2x2 grid, and the primary action goes full width. Type never scales below 16px body; the display clamps down to 2rem.

## Elevation & Depth

Flat by default. Depth is tonal: goldenrod ground, ivory surfaces, and sunk ivory for secondary information, separated by 1px rules. The run panel uses a border and a radius, not a shadow. Only the range thumb, the switch knob, and the preset card at rest carry a small 2px shadow to feel physically movable.

### Shadow Vocabulary
- **Control lift** (`0 1px 2px rgba(23, 33, 28, 0.18)`): range thumb and switch knob only.

### Named Rules
**The Flat-by-Default Rule.** No ambient card shadows. A surface earns depth from its tone, border, and position, not from a blur.

## Shapes

Panels use a 14px radius; preset cards and the metadata strip use 11px; the primary button uses 10px; inputs and selects use 9px; alerts and the stop button use 8px. Pills are fully rounded. Borders are always 1px hairlines; there are no heavy outlines. The brand mark is a thin-stroke geometric archive box, drawn to match the 1px rule weight.

## Components

### Buttons
- **Shape:** 10px radius primary, 8px stop.
- **Primary:** bottle green ground, ivory label, 19px arrow icon, 13–18px padding, minimum width 250px.
- **Hover / Focus:** deep green on hover, 1px press translation, 3px green-wash focus ring with 2px offset.
- **Stop (ghost):** transparent ground, vermilion text and border, wash on hover.

### Presets
- **Style:** ivory card with 1px rule, 11px radius, name and quality tag on one line, description, and a small savings note.
- **State:** selected card switches to green wash with a bottle-green border; the native radio is visually hidden but still focusable.
- **Behavior:** selecting a preset rewrites the photo quality, video CRF, and metadata switch together.

### Inputs / Fields
- **Style:** ivory ground, 1px rule-strong border, 9px radius, 44px minimum height, 0.9rem text. Paths use the mono face.
- **Focus:** bottle-green border and a 3px green-wash outline.
- **Disabled:** 0.55 opacity, not-allowed cursor; used while the job is locked.

### Run Panel
- **Style:** sticky ivory panel with a 14px radius and 21px padding.
- **Progress:** oversized tabular percentage, file fraction, 9px track with a bottle-green fill and a 350ms ease.
- **States:** idle, running (pulsing dot), done (green), error (vermilion), interrupted (info wash).
- **Log:** 60-row capped activity list with a colored dot per file status and a monospaced path.

### Metadata Switch
- **Style:** a 42x24px pill track with an 18px ivory knob; green when on.
- **Behavior:** disabled and forced on at photo quality 100, because the byte-identical JPEG reconstruction includes metadata by definition.

## Do's and Don'ts

### Do:
- **Do** keep the run panel visible on desktop; it is the proof surface, not an optional drawer.
- **Do** use tabular numerals for every number that changes during a run.
- **Do** keep filesystem paths in the mono face and allow them to wrap.
- **Do** preserve WCAG AA contrast on goldenrod: use carbon or warm graphite, never faded ink.
- **Do** keep the primary action the only bottle-green filled button on the page.

### Don't:
- **Don't** add a second saturated accent or a decorative gradient outside the light-table ground.
- **Don't** use vermilion for anything except failure, destructive actions, and the overwrite warning.
- **Don't** put body copy directly on goldenrod in faded ink; it fails contrast.
- **Don't** turn presets into badges or chips; they are the primary quality control and need their descriptions.
- **Don't** introduce a display serif, editorial masthead, or card shadows; this is a working ledger, not a marketing page.
