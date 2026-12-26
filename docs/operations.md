# Operations

This repo supports three deployment models: Docker container, Home Assistant add-on, and local Python dev.

For local Python, startup settings come from `.env` and `radio.toml`; changes
take effect after a restart. Host personality controls in Admin are session-only.
Under `[brand]`, optional `tagline_en` and `about_en` provide the English Player
hero copy. Super Italian uses `tagline` and `about`; without English variants,
existing custom copy remains the fallback. Short Italian atmosphere is retained.
Motore shows the running package version and startup build when available.
Application output remains in the terminal or Run panel that started the local
process, container logs for Docker, or the app's Log tab in Home Assistant.

## What a real deployment needs

- Python 3.11+
- `ffmpeg` on `PATH`
- writable `tmp/` and `cache/` directories
- outbound network access only for enabled optional services (Jamendo,
  Anthropic/OpenAI, Home Assistant, or standalone external media)
- working shared memory (`/dev/shm`) and one spare process slot, when Home
  Assistant context is on

With Home Assistant context enabled, the station runs one extra Python process
besides the server: the Home Assistant projection worker. It is created lazily at
the first context refresh, holds no credentials, writes nothing, and stays idle
between refreshes (default every 300s). Under `ps` inside the container it shows
up as a second `python3 ... spawn_main` alongside the resident
`multiprocessing.resource_tracker` helper. If it cannot start, the station keeps
playing and only the home colour pauses — see `docs/troubleshooting.md` →
"Home Assistant colour is paused".

Music starts from the packaged, attributed twelve-track starter catalog and
does not require network access. Approved starter derivatives play directly;
all twelve identities complete before the bag repeats. Operator `music/` files
may join the base rotation without receiving a project rights claim. Optional
Jamendo preparation runs in the background only after explicit non-commercial
enablement and never delays a due music slot. The complete source and rights
boundary is [Music sources and rights boundaries](music-sources.md).

In a standalone installation that deliberately enables the optional
`external-media` extra, live Italian charts may supplement the base through
yt-dlp. A missing or failed extractor falls back to local or starter music. On a
genuine empty-queue gap, the playback loop starts with packaged
`continuity_1.mp3`, then tries eligible norm-cache music before repeating packaged
recovery. If neither is available for 60 seconds, it requests forced banter from
the producer. Starter-song and emergency-tone recovery belong to the producer
and control paths described below. Quality-rejected and operator-banned cache
files remain ineligible.

The `/healthz`–`/readyz` silence gate keys on nothing airing at all, not on an
empty queue: a station bridging on packaged recovery is on air, so the add-on
watchdog is not invited to restart it mid-recovery. The required recovery files
under `mammamiradio/assets/demo/recovery/` are durable package resources, not temp
renders, and cleanup paths guard them before unlinking anything marked ephemeral.
On an empty queue the rescue ladder opens after `FIRST_BYTE_GRACE_SECONDS` (1s).
Normal admin and Home Assistant Resume own their immediate audio reservation;
the producer starts ordinary programming without adding a second resume clip.
Only explicit forced start delegates that first bridge to the producer. Forced
start, idle wake, and drain bridges prefer a cached song, then a verified starter
catalog song when that is the active source, then the short branded continuity
clip, with a permissive cache retry before the emergency tone when the clip is
unavailable. Startup first
tries the restart handoff spool (`cache/restart_handoff/`), admitting
already-normalized music ahead of the producer/playback tasks (see
`docs/architecture.md` → "Restart handoff spool"). The producer's multi-segment
delivery cushion means a timed-out queue read signals genuine starvation rather
than a normal segment boundary; `QUEUE_FALLBACK_WAIT_SECONDS` (5s) remains only
the no-content ceiling.
`scripts/ha-green-launch-smoke.py` (`make launch-smoke`, run in `pi-smoke.yml`)
denies non-loopback networking and requires first byte within two seconds for
both a warm-cache station and an empty-cache/package-only station. External chart
entries pass through the narrow non-music filter in
`mammamiradio/playlist/playlist.py::_NON_MUSIC_MARKERS` before admission.

The existing continuity ladder remains a safety path, not the primary catalog:
packaged recovery audio and eligible cached local/standalone music cover queue
drains while the producer catches up. `/healthz` and `/readyz` key on actual
audio delivery rather than queue depth. A connected listener must receive the
first accepted non-silent starter byte within two seconds on the cold,
network-disabled smoke path. Jamendo is excluded from cache rescue, continuity,
SQLite, restart handoff, and persistent reuse.

In a standalone installation with the optional `external-media` extra enabled,
external acquisition failures still use `_failed_<cache-key>.mp3` markers and a
per-process denied-key set rather than synthesized silence. Quality-gate rejects
are removed and the producer advances. This mechanism never applies to the
single-use Jamendo namespace. Representative standalone log signatures are:

```
INFO Rejecting non-music chart entry: BBC Studios - <title>
INFO Chart ingest: filtered N non-music entries
WARNING Skipping <context> track due to invalid download (<track>): <reason>
WARNING Purged rejected cache artifact <artifact>: <reason>
DEBUG No eligible music tracks remain after excluding session-rejected cache keys
```

## Required secrets and config

Environment:

- `MAMMAMIRADIO_BIND_HOST`
- `MAMMAMIRADIO_PORT`
- `MAMMAMIRADIO_ALLOW_YTDLP` (standalone only; default `false`; also requires
  the `external-media` extra. Both Home Assistant add-ons force it off and omit
  yt-dlp.)
- `JAMENDO_CLIENT_ID` (optional secret; normally managed through **Motore ->
  Setup -> Music sources** together with explicit enablement and the current
  non-commercial acknowledgement)
- `ADMIN_USERNAME`
- `ADMIN_PASSWORD` or `ADMIN_TOKEN` — required for any non-loopback bind in standalone mode; optional for the HA add-on, which trusts its own LAN (see **Admin access model**)
- `ANTHROPIC_API_KEY`
- `OPENAI_API_KEY` (optional, script generation fallback)
- `ELEVENLABS_API_KEY` (optional, the one premium-voice key for the shipped cast)
- `HA_TOKEN` if Home Assistant integration is enabled

Static config:

- `radio.toml`
- `model_registry.toml` — AI model IDs, task routing, an optional OpenAI speech model (none pinned), and per-model pricing. Must sit beside `radio.toml`. If missing, the station boots and plays music but degrades to stock host copy and Edge voices until it is restored.

For cast review, `scripts/audition_tts_voices.py --identity-recalibration` uses the
configured station announcer route, including Edge, and refuses substituted voices.
Rebuilding a frozen audio pack still requires that pack's approved provider routes;
a new identity audition does not recast or reapprove existing packs.
The speech-cast binding check rejects duplicate ad names involving an airtime voice;
give those voices unique names so each listening row can be attributed correctly.

### Environment variables (full catalog)

Every variable the station reads, with its default and fallback. Model selection lives in `model_registry.toml` (see [Dynamic LLM routing](architecture.md#dynamic-llm-routing-which-model-voices-each-task)); secrets stay in `.env`.

- `MAMMAMIRADIO_BIND_HOST`, `MAMMAMIRADIO_PORT`: bind address and port
- `MAMMAMIRADIO_CACHE_DIR`, `MAMMAMIRADIO_TMP_DIR`, `MAMMAMIRADIO_MUSIC_DIR`: override cache, temporary-work, and operator-supplied music directories. The supplied Docker container keeps all three under `/data`. The Home Assistant app keeps cache and tmp under `/data` and sets the music directory in `run.sh`: `/media/<folder>` when `/media` is mounted (Music folder setting, default `mammamiradio`), `/data/music` when Media is not mounted or the chosen folder is a symlink, and `/tmp/mammamiradio-data/music` only when Media is not mounted and `/data` cannot be created.
- `MAMMAMIRADIO_MAX_CACHE_MB`: maximum size of the normalization cache in MB; defaults, clamps, the add-on option, and the disk-safe ceiling are in [Music cache sizing](#music-cache-sizing) below.
- `LOG_LEVEL`: override log verbosity (`DEBUG`, `INFO`, `WARNING`, `ERROR`; default `INFO`). Lines logged by the app, the uvicorn server process and the add-on startup script start with `YYYY-MM-DD HH:MM:SS+ZZZZ` in the container's local time, so `+0000` means it is logging in UTC; the extra lines of a traceback carry no stamp of their own. Where the uvicorn access log is on (the standalone image and `start.sh`), its lines share this format, stay on stdout and end with the numeric status only (`200`, not `200 OK`); the add-on keeps the access log off. A custom uvicorn log config keeps any format of its own; a handler it leaves on uvicorn's stock format is stamped like the rest
- `MAMMAMIRADIO_HTTP_LOG_LEVEL`: log level applied to the HTTP client loggers `httpx`, `httpcore` and the SDK transport loggers `httpx2`, `httpcore2` (default `WARNING`). Levels below `WARNING` are clamped to `WARNING` because Jamendo sends its client id in query strings; `ERROR` or `CRITICAL` raise the threshold; invalid values fall back to `WARNING`.
- `ADMIN_USERNAME`, `ADMIN_PASSWORD`, `ADMIN_TOKEN`: admin auth
- `ANTHROPIC_API_KEY`: Claude banter/ad generation
- `OPENAI_API_KEY`: script generation fallback through the active quality profile when Anthropic is unavailable. It also voices custom `engine = "openai"` voices, but only with a speech model pinned under `[tts.openai]` in `model_registry.toml`; none ships pinned, so those voices air on their Edge double
- `AZURE_SPEECH_KEY`, `AZURE_SPEECH_REGION`: Azure Speech TTS for custom host/sweeper/ad voices routed to `engine = "azure"`; the shipped cast uses none. Both required together; if either is absent the voice falls back to its per-voice Edge fallback (never silence). Listeners never see the downgrade.
- `ELEVENLABS_API_KEY`: ElevenLabs TTS for voices routed to `engine = "elevenlabs"`, the only paid speech key the shipped cast uses (hosts and ElevenLabs ad characters; the ident and two ad voices are free Edge voices). Absent key falls back to the per-voice Edge fallback. The one-key cast is an interim decision with a review date; see `docs/release-process.md`.
- `HA_TOKEN`: Home Assistant API token
- `HA_URL`: Home Assistant API base URL (auto-set by the HA add-on to `http://supervisor/core`; direct Core installs normally use `http://host:8123`)
- `HA_ENABLED`: force-enable HA integration (`true`/`1`/`yes`)
- `MAMMAMIRADIO_HA_CONTEXT_ENABLED`: explicit permission for generated host segments to refresh and use the filtered Home Assistant state snapshot (`true`/`1`/`yes` | `false`/`0`/`no`). On a fresh or unclassified install, omission starts **off** until First Listen audio is confirmed and the operator enables a fresh filtered preview; a verified private Home profile may restore broader behavior at a segment boundary. Older installs without valid evidence remain off until fresh sound confirmation and narrow consent; already-narrow installs retain their behavior. The HA add-on exposes the optional choice as `ha_context_enabled`. Turning it off keeps HA entity publishing but stops full-state and timer reads/interrupts plus Home-derived host generation and memory work.
- `MAMMAMIRADIO_HA_CONTEXT_POLL_INTERVAL`: seconds between full Home Assistant state refreshes for host prompt context (positive integer; default `300`). Maps to `[homeassistant] poll_interval` / add-on `ha_context_poll_interval`; invalid values are ignored with a warning.
- `MAMMAMIRADIO_HA_CONTEXT_REFRESH_TIMEOUT`: foreground wall-clock wait (seconds, positive float) before a warm prompt-context refresh falls back to the last prompt-safe snapshot (default `2.0`; env > toml). It never cancels the producer-owned request: one request continues in the background for at most 30 seconds total and may be adopted only at the next `BANTER`/`AD`/`NEWS_FLASH` preparation boundary, never into audio already rendering or queued. `/api/states`, optional registry metadata, and optional weather enrichment begin together; the optional calls are individually bounded, best-effort, and cannot extend that same 30-second cap. The first cold registry/weather warm-up waits in the foreground for the larger of the configured wait and 20 seconds (`_HA_CONTEXT_COLD_LOAD_TIMEOUT`); later segments while that request runs reuse the safe snapshot immediately. Failed attempts retry no earlier than the configured poll interval. A snapshot older than `max(2 × poll_interval, 120s)` — including a completed reply that becomes stale while waiting in the mailbox — is retained for diagnostics but withheld from prompts and delayed one-shots; the first fresh result after that gap resynchronizes ambient state without replaying delayed full-context events, directives, interrupts, ritual/radio matches, or running gags. Timer interrupts stay on their separate lightweight entity poll with `timer` provenance, so full-context stale suppression cannot erase a current timer alert. No new HA add-on option exposes the 30-second cap. A non-float or ≤0 configured foreground wait is ignored with a warning.
- `MAMMAMIRADIO_HA_MOOD_LLM`: enable the experimental Home Assistant home-mood scene namer (`true`/`1`/`yes`; default **off**). Off means `classify_home_mood` uses the local heuristic ladder only. On means the station may ask the configured LLM for a short radio-friendly home mood from the already-budgeted HA context slice; missing keys, timeout, rejected or invalid output, disabled HA, and a tripped Anthropic circuit breaker (auth/usage failures already detected by script generation) all fall back to the heuristic ladder.
- `MAMMAMIRADIO_HA_MOOD_TTL_SECONDS`: refresh cadence for the experimental HA mood LLM result, in positive seconds. Keeps repeated banter/ad/news refreshes from paying for the same home scene name every time. Past the TTL the last scene keeps airing while a refresh runs (stale-while-revalidate, capped by the built-in `STALE_SCENE_MAX_SECONDS` in `home/scene_namer.py`), so a paid scene is actually heard between minutes-apart consumer segments; beyond the cap the heuristic ladder airs. Invalid or non-positive values fall back to the built-in default.
- `MAMMAMIRADIO_HA_MEDIA_PLAYER_PUSH`: whether to push the `media_player.mammamiradio` ghost entity to HA via REST (`true`/`1`/`yes` | `false`/`0`/`no`; default **on**). The HA add-on exposes it as the `ha_media_player_push` option (mapped in `run.sh`). Operators who install the HACS `custom_components/mammamiradio` integration turn it **off**: the registered `MediaPlayerEntity` then owns `media_player.mammamiradio`, and a continued REST push to the same id would clobber it (the HA state machine is last-writer-wins) and flap the card. When off, `push_state_to_ha` in `home/ha_context.py` skips only the `media_player` POST and deletes the stale ghost once (so the integration claims a free id, no `_2` suffix); the three `sensor.mammamiradio_*` / `binary_sensor.mammamiradio_on_air` pushes (no registered backing, no collision) keep flowing, with unchanged payloads deduped between bounded recovery heartbeats. See `docs/integrations/ha-integration.md`.
- **HA add-on option durability:** `/data/options.json` is a Supervisor-generated startup projection; `run.sh` and startup loaders may read it, but runtime code must never write it directly. The one sanctioned write is `run.sh`'s one-time Jamendo secret migration at startup, before the app: guarded by the `/data/.jamendo_client_id_migrated_v1` marker, it atomically rewrites the file once (temp file + rename) to drop the legacy `jamendo_client_id` key, and only after a non-empty value is durably relocated into the owner-only `/config/secrets.env`. The rest of the Supervisor option contract is in [Startup flow](architecture.md#startup-flow).
- `STATION_NAME`: override the listener-facing station identity from `radio.toml`
- `STATION_THEME`: override the internal scriptwriter prompt from `radio.toml`
- **Dynamic LLM routing (`model_registry.toml`)**: script generation never names a model in code; the role, profile, catalog, effort, and pricing contract is in [Dynamic LLM routing](architecture.md#dynamic-llm-routing-which-model-voices-each-task).
- `MAMMAMIRADIO_QUALITY`: active quality profile (`premium`|`balanced`|`economy`; default `balanced`). Creative work resolves to Opus/Sol for `premium`, Sonnet/Terra for `balanced`, and Haiku/Luna for `economy`; latency-sensitive `fast` work stays on Haiku/Luna in every profile. Operator-toggleable from the admin Engine Room "AI Quality" dial (hot-swaps live with no restart and no queue purge; the current segment finishes airing first). Persisted to `.env` in standalone mode and Supervisor's stored `quality_profile` option in HA add-on mode. The HA add-on option replaced the old `claude_model` dropdown; a stored legacy `claude_model` remains a compatibility input only while no `quality_profile` exists, and any later Supervisor-backed admin save (not just a quality_profile save) safely removes it.
- `CLAUDE_MODEL` / `CLAUDE_CREATIVE_MODEL` / `OPENAI_SCRIPT_MODEL`: back-compat emergency overrides. Each replaces the registry catalog value its role resolves to under the default profile, so it takes effect under any profile (precedence: env > catalog). `CLAUDE_CREATIVE_MODEL` → anthropic creative-role model; `CLAUDE_MODEL` → anthropic fast-role model; `OPENAI_SCRIPT_MODEL` → every OpenAI catalog entry (one global OpenAI fallback model). The anthropic vars target their role's catalog key under the default profile; `OPENAI_SCRIPT_MODEL` does not affect the separately configured TTS model. `scripts/eval_openai_script_model.py` uses the registry's OpenAI catalog by default; `--models` remains an explicit experiment override.
- `MAMMAMIRADIO_ALLOW_YTDLP`: standalone-only opt-in for external media resolution (`true`/`1`/`yes`). It is effective only when the optional `external-media` extra supplies the `yt-dlp` distribution/module/executable. The default package and Conductor keep it off; both Home Assistant add-ons force it off and omit the extractor entirely. Capability means `operator_enabled`, never copyright clearance.
- `JAMENDO_CLIENT_ID`, `MAMMAMIRADIO_JAMENDO_ENABLED`, `MAMMAMIRADIO_JAMENDO_NONCOMMERCIAL_ACKNOWLEDGED`, `MAMMAMIRADIO_JAMENDO_ACK_REVISION`: private facts for the explicit, default-off transient Jamendo source. Enablement requires the current non-commercial-use acknowledgement; a client ID is not part of the gate. The station ships its registered application ID as `BUNDLED_JAMENDO_CLIENT_ID` in `core/config.py`. Jamendo issues one client ID per application, not per listener. `JAMENDO_CLIENT_ID` overrides the bundled value, and malformed overrides fall back to the bundled ID with a warning. `playlist.jamendo_client_id_source` records the resolved credential source (`operator`, `bundled`, or empty). An empty `BUNDLED_JAMENDO_CLIENT_ID` restores operator-only behavior. Since an ID always resolves when bundled access exists, `capabilities.jamendo`, `playlist.py` readiness, and `status_payload.py` source projection use `jamendo_enabled`, not ID presence. Jamendo provider code 6 maps to `rate_limited`; the operator card reports automatic retry with no credential change presented as a remedy. The provider owns at most one lease and one single-use artifact. Neither may enter cache, SQLite, rescue, handoff, clips, derivatives, or restart state. **`JAMENDO_CLIENT_ID` remains separately required by `scripts/starter-catalog.py acquire` for a `provider: jamendo` row.** That bundled starter path is separate from the transient runtime source and uses attribution-only tracks. Jamendo's public track page publishes no licence, so the API is the authority and acquisition needs a free client ID; Incompetech does not. The API response is hashed into the candidate receipt, `check` stays offline, and the recorded URL has its credential stripped. Incompetech hashes two independent documents, the piece page and `pieces.json`; Jamendo has one API response, so `piece_sha256` and `pieces_sha256` contain the same digest.
- `JAMENDO_COUNTRY`: optional 3-letter uppercase ISO 3166-1 alpha-3 candidate filter (e.g. `ITA`, `DEU`); empty disables the country filter.
- `JAMENDO_ORDER`: optional Jamendo candidate sort (`popularity_week` | `popularity_month` | `popularity_total` | `releasedate_desc` | empty).
- `JAMENDO_LIMIT`: bounded candidate-discovery depth, integer `1`-`200`; it does not create a durable Jamendo rotation.
- `MIN_COOLDOWN_HOURS`: override the release-cooldown window (default `24`, read by `scripts/check-release-cooldown.sh`)
- `MAMMAMIRADIO_SUPER_ITALIAN`: station personality dial (`true`/`1`/`yes` to enable; default off). When OFF (default), listener UI uses English utility copy with Italian headlines and station-feel words, and AI hosts target roughly 75% English / 25% Italian (English carries the information; Italian carries greetings, exclamations, punchlines, and occasional complete Italian sentences); admin stays English-first. When ON, listener UI is Italian and hosts speak 100% Italian (only song/artist/brand names and the guest host's Bavarian phraselets are exempt). The language policy is centralized in `hosts/language_policy.py` and consumed by `hosts/prompt_world.py`, so every LLM speech surface follows the mode — news and ads no longer stay all-Italian inside an English-led normal-mode show. Operator-toggleable from admin Engine Room (hot-reloadable; persisted to `.env` in standalone mode and Supervisor's stored `super_italian_mode` option in HA add-on mode).
- `MAMMAMIRADIO_FESTIVAL_MODE`: enable Festival Mode (`true`/`1`/`yes`; default off). Hosts become theatrical music competition MCs — fictional Italian-regional delegations, dramatic scoring, drinking game triggers. Toggleable live from the admin panel without a restart; persisted to `.env` in standalone mode and Supervisor's stored `festival_mode` option in HA add-on mode.
- `MAMMAMIRADIO_GUEST_HOST`: keep the rotating guest host on the roster (`true`/`1`/`yes` | `false`/`0`/`no`; default **on**). An explicit falsy value drops the guest (`GUEST_HOST_NAME` in `core/config.py`, currently "Hans Günther") from `config.hosts` at load time — so the system prompt, the prompt cache key, and voice validation are all clean with no per-call gating. `config.py` owns the canonical name; `scriptwriter.py` imports it so the roster gate and prompt logic can't drift on the spelling. The HA add-on exposes it as the **Guest host** option (mapped in `run.sh`); applied at the next (add-on) restart, not a live admin toggle.
- `MAMMAMIRADIO_PACING_SONGS_BETWEEN_BANTER`, `MAMMAMIRADIO_PACING_SONGS_BETWEEN_ADS`, `MAMMAMIRADIO_PACING_AD_SPOTS_PER_BREAK`: pacing overrides read at config load (env > `radio.toml [pacing]`), each clamped to the same bounds as `_validate()` / `PATCH /api/pacing` (banter 2-60, ads 1-60, ad spots 1-5) so a stale value degrades to the clamp instead of failing boot (INSTANT AUDIO). These are how a live admin pacing-slider save survives a restart: `PATCH /api/pacing` persists every present key in one atomic operation — `.env` in standalone mode (`_save_dotenv`), one complete Supervisor option transaction in HA add-on mode (`_save_addon_option_batch`) — persist-first / mutate-second like the Super Italian and On-Air Sound toggles, so a failed write returns 500 and leaves both live and durable config untouched. The HA add-on exposes them as the **Songs between host breaks** / **Songs between ad breaks** / **Ads per break** options (mapped in `run.sh`), and each records an `operator_action` ledger row on change.
- `MAMMAMIRADIO_BROADCAST_CHAIN`: enable/disable the FM on-air colouring pass (`true`/`1`/`yes` | `false`/`0`/`no`; default `false` — studio-clean; the colour is deliberately subtle and often imperceptible on good speakers). Overrides `[audio] broadcast_chain` in `radio.toml` (env > toml). The HA add-on exposes it as the **On-Air Sound** option (mapped in `run.sh`); standalone operators set it in `.env` or pass it as a container env var. Off = studio-clean output. Operator-toggleable **live** from the admin Engine Room On-Air Sound dial (`POST /api/broadcast-chain`): re-arms the egress chain on the next produced segment with no restart and no queue purge (so an operator can A/B the FM colouring against studio-clean on the live stream), and persists to `.env` in standalone mode or Supervisor's stored `broadcast_chain` option in HA add-on mode.
- `MAMMAMIRADIO_BOUNDARY_IMAGING`: enable/disable the short packaged station sounds between songs and talk (`true`/`1`/`yes` | `false`/`0`/`no`; default **on**). Overrides `[audio] boundary_imaging` in `radio.toml` (env > toml). An unrecognised value logs a warning and forces the dial on, even when TOML sets it off. The playback loop may broadcast one packaged file (`stingers/music_to_speech.mp3`, `stingers/speech_to_music.mp3`, `bumpers/ad_in.mp3`, or `bumpers/ad_out.mp3`) before the next programme file; a missing or unusable file is a clean cut. The two stingers cover song/talk seams, including locally produced talk; ad-in/ad-out carts apply only to packaged spots because live breaks already contain their own bumpers. Producer rendering does not bake boundary stings into programme files. The cart is not a queue item. Operator-toggleable **live** from the admin Engine Room Transitions dial (`POST /api/boundary-imaging`, recorded as an `operator_action`): the next seam follows the dial, the cart already playing finishes, and the queue is not purged. Standalone persists the value to `.env` before the runtime changes. The HA add-on does not write `.env` or a Supervisor option; the dial returns to its startup setting (on by default) after a restart.
- `MAMMAMIRADIO_LEDGER_ENABLED`: enable the provenance ledger / Show Memory (`true`/`1`/`yes`; default **off** in standalone, **on** in HA addon via `run.sh`). When on, a best-effort daemon thread records how each aired moment was made — the raw LLM attempts (Tier 1), the final spoken script (Tier 2), and the true aired outcome (Tier 3) — as daily-rotated JSONL under `cache_dir/ledger` (dir `0700`, files `0600`). Station-wide operator toggles (Super Italian, Chaos, Festival, AI quality, On-Air Sound, Transitions) are also recorded as `operator_action` rows (`{action, old_value, new_value, source}`) via `_record_operator_action` in `web/streamer.py`, so a debrief can see what the operator changed and when — FastAPI runs with `--no-access-log`, so without this the toggle POST leaves no trace. Best-effort like every other row (a ledger failure never affects whether the toggle applied). Off by default in standalone because the rows include home + listener context written locally in plaintext. A banter Tier-2 row also carries `line_accounting` (`{authored, aired, dropped_empty, dropped_malformed, dropped_guest_host, dropped_duplicate}`) whenever individual written lines were dropped before air, so a short exchange is distinguishable from a full one without re-parsing the raw model output — `final_script` only ever carries the survivors. The field is absent when nothing was lost. Never raises into the audio path; a saturated queue drops the oldest row and surfaces a `ledger_heartbeat`. The ledger directory is always derived from `MAMMAMIRADIO_CACHE_DIR`, so when set it inherits the addon (`/data/cache`) vs standalone (`./cache`) resolution. **HA addon:** enabled in `run.sh` (operator's own system, data stays local at `/data/cache/ledger/`). Not exposed in the addon options UI — not a user-facing toggle.
- `MAMMAMIRADIO_LEDGER_RETENTION_DAYS`: days of provenance history to keep before a day-rollover gzips and prunes older files (positive integer; default `14`). The deque cap (`ledger_queue_max`, default `2000` rows) is config-only in `StationConfig` with no env override.
- `MAMMAMIRADIO_CHAOS_MODE`: the Chaos mode dial (`true`/`1`/`yes`/`on` | `false`/`0`/`no`/`off`). `_read_persisted_chaos_mode` in `mammamiradio/main.py` reads it at startup to restore `chaos_mode_active` without arming a first strike; an unset value on the HA add-on falls back to `chaos_mode_active` in the Supervisor-generated `/data/options.json`, and anything else means off. The admin Chaos toggle writes it to `.env` in standalone mode.
- `MAMMAMIRADIO_SKIP_QUALITY_GATE`: any non-empty value makes `mammamiradio/scheduling/producer.py` skip its `validate_segment_audio` checks: the music prewarm candidate and the rendered music track (both only for non-starter sources, which are otherwise checked), the rendered banter segment, and the assembled ad break. Nothing else reads it; leave it unset outside tests.
- `MAMMAMIRADIO_FFMPEG_TIMEOUT_SEC`: wall-clock limit in seconds for each FFmpeg and FFprobe subprocess started by `mammamiradio/audio/normalizer.py` and by the `mammamiradio/audio/audio_quality.py` checks, which import the same `_FFMPEG_TIMEOUT_SEC` (default `180`); a timed-out render or quality probe is logged and treated as failed, while the bed generator's duration probe falls back to 30 seconds.

## OpenAI fallback evaluator

`scripts/eval_openai_script_model.py` is a local operator command for comparing the
**OpenAI script-generation fallback**. It makes paid provider calls and does not evaluate
the Anthropic-first live path, listener-ready output, or runtime enforcement.

Always inspect the no-network preview first:

```bash
.venv/bin/python scripts/eval_openai_script_model.py --dry-run
```

The preview validates every fixture before a request and prints model, fixture, call,
completion-token, and registry-pricing bounds. For a real run, set `OPENAI_API_KEY`; an
explicit model without registry pricing also needs `--allow-unpriced`:

```bash
OPENAI_API_KEY=... .venv/bin/python scripts/eval_openai_script_model.py
OPENAI_API_KEY=... .venv/bin/python scripts/eval_openai_script_model.py --models candidate-id --allow-unpriced
```

Each run writes schema-versioned JSONL under `tmp/evals/`. Parsed outputs include a
deterministic raw-output integrity receipt (station-name, named-banter-roster, and
spoken-text `PASS`/`FAIL`/`N/A` states); provider or JSON failures use `floor: null` and
remain separate from those checks. A completed default run is observational and exits `0`
even when a receipt fails. Use unit tests—not a paid run—as CI enforcement.

## Haiku fast-path benchmark

`scripts/bench_haiku_fast_path.py` is a local operator command for comparing the
**fast-role model** (transitions and post-air memory extraction) against its candidate
successor: the registry's Haiku 4.5 pin as arm A, and Haiku 5.5 at effort `low`, effort
`medium`, and default as arms B, C, and D, plus two arms that change the request shape:
E sends `thinking={"type": "disabled"}` at the default effort, and F sends effort `low`
with the transition budget raised from 100 to 300 output tokens (memory extraction keeps
its 900). E and F exist because Haiku 5.5 thinks by default and the thinking counts
against `max_tokens`, so at the production transition budget the model can spend the whole
budget before it writes any text. `--arms A,E,F` runs a subset; arm A is always included
because the gate compares against it, and a selection that names no candidate arm stops with
exit `2`, since a run that compares nothing would read as a pass. Rule: a change to the fast-role pin, its request
shape, or its token budgets ships with a run of this benchmark on the current production
prompts, and the registry decision quotes the run. Latency and output budgets measured on
one model generation are not inherited by the next; a benchmark run showed Haiku 5.5
spending the whole 100-token transition budget on thinking at its default effort, which no
reading of the model card would have predicted. It makes paid Anthropic calls and is not a CI
gate, not runtime enforcement, and not a change to `model_registry.toml`. It bypasses the
registry's Haiku effort guard **on purpose**: the registry loader drops any effort entry
whose catalog model starts with `claude-haiku` (`EFFORT_UNSUPPORTED_MODEL_PREFIX` in
`core/config.py`, mirrored by `scripts/validate-addon.sh`) because Haiku 4.5 rejects
`output_config.effort`, so `effort_for()` never returns an effort for the fast role and the
production path can never try the candidate at a chosen effort. The benchmark therefore
calls the Anthropic SDK directly with the same request shape production sends (system
prompt, `max_tokens`, `max_retries=0`, the production per-attempt timeout), one request in
flight at a time. Haiku 5.5's documented default effort is `medium`, so arms C and D are
nominally the same server-side configuration and their spread doubles as a repeatability
estimate.

Always inspect the no-network preview first:

```bash
.venv/bin/python scripts/bench_haiku_fast_path.py --dry-run
```

The preview builds the full corpus through the production prompt builders (50 transition
prompts captured from `write_transition`, 50 memory-extraction prompts from
`_build_prompt`), checks that every prompt is distinct, and prints prompt sizes, the
selected arms, the effort mechanism the installed SDK offers, the planned calls with the output budget each one sends, the timeout,
the gate, the pricing rows with their source and capture date, and the receipt path. It
needs no key, and the production config loader runs with every provider key hidden while
the corpus is built, so neither the shell's key nor one kept in `.env` is read. A real run
reads `MAMMAMIRADIO_BENCH_ANTHROPIC_API_KEY` first (a bench-specific name, so the benchmark's
spend can run on its own key rather than the station's) and falls back to `ANTHROPIC_API_KEY`; it stops with exit `2`
before any other work when neither is set. The command reads the shell environment only,
not `.env`, so a key kept in `.env` is not seen:

```bash
MAMMAMIRADIO_BENCH_ANTHROPIC_API_KEY=... .venv/bin/python scripts/bench_haiku_fast_path.py
MAMMAMIRADIO_BENCH_ANTHROPIC_API_KEY=... .venv/bin/python scripts/bench_haiku_fast_path.py --prompts-per-type 2
MAMMAMIRADIO_BENCH_ANTHROPIC_API_KEY=... .venv/bin/python scripts/bench_haiku_fast_path.py --arms A,E,F
```

Each call appends one JSONL receipt row under `tmp/evals/` as it completes (latency,
attempts, stop reason, tokens, output, usability flags computed with the production
validators, a timed-out flag, cost); a `.summary.json` and a `.md` report land beside the
receipts. The gate is latency only: a candidate arm passes a prompt type when its p95
latency (nearest-rank, the `ceil(0.95*n)`-th sorted value) stays within +10 % of arm A and
it produces no more unusable or too-long outputs than arm A. Error rows, including calls
that hit the per-attempt timeout, are excluded from the latency percentiles and counted as
not usable; the report carries a per-arm timeouts count and says how many timed-out calls
the percentiles exclude. Cost is reported from the registry price for Haiku 4.5 and the
documented list price for Haiku 5.5 (with the capture date; a `--pricing-capture` whose
Haiku 5.5 row is not in the standard model-pricing table leaves the candidate unpriced),
never gated. Exit `0` means every candidate arm passed both prompt types; `3` means at
least one did not. A passing run is evidence for a registry proposal, not a bump.

## Runtime outputs

- `tmp/` rendered segments and temp assets
- `cache/` downloaded track assets
- `cache/keepsakes/` moments the operator kept. Nothing reclaims this
  directory and `_disk_safe_cache_ceiling_mb` does not count it as
  reclaimable, so budget for it separately: `KEEPSAKE_MAX_SAVED` (200) at
  roughly 4 MB each is about 800 MB on the same volume as the norm cache

### Music cache sizing

The normalization cache stores ready-to-play songs. A cached song starts almost
instantly. An uncached song takes a full render, about 65 seconds on HA Green
hardware, so a small cache makes listeners wait more often.

`MAMMAMIRADIO_MAX_CACHE_MB` sets the ceiling. Standalone defaults to 500 MB. The
add-on defaults to 1500 MB and exposes the **Music cache size (MB)** option
(`norm_cache_mb`). Explicit environment values outside 200-8000 are clamped; a
malformed environment value uses the applicable default. Either correction logs
a warning so config loading can complete. Supervisor validates the add-on setting
as an integer in that range before the container starts. If unsupported
non-positive add-on input nevertheless reaches an internal ingestion path, both
`run.sh` and the direct fallback silently use the 1500 MB add-on default.

Size the cache for the cache-backed music rotation. If LRU eviction removes
tracks before the rotation returns, a larger cache can avoid repeated cold
renders. Jamendo transient expansion bypasses this cache: each prepared file is
deleted after its single use. **On-Air Sound** roughly doubles the per-track
footprint because each song keeps a normalized file and a coloured bake.

At startup, the station combines free space, reclaimable cache bytes, and a 512 MB
reserve to choose the effective ceiling. It writes that value back to the config
object so the producer periodic eviction pass uses the same limit. A configured
ceiling above available free space would not trigger eviction and could fill the
volume. On the add-on, that volume is `/data`, shared with the database and ledger.
The station logs the configured and effective values when it lowers the ceiling.

The effective ceiling stops at 200 MB. The norm cache also supplies fallback audio
when the playback queue needs a ready track, so startup keeps that floor even when
the disk has less room. In that case, the log says the disk is nearly full, warns
that the minimum may still exceed available space, and tells the operator to free
space on the add-on data disk.

The effective ceiling appears in the startup log and in authenticated `/status`
as `cache_limit_mb`. The add-on Configuration tab continues to show the value you
entered. If songs still repeat after raising the setting, check `ha apps logs`
for a trim warning.

## Audition the Modern Night Drive imaging pack

For post-install listening QA, validate the runtime pack and build a local board:

```bash
.venv/bin/python scripts/validate_audio_asset_pack.py
.venv/bin/python scripts/audition_sonic_brand.py
```

It writes a timestamped review directory under `tmp/sonic-brand-auditions/`.
The directory contains an `index.html` listening page and a QA manifest. The
board covers the Neon Relay station ID and sweeper, the time check, both
directional transitions, all three ad bumpers, Casa Notte, and the nine
fictional-ad recipes. Open the generated HTML file in a browser; the script does
not open it for you. This board checks an installed pack. It does not create or
record a release approval.

Use `--output-dir PATH` to choose the parent directory and `--timestamp
YYYYMMDDTHHMMSSZ` for a deterministic review location. Both commands run
locally without calling TTS providers or changing the app's playback queue.

For release approval, start from the approved core-cadence manifest and build a
separate immutable candidate:

```bash
.venv/bin/python scripts/complete_audio_pack_gate.py build \
  --core-manifest <APPROVED_CORE_MANIFEST>
.venv/bin/python scripts/complete_audio_pack_gate.py validate \
  <BOARD_DIR>/manifest.json
```

Serve `<BOARD_DIR>` on loopback:

```bash
python3 -m http.server 8765 --bind 127.0.0.1 --directory <BOARD_DIR>
```

Open <http://127.0.0.1:8765/> and review it on the Mac, a small speaker, and the
Sonos Arc. The board prints its content digest. Record the decision in a JSON
file with exactly these fields:

```json
{
  "content_digest": "<CONTENT_DIGEST>",
  "status": "approved",
  "mac": "pass",
  "small_speaker": "pass",
  "sonos_arc": "pass",
  "notes": "approved"
}
```

Bind that decision to the candidate, validate it again, and promote only the
same digest:

```bash
.venv/bin/python scripts/complete_audio_pack_gate.py record-receipt \
  <BOARD_DIR>/manifest.json <DECISION_JSON>
.venv/bin/python scripts/complete_audio_pack_gate.py validate \
  <BOARD_DIR>/manifest.json
.venv/bin/python scripts/promote_complete_audio_pack.py \
  --manifest <BOARD_DIR>/manifest.json \
  --expected-content-digest <CONTENT_DIGEST>
```

Promotion installs the runtime projection but does not start the station or
restart Home Assistant. The installed manifest intentionally omits the receipt
and board previews. Pack layout, provenance, and its recovery boundary are in
[`mammamiradio/assets/imaging/README.md`](../mammamiradio/assets/imaging/README.md).
Runtime selection precedence and broadcast-chain boundaries are in
[Architecture](architecture.md#modern-night-drive-imaging-pack).

On air, the Engine Room **Transitions** dial (on by default) controls `stingers/music_to_speech.mp3` and `stingers/speech_to_music.mp3`, plus `bumpers/ad_in.mp3` and `bumpers/ad_out.mp3` around packaged ad spots. It leaves `ad_mid`, bumpers already inside live ad breaks, identity sounds, beds, and music-tail crossfades in place. Song/talk stings are added at playback, including for local-library music, so queued talk follows the current dial. Turn it off to hear the plain cut from the next break; the sound already playing finishes as it is. A Home Assistant add-on does not keep that choice: the dial returns to its startup setting (on by default) after a restart. Standalone keeps it in `.env`.

## Startup model

The intended local startup path is:

```bash
./start.sh
```

That script launches uvicorn with `--reload`, `*.toml` reload support, and `LOG_LEVEL` from the environment.

## Operator Stop and Resume

The admin Stop button pauses the station session; it does not stop the Home
Assistant add-on process. The durable authority is
`cache_dir/session_stopped.flag`, which survives an add-on or watchdog restart.
A listener opening `/stream` cannot clear it.

Stop is persistence-first:

1. Write the stop marker. If that fails, return `503` and leave live playback,
   queue, and reservations unchanged.
2. Mark the runtime stopped, clear listener-audible truth, and advance
   `continuity_epoch` so work already rendering for the old timeline cannot be
   admitted.
3. Cut real media, purge queued work, clear pending interrupt/forced/continuity
   slots, and publish the stopped sentinel. Cleanup warnings after step 1 do not
   undo the durable pause.

Resume remains paused while it prepares the handoff:

1. Reserve readable immediate audio: eligible norm-cache music, then a
   verified starter catalog song when that is the active source, then
   `continuity_1.mp3`, then `emergency_tone.mp3`.
   Starter verification runs off the event loop; ownership is rechecked
   before admission. Bans, cycle reservations, and pending dedications stay
   ineligible.
2. If no playable runway exists, return `503` with `force_available: true` and
   keep the marker.
3. Remove the marker. If removal fails, return `503` and stay paused.
4. Clear the runtime stop state and wake producer/playback.

Recovery ownership follows the existing continuity epoch, queue, protected slot
and active playback segment. At a control or idle wake boundary, the producer
also acknowledges a reservation that already reached a listener and finished
before it woke. Selection without listener delivery is not completed evidence.
This acknowledgement suppresses another idle/drain bridge until ordinary audio
is admitted; it never disables recovery for a later drain. Both producer bridge
admission and playback fallback preparation recheck ownership after awaited work.
New playable runway takes precedence over a prepared fallback. Deliberate Resume
airplay remains in the informational `continuity` counter, excluded from the
producer bridge-frequency warning.

A Resume that a Stop overtakes is not the assetless path and must not offer Force
Start: it answers `409` with "The station was paused again while it was starting"
and leaves the marker in place. A second Resume sent while the first is still
starting waits up to 3 seconds for it, then answers `409` with "The station is
already starting". Starter verification is bounded at 2 seconds so Home
Assistant's 5-second resume budget holds; a slower verification falls back to
the packaged clip without marking the starter source failed, keeps running in
the background, and a retry while it runs skips verification rather than
starting a second one. A Resume queued behind another still honours a Stop that
lands while it waits: it answers `409` too.

The assetless path represents a corrupt installation and never starts
automatically. After the normal `503`, the admin requires explicit operator
confirmation before sending `POST /api/resume?force=true`. That request removes
the marker first, sets `force_next=BANTER`, clears the stopped state, wakes
recovery, and returns
`{"ok":true,"recovering":true,"runway_source":"none"}`. `/readyz` remains
`503 starting` until a listener accepts the rebuilt host audio.

`/healthz` remains a runtime-health probe during an intentional pause: Stop
normally stays HTTP `200`, while prolonged silence with active listeners can
make it HTTP `503`.
`/readyz` returns HTTP `503` with `status: "stopped"` even when tasks are alive
and queued audio exists; this prevents routing new listeners to a deliberately
paused station. Every fresh or Resumed session returns HTTP `503` with
`status: "starting"` until at least one listener queue accepts audio. Producer
startup, queued work, and elapsed startup time alone are not readiness. After
listener acceptance it returns HTTP `200` with `status: "ready"`.

This inverts the usual probe contract, and it is deliberate: readiness means
"delivered audio to a real listener", not "would probably deliver audio". The
consequence is a circular dependency for admission control — no listener means
never ready, never ready means no listener gets routed. **Do not use `/readyz`
to gate load-balancer or proxy admission.** Route listeners unconditionally (or
gate on `/healthz`, which stays green on a healthy idle station) and use
`/readyz` for what it is: proof of delivery and the smoke gates. The HA add-on's
own `healthcheck` in `config.yaml` points at `/healthz` for exactly this reason.

Setup and runtime pause are separate truth surfaces. `/api/setup/status` and
setup recovery endpoints continue to describe and repair configuration while
the transport is paused; a configured source stays setup-ready. Runtime status
and `/readyz` carry the pause. Do not treat `setup=ready` as proof the station is
currently on air, or a runtime pause as missing setup.

## Conductor

Shared Conductor lifecycle is defined by `scripts/conductor-*.sh`. The committed
`.conductor/settings.toml` carries shared repository behavior, including the
commit and PR writing contract; machine-specific overrides belong in
`.conductor/settings.local.toml`, which is managed by the Conductor app:

- setup bootstraps `.venv`, installs dev tooling and the hash-locked runtime, and links `.env` from `~/.config/mammamiradio/.env` when present, falling back to `$CONDUCTOR_ROOT_PATH/.env`
- run exports a workspace-specific port and tmp/cache dirs before delegating to
  `./start.sh`; external extraction remains off unless a standalone operator
  installs the extra and opts in
- archive deletes `.context/conductor/`

## HTTP surface

`mammamiradio/web/streamer.py` is the single source of truth. `architecture.md` (sibling) has the full route table with methods. Summary grouped by access level:

Public:

- `GET /` (listener page; HA ingress serves admin)
- `GET /listen` (alias of `/`)
- `GET /stream` (a fresh, audio-unconfirmed install receives its packaged
  client-local mini-show before joining the shared live stream)
- `GET /healthz`, `GET /readyz`, `GET /public-status`
- `GET /sw.js`, `GET /static/{filename:path}` (PWA assets)
- `POST /api/clip` (rate-limited; music sharing is available only for a
  complete single bundled-track window)
- `GET /clips/{id}.mp3` (no auth, for sharing). Serves shared clips, which
  expire after 24 hours, and kept moments, which do not expire at all
- `GET /clips/{id}` (share landing page for the same two)
- `POST /api/listener-request`, `GET /public-listener-requests` (sanitized feed for the on-page sidebar)
- `GET /public-listener-requests/{public_token}` (one sanitized, read-only song-request receipt)

The read-only sidecar monitor in `scripts/stream_watch_server.py` is intentionally limited to `/public-status`, `/healthz`, and `/readyz` so it still works when admin auth is enabled.

### Listener-request forwarded identity

`POST /api/listener-request` is public and rate-limited per listener identity.
The identity is used only as input to the HMAC-backed rate-limit key; raw IP
addresses are not stored in listener-request state or returned by the API.
A caller still inside the 30-second window gets `429` before any of the body is
read. The body is capped at 8 KiB before it is buffered or decoded (a larger
`Content-Length` is refused outright; a chunked or understated body is abandoned
as soon as it passes the cap), and a raw name over 240 characters or message
over 2000 characters is refused, never sliced; all three answer `413` in the
usual `{"ok": false, "error": ...}` shape and queue nothing.

When the app is served through Home Assistant Supervisor ingress, Supervisor
appends the caller chain in `X-Forwarded-For`. The station trusts forwarded
identity headers only when the direct peer is loopback or the Supervisor network
(`172.30.32.0/23`). In that trusted-proxy case it reads `X-Forwarded-For` from
right to left, skips blank/invalid entries and trusted proxy hops, and buckets on
the closest non-trusted hop. If no usable forwarded hop exists, it falls back to
a valid `X-Real-IP`, then to the direct proxy peer.

Direct callers from public networks or private LANs are not trusted proxies. For
them, `X-Forwarded-For` and `X-Real-IP` are ignored and the direct peer address
is the rate-limit identity. This narrow listener-request trust boundary is
separate from the `/admin` private-network access model below.

Admin (access follows the [Admin access model](#admin-access-model) below):

- `GET /admin`, `GET /dashboard`
- `GET /status`, `GET /api/capabilities`
- `POST /api/clip/keep` (keep the airing voice segment durably; voice-only),
  `GET /api/clip/keep` (list what is kept), `DELETE /api/clip/keep/{id}`
  (remove one kept moment)
- `PUT /api/media-sources/jamendo`, `POST /api/media-sources/jamendo/retry`
- `GET /api/setup/status`, `POST /api/setup/recheck`, `POST /api/setup/first-listen/players`, `POST /api/setup/first-listen/play`, `POST /api/setup/first-listen/receipt/retry`, `POST /api/setup/first-listen/verify`, `POST /api/setup/first-listen/listener-confirm`, `POST /api/setup/home-context-preview`, `PATCH /api/setup/home-context-choice`, `POST /api/setup/provider-check`, `POST /api/setup/save-keys`, `GET /api/setup/addon-snippet`
- `POST /api/shuffle`, `POST /api/skip`, `POST /api/purge`, `POST /api/stop`, `POST /api/resume`, `POST /api/trigger`
- `GET /api/pacing`, `PATCH /api/pacing`
- `GET /api/hosts`, `PATCH /api/hosts/{host_name}/personality`, `POST /api/hosts/{host_name}/personality/reset`
- `POST /api/credentials`, `POST /api/track-rules`
  - Standalone credential saves (`POST /api/credentials`, `POST /api/setup/save-keys`) return `422` and write nothing unless every value uses only letters, digits, and `. _ ~ + / = : @ -`. The start scripts `source` the `.env`, so any other character (quotes, `$`, backticks, spaces, `;`, Unicode line separators) could run as shell code on the next start. Existing `.env` lines are split on newlines only, so a hand-edited line the shell reads as one line stays one line. The add-on path is unaffected: it shell-quotes into `/config/secrets.env`, which is parsed and never sourced.
- `GET /api/listener-requests`, `POST /api/listener-requests/dismiss`
- `GET /api/search`, `POST /api/playlist/add`, `POST /api/playlist/remove`, `POST /api/playlist/move`, `POST /api/playlist/move_to_next`, `POST /api/playlist/load`, `POST /api/playlist/add-external`
- `POST /api/hot-reload` — reload `language_policy.py`, `prompt_world.py`, `relationship.py`, `transitions.py`, `fallbacks.py`, `station_name_guard.py`, then `scriptwriter.py` (leaves-first) in-place without stopping the stream. Requires `--workers 1` (importlib reloads only the worker that handles the request; multi-worker deployments get inconsistent results). `memory_extractor.py` is deliberately excluded — it holds live in-flight task/apply-lock state a reload would reset mid-extraction. Reload failures return HTTP 500 with `{"ok": false, "error_code": "reload_failed", "stream_status": "unaffected", "retryable": true}`; exception details and tracebacks stay in server logs. Check those logs, correct the module, and retry.
- `POST /api/homeassistant/labels/regenerate` — force a background refresh of generated device labels; returns `{"scheduled": true}`, `{"scheduled": false, "reason": ...}` when HA context or an Anthropic key is unavailable, or 409 if a refresh is already running.
- `GET /api/homeassistant/context-candidates` — admin-only sanitized Home Assistant preview; includes additive `entities` rows plus legacy `sent_now`, `candidates`, and `muted` arrays.
- `PATCH /api/homeassistant/entity-policy` — apply exactly one idempotent `muted` or `personal_moment_enabled` property to one Home Assistant entity; the response returns effective consent, policy revision, and the count of queued host breaks removed by a mute or a personal-moment consent revocation.

### Diagnosing provider fallbacks

`GET /status` includes a redacted top-level `jamendo` object with `enabled`,
the detailed provider `state`, `client_id_configured`, `client_id_source`
(`operator`, `bundled`, or `null`), `shared_access_available`, current
`noncommercial_acknowledged`, `terms_scope`, `provider_confirmation`,
`ready`, `in_flight`, last-success age, a coarse last-failure code, the lifetime
rejected count, and three fields describing the most recently completed
discovery pass: `rejected_this_attempt`, `dominant_failure_code_this_attempt`,
and an `attempt_rejections` breakdown keyed by code. Note that
`client_id_configured` no longer means the operator supplied one: the station
ships a bundled application ID, so an ID resolves on every install and the field
is true even when Jamendo is off. Read `enabled` for whether the source is on,
`client_id_source` for the resolved credential lane, and `shared_access_available` for
whether bundled access exists to fall back on. The per-pass fields clear
on success, on a settings change, and on Check again, so a prepared track never
carries a failure reason and a replaced run stops being explained. The dominant
code names whatever ended the pass, so it can name a timeout or provider failure
that appears in no breakdown key, and can be set while the count is zero. Every code is
checked against the provider's own `JAMENDO_FAILURE_CODES` set; an unrecognized
one degrades to `api_failed` rather than passing through. It never contains the
client ID, private stream URL, or raw exception.
The source row maps that detail to the five operational UI states documented in
[music-sources.md](music-sources.md#admin-states).

The same response returns a `runtime_status` object. It contains:

- `station_on_air` — listener-centric boolean that is true only when producer/playback tasks are alive, no listener-facing silence failure is active, the session is not stopped, and either a listener accepted a chunk from the current segment or an active listener is inside the bounded three-second handoff grace after the last accepted audio.
- `health_state` — backward-compatible runtime health state for blocked tasks, listener-facing silence, paused sessions, and provider fallback summaries.
- `presentation_reason` — `keyless_edge` when nothing else is wrong and the only fallback is the standard cast using the free Edge voices because no AI or voice key is set, otherwise `null`. The station status then doesn't warn about the voices or a missing key. `health_state`, `fallback_active` and the event history keep their values.
- `recovering` — true between a confirmed Force Start and whichever comes first: a listener accepting a chunk, an operator Stop, or a later successful Resume. The admin header renders it as "Starting". It is deliberately outranked by a paused session and by listener-facing silence, so it can never mask the failure Force Start exists to recover from.
- `providers` — current `audio_source`, `script_provider`, and `tts_provider` with `primary_provider`, `current_provider`, `fallback_active`, `recovery_mode`, `retry_in_seconds`, `action_guidance`, `current_reason`, and `switch_reason` fields per provider. `current_reason` says why the provider shown in *this* snapshot is selected right now; `switch_reason` and `last_switch_timestamp` describe the last listener-audible switch and are historical facts a fresh observation never rewrites. Both are operator copy — raw provider codes are translated before they reach the payload. `script_provider` populates the recovery fields so transient Anthropic errors read differently from circuit-breaker and `action_required` fallback; non-script providers keep those fields empty unless future recovery metadata is added.
- `recent_events` — last 10 provider switch/failover events with timestamps, reasons, and whether a fallback was active.
- `last_switch` — most recent provider change event, or `null` if no switches have occurred this session.
- `failover_events` — last 10 events where `fallback_active` was true.

`now_streaming` and `playback_epoch` are selected/readable truth: the file opened
and produced a non-empty chunk. They are intentionally published before delivery
so the timeline has a current selection, but they do not prove a listener heard
it. Listener-audible truth commits only when the stream hub accepts the first
chunk into at least one listener queue. That second boundary sets
`current_stream_audible`, updates `last_air_monotonic` and provider state, and
records rescue/continuity airplay. During the selected-but-not-audible window,
provider rows retain the last listener-audible source. `station_on_air` remains
true only for the bounded three-second handoff grace after prior accepted audio;
without that recent proof it stays false.

The Engine Room card in `/admin` renders this as two tiers: station health ("On Air" / "Paused" / "Error") and provider health ("Primary" / "Auto-recovering" / "Backup active" / "Free voices · Edge"). Structured log events (`provider_switch_event`, `provider_health_state`) are also emitted so log aggregators can alert on sustained fallback states.

A dead producer or playback task outranks everything in `health_state`,
including a pause — a paused station whose runtime task also died reports
`blocked`, because that fault needs attention before Resume can work. Below
that, a deliberate pause reads as ready ("Paused"), never as an error. Below
that, prolonged silence with listeners connected outranks a Force Start
rebuild: recovery state ends when a listener accepts audio (or when the
operator presses Stop, or a later Resume succeeds normally), so a Force Start
that never produces audio would otherwise hold a calm "Starting" while the
room hears nothing. A rebuild still in progress with no one waiting stays
yellow. The admin header applies the same ranking with one difference: it
checks the pause first, since the operator who paused is looking at it.

### Reading queue-rescue health ("running on rescue")

`runtime_status.bridge_health` reports how often the producer is bridging a
starved lookahead queue with rescue audio (cached, canned, or an emergency
tone). When a bridge fires the station is briefly not the real radio — audio
keeps playing, but it is rotation/canned fallback, not fresh content. The fields:

- `session_count` / `by_type` — lifetime bridge fires this session, split across
  `drain` (queue emptied mid-playback), `resume` (waking from a stopped session),
  `idle` (a listener connected after the station went idle), and `continuity`
  (safety audio reserved by a live control — skip, ban, purge, a mode toggle, a
  rotation edit — that went on to actually air). The `continuity` bucket exists
  because that path used to be completely silent on success: the station could
  bridge on it repeatedly while this row still read "Healthy", which is how a
  repeated song reached a listener before it reached an operator. It counts at
  **air** time rather than reservation time. Every live control reserves safety
  audio before it mutates the queue, and most of that audio is never heard
  because the real queue refills first, so counting reservations would cross the
  2-per-30-minutes threshold after two ordinary admin actions and report a
  healthy station as "running on rescue".
- `window_count` — **producer** bridge fires inside the rolling window
  (`window_seconds`, default 1800s / 30 min). `continuity` is excluded here.
  Air-time counting alone did not keep the false alarm away: reserved audio does
  often air, since it sits at the head of the queue right after the control, so
  two skips or bans in half an hour would still have flipped the row. A
  continuity fire records an operator action that the safety net covered, so it
  stays out of the alarm while remaining visible in `session_count` and
  `by_type`. Any future bridge
  type that fires on ordinary operator activity rather than station failure
  belongs in `_NON_ALARMING_BRIDGE_TYPES` (`web/streamer.py`) for the same reason;
  every new type feeds the window by default.
- `last_fire` — the most recent bridge `{bridge_type, source, timestamp}`.
- `queue_empty_elapsed_s` — how long the queue has been empty right now.
- `unhealthy` — `true` once **either** signal trips: `window_count` reaches
  `threshold` (default **2 bridges in 30 minutes**), **or** `queue_empty_elapsed_s`
  passes `queue_empty_threshold_s` (default **60s of continuous queue-empty
  time**, measured over `queue_empty_window_seconds`). `unhealthy_reasons` lists
  which signal(s) fired (`bridge_frequency`, `queue_empty`, or both). That is the
  documented line for "the station is running on rescue": one startup or resume
  bridge is normal, but repeated bridging — or a queue that stays empty — means
  the queue is starving (most visibly on the Pi, where normalization latency is
  high) and needs attention even though audio plays.

The Engine Room **Queue rescue** row renders this as "Healthy" or "Running on
rescue", with the window/session counts, the last bridge, and current
queue-empty seconds. A `producer_bridge_fire` structured log event is emitted on
every fire so log aggregators can alert on sustained starvation. Counts are
session-local by design and reset on restart. This is observability only — it
does not change scheduling, prefetch depth, or rescue selection.

`runtime_status.rescue_rotation` (authenticated only, no filesystem paths) shows
how the cached-music rescue is spreading itself across the warm cache so the same
song cannot air three times in twenty minutes when the producer stalls. A cached
song that airs as a rescue will not be picked again for a full hour of real time
(`cooldown_seconds`, 3600); rescue selection rotates through the tracks that are
outside that window, and when every candidate is still cooling it airs the one
heard longest ago rather than repeating the current song. Fields: `cooldown_seconds`
(the rest window, 3600), `tracked` (how many cached songs have aired as a rescue
this session), `cooling` (how many are still inside the cooldown), and `most_recent`
(the humanized label of the last rescue heard). The rotation is session-local and
resets on restart.

A song enters that rest window on the **first chunk a listener accepts**, not when
its segment ends. That matters because live controls (skip, ban, purge, a mode
toggle, a rotation edit) reserve safety audio at whatever moment the operator acts
— frequently mid-song. Stamping only at the end left a song that was two minutes
into a three-and-a-half-minute play looking like it had never aired, so a control
firing in that window could reserve the song already on the air. Both the
playback-gap rescue and the live-control continuity reservation now ask the same
shared question (`recent_music_identity_keys` / `is_recent_music` in
`mammamiradio/audio/norm_cache.py`) before picking a cached song, so the two paths
cannot disagree about what is currently playing.

Whether a caller may re-serve a recent song is now an explicit parameter
(`allow_recent_repeat`) rather than a property of where the code happens to live.
Each caller declares what sits below it on the ladder.

- `False` — the producer's music-first bridge rung, the first cache ask inside
  `_queue_continuity_bridge`. It has the packaged continuity clip and then the
  emergency tone underneath it, so re-airing the song currently on air is never
  its best option; it falls through to the rung below instead. The live-control
  continuity reservation reaches the same answer by a different route: it skips
  on-air and recently-heard cache files outright (`_is_recent_music`) rather than
  passing this flag.
- `True` — the second cache ask inside `_queue_continuity_bridge`, reached when
  there is no packaged clip; `_producer_error_recovery_segment`; and the
  playback-gap rescue in `run_playback_loop`. Below the first sits two seconds of
  emergency tone. Below the second sits `_blocklist_safe_last_music`, which
  recycles the last-known-good song and is therefore a guaranteed repeat. The
  third has nothing below it at all: `assets/demo/music/` is not packaged, so the
  bundled-demo rung is a no-op in every shipped container, and the packaged-clip
  branch sets `segment_ready`, which makes the 60-second forced-banter escape
  unreachable. A strict ask there means the same 4.4-second station ident on a
  loop while a playable song sits in the cache. At all three depths a song the
  listener heard recently is the better radio, so they ask permissively.

  `_queue_continuity_bridge` therefore appears in both buckets: its two cache
  asks sit at different depths and answer differently.

Permissive still prefers a non-recent candidate. `select_norm_cache_rescue`
returns a recent one only when the cache holds nothing else, matching the
pre-existing behaviour. The flag decides what happens once every candidate is
recent: decline and fall through, or serve the best available repeat.

That parameter is not cosmetic. Reaching for cached music first (above) made the
loose fallback reachable in a place it had never been: on a one-song warm cache a
drain bridge would have queued the song already playing, back-to-back, with
nothing in between — a worse repeat than the one this work exists to fix.

### Reading generated segment waste

`runtime_status.generation_waste` reports rendered audio that was discarded
before it started broadcasting — queue purges on source switch, chaos cutover,
operator stop/panic, bans, producer stale gates, and audio quality-gate rejects
(a rendered music/banter/ad segment that failed the pre-air quality check). The
fields:

- `total_segments` / `total_duration_sec` — lifetime discarded count and audio
  seconds this session.
- `recent_segments` / `recent_duration_sec` — discards inside the rolling window
  (`window_seconds`, default 900s / 15 min).
- `by_reason` / `by_type` — lifetime breakdown by discard reason and segment
  type (`stale_source` for a true source switch, `stale_playlist` for a song that
  left the rotation while it was being rendered, `quality_gate_reject`,
  `operator_stop`, etc.). `stale_continuity` is the expected companion of any
  Stop, Resume, Skip, or Panic: it counts work that was fenced off the air by a
  live control, so a burst of it right after an operator action is proof the
  fence held, not a new fault. Sustained `stale_continuity` with no operator
  activity is worth investigating. `stale_playlist` no longer fires for a pool that merely
  grew or was reordered: adding, shuffling, moving, or enriching the rotation
  leaves a finished render exactly as playable as when it started, and binning it
  cost minutes of Pi CPU while opening the gap the rescue ladder then had to
  cover. Only a removal or a ban invalidates it. Speech and rescue fills are never
  bound to a rotation row at all, so no playlist edit discards them.
- `recent_top_reason` — dominant reason in the rolling window (for "mostly …"
  copy in the admin card).
- `unproduced_segments` — discarded segments that never reached the produced
  counter, used only to keep the rough cost denominator from double-counting
  queued segments later purged.
- `estimated_waste_cost_usd` — rough proration of session API+TTS spend,
  clamped to the session total (it never exceeds what the session actually spent):
  `min(session_cost, session_cost * discarded / (produced + unproduced_discarded))`.
- `cost_basis` — plain-English explanation of the formula and its imprecision
  (count-based proration over-attributes cost to discarded music).
- `degraded` — `true` once **either** signal trips: the raw recent discard
  duration reaches `GENERATION_WASTE_DEGRADED_SECONDS` (default **120s**;
  compared before rounding, so `recent_duration_sec` in the payload is the
  rounded display value only), **or** `recent_segments` reaches
  `GENERATION_WASTE_DEGRADED_COUNT` (default **5**).

The Engine Room **Generated waste** row renders this as "Low waste" or
"Discarding often", with recent unheard segment count, duration in the window,
the dominant reason (shown with an operator-friendly label, e.g. "failed quality
check"), and the rough `estimated_waste_cost_usd` shown as an approximation. When
there are no recent discards the row drops the "mostly …" reason and shows plain
low-waste copy. Admin-only — absent from `/public-status`. Counts are
session-local and reset on restart. Observability only; does not change
scheduling or generation depth.

### Reading recent render timings

`runtime_status.render_timings` is a bounded, admin-only diagnostic trail for
completed producer attempts. It is absent from `/public-status` and never feeds
scheduling, queue admission, or playback. `retention` is the maximum retained
entry count (currently 20); `recent` is newest first. Each entry contains:

- `timestamp` — UTC completion time.
- `kind` — the attempted segment type.
- `outcome` — `produced`, `discarded`, or `failed`; non-produced attempts may
  additionally include `reason` (for example, a stale cutover or a quality-gate
  rejection).
- `total_elapsed_ms` — rounded wall-clock time for the attempt.
- `stages_ms` — rounded durations for any observed `source`, `normalize`,
  `script`, `tts`, `mix`, `quality`, `egress`, and `admission` stages.

Stage measurements are independently observed and can overlap, so their sum is
not a substitute for `total_elapsed_ms`. Every terminal producer branch closes
the current entry immediately, including a quality rejection, so the next
attempt cannot recast it as an unrelated delayed `abandoned` failure. This is
session-local observability only and resets on restart.

### Reading producer headroom

`runtime_status.producer_headroom` shows how full the lookahead queue is relative
to the configured runway target, so a starving queue is visible before it has to
bridge. The fields:

- `queue_depth` — segments currently queued (`-1` if the queue is not yet attached).
- `queue_capacity` — the queue's hard cap.
- `lookahead_target` — the runway target, `max(4, pacing.lookahead_segments)`
  (default `lookahead_segments = 4`); retained as queue-shape context, not the
  headroom decision.
- `buffered_audio_sec` — total seconds of audio already queued in the real
  playback queue, summed from segment durations (plus an active protected
  continuity slot when one exists). Only segments playback would actually
  accept count: a banned/blocklisted song, a companionship cue whose listener
  session has since moved on, or a file that is missing, empty, or not a
  regular file on disk contributes `0` seconds even while it still occupies a
  queue slot, so a queue that looks full on `queue_depth` alone can still show
  a thin `buffered_audio_sec`.
- `runway_floor_sec` — minimum ready-audio runway used by the continuity guard.
- `continuity_slot_sec` — seconds held in the capacity-exempt protected
  continuity slot (`0` when none is reserved, or when the reserved slot itself
  is no longer playback-valid); already included in `buffered_audio_sec`,
  surfaced separately so an operator can see how much of the runway is
  out-of-band safety audio rather than queued program.
- `headroom_ok` — `true` once `buffered_audio_sec >= runway_floor_sec` **and**
  the immediate head of the queue (or the continuity slot, if the queue is
  empty) is itself playback-valid. Unplayable segments never add seconds to
  `buffered_audio_sec`, but they can still sit ahead of playable ones in the
  queue — so the floor can be cleared entirely by playable audio seated
  *behind* an unplayable head, and `headroom_ok` stays `false` until that head
  clears, because playback would hit the bad segment first.
- `reason` — human-readable: `"ready runway"` or `"building runway"`.

The fields are operator-facing observability. The producer's own runway
governor makes the natural-pacing music-vs-speech call from a separate,
simpler seconds count (`_producer_buffered_seconds`) that sums raw queued
segment durations without the blocklist/companionship-session/on-disk
filtering described above — so `buffered_audio_sec` here and the count behind
a pacing decision can diverge when the queue holds an otherwise-unplayable
segment. When natural optional speech (`BANTER`, `AD`, `NEWS_FLASH`,
`STATION_ID`, `TIME_CHECK`) would run below the floor on the governor's count
while the bounded queue can still build more runway, the producer chooses
music instead. If the bounded queue is effectively saturated and still cannot
reach the seconds floor, the due speech is allowed so optional breaks do not
starve forever on short-track stations.

### Reading stream-delivery diagnostics

`runtime_status.stream_delivery` is a **private, admin-only** diagnostic surface
(authenticated `/status` only — it is never added to `/public-status`, and there
is no listener copy or operator control). It proves when the 4-second delivery
cushion (see [Delivery cushion](architecture.md#delivery-cushion-send-ahead-pacing))
absorbed a scheduling delay versus when it was exhausted, and distinguishes an
app-side segment outcome, a global pacing miss, and one lagging listener — all
without retaining any listener or Home Assistant identity.

Shape (all counters and lists are present from boot, zeroed / empty / `idle`
before anything is recorded; `slow_listener_drops.last_drop_at` is `null` until
the first overflow, because no timestamp exists yet):

- `target_lead_ms` — the send-ahead target the live pacer is running at (`4000`).
- `late_threshold_ms` — the lateness that records an event (`50`).
- `session` / `window_15m` — counts of `late`, `underrun`, `overrun_rebased`, and
  `total`, for the whole session and a rolling 15-minute window.
- `recent` — up to 20 coalesced recent pacing events. Each carries a `kind`
  (`late` = a late send the cushion still absorbed; `underrun` = the cushion was
  exhausted; `overrun_rebased` = an overlong stall was bounded to the recovery
  burst and the timeline rebased), timestamp, `lateness_ms`, `remaining_lead_ms`,
  `deficit_ms`, `segment_type`, `playback_epoch`, `listener_count`, a coarse
  generator `phase`/`kind`, and the HA refresh `in_flight` / `foreground_timed_out`
  / `stage` / `stage_elapsed_ms`.
- `recent_stream_outcomes` — up to 20 anonymous completed-send outcomes:
  timestamp, `segment_type`, classified `result`, `bytes_sent`,
  `starting_listener_count`, and `terminal_reason` (`eof`, `skip`, or
  `file_error`; `cancelled` for planned task shutdown; or `aborted` for another
  non-I/O interruption).
- `slow_listener_drops` — `session` / `window_15m` totals and `last_drop_at` for
  queue-overflow drops of a lagging listener (no identifier is retained).
- `ha_refresh` — the current coarse HA projection `stage` (`states_request`,
  `enrichment_wait`, `projection`, `idle`) and `stage_elapsed_ms`.

How to read it: a `late` event means the cushion did its job. An `underrun`
(also a rate-limited device-log warning, so it survives after the bounded status
history rolls over) means a stall exceeded the cushion and was audible; correlate
its coarse generator kind and HA `stage` to tell rendering pressure from an HA
projection. An `overrun_rebased` confirms a long stall was bounded and did not
compound into a catch-up burst. **Privacy exclusion list** — these rows never
contain raw HA states, labels, titles, segment IDs, listener IDs, IP addresses,
or prompt material; only timestamps, counts, durations, coarse kinds, and state
flags.

### Detecting a not-working provider key

A key that is present but invalid is validated actively, so the operator sees it
without waiting for a banter or TTS segment to fail. The active checks cover
`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `AZURE_SPEECH_KEY`/`AZURE_SPEECH_REGION`,
and `ELEVENLABS_API_KEY`.

- On startup or a key-save when an Anthropic or OpenAI writing key is configured, a single secret-safe
  provider probe (`check_provider_keys`) runs in the background — fire-and-forget, so it
  never delays boot or the first audio. Anthropic/OpenAI use minimal text probes; Azure Speech
  and ElevenLabs use voice-list endpoints, not billable synthesis. `POST /api/setup/provider-check`
  also checks voice keys on demand. Boot, save, and operator checks join the same in-flight probe for the
  current keys; a quick save-then-check does not send duplicate provider calls.
- The verdict is cached on the station state and exposed in `GET /api/capabilities`:
  `capabilities.anthropic_key_status` / `capabilities.openai_key_status`, and
  `provider_health.{anthropic,openai,azure_speech,elevenlabs_tts}.key_status`. Each is
  `"unverified"` (not yet checked, or a non-auth probe error such as quota/rate-limit/network),
  `"valid"`, or `"rejected"` (the provider actively refused the key with a 401).
- A 401 during script generation also sets `"rejected"`, not only the probe. The verdict stays until
  the key changes or the provider answers a later call; the retry backoff after a 401 only paces
  retries. While a writing key is `"rejected"`, `provider_health.{anthropic,openai}.degraded` (and
  `capabilities.anthropic_degraded` / `openai_degraded`) stay `true` with `retry_after_s` 0.
  Overload, quota, and network failures never set `"rejected"` and recover after their backoff.
- A `"rejected"` key reads in the Engine Room as a persistent **key not working — replace key**
  state, distinct from the transient time-based `anthropic_degraded` "suspended" fallback. When a
  rejected key is the only configured LLM key, `capabilities.next_step` steers toward replacing it.
- Admin capabilities and provider health expose `provider_probe_in_flight`. An unverified key
  reads as **Checking** only while a probe is active; an inconclusive completed probe asks the
  operator to check the AI connection again. OpenAI script failures have their own bounded
  breaker (`provider_health.openai.degraded` and `retry_after_s`), separate from OpenAI speech.
  A previously valid OpenAI key does not make AI hosts appear ready while its script breaker
  is active. `/public-status` does not expose these new diagnostics.
- The listener side never surfaces key health; if OpenAI is valid the station keeps sounding live.

For voice casting specifically, run
`.venv/bin/python scripts/audition_tts_voices.py --include-catalog --providers all` to generate local clips
and a manifest under `tmp/voice-auditions/`. Missing TTS-provider credentials are shown as skipped instead
of being hidden by the runtime Edge fallback.

### ElevenLabs V3 host-performance gate

No host currently ships on `eleven_v3`: Marco and Giulia were reverted to V2
after their V3 host-performance audition was rejected (recorded in the tracked
receipt `proof/2026-07-16-v3-host-performance.json`). If a host opts back into
`eleven_v3`, run this gate before an edge release — never infer V3 success from a
provider-key check or an ordinary live segment:

```bash
.venv/bin/python scripts/audition_tts_voices.py --v3-host-performance --providers elevenlabs --dry-run
.venv/bin/python scripts/audition_tts_voices.py --v3-host-performance --providers elevenlabs
```

The second command writes an ignored local manifest under `tmp/voice-auditions/`.
It pairs each host's V2-clean baseline with V3-clean plus its approved cues:
Marco (`energetic`, `curious`, `playful`) and Giulia (`dry`, `curious`,
`playful`). Review the clips for intelligibility, character fit, clean spoken
copy, and artifacts. A tiny local decisions JSON may then be joined with the
manifest using `--host-performance-manifest` and
`--host-performance-decisions`; the resulting tracked receipt contains only
model/cue identifiers, clean/rendered-text hashes, audio checksum/duration,
provider outcome, and controlled human disposition. It never stores raw text,
audio paths, or credentials.

The edge release gate is:

```bash
.venv/bin/python scripts/audition_tts_voices.py --verify-host-performance-gate
```

It fails unless every paired Marco and Giulia row was generated and accepted.
The receipt is immutable by default; use the explicit overwrite flag only when
replacing reviewed evidence. This proves the release candidate, not a running
Home Assistant add-on — update the add-on through its normal image path and
confirm its one planned restart separately.

## Recommended production shape

There is no blessed platform in this repo, but the sensible shape is:

1. Run the app behind a reverse proxy.
2. Bind the app on a private interface.
3. Require `ADMIN_PASSWORD` or `ADMIN_TOKEN`.
4. Persist `cache/`, `tmp/` where practical.
5. Monitor app logs.

## Admin access model

This section is the single source of truth for who may reach `/admin` and the
admin API. Two layers enforce it: a **boot check** (`_validate` in
`mammamiradio/core/config.py`) decides whether the process starts at all, and a
**per-request check** (`require_admin_access` in `mammamiradio/web/auth.py`)
authorizes each call. The tables below are the contract; the code conforms to
them, and the `tests/web/test_streamer_routes.py` admin-access group plus
`tests/core/test_config.py` bind tests pin every row (helper-level unit tests
live in `tests/web/test_auth.py`). Change a row here and in those two
enforcement points together, never one without the others.

Terms: **standalone** = any non-add-on run (local, Docker). **add-on** =
the Home Assistant add-on (`is_addon` true). **Creds** = `ADMIN_PASSWORD` and/or
`ADMIN_TOKEN`. **Private network** = loopback, RFC1918 LAN, Tailscale/CGNAT
(`100.64.0.0/10`), IPv4/IPv6 link-local, IPv6 unique-local (`fc00::/7`), and the
HA Supervisor network (`172.30.32.0/23`). A non-loopback bind is `0.0.0.0`, a
LAN/Tailscale address, or an empty `MAMMAMIRADIO_BIND_HOST` (listens on all
interfaces).

### Boot: does the process start?

| Bind host | Mode | Creds set? | Result |
| --- | --- | --- | --- |
| Loopback (`127.0.0.1`, `localhost`) | any | any | Starts |
| Non-loopback | standalone | none | **Refuses to boot** (config error) |
| Non-loopback | standalone | yes | Starts |
| Non-loopback | add-on | any | Starts (the add-on trusts its own LAN) |

The add-on is the only mode that boots on a non-loopback bind without a
credential. It is the operator's own Home Assistant box, so it trusts its LAN by
design — see the per-request table for what that LAN may then do.

### Per request: may this caller reach `/admin`?

| Caller origin | Creds configured | Result |
| --- | --- | --- |
| Loopback | any | Allow reads, and writes from non-browser callers (no `Origin`, no `Sec-Fetch-Site`: curl, scripts, HA `rest_command`) and from the admin page itself. A browser write is **`403`** when `Sec-Fetch-Site` is `cross-site`, when `Origin` is not same-origin, or when `Origin` is sent and the `Host` is not `localhost` or a literal loopback/private IP, unless it carries a valid `X-Radio-CSRF-Token` or `X-Radio-Admin-Token` |
| HA Supervisor net, add-on mode | any | Allow (no CSRF — Docker-internal, used by HA automations) |
| Private network (LAN / Tailscale / IPv6 ULA+link-local) | `ADMIN_TOKEN` set | Require `X-Radio-Admin-Token` header (`401` if missing/wrong) |
| Private network | `ADMIN_PASSWORD` set | Require Basic auth + CSRF on writes (`401` if wrong) |
| Private network | none | Allow read; CSRF token or same-origin required on writes |
| Public IP | none | **`403` reject** |
| Public IP | any cred set | Require that credential (`401` if missing/wrong) |

Two invariants this table preserves:

- **A configured credential is never bypassed by private-network trust.** If you
  set `ADMIN_PASSWORD` or `ADMIN_TOKEN`, a LAN/Tailscale client must present it —
  it is not auto-trusted just for being on a private network. The credential-less
  "allow read on the LAN" row only applies when no credential is configured.
- **Public IPs never reach `/admin` without a credential.** The credential-less
  LAN fallback is scoped to private networks; a public client is rejected.

- **Being on the station machine is not proof of a trusted page.** Any website
  open in a browser on that machine can post to `http://127.0.0.1:<port>`, so
  loopback writes that a browser marks as coming from another site are refused.
  If the dashboard itself shows "Cross-site admin write blocked", reload
  `/admin` and retry.

This model reads `request.client.host` raw, so the bind must not sit behind an
untrusted reverse proxy — one that rewrites the client address would make every
caller appear private and collapse the table above.

`ADMIN_TOKEN` is a header-only API credential (`X-Radio-Admin-Token`). A browser
cannot send it on plain navigation, so to open `/admin` in a browser on a
credentialed non-loopback bind you need `ADMIN_PASSWORD`; use `ADMIN_TOKEN` for
programmatic/API callers (HA `rest_command`, scripts).

The HA add-on ships with **no credential by default**: a direct LAN browser hits
`http://<ha-ip>:8000/admin` and lands in the credential-less private-network row
(read allowed, writes CSRF-guarded), while ingress and HA automations come in on
the Supervisor network. To require a credential on the add-on, set `admin_token`
in the add-on options; a configured token is then enforced even on the LAN.

The active First Listen/setup surface is stricter than the general matrix:
`GET /api/setup/status` plus setup recheck, listener confirmation, speaker
playback, privacy preview, privacy choice, entity privacy controls, provider
check, and key-save actions accept one of three proofs of origin, checked in
this order:

1. **`X-Radio-Admin-Token`**, for automation. Checked first and returns
   immediately on a match — no CSRF token is read or required on this path,
   because it is a caller-supplied secret, not a browser mechanism CSRF
   defends.
2. **Verified HTTP Basic admin credentials** (`ADMIN_PASSWORD` configured),
   **plus** the injected CSRF token. A credential is an unguessable secret a
   rebound page cannot manufacture, so this is the supported browser path for
   a custom hostname; CSRF is still required as a second proof the write came
   from this dashboard.
3. **A literal local/private IP host, or genuine Home Assistant ingress,
   plus** the injected CSRF token. This is the credential-less path, and it is
   host-restricted precisely because a per-process CSRF secret is no defense
   once an attacker can fetch a page from the rebound host and read the
   embedded token.

A custom hostname with no `ADMIN_PASSWORD` and no admin token is refused with a
`403` whose body is a structured object (`{"code":
"active_setup_host_untrusted", "title", "message", "action"}`) naming the fix,
rather than a bare string. A missing or stale CSRF token on paths 2-3 gets the
same structured shape under `active_setup_csrf_stale`.

## Docker

```bash
docker compose up
```

The `Dockerfile` builds a standalone image with Python 3.14 and FFmpeg. The container runs as a non-root `radio` user. `docker-compose.yml` maps `.env` variables and mounts a persistent volume at `/data` for cache, temporary work, and operator-supplied music in `/data/music`. Source checkouts default to `./music`; set `MAMMAMIRADIO_MUSIC_DIR` to override either layout. The local-library scanner runs every 60 seconds and **Rotazione → Local music → Scan now** triggers an immediate rescan without restart.

Both container builds install hash-verified runtime dependencies from the root `requirements.txt`, then install the application without resolving dependencies again and run `pip check`. Quality CI, the add-on media-proof jobs, and the Conductor workspace bootstrap use that same lock, installed after developer tools; the Mac launcher installs it without them. Regenerate the lock when changing runtime dependencies; changing only a lower bound in `pyproject.toml` is insufficient. The lock is also part of the Edge image-content check, so a previous image cannot represent a newer dependency set. Build-system dependencies are still resolved separately in pip's isolated build environment. The standalone contract-drift workflow remains a separate source-resolution check; the locked Quality suite includes the frozen integration tests.

The container binds to `0.0.0.0`. Set `ADMIN_TOKEN` in `.env` to pin a known
value. If it is unset, the entrypoint generates one and writes it to
`/data/admin_token` (readable with `docker compose exec mammamiradio cat
/data/admin_token`). The generated value is not printed in container logs. If
`/data` is not writable, set `ADMIN_TOKEN` before the next restart.

## Home Assistant add-on

The `ha-addon/` directory contains a complete Home Assistant app scaffold. Users add the repo URL in **Settings → Apps → Install app → ⋮ → Repositories**, then install "Mamma Mi Radio" from the Apps catalog.

Supervisor's stored app options are the sole durable authority for add-on admin
modes and pacing. Durable admin saves commit there before live state changes.
Transitions is the session-only exception: it has no Supervisor option and resets
to the configured startup value, on by default, after a restart.
`/data/options.json` is a Supervisor-generated, read-only startup projection:
the add-on entrypoint (`ha-addon/mammamiradio/rootfs/run.sh`) reads it, maps the
Supervisor-injected `$SUPERVISOR_TOKEN` to `HA_TOKEN`, overlays AI/TTS provider
secrets from `/config/secrets.env`, and starts uvicorn. Runtime code never writes
the projection directly.

Provider secrets in `/config/secrets.env` win over legacy option values per key.
AI/TTS fields and the Jamendo client ID are absent from both current add-on
schemas. Keys saved by older installs are recovered once from Supervisor's
stored settings via the Supervisor API and persisted into `secrets.env` at first
boot. A legacy Jamendo ID uses its own versioned migration marker, remains
disabled, and must be reviewed in **Motore -> Setup -> Music sources** before
acknowledged non-commercial use. Legacy extractor flags and environment
overrides are coerced off. A mode or pacing selection held only in memory by a
pre-fix build cannot be reconstructed after an update rematerializes an older
Supervisor value. The add-on binds `0.0.0.0` with no admin credential by default
and trusts its own LAN for admin access (see **Admin access model**); set
`admin_token` in the add-on options to require a credential.

The dashboard is accessible via HA ingress (sidebar). First Listen shows source readiness, plays the station on the current browser device, asks the operator to confirm audible sound, and only then exposes the filtered Home context preview and choice. Home Assistant speakers and AI-host keys are optional later enhancements.

Demo Radio uses recorded hosts without a writing key. The free Edge voices are online. When no AI or voice key is set and the only fallback is the standard cast using Edge, the station status shows no warning and identifies the route in details. The underlying fallback status and history remain available.

Listening and previewing do not require a key. Mentioning a detail needs a working AI writing connection, not just a voice key. On a new install, daylight comes from Home Assistant’s sun information. Weather needs exactly one unmuted, supported source (for example Met.no) with usable conditions, temperature and unit. Temperature is rounded to 5 °C bands. **Check again** requests a fresh preview without changing the saved choice or interrupting playback. Sharing covers eligible details as they change, including weather that becomes available later. It does not guarantee an on-air mention.

In active setup, `POST /api/setup/home-context-preview` with `{}` returns a private `X-Home-Preview` response header with `Cache-Control: no-store`. A reverse proxy in front of the station must pass this header on in both directions, or previewing and sharing won't work. Keep the header's value in page memory only. Send it back on `PATCH /api/setup/home-context-choice` with `{"enabled":true}`. Only the latest snapshot is valid, for at most five minutes. A new check in another tab, an expired preview or a changed policy can require another preview. On `preview_required`, use **Check again** before confirming. Both routes still require active setup access and the existing request protections. **Keep Home private** sends `{"enabled":false}` without a preview. It invalidates outstanding confirmations and cancels an in-flight preview read. A late response cannot turn sharing back on.

Operator local music in the Home Assistant app is the Media panel folder named by Music folder (default `mammamiradio`) when Media is mounted, and `/data/music` when it is not. Local Media songs are in a Home Assistant backup when that backup includes Media; a NAS library needs its own backup. `/data/music` stays in the app backup. Populate the folder the control room names; do not patch files into a running app container. The scanner runs every 60 seconds and **Rotazione → Local music → Scan now** refreshes it immediately.

First Listen progress is owner-only setup metadata under `/data/cache/state`
in add-on mode. Its receipt records milestones. The normal configuration path
stores the requested Home option; from 3.1.0, affected older
installations additionally require DB-local narrow consent before that option
can enable Home access. Receipt and compatibility I/O stay outside audio
startup. Unreadable or disagreeing evidence keeps Home reads off without
blocking radio playback.

When HA context is enabled, the station reads the Home Assistant state snapshot opportunistically before banter, ad, and news-flash generation (so the weather flash grounds in a freshly refreshed forecast), with a default full-state refresh interval of 300 seconds. A normal refresh gets a 2-second foreground wait (20 seconds on the first cold label/weather warm-up); when that wait expires, audio generation immediately uses the last prompt-safe snapshot while one producer-owned HA request continues for up to 30 seconds total. `/api/states`, optional registry metadata, and optional weather enrichment begin together; the optional calls are individually bounded, best-effort, and cannot extend that same total cap. A late valid reply is adopted only before a later eligible host segment, never into rendering or queued audio. At that adoption boundary its age is checked again: a completed snapshot that became older than `max(2 × poll interval, 120 seconds)` while waiting in the mailbox remains visible to the admin as stale, but its ambient prompt details and delayed one-shots stay withheld. The next fresh reply is a resynchronization and deliberately drops delayed full-context events, directives, interrupts, ritual/radio matches, and running gags. Timer interrupts use their independent lightweight entity poll and `timer` provenance, so stale full-context suppression cannot erase a current timer alert while Home context remains enabled. The add-on exposes **Host home context** (`ha_context_enabled`) separately from HA entity publishing: turning it off suspends full-state and timer polling, cancels Home-derived label/scene/memory work, removes unstarted Home-derived breaks, and clears public Casa moments while station entities can continue publishing. Audio already on air may finish to avoid dead air, but a revoked Home-derived segment cannot write post-air memory afterward. It does not send every entity to the script prompt: telemetry/config entities, unavailable states, free-text helpers (e.g. `input_text`), and sensitive domains such as trackers, cameras, and alarms are filtered first. Resident presence (`person.*`) is kept as home/away only, with GPS and identity attributes stripped, so the empty-home mood and explicitly sourced named-resident facts can work without leaking location; stream connections never authorize arrival or return copy. The admin Home context preview shows a sanitized slice of what hosts may use; Mute for future host use stores a local policy under `cache/state/ha_entity_policy.json` and removes that entity from future prompts, public Casa moments, reactive/timer triggers, label generation candidates, and running-gag inputs. It never interrupts audio already on air; when a muted entity — or one whose room-presence personal-moment permission is turned back off — supplied a selected Home Context Director fact, its matching unstarted host break is removed from the queue. The director gives casual banter one allowlisted ambient fact at most, holds its topic for 30 minutes after stream start, and can use a room-presence binary sensor only after the explicit preview permission; no extra HA polling is performed. This holds even when a HA refresh times out and the producer airs on a last-known context (`apply_entity_mute_policy` re-applies the live policy to that stale copy, since it bypasses `fetch_home_context`'s own filtering), and muting also purges any running-gag material already tallied for that entity before the mute, so a moment observed pre-mute cannot still be offered as a callback afterward. The remaining entities are scored and capped before prompt assembly. That same filtered interaction slice can also be included in the post-air memory extractor after generated banter streams cleanly, so future host memory is based on the final station script instead of queued drafts. The practical privacy/performance levers are muting specific entities, turning Host home context off when house state should not enter prompts or timer reads, increasing `ha_context_poll_interval`, or running without script-provider credentials to avoid durable AI memory extraction. When Home context, HA access, and an Anthropic key are all active, the display names and room assignments for non-sensitive, unmuted entities can also be sent to Anthropic once to generate radio-friendly labels; no sensor values, presence, or location are included, and the results are cached locally (`cache/ha_label_catalog.json`, owner-only) so each device is only looked up once. Home mood naming stays on the local heuristic ladder unless `MAMMAMIRADIO_HA_MOOD_LLM=true`; that experimental LLM path uses only the budgeted HA context slice, refreshes the generated scene name at most once per `MAMMAMIRADIO_HA_MOOD_TTL_SECONDS` (keeping the last scene on air while a refresh runs, with bounded staleness), and falls back to the ladder on disabled config, missing keys, timeout, rejection, invalid output, or while the station's Anthropic circuit breaker is tripped. The admin Engine Room shows fact-free director diagnostics and privacy filter counts; `/public-status` exposes listener-safe Casa moments only while Home context is enabled.

### Private Home compatibility: 3.1.0

Published 3.0.0 prepared private compatibility evidence for eligible existing
installations. 3.1.0 consumes that evidence; it does not export new
profiles or reconstruct missing household mappings.

Verification checks `cache/state/home_profile_v1.json`, its current-owner
permissions, installation evidence, and the matching database identity/content
binding. It runs outside audio startup. An interrupted export can finish only
when its existing file fully matches the database's pending intent. An old
success log or file existence alone does not establish readiness.

While verification is pending or unsuccessful, radio playback continues with
Home cues and background Home reads off. **Motore → Setup** shows the private
compatibility notice. Eligible installations may recover matching private
evidence; other older installations need later Home Profile support. Installing
3.0.0 alone does not guarantee recoverable evidence.

Unreadable evidence remains unresolved and is retried in the background.
Preview and sharing remain blocked until the read completes. Keep Home private
disables runtime access immediately; a pending check or failed write is reported
honestly and cannot create a permanent scope cap. A later successful read
preserves that explicit disabled choice.

After a completed check finds no usable profile, an affected installation can
choose daylight and weather after fresh
sound confirmation and a fresh narrow preview. This records a permanent narrow
scope that remains after revocation and takes precedence over any later profile
restoration. **Keep Home private** stops Home work immediately, revokes consent,
and saves the disabled option; persistence failures remain visible. Existing
installations already using narrow consent retain that behavior.

Keep `cache/mammamiradio.db` and `cache/state/` together in private backups.
Preserve the profile's owner-only permissions. Never transplant a profile from
another installation, edit conflicting evidence to force acceptance, or include
the private profile in shared diagnostics.

## Home Assistant entities

The preferred HA surface is the HACS integration under
`custom_components/mammamiradio`: it owns the registered
`media_player.mammamiradio`, exposes native controls, provides diagnostics and
Repairs, and adds `media-source://mammamiradio/live` for casting.

The add-on also pushes a basic `media_player.mammamiradio` plus sensor state
after each segment transition. The media-player heartbeat waits 30 seconds
before its first attempt; failures back off to 60, 120, 240, and at most
300 seconds until a real successful attempt resets it to 30 seconds. Skipped
heartbeats (debounced or with no due entity writes) keep the current interval.
Immediate playback-selection and stop-transition pushes run immediately; they
are not gated on the heartbeat timer. Unchanged auxiliary sensor payloads are
deduped between bounded recovery heartbeats to reduce HA Core REST churn. When the HACS
integration is installed, turn `ha_media_player_push` off so its registered
`media_player.mammamiradio` owns the id instead of the REST-pushed ghost; the
sensors keep flowing either way.

**Publishing health (admin-only diagnostics):** the admin-authorized `GET /status`
response carries `runtime_health.ha_publish`, an operator-safe summary of the
heartbeat above. Access follows the [Admin access model](#admin-access-model).
It is never present on `/public-status`, `/healthz`, or `/readyz`. Shape:

| Field | Type | Meaning |
|---|---|---|
| `enabled` | bool | Home Assistant is turned on in config |
| `status` | string | `disabled` / `unconfigured` / `idle` / `ok` / `degraded` |
| `reason` | string | `""` for `disabled` / `unconfigured` / `idle`; `"ok"` for `ok`; one of `transport` / `http_error` / `auth_denied` / `unexpected` for `degraded` |
| `failure_streak` | int | consecutive failed heartbeat/push cycles |
| `last_success_at` / `last_failure_at` / `last_attempt_at` | float \| null | unix timestamps |
| `message` / `next_step` | string | operator-safe copy and a concrete recovery action, worded for standalone vs. add-on installs |

The fields are sanitized: no raw Home Assistant response body, exception
text, token, or credential-bearing URL ever reaches this payload or the logs
behind it. Only the fixed reason/copy vocabulary above does.

These entities answer a much looser question than the control room does.
`binary_sensor.mammamiradio_on_air` reports only "has the operator stopped the
station" — it derives from the persisted stop marker alone, so it stays `on`
through queue starvation, a dead playback task, and even prolonged silence with
listeners connected. `media_player.mammamiradio` is nearly as loose: its state
derives from the stop marker plus a sticky `now_streaming` row that survives the
end of a segment, republished by the heartbeat (and immediately on playback
selection or a stop transition). The control room's
`station_on_air` requires a listener to have actually accepted audio (see
"Diagnosing provider fallbacks" above), so the entity and the admin header can
disagree for as long as a failure lasts, not just for a moment. For automations
that should only fire on audio a listener actually received, poll `/status` for
`station_on_air`; treat the entities as "the station is not paused", nothing
stronger.

| Entity ID | Type | State values | Key attributes |
|---|---|---|---|
| `media_player.mammamiradio` | media_player | `playing` / `idle` | `icon: mdi:radio`; pushed by the add-on by default; turn `ha_media_player_push` off when the HACS integration owns it |
| `sensor.mammamiradio_segment_type` | sensor | `music` / `banter` / `ad` / `news_flash` / `station_id` / `sweeper` / `time_check` / `off` | dynamic `icon` matching the current segment type |
| `sensor.mammamiradio_listeners` | sensor | integer | `icon: mdi:account-group`; `unit_of_measurement: listeners` |
| `binary_sensor.mammamiradio_on_air` | binary_sensor | `on` / `off` | `icon: mdi:broadcast` |

All four entities are labelled with the resolved station identity (`Mamma Mi Radio` by default, or the add-on `station_name` / `STATION_NAME` override): the media player's `friendly_name` is the station name itself (and it doubles as `media_artist` for non-music segments), while the sensors read `<station> Segment Type`, `<station> Listeners`, and `<station> On Air`. `/api/setup/status` exposes the same identity preview plus the stable IDs under `identity.stable_ids`. Entity IDs, unique IDs, media-source paths, and the `mammamiradio_*` attribute keys stay fixed regardless of the display name, so existing automations and dashboards keep working.

`entity_picture` is always an absolute image URL: the real album cover while a track plays, and the station logo for host talk, ads, and idle. The logo fallback matters because the HA media card keeps the last cover when `entity_picture` is removed — so without it the previous track's art would linger through a news flash. Override the logo per station with `artwork_url` under `[brand]` in `radio.toml` (must be an absolute `http(s)` URL; a relative path is rejected because HA resolves `entity_picture` against its own origin). Blank uses the bundled station logo.

**Cold-start note:** after a HA or addon restart, the media player reappears on the next successful heartbeat (30 seconds when publishing is healthy). Unchanged auxiliary sensors are republished by the bounded recovery heartbeat, or sooner when their state changes. Automations triggering on `state_changed` may miss the first segment after restart — add an `initial_state: playing` guard if needed.

**Lovelace media card:**

```yaml
type: media-control
entity: media_player.mammamiradio
```

**Automation example** (turn lights down when banter starts):

```yaml
trigger:
  - platform: state
    entity_id: sensor.mammamiradio_segment_type
    to: "banter"
action:
  - service: light.turn_on
    data:
      brightness_pct: 30
```

**Note:** REST-pushed entities appear in Developer Tools → States but not in the HA entity registry (Integrations page). HA Assist, Repairs, diagnostics, and media-source browsing require the HACS integration for registry visibility.

## Explainer page deployment

The interactive explainer (`docs/explainer/`) publishes to GitHub Pages at
`https://florianhorner.github.io/mammamiradio/` via
`.github/workflows/explainer-pages.yml`: on any `main` push touching
`docs/explainer/**`, the workflow tests, builds `dist/`, and deploys it.
The one-time setup (**Settings → Pages → Source: "GitHub Actions"**) is
already done; it is listed here because a deploy job fails with a
Pages-not-enabled error if it is ever switched back. The deploy job also
carries
`if: github.ref == 'refs/heads/main' && github.repository == 'florianhorner/mammamiradio'`,
so a `workflow_dispatch` from any other ref builds and tests but does not
publish, and a fork or other copy of the repository never deploys. The page is
static, reads no Home Assistant data, and streams nothing — it is not the live
station.

**The trigger is a path filter, so a change outside it publishes nothing.**
The filter is `docs/explainer/**` plus the workflow's own path, matching
`explainer.yml`. A commit touching neither lands on `main` without redeploying,
which is usually right, and is a trap exactly once: when the page and its
publish workflow arrive in separate pull requests, whichever lands second does
not match the filter and the site stays a 404 until someone dispatches by hand.
That is how this site first went live. After a change of that shape, run the
dispatch button against `main` and confirm
`https://florianhorner.github.io/mammamiradio/` answers 200. A green workflow
list with no run in it looks identical to a site that published.

The canonical link and the link-preview tags (`<link rel="canonical">` plus the
`og:` / `twitter:` tags in `docs/explainer/index.html`) are the one place the
deployed origin is written as an absolute URL, because scrapers fetch an
`og:image` verbatim instead of resolving it against the page.
`tests/rendered-html.test.mjs` asserts those four URLs agree, that no runtime
asset is pinned to the origin, that the og: and twitter: copy cannot drift
apart, that the card ships in `dist/`, and that the declared width and height
match the real PNG. `tests/repo/test_explainer_pages_workflow.py` holds the
main-only deploy gate and the path filter, and runs on every pull request.

## What is still not documented because it does not exist yet

- no systemd unit
- no launchd plist
- no production nginx or Caddy config (`start.sh` generates a temporary Caddy config for local development)
- no Fly/Render/Netlify config


## Model registry decisions

The weekly model watch honors explicit, dated legacy/unlisted holds in
`model_registry.toml` under `[model_watch.holds."provider.key"]`. Each decision
binds an exact model ID and status to a reason and a review deadline of at most
45 days. `python3 scripts/check_model_registry.py --report` shows accepted holds
alongside new findings; `--providers` still shows all raw drift. Deprecation,
retirement, unreadable sources and overdue reviews remain visible. Repeated
unchanged findings do not add weekly issue comments. The release gate still
checks review age and pin liveness separately. See [the release
contract](release-process.md#practical-sequencing-soak-hygiene) for the fields
and renewal rules.
