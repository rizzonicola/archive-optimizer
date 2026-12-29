---
name: Studio Archive
description: A warm editorial paper workspace with a dark ink proof panel.
colors:
  paper: "#f6f3ec"
  paper-deep: "#efe9dc"
  card: "#fffdf8"
  ink: "#17202a"
  ink-soft: "#2b3644"
  muted: "#5a6572"
  line: "#ddd4c3"
  line-strong: "#c9bda3"
  accent: "#e4572e"
  accent-strong: "#b93a17"
  accent-tint: "#fdeee7"
  teal: "#0e7c6b"
  teal-strong: "#0a5f52"
  teal-tint: "#e3f2ee"
  panel: "#17202a"
  panel-soft: "#212d3a"
  panel-line: "#364556"
  panel-text: "#f6f3ec"
  panel-muted: "#aeb9c4"
  panel-accent: "#ffb59d"
  panel-teal: "#7fd8c6"
  danger: "#8a2b12"
typography:
  display: "Iowan Old Style, Palatino, Georgia, serif"
  body: "Avenir Next, Segoe UI, system-ui, sans-serif"
  mono: "ui-monospace, SF Mono, Consolas, monospace"
radius:
  card: "18px"
  small: "12px"
  panel: "24px"
  pill: "999px"
---

# Studio Archive

The interface is a bright editorial studio: warm paper, ink typography, one
coral-orange action color, and a dark ink "proof panel" where progress,
verification results, and savings are shown with maximum contrast. It
replaces the previous dark Graphite Signal theme (December 2026 redesign).

## Principles

1. **Paper first, proof dark.** Configuration happens on light paper; the run
   panel is dark ink and sticky, so state is always visible while scrolling.
2. **Numbered steps.** The form reads as a procedure: 01 origin/destination,
   02 compression, 03 advanced. Step numbers are editorial circles, not icons.
3. **One action color.** Coral-orange means "act / selected". Teal means
   "verified / saved". Never swap their roles.
4. **Guarantees up front.** Originals intact, decode verification, copy
   fallback are stated in the masthead, before any control.
5. **No external resources.** System font stacks only; the page must work
   offline under the existing CSP.

## Color rules

- `accent` (#e4572e) is for graphics, large display text, meters, and focus
  rings' companion tint. It does **not** meet AA for small text on paper
  (3.32:1), so small text and the CTA background use `accent-strong`
  (#b93a17, 5.15:1 on paper, 5.71:1 with white text).
- `teal` (#0e7c6b) is 4.61:1 on paper: acceptable for large text, icons, and
  meters; small teal text uses `teal-strong` (#0a5f52, 6.84:1).
- Body text is `ink` on `paper` (14.85:1). Secondary text is `muted`
  (5.35:1). On the dark panel, `panel-text` is 14.85:1, `panel-muted`
  8.25:1, `panel-accent` 9.67:1, `panel-teal` 9.82:1.
- The savings block is solid teal with white text; it is the only saturated
  block in the panel besides the progress bar.

## Typography

- Display serif for the masthead headline, step numbers, preset names, the
  progress percentage, and section titles in the footer. Italic accent word
  in the headline carries the promise ("Gli originali restano.").
- Sans for controls and body; mono for paths, values, tags, and log paths.
- Numbers that change live (percent, stats, speed, ETA, slider values) use
  tabular figures so the layout never jitters.

## Components

- **Topbar:** slim, translucent paper, brand mark + name, GitHub pill,
  "Nessun upload" teal pill, ink status pill with state dot.
- **Masthead:** kicker, large serif headline, lede, three guarantee cards,
  closed by a 2px ink rule.
- **Path fields:** two cards joined by an arrow connector (rotates vertical
  on narrow screens); mono input on paper inset.
- **Preset cards:** radio cards with name, ink tag pill (q/CRF), description,
  a savings meter bar, and an uppercase savings label. Selected card gets an
  accent-strong border, double ring, and tint gradient.
- **Tuners:** large range inputs (44px tall) with a pill value output in
  accent-strong; scale labels at both ends; note below.
- **Metadata switch:** 56×32 switch, teal when on, full-row label target.
- **Advanced:** numbered step containing a details disclosure; three-column
  field grid collapsing to one; checkbox rows ≥44px, overwrite in danger.
- **CTA:** full-width pill, accent-strong, 68px tall, arrow icon, one-line
  note about interruption/resume and the CSV report.
- **Proof panel:** dark ink, sticky on desktop, stacked below the form on
  narrow screens. Kicker + serif title, huge tabular percentage, teal
  progress bar, four stat tiles (converted teal, failed coral), speed/ETA,
  current file with accent left border, summary with solid-teal savings
  block, activity log with kind-colored left borders.
- **Footer:** paper-deep colophon with project, open-source list with
  licenses, and privacy note. GPL-3.0 is stated in the project column.

## Accessibility

- All interactive targets ≥44px; visible 3px focus ring (accent-strong on
  paper, panel-accent on ink).
- `aria-live` only for outcomes (run-done, errors, tools warning); the log
  is not a live region.
- `prefers-reduced-motion` disables animation and smooth scrolling.
- Layout holds at 360px and 200% zoom without horizontal scrolling; long
  paths wrap anywhere.
- Contrast pairs above are the minimums; do not introduce lighter muted
  text or accent small text without recalculating.

## Voice

Italian, direct, concrete. Say what happens to the files, not marketing
claims: "Se non conviene, copia invariata." Preset names stay Lossless /
Consigliato / Compatto with honest tags (video CRF is never called lossless).
