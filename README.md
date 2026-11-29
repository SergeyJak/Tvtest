# Tvtest | IPTV playback diagnostics

**Purpose:** identify why a single IPTV subscription intermittently freezes across Samsung, LG, and Android TV, before building or paying for a relay.

## First step: 2-minute local baseline

Download your *private* M3U playlist to your computer (not to this repository), and run:

```bash
python iptv_probe.py --playlist /path/to/playlist.m3u8 --rounds 8 --interval 15
```

Windows:

```powershell
py -3 iptv_probe.py --playlist "C:\Users\you\Downloads\playlist.m3u8" --rounds 8 --interval 15
```

The script requires Python 3.10+, no pip install. It selects 8 varied channels, tests several times over ~2 minutes, and writes `iptv_health_report.csv` with **no stream URLs or subscription tokens**. You can use `--channel "НТВ"` (repeat for multiple names) or `--limit 12 --rounds 12 --interval 20` for a broader test. `--dry-run` shows the selection without connecting.

For meaningful comparison, test the **same playlist twice**: once on a computer connected to the home router (Ethernet preferred), once on a VPS in the EU. Avoid running tests while someone is streaming the same subscription if concurrent sessions are limited.

## How to read the report

- `status`: `OK`, `HTTP_403`, `HTTP_5XX`, `TIMEOUT`, `NETWORK_ERROR`, `PARTIAL_SEGMENT`, etc.
- `manifest_ttfb_ms`: response time before the stream playlist started arriving.
- `segment_ttfb_ms`: delay before the first video byte.
- `download_mbps`: measured segment-transfer speed over the sample.

A strong connection speed alone doesn't rule out intermittent upstream stalls. Monitor multiple rounds and compare the home/remote results before enabling a relay. A relay can help if the route is bad; it **cannot** repair an upstream feed that has stopped delivering segments. Sending the entire stream through metered hosting can be expensive.


## Next step: 10-minute continuous HLS stall test

The first 64/64 startup checks were fast (p95 first-byte delays 87–127 ms) but
**cannot rule out freezes later in playback**. The continuous monitor follows
consecutive live media segments from a *single channel*, instead of repeatedly
sampling the beginning of the same segment.

Run from the machine that showed the previous clean startup result:


 ```powershell
python iptv_continuous.py --playlist forgpt.m3u8 --channel "НТВ HD" --minutes 15
```

If that name doesn't match, preview with `--dry-run` or use another channel name.
The monitor downloads video segments, so **data usage can be significant**.
Avoid watching on another device simultaneously if your subscription limits
concurrent sessions. Results are written to `iptv_continuous_report.csv`
without any stream addresses or subscription tokens.

Important result codes:

- `OK`: full segment received in less time than its playback duration.
- `SLOW_SEGMENT`: the full segment took at least its playback duration to download. Repeated cases can cause buffering.
- `STALE_MANIFEST`: the live HLS manifest has not advanced for at least three target durations (minimum 15 seconds).
- `MISSED_WINDOW`: the newest playlist no longer contains some expected sequences; may mean polling/downloading fell behind.
- `SEGMENT_HTTP_...` / `MANIFEST_HTTP_...` / `NETWORK_ERROR`: video or playlist request failed.
- `PARTIAL_CAP`: segment exceeded the per-segment safety cap (default 32 MiB); this is **not** proof of successful complete playback.

**Interpretation:** compare errors and timing with the exact moment TV freezes.
If the continuous test is clean during a TV freeze, investigate player buffer,
codec/bitrate, Wi-Fi, and device settings. If it fails on the PC too, test the
same channel from a second network before paying for a relay. A relay cannot
restore missing segments from the upstream provider.

## Local buffering gateway experiment (no VPS)

**First try changing Edem/iLook CDN in your provider's playlist settings.** Their
FAQ advises a manual CDN change if streams buffer on the automatic server.
For Latvia, compare Germany, France and Automatic using **the same channel**,
with one test at a time. Regenerate/update your downloaded playlist if necessary.

If the stream still stalls, try this single-channel diagnostic gateway. It
fetches full TS segments in the background and publishes them with a
45-second delay so the TV can play from the local cache. This does not repair
a consistently dead or very slow upstream stream. It adds roughly 45 seconds
(or more, depending on the player's own buffer) of live TV delay.

On your **home Windows PC**:


 ```powershell
ipconfig
python iptv_gateway.py --playlist forgpt.m3u8 --channel "VF Теория большого взрыва" --delay 45 --host 0.0.0.0 --advertise-host 192.168.1.100
```

Replace `192.168.1.100` with **your PC's actual local IPv4** from `ipconfig`.
Keep this PC powered on with the console open. Allow Python to listen on
**private networks only** in Windows Firewall; do not forward port 8787 on
your router. The gateway uses a random access token in its URL.

The process prints two links:
- `.../channels.m3u`: add this as a **new playlist URL** to Samsung, LG or Android TV (one test channel).
- `.../status`: open in a browser first. Wait until `"ready": true` before starting TV. Check `upstream_stalled`, `slow_segments`, and `last_error` if the picture still freezes.

Run without changing your existing playlist and compare the channel directly
vs the new buffered channel on the same TV. The buffer uses up to 128 MiB RAM
and downloads every segment of the selected channel, even with no TV connected.
Stop with Ctrl+C.

**Limits:** unencrypted MPEG-TS HLS only; unsupported tags (encrypted HLS,
fMP4 initialization maps, byte ranges, discontinuities and low-latency HLS)
are rejected explicitly in `last_error`. If the CDN stops generating
segments, the relay cannot invent missing video. One channel per running
gateway instance. Do not run a public streaming service or violate the
subscription's simultaneous-connection rules.

## Recovery after MANIFEST_HTTP_404

If a TV freezes and status shows `MANIFEST_HTTP_404`, the provider returned
**404 for the upstream HLS manifest**. Increasing `--delay` alone cannot fix
that. On the reported incident, 21 errors occurred and no new segments arrived
for 46 seconds. The stream was genuinely unavailable to the gateway at that time.

1. In Edem/iLook, keep Germany selected, then **download a fresh M3U** and
   replace your local `forgpt.m3u8` file. On another CDN, allow time for
   provider-side settings to take effect.
2. By default, the gateway now re-reads this local file after a manifest 404.
   If it contains a different URL for the same channel, it switches automatically
   without restarting the Python process.
3. For **fully automatic** refresh from your own authorized Edem playlist link,
   optionally supply its URL via an environment variable; the URL will not
   appear in process arguments, output, or GitHub files:

```powershell
$env:EDEM_PLAYLIST_URL = Read-Host "Your private Edem playlist URL"
python iptv_gateway.py --playlist forgpt.m3u8 --channel "VF Теория большого взрыва" --delay 45 --host 0.0.0.0 --advertise-host 192.168.94.109 --playlist-url-env EDEM_PLAYLIST_URL
```

The dynamic link must return a full M3U channel list and include **exactly one**
matching channel. A provider login page, a single HLS media manifest, or an
unchanged/expired playlist will not restore the missing video. The remote
playlist is fetched at most once per 20 seconds during 404s and is not stored.
The `--playlist-url-env` option is optional; without it, only the local
`forgpt.m3u8` is re-read on 404.

Monitor `consecutive_manifest_404`, `source_refresh_attempts`,
`source_changes` and `source_refresh_error` at the private status URL.
If the source stays unchanged and keeps returning 404, the provider/CDN must
restore the channel or provide another working stream; our gateway cannot
synthesize live segments. Never paste private URL or token into chat or a
public issue.

## Keep the same TV playlist URL across restarts

By default, the gateway now saves its LAN access token in
`.iptv_gateway_token` in the directory where it is launched. Restarting
with the same IP and port keeps **exactly the same** `/TOKEN/channels.m3u`
address. The token file is ignored by Git. Never publish the token or
forward port 8787 to the public internet.

**To preserve a link already entered into the TV before this change**,
copy just the token (the text between `:8787/` and `/channels.m3u`)
from the *existing* TV playlist URL into the local file **before**
restarting the upgraded gateway:

```powershell
# Run once in C:\Users\angular\IdeaProjects\Tvtest
$oldToken = Read-Host "Token from the EXISTING TV playlist URL"
Set-Content -Path .iptv_gateway_token -Value $oldToken -NoNewline
```

This is a local operation; do not paste your token into GitHub issues or chat.
After merging and `git pull`, stop the old gateway with Ctrl+C and restart
using the same `--host`, `--advertise-host`, and `--port`:

```powershell
python iptv_gateway.py --playlist forgpt.m3u8 --channel "VF Теория большого взрыва" --delay 90 --host 0.0.0.0 --advertise-host 192.168.94.109
```

The old TV URL continues to work. If you skip the one-time migration, the
first upgraded run creates a **new** token and you will need to update the
TV once; future restarts preserve that new link. If your PC's LAN IP
changes, reserve `192.168.94.109` for it in your router's DHCP settings.

To deliberately rotate access, stop the gateway, delete the local
`.iptv_gateway_token` file and restart. This invalidates older TV URLs.

## If TV freezes while upstream is healthy (ready: false)

A real incident showed `ready: false` with 15 cached segments, 124 MiB,
`last_error: null` and `upstream_stalled: false`. This can occur when a
previous upstream outage leaves a missing segment in the in-memory cache:
there are plenty of total segments, but not enough **consecutive** segments
to hold the full 90-second target delay. The old gateway then returned HTTP
503 for the local media manifest and could cause the TV player to stop.

The gateway now:
- Keeps a larger **256 MiB** cache by default, adjustable with `--cache-mib`.
- Requires the full configured delay when first starting, then temporarily
  reduces the effective delay to resume with 3 consecutive *newer* cached
  segments if a gap destroys the old delayed window.
- Does not advance the TV playlist cursor when somebody polls `/status`.
- Reports `contiguous_tail_segments`, `contiguous_tail_seconds`,
  `effective_buffer_delay_seconds`, `client_manifest_503`,
  `client_segment_404` and `seconds_since_segment_download`.

Use the same local IP, port and persisted gateway token to keep your existing
TV playlist URL:

```powershell
# Your EDEM_PLAYLIST_URL environment variable must already be set.
python iptv_gateway.py --playlist forgpt.m3u8 --channel "VF Теория большого взрыва" --delay 90 --cache-mib 256 --host 0.0.0.0 --advertise-host 192.168.94.109 --playlist-url-env EDEM_PLAYLIST_URL
```

If the upstream continues returning 404, this still cannot reconstruct missing
live video. If the TV player stops permanently on a previous 503, selecting
the existing channel again may be necessary after recovery. `ready:true`
means the gateway can publish its current media window; it is **not** a
guarantee that the TV is playing.

## TV stops while status says ready: true

`ready: true` means the gateway *could* serve some cached HLS. It does **not**
prove that the TV actually requested the gateway's media playlist.

If a TV stops and `last_published_sequence: null` with
`client_manifest_200: 0`, the current gateway process hasn't served
a successful `/index.m3u8` request. Verify the full **TV playlist URL**
printed by the currently running gateway is exactly what the TV has saved,
including the private token. An older token causes a local 404 without
incrementing `client_manifest_503` or `client_segment_404`.
An outdated PC IP or port causes connection failures, not 404.

The gateway now tracks private, aggregated HTTP response counters:
`client_playlist_200`, `client_manifest_200`,
`client_segment_200`, `client_segment_206`,
`client_auth_404`, and seconds since the last client HLS
request. It does **not** record client IP addresses, tokens or paths.
Poll `/status` from your browser and then start the TV channel:
`client_manifest_200` counts playlist responses. For successful segment
requests, check both `client_segment_200` (full) and `client_segment_206`
(byte range). Merely requesting `/status` doesn't increase them.

Separately, when `MANIFEST_HTTP_404` repeats, the upstream provider isn't
serving its live HLS manifest. Re-fetching the authorized Edem M3U can switch
to a newly returned channel URL, **but cannot restore** a feed when the
refreshed M3U still returns the same unusable URL (`source_changes: 0`).
Do not increase delay as a substitute for fixing repeated upstream 404s.

## Reliability fixes from Astra's offline review

The gateway now **keeps the older cached window** across a missing HLS
sequence, then moves continuously through the new run instead of freezing
until the full delay becomes available. Initial startup still needs the
configured buffer and never pretends that time spent with a stalled source
is buffered video.

**Important tradeoff:** after jumping over a missing segment, the current
process continues with a **smaller effective delay** for smooth playback.
It cannot magically regain 90 seconds of safety margin while broadcasting
at normal live speed. Check `effective_buffer_delay_seconds` in
`/status`. Restart at a convenient time to rebuild the configured delay;
the persisted gateway token keeps the television playlist URL unchanged.

On HTTP transport issues, partial `Content-Length` bodies are rejected,
chunked `IncompleteRead` errors are retried next polling cycle, and the
continuous monitor records `TRUNCATED_SEGMENT`, `SEQUENCE_RESET`
and `SEGMENT_INCOMPLETE_READ` without storing subscription URLs.
The quick probe records `EMPTY_SEGMENT` rather than reporting empty
HTTP 200 responses as OK. Relative segment URLs are resolved against the
final URL after CDN redirects.

The review fixes are covered by synthetic HTTP/playlist regression tests,
not by a guarantee against an unavailable Edem source.

## Try other channels on your current TV (multi-channel experiment)

The opt-in `iptv_multi.py` script creates a TV playlist containing **all** channels from
the private M3U. It starts a source HLS worker only for channels viewers
request, rather than pre-buffering thousands of streams. The original
`iptv_gateway.py` remains unchanged for direct A/B comparison.

In PowerShell on the Windows PC, stop the running gateway with Ctrl+C,
then launch the updated multi-channel gateway from the project directory.
Use the PC's current LAN IPv4 address for `--advertise-host`.

```powershell
Set-Location C:\Users\angular\IdeaProjects\Tvtest
# For remote playlist refresh, set EDEM_PLAYLIST_URL in this PowerShell first.
python iptv_multi.py --playlist forgpt.m3u8 --delay 90 --startup-reserve 30 --host 0.0.0.0 --advertise-host 192.168.94.109 --playlist-url-env EDEM_PLAYLIST_URL
```

For a local playlist only, omit `--playlist-url-env EDEM_PLAYLIST_URL`.

**Recommended HD trial:** leave off `--prewarm` so the original test channel
does not keep an idle upstream connection and occupy a slot. The
`--delay 90` value is the **target** when enough video has been cached.
On a cold channel the gateway gives the downloader up to three seconds
to build the preferred reserve. Downloads continue during playback.
The URL and token for the multi-channel TV catalog stay unchanged.

**HTTPS catalog links behind a reverse proxy (VPS experiment):** When
the gateway listens on `127.0.0.1:8787` and a separate HTTPS reverse proxy
serves `https://tv.example.org`, start the gateway with
`--public-base-url https://tv.example.org`. The catalog then advertises
HTTPS channel URLs instead of the internal HTTP address. HLS manifests
already use relative segment paths. Do not open port 8787 publicly or
put the upstream playlist/subscription credentials in the repository.
The catalog URL contains a bearer token; treat it as a password.
This flag only corrects playlist URLs: it does not configure TLS,
user accounts, access controls, or make the gateway internet-hardened.

**Existing TV favorite compatibility:** Some Samsung/LG apps remember the
old single-channel `/TOKEN/index.m3u8` and `/TOKEN/segment/NN.ts` URLs
even after the source switches to `iptv_multi.py`. When you supply
`--prewarm "VF Теория большого взрыва"`, those old paths remain valid
aliases for the **first prewarmed channel**. Other channels use
`/TOKEN/channel/ID/index.m3u8`. The private `/status` now shows
`legacy_manifest_requests`, `legacy_segment_requests`, and
`catalog_requests`:

- Increasing `legacy_manifest_requests` means the TV still uses its
  cached old one-channel URL, now repaired by the compatibility alias.
- Increasing `catalog_requests` means the TV actually fetched the new
  channel list; after that select a channel from the freshly loaded list.
- **All request counters at zero:** the TV is still not contacting this
  server, so check its saved playlist URL/IP and refresh or re-import it.
- If the old one-channel URLs should map to a different channel, put that
  exact channel first in `--prewarm`. No automatic guessing.

The printed `TV playlist URL` retains the **same token** from the local
`.iptv_gateway_token` and still ends in `/channels.m3u`. Refresh/reload
the playlist inside the TV app to see the full channel catalog. Some
players cache their previous one-channel M3U until re-imported. No new
token is needed when the same token file/IP/port are reused.

- Only activated channels consume bandwidth and memory; by default a
  maximum of **3 simultaneous upstream channels** (configurable with
  `--max-streams`). This limit is a technical safety cap, not permission
  to exceed an Edem subscription's actual concurrent-stream allowance.
- The prewarmed channel starts buffering immediately. Add another
  `--prewarm "Exact channel name"` for quick channel switching, but
  only if your subscription allows the resulting simultaneous sources.
- **Cold channel startup.** During the first three seconds after activation,
  the gateway can serve three consecutive complete segments as soon as the
  preferred additional reserve is cached (`--startup-reserve 30` by default,
  capped at `--delay`). From the three-second mark it can serve those three
  segments with any available reserve, including zero. If the third segment
  arrives later, playback can start as soon as it arrives. A retry shares
  the original activation time. Each HTTP request can wait up to
  `--startup-wait 18` seconds before returning 503.
- **Buffer during viewing.** The gateway uses available history up to
  `--delay` at startup and continues publishing at playback speed during
  a short interruption or refill. Extra segments downloaded in a burst can
  increase the reserve. A source producing video at playback speed cannot
  build additional reserve while the TV keeps playing. Check each channel's
  `effective_buffer_delay_seconds`. Prewarmed channels require the full
  configured delay.
- **Fast switching:** at the `--max-streams` cap, the gateway may reclaim
  the least recently used **non-pinned** channel if it has been idle for
  at least 20 seconds (`--switch-grace 20`). It never intentionally
  interrupts a recent viewer or a channel still handling a pending
  manifest request. If the old channel has a download in progress at
  the limit, its replacement waits for the worker to finish.
  Rapidly switching among four channels can still produce a temporary 503;
  allow old viewers to go idle.
- **Diagnostics:** `/status` now shows `warmup_successes`,
  `warmup_timeouts`, `stream_limit_denials`, and
  `recycled_idle_streams`; each channel also reports
  `client_manifest_503`, `client_segment_404`,
  `buffer_state`, `contiguous_tail_seconds` and
  `pending_requests`. Check both `client_segment_200` and
  `client_segment_206` when counting successful segment requests.
  `recent_client_segment_404` keeps the eight most recent cache misses
  for each active channel, including UTC time, requested sequence and the
  first and last cached sequences at the time of the request.
  A channel with successful segment requests but a black picture can
  be a player/codec compatibility problem: try ordinary HD/SD instead
  of UHD to compare.
- A non-pinned channel stops pulling upstream after 90 seconds without
  segment/manifest requests. Pinned prewarmed channels run until shutdown.
- With more than three recently active channels, new requests may receive
  HTTP 503 until an old channel becomes idle. Check `/status`.
- Filter the catalog to trial specific channels by repeating
  `--filter "name part"`. Example:
  `--filter "РБК" --filter "VF"`. Don't pass private source URLs as arguments.
- Cached media is **not** persisted to disk. RAM limit is per active
  channel (`--cache-mib 128`); total potential cache with three
  active channels is 384 MiB.
- This is a **LAN testing tool only**, not an internet-facing service.
  Never port-forward it to the public internet. Future VPS/family
  authentication, HTTPS, separate Edem accounts and multi-viewer shared
  cache are addressed in [ROADMAP.md](ROADMAP.md).

Current one-channel gateway behavior is preserved unchanged. To revert,
stop `iptv_multi.py` and start `iptv_gateway.py` again. The token remains stable.

## Diagnosing intermittent freezes across different channels

When the TV briefly pauses but the active stream is still `ready: true`
and `client_manifest_503/client_segment_404` are zero, do **not**
automatically blame the TV or upstream CDN. A successful subsequent HLS
manifest previously reset `last_error`, concealing the reason for
cumulative `errors` (e.g. 57).

The private `/status` for each channel now exposes:

- `error_breakdown`: sanitized counts by `SEGMENT_HTTP_404`,
  `SEGMENT_TIMEOUT`, `MANIFEST_HTTP_503`, etc.
- `recent_upstream_failures`: last 8 sanitized events, optionally with
  HLS media sequence and Unix timestamp; no account keys or source URLs.
- `last_upstream_failure` and `seconds_since_last_upstream_failure`,
  which survive subsequent successful manifest polls.
- `effective_buffer_delay_seconds`, `last_published_sequence`,
  `last_downloaded_sequence`, `latest_upstream_sequence`,
  `seconds_since_new_segment` and `seconds_since_segment_download`
  alongside existing client HTTP error counters.

During the next short pause, compare a previous and a fresh `/status`:
if error counts grow, investigate upstream transport and segmentation.
If published sequence stalls while downloaded segments advance, investigate
the gateway's HLS playback cursor. If both progress and client requests
succeed, the TV decoder or local network remains a possibility.
Avoid treating cumulative errors as evidence of *when* a freeze occurred.

The single-channel trial used a 90-second delay. For multi-channel tests
use `--delay 90 --startup-reserve 30`. During playback,
`effective_buffer_delay_seconds` in `/status` shows the duration of
uninterrupted cached video available beyond the playable window.

By default an on-demand channel may start after three seconds with three
segments. For a connection that slows down in the evening, add
`--require-startup-reserve` to wait until the configured reserve is available.
For example, `--delay 90 --startup-reserve 30 --require-startup-reserve`
waits for 30 seconds of video beyond the initial three segments. Set both
values to 90 to require 90 seconds. This also applies after a source URL
rotation. The first manifest request waits up to 18 seconds plus the reserve
in this mode. Set `--startup-wait` to override that HTTP wait. The player's
own timeout can be shorter, especially with a large reserve.

## Multi-CDN резервирование для всех каналов

Все три ТВ-кабинета используют свои подписки Edem как основной источник
**каждого канала**. При зависании эфира шлюз ищет тот же канал в резервном
кабинете и может переключиться на него, сохраняя
исходную ссылку телевизора и монотонную HLS-шкалу. Каждому CDN разрешён
не более чем один дополнительный зритель сверх его владельца.
Админка → CDN-монитор → выбор телевизора (Основной/Вадим/Кристина)
показывает отдельное состояние источников и журнал переключений. Подготовка регионов,
ограничения и быстрый откат: [MULTICDN.md](MULTICDN.md).

## Security

Repository is currently **public**. **Never commit** actual `.m3u`, `.m3u8`, `.env`, or reports, and never paste subscription URLs into issues or PRs. This repository contains no IPTV subscriptions or channel source links. The experimental gateway serves only on localhost by default; LAN exposure requires explicit --host 0.0.0.0 and a random access token.

## Roadmap: family IPTV service on VPS

See **[ROADMAP.md](ROADMAP.md)** for the phased plan: harden the current single-channel gateway, deploy on a permitted EU VPS, build a multi-channel catalog and shared caches, then add separate access for Sergey, Kristina and parents using authorized Edem accounts. Railway services remain untouched until a separate migration decision.

## Tests

```bash
python -m unittest discover -s tests -v
```


## HeySmart TV administration UI

A separate, read-only web dashboard is available in `iptv_admin.py`.
It shows gateway health, active streams, EPG coverage, and a searchable channel
catalog with categories. Admin sessions use a **dedicated private password**;
the TV playlist token is not shared with the browser. The admin server binds to
loopback only and requires the existing HTTPS reverse proxy for public access.

See [ADMIN.md](ADMIN.md) for the systemd service, Caddy/Nginx routing and setup.

## Viewing history and streaming incident log

The administration interface has **Просмотры** and **Ошибки и зависания** pages.
History uses anonymized HLS segment requests to estimate watching time by channel;
it is not direct proof of on-screen playback. Incident records include provider
errors, cache misses, startup timeouts, slow downloads, stream stalls and recovery.
The gateway stores records asynchronously in a private SQLite database when
`--telemetry-db` is enabled. See [TELEMETRY.md](TELEMETRY.md) for safe installation.

## Three independent IPTV cabinets

The admin panel now manages **three named TV cabinets** with independent source M3U URLs, random TV playback tokens and individual EPG XMLTV. The original first cabinet retains its existing playlist and token until reconfigured; remote M3U URLs are stored privately on the VPS, not in GitHub or public HTML. See [PROFILES.md](PROFILES.md) for the UI, secure setup and daily refresh timer.

## Live stream recovery and CSV incident export

The gateway backs off repeated 404/5xx manifest errors, refreshes outdated
provider HLS URLs and avoids mixing stale video segments after URL rotation.
The admin's **Ошибки и зависания** page can export all filtered events
as CSV and clear the incident table after confirmation without altering
viewing history. See [TELEMETRY.md](TELEMETRY.md).

### EPG metadata enrichment
The streaming XMLTV builder retains first-source schedule priority. Later matching listings can supply a missing description only when channel, start, stop and normalized title match; conflicting schedules and already-present descriptions are unchanged. Safe HTTPS channel icons from direct matches are retained. Build reports include programme description coverage, enriched count and icon coverage. Winning listings are staged in a temporary SQLite database, so extra temporary disk space is required; the existing published guide is replaced atomically only after a successful build. Single-source cabinets benefit from duplicate listings and icons where present; absent metadata requires additional compatible source feeds.

The streaming EPG matcher recognizes HD/SD/UHD/4K, explicit 50/60 fps/Hz markers and video resolution variants. It preserves country, regional labels, numeric channel identity, signed time offsets and original-language markers. Conflicting display aliases without an exact provider ID are rejected. No time-shifting or guessed regional schedules are generated.
