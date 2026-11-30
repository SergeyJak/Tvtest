#!/usr/bin/env python3
"""Refresh configured profile snapshots and produce separate XMLTV EPG guides.

No provider credentials or URLs are ever printed. Single generation lock on VPS.
M3U updates and EPG builds are atomic. EPG uses the correct channel IDs for
each profile, never the EPG from somebody else's subscription.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import xml.etree.ElementTree as ET
import fcntl
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from iptv_profiles import ProfileStore, ProfileError, download_playlist, validate_source_url, extract_epg_sources
from iptv_gateway import safe_error


def supplemental_feeds(store, slot, row, playlist, primary, extra_sources=()):
    """Only private per-slot configuration or the current playlist can add feeds."""
    configured = []
    path = store.directory / "epg-supplements.json"
    if path.exists():
        if path.stat().st_size > 32768:
            raise ProfileError("Invalid supplemental EPG configuration")
        config = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ProfileError("Invalid supplemental EPG configuration")
        configured = config.get(str(slot), [])
        if not isinstance(configured, list) or any(not isinstance(url, str) for url in configured):
            raise ProfileError("Invalid supplemental EPG configuration")
    discovered = extract_epg_sources(playlist, validate=False) if not row["epg_url"] else []
    result = []
    for url in [*configured, *extra_sources, *discovered]:
        url = url.strip()
        if url and url != primary and url not in result:
            # Reject local paths before they can reach the streaming opener.
            if not url.startswith(("https://", "http://")):
                raise ProfileError("Supplemental EPG requires public HTTP/HTTPS")
            result.append(url)
        if len(result) >= 3:
            break
    return result


def guide_metrics(path, channel_ids, now):
    """Compare guides on one UTC instant and the same playlist; bounded memory."""
    from iptv_epg_stream import open_epg, broadcast_time, description_present

    covered, described, current, current_described = set(), set(), set(), set()
    total = descriptions = 0
    with open_epg(str(path)) as stream:
        root = None
        for event, item in ET.iterparse(stream, events=("start", "end")):
            if root is None:
                root = item
                if root.tag != "tv":
                    raise ValueError("Not an XMLTV guide")
            if event != "end":
                continue
            if item.tag == "programme":
                cid = item.get("channel")
                start, stop = broadcast_time(item.get("start")), broadcast_time(item.get("stop"))
                if cid in channel_ids and start and stop and start < stop and item.findtext("title"):
                    total += 1
                    covered.add(cid)
                    has_desc = description_present(item)
                    if has_desc:
                        descriptions += 1
                        described.add(cid)
                    if start <= now < stop:
                        current.add(cid)
                        if has_desc:
                            current_described.add(cid)
                item.clear()
                root.clear()
            elif item.tag == "channel":
                item.clear()
                root.clear()
    return ({"channels_with_epg": len(covered), "programmes": total,
             "programmes_with_descriptions": descriptions,
             "channels_with_descriptions": len(described),
             "channels_current": len(current),
             "channels_current_described": len(current_described)},
            (covered, described, current, current_described))


def compare_guides(baseline, candidate, playlist):
    from iptv_multi import channels_from_text
    channels = channels_from_text(playlist)
    names = {c.id: c.name for c in channels}
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    new, new_sets = guide_metrics(candidate, names, now)
    if not baseline.is_file():
        return {"at": now, "baseline": None, "candidate": new, "published": False}
    old, old_sets = guide_metrics(baseline, names, now)
    labels = ("epg", "descriptions", "current", "current_descriptions")
    differences = {}
    for key, before, after in zip(labels, old_sets, new_sets):
        added, lost = after - before, before - after
        differences[key] = {"added": len(added), "lost": len(lost),
                            "added_examples": sorted(names[c] for c in added)[:20],
                            "lost_examples": sorted(names[c] for c in lost)[:20]}
    return {"at": now, "baseline": old, "candidate": new,
            "delta": {key: new[key] - old[key] for key in old},
            "changes": differences, "published": False}


def generate_for_slot(store: ProfileStore, slot: int, *, refresh_m3u: bool = False,
                      m3u_only: bool = False, extra_sources=(), dry_run: bool = False) -> str:
    from iptv_multi import channels_from_text
    from iptv_epg_stream import build_epg

    if dry_run and (refresh_m3u or m3u_only):
        raise ValueError("Dry run cannot modify M3U")
    row = store.get(slot)
    if not row["source_url"]:
        return "legacy_or_unconfigured"
    source_path = store.snapshot_path(slot)
    if refresh_m3u:
        updated = download_playlist(row["source_url"])
        channels = channels_from_text(updated)
        ids = [channel.id for channel in channels]
        if not ids or len(ids) != len(set(ids)):
            raise ProfileError("Получен пустой или некорректный каталог")
        with store._locked():
            latest = store._read()
            record = latest["profiles"][slot - 1]
            if record["revision"] != row["revision"]:
                return "changed_while_refreshing"
            current = channels_from_text(source_path.read_text(encoding="utf-8-sig"))
            # Two regional variants can swap ordinals without changing the list of public IDs.
            if [(c.id, c.group) for c in channels] != [(c.id, c.group) for c in current]:
                record["revision"] += 1
                # Keep the last good EPG until a newly generated guide
                # is atomically installed. M3U-only refresh must never
                # remove a working TV guide.
            from iptv_profiles import atomic_private_write
            atomic_private_write(source_path, updated)
            atomic_private_write(store.path, json.dumps(latest, ensure_ascii=False))
            row = dict(record)
    if m3u_only:
        return "refreshed_m3u"
    guide_source = store.guide_source(row)
    if not guide_source:
        return "no_epg_source"
    validate_source_url(guide_source)
    playlist = source_path.read_text(encoding="utf-8-sig")
    supplements = supplemental_feeds(store, slot, row, playlist, guide_source, extra_sources)
    fd, temp_name = tempfile.mkstemp(prefix=f".epg-{slot}-", suffix=".gz", dir=store.directory)
    os.close(fd)
    candidate = Path(temp_name)
    try:
        # Streaming generator writes output atomically, with external feed
        # access restricted to explicitly validated source URL.
        report = build_epg(playlist, [guide_source], candidate, {},
                           supplemental_sources=supplements, validate_remote=True)
        if store.get(slot)["revision"] != row["revision"]:
            return "changed_during_epg_generation"
        if dry_run:
            comparison = compare_guides(store.epg_path(slot), candidate, playlist)
            print(json.dumps({"slot": slot, "dry_run": True, "build": report,
                              **comparison}, ensure_ascii=False), flush=True)
            return "dry_run_complete"
        os.replace(candidate, store.epg_path(slot))
        if isinstance(report, dict):
            print(json.dumps({"slot": slot, **report}), flush=True)
        return "updated"
    finally:
        candidate.unlink(missing_ok=True)


def run_update(store: ProfileStore, slots: list[int], *, refresh_m3u: bool = False,
               m3u_only: bool = False, extra_sources=(), dry_run: bool = False) -> dict:
    if dry_run and (refresh_m3u or m3u_only):
        raise ValueError("Dry run cannot modify M3U")
    results = {}
    lock_path = store.directory / "epg-update.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        for slot in slots:
            try:
                results[slot] = generate_for_slot(store, slot, refresh_m3u=refresh_m3u,
                                                  m3u_only=m3u_only, extra_sources=extra_sources,
                                                  dry_run=dry_run)
            except Exception:
                # Keep old guide when sources are temporarily down; never
                # include URLs, upstream HTTP exceptions or credentials in logs.
                from iptv_profiles import atomic_private_write
                if not m3u_only and not dry_run:
                    atomic_private_write(store.epg_error_path(slot), "EPG_GENERATION_FAILED\n")
                results[slot] = "failed"
            else:
                if results[slot] == "updated":
                    store.epg_error_path(slot).unlink(missing_ok=True)
    return results


def start_generation(store: ProfileStore, slot: int) -> None:
    """Detached generation survives HTTP request completion, never blocks login."""
    script = Path(__file__).resolve()
    try:
        subprocess.Popen([
            sys.executable, str(script), "--slot", str(slot),
            "--profiles-dir", str(store.directory),
            "--legacy-playlist", str(store.legacy_playlist),
            "--legacy-token-file", str(store.legacy_token_file),
            "--legacy-epg", str(store.legacy_epg or ""),
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, start_new_session=True)
    except OSError:
        pass  # Scheduled refresh retries when the EPG timer runs.


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--profiles-dir", type=Path, default=Path(".iptv_profiles"))
    p.add_argument("--legacy-playlist", type=Path, default=Path("forgpt.m3u8"))
    p.add_argument("--legacy-token-file", type=Path, default=Path(".iptv_gateway_token"))
    p.add_argument("--legacy-epg", type=Path, default=Path("epg.xml.gz"))
    p.add_argument("--slot", type=int, choices=(1, 2, 3, 4, 5))
    p.add_argument("--extra-epg-source", action="append", default=[],
                   help="One-time supplementary XMLTV URL (repeat up to three)")
    p.add_argument("--dry-run", action="store_true",
                   help="Compare a temporary candidate with the live guide; never publish")
    p.add_argument("--refresh-m3u", action="store_true")
    p.add_argument("--m3u-only", action="store_true",
                   help="Refresh source URLs without downloading or rebuilding XMLTV EPG")
    args = p.parse_args()
    if args.dry_run and (not args.slot or args.refresh_m3u or args.m3u_only):
        p.error("Dry run requires one --slot and cannot refresh M3U")
    if len(args.extra_epg_source) > 3:
        p.error("At most three extra EPG sources")
    if args.m3u_only and args.extra_epg_source:
        p.error("Extra EPG sources require guide generation")
    if args.m3u_only and not args.refresh_m3u:
        p.error("--m3u-only requires --refresh-m3u")
    store = ProfileStore(args.profiles_dir, args.legacy_playlist,
                         args.legacy_epg, args.legacy_token_file)
    result = run_update(store, [args.slot] if args.slot else [1, 2, 3, 4, 5],
                        refresh_m3u=args.refresh_m3u, m3u_only=args.m3u_only, extra_sources=args.extra_epg_source,
                        dry_run=args.dry_run)
    # Output contains only numeric slot IDs and generic status codes.
    print(json.dumps(result))
    return 1 if "failed" in result.values() else 0


if __name__ == "__main__":
    raise SystemExit(main())
