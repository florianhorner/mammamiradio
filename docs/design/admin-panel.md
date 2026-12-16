# Admin Panel Standards
<!-- version: 1 | owner: @florianhorner -->

Every PR that modifies `mammamiradio/web/templates/admin.html` or `mammamiradio/web/templates/listener.html` must pass this checklist before merge. CI enforces acknowledgment of this section in the PR body.

## Protected UI elements

These have regressed in past refactors. Verify each protected element survives every HTML edit.

| Element | File | How to check |
|---|---|---|
| Token cost counter + split | `admin.html` Engine Room | Grep for `api_cost_estimate_usd` and `cost_breakdown`; verify the rendered Costs group shows the session total and category split |
| Play button blue state | `static/base.css` | `.play-btn.playing` uses `var(--ok)` (blue `#2563EB`), never `var(--sun2)` (golden) |
| Station name from localStorage | `static/listener.js` | JS reads `localStorage.getItem('stationName')`; admin panel writes it |
| Gold "Mi" accent | `admin.html`, `listener.html` | `<span class="mi">` present in `<h1>`, styled `color: var(--sun)` |
| Italian tricolor stripe | `admin.html` (`.tricolor-stripe`), `listener.html` (`.tricolor-band`) | tricolor div present below `<h1>` on each surface |

## Colorblind safety

Status must remain distinguishable for readers with red-green color-vision
differences. Use blue for success and connected states, with a shape or text label.

- **Never use green** for success, connected, or positive states
- Use **blue (`#2563EB` / `var(--ok)`)** for success/connected
- Pair all semantic colors with shape icons (checkmark, triangle, dot)
- Acceptable palette: blue, amber, red

## Design system

See `system.md` (sibling) for the full system. Admin panel must use:

- **Background:** espresso dark `#14110F` with warm gradient
- **Cards:** the shared lamplight card, `var(--lamp-soft), var(--card)` with the copper `--card-line` edge and `--shadow-card` (see `system.md` "Cards"). Tiles, rows and controls inside a card keep `--surface` (`#251E19`)
- **Accent:** golden sun `#F4D048` / `#ECCC30`
- **Text:** cream `#F5EDD8`
- **Fonts:** Playfair Display italic (display) · Outfit (body) · JetBrains Mono (technical)

## Information Architecture — Producer Desk

The admin panel is a **producer desk**: opening `/admin` answers two questions
fast — is the station alive and sounding right, and what plays next. Set-and-forget
config and debug never occupy the default view.

**Default view — desktop-pinned live console + tabbed work area.**

On desktop, the **live deck** (`.mmr-deck`, containing `.mmr-console` + `.mmr-tabbar`)
is pinned to the top and never scrolls away. It carries the whole live glance in
one block:

The deck has two backdrop states. At rest it paints none at all: the page
atmosphere (Sun Glow, grain, warm top gradient; see `system.md`) runs straight
through it, because at `scrollTop 0` there is nothing behind the deck to hide.
Once it pins, a 1px sentinel above it (`.mmr-deck-sentinel`, watched by
`initDeckPinned()`) adds `.is-pinned`, which arms the opaque `var(--bg)` fill
plus a soft drop shadow. The shadow is the affordance: without it a pinned deck
looks identical to an unpinned one and nothing tells the operator that content
is passing underneath.

The fill snaps on; only the shadow fades. `.mmr-tabbar` carries no background of
its own, so anything that cross-fades the fill lets the page scroll through the
tab row for the length of the fade. `transition` therefore names `box-shadow`
alone, and the resting shadow is the pinned geometry at zero alpha (`box-shadow`
does not interpolate from `none`).

A permanent opaque backdrop is the bug this replaced. A flat fill over the
warmest part of the atmosphere reads as a hard-edged rectangle. Do not
reintroduce one; `test_admin_mobile_invariants.py` asserts the deck is
transparent at rest.

`scroll-padding-top` is derived from the live deck height by the same function,
not hardcoded, because the console collapses and expands with `is-idle`. Without
it, tabbing into a scrolled panel parks the focused control underneath the deck.

On mobile (`<=768px`) the deck is `position: static` and scrolls away with the
page, so nothing passes underneath it. The sentinel still leaves the viewport
there, so `.is-pinned` can still be set; the phone block disarms the fill rather
than pairing the rule with a `min-width: 769px` twin. A 768/769 pair leaves
fractional viewport widths (routine under browser zoom) matching neither block,
and the deck pins at those widths with no fill.

- **Left:** now-playing (segment type `.status-chip`, title, artist, progress),
  Skip / Stop, the compact token cost counter, and two context-sensitive controls:
  Ban (songs only) and Keep this (voice segments only, plus a short grace after a
  break ends). There is no "session N" counter — that number meant nothing to an
  operator.
- **Right:** the four **air-next** triggers (Banter / Ad break / News flash / More
  chaos) and the live **In Produzione** "cooking now" feed (per-segment phase +
  label). This is the only place an operator sees work in flight, so it stays in
  view at all times. On wider screens the four triggers sit in a single horizontal
  row (`grid-template-columns: repeat(4,1fr)`); on ≤900px they wrap to two columns.

**Idle-state compact console.** When no segment is currently playing (`ns` is null
or `ns.type` is absent), the console carries the CSS class `is-idle`. It is baked
into the initial HTML markup so the page starts compact before the first status poll
lands; `updateNow()` removes it when a live segment is present and re-adds it
whenever the station goes idle again. In idle state `.mmr-air-title` shrinks to 16px
plain text (muted colour), `.mmr-air-artist` and `.mmr-air-progress` are hidden,
reducing the console height so the section tabs and Live Queue are reachable without
scrolling. When a segment arrives `is-idle` is removed and the console expands back
automatically. If `refreshFast()` throws, the catch block also removes `is-idle` so
a network error never leaves the console permanently compact.

Below the console, a **tab bar** swaps a single **work area** — one panel visible
at a time, choice persisted in `sessionStorage['adminTab']`:

0. **First Listen** (gated — visible only while required or showing its one-time success)
   — full onboarding takeover. After the success exit, the tab leaves the chrome; repair
   and replay live in **Motore → Setup** and the setup strip. Leaving a replay
   restores saved completion without stopping audio.
1. **Scaletta** (default tab after onboarding) — forward-only rundown of up to ~8 upcoming items,
   each with a compact relative label (`next` / `after` / `later`) + rough duration.
   Pending listener requests sit in a strip at the top and collapse when empty. No
   played history.
2. **Diretta** — `Modalità live` (Chaos/Festival/Super Italian toggles),
   `Azioni rapide` (fewer banter / fewer ads / reload / flag, plus a Lancia-red
   `Purge queue`), `Cadenza` (pacing sliders). The `Azioni immediate` triggers
   moved up into the console.
3. **Rotazione** — Hunt-first music library. Record Hunt is the sole primary
   steering control: it takes a plain-language direction, keeps the full rotation
   visible, highlights its favored picks, and leaves every row's `Next` action
   available. The current direction sits above the hunt input. Jamendo settings
   stay in Rotazione’s **Music source settings**, including when already working.
   Exact-record search is secondary. Source imports, shuffle, bans,
   and Clear pool sit in compact rows within **Library tools**; an empty pool
   offers only recovery sources that the current capabilities expose. Row
   checkboxes select songs to ban; the selection is keyed by artist/title and
   survives the 3s status poll (it used to be wiped on every rebuild).
4. **Conduttori** — host personality config. Active preset chips carry a checkmark
   shape cue alongside the gold fill (colorblind safety).
5. **Archivio** — two sections. Filterable segment history: search box + type
   chips (All/Music/Hosts/Ads/News) + time chips (Last hour/Today/All available),
   filter state persisted via sessionStorage (`mmr.admin.archivio.filters`).
   Below it, **Kept moments**: what the operator saved with Keep this, each row a
   play link plus a remove button. Fetched on arrival at the tab rather than on
   the 3s status poll, since it changes only when the operator keeps or removes
   one.
6. **Motore** (diagnostics) — `Status` (systems, runtime health, capabilities, HA
   context), `Costs` (token cost counter + cost split + segment counts — always visible),
   `Configuration` (AI Quality, On-Air Sound, and Transitions controls), and `Setup` (a
   collapsible `<details>` that auto-collapses when every readiness item is
   ready; shows an `All ready ✓` blue badge when collapsed).

Each panel carries exactly one header (Playfair title); the old per-drawer summary
plus inner-panel double header is gone. On narrow viewports the console stacks to
one column, the tab bar wraps into compact rows without exposing a horizontal
scrollbar, and the full upper deck scrolls away with the page so it cannot cover
the active panel.

**Destructive actions use a 5s undo toast** (`undoableToast` in
`static/admin.js`): the row is removed optimistically, the backend call is
deferred for the undo window, and Undo cancels it. Stack capped at 5 toasts.

**Labels are English-first operator copy, with Italian reserved for structural
section names and on-air flair** — independent of the super-italian toggle. This
mirrors the `MAMMAMIRADIO_SUPER_ITALIAN` OFF contract (English utility copy,
Italian headlines and station-feel words).

- **Italian (flair):** tab / section names (`Diretta`, `Scaletta`, `Rotazione`,
  `Conduttori`, `Motore`, `Archivio`), the `Regia` eyebrow, Diretta subgroup
  eyebrow labels (`Modalità live`, `Azioni rapide`, `Cadenza`), the console
  `In produzione` and `In onda` / `Fermo` on-air labels, and record-era chips
  on library rows when source metadata provides a year.
- **English (utility):** every button, tooltip, toast, form subhead, search
  state, empty state, status label, and helper line.
- Regression guard: `tests/web/test_admin_regia_polish.py::test_no_italian_utility_strings_remain`.

## Interaction standards

- The header's **Listener view** link opens `/listen` in the same tab. If the
  First Listen player is active, it uses the existing listener handoff so that
  player remains owned by the admin page. The link is not a play control.
- Once local listening is available, **This device** in the header reopens its
  player. **Hide player** (×) closes the panel while audio keeps playing; opening
  it also leaves playback unchanged. Dismissal survives refreshes within the
  same browser tab, separately for each station path. Starting a new sound check
  or recovering a failed listener handoff reveals the controls again.
- Minimum touch target: 44px on control buttons, filter chips/pills (`.filter-pill`), and section tabs (`.mmr-tab`). Compact status/mode/segment badge chips (`.status-chip`, `.btn-chip`) remain smaller — they are read-only indicators, not tap targets.
- Every destructive action (purge, stop, delete) must show a toast confirmation
- Sliders must update their visual track fill immediately on change
- Admin controls must show feedback within 300ms of user action (toast, state change, or loading indicator)
- **Accessibility structure:** the listener page exposes a `<main id="content">` landmark with a skip link, and its `<html lang>` follows the active copy register (it/en). Admin stays `lang="en"` because operator utility copy is English-first even when structural section names preserve Italian flair. A stopped session is baked into the first server paint (`body[data-stopped]` + `is-stopped` + paused waveform) so the page never flashes "live" before JS hydrates. Admin section tabs implement the ARIA tablist/tab/tabpanel pattern (roving focus, Left/Right/Home/End arrow-key navigation, `aria-selected`), and the brand wordmark is the page `<h1>`. Filter chips/pills (`.filter-pill`) and section tabs (`.mmr-tab`) meet the 44px minimum; compact badge chips (`.status-chip`, `.btn-chip`) are read-only indicators and stay smaller.

## QA requirement

Follow the [risk-scoped QA gates](../../CLAUDE.md#quality-gates) and record the
scope, results, any justified reuse, and any exemption in the PR's **QA Impact**
block.

## PR checklist (copy into PR body)

```
## Admin Panel Standards
- [ ] Token cost counter (`api_cost_estimate_usd`) and cost split (`cost_breakdown`) still visible in Engine Room
- [ ] Play button uses `var(--ok)` (blue) for playing state — not golden
- [ ] Station name reads from `localStorage.stationName`
- [ ] `<span class="mi">` present in `<h1>` in every modified HTML file
- [ ] Tricolor div present below `<h1>` in every modified HTML file (`.tricolor-stripe` on admin, `.tricolor-band` on listener)
- [ ] No green used for any success/connected state (colorblind safety)
- [ ] QA Impact records the required Player/Admin QA results, justified reuse, or why a surface is unaffected
```
