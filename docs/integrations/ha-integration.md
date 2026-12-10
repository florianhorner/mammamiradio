# Home Assistant integration (HACS)

`custom_components/mammamiradio/` is a HACS-installable Home Assistant
integration that turns the station into a first-class HA `media_player` entity:
live now-playing state plus the three transport controls the back end can
actually honor.

It complements the add-on. The add-on plays the audio and serves the
now-playing contract; this integration is the HA-native face of it.

This integration is optional. The First Listen flow, `/listen` page, and
`/stream` work without HACS. Install it when you want Home Assistant speakers
to play `media-source://mammamiradio/live`; that route is not required to
finish setup. HACS installation takes effect only after a Home Assistant
restart.

## What you get

- `media_player.mammamiradio` — a registered entity (not the legacy pushed
  ghost), so it appears first-class in the HA dashboard card picker with no
  YAML, and automations / voice can target it.
- Live state: `playing` while on air, `idle` when stopped, `buffering` while
  the queue fills. Title, artist, and artwork (station logo when a voice or ad
  segment has no cover).
- Controls: **play** → resume, **stop** → stop, **next** → skip the current
  segment. On Home Assistant OS these work automatically (the add-on trusts the
  Supervisor network); a remote or Docker install needs the admin token. Next is
  shown only while on air. A control that can't reach the station surfaces a
  clear error instead of doing nothing.
- **Media Source:** `media-source://mammamiradio/live` resolves to a signed
  Home Assistant stream proxy (`/api/mammamiradio/stream`), so Home Assistant
  automations, Music Assistant, and Follow Me Music-style speaker handoffs can
  play the station on real media players — the speaker only needs to reach Home
  Assistant, not the add-on directly — while `media_player.mammamiradio` remains
  the station control surface.
- Repairs and diagnostics for the common recovery paths: unreachable station,
  rejected admin token, and old REST-pushed media-player conflicts. The Repairs
  clear themselves once resolved and are removed if you delete the integration;
  the unreachable notice waits for a sustained outage, not a brief blip.
- One station per install (single config entry). To change the host, port, or
  admin token later, use **Reconfigure** (Settings → Devices & Services →
  Mamma Mi Radio → ⋮ → **Reconfigure**) — no need to delete and re-add the
  entity. A failed change keeps what you typed instead of reverting.

The add-on's `station_name` option changes the entity's friendly name, media
titles, listener UI, stream metadata, and default generated imaging copy. The
integration domain, entity ID, and media-source ID stay stable:
`mammamiradio`, `media_player.mammamiradio`, and
`media-source://mammamiradio/live`.

## Install the HACS integration for HA-native playback

If HACS itself is not installed and configured yet, complete the [official HACS
installation](https://www.hacs.xyz/docs/use/download/download/) first. Then add
Mamma Mi Radio as a custom Integration repository:

1. HACS → three-dot menu → **Custom repositories**.
2. Add `https://github.com/florianhorner/mammamiradio`, category **Integration**.
3. Install **Mamma Mi Radio**, then restart Home Assistant before adding or
   using the integration.
4. **Settings → Devices & Services → Add Integration → Mamma Mi Radio.**
   - **Host:** keep the default `local-mammamiradio` for the add-on on Home
     Assistant OS. For Docker, use the radio host's reachable address and its
     published port. A container name such as `mammamiradio` resolves only when
     both containers share a Docker network with name resolution. `localhost`
     inside the Home Assistant container refers to that container, not the radio.
   - **Port:** `8000` for the add-on or shared Docker network; for a published Docker port, enter the host port you mapped.
   - **Admin token (optional):** only needed for the play/stop/next controls.
     Use the same value as the add-on's `admin_token` option. Leave blank for
     now-playing display only.

## Let the HACS integration own the media player (optional)

Before the speaker test, decide which component should own
`media_player.mammamiradio`. The add-on pushes a basic "ghost" card after
segment changes and on its heartbeat — **on by default**. If you want the HACS
integration's registered entity to own that card, change the setting now. It
prevents two sources from competing to update the same player card; it is not
needed for Media Source speaker playback.

**Add-on → Configuration → turn off `On-air media player push`
(`ha_media_player_push`).**

The add-on then stops pushing `media_player.mammamiradio` (and deletes the stale
ghost once so this integration claims the id cleanly), while the
`sensor.mammamiradio_*` / `binary_sensor.mammamiradio_on_air` entities keep
flowing as before. If Home Assistant shows a Repair about a legacy media-player
conflict, reload the integration (Settings → Devices & Services → Mamma Mi Radio
→ ⋮ → **Reload**) to clear the notice. If you leave the push on, Media Source
speaker playback still works and the add-on keeps its basic media-player tile.

## Optional: play it on a Home Assistant speaker

Required First Listen proof is hearing the station on the current device.
This section is an optional later route: a physical `media_player` playing
`media-source://mammamiradio/live`. Confirm the room is audible yourself;
Home Assistant accepting the request is not firsthand confirmation. Complete
the following after you have installed the integration and restarted Home
Assistant. The media-player ownership choice above does not change this route.

1. Open the Mamma Mi Radio add-on Web UI. A fresh unfinished install opens
   **First Listen** automatically; completed installs review or repair it under
   **Motore → Setup**.
2. First Listen offers a recorded welcome, then an English Marco/Giulia opening
   when playback starts. Neither uses an AI key or Home details. **Music details**
   shows ready and optional music sources; unavailable legacy sources and idle
   backups stay in **Technical details**.
3. Open Home Assistant's own media browser: **Media → Mamma Mi Radio → Mamma Mi
   Radio Live**, and send it to one physical speaker — not
   `media_player.mammamiradio`. The equivalent service call is **Developer tools
   → Actions → Play specified media** with `media-source://mammamiradio/live`
   and content type `music`.
4. Wait for the room. Home Assistant accepting the request proves only that the
   service call was accepted; it does not mean the speaker was audible. Confirm
   the room yourself.

**Success:** the selected speaker starts playing the station. This proves the
Home Assistant media-source route (`media-source://mammamiradio/live`), not
browser playback.

The privacy decision is unlocked by the sound check on the current device, not
by this optional route: playing to a speaker here writes no First Listen
receipt. In First Listen, select **Keep Home private** without reading Home
state, or go through **Set up AI and Home** and **Choose my Home details** (or
**Skip AI, choose Home details**) to **Preview my Home** before **Share these
details**. The preview is a fresh,
detached read: it does not make the result available to host scripts or send it
to an AI provider. If Home Assistant offers only generic daylight, First Listen
discloses it as ambient-only and not meaningful personalization, and recommends
the private path. AI-host keys remain optional. Add a writing key during
**Set up AI and Home**, select **Skip AI, choose Home details** to continue
without one, or add it later under **Motore → Setup** with **Add new host
conversations**.

For branch development, use the
[disposable local Home Assistant lab](../runbooks/first-listen-local-ha.md)
instead of a live household. It keeps a reusable local HA install and real Mac
VLC speaker while allowing the radio's first-run state to be reset independently.
HA Container covers Core, the custom integration, Media Source, and audible
speaker playback; Supervisor, ingress, and add-on packaging require a later
disposable HAOS/add-on test.

<a id="first-listen-repair"></a>

### First-listen repair

If First Listen says the listening check was not saved, select **Save my sound
check**. That action only retries the local receipt write; it does not replay
the station or send another playback request. A refresh in the same app process
restores that recovery choice. If the app restarted and the unsaved proof is
gone, First Listen says so and asks you to refresh, then select **Start my
station** on this device once more.

If the privacy choice takes effect but its setup review is not saved, the live
choice remains in force. For the private choice, select **Save private choice
again**; this does not fetch Home state. For an enabled choice, make the required
fresh filtered preview, then select **Save shared choice again**.

If Home Assistant accepted playback but the room is quiet — this only applies
to the optional physical-speaker route above, not the current-device stream:

1. Give the speaker a few seconds, then check its mute and volume in Home
   Assistant. Mamma Mi Radio does not change either setting.
2. Confirm you targeted the physical speaker you intended, not
   `media_player.mammamiradio`.
3. In **Developer tools → Actions**, choose **Play specified media**, target that
   speaker, and use `media-source://mammamiradio/live` with content type
   `music`. You can also browse **Media → Mamma Mi Radio → Mamma Mi Radio
   Live**.
4. If **Live** is missing, reload the integration (**Settings → Devices &
   Services → Mamma Mi Radio → ⋮ → Reload**). If it remains missing after
   the required Home Assistant restart, recheck the HACS install and add-on
   connection.

If the room stays quiet, repeat step 3 with a different target speaker. First
Listen's own device controls are unrelated to this optional route and cannot
select or retry a physical speaker. For wider add-on connectivity problems,
follow the [Home Assistant app recovery
steps](../troubleshooting.md#home-assistant-app).

> Migration note: if you have automations that read the old pushed
> `media_player.mammamiradio` state, they keep working — the registered entity
> reuses the same id.

## How it works

The integration polls the add-on's read contract
(`GET /api/integrations/v1/now-playing`) every 5 seconds and maps it to the
entity. Controls POST to `/api/resume`, `/api/stop`, `/api/skip` with the
`X-Radio-Admin-Token` header. The media-source entry resolves to a signed
Home Assistant stream proxy, so speaker devices receive a HA-reachable URL while
the integration still pulls audio from the configured host/port plus `/stream`.
Use `media-source://mammamiradio/live` as a `media_content_id` for
`media_player.play_media`. See `docs/integrations/now-playing.md` for the
contract.

Example `media_player.play_media` usage:

```yaml
service: media_player.play_media
target:
  entity_id: media_player.example_your_speaker
data:
  media_content_id: media-source://mammamiradio/live
  media_content_type: music
```

**Long speaker handoffs:** the proxy URL Home Assistant hands a speaker is
signed and valid for 24 hours. A speaker streaming continuously keeps playing
past that, but if it drops and reconnects more than a day later (or after Home
Assistant restarts), that one speaker can go quiet. Start it again from the
media browser or your automation and it picks up a fresh URL. The web player and
the `media_player.mammamiradio` card are never affected.

## Play it through Music Assistant

Music Assistant stable 2.10.0 through 2.10.4 includes the Mamma Mi Radio provider.
Add it under **Providers**, give it the station's reachable base URL, and the
station appears as one entry under **Radio**. Live titles, hosts, and cover art
follow the contract in [now-playing.md](now-playing.md).

The provider remains **alpha**, as declared in the
[2.10.4 provider manifest](https://github.com/music-assistant/server/blob/2.10.4/music_assistant/providers/mammamiradio/manifest.json).
Availability in stable Music Assistant does not change that maturity label.
Older 2.9.x installations do not include it; update Music Assistant or use the
Media Source route above.

Two things to expect:

- **Transport buttons do not behave like a playlist.** This is one shared live
  timeline, so there is nothing to seek within: skip-forward has nothing queued
  after it, and skip-back reconnects you to the live point rather than rewinding.
  The provider already tells Music Assistant the stream cannot seek.
- **Turn off double levelling.** The station levels every segment before it
  leaves. If the playing speaker's **Volume normalization** is set to
  **Dynamic**, the audio is levelled twice and can lose some snap. Set it to
  fixed gain or disabled. See
  [troubleshooting.md](../troubleshooting.md#the-station-sounds-soft-or-flat-through-music-assistant).

## Home context and local records

Home sharing is separate from the HA connection and entity publishing. Fresh
installations (3.0.0 and later) share only daylight and one weather source after a preview
and explicit consent. Wider compatibility behavior and the next update's
private-profile check are described in the [add-on upgrade note](../../ha-addon/mammamiradio/DOCS.md#upgrade-note-next-update-not-part-of-300).

For verified broader Home access, sensitive domains and attributes are filtered
before prompts. Optional label generation can send non-sensitive entity names
and room assignments to Anthropic; it excludes sensor values, presence and
location. Generated labels stay in the owner-only local label cache.

The optional local provenance ledger can contain prompt inputs, generated
scripts, aired outcomes and operator choices. The add-on writes it under
`/data/cache/ledger/`; standalone uses the configured cache directory. Outside
the add-on, `MAMMAMIRADIO_LEDGER_ENABLED=false` disables it. Inspect records
locally and review their content before sharing them. See the
[operations guide](../operations.md) for filtering and retention behavior.

## Deferred to a later version

- A branded Lovelace card (`getEntitySuggestion`) — the built-in media-control
  card the picker already auto-suggests covers the common case.
