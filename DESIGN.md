# Design system: Operations Console ("bedside chart")

The console is an observation chart for an incident: the agent's path is plotted mark by mark on a ruled grid, and escalation needs a signature. Source of truth for tokens is `app/ui/styles.css`.

## Color (dark only)
| Token | Value | Use |
|---|---|---|
| `--ground` / `--sheet` / `--well` | `#131517` / `#1a1d20` / `#212428` | page, panels, hover and selection |
| `--rule` / `--rule-strong` | `#2a2e32` / `#3a3f45` | hairlines, control borders |
| `--text` / `--text-2` / `--text-3` | `#e8e5de` / `#b4b1a9` / `#8f8c84` | text hierarchy |
| `--ink` | `#86a9d6` | plotted marks, primary action, focus |
| `--amber` | `#e3a43f` | **only** "a human decision is required" |
| `--coral` | `#e2806c` | blocked, rejected, errors |
| `--sage` | `#93c2a2` | completed, approved, healthy |

Severity tags use neutral text and weight, not coral.

## Type
Public Sans (UI) and JetBrains Mono (IDs, arguments, hashes, timestamps only), both self-hosted. Fixed rem scale: 0.75, 0.8125, 0.9375, 1.125, 1.375, 1.75.

## Shape and motion
4px spacing base; radius 4px (controls) and 6px (panels). Flat surfaces with hairlines; shadows only on popover, dialog and toast. Motion is 150–200ms ease-out and conveys state; `prefers-reduced-motion` is honoured.

## Components
- **Trajectory chart:** one row per graph node, one column per step. Filled dot = step, hollow = running, ringed = signed approval, amber = awaiting, cross = blocked or rejected.
- **Sign-off panel:** the only amber surface. Followed by the signed decision record.
- **Buttons:** primary (ink), secondary (outline), quiet, danger (coral outline).
- **Disclosure:** one chevron glyph everywhere.

## Don'ts
No glow, gradient text, icon-tile card grids, third-party CDN assets, or extra accent colours.
