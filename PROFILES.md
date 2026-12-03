# Five IPTV cabinets managed from the admin UI

The existing HeySmart TV admin page `https://tv.heysmart.lv/admin/` contains a **Кабинеты ТВ** tab with exactly **five independent TV cabinets**. Each cabinet can be renamed and configured with its own external M3U URL (EDEM/iLook or another authorized source), and has its own private TV M3U link. When XMLTV is configured or discovered from the uploaded M3U header, a separate EPG URL is generated for that cabinet.

## Existing TV link is preserved

**Cabinet 1 / Основной** initially uses the current local `forgpt.m3u8`, existing `.iptv_gateway_token` and current `epg.xml.gz`. No changes to the old M3U/EPG addresses. Set a remote M3U URL on cabinet 1 only when ready to switch its subscription source: the **public M3U link/token stays identical**, while the contents switch to the newly configured source. The original `forgpt.m3u8` file is untouched as a local backup. The original prewarmed stream is stopped when cabinet 1 switches to a different source.

**Cabinets 2, 3, 4 and 5** are initially inactive. Configure each through the UI to activate it. Each receives a different strong random TV access token and private on-demand streaming manager, with a conservative one-active-channel limit per cabinet (to avoid mixing subscriptions). There are no additional TCP ports, Caddy changes or separate VPS required. The gateway dynamically loads source updates from the private profile configuration.

## In the admin UI

1. Open `https://tv.heysmart.lv/admin/`, sign in, select **Кабинеты ТВ**.
2. Edit **Название кабинета** (for example «Мой ТВ», «Родители», «Кристина»).
3. Paste the original subscription provider's **M3U URL**. It must be a reachable public HTTP/HTTPS URL returning UTF-8 `#EXTM3U`. The server validates and caches a local copy before accepting the update. If an account is already configured, leave the M3U field empty to rename without replacing the source.
4. **EPG URL (optional):** if your provider supplies XMLTV separately, paste its URL; otherwise the app looks for `x-tvg-url` or `url-tvg` in the M3U header.
5. Click **Сохранить кабинет**. Copy that cabinet's **M3U** link into its television app. If the app does not auto-load EPG, copy the corresponding **XMLTV** URL into its EPG settings.

Provider URLs and secrets are **never returned to the browser after saving**. The UI shows the domain only, not the path/query. Public TV links do contain the cabinet's access token; share them only with authorized viewers. All configured source URLs and cached provider channel URLs live under owner-only `~/Tvtest/.iptv_profiles/` (directory 0700; files 0600; excluded by `.gitignore`). No source passwords go into GitHub, systemd arguments, HTML or logs.

## Deployment on existing VPS

This version is backward-compatible with your current Caddy route and systemd units. After merging the PR:

```bash
cd ~/Tvtest
git pull --ff-only
python3 -m unittest discover -s tests -p 'test_profiles.py' -v
sudo systemctl restart iptv-gateway.service iptv-admin.service
sudo systemctl is-active iptv-gateway.service iptv-admin.service
```

Restarting `iptv-gateway.service` briefly interrupts ongoing streams. Existing M3U and EPG links do not change. Do **not** paste any real EDEM URLs or TV tokens into the chat.

## Daily remote M3U and EPG refresh

Newly configured cabinets build their own EPG from their channel IDs asynchronously after saving. The admin UI may show **EPG подготавливается** until the first build finishes. `EPG ошибка` means generation failed, not that the M3U link is invalid. The guide generator uses streaming XMLTV and atomic files; failed refreshes do not overwrite the old guide. If no EPG source is supplied or discovered, no EPG URL is shown. Cabinet 1's old local EPG continues to use its existing timer until its source is switched.

Install one timer to refresh configured profile sources and individual EPG guides every day, without restarting live streams:

```bash
cd ~/Tvtest
sudo cp deploy/iptv-profile-refresh.service.example /etc/systemd/system/iptv-profile-refresh.service
sudo cp deploy/iptv-profile-refresh.timer.example /etc/systemd/system/iptv-profile-refresh.timer
sudo systemctl daemon-reload
sudo systemd-analyze verify iptv-profile-refresh.service iptv-profile-refresh.timer
sudo systemctl enable --now iptv-profile-refresh.timer
systemctl list-timers --all iptv-profile-refresh.timer
```

The 04:45 UTC refresh is low priority and sequentially processes the configured cabinets. Each cabinet keeps its own XMLTV file; generated EPG is not interchangeable between cabinets. The existing `iptv-epg.timer` can remain active for the legacy local cabinet. If you switch cabinet 1 to a remote M3U, that legacy timer is no longer needed (but may be kept until you verify the new EPG works).

## Checks without exposing tokens

```bash
curl -sS -o /dev/null -w 'Admin: %{http_code}\n' https://tv.heysmart.lv/admin/
sudo systemctl is-active iptv-gateway.service iptv-admin.service
ls -ld ~/Tvtest/.iptv_profiles
```

Expected: Admin 200, both services active, directory permissions `drwx------`.

## Technical limitations

- The gateway is a shared server, but cabinet URLs, upstream sources, channel lists and EPG are isolated. If the same channel appears in multiple cabinets, telemetry distinguishes the cabinet as well.
- A provider's limit on simultaneous streams still applies to each provider account. Each new cabinet has a one-channel gateway limit; this is not a bypass of subscription limits.
- Source updates are validated before saving, but replacing cabinet 1's M3U immediately switches its playlist contents; do so when live TV interruption is acceptable.
- The admin password is still one shared administrator login; these four **cabinet profiles are not separate administrator accounts**.

### Safe EPG trials
Run `nice -n 10 python3 -B iptv_profile_jobs.py --slot 2 --dry-run` (optionally with `--extra-epg-source`). This builds a temporary candidate, compares valid listings and channel coverage with the published guide at a single UTC instant, reports added/lost channel counts and examples, then deletes the candidate. No EPG publication, M3U refresh, profile error-marker change or playback restart. The normal generation lock still serializes the job; downloads and temporary disk usage are real. The baseline can contain listings from an earlier refresh, so differences are not necessarily attributable solely to the proposed source or matcher.

### Primary shared-link multi-output pilot (opt-in)
The default single tuning per cabinet remains unchanged. To trial multiple televisions sharing cabinet 1, stop playback on all TVs, create `.iptv_profiles/multi-output-1.enabled`, restart only `iptv-gateway` and `iptv-admin`, then reopen the playlists. The flag is read at gateway startup. Different channels use isolated HLS timelines; viewers of the same channel reuse a worker and timeline. Use distinct `?device=parents-tv` and `?device=my-tv` on the M3U URLs when supported: explicit identities permit safe immediate retuning at capacity. Ordinary shared links work for different channels, but IP/UA cannot reliably distinguish TVs; old anonymous channel tunings expire by inactivity. A full upstream subscription may reject new channels instead of interrupting active viewers. This does not increase provider capacity or guarantee seamless audio/video when switching between incompatible sources. TV counts in the monitor are estimates. Remove the flag and restart both services during a viewing break to roll back. No EPG changes.

### Television overview
The authenticated overview distinguishes output viewers, configured CDN cabinets and incoming workers. Every active virtual HLS viewer gets a card with its channel, cabinet, selected source, source buffer and error counters. Explicit device IDs provide stable identities; legacy IP/UA signatures are estimates and cannot reliably distinguish TVs sharing the same network and player. Rename a card to persist an admin-only label in `viewer-labels.json` (private permissions). No raw device IDs or network signatures are sent to the UI. The source buffer and errors are not measurements from the physical TV. Native HLS playback without a Multi-CDN session is not counted as an identified TV.

### Two upstream streams per cabinet (opt-in)
Only enable after verifying each provider subscription permits two simultaneous different channels. Create `.iptv_profiles/two-streams-per-cabinet.enabled` before restarting the gateway during a viewing break. The legacy primary and all configured cabinets then use exactly two upstream slots each (eight total when all four cabinets are configured); the primary multi-output marker is independent. Other cabinets retain their dedicated tuning semantics. If capacity is exceeded, requests may be rejected rather than evicting another viewer. This does not increase provider entitlement or resolve A/V decoder/timestamp issues. Remove the marker and restart the gateway to restore the original limits. No EPG changes.

### Fourth independent cabinet
On first startup, the profile store appends an unconfigured fourth cabinet under the existing exclusive lock. Slots 1–3, their tokens, snapshots, EPG, source settings, revisions and monitor key stay unchanged. The original three-profile JSON is saved once as the private file `.iptv_profiles/profiles.pre-cabinet-4.json`. Existing tokens remain valid. Do not roll back to a three-cabinet executable with a four-row configuration; review and back up the current configuration before any downgrade (the pre-migration backup does not contain subsequent edits).

Configure cabinet 4 in the admin with a distinct authorized subscription, give it a name, then use its new M3U link in the intended TV app. With the existing two-stream marker it has two upstream slots. For the stability trial cabinet 4 uses only its own source and cannot be borrowed as a standby by cabinets 1–3. Other cabinets retain their previous reserve routing. The fourth cabinet remains unconfigured until the operator explicitly enters a provider M3U; no existing subscription is copied. EPG refresh, incident history and viewer monitoring include slot 4. No new port or VPS is needed.

### Optional smart single reserve (four cabinets)

Default behavior remains unchanged, including the isolated fourth cabinet. To opt in after checking the working configuration and arranging a viewing break, create `.iptv_profiles/single-reserve.enabled` and restart the IPTV gateway. Leave the existing two-stream and primary multi-output flags unchanged. Removing the single-reserve flag and restarting restores the previous reserve policy, including cabinet 4 isolation. No changes to M3U/EPG tokens, segment format, buffer sizes or client playback.

In this mode each active home/channel tuning can allocate at most one foreign reserve, including cabinet 4. A cabinet accepts at most one foreign reservation across tunings; an owner can reclaim standby capacity. Already-running matching healthy sources are preferred, ranked by observed errors, slow segment count, freshness and contiguous buffered duration. Cold candidates have unknown quality and are chosen by occupancy with deterministic tie-breaking. There are no speculative simultaneous downloads or extra provider probes. A serving reserve stays assigned while its virtual playlist advances or its cache can publish unseen segments. A stalled virtual playlist can trigger rotation even if downloads are fresh. After the startup grace (at least 45 seconds or the configured startup reserve plus 20 seconds), a continuously unready/stale reserve must remain unhealthy for 25 seconds before replacement; the rejected slot is cooled down for 120 seconds for this tuning. Replacement is attempted only when another eligible candidate is available, and unused standby workers are released before a new one is started. Live owner workers are never closed merely to change a reserve. Existing mux failover rules still apply, including the 18-second playback-switch cooldown and preference for a ready home source when selecting a new source. A healthy source already serving playback is not switched just to chase a better score. Missing, busy or incompatible reserves do not prevent playing a healthy home source.

Quality ranking is based on currently observed worker counters, not a persistent quality leaderboard; the selection is not guaranteed to identify a globally optimal CDN. Four configured two-slot cabinets still cap upstream slots at eight, and a single tuning references at most two sources (actual worker count can temporarily include cached/owner channels unrelated to that tuning). Validate on real TVs before enabling broadly.

## Fifth cabinet and shared Edem subscription limits

The four-to-five migration preserves tokens, source URLs, EPG settings and revisions. It saves the previous private configuration as `profiles.pre-cabinet-5.json`. Cabinet 5 starts unconfigured with a limit of one active upstream channel.

**Активные каналы подписки Edem** sets the number of active upstream channel workers. **Параллельные HTTP-запросы к Edem** independently limits simultaneous HLS reads. For example, two channel slots and one request slot allow two live channels to take turns reading segments. Older profiles inherit their stream limit for HTTP reads until an explicit request limit is saved. Two different channels use two playback permits even when their HTTP reads never overlap. Viewers of a channel already cached by the same manager reuse its worker. Main and standby workers count toward the subscription limit. A stopped worker retains its permit until its in-flight read has finished and the worker exits. Lowering a limit lets existing workers finish normally and prevents additional admission until the count is below the new limit.

Identical configured M3U source URLs share both gates automatically. Each duplicate cabinet keeps its own allocated channel capacity. The shared gate adds these allocations, so two cabinets set to one channel each provide two places in total. HTTP request allocations are added independently. Explicit alias groups instead use the shared ceiling described below. For different CDN URLs that use the same provider key, configure **all** cabinets using that key in a private file `.iptv_profiles/shared-subscriptions.json` before restarting during a viewing break. Example only, if cabinets 1 and 4 really use one key:

```json
[[1, 4]]
```

The file must have mode 0600; it contains cabinet numbers, never credentials. Multiple disjoint groups are supported. Group membership is read at gateway startup; to change it, stop playback, update the file, and restart the gateway. Assign all aliases of the same key to the same group, including any aliases with identical M3U URLs. For each of the two limits, the service uses the lowest value among configured group members. Independent keys remain independent. Do not copy this example until the actual cabinet-to-subscription mapping is verified. URLs with different credentials cannot be reliably classified by hostname or CDN alone.

A cabinet sharing the home subscription is excluded as an independent standby. For explicitly allocated cabinets outside alias groups, home capacity has priority when a channel is selected, not while another viewer is using it. A selected guest is protected from owner admission. If the home slot is occupied, use a ready independent source or start one cold free independent source; this does not require an upstream failure. A healthy borrowed source remains selected until a channel change or actual playback degradation. At launch a ready stable reserve is not hidden by a warming home. When both sources are stable, the home wins unless the alternative has a recent media-normalized transfer time more than 20% lower. A replacement needs three consecutive successful segment downloads, each no slower than its media duration, a fresh playable cache and no active failure streak. Three consecutive slow transfers with at most two target segment durations of buffer headroom can trigger a switch after the existing cooldown, but only to a stable source with unpublished video. If no stable replacement exists, retain the current stream and its buffered video. An unused standby may be reclaimed, but not an active viewer. The fifth cabinet may participate in this cold fallback, or with single-reserve enabled. If no eligible capacity exists, admission can still be denied. Alias groups retain their existing shared-ceiling behavior.

The admin monitor shows actual active subscription workers separately from concurrent HTTP reads and the queue. Totals deduplicate shared gates. The saved profile fields are `max_streams` and optional `max_requests`; the monitor distinguishes local worker capacity from the subscription limit. Local cache hits consume no HTTP permits. Only transfer time, not queue waiting, counts toward CDN slow-download events. The seven-minute mock HLS transport test verifies request serialization, not the provider's playback allowance.

Before downgrading to a four-cabinet revision restore a compatible private profile configuration, preserving any subsequent user changes separately.

This is conservative local admission, not a guarantee of how Edem counts devices or retains ended sessions. Verify actual subscription entitlements and test concurrent playback on real TVs before rollout. [Provider FAQ](https://iedem.tv/support/faq)

### Virtual HLS continuity

Previously issued segments that roll out of the manifest remain in a separate per-timeline retired cache for at least 120 seconds (subject to its independent 64 MiB cap), including during CDN switches. Idle session reset clears retired bytes and never reuses sequence numbers. Actual failover to a measured reserve requires two target segment durations of contiguous buffer headroom; a long segment does not by itself imply an outage. No timestamp alignment between independent providers is guaranteed. Memory use is bounded per timeline, not a global memory budget.

### Experimental adaptive CDN pool (opt-in)

Create `adaptive-cdn.enabled` in the profile directory and restart the gateway to enable this mode. It is intentionally off by default. Each viewing timeline leases up to three distinct available subscriptions on selection. A stable playable winner starts without waiting for the slowest candidate. The remaining probes are compared for up to 12 seconds after playback starts; keep the best reserve and release the loser. Existing selected streams stay selected unless the continuity/health policy permits a switch. New viewing admission uses free workers first, then may reclaim an unselected probe or reserve; never a selected or sole candidate, pinned worker, or another viewer's active native worker. Refill a missing backup only from available capacity. Per-profile and shared subscription limits remain enforced by MultiGateway. The 12-second probe budget is a starting point for live validation, not a guarantee of decoder continuity. This mode must be validated on real TVs before production enablement.

Adaptive admission diagnostics distinguish `LOGICAL_OUTPUT_LIMIT` from `POOL_EXHAUSTED`, and report local allocation counts, deduplicated subscription capacity, draining permits and eligibility of each of the five cabinets. A one-output cabinet permits a legacy anonymous retune even if the IP/UA signature changes; different explicit device IDs still cannot replace each other. When a compatible shared permit is draining, the existing manifest request waits within the bounded handoff budget and retries the pool without holding the registry lock; the warmup budget starts again after admission. Genuine capacity exhaustion or unmatched channel catalogues remain valid refusal conditions. Identical/shared subscriptions are never counted as independent backups for one channel.

Cold-start probe rotation is limited to the period before the first virtual manifest has been published. A probe with no completed video download for at least 10 seconds (or its longer advertised target duration) can be replaced by a compatible free independent subscription. Failed probes cool down for 120 seconds; the physical worker is counted against the three-probe budget until its in-flight request ends. The same HTTP request gets at most one extra startup window. Startup rotation never replaces a selected stream. `cdn_probe_rotated` records the failed cabinet and eligible alternatives. The adaptive mux uses a byte-identical cached boundary when available to avoid replay and refuses unverified pressure-only switches. A genuine outage can still use the existing emergency discontinuity fallback when no common byte-identical segment is known; different CDN programme clocks/encodes are not guaranteed aligned, and real-device A/V continuity still requires testing.
