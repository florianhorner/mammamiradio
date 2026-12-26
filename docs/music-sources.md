# Music sources and rights boundaries

This is the canonical guide to where Mamma Mi Radio gets music, what the
software can prove, and what remains the station operator's responsibility.
It describes technical and attribution controls; it is not legal advice or a
certification that a particular broadcast is cleared in every jurisdiction.

## Source summary

| Source | Default | Persistence | What the project asserts |
| --- | --- | --- | --- |
| Bundled starter collection | On | Packaged with the app | Exact files and attribution are hash-pinned in the release manifest. Every derivative is attribution-only — CC BY 4.0 from Incompetech, CC BY 3.0 from Jamendo — and carries a modification notice. |
| Operator local music | Available when mounted | Operator-managed | Mamma Mi Radio makes no rights claim. The operator is responsible for the files and their use. |
| Jamendo transient expansion | Off | No audio or lease persistence | Jamendo reports the accepted track's source and CC BY 3.0/4.0 license. That report is attribution data, not a clearance verdict. |
| External extraction | Off; standalone extra only | Normal standalone cache rules | Technical access is not permission. Both current Home Assistant add-ons omit yt-dlp entirely. |

The code is Apache-2.0. That license does not replace the licenses attached to
audio, provider terms, public-performance requirements, or the operator's own
obligations.

## Bundled starter collection

The offline starter collection contains twelve tracks from two sources.

Six from Incompetech under **CC BY 4.0**, all by Kevin MacLeod: Long Time Coming, Realizer, Newer Wave, Laserpack, Andreas Theme, Limit 70.

Six from Jamendo under **CC BY 3.0**: Stuttgart (Portrayal), Smallest - Stories (Smallest), The Tide (Square a Saw), Dance with me (Manhat10), Stitches ft. Shane MauX (Lilly Wolf), Set Me On Fire (feat. Ashley Jana) (David Amber).

Both tiers are attribution-only. Nothing carrying a NonCommercial,
NoDerivatives or ShareAlike term can enter the bundle, and NoDerivatives is the
clause that disqualifies otherwise-suitable tracks: every bundled derivative is
normalized to a fixed loudness and re-encoded, which ND forbids distributing.

That boundary is enforced by name in three places: `_require_attribution_only_license` in `mammamiradio/media/starter.py`, `_require_jamendo_attribution_license` in the acquire tool (`scripts/starter-catalog.py acquire`), and the manifest gate in `scripts/starter-catalog.py check`. A catalog row's `provider` field selects the acquisition path (`jamendo`, or Incompetech when absent); Incompetech is keyless, while Jamendo needs a client ID because its API is the only place the licence is published. Maintainers change the manifest, source evidence, human audition record, and media proof together and never substitute unverified demo or fallback music. The exact crate is additionally pinned by `LOCKED_TRACKS` in `tests/media/test_starter.py`, so swapping a track is a deliberate test change and can never happen silently.

The single authority is
`mammamiradio/assets/starter/catalog.json`. It records the source page, exact
source and derivative hashes, ISRC, duration, license, attribution, acquisition
evidence, and modification notice. Runtime track metadata, listener credits,
package checks, and release proof derive from that manifest; there is no second
hand-maintained starter list. One small file beside it, `air_window.json`, only
says which start or ending the radio skips. It names a song by its hash in the
manifest.

The distributed files are normalized and transcoded for Mamma Mi Radio with no
musical edits.

One rule covers all twelve songs when they play. The radio airs at most
about 0.75 seconds of an almost silent start and about 4.5 seconds of an almost
silent ending. Almost silent means that every tenth of a second stays below
-45 dBFS (RMS level of the mono mix, (L+R)/2). This can shorten a very quiet
intro or the last part of a fade. Total silence may be left out completely, up to
0.25 seconds after the last sound.

Today the rule shortens four songs. The one by Portrayal loses 5.1 seconds at
the start and 1.0 seconds at the end. Of those by Kevin MacLeod, one loses 0.6
seconds at the start and another 0.1 seconds at the end. The one by Smallest
loses about 30 seconds of silence at the end. `air_window.json` names them and
gives the exact times.

The packaged files don't change and still contain these parts. The music credits
in the player mark the four songs as shortened, as their licenses require changes
to be indicated. Every other song plays in full. After a change to the songs or
the rule, maintainers measure all twelve again with
`pytest -m requires_ffmpeg tests/media/test_starter_air_window_audio.py`.

A release must prove all of the following:

- exactly 12 approved derivatives and no undeclared packaged tracks;
- at least 45 minutes total and no more than 75 MiB;
- 48 kHz, stereo, 192 kbps MP3 at the station loudness target;
- matching hashes, complete source evidence, and a full human audition record;
- every track plays once before the starter cycle repeats.

Physical Home Assistant Green cold-start evidence is a **separate, opt-in**
gate, not part of the above. It is described under "Physical device evidence"
below and is armed with `MMR_REQUIRE_HA_RECEIPTS=1`. A release cut without it
ships without that evidence, and the pre-release summary says so.

Until the exact derivatives, hashes, acquisition evidence, and complete
audition records are present, the strict release gate remains red. Tooling does
not fabricate or infer those human decisions.

## Physical device evidence (opt-in)

This gate is **off by default**. It has never been recorded; 3.0.0 shipped
without it by an explicit decision. Arm it with `MMR_REQUIRE_HA_RECEIPTS=1` on
`scripts/pre-release-check.sh` and on the tag workflows; unset, each reports the
waiver rather than a pass.

Armed, it requires 20 cold Home Assistant Green runs with the first accepted
non-silent starter byte reaching a connected listener at p95 no slower than two
seconds. That measurement is unchanged; only whether a release must produce it
before tagging has moved.

The ordinary pull-request gate runs one cold aarch64 launch in
`.github/workflows/pi-smoke.yml`; it does not require physical-device receipts.
Finalize version, changelogs, and all other cut content before recording.
Review-receipt admission is retired; historical files do not need refreshing.
For a stable release, start from the exact clean commit running on Home
Assistant Green and record twenty cold runs locally on that device:

```bash
for run in $(seq 1 20); do
  python3.11 -P scripts/ha-green-launch-smoke.py \
    --record-release-receipt proof/media/ha-green-release-evidence
done
```

Receipt mode detects Home Assistant Green through the aarch64 device tree,
refuses a dirty checkout, blocks outbound network access during every run, and
creates one immutable JSON file without overwriting prior runs. A slow but
accepted, attributed, non-silent observation is recorded and the individual
command still exits red, so the release validator can calculate the real
nearest-rank p95 instead of silently dropping outliers.

Commit only `proof/media/ha-green-release-evidence/run-*.json` after the
measurements, then rerun `make ha-green-release-proof` and `make pre-release`.
The hardware-neutral `mammamiradio-release-content-v1` profile covers sorted paths, Git modes, and blob bytes, excluding only HA receipt JSON. This prevents both stale
evidence and the impossible self-reference of asking a committed receipt to
name the commit that contains itself. The tracked
`proof/media/ha-green-release-receipt.example.json` is explicitly marked as an
example and never counts toward a release.

## Operator-supplied local music

Files in the configured local directory are labelled "Provided by the station
operator" in listener credits. They receive no clearance badge or implied
license, and upgrades never delete them.

The Home Assistant app reads the Media panel folder named by Music folder
(default `mammamiradio`) when Home Assistant mounts Media, and `/data/music`
otherwise. Songs in the Media panel are outside the app backup. A Home Assistant
backup includes local Media songs when that backup includes Media; back up a
NAS library separately. `/data/music` stays in the app backup. The supplied
Docker container uses `/data/music`. Source checkouts use `./music`. The
scanner runs every minute; use **Rotazione → Local music → Scan now** for an
immediate refresh.
If Media is not mounted and `/data` cannot be written, the app's
`/tmp/mammamiradio-data/music` fallback is not persisted in either backup.

Discovery recursively accepts MP3, M4A, MP4 audio, AAC, FLAC, OGG, Opus, and WAV.

Labels come from the file's own embedded title/artist tags first (read with
`ffprobe`, audio streams only, so embedded cover art can never name the song).
A missing tag falls back to an `Artist - Title.ext` filename, then to the
filename alone with a leading track number stripped and separators tidied —
`29-salvatore-on-everything.mp3` becomes **Salvatore On Everything**. An artist
is only ever taken from a tag or from an explicit `Artist - Title` filename,
never guessed out of a one-part filename, so a song with no artist anywhere
shows its title alone rather than a placeholder. Untaggable files stay
playable: a probe failure, a missing `ffprobe`, or an absurdly long tag just
falls through to the filename.

Tags are re-read only when a file's size or timestamp changes, so the
once-a-minute rescan costs nothing on a settled library. A first scan of a very
large or slow folder stops reading tags after 90 seconds and labels the rest
from filenames for that pass; already-read files keep their tag labels, and the
next pass picks up where it left off, so the folder settles over a few minutes
instead of holding up the station.

Renaming a file or editing its tags changes how the station identifies that
song. A ban placed before this release still holds — the previous identity is
derived from the path and checked alongside the new one — but a ban placed on
one spelling will not follow a later rename. Operators remain responsible for
provenance, licenses, and permitted use.

## Optional transient Jamendo expansion

Jamendo is an explicit, default-off option while written provider confirmation
for this station model is pending. To enable it, acknowledge that the API use
is non-commercial. This acknowledgement describes the operator's station, so
the checkbox is never preselected.

The station includes a Jamendo application ID. Jamendo issues one ID per
application, not per listener, and its terms reserve the right to delete
duplicate applications. Operators can provide their own ID for independently
authorized access; it overrides the bundled ID, and the admin panel shows which
one is active. Clearing it returns to shared access. A malformed environment or
startup-config override falls back with a warning; the admin rejects an invalid
new ID and keeps the current settings.

Jamendo counts requests per application or per requesting IP, and its reply
does not say which ceiling was reached. When the station is asked to slow down,
it reports that plainly and keeps retrying without presenting a credential
change as a fix.

Commercial, sponsored, affiliate, or monetized operation needs separate
authorization from Jamendo. Their radio documentation also requires a
commercial radio licence for direct or indirect commercial activity. Read the
[Jamendo API terms](https://devportal.jamendo.com/api_terms_of_use) before
enabling it.

Configure it in **Motore -> Setup -> Music sources**. On a fresh install the
card normally appears after the First Listen journey is finished, so the guided
setup keeps a single obvious action. There is one repair exception: if First
Listen has no playable music and live-chart tools are unavailable, **Open music
source setup** temporarily replaces the journey with this card. **Station
controls** returns to First Listen. A charts-capable standalone install instead
opens the visible chart controls in **Rotazione**. Saving applies live and does
not restart or interrupt the station. A client ID saved by an older version is
imported to owner-only secrets where possible, remains disabled, and requires a
fresh acknowledgement before use. The admin UI never echoes the ID. Bundled
users see **Use my Jamendo ID**; **Replace my Jamendo ID** and **Remove my Jamendo ID** appear only after an operator
ID is saved.

The transient boundary is deliberately narrow:

- discovery requests Jamendo's streaming `audio` field with `audioformat=mp32`;
  `audiodownload` is never used;
- only validated CC BY 3.0 or CC BY 4.0 candidates with approved Jamendo and
  Creative Commons URLs are admitted;
- one provider operation and one app-owned audio artifact may exist across
  fetching, normalization, ready, queued, and playing states;
- HTTP response bytes stay under the size cap in memory until FFmpeg admission,
  then pass through a nonblocking pipe; there is no raw input file or persistent
  metadata sidecar;
- the normalized artifact authorizes one playback attempt in the current
  process and is deleted after play, cancellation, disablement, a source
  change, validation failure, shutdown, or startup pruning;
- Jamendo audio and lease data never enter the persistent cache, SQLite,
  restart handoff, continuity/rescue, clips, derivatives, or offline access;
- at most one prepared Jamendo track is inserted after two starter/local
  tracks. If none is ready, base music continues immediately. When the base
  rotation is empty (no starter or local tracks available), this cadence
  gate is bypassed and a prepared track may insert immediately — there is no
  base rotation left to wait for.

An adverse written provider response disables the integration pending an
explicit reassessment. A positive response may inform a later change, but it
does not retroactively turn provider-reported facts into a universal rights
clearance.

### Admin states

The source row uses five operational states. They describe preparation, not
copyright status.

| Visible state | Provider detail | Meaning and action |
| --- | --- | --- |
| `idle` | disabled | Jamendo is off; starter and local music continue. |
| `blocked` | needs configuration | Confirm non-commercial use; if included access is unavailable, add an operator client ID. |
| `idle` (Jamendo on standby) | idle, parked after an unused track expired | Nothing is downloading. The next music slot that may carry Jamendo (after two base tracks, or at once when starter and local music are empty) prepares a new track, and **Check again** wakes it early. Base music continues; with no base music, that slot airs recovery banter while the track is prepared. No action needed. |
| `working` | idle, discovering, fetching, normalizing, queued, playing, or consumed | One single-use track is being prepared; base music continues. |
| `ready` | ready | One track is prepared for one play, then deleted. |
| `degraded` | transient provider failure | Base music continues; use **Check again** when useful. |
| `blocked` | provider-wide configuration or contract rejection | The candidate cannot be used; check again or turn Jamendo off. |

Individual rejected candidates increment the coarse lifetime rejected count and
a per-pass breakdown keyed by failure code, while discovery continues. The
breakdown is what the admin row turns into a plain-language reason; it is
cleared when a pass succeeds, and each pass logs its own tally once. Status and
logs never expose the client ID, private stream URL, or raw provider exception.

### Configuration API

Authenticated operators can use:

```text
PUT  /api/media-sources/jamendo
POST /api/media-sources/jamendo/retry
```

`PUT` accepts `enabled`, `noncommercial_acknowledged`, optional `client_id`, and
optional `clear_client_id`. Omitting `client_id` retains it; a non-empty value
replaces it; `clear_client_id=true` removes the operator ID and returns the
station to bundled access when one exists. Clear is credential-only: inside the
serialized write it preserves the latest saved enablement and acknowledgement
instead of trusting possibly stale request values. Without bundled access,
clearing the last ID turns the source off. `jamendo_client_id_required` (409) is reachable only when no
bundled ID exists and the operator has not supplied their own ID. Replace and
clear cannot be requested together. Durable intent is saved before the live
provider changes.

`retry` returns `202` when enabled and coalesces concurrent attempts. When
disabled it returns `409 jamendo_retry_disabled`.

New media endpoint failures use this shape:

```json
{
  "ok": false,
  "error_code": "jamendo_ack_required",
  "message": "Confirm non-commercial API use before enabling Jamendo.",
  "field": "noncommercial_acknowledged",
  "retryable": false,
  "next_action": "Review and confirm the current non-commercial acknowledgement.",
  "stream_status": "unaffected"
}
```

Locked codes are `jamendo_invalid_request`, `jamendo_client_id_invalid`,
`jamendo_client_id_conflict`, `jamendo_client_id_required`,
`jamendo_ack_required`, `jamendo_retry_disabled`, and
`jamendo_config_save_failed`. External-only add-on operations return
`external_media_unavailable_in_addon`; the retired `jamendo://` source returns
`legacy_jamendo_source_retired`; ineligible music clips return
`music_share_unavailable`. In every case, starter/local playback is unaffected.

## Optional standalone external media

yt-dlp is not part of the default package. A standalone operator may install
the optional extra deliberately:

```bash
python -m pip install -e '.[external-media]'
export MAMMAMIRADIO_ALLOW_YTDLP=true
```

The status is `operator_enabled`, never `cleared`. The resolver can technically
reach many sites, but that says nothing about permission to access, download,
or broadcast their content. Both current Home Assistant add-ons omit the
distribution, importable module, and executable, ignore legacy enablement, and
keep local search available. Listener requests that would require extraction
remain shout-outs instead of hidden downloads.

## Attribution and sharing

The listener's **Music credits** dialog shows the current track separately from
the complete included catalog. Bundled music links to its own source — Incompetech
under CC BY 4.0, Jamendo under CC BY 3.0 — with the modification notice. A song
the radio shortens is marked as shortened in both places. Jamendo shows provider-reported public source
and license links. Local files show the operator-responsibility statement.
Unsafe or missing URLs render as neutral text without an anchor.

Only a complete, single bundled-track window is eligible for music sharing.
Jamendo, local, mixed, partial, and unknown windows return
`403 music_share_unavailable`. A shortened song counts as complete once it has
played to the end of its window; the shared clip is the whole file, including the
parts the radio skips.
This restriction does not turn an eligible clip into a broader legal clearance.

Maintainers changing the starter collection must follow
[Bundled starter media](../CONTRIBUTING.md#bundled-starter-media) and run both
`make media-check` and `make media-proof` before proposing a release.
