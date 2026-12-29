---
name: Graphite Signal
description: Graphite grey and aqua teal, in dark, light, and system themes.
colors:
  graphite: "#181b1f"
  graphite-raised: "#22262b"
  graphite-secondary: "#2a2f35"
  graphite-sunken: "#1a1e22"
  text: "#eef2f4"
  text-muted: "#9aa5ad"
  signal-teal: "#2dd4bf"
  signal-teal-bright: "#5eead4"
  on-signal: "#081311"
  failure-coral: "#ff8f85"
  light-ground: "#eef1f2"
  light-card: "#f8fafa"
  light-text: "#1c2429"
  light-muted: "#55636b"
  light-teal: "#0d9488"
  light-teal-strong: "#0f766e"
typography:
  display: "Adwaita Sans, Noto Sans, system-ui, sans-serif"
  body: "Adwaita Sans, Noto Sans, system-ui, sans-serif"
  mono: "Adwaita Mono, DejaVu Sans Mono, ui-monospace, monospace"
radius:
  card: "18px"
  small: "12px"
  panel: "24px"
  pill: "999px"
---

# Graphite Signal

The project's original identity — graphite grey with a single aqua-teal
signal — with the improved hierarchy of the December 2026 redesign:
numbered steps, preset savings meters, and a distinct proof panel. The
warm-paper/orange experiment was reverted at the owner's request; do not
reintroduce a second accent color.

## Themes

Three choices in the settings panel (topbar), as custom segmented radio
pills with monitor/sun/moon icons: **system** (default), **light**, and
**dark**. The choice is stored in `localStorage`
(`archivio-theme`) and applied as `data-theme` on `<html>`; `system`
follows `prefers-color-scheme` in CSS and updates live. `color-scheme`
and `theme-color` follow the resolved theme. Because the CSP forbids
inline scripts, `app.js` (deferred) applies the stored theme on load; a
brief flash of the default is possible and accepted.

- **Dark** is the original graphite room: ground `#181b1f`, raised
  `#22262b`, sunken inputs `#1a1e22`, text `#eef2f4`, muted `#9aa5ad`,
  teal `#2dd4bf` / bright `#5eead4`, on-signal `#081311`, coral
  `#ff8f85` for failures only.
- **Light** is the same family inverted: cool grey ground `#eef1f2`,
  card `#f8fafa`, text `#1c2429`, muted `#55636b`, teal darkened to
  `#0d9488` / strong `#0f766e` so text and the CTA meet AA. The proof
  panel stays dark graphite in both themes, so progress always reads as
  the same instrument.
- Teal means action, selection, progress, verification, and savings.
  Coral means failure or destructive choices, nothing else.

## Languages

System (default), Italian, English, and French, chosen with custom
segmented radio pills in the settings panel (never native selects) and
stored in `localStorage` (`archivio-lang`). System resolves from
`navigator.languages`: the first of Italian/English/French wins, otherwise
English is the fallback; it re-resolves on `languagechange`. All static UI text uses
`data-i18n` / `data-i18n-html` / `data-i18n-attr` keys resolved from the
`I18N` dictionaries in `gui/app.js`; dynamic labels (status, slider
notes, outcomes, log kinds, confirmations) go through `t()`. Every key
must exist in all three dictionaries — a test enforces this. The
optimizer backend's own technical messages (report reasons, tool
warnings) remain Italian; the settings panel says so.

## Layout and components

- **Topbar:** brand, GitHub pill, "no upload" pill, gear-icon-only settings disclosure (44px round button, no label text; Esc or outside click closes it)
  (custom segmented language + theme pills in a small panel), status pill with dot.
- **Masthead:** kicker, large headline with the promise in teal, lede,
  three guarantee cards, closed by a rule.
- **Numbered steps:** 01 origin/destination (two cards joined by an
  arrow), 02 compression, 03 advanced (details disclosure).
- **Preset cards:** radio cards with name, q/CRF tag, description, and a
  teal savings meter. Selected card: teal border, ring, and tint.
  **Custom state:** when values match no preset, *no* card is checked
  (visually, in the DOM, or for assistive tech), the cards dim, and a
  solid teal "custom active" pill is the visible selection. The payload
  sends the nearest profile name for backend compatibility, but the
  explicit quality/CRF/metadata values are what the backend applies.
- **Tuners:** large sliders with teal pill values and notes.
- **Metadata switch:** teal when on, full-row target.
- **CTA:** full-width teal pill, on-signal text, 62px tall.
- **Proof panel:** dark graphite, sticky on desktop; huge tabular
  percentage, teal progress bar, four stat tiles (converted teal,
  failed coral), speed/ETA, summary with solid-teal savings block,
  activity log with kind-colored borders.
- **Footer:** project (GPL-3.0 stated), open-source credits, privacy.

## Accessibility

- Targets ≥44px; visible 3px focus ring; `aria-live` only for outcomes.
- `prefers-reduced-motion` honored; 360px and 200% zoom without
  horizontal scrolling; long paths wrap anywhere.
- Contrast: dark text/graphite and panel pairs exceed 7:1 for body;
  light text/ground exceeds 12:1, light muted exceeds 5.5:1, light teal
  strong on card exceeds 5:1. Recalculate before lightening any token.
- State is never color alone: status dot plus word, selection border
  plus tint plus checked radio, custom pill with text.

## Voice

Direct and concrete in all three languages. Preset names stay honest:
video CRF is never called lossless, in any language.

## Performance rules (desktop-first)

- Static DOM (i18n nodes, radios, form controls, progress elements) is
  cached once; slider input, language/theme switches, and poll progress
  events never rescan the document, and preset DOM writes happen only
  when the matched-preset state actually changes.
- No `backdrop-filter` on the sticky topbar (solid graphite/grey ground);
  the progress bar animates `transform: scaleX`, not width; log scrolling
  is coalesced to one `requestAnimationFrame` per poll batch.
- Settings are cosmetic: theme/language application is guarded so a
  failure (denied storage, missing `matchMedia`, empty language list)
  can never block the form or the start button.
- Gear summary is a 44px grid with `place-items:center` and a block SVG,
  so the icon is optically centred in its circle at any zoom.
