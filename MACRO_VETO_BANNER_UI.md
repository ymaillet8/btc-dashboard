# Macro Veto Banner — UI Design Spec (v0.1)

## Placement
Inject between the master banner (line 358) and section 1 (line 360) in `dashboard_template.html`. Never inside the verdict headline — read-only rule.

## Layout
A single horizontal bar, full width, dark-mode using existing CSS variables (`--bg-secondary`, `--border`, `--text-primary`). Three zones left to right:

**Zone 1 — Regime pill (left, fixed width ~140px)**
- Large pill: `MACRO` label + regime word in caps.
- GREEN: `--accent-green` background, white text.
- AMBER: `--accent-amber` background, dark text.
- RED: `--accent-red` background, white text, subtle pulse animation (2s loop, opacity 0.7→1) so it can't be missed.
- Below the pill in 11px muted text: `as of HH:MM UTC` staleness badge. If any signal is past its age cap, badge turns amber with `STALE`.

**Zone 2 — Signal pills (center, flex row, gap 8px)**
- One pill per signal: YEN, BOJ, JGB, LIQ, NDX, DXY.
- Each pill: signal name + level indicator (dot). Dot colors: green (0), amber (1), red (2). DXY shows a gray `OFF` dot when unavailable.
- Pill background: `--bg-tertiary`. Hover tooltip shows the raw trigger reason (e.g., `USD/JPY 5d: -4.2%`) — no narrative, just the number that fired.
- Pills for `UNAVAILABLE` signals render at 40% opacity with a dashed border.

**Zone 3 — Score (right, fixed width ~80px)**
- The macro score as a fraction: `6/23` style, 14px bold.
- Color matches regime. Below it in 10px: `GREEN < 4 · AMBER ≥ 4 · RED ≥ 8` as a tiny legend, hidden on mobile.

## Mobile
Collapse to a single stacked row: regime pill on top, signal pills wrap, score right-aligned. Hide the legend text. Keep RED pulse.

## Accessibility
- `aria-label` on the bar: `Macro veto regime: AMBER. Six of twenty-three. Yen signal elevated.`
- RED regime adds `role="alert"` so screen readers announce it.

## What It Must NOT Do
- No clickable links inside the banner (the v0.2 news layer carries those).
- No explanatory prose. Numbers and colors only. The dashboard is a gauge, not a newspaper.
- No animation except the RED pulse.

## CSS Sketch
```css
.macro-veto-bar {
  display: flex; align-items: center; gap: 16px;
  background: var(--bg-secondary); border: 1px solid var(--border);
  border-radius: 8px; padding: 10px 16px; margin: 12px 0;
  font-family: var(--font-mono);
}
.macro-regime-pill { font-weight: 700; letter-spacing: 0.05em; border-radius: 999px; padding: 4px 14px; }
.macro-regime-pill.red { animation: pulse 2s infinite; }
@keyframes pulse { 0%, 100% { opacity: 0.7; } 50% { opacity: 1; } }
.macro-signal-pill { background: var(--bg-tertiary); border-radius: 6px; padding: 3px 10px; font-size: 12px; }
.macro-dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; margin-right: 4px; }
.macro-dot.l0 { background: var(--accent-green); }
.macro-dot.l1 { background: var(--accent-amber); }
.macro-dot.l2 { background: var(--accent-red); }
.macro-dot.off { background: #555; border: 1px dashed #777; }
```

## Status
- [x] Layout designed
- [x] RED pulse specified
- [x] Mobile collapse specified
- [ ] Claude implements in dashboard_template.html
- [ ] Verified against dark-mode CSS variables on live deploy
