# DESIGN.md — InfiTrans

## Overview
Apple-Keynote obsidian cinema opens into an editorial typesetting desk for document-native translation across 16 formats on GAP v2.2.0 and local Gemma 4.

## Colors
- Light: canvas `#ffffff`, surface `#f4f4f4`, sunk `#e9e9e9`, ink `#111111`, ink-2 `#3a3a3a`, muted `#595959`, accent `#1a4be0`, link `#1a4be0`, ok `#156a3e`, warn `#9a4d00`.
- Dark: canvas `#111111`, surface `#1c1c1c`, sunk `#262626`, ink `#f4f4f4`, ink-2 `#d4d4d4`, muted `#a8a8a8`, accent `#6e9bff`, link `#6e9bff`, ok `#4ade80`, warn `#fbbf24`.
- Cinema: `#050608` launch stage, `#0b0d13` feature theater, `#10141c` bezel shell, `#273144` hairline, `#4d88ff` cobalt accent.

## Typography
- Display: Gambarino 400 (tracking `-0.025em`, leading `0.94`, sentence case).
- Body: General Sans 400/500 (`18px` body, leading `1.5`, `tabular-nums` for ledger and timecodes).
- Mono: system monospace strictly inside `<pre><code>` blocks.

## Layout
- 12-column editorial grid, `max-width: 1280px` cinema theater, `scroll-margin-top: 76px` for sticky frosted header.
- Mobile (`<= 900px / 600px`): single stack, `>= 40px` controls, zero horizontal overflow.

## Elevation & Depth
- Machined double-bezel video frames (`padding: 8px`, hairline border) above flat tonal paper steps. Zero blurred drop shadows or decorative gradients.

## Shapes
- Square architectural corners (`0px`) on bezels, frames, buttons, tabs, and tiles. Active tabs and chapters use a `3px` cobalt underline.

## Components
- Obsidian launch player (`#launch-video`) with Play/Pause, Sound, Replay, Scrub, Fullscreen; lazy 4-chapter walkthrough (`#demo-video`); direct-drag curtain wipe + native range sliders; ARIA `hidden="until-found"` tabs; 5-node orthogonal `<svg>` pipeline; `<details>` FAQ.

## Motion & Game-Feel
- HyperFrames 120 BPM launch film + 112 BPM feature walkthrough (`prefers-reduced-motion` pauses autoplay). CSS Scroll-Driven card reveals guarded by `@supports`, shutter wipe reveal, and `IntersectionObserver` fallback.

## Do's and Don'ts
- Do: real test-suite renders/videos, EN/VI WebVTT captions, WCAG 2.2.2 + 1.4.2 controls, zero-emoji SVG icons.
- Don't: stock footage, invented dashboards, neon glows, `01/02/03` numbering badges, or hidden-panel click interception.
