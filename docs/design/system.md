# Design System — Mamma Mi Radio

## Product Context
- **What this is:** AI-powered Italian radio station engine with live MP3 streaming, generated banter, and AI-generated ads
- **Who it's for:** Listeners (guests who tap a link) and operators (the person running the station from /admin)
- **Space/industry:** Internet radio, AI audio, Home Assistant add-ons
- **Project type:** Web app (listener player + admin dashboard)

## Aesthetic Direction
- **Direction:** Volare Refined — Italian warmth on a dark canvas
- **Decoration level:** Intentional — film grain texture, single amber glow source, golden accent borders on featured cards
- **Mood:** The sunset lives in the accents, not the background. Warm espresso-dark foundation with golden highlights and cream text. Not NTS cold-black, not a SaaS dashboard. A dimly lit Italian bar where the radio is already playing.
- **Reference sites:** NTS Radio (category standard for dark radio UI), SomaFM (functional dark), Radio Garden (immersive interaction)
- **Visual thesis:** Midnight espresso with golden light — the Volare sunset preserved in typography and accent color on a unified dark stage

## Typography
- **Display/Hero:** Playfair Display 700 italic — the soul of the brand. Station name, show titles, track names, any display text that communicates identity or music.
- **Body:** Outfit 400–600 — replaces Inter. Warmer geometric sans with more personality. UI controls, metadata, labels, body text.
- **UI/Labels:** Outfit 700 uppercase, 0.18em tracking — eyebrow labels, section headers
- **Data/Tables:** JetBrains Mono 400–500 — timestamps, bitrates, diagnostics, queue positions, operator-only technical readouts. Supports tabular-nums natively.
- **Code:** JetBrains Mono
- **Loading:**
  ```html
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Playfair+Display:ital,wght@0,400;0,600;0,700;1,400;1,700&family=Outfit:wght@300;400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">
  ```
- **Scale:**
  - Display: 36–52px (Playfair italic)
  - Title: 20–28px (Playfair)
  - Body: 14–15px (Outfit)
  - UI: 12–13px (Outfit 600)
  - Eyebrow: 9–10px (Outfit 700 uppercase, 0.18em tracking)
  - Mono: 11–13px (JetBrains Mono)
- **CSS custom properties:**
  ```css
  --font-display: 'Playfair Display', Georgia, serif;
  --font-body: 'Outfit', system-ui, -apple-system, sans-serif;
  --font-mono: 'JetBrains Mono', monospace;
  ```
- **Rule:** Playfair italic is the soul of the brand. Use it for any display text that communicates identity or music. Use Outfit for everything functional. Use JetBrains Mono for anything an engineer would read (bitrate, uptime, queue depth).

## Color

### Approach
Restrained — golden accent + warm neutrals. Color is rare and meaningful. The espresso-dark foundation makes every accent pop.

### CSS custom properties (`:root`)

> Core-palette mirror of `mammamiradio/web/static/tokens.css`, the source of
> truth (flag and illustration tokens live in their own sections below). If they
> differ, the file wins. `tests/web/test_design_tokens.py` fails if a token
> documented here is absent from `tokens.css`.
>
> In layout rules such as **Border radius**, name the token, never its value
> (tested for the radius line).
>
> New looks are drafted in the shared design system, and `design-system-tokens.json`
> is a copy of its tokens. A draft value is binding only once `tokens.css` carries
> it: change both files in the same PR. The same test fails when they differ;
> intended differences are listed there with a reason.

```css
:root {
  /* Espresso foundation — warm dark, not cold charcoal */
  --bg:            #14110F;   /* page background */
  --bg-elevated:   #1C1714;   /* raised surfaces, ticker bg */
  --surface:       #251E19;   /* admin tiles, rows and controls inside or beside a card — espresso Pi-baseline (PROTECTED, see CLAUDE.md) */
  --surface-hover: #2E2520;   /* interactive hover */
  --surface-strong:#362B25;   /* admin emphasized surface — espresso Pi-baseline (PROTECTED) */

  /* Card surfaces, "lamplight": one card for listener and admin, a warm dark
   * card lit by --lamp (listener) or --lamp-soft (admin). ~1.1:1 vs --bg, so the
   * copper --card-line and --shadow-card carry the separation. */
  --card:          #2A1C15;   /* listener cards, admin .a-panel / .a-station-card */
  --card-strong:   #33231A;   /* a step lighter than --card; no app surface uses it since the lamplight cards */
  --card-line:     rgba(180,120,80,0.42);  /* copper card edge */
  --card-track:    rgba(245,237,216,0.20);  /* progress track on a card */
  --card-control-line: rgba(245,237,216,0.45);  /* ghost button edge on a card */
  --shadow-card:   inset 0 1px 0 rgba(255,214,140,0.22), 0 16px 34px -18px rgba(0,0,0,0.95);  /* lit top edge + drop */
  --lamp:          radial-gradient(90% 240px at 10% -14%, rgba(232,160,48,0.24), rgba(232,160,48,0.07) 48%, rgba(232,160,48,0) 76%);  /* listener card light */
  --lamp-soft:     radial-gradient(90% 240px at 10% -14%, rgba(232,160,48,0.10), rgba(232,160,48,0.03) 48%, rgba(232,160,48,0) 76%);  /* admin card light */
  --dial-glow:     0 0 22px rgba(232,160,48,0.38);  /* radio dial while on air */

  /* Text hierarchy */
  --cream:         #F5EDD8;   /* primary text */
  --cream-dk:      #EADDC4;   /* secondary text */
  --text-secondary:#CBB9A6;   /* metadata, artists */
  --muted:         #9B8574;   /* tertiary, labels, timestamps */
  --muted-on-card: #A8927F;   /* --muted inside lit admin cards (4.6:1 at the lamp) */
  --news-on-card:  #E67A45;   /* --news inside lit admin cards (4.7:1 at the lamp) */

  /* Brand accents — the sunset lives here */
  --sun:           #F4D048;   /* brightest gold — live dot, play button */
  --sun2:          #ECCC30;   /* primary accent — buttons, active borders, eyebrow labels */
  --accent-warm:   #E8A030;   /* warm amber — secondary accent */

  /* Lancia red — interactive/dial/danger */
  --lancia:        #A02018;
  --lancia2:       #B82C20;

  /* Semantic (never change these) */
  --ok:            #2563EB;   /* success / connected / playing — BLUE, never green (colorblind) */
  --ok-text:       #60A5FA;   /* readable blue labels on dark surfaces — fills stay --ok */
  --error:         #c44a4a;
  --warning:       #D97706;
  --news:          #e07038;   /* news_flash segment type — warm orange, distinct from warning amber */
  --seg-ad:        var(--accent-warm);  /* ad segment type — warm amber, deliberately NOT --warning (degraded) */
  --seg-music:     #2563EB;   /* music segment type — blue, a DEDICATED token (never an alias of --ok) so the OK/connected status blue and a music badge stay decoupled */
  --seg-music-text:#60A5FA;   /* music segment labels on dark surfaces */
  --seg-banter:    #F4D048;   /* banter segment type — one gold, a DEDICATED token (never --sun/--sun2) so accent gold and a banter badge stay decoupled */

  /* Structural */
  --line:          rgba(245,237,216,0.10);  /* admin dividers, panel borders — kept subtle */
  --line-strong:   rgba(245,237,216,0.16);  /* admin emphasized borders — espresso Pi-baseline (PROTECTED). Listener cards use the brighter --card-line token — never raise this. */
  --shadow:        #0E0C0A;   /* deepest dark — FM dial interior, heavy shadows */

  /* Motion — track-title content swap only; NOT --transition-slow (320ms reads clipped, needs read-time) */
  --transition-track: 600ms cubic-bezier(0.16, 1, 0.3, 1);
}
```

**Segment-type colours are a dedicated, decoupled palette.** Every segment type
(`music`, `banter`, `ad`, `news_flash`) colours from its own `--seg-*` / `--news`
token, never from a semantic (`--ok`, `--warning`, `--error`) or accent (`--sun`,
`--sun2`) token. This keeps one colour from meaning two things: `--ok` blue stays
"OK / connected / playing" while `--seg-music` blue means "music segment"; accent
gold stays an active/border accent while `--seg-banter` gold means "banter". Colour
is never the only channel — each segment also carries its type label text
(colorblind safety). Guarded by `tests/web/test_design_tokens.py`.

**Legibility floor: 9px.** No admin label renders below the 9–10px eyebrow floor
(above). The producer desk is dense, but sub-9px uppercase text stops rendering
clearly — also guarded by `test_design_tokens.py`.

### Background gradient
```css
html {
  background:
    url("data:image/svg+xml,...grain...") repeat,
    linear-gradient(180deg, #1E1610 0%, #14110F 12%, #14110F 100%);
}
```
A subtle warm-to-dark gradient at the very top — the last trace of sunset at the horizon. The grain texture (0.04 opacity) adds material feel without noise.

### Sun Glow
```css
html {
  background:
    radial-gradient(400px 400px at 88% 14%, rgba(244,208,72,0.10), transparent 70%),
    linear-gradient(180deg, #1E1610 0%, #14110F 12%, var(--bg) 100%);
}
```
Single light source, upper-right. Keep it in the normal page background; do
not use fixed body pseudo-elements for the atmosphere because they can bleed
through rounded translucent surfaces during scroll/compositing.

### Dark mode
This IS dark mode. There is no light mode. Both listener and admin pages use this palette.

## Spacing
- **Base unit:** 4px
- **Density:** Comfortable (listener), Compact (admin)
- **Scale:** 2xs(2) xs(4) sm(8) md(16) lg(24) xl(32) 2xl(48) 3xl(64)

## Layout
- **Approach:** Grid-disciplined — single column (listener), multi-column (admin)
- **Grid:** Listener: single column, 640px max. Admin: 2-3 column grid, same max-width
- **Max content width:** 640px (listener), 960px (admin)
- **Border radius:** `--radius-sm`, `--radius-md`, `--radius-lg`, `--radius-xl`, `--radius-full` (badges, play button). Values live in `tokens.css` only.
- **Unified shell:** Listener and admin share the same chrome, palette, and component library. The difference is information density, not visual language. Walking from listener to admin should feel like walking from the lounge to the control room.

## Motion

### Waveform — canonical, two variants, four states

Golden bars bouncing independently. Each bar has randomized target height, duration, and delay. The lack of sync is what makes it organic. **One component, two variants, four states. Used in all surfaces.** (Before consolidation there were four divergent waveforms across listener, dashboard, admin sidebar, and admin now-playing. This spec replaces all of them.)

**Variants:**
- `.waveform.hero` — large and dramatic. Used for the "tuning in / waiting for a listener" moment. Rounded pill bars (`border-radius: 999px`), 4px wide, 56px tall, breathes with height + opacity together.
- `.waveform.strip` — compact and unobtrusive. Used in now-playing strips during playback. Rectangular bars (`border-radius: 2px`), 3px wide, 24px tall.

**States (driven by classes / attrs):**
- **tuning / default** — active animation. Hero variant uses this on page load before first audio event.
- **playing** — same animation, strip variant swap. JS switches variant when `firstDataReceived` fires.
- **`.paused`** — `animation-play-state: paused`. Frozen mid-pose. Triggered by `togglePlay()` / `pause`.
- **`body[data-stopped="true"]`** — frozen AND faded to 40% opacity. Triggered by `session_stopped`; quiets the whole page while the operator has paused the station.

**CSS (lives in `static/base.css`):**

```css
.waveform {
  display: flex;
  align-items: flex-end;
  transition: opacity 0.3s ease;
}
.waveform-bar {
  background: var(--sun);
  animation: waveform-pulse var(--d, 0.8s) ease-in-out infinite alternate;
  animation-delay: var(--dl, 0s);
}

.waveform.hero {
  gap: 6px;
  height: 56px;
}
.waveform.hero .waveform-bar {
  width: 4px;
  border-radius: 999px;
  opacity: 0.42;
}

.waveform.strip {
  gap: 3px;
  height: 24px;
  align-items: center;
}
.waveform.strip .waveform-bar {
  width: 3px;
  border-radius: 2px;
  opacity: 0.45;
}

.waveform.paused .waveform-bar,
body[data-stopped="true"] .waveform .waveform-bar {
  animation-play-state: paused;
}
body[data-stopped="true"] .waveform { opacity: 0.4; }

@keyframes waveform-pulse {
  from { height: 4px;  opacity: 0.35; }
  to   { height: var(--h, 24px); opacity: 0.92; }
}
```

**JS (lives in `static/waveform.js`) — initializer + state toggle:**

```js
// Usage:
//   <div class="waveform" data-variant="hero"></div>
//   initWaveform(el)  // fills with 24 or 36 bars depending on variant
function initWaveform(el) {
  const variant = el.dataset.variant === 'hero' ? 'hero' : 'strip';
  el.classList.add('waveform', variant);
  const barCount = variant === 'hero' ? 24 : 36;
  const maxHeight = variant === 'hero' ? 56 : 22;
  for (let i = 0; i < barCount; i++) {
    const bar = document.createElement('div');
    bar.className = 'waveform-bar';
    const h = 6 + Math.random() * (maxHeight - 6);
    const d = (0.45 + Math.random() * 0.85).toFixed(2);
    const dl = (Math.random() * 0.7).toFixed(2);
    bar.style.setProperty('--h', h + 'px');
    bar.style.setProperty('--d', d + 's');
    bar.style.setProperty('--dl', dl + 's');
    el.appendChild(bar);
  }
}

function setWaveformPaused(el, paused) {
  el.classList.toggle('paused', paused);
}

function setWaveformVariant(el, variant) {
  el.classList.remove('hero', 'strip');
  el.classList.add(variant);
  el.dataset.variant = variant;
  // Re-init for correct bar count + height
  el.innerHTML = '';
  initWaveform(el);
}

// Auto-init on DOMContentLoaded
document.addEventListener('DOMContentLoaded', () => {
  document.querySelectorAll('.waveform:empty').forEach(initWaveform);
});
```

**Per-surface use:**
- Listener hero (`/`, first-load tuning-in): `<div class="waveform" data-variant="hero"></div>`
- Listener now-playing strip (after first audio): swap to `strip` via `setWaveformVariant`
- Admin sidebar "waiting for a listener" mini-slot: `data-variant="hero"` (dramatic but small surface — relies on height cap via sidebar container)
- Admin now-playing strip: `data-variant="strip"`

**Migration note:** deletes `.launch-waveform`, `.equalizer`, `.sw-bar` / `.sidebar-waveform`, `.pw-bar`, and the legacy `.wb` class. All per-surface waveforms collapse into this one component.

### Ticker scroll
32 seconds for full loop. Slow, ambient, hypnotic. Playfair Display italic text.
```css
.ticker { animation: ticker-scroll 32s linear infinite; }
```
Mask-image fade at 6% both edges for soft appearance/disappearance.

### Dial seeking
Organic momentum-based drift with overshoot-and-settle locking. Keep the wobble.

### Radio dial: on air and paused
While the station plays, the hero radio's dial glows (`--dial-glow`), the frequency turns warm and the sound waves beside the radio show. Paused, all of it fades over 600ms: the waves disappear completely, the colour strip drops to 28%, and the frequency and "FM" label stay at 72% and 75% so they remain readable. The glow is a second signal next to the "In Onda" pill, never the only one.

### Transitions
- Easing: enter(ease-out) exit(ease-in) move(ease-in-out)
- Duration: micro(50-100ms) short(150ms) medium(250ms) long(400ms)
- Track title change: rolls up from below on a real change (`--transition-track`, `.tt-track-roll` / `tt-roll-up`), gated so it never replays on an unchanged re-render (see Decisions Log).

### Teatro del Movimento — additional motion patterns
Named `tt-*` keyframes added alongside the track-title roll, same pass:
- **Page entrance** (`tt-wake`, listener bands) — one-shot fade + rise on page load, staggered ~60ms per band. 700ms — an intentional exception to the 400ms "long" ceiling above; see Decisions Log.
- **Play-button pulse** (`tt-ripple`/`tt-thump`, `.mmr-play-btn.playing`) — expanding ring + icon thump while playing, 1.4s ease-out/ease-in-out loop, matching the existing loop-duration convention (`mmr-speaker-pulse`, `status-pulse`, `live-pulse` are all 1.4s).
- **Admin recap typewriter** (`tt-typing`/`tt-caret-blink`, admin Diretta "last break") — ~55ms/char with a punctuation pause, diff-guarded against the 3s poll so it only types on genuine new content.
- **Dedica send** (`tt-stamp-press`/`tt-card-lift`, listener dedica form, success path only) — stamp press (`--transition-slow`, 320ms) then the whole card lifts and fades (1.4s ease-in, 320ms delay — ~1.72s total). Also an intentional exception to the duration scale; see Decisions Log. 429/failure responses skip this and just crossfade.
- **Producer-desk polish** (`tt-tick-pop`, all three feature-toggle switches; `tt-thumb-glow`/`.tt-settling`, host preset sliders) — checkmark pop-in on toggle-on; a brief glow on preset-applied slider snaps only, never on raw drag.

All of the above collapse under `prefers-reduced-motion` (paired CSS `animation:none` overrides, plus a JS-level `matchMedia` gate for the two patterns whose completion a script waits on — the typewriter and the dedica send sequence).

## Components

### Cards
Listener and admin share one card: `background: var(--lamp), var(--card)` with `border: 1px solid var(--card-line)` and `box-shadow: var(--shadow-card)`. Admin panels (`.a-panel`, `.a-station-card`) use `var(--lamp-soft)` instead of `var(--lamp)` because they hold small text. The lamp gradient sits on an opaque `--card`; never semi-transparent. `--surface` (#251E19) stays for what sits inside or beside a card. Before/after: `docs/design/before-after/listener-lamplight.png` (listener) and `admin-lamplight.png` (admin cards and segment icons).
```css
.card {
  background: var(--lamp), var(--card);   /* admin panels: var(--lamp-soft), var(--card) */
  border: 1px solid var(--card-line);
  box-shadow: var(--shadow-card);
  border-radius: var(--radius-lg);
  padding: 20px;
}
```

**Primary card** (now-playing) gets a golden top accent:
```css
.card.primary {
  border-top: 2px solid rgba(236,204,48,0.4);
}
.card.primary::before {
  content: ''; position: absolute; top: -1px; left: 24px; right: 24px; height: 2px;
  background: linear-gradient(90deg, transparent, rgba(244,208,72,0.6), transparent);
}
.card.primary::after {
  content: ''; position: absolute; top: 0; left: 0; bottom: 0; width: 3px;
  border-radius: 8px 0 0 8px;
  background: linear-gradient(180deg, var(--sun2) 0%, rgba(236,204,48,0.1) 100%);
}
```

### Connect CTA (cream contrast card)
The **only** light-background element. Breaks the dark card pattern deliberately for visual hierarchy.
```css
.connect-cta {
  background: var(--cream);
  border-left: 4px solid var(--sun);
  border-radius: 10px;
  padding: 16px 20px;
}
```
- Headline: Playfair Display 17px bold italic, dark text
- Subtitle: Outfit 11px, `rgba(20,17,15,0.55)`
- Hidden when station is fully configured

### Buttons
Primary (golden): `background: var(--sun2); color: var(--bg); box-shadow: 0 2px 12px rgba(236,204,48,0.3)`
Ghost: `background: rgba(245,237,216,0.08); border: 1px solid rgba(245,237,216,0.2); color: rgba(245,237,216,0.7)`
Never red buttons for primary actions.

### Play button
Golden with three-layer glow. Blue when playing.
```css
.play-btn {
  width: 48px; height: 48px; border-radius: 50%;
  background: var(--sun2); color: var(--bg);
  box-shadow: 0 4px 20px rgba(236,204,48,0.4),
              0 0 0 6px rgba(236,204,48,0.08),
              0 0 28px rgba(236,204,48,0.15);
}
.play-btn.playing {
  background: var(--ok); color: #fff;
  box-shadow: 0 4px 20px rgba(37,99,235,0.4), 0 0 0 6px rgba(37,99,235,0.08);
}
```

### Status system — canonical, 5 states × 3 visual forms

**One status system. Five states. Three visual forms.** Every state declaration pairs color with a unique SHAPE — color alone is never sufficient. Status accessibility rules: `--ok` is blue, never green; `--warning` is amber, not orange; `--error` is red with ✗ shape.

Lives in `static/base.css`. Replaces the ad-hoc Engine Room green-button-vs-blue-check inconsistency, the admin sidebar `.pipeline-dot` class family, and any per-surface status chips.

**The 5 states:**

| State | Color | Shape | Meaning |
|-------|-------|-------|---------|
| `ready` | `--ok` (blue #2563EB) | ✓ | Active and healthy. Default "working correctly." |
| `working` | `--sun` (gold) | pulsing ● | Transient busy state (banter generating, track downloading). Not a long-term display. |
| `degraded` | `--warning` (amber) | △ | **Operator-honesty case (v2.10.6).** Functioning, but on fallback. "Anthropic key configured, auth suspended, OpenAI taking calls." |
| `blocked` | `--error` (red) | ✗ | Failed. Not functioning. Needs attention. |
| `idle` | `--muted` (gray) | ○ | Not running, not failed. Waiting or off. |

**Rationale for the 5:** Before this spec, the project's status UI conflated "ready" and "degraded". A "degraded" state distinct from "ready" makes the operator-honesty principle mechanically visible: if the UI says ✓, the thing is actually ready. If it's on fallback, you see △.

**The 3 visual forms (same states, different density):**

1. **`.status-chip`** — full chip with label. Used in Engine Room rows, admin card headers. ~10-12px label, rounded pill, bordered.
2. **`.status-dot`** — compact pill with icon + short label. Used in producer-desk header chips and zone status lines. ~9-10px label.
3. **`.status-inline`** — icon only, no pill. Used inline next to text (queue-source tags, log entries).

**CSS:**

```css
/* Base (shared across all three forms) */
.status-chip, .status-dot {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-weight: 600;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  padding: 4px 10px;
  border-radius: 20px;
  border: 1px solid currentColor;
  background: color-mix(in srgb, currentColor 8%, transparent);
}
.status-chip { font-size: 10px; }
.status-dot  { font-size: 9px; padding: 3px 8px; }

.status-chip::before {
  font-weight: 700;
  font-size: 0.95em;
  line-height: 1;
}
.status-dot > .dot {
  width: 6px; height: 6px; border-radius: 50%;
  background: currentColor;
  display: inline-block;
}
.status-inline {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 0.9em;
}
.status-inline::before { font-weight: 700; }

/* State: ready */
.status-chip.ready,
.status-inline.ready       { color: var(--ok-text); }
.status-dot.ready          { color: var(--ok); }
.status-chip.ready::before,
.status-inline.ready::before { content: "\2713"; }       /* ✓ */

/* State: working */
.status-chip.working,
.status-dot.working,
.status-inline.working     { color: var(--sun); }
.status-chip.working::before,
.status-inline.working::before { content: "\25CF"; animation: status-pulse 1.4s ease-in-out infinite; } /* ● */
.status-dot.working > .dot   { animation: status-pulse 1.4s ease-in-out infinite; }

/* State: degraded (operator-honesty fallback) */
.status-chip.degraded,
.status-dot.degraded,
.status-inline.degraded    { color: var(--warning); }
.status-chip.degraded::before,
.status-inline.degraded::before { content: "\25B3"; }    /* △ */
.status-dot.degraded > .dot { border-radius: 0; width: 0; height: 0;
  border-left: 4px solid transparent; border-right: 4px solid transparent;
  border-bottom: 7px solid currentColor; background: transparent; }

/* State: blocked */
.status-chip.blocked,
.status-dot.blocked,
.status-inline.blocked     { color: var(--error); }
.status-chip.blocked::before,
.status-inline.blocked::before { content: "\2717"; }     /* ✗ */

/* State: idle */
.status-chip.idle,
.status-dot.idle,
.status-inline.idle        { color: var(--muted); }
.status-chip.idle::before,
.status-inline.idle::before { content: "\25CB"; }        /* ○ */

@keyframes status-pulse {
  0%, 100% { opacity: 0.4; }
  50%      { opacity: 1; }
}
```

**Usage examples:**

```html
<!-- Engine Room row -->
<span class="status-chip ready">AI Writing</span>
<span class="status-chip ready">Music Sources</span>
<span class="status-chip degraded">AI Fallback</span>
<span class="status-chip blocked">HA Disconnected</span>

<!-- Producer desk header chips -->
<span class="status-dot ready"><span class="dot"></span>AI</span>
<span class="status-dot degraded"><span class="dot"></span>AI Fallback</span>
<span class="status-dot idle"><span class="dot"></span>HA</span>

<!-- Inline (queue log) -->
<li>Banter generated <span class="status-inline ready">ok</span></li>
<li>Ad generation <span class="status-inline working">running</span></li>
```

**Accessibility:**
- Every status element MUST carry an accessible name that identifies both the
  subject and its human-readable condition; color+shape is for sighted users,
  while the accessible name carries the same meaning for screen readers.
  Technical admin statuses use `<label>: status <state>`. First Listen source
  previews are the deliberate plain-language exception: they use
  `<source>: <visible label>` and a matching tooltip, never the internal
  `idle`/`degraded` readiness vocabulary.
- `.status-chip.working` animation respects `prefers-reduced-motion`; pulse disables, color+shape communicates the state.

**Migration map — what gets replaced when we implement:**

| Current | → | New |
|---------|---|-----|
| Engine Room "AI writing ready" green button | → | `.status-chip.ready AI Writing` |
| Engine Room "Music Sources ready" blue+check | → | `.status-chip.ready Music Sources` |
| Admin `.pipeline-dot .dot.ok` (current: `#2563EB`) | → | `.status-dot.ready` |
| Admin `.pipeline-dot .dot.warn` with `▲` | → | `.status-dot.degraded` |
| Admin `.pipeline-dot .tri` + "No AI" | → | `.status-dot.blocked No AI` or `.status-dot.idle AI Off` |
| `.badge-ok / .badge-live / .badge-warn / .badge-err` (legacy) | → | `.status-chip.ready / .working / .degraded / .blocked` |
| Ad-hoc `<span class="dot ok">` colored circles | → | `.status-inline.<state>` |

The legacy `.badge-*` classes stay temporarily as aliases to the new `.status-chip.<state>` during migration. After migration completes, delete the `.badge-*` classes.

### Inputs
Dark interior, cream text, golden focus ring.
```css
.input {
  background: rgba(20,17,15,0.6);
  border: 1px solid var(--line-strong);
  color: var(--cream);
}
.input:focus { border-color: rgba(236,204,48,0.5); }
```

### Eyebrow labels
```css
.eyebrow {
  font-family: var(--font-body);
  font-size: 9px; font-weight: 700;
  letter-spacing: 0.18em; text-transform: uppercase;
  color: var(--sun2);   /* golden for music sections */
  /* or: 10px / 0.12em / muted for dense admin structural labels */
}
```

### Section divider labels — canonical

When dividing a single card (`.a-panel`, `.mmr-about-card`, etc.) into multiple
subsections, use a **quiet structural eyebrow with a thin neutral underline**.
Reserve bright gold for active/accent states and primary titles; nested gold
labels flatten the hierarchy (`Status` and `Systems` start reading as peers).

```css
.card-label,            /* admin: subsection inside .a-panel */
.setup-subhead {        /* admin: subsection inside the setup card */
  font-family: var(--font-mono);
  font-size: 10px; font-weight: 700;
  letter-spacing: 0.12em; line-height: 1.35; text-transform: uppercase;
  color: var(--muted);
  margin: 0 0 12px;
  padding-bottom: 7px;
  border-bottom: 1px solid rgba(245, 237, 216, 0.10);
}
```

**When to use:** dividing a single card into ≥2 named subsections (e.g. Motore
panel → Sistemi / Runtime / Capacità / Configurazione). Each subsection gets
one label.

**Motore utility labels:** inside `#drawer-diagnostics`, `.card-label` and
`.ttl-eyebrow` use Outfit (`--font-body`) with `0.18em` tracking, retaining each
selector's existing size, weight, and color. Only `.card-label` has the divider
treatment above; `.ttl-eyebrow` remains unlined. The restart action
and its settings reassurance share a wrapping row with 13px Outfit copy and
24px separation before Pipeline. Technical readouts keep JetBrains Mono;
the Motore heading keeps Playfair italic.

**When NOT to use:**
- Card-level eyebrow above the card's `<h2>` (use `.ttl-eyebrow` — no
  underline, it's part of the title block, not a divider).
- Status pill, badge, or inline tag (those are unrelated patterns).
- **Listener cards** (`.mmr-schedule`, `.mmr-dedica`, `.mmr-about-card`).
  Each listener card is a single-purpose composition — there are no named
  sub-sections to divide. Adding the gold rule there would introduce
  ornament without structural cause. The pattern is admin-only by design.

**Rationale:** body text inside admin cards (`--cream-dk` mono) and the
warm-brown surface (`--surface`) sit close in luminance. A subtle neutral rule
gives dense diagnostic groups a structural anchor without turning every nested
label into a bright accent. Bright gold is reserved for active states, live
production, primary accents, and brand moments.

### "In produzione" feed — canonical (admin Scaletta)

The admin Scaletta panel shows a live production feed above the queue table, so the
operator can see backstage work in progress instead of a static list. It is composed
entirely from existing canonical components — no new vocabulary:

- **Section label:** `.card-label` "In produzione" — an Italian *structural* label,
  consistent with Scaletta / Regia / Rotazione. (Italian is reserved for structural
  names; see "Language scope".)
- **Current line:** `.status-inline.working` (gold pulsing ●, icon-only) + a
  `.segment-inline` badge (music=blue, banter=gold, ad=warm-amber, news=orange) + an
  **English** status line + elapsed seconds in JetBrains Mono. Example:
  `● [AD] Writing the Velocino spot · 8s`.
- **Recent trail:** the last ≤3 finished phases, faded, with `.status-inline.ready`
  (✓) for success or `.status-inline.blocked` (✗) for a failed attempt (operator
  honesty). No timestamps.
- **Idle:** the feed hides entirely when nothing is generating and the trail is empty —
  never a dead box.
- **Update delayed:** when an authoritative `/status` poll fails, or when its
  production block cannot be rendered safely, the panel must stop claiming the frozen
  backstage work is current. It swaps the section label to
  `In produzione · update delayed`, removes the stale production rows, and shows a
  `.status-inline.working` line reading **Status update delayed** with the recovery
  sentence *"Can't update this panel right now. We'll keep trying automatically."* It
  never says the station audio stopped — only this panel is behind. A **Try again now**
  button (`.prod-retry`, ≥44px touch target, stacked below the message on narrow
  screens) reuses the existing `refreshFast()` poll, reports a busy state while it runs,
  and stays available while the station is paused. A persistent, initially empty polite
  atomic status (`role="status"`) announces the unavailable state once **on entry**, not
  on every subsequent automatic polling failure. A successful automatic or manual poll
  clears that announcement and restores the normal feed.

**Hard rules learned here (do not regress):** status lines are **English utility copy**
(`Writing` / `Voicing` / `Finding`), never engineer acronyms (`LLM` / `TTS` / `YTDL`)
and never Italian dynamic copy — those break the illusion and the localization rule.
The NEXT queue row uses a subtle gold tint (`rgba(244,208,72,0.06)`) + 3px gold left
inset, never a solid-gold fill (no light card backgrounds). Data: admin `/status` only,
under the `production` key — never the listener `/public-status`.

## Listener site composition — canonical

The listener surface (served at `/` and `/listen`) is a radio station website, not a player widget. Five-band vertical composition, designed for desktop first (1440px), scales down gracefully. Interaction and state rules for these pages live in [listener-contract.md](listener-contract.md).

**Ordering is normative. Each band can be edited independently, but the order and presence of all five cannot.**

### 1. Tricolor + Nav
- 3px tricolor band flush to page top (`--flag-green` `#009246` / `--flag-white` `#F5EFE6` / `--flag-red` `#CE2B37`, equal thirds).
- Sticky nav below: `backdrop-filter: blur(12px)` on `rgba(20,17,15,0.85)` background, 1px bottom border in `--line`.
- Layout: `[logo + station name] [center nav links] [primary CTA pill]`.
- Logo: 38px gold gradient circle with italic "M" + Lancia-red "i", paired with `<h1>Mamma <span class="mi">Mi</span> Radio</h1>` in Playfair italic 24pt.
- Nav links: "In Onda / Palinsesto / Dediche / About" in Outfit 13pt, active state `--sun`.
- CTA: golden pill "Ascolta Ora" with chevron. Distinct from the small play button in the now-playing strip — this is the invitation to restart, that is playback control.

### 2. Now-playing strip (persistent band below nav)
- Layout: `[ON AIR chip] [track · artist] [progress bar with time codes] [prev/play/next controls]`.
- ON AIR chip: Lancia red background, cream dot, uppercase letter-spaced "On Air" label.
- Track in Playfair italic 16pt, artist in Outfit 13pt muted.
- Progress bar: 3px track in `rgba(245,237,216,0.12)`, fill in `--sun`, time codes in JetBrains Mono 11pt.
- Play button: 36px gold pill matching `.play-btn` spec.
- Persistent — same strip, same state, same position on every listener page.

### 3. Hero (2-column grid)
- Grid: `1.1fr 1fr`, min-height 540px. No padding between columns; the two sides meet edge-to-edge.
- **Left column** (copy): padding `72px 32px 72px 64px`. Vertical stack:
  1. Eyebrow kicker "In Diretta · 96,7 FM · Milano" — Outfit 11pt uppercase letter-spaced `0.28em`, gold, with a 32px gold rule prefix.
  2. Headline in Playfair Display italic, `font-size: 72px; line-height: 0.98`. Color-accented word pattern: `<span class="accent">italiana</span>` in `--sun`. The accent-word doubles as a brand signature parallel to Gold-Mi.
  3. Subcopy in Playfair italic 17pt, 48ch max-width, `rgba(245,237,216,0.65)`.
  4. Action pair: primary golden pill "Ascolta Ora" + ghost border "Il Palinsesto".
  5. Stats row (3 cells): Playfair italic 28pt number + Outfit 10pt uppercase letter-spaced label. Separated from above by a `--line` top border with 24px padding.
- **Right column** (image + widget): aspect-filled hero image. Until AI scene is available, sepia-warm gradient placeholder. Edge-gradient mask to `--bg` on both sides so the image reads as inset, not edge-to-edge.
- **Dial widget overlay**: absolutely positioned bottom-right, 28px inset from corner, 340px wide. Compact version of the FM tuning dial — frequency readout, signal bars, band with needle locked at 96.7. On first-page-load does the tuning-in animation; after signal-lock settles to static ambient state. Radio metaphor preserved without dominating.

### 4. Palinsesto
- Section head: "Stasera in Onda" in Playfair italic 34pt + right-aligned dateline in Outfit 12pt uppercase.
- One lamplight card (`.mmr-schedule`, see Cards) holding an ordered list, one row per segment: time, title with byline, and the segment kind.
- Row grid: `80px 1fr auto`. Time in JetBrains Mono in `--sun`; title in Playfair italic 17pt; byline in Outfit 12pt `--text-secondary`.
- Kind: a Lucide icon plus the segment's name in the listener's language (for example Music, Banter, Sponsored, News), 10pt uppercase, in the segment colour (`--seg-music-text`, `--seg-banter`, `--seg-ad`, `--news`). Below 400px wide the icon shrinks to 14px and the gap to 5px so both fit.
- The NOW row gets a faint gold wash and a 2px `--sun2` left edge; the NEXT row a faint blue wash.
- Source of truth: the producer queue (`/status` upcoming array). Real data from the stream, rendered in the role-play frame.

### 5. Dediche & Saluti
- Section head: "Dediche & Saluti" Playfair italic 34pt + right-aligned "Dai nostri ascoltatori" Outfit 12pt uppercase.
- Grid: `1.6fr 1fr` — quote stack on left, form sidecar on right.
- **Pull-quote card** (stack):
  - The lamplight card (see Cards), 12px rounded.
  - Large Playfair italic quote glyph `"` absolutely positioned top-left, 84pt gold at 30% opacity.
  - Quote text: Playfair italic 20pt, tight leading 1.5.
  - First letter dropcap: Playfair 900 italic 68pt, Lancia red, float-left with margin adjustment.
  - Meta line (bottom, above a `--line` top border): `<strong>Name</strong>` (gold uppercase letter-spaced) · city · "letta in onda alle HH:MM" · right-aligned date in JetBrains Mono.
- **Form sidecar**:
  - Same surface treatment as pull-quote but with `border-top: 2px solid var(--sun2)` accent.
  - Stack: eyebrow "Manda un Saluto" + Playfair italic title "La tua voce, in diretta." + Outfit 14pt description + name input + message textarea + golden "Manda al DJ ▶" submit.
- Closes the loop: listener submits a message → host reads it on-air → it appears in this section with the "letta in onda alle HH:MM" annotation. This is the operator-honesty payoff on the listener side (what you said got heard, and here is the time).

### 6. Ticker + 7. Footer
- Ticker: already specified in Motion section. Italian local color scroll.
- Footer: 28px padding 64px horizontal, three cells: left "Mamma Mi Radio · 96,7 FM Milano · dal 1987" · center mini tricolor 90px wide 3px tall · right "Produced by AI · written in Italia". Outfit 12pt, 40% opacity cream.

### Accent-word pattern (reusable)

The Gold-Mi rule extends. Any Playfair italic heading of 28pt+ may use a single accent-word in `--sun` for brand signature. Examples: `La notte è <span class="accent">italiana</span>`, `L'anima <span class="accent">della vera Italia</span>`. One accent-word per heading, always the emotional anchor of the phrase, always `--sun` (or `--lancia` if the phrase warrants physical-instrument energy — rare, use sparingly). Never more than one accent word per heading.

## Language scope — Super Italian Mode

The station has two language modes, set by the operator (admin Engine Room → "Super Italian Mode" toggle, or `MAMMAMIRADIO_SUPER_ITALIAN` env var). It is a **personality dial**, not a translation toggle: it changes listener copy and AI host behavior. The admin stays English-first in both modes.

| | Super Italian (ON) | Default Reduced Italian (OFF) |
|---|---|---|
| Listener UI — headlines, section names, brand idioms (`Stasera in onda`, `Palinsesto`, `Dediche & Saluti`, `Mi`, tricolor) | Italian | Italian (always) |
| Listener UI — buttons, form placeholders, body labels (`Listen Now`, `Tracks in Rotation`, `Your name`) | Italian | English |
| Listener UI — JS dynamic labels (`now`, `min ago`, `Music`, `Banter`) | Italian | English |
| Admin UI | English-first operator copy | English-first operator copy |
| AI host language | 100% Italian, addresses listeners as `amici miei` — only song/artist/brand names and the guest host's Bavarian phraselets exempt | Roughly 75% English / 25% Italian: English carries the information; Italian carries the heart (greetings, exclamations, punchlines) including occasional complete Italian sentences. The 75/25 split is what the prompt asks for; enforcement is one-sided — copy that runs Italian-heavy is rewritten once, copy that runs English-heavy still airs in full rather than collapsing to stock |
| Banter / ad / song-cue *content* generated by hosts | Driven by `[brand].language` (separate concern, not this toggle) | Same |

Swappable listener strings live in `mammamiradio/web/ui_copy.py` (single source of truth). Admin UI copy lives in `admin.html`; keep it direct and operator-focused rather than routing it through listener copy.

### The station's name

Write **Mamma Mi Radio** as three words in prose. Reserve `mammamiradio` for URLs, file paths, package names, environment variables, entity IDs, and container names. Earlier First Listen recovery copy used the joined spelling.

`tests/web/test_ui_copy.py::test_station_brand_name_is_never_misspelled` scans tracked text files. It excludes the test file, which defines the banned string, and four generated audio-pack files: the committed `manifest.json` and `ATTRIBUTION.md`, their generator, and the test that pins their hashes. The suite rejects stale exclusions. Changelogs and docs must describe the typo without repeating it.

## Sonic identity

The sonic identity must translate beyond full-range speakers.

Keep a default station signature recognizable on phones, laptops, small smart
speakers, and ordinary car systems. Bass may reinforce the cue on full-range
equipment. It must not carry the identifying rhythm, contour, or answer by
itself. Keep the identifying energy in the midrange. Test it on a small speaker
as well as the Mac and target speaker.

Modern Night Drive uses **Neon Relay** as its station signature. **Velvet
Horizon** sets the atmosphere for separately authored transitions. Use it as a
production style. Reserve the station signature for Neon Relay, and do not
reuse the Velvet Horizon prototype as transition material.

## Rules and anti-patterns

| Rule | Reason |
|------|--------|
| Never semi-transparent card backgrounds | Warm bg bleeds through, causes blur |
| Never multiple radial glow blobs on body | Same blur effect — use single directional glow |
| Never green for success / connected / playing | Keep success distinct from errors. Use `--ok` (#2563EB) |
| Never cold grey or charcoal as the dominant background | The warmth of #14110F is the Italian identity |
| Never Inter/Roboto/Arial for body text | Use Outfit. Inter is the old system. |
| Never Outfit for the station name | Always Playfair Display italic |
| Never light backgrounds on cards (except Connect CTA) | The cream CTA is the sole exception, for hierarchy |
| Never a full card for troubleshooting/error states | Demote to `(?)` toggle — error UI must never compete with upgrade prompts |
| Always pair semantic color with a shape icon | `.status-ok::before { content: "✓" }` — not color alone |
| Never a separate palette for listener vs admin | One palette, two densities. The system is unified. |

## Colorblind accessibility

Every semantic state must remain distinguishable by shape and label when red and green hues appear alike. This affects all UI work:

- Success / connected / active: `#2563EB` (blue), never green
- Error: `#c44a4a` (red — only for errors, not active states)
- Warning: `#D97706` (amber)
- Teal is also hard to read — avoid

All semantic states must pair a color with a **shape**: checkmark (✓), triangle (△), cross (✗), or circle (○). Color alone is never sufficient for status communication.

## File locations

| Asset | Path |
|-------|------|
| Admin | `mammamiradio/web/templates/admin.html` |
| Listener | `mammamiradio/web/templates/listener.html` |
| Logo SVG | `mammamiradio/assets/logo.svg` (canonical vector source: the classic radio, flag stripe in `--flag-*` colours, sound waves). The one brand mark; there is no separate disc icon |
| App icons | `mammamiradio/web/static/icon-192.svg` / `icon-512.svg` (small radio: cabinet, flag, speaker, knob, antenna; used below 64px in the listener nav, footer and cover fallback) and `icon-maskable.svg` (the small radio inside the launcher safe zone) |
| Favicon | `mammamiradio/web/static/favicon.svg` (byte-for-byte copy of the small radio `icon-192.svg`, enforced by `tests/web/test_route_smoke.py`; the full logo turns to mud at 16px; browser fallback route `/favicon.ico`) |
| Hero banner / social card | `docs/banner.png` and `docs/social-card.png` (matching 1280×640 README hero and social preview) |
| Hero composite template | `docs/hero-composite.html` (regeneration instructions in its comment header) |
| HA add-on icon | `ha-addon/mammamiradio/icon.png` (256px) |
| HA logo | `ha-addon/mammamiradio/logo.png` (512px) |

To refresh every copy of the mark (static favicon, explainer copies, HA add-on and integration PNGs) after changing `logo.svg` or `icon-192.svg`:

```bash
python scripts/sync_brand_assets.py          # needs cairosvg
python scripts/sync_brand_assets.py --check  # what the test runs; no cairosvg needed
```

The script records the logo and PNG hashes in `docs/design/brand-assets-hashes.json`, so a logo change without fresh PNGs fails the test. Each PNG is rendered with `--output-width`/`--output-height` (256px icons, 512px logos); `-W`/`-H` only set the parent container.

The hero banner and social card composite a warm Home Assistant-native room background with Playfair italic typography and the "La Casa Ti Ascolta" overlay. The temporary background image (`banner-bg.png`) is generated externally and not committed to git.


## Decisions Log
| Date | Decision | Rationale |
|------|----------|-----------|
| 2026-04-11 | Unified espresso-dark palette, replacing split Volare sunset + dark listener palettes | Listener and admin felt like two different products. Category standard (NTS, SomaFM) uses dark backgrounds. Italian warmth preserved via accents, typography, and surface materials. |
| 2026-04-11 | Kept Playfair Display italic for display | Brand equity from live tests — "Mamma Mi Radio" in Playfair italic IS the identity |
| 2026-04-11 | Replaced Inter with Outfit for body | Inter is overused and generic. Outfit is warmer, more geometric, with enough personality for an Italian radio station |
| 2026-04-11 | Added JetBrains Mono for technical readouts | Timestamps, bitrates, queue depth, diagnostics. Clear signal that this data is for the operator. |
| 2026-04-21 | Waveform spec formalized: one component, two variants (hero / strip), four states (tuning / playing / paused / stopped) | Before: four divergent waveform implementations across listener, dashboard, admin sidebar, admin now-playing. Use the same waveform contract across both maintained surfaces. |
| 2026-04-21 | Status system formalized: 5 states × 3 visual forms with color + shape pair per state | Engine Room "AI ready = green button" while Anthropic auth was suspended was the operator-dishonest lie flagged in live tests. `degraded` state (amber △) now exists as a first-class state. |
| 2026-04-21 | Listener surface re-scoped from "player widget" to "radio station website" | The chosen direction combines navigation, a persistent now-playing strip, a hero, palinsesto and dediche. Role-play schedule ("Stasera in Onda") + magazine pull-quote Dediche pattern are net-new sections. |
| 2026-04-21 | Accent-word pattern extends Gold-Mi | One italic accent-word per Playfair heading, always in `--sun`, always the emotional anchor. Extends the brand signature from the station name to every major heading. |
| 2026-07-09 | Reversed "Track title change: no animation" — now rolls up on a real change | Part of the Teatro del Movimento motion pass. The static-presence rationale (Playfair at 22px) held for a page that otherwise never moved; once the rest of the listener page gained motion (page entrance, play-button pulse, dedica send), a silent title swap read as a missed beat rather than restraint. New `--transition-track` token (600ms, deliberately longer than `--transition-slow`) gives the swap read-time; `renderNowPlayingStrip()` diffs against the last rendered key so an unchanged 3s poll re-render never replays it. |
| 2026-07-10 | Two Teatro del Movimento durations intentionally exceed the documented long(400ms) ceiling | `tt-wake` (page entrance, 700ms) and the dedica `tt-stamp-press`→`tt-card-lift` sequence (~1.72s total) are both one-shot, non-looping choreography — not hover/focus transitions, which is what the 400ms ceiling is calibrated for. A page waking up or a physical object being stamped and mailed reads as unhurried at this length; compressing either into 400ms would feel clipped, not restrained. Both still collapse instantly under `prefers-reduced-motion`. |
| 2026-09-06 | The admin live deck's sticky backdrop is state-driven, and deviates from the sticky-nav treatment in two named ways | The deck sits where the Sun Glow atmosphere is warmest, so the flat `var(--bg)` fill it used to paint permanently stamped a hard-edged rectangle over the glow and grain, measured as a 17/255 step at its bottom edge. It is now transparent at rest and opaque only while pinned. Two deviations from the listener sticky-nav spec, both measured: (1) no `backdrop-filter: blur(12px)`, because behind the admin deck it is espresso on espresso, and blurred vs flat differed by 6/255, which does not pay for a compositing layer on a 271px element that repaints every scroll frame; the blur keeps earning its place on the listener page, where artwork and the brighter `--card*` surfaces pass underneath. (2) no 1px `--line` bottom border, because the tab bar already ends in its own `--line-strong` rule 16px above the deck's edge, so the hairline rendered as a railroad track; the pinned cue is `box-shadow: 0 6px 16px -12px rgba(0,0,0,.85)` instead, which reads as elevation without a competing line. The fill is excluded from the `transition`: the tab bar has no background of its own, so a cross-faded fill would let the page scroll through the tab row for the length of the fade. That narrows the bleed to each pin crossing instead of removing it. |
| 2026-12-16 | `docs/design/design-system-tokens.json` snapshots the shared design system's tokens; a test compares it with `tokens.css` | The spec's radius line had drifted to 4/6/8/12px while `tokens.css` said 6/8/12/16px, and the design system is now where new looks are drafted. The snapshot makes drift a failing test: names and values must match `tokens.css`, design-only tokens are listed with a reason, and those the app writes inline are checked in the file that holds them. `tokens.css` stays authoritative. |
| 2026-12-16 | Listener cards move to "lamplight": dark `--card` (#2A1C15) under a warm `--lamp` gradient, copper `--card-line`, `--shadow-card` | The brighter brown cards (#54453A / #6E5B49) read flat and muddy beside the dark stage, and dedica signatures sat at 3.4:1. The new card is the "bar at night" look chosen in design review. It sits ~1.1:1 against `--bg` (like admin `--surface` today), so the copper edge and lit top edge are load-bearing and must not be dropped. Admin is unchanged in this step. |
| 2026-12-16 | Admin panels take the shared lamplight card with `--lamp-soft`; the rule "admin keeps `--surface`" is retired for cards | "One palette, two densities" and one component library across listener and admin. The admin got the same dark `--card`, copper edge and shadow, with the light turned down for small text. `--surface` / `--surface-strong` / `--line-strong` keep their protected values and remain the ground for tiles, toggle rows and controls inside a card. Segment badges show a Lucide icon instead of the ♪ / 🎙 / [Ad] / [!] glyphs. |
