---
version: 1
slug: "app-ui-index-html"
primary_target: "app/ui/index.html"
related_targets: []
---

# Operations Console (app/ui/index.html)

Scope: the single-page Triagent Operations Console. Mode: operate. Audience: portfolio reviewers first, on-call engineers second (PRODUCT.md). Job: start an investigation, watch the agent's path, decide on a proposed mutation, read the report. Constraints: dark, no build step, all current features kept, standard web controls. Build path: code-led.

## Direction contract

- **THESIS:** The console is a bedside observation chart for an incident: the agent's path is plotted mark by mark on a ruled grid, and escalation needs a signature. It refuses the generic dark SaaS timeline of glowing cards and cyan accents.
- **OWN-WORLD:** Graphite ground (#131517) with a raised chart sheet (#1a1d20), bone text (#e8e5de), hairline rules, ballpoint-ink blue (#86a9d6) for plotted marks and the primary action, amber (#e3a43f) reserved only for "human decision required", coral (#d9604c) for errors/blocked, sage (#7fb59a) for completed. Public Sans for the whole UI; JetBrains Mono only for IDs, args, hashes and timestamps. Square-ish 4px radius, no shadows except the popover.
- **STORY:** A reviewer lands, reads one sentence, presses "Run the INC-1001 demo", watches marks plot across guard → plan → research/diagnose, sees the approval row band amber and a sign-off box open, signs (approve/reject with a note), and reads the report. An engineer uses the rail to pick a ticket or paste an alert.
- **FIRST VIEWPORT:** Top bar (wordmark, one health dot with a popover, API key, Docs). Left rail 320px: composer, scenarios, recent. Work area: empty state = one sentence, two actions, and an unplotted chart showing the node rows; active = task header, the trajectory chart full-width, the sign-off box directly under the chart when paused, then report, then the event log and a Developer disclosure.
- **FORM:** Grounded direction 5 of 7 (hospital observation chart), seed:410b1da80a8db7ba. Raises: amber has one job (terminal-yellow); a pause stays lit until acted on (gate-board); three neutrals plus ink, hairlines only (centre-rail); while paused the sign-off box owns the work area (vertical-feed).
- **FINISH:** "unreviewed and undocumented is unfinished; this build ends with the finish review, the verdict, DESIGN.md, and every shipping raster carrying its provenance"

## Open decisions
None.
