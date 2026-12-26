> **The development channel, not the one to listen to every day.** It is
> pinned to the newest tested `main` image available when the maintainer cuts
> an Edge release, so it may trail `main`. Use it to try changes early and help
> catch problems; install **Mamma Mi Radio** for daily listening. The two
> cannot run at the same time, because they share port 8000.

<!-- shared-listing-body: byte-identical across Stable and Edge, enforced by scripts/validate-addon.sh -->

Marco and Giulia run a late-night Italian radio show, mostly in English, on
your own Home Assistant. They play music, argue like two hosts who have known
each other too long, and read ads for forty companies that do not exist. Open
it, select **Start my station**, and the show is on before you configure
anything.

![The Mamma Mi Radio listener page](https://raw.githubusercontent.com/florianhorner/mammamiradio/main/docs/screenshots/listener.png)

**With no key at all:** twelve credited starter tracks (about 47 minutes,
offline), 15 prerecorded breaks and 12 recorded news flashes from Marco and
Giulia, 7 finished fictional ads, the Modern Night Drive station sound, and your
own music from a folder in the Home Assistant Media panel. Super Italian Mode
has its own 6 breaks, 12 news flashes and 4 ads. Packaged audio makes no
provider call; other stock lines can use Edge TTS, which needs no key but does
go online.

**With an AI key:** Anthropic or OpenAI writes banter, news flashes and ad
breaks on the fly, billed to your own account, with a running estimate in the
control room. One ElevenLabs key gives Marco, Giulia and most ad characters the voices from the public
demos; without it, every voice uses a free voice.

**Your home:** sharing starts off. Once you hear the station, you can preview
daylight and weather without a key. Weather needs exactly one unmuted source
with usable readings. Temperature is rounded to the nearest 5 °C. The preview
can be empty. If you share, weather can become available later. The hosts
need a working AI writing connection to mention these details and may not
use them. You can choose **Keep Home private** instead.

The demo uses invented details to illustrate broader sharing. New installs
can't announce a finished timer or appliance, or tell you who just got home.
Only older installs with verified matching records can recover broader access.
The station isn't a voice assistant and doesn't run household automations.
No account, no central service, no subscription.

**Speakers:** the stream plays in the browser on the device you use. The
optional
[Mamma Mi Radio integration](https://github.com/florianhorner/mammamiradio/blob/main/docs/integrations/ha-integration.md#install-the-hacs-integration-for-ha-native-playback)
from HACS adds it as a media source for Home Assistant speakers.

Configuration, the guided first run, speaker setup and repair are in the
Documentation tab of the **Mamma Mi Radio** app, also online as
[the add-on documentation](https://github.com/florianhorner/mammamiradio/blob/main/ha-addon/mammamiradio/DOCS.md).
