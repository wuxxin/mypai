---
name: ui-design-system
description: Canonical MyPAI desktop-tool UI design system for Svelte 5 + Tailwind v4 Console & WebUI (paired with modern-web-guidance) — dense OKLCH surface elevation (3-4 calm luminance tiers), subtle low-chroma hairline borders via color-mix(in oklch, ...), tabular numerals, 960px Half & Full Console rhythm, WCAG AA contrast rules, and test-first Playwright + axe-core + Half/Full x Light/Dark screenshot verification checklist. Use when designing, refactoring, or auditing any MyPAI Console or WebUI surface.
---

# MyPAI UI Design System (`ui-design-system`)

<system-conventions>
RFC 2119 applies to MUST, REQUIRED, SHOULD, RECOMMENDED, MAY, OPTIONAL. `NEVER` and `AVOID` MUST be interpreted as aliases for `MUST NOT` and `SHOULD NOT` respectively.
</system-conventions>

<critical>
- **Test-First -> Then Design Polish:** NEVER start a styling overhaul before `make web-e2e` (Layer 2 Playwright + `axe-core` + screenshot matrix) is green. Every visual change MUST keep `0` critical `axe-core` violations and be inspected across Half (`960px`) / Full (`1440px`) x Light / Dark screenshots in `build/e2e/screenshots/`.
- **Desktop Tool, Not Marketing Landing Page:** MyPAI Console (`mypai-console` GTK4 + WebKitGTK 6.0) and WebUI (`:22085/ui`) are high-density operator tools. NEVER add decorative hero banners, heavy drop shadows, neon glow borders, or marketing whitespace that steals vertical viewport lines.
- **Pair with `modern-web-guidance`:** Follow `modern-web-guidance` for semantic HTML, Svelte 5 reactivity, and accessibility mechanics; follow this skill for MyPAI's OKLCH token palette, hairline borders, typography rhythm, and verification gate.
</critical>

## 1. OKLCH Surface Elevation Architecture (3-4 Calm Luminance Tiers)

Separate hierarchy primarily by **subtle OKLCH lightness steps**, not heavy borders or drop shadows. Keep chroma ultra-low (`C <= 0.012`) on all neutral surfaces so accent pills, status dots, and active selections read effortlessly without visual fatigue.

| Tier | Token | Role | Light Mode (OKLCH) | Dark Mode (OKLCH) |
| :---: | :--- | :--- | :--- | :--- |
| **0** | `--surface-canvas` | App backdrop / 2D spatial viewport | `oklch(0.965 0.004 250)` | `oklch(0.145 0.008 255)` |
| **1** | `--surface-panel` | Primary panes, queues, inspector columns | `oklch(0.990 0.002 250)` | `oklch(0.185 0.010 255)` |
| **2** | `--surface-elevated` | Cards, interactive rows, composer box | `oklch(1.000 0.000 0)` | `oklch(0.225 0.011 255)` |
| **3** | `--surface-overlay` | Modals, popovers, slash menu, tooltips | `oklch(1.000 0.000 0)` | `oklch(0.260 0.012 255)` |

### Foreground & Accent Tokens

- **Primary text (`--text-primary`):** `oklch(0.20 0.014 255)` (Light) / `oklch(0.93 0.008 250)` (Dark).
- **Secondary / muted text (`--text-muted`):** `oklch(0.46 0.015 255)` (Light) / `oklch(0.71 0.012 250)` (Dark) — MUST retain `>= 4.5:1` WCAG AA contrast against Tier 0, Tier 1, and Tier 2 surfaces.
- **Semantic Accents (bounded chroma):**
  - Primary / Focus (`--accent`): `oklch(0.56 0.14 240)` (Light) / `oklch(0.72 0.13 235)` (Dark)
  - Success / Live (`--tone-ok`): `oklch(0.54 0.14 155)` (Light) / `oklch(0.73 0.13 155)` (Dark)
  - Attention / Waiting (`--tone-warn`): `oklch(0.62 0.14 75)` (Light) / `oklch(0.78 0.13 80)` (Dark)
  - Danger / Stalled / High-Risk (`--tone-bad`): `oklch(0.55 0.19 25)` (Light) / `oklch(0.70 0.17 25)` (Dark)

## 2. Subtle Low-Chroma Hairline Borders (Zero Saturated Box Outlines)

Harsh high-opacity slate/cyan box borders around every card create "grid noise" at 960px Half-Console density. Replace static opaque borders with **opacity-blended OKLCH hairlines derived from foreground text**:

```css
:root {
  --border-hairline: color-mix(in oklch, var(--text-primary) 9%, transparent);
  --border-subtle: color-mix(in oklch, var(--text-primary) 12%, transparent);
  --border-strong: color-mix(in oklch, var(--text-primary) 20%, transparent);
  --accent-surface: color-mix(in oklch, var(--accent) 12%, transparent);
  --accent-border: color-mix(in oklch, var(--accent) 34%, transparent);
}
```

- **Resting panels & list cards:** MUST use `1px solid var(--border-hairline)` (`8-12%` opacity mix) or rely solely on Tier 0 -> Tier 1 luminance contrast with zero outer border.
- **Hover & selected states:** MAY step up to `var(--border-subtle)` or a soft `var(--accent-surface)` background fill with a `2px` left accent bar instead of wrapping the entire card in a bright saturated outline.
- **Focus Halo (`[data-focus-halo="on"]`):** Keep keyboard focus unmistakable using an inset `2px` ring (`outline: 2px solid color-mix(in oklch, var(--accent) 75%, transparent); outline-offset: -2px`) so `overflow: hidden` never clips focus cues, while avoiding loud neon bloom.
- **NEVER** stack nested bordered boxes more than 2 levels deep inside a pane.

## 3. Typography & Tabular Numerals

- **UI sans stack:** System sans (`ui-sans-serif, system-ui, -apple-system, ...`) for zero webfont layout shift in WebKitGTK 6.0 and instant `<30ms` Console reveal.
- **Monospace stack:** Strictly for IDs (`WK-*`, `AP-*`, `AK-*`, `CL-*`), commit SHAs, timestamps, slash commands, token counts, costs, and code blocks.
- **Tabular numerals (`font-variant-numeric: tabular-nums`):** REQUIRED on ALL dynamic metrics — token counters, tok/s rates, durations (`In status: 14m`), badge counts, RAM/VRAM numbers, table columns, and timestamps — so live SSE updates never jitter horizontally.
- **Compact typographic scale (respecting `80%-140%` `--font-scale`):**
  - Pane header / title: `13px-14px` (`font-semibold`, `tracking-tight`)
  - Body / chat / card title: `12.5px-13.5px` (`leading-snug`)
  - Metadata / chips / dock: `11px` (`leading-tight`) — NEVER drop readable body labels below `10.5px`.

## 4. Half (`960px`) & Full (`1440px+`) Console Rhythm

- **Zero-top-chrome `100dvh` budget:** Preserve the single `30px` Bottom Dock (`<logo> Chat · Board · PIM · Sessions · Host`) with zero redundant top navigation bars.
- **Half-Console (`960px` wide, 50% right/middle/left dock):**
  - Single-pane focus with smooth horizontal depth slide (`Main -> Detail -> Fullscreen`).
  - Dense padding: `8px-10px` outer gutter, `6px-8px` internal card padding, `4px-6px` chip gap.
  - Controls MUST NOT wrap into 3+ vertical toolbar rows; collapse secondary filters or move persistent settings into `Host | Presence & Config` (`/ui/preferences`).
- **Full-Console (`1440px+` wide, 100% width):**
  - Balanced 2-pane split (`Left`: queue / roster / chat timeline, `Right`: inspector / live pane / attention inbox).
  - Cap long prose line length (`max-w-[74ch]`) inside Chat and Plan/Markdown readers for comfortable scanning.
- **Card Detail Lifecycle Header:** Pin `[Current Step] -> Next: [Expected Next Step] · In status: <duration>` cleanly above the 4 remembered subtabs (`1 Overview · 2 Plan · 3 Evidence & Diff · 4 Activity`) with `tabular-nums`.

## 5. WCAG AA Contrast & Accessibility Rules

- **Text contrast:** Normal text (`<18px`) MUST achieve `>= 4.5:1`; large headings (`>=18px` bold) and UI controls/icons MUST achieve `>= 3:1` in BOTH Light and Dark themes.
- **Status color redundancy:** NEVER communicate state (running, stalled, waiting, shipped, parked, private) by color dot alone — always pair color with a concise label, icon, or `aria-label`.
- **Keyboard parity & focus management:**
  - Every interactive element MUST be keyboard reachable (`button`/`a`, never clickable `div` without role/keydown).
  - Conflict-free shortcuts: `F1-F5` everywhere, `Alt+1..5` in standalone Console, `Alt+Shift+1..5` & `Alt+Shift+W/S` everywhere; `1..5` remains free for subtabs and Ask options.
  - Layered `Escape`: modal -> search filter -> horizontal depth step back.
- **Motion:** Honor `@media (prefers-reduced-motion: reduce)` by disabling spatial slide transitions.

## 6. Test-First Verification Checklist (Mandatory Before Merge)

Run and verify every item before signing off any Console or WebUI styling/UX change:

1. **Layer 1 fast checks:** `make web-check && make web-test` (`0` Svelte/TS errors, all store/component unit tests green).
2. **Layer 2 Playwright + `axe-core`:** `make web-e2e` passes green with **`0` critical `axe-core` violations** across `/ui/login` and all 5 primary views in both Light and Dark themes.
3. **Visual Screenshot Inspection:** Inspect generated PNGs in `build/e2e/screenshots/` across the full matrix:
   - `chat-half-dark.png`, `chat-half-light.png`, `chat-full-dark.png`, `chat-full-light.png`
   - `board-half-dark.png`, `board-full-dark.png`, `board-full-light.png`
   - `sessions-full-dark.png`, `host-full-dark.png`
   - Verify: calm 3-tier surface separation, subtle hairline dividers (no harsh neon/slate box outlines), zero text clipping or horizontal overflow at `960px`, crisp tabular alignment, and balanced Light + Dark readability.
4. **Layer 3 Real WebKitGTK 6.0 Console:** Run `make console-e2e` to confirm zero WebKitGTK rendering, auth, D-Bus, or preference-persistence regressions.
