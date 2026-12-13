---
name: Graphite Signal
description: A dark, quiet interface language for tools that do precise work.
colors:
  graphite: "#181b1f"
  graphite-raised: "#22262b"
  graphite-secondary: "#2a2f35"
  graphite-sunken: "#1a1e22"
  text: "#eef2f4"
  text-muted: "#9aa5ad"
  text-faint: "#96a1aa"
  signal-teal: "#2dd4bf"
  signal-teal-bright: "#5eead4"
  on-signal: "#081311"
  failure-coral: "#ff8f85"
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
    backgroundColor: "{colors.signal-teal}"
    textColor: "{colors.on-signal}"
    rounded: "{rounded.button}"
    padding: "13px 15px 13px 18px"
  button-primary-hover:
    backgroundColor: "{colors.signal-teal-bright}"
    textColor: "{colors.on-signal}"
    rounded: "{rounded.button}"
  input:
    backgroundColor: "{colors.graphite-sunken}"
    textColor: "{colors.text}"
    rounded: "{rounded.control}"
    padding: "10px 12px"
  preset-card:
    backgroundColor: "{colors.graphite-raised}"
    textColor: "{colors.text}"
    rounded: "{rounded.card}"
    padding: "13px 13px 12px"
  preset-card-selected:
    backgroundColor: "#243330"
    textColor: "{colors.text}"
    rounded: "{rounded.card}"
  run-panel:
    backgroundColor: "{colors.graphite-raised}"
    textColor: "{colors.text}"
    rounded: "{rounded.panel}"
    padding: "{spacing.panel-pad}"
---

# Design Language: Graphite Signal

## Overview

**North Star: "The Quiet Instrument."**

The interface is a dark workbench for precise work. Graphite surfaces recede; the content, the numbers, and the one teal signal carry the attention. It should feel calm, exacting, and local, like a well-made tool that does one job and proves it did the job correctly.

Color is functional, not atmospheric. Graphite builds the room. Teal marks the action, the active run, the verified result. Coral appears only when something failed or could be lost. Nothing else competes for attention.

**Key Characteristics:**
- Cool graphite layers, never pure black; text is soft white, never pure white.
- A single signal teal for action, progress, selection, and success.
- Failure coral used sparingly and always paired with an explanation.
- Flat surfaces separated by tone and one-pixel hairlines, not shadows.
- One workhorse sans for the interface, one mono face for paths and technical values.
- Motion that confirms a change; never motion that delays one.

## Colors

The palette is a small set of roles, not a collection of swatches. Use the role, not the nearest-looking color.

| Token | Value | Role |
|---|---|---|
| Graphite | `#181b1f` | The ground behind everything |
| Raised Graphite | `#22262b` | Panels and cards that hold content |
| Secondary Graphite | `#2a2f35` | Insets, secondary surfaces, quiet blocks |
| Sunken Graphite | `#1a1e22` | Inputs and wells that receive content |
| Text | `#eef2f4` | Primary copy and values |
| Muted | `#9aa5ad` | Body copy, labels, explanations |
| Faint | `#96a1aa` | Tertiary labels and scales |
| Signal Teal | `#2dd4bf` | Action, progress, selection, success |
| Bright Teal | `#5eead4` | Hover and emphasis on dark surfaces |
| On-Signal | `#081311` | Text and icons placed on teal |
| Failure Coral | `#ff8f85` | Errors, failed files, destructive affordances |

Hairlines are `rgba(255, 255, 255, 0.09)`. Control borders are `#66717a` so they remain visible against the sunken input surface. Focus rings are `rgba(45, 212, 191, 0.45)`. The teal wash is `rgba(45, 212, 191, 0.10)`; the coral wash is `rgba(255, 143, 133, 0.10)`.

### Named Rules

**The Graphite Room Rule.** The ground is never pure black and the text is never pure white. The interface sits in the room; the work sits on top of it. Build depth with four graphite levels, not with opacity tricks.

**The One Signal Rule.** Teal belongs to action, progress, selection, and success. It does not decorate headings, hairlines, idle icons, or body copy. If two things on a screen are teal, one of them is probably wrong.

**The Failure Only Rule.** Coral is reserved for failures, destructive choices, and warnings that can lose data. It never marks a normal or merely inactive state.

**The Contrast Rule.** Body text clears 6:1 against its surface and aims for 7:1; small labels clear 4.5:1; interactive boundaries clear 3:1. Never communicate state with color alone: pair it with text, an icon, or a shape change.

## Typography

**Interface face:** Adwaita Sans, with Noto Sans, system-ui, and the platform sans fallback. It is a workhorse, not a brand statement.
**Technical face:** Adwaita Mono, with DejaVu Sans Mono and ui-monospace. Used for filesystem paths, filenames, and technical values that must not be mistaken for prose.

**Character:** Neutral, compact, and precise. Weights do the hierarchy work instead of extra typefaces. The display weight is confident but not decorative; the body stays quiet.

### Hierarchy

- **Display** — 690 weight, `clamp(2.25rem, 4.4vw, 3.35rem)`, line-height 1.03, tracking `-0.035em`. The screen title only. Keep it to two or three lines on a wide screen; let it breathe.
- **Title** — 660 weight, `1.05rem`, line-height 1.4, tracking `-0.01em`. Section headings and the primary panel title.
- **Body** — 400 weight, `0.98rem`, line-height 1.6, maximum 58–72 characters. Explanations and ledes.
- **Label** — 600 weight, `0.8rem`, line-height 1.4. Field labels and compact control headings.
- **Mono** — 400 weight, `0.82rem`, line-height 1.4. Paths, filenames, and values where character-level accuracy matters.

### Named Rules

**The Stable Number Rule.** Every number that changes while work runs uses tabular figures: percentages, counts, sizes, speeds, and times. Numbers must not jitter as they update.

**The Path Rule.** A filesystem path is always monospaced and may wrap anywhere. Never set a path in the proportional face.

**The Sentence Case Rule.** Labels and headings use sentence case. Do not use all caps as a decorative label style.

**The No Hero Type Rule.** There are no serif display faces, no italic accent words, and no oversized decorative numerals. The hierarchy is quiet and functional.

## Layout

Work in multiples of four. The rhythm is `4, 8, 12, 18, 26, 38, 58`: tight inside a control, comfortable between fields, generous between sections.

### Density

- Primary controls and inputs are at least 44px tall.
- Compact secondary actions are at least 32px tall and keep clear space around them.
- Fields sit 18px apart; sections start 38px apart with 26px of padding above a hairline.
- Cards and preset tiles use a 10px gap; a panel uses 21px of internal padding.
- Body copy stays between 58 and 72 characters; long technical paths may wrap anywhere.

### Composition

A single-task tool is one worksheet, not a navigation system. Use a wide two-column composition: the work column holds the form and the decisions; a narrower proof column holds progress, totals, and the record of what happened. The proof column stays visible on wide windows and follows the form on narrow ones.

On wide screens, the maximum content width is around 1240px: a flexible work column and a roughly 390px proof column, separated by 44px. Below roughly 1080px, collapse to one column. At phone widths, remove the outer 16px margins, stack preset tiles and paired controls, and make the primary action full width.

Alignment is left. Headings, labels, inputs, and prose share one left edge. The proof column may right-align changing numbers so they stay stable, but its labels stay left-aligned. Do not center a working form.

**The Worksheet Rule.** Sections are divided by hairlines, not wrapped in identical cards. A card is a choice; a page full of cards is a template.

**The One Action Rule.** One primary action per screen. It sits at the end of the decision flow, not in a toolbar, and it is the only filled teal button.

## Elevation & Depth

Flat by default. Depth is tonal: the ground is darkest, raised panels are lighter, sunken inputs are darker again. A one-pixel hairline does the separation work that a shadow would do in a less disciplined interface.

No ambient card shadows, no floating panels with soft grey blur, no glassmorphism. The sticky top bar may use a slight blur and a translucent ground so content passing beneath it stays legible; that is the single exception.

### Shadow Vocabulary

- **Control lift** — `0 1px 2px rgba(0, 0, 0, 0.45)`. Used only under the range thumb and the switch knob, to make a physical control feel movable.
- **Input well** — `inset 0 1px 2px rgba(0, 0, 0, 0.25)`. A subtle inward depth so a field reads as a place to put something.
- **Primary highlight** — `inset 0 1px 0 rgba(255, 255, 255, 0.18)`. A one-pixel top light on the teal button; no outer glow.
- **Live progress** — `0 0 12px rgba(45, 212, 191, 0.35)`. Only on the active progress fill, because it represents live work.

**The Flat-by-Default Rule.** If a surface needs a shadow to be understood, the tonal hierarchy is wrong. Fix the surface, not the shadow.

## Shapes

- Panels: 14px radius.
- Cards and preset tiles: 11px radius.
- Buttons: 10px radius.
- Inputs and selects: 9px radius.
- Alerts and compact stop actions: 8px radius.
- Pills and progress tracks: fully rounded.

Borders are always one pixel. There are no heavy outlines, double borders, or decorative frames. The focus ring is the only thick line: three pixels in the signal color, offset from the control.

Icons are geometric and thin: 1.5–1.7px strokes on a 20 or 24px grid, with rounded joins. Filled icons are reserved for status marks, such as the completion check. Do not mix icon families; a single small icon set is part of the quiet.

## Components

### Buttons

- **Primary:** teal fill, on-signal text, 10px radius, at least 44px tall, 13px vertical and 18px horizontal padding. It carries one short verb and, when useful, a single arrow. Hover brightens to bright teal; press scales to 0.98. Disabled drops to 55% opacity and stops responding.
- **Secondary:** transparent or raised-graphite fill with a hairline border. Never teal-filled.
- **Stop / destructive:** coral text on a transparent ground with a coral hairline; the coral wash appears on hover. It is not a filled red button; destruction should be deliberate, not prominent.
- **Press feedback:** every pressable control scales to roughly 0.97–0.98 on press. The scale is felt, not seen as a bounce.
- **Hover:** pointer-only. Touch interfaces never inherit a sticky hover state.

### Inputs and Selects

Sunken graphite ground, one-pixel `#66717a` border, 9px radius, at least 44px tall. Labels sit above the field; hints sit below in muted text. Paths use the mono face. Focus turns the border teal and adds a three-pixel teal ring; placeholders use the faint text color.

### Preset Cards

Three equal radio cards, each with a name, a technical value, a one-line explanation, and a savings cue. They are selectable surfaces, not badges or chips: the description is part of the choice and must stay visible. The selected card uses the teal wash and a teal border; it does not jump, grow, or add a checkmark badge.

### Switch

A 42×24px pill track with an 18px knob. Off is graphite grey with a light knob; on is teal with a dark knob. The whole row is the target, and the label plus description sit to the right. The switch animates its knob and color in 180ms; it never bounces.

### Progress and Counts

An oversized tabular percentage anchors the proof panel, with a file fraction beside it. The track is 9px tall with a teal fill; the fill updates with a 280ms ease-out and a faint live glow. Counts use four compact columns with tabular figures, followed by speed and remaining time. The numbers are the proof; keep them larger than the labels.

### Status and Completion

The status pill pairs a 7px dot with a word: idle is muted, running is teal with a slow pulse, done is teal, error is coral. The completion panel appears once when a run ends: a teal wash, a circular check mark, a strong title, and one line of summary. It stays visible until the next run. Interrupted runs use the neutral surface, not success teal.

### Activity Log

A compact list capped in height and scrolled, never an endless page. Each row has a small status dot, a monospaced path, and muted metadata; failures add one coral line with the reason. Newest work appears at the edge the user is already watching. One row per file is enough; do not repeat the same path in multiple lines.

### Info Footer

A quiet page footer separated by a hairline: a title, one line of context, then three columns for the project, the open-source credits, and the privacy note. Links use the body text color with a hairline underline that turns teal on hover; license labels are small, faint, and right-aligned. It is the only place where the tool talks about itself.

### Alerts

Errors use the coral wash, coral border, and coral text, with a sentence that says what happened and what to do next. Informational notices use the teal wash. No icon-only errors, no vague "something went wrong," no modal for a failure the user can read in place.

## Do's and Don'ts

### Do

- **Do** keep the interface quieter than the content it handles.
- **Do** treat teal as a signal: action, progress, selection, success.
- **Do** use tabular figures for every changing number.
- **Do** keep paths and filenames in the mono face.
- **Do** separate sections with hairlines and spacing, not card shadows.
- **Do** keep primary controls at least 44px tall and secondary controls at least 32px.
- **Do** keep focus rings visible and keyboard order logical.
- **Do** write direct, specific microcopy; name the thing and the next step.
- **Do** respect reduced motion: keep color and opacity, remove movement.

### Don't

- **Don't** use pure black, pure white, or a flat `#111` as the room.
- **Don't** decorate headings, rules, or idle icons with teal.
- **Don't** use coral for anything except failure, destructive choices, and data-loss warnings.
- **Don't** add a second accent, gradient buttons, glow on idle elements, or ambient card shadows.
- **Don't** wrap every section in an identical rounded card.
- **Don't** use all-caps labels, eyebrow text above every heading, or spaced-out meta strings as decoration.
- **Don't** animate frequent or keyboard-initiated actions; motion confirms, it does not perform.
- **Don't** hide an error in a toast when the user needs to read and act on it.
- **Don't** rely on color alone to distinguish states.

## Motion

Motion is a confirmation layer, not a personality layer.

- **Ease-out** `cubic-bezier(0.23, 1, 0.32, 1)` for elements answering an action: buttons, switches, reveals.
- **Ease-in-out** `cubic-bezier(0.77, 0, 0.175, 1)` for on-screen movement between two states.
- **Durations:** press 100–160ms; switch and small state changes 160–180ms; completion and panel reveals 200–280ms. Nothing interactive runs longer than 300ms.
- **Properties:** prefer transform, opacity, and color. The progress fill and its fixed track are the only place where a width transition is acceptable.
- **Frequency:** if an action is used many times a day, remove the animation. Keyboard-initiated actions never animate.
- **Reduced motion:** remove movement and scale; keep short opacity and color changes so state remains legible.

## Voice & Accessibility

The interface speaks plainly and technically. Labels name user concepts, not implementation details. Actions keep the same verb through the flow: a button that says "Avvia ottimizzazione" produces a run that "ottimizzazione completata," not a different metaphor. Errors say what happened, why, and what to do next; they never apologize and never blame the user. No exclamation marks, no marketing adjectives, no vague success messages.

Accessibility is part of the finish, not a later pass:

- Text meets WCAG AA contrast; body copy aims for 7:1.
- Every interactive element has a visible `:focus-visible` ring and a logical keyboard order.
- Controls meet minimum target sizes and keep enough spacing to avoid accidental activation.
- State is never communicated by color alone: a dot always has a word, a failure always has a reason, a selection always has a border and a wash.
- Layout survives 200% zoom and narrow windows without horizontal scrolling.
- `prefers-reduced-motion` is honored; hover effects are gated to pointer devices.
- Native controls stay native where they carry platform expectations; custom chrome does not replace semantics.
