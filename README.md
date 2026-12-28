<p align="center">
  <a href="https://florianhorner.github.io/mammamiradio/">
    <img src="docs/banner.png" width="1280" alt="Mamma Mi Radio">
  </a>
</p>

<h1 align="center">Mamma Mi Radio</h1>
<p align="center"><em>Your own radio station. Naturally, the hosts are Italian.</em></p>

Marco and Giulia, two Italian hosts, run a late-night show mostly in English
on your hardware. They play music, bicker like old friends and read ads for
forty companies that do not exist. **[Start listening without a key](#first-listen).**

**Home sharing starts off** on a new Home Assistant install. Once you
hear the station, you can preview daylight and, if your only weather source
is usable, the weather with temperature rounded to the nearest 5 °C. The
hosts can't announce a finished timer or appliance on a new install.

Here's what broader sharing sounds like in the demo:

> *"Breaking news from the laundry room: it's done. It's been done for two
> hours. Nobody cares but us."*

## ▶ [Hear it happen: four half-minute moments](https://florianhorner.github.io/mammamiradio/)

**Sound on. No install, no account.** Each clip starts as ordinary radio, then
the house turns up as part of the show and the page reveals the invented Home
details behind the moment. These examples go beyond what a new install can
share. The demo never touches your Home Assistant.

Another minute and a half: **[three short films from Studio B](https://florianhorner.github.io/mammamiradio/shorts/)**: Archive Receipt, Jealous
Microphone, Third Chair. Synthetic voices throughout.

<p align="center">
  <a href="https://github.com/florianhorner/mammamiradio/releases"><img alt="Release" src="https://img.shields.io/github/v/release/florianhorner/mammamiradio"></a>
  <a href="LICENSE"><img alt="License" src="https://img.shields.io/badge/license-Apache--2.0-blue"></a>
  <img alt="Home Assistant OS app" src="https://img.shields.io/badge/Home%20Assistant-OS%20app-41BDF5?logo=homeassistant&logoColor=white">
  <a href="https://github.com/florianhorner/mammamiradio/commits/main"><img alt="Last commit" src="https://img.shields.io/github/last-commit/florianhorner/mammamiradio"></a>
</p>

I built this because a smart home is invisible to everyone who did not build
it. On my station, with broader sharing, the hosts teased me about an ignored
kitchen timer. A guest stopped the conversation to ask what the radio had said.
Nobody questioned the station until the hosts broke the fourth wall.

<p align="center">
  <img src="docs/screenshots/01-house-made-it-on-air.webp" width="960" alt="Broader sharing example: Marco and Giulia react to finished laundry alongside a Casa receipt. New installs cannot share laundry updates.">
</p>
<p align="center"><em>The laundry room made it on air with broader sharing, not with first-time setup.</em></p>

## Why it feels like radio

Marco and Giulia have a written relationship, recurring Studio B lore, station
imaging, music, and forty fictional sponsors. Home details enter as editorial
material only when there is something worth airing. The show keeps going when
the house has nothing to say.

On my own station, the hosts react to appliances finishing and to what is
playing in the house. I chose to share those details with the station. The
four public demos use invented data so you can hear that kind of exchange
without connecting your home.

Existing home-aware stations already use broader household context in cases
like the one above. Only older installations with a verified private profile
matching the original installation and database can recover that access.

Fresh installations start with Home context off under the default settings.
If you opt in, the hosts can draw only on daylight and one unambiguous weather
source, with temperature rounded to five-degree Celsius bands. New installs
cannot announce a finished timer or appliance. A key doesn't change that.

The station runs on your hardware. It is not a voice assistant and does not run
household automations. If you explicitly choose a Home Assistant speaker, it
asks that media player to play the stream. There is no Mamma Mi Radio account,
subscription, or project-operated analytics upload. Provider keys are optional:
add them for freshly written dialogue or premium voices.

**Status:** single maintainer; runs daily on the maintainer's own station.
This README describes Stable 3.2.1. The screenshots show the earlier design.

## First listen

Home Assistant Apps require **Home Assistant OS**, including Home Assistant
Green and Yellow. Home Assistant Container users can run the [Docker
alternative](#docker-alternative).

[![Add repository to your Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fflorianhorner%2Fmammamiradio)

You can also add the repository by hand. Open **Settings → Apps → Install app → ⋮ → Repositories**, paste
`https://github.com/florianhorner/mammamiradio`, and select **Add**.

Allow around a minute for the app to appear. It can take longer. Choose
**Mamma Mi Radio**, not **Mamma Mi Radio (Edge)**. One fresh 3.1.0 installation
on amd64 downloaded about 480 MB. Size and wait vary. Select **Install**,
then **Start** and **Open Web UI**.

No AI key is required for your first listen. Fresh installs open **First Listen**
at the producer desk (`/admin`). Returning installs open the control room;
you can find First Listen under **Motore → Setup**.

1. Select **Start my station**. A reviewed English opening plays
   `/stream?first_listen=1` on the current device for about 15 seconds, then
   hands off to the live stream.
   Use its speakers, headphones, Bluetooth, or AirPlay. You need no AI key or
   Home context. No HACS integration is required. Keep the listening tab open.
   Reloading or closing it can stop playback on this device.
2. Select **I can hear it** only after you hear Mamma Mi Radio. Select **I can't
   hear you** for [repair steps](docs/troubleshooting.md#first-listen-does-not-play-on-this-device).
3. **Make it yours** starts with a recorded evening scene that uses no details
   from your home. Select **Keep Home private** to finish without setting
   anything up. Otherwise select **Hear the evening**, then **Set up AI and
   Home**; **Skip this example** goes straight to that setup. There, add a
   writing key and select **Choose my Home details**, or select **Skip AI,
   choose Home details**. Select **Preview my Home** to check what's available
   without a key. If the preview contains only generic daylight and no usable
   weather, versions up to 3.2.0 may show **Let the hosts use daylight only**
   instead of **Share these details**. The daylight label describes what's available now. Either
   button allows weather too if it becomes available later. Select the
   sharing button to opt in, or choose **Keep Home private**.
4. Select **Listen to the station** to enter the `/listen` station page, or
   **Open station controls** to return to `/admin`. The handoff preserves the
   audio already playing. Install the [HACS
   integration](docs/integrations/ha-integration.md#optional-play-it-on-a-home-assistant-speaker)
   later if you want native `media-source://mammamiradio/live` playback on Home
   Assistant speakers. The [Music Assistant
   provider](https://www.music-assistant.io/music-providers/mamma-mi-radio/) can
   also play it as one live station with current and up-next metadata.

<p align="center">
  <img src="docs/screenshots/02-first-listen-private.webp" width="960" alt="Completed First Listen screen showing audio heard on this device and Home staying private">
</p>
<p align="center"><em>First broadcast complete. Home stays private.</em></p>

### Docker alternative

<details>
<summary>Run without Home Assistant OS</summary>

```bash
git clone https://github.com/florianhorner/mammamiradio.git && cd mammamiradio
cp .env.example .env
docker compose up      # ADMIN_TOKEN auto-generates if unset
```

Open `http://localhost:8000`. The starter music works offline. Add an AI key
when you want generated host conversations.

The stock Docker setup leaves external extraction off. Standalone installs can
add the `external-media` extra, but technical access does not grant media
rights. [Music](#music) lists where each kind of install keeps songs.

On a Mac, double-click `Start Radio.command` in the checkout. The first time,
it prepares `.venv`; after that it opens the station straight away.
`./setup-mac.sh` builds a Dock app from an environment that already exists,
and `./start.sh` starts one from the terminal.

#### Mac launcher

`Start Radio.command` needs Python 3.11 or newer and `ffmpeg`. With Homebrew
installed, the first run installs whichever of the two is missing.
When both are already installed, the launcher uses those copies.

The launcher installs the versions pinned in `requirements.txt`, then this
checkout; on a slow network that takes several minutes, so leave the window
open. Later double-clicks skip setup unless it stopped early, the checkout
moved, or `requirements.txt`, `pyproject.toml` or the launcher's setup steps
changed. Offline with such a change pending, the launcher starts the station you
already have if no new components are needed, and otherwise asks you to connect
first. `.env` and `music/` stay in the checkout.

#### Mac launcher recovery

Stop the station in its window and let any running setup finish. Then, from
the checkout root:

```bash
[ -f "./Start Radio.command" ] && [ -f ./mammamiradio/main.py ] && mkdir -p ./tmp && backup_dir="$(mktemp -d "./tmp/venv-backup.XXXXXX")" && mv .venv "$backup_dir/environment" && open "./Start Radio.command"
```

Outside a Mamma Mi Radio checkout the command changes nothing. Inside one, it
moves the old environment into a new backup directory under `tmp/`
(not a station you can run) and reopens the launcher. `.env`, `music/` and
earlier backups stay where they are.

</details>

## What each key adds

| You add | The station adds |
|---------|------------------|
| Nothing | Twelve packaged, credited tracks, station imaging, the 15-second First Listen opening, 15 prerecorded Demo Radio breaks, 12 recorded news flashes, and 7 finished fictional ads. Super Italian Mode has its own 6 breaks, 12 news flashes, and 4 ads. Those assets make no provider call; other stock copy can use keyless online Edge TTS |
| `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` | Written-on-the-fly banter, news flashes, and ad breaks for forty fictional brands. Billed to you; the control room shows a running estimate |
| `ELEVENLABS_API_KEY` | The premium cast on one key: Marco, Giulia, and most ad characters. Without it, every voice uses its free Edge double |
| OpenAI or Azure Speech credentials | Cloud voices for custom voices you configure yourself; the shipped cast uses neither |
| Working AI writing key plus shared Home details | Household-aware banter on existing home-aware stations. On new installs the hosts may mention daylight or weather, not timers or appliances. A voice key alone cannot write conversations |

Recorded ads rotate separately in each language. The station gives unheard
spots in the current round priority, and starts fresh on restart.

Provider usage is charged to the API account behind your key; OpenAI API
billing is separate from ChatGPT subscriptions. An OpenAI voice you configure yourself also needs a speech model
pinned in `model_registry.toml`; none ships pinned.

## Privacy

With the default Home-context setting, a fresh install starts off. The **Host
home context** choice is omitted and remains off until you hear the station,
inspect the filtered preview, and explicitly agree to share. Missing, muted
or unavailable sources can leave the preview empty. Weather needs exactly one
unmuted source with a supported condition, temperature and unit. If the
preview expires, preview again before sharing.

An explicit `MAMMAMIRADIO_HA_CONTEXT_ENABLED=true` operator setting overrides
that guided default, not the limits on what hosts can use. The station does not poll Home state for
host material while context is off. You can keep Home private without fetching
a preview. If you want household details on air, mute any entity the hosts
should ignore. Previewing does not publish the snapshot into host scripts or
send it to an AI provider.

Stock dialogue doesn't use your Home details. With sharing on and a working
writing key, the writing provider receives filtered Home details for host
scripts. The hosts may mention them, but there's no guarantee they will.
Anyone listening can hear what they say. If a Home-derived line uses online
speech synthesis, that spoken text also goes to the configured voice service
or Edge. Existing legacy
installations may also use Anthropic to generate labels from sanitized entity
metadata; optional AI mood naming sends a bounded Home-state summary. Post-air
memory is written only after generated material airs and only while Home context
stays on. Without a script key, no Home context reaches an AI writing provider.

Turning Home context off stops Home-state and timer polling. It cancels
Home-derived generation and memory work, removes queued Home-derived breaks,
and clears public Casa moments. Audio on air may finish to avoid dead air, but
it cannot write Home memory afterward. Home Assistant entity publishing can
stay on while host context stays off.

Mamma Mi Radio has no account system, central service, or project-operated
analytics upload, and no subscription. Operational counters and
the optional provenance ledger remain local. Paid AI calls use credentials you
supply; Edge is keyless but still online. In the Home Assistant app, saved keys
live in `/config/secrets.env`; the UI never echoes them. Provider-side processing
follows each provider's terms.

## Music

Normal rotation starts with the offline, attributed twelve-track starter
collection, so no provider account or network music source is required. The
listener shows the source, license, and modification notice for each track.
The Home Assistant app scans the Media folder named in its Music folder setting
(default `mammamiradio`) when Media is mounted, and `/data/music` when it is not.
The supplied Docker container uses `/data/music` and a source checkout
`./music`; set `MAMMAMIRADIO_MUSIC_DIR` to override a standalone install. The
control room names the folder in use; **Rotazione → Local music → Scan now**
refreshes it without a restart.

Jamendo is off by default. To enable it, acknowledge that your Jamendo API use
is non-commercial.
Provider confirmation for this station model remains pending. The station
prepares one track at a time and deletes it after play or cancellation. Jamendo
is not a recovery or restart source. Read [Music sources and rights
boundaries](docs/music-sources.md) before enabling it.

If a music source fails, packaged recovery clips keep the station audible.

## Make it yours

`radio.toml` defines the hosts, voices, pacing, and ad brands. The `/admin`
control room lets you reorder the queue, ban a song on air, change AI quality,
and switch between Festival, Chaos, and Super Italian modes. The default show
is roughly 75% English and 25% Italian; Super Italian switches the hosts to 100%
Italian. See the full configuration in [`.env.example`](.env.example) and
[Operations](docs/operations.md).

<p align="center">
  <img src="docs/screenshots/03-producer-desk.webp" width="960" alt="Producer desk with Marco and Giulia live, quick actions, and a short broadcast queue">
</p>
<p align="center"><em>The control room is there when you want it.</em></p>

## Operator checks

<details>
<summary>Health, readiness, and repeatable QA</summary>

`Producer started` means the engine started. `/readyz` stays at `503 starting`
until a listener accepts audio, returns `200` with `"ready": true` after that,
and reports `503 stopped` during an intentional stop. Queue depth and elapsed
time do not prove that anyone heard the station.

First Listen remains the human check: hear **Mamma Mi Radio** on the current
device. For branch development, use the [disposable Home Assistant
lab](docs/runbooks/first-listen-local-ha.md) to keep test state away from your
live home.

</details>

## Docs

[Interactive demo](https://florianhorner.github.io/mammamiradio/) |
[Pilot feedback](https://github.com/florianhorner/mammamiradio/discussions/831) |
[3.0.0 release snapshot](docs/status-quo.md) |
[Architecture](docs/architecture.md) |
[Music sources and rights](docs/music-sources.md) |
[Troubleshooting](docs/troubleshooting.md) |
[Operations](docs/operations.md) |
[Repo map](docs/REPO_MAP.md)

## Contributing

Issues and pull requests are welcome. Start with
[CONTRIBUTING.md](CONTRIBUTING.md). The merge-first protocol protects a new
contributor's patch from being refactored out from under them before it lands.

## License

The code is [Apache-2.0](LICENSE). Each bundled asset keeps its own license and
attribution. The [imaging attribution
file](mammamiradio/assets/imaging/ATTRIBUTION.md) covers station imaging.
Starter music uses CC BY sources from Incompetech (4.0) and Jamendo (3.0);
Jamendo facts are provider-reported. You remain responsible for the media your
station plays and the words it puts on air. See [Music sources and rights
boundaries](docs/music-sources.md).
