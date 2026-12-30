# DESIGN.md — InfiTrans

## Overview
Editorial typesetting desk for document-native translation across 16 formats on GAP v2.2.0 and local Gemma 4.

## Colors
- Light: canvas `#ffffff`, surface `#f4f4f4`, sunk `#e9e9e9`, ink `#111111`, ink-2 `#3a3a3a`, muted `#595959`, accent `#1a4be0`, link `#1a4be0`, ok `#156a3e`, warn `#9a4d00`.
- Dark: canvas `#111111`, surface `#1c1c1c`, sunk `#262626`, ink `#f4f4f4`, ink-2 `#d4d4d4`, muted `#a8a8a8`, accent `#6e9bff`, link `#6e9bff`, ok `#4ade80`, warn `#fbbf24`.

## Typography
- Display: Gambarino 400 (tracking `-0.02em`, leading `0.94`, sentence case).
- Body: General Sans 400/500 (16–19px, leading `1.5`, `tabular-nums` for ledger figures).
- Mono: system monospace strictly inside `<code>` and `<pre>` install commands.

## Layout
- 4px grid. Equal outer margins (`24px` desktop, `16px` mobile). 50/50 live lab split; 5/7 decimal ledger.
- Mobile (`<= 768px`): single stack, fragment above controls, `>= 44px` tap targets, zero horizontal overflow.

## Elevation & Depth
- Flat tonal steps (`canvas -> surface -> sunk`) and hard inverted `#111111` closing field. Zero blurred shadows or gradients.

## Shapes
- Square architectural corners (`0px` frames, buttons, tiles, and inline hero window); full `999px` excluded for crisp print feel. Active tab uses `3px` bottom border.

## Components
- Solid rectangular primary button (`>= 48px` tall), native popover mobile menu, `<details>` FAQ with tonal open tile, ARIA underline specimen tabs, `<input type="range">` stage and expansion sliders, native `<svg role="img">` 5-node pipeline.

## Motion & Game-Feel
- Signature shutter clip-path reveal (`1100ms cubic-bezier(0.16, 1, 0.3, 1)` + `scale(1.12 -> 1)`).
- Staggered `70ms` section entrances on `transform`/`opacity` only. Strict `prefers-reduced-motion: no-preference` opt-in; visible Pause/Play button for cycling names.

## Do's and Don'ts
- Do: one biro blue accent, real rendered proof crops, WCAG AA >= 4.5:1, zero-emoji SVG icons.
- Don't: neon glows, gradients, eyebrow kickers, `01/02/03` labels, 3-card icon rows, blurred shadows.
