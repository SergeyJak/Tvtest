#!/usr/bin/env python3
"""Memory-bounded XMLTV merger for large private channel guides.

The output and deduplication database live in temporary files on disk. It
never holds the entire source feed, programme catalogue or output in RAM.
"""
from __future__ import annotations

import gzip
import datetime as dt
import zlib
from http.client import HTTPException
from functools import lru_cache
import copy
import re
import unicodedata
from urllib.parse import urlsplit
import os
import sqlite3
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path

from iptv_multi import channels_from_text

MAX_COMPRESSED = 150 * 1024 * 1024
MAX_UNCOMPRESSED = 1200 * 1024 * 1024


class LimitedReader:
    def __init__(self, reader, limit: int):
        self.reader = reader
        self.limit = limit
        self.size = 0

    def read(self, size=-1):
        data = self.reader.read(size)
        self.size += len(data)
        if self.size > self.limit:
            raise ValueError("EPG input exceeds permitted size")
        return data


class PrefixReader:
    def __init__(self, prefix: bytes, reader):
        self.prefix = prefix
        self.reader = reader

    def read(self, size=-1):
        if size < 0:
            part, self.prefix = self.prefix, b""
            return part + self.reader.read()
        part, self.prefix = self.prefix[:size], self.prefix[size:]
        return part + self.reader.read(size - len(part))


@contextmanager
def open_epg(source: str, *, validate_remote=False):
    if source.startswith(("http://", "https://")):
        request = urllib.request.Request(source, headers={"User-Agent": "Tvtest-EPG/1.0"})
        if validate_remote:
            from iptv_profiles import SafeRedirect, validate_source_url
            validate_source_url(source)
            handle = urllib.request.build_opener(SafeRedirect()).open(request, timeout=45)
        else:
            handle = urllib.request.urlopen(request, timeout=45)
    else:
        handle = open(source, "rb")
    with handle:
        compressed = LimitedReader(handle, MAX_COMPRESSED)
        prefix = compressed.read(2)
        replay = PrefixReader(prefix, compressed)
        if prefix == b"\x1f\x8b":
            with gzip.GzipFile(fileobj=replay, mode="rb") as guide:
                yield LimitedReader(guide, MAX_UNCOMPRESSED)
        else:
            yield LimitedReader(replay, MAX_UNCOMPRESSED)


# Only explicit video-format markers are optional; country, regional and
# timeshift labels, channel numbers and original-language variants are identity.
QUALITY = re.compile(
    r"\b(?:uhd|fhd|hd|sd|4k|8k)(?:\s*(?:50|60)(?:\s*(?:fps|hz))?)?\b"
    r"|\b(?:50|60)\s*(?:fps|hz)\b"
    r"|\b(?:720p|1080[pi]|2160p|4320p|hevc|h265|h264|backup|резерв)\b"
)
TIMESHIFT = re.compile(r"([+\-−])\s*(?=\d)")


def normalize(name: str) -> str:
    name = unicodedata.normalize("NFKC", name).casefold().replace("ё", "е")
    name = QUALITY.sub(" ", name)
    # Keep the sign of a numeric offset. Never merge +2, -2 or plain 2.
    name = TIMESHIFT.sub(lambda m: "+" if m[1] == "+" else "-", name)
    name = re.sub(r"[\-−](?!\d)", " ", name)
    return re.sub(r"[^\w+\-]+", "", name)


def description_present(programme):
    return any("".join(node.itertext()).strip() for node in programme.findall("desc"))


@lru_cache(maxsize=8192)
def broadcast_time(value):
    """Canonical UTC instant for equivalent XMLTV timestamps."""
    m = re.fullmatch(r"(\d{12}(?:\d{2})?)\s*(Z|UTC|GMT|[+-]\d{2}:?\d{2})?", (value or "").strip())
    if not m:
        return None
    digits, zone = m.groups()
    if len(digits) == 12:
        digits += "00"
    if zone in (None, "UTC", "GMT", "Z"):
        zone = "+0000"
    try:
        return dt.datetime.strptime(digits + zone, "%Y%m%d%H%M%S%z").astimezone(dt.timezone.utc).isoformat()
    except (ValueError, OverflowError):
        return None


def enrich_programme(original, incoming):
    """Never replace the winning schedule or borrow metadata from a different show."""
    def title(node):
        return unicodedata.normalize("NFKC", " ".join((node.findtext("title") or "").split())).casefold()
    start, stop = broadcast_time(original.get("start")), broadcast_time(original.get("stop"))
    if (not start or not stop or stop <= start
            or stop != broadcast_time(incoming.get("stop"))
            or start != broadcast_time(incoming.get("start"))
            or not title(original) or title(original) != title(incoming)):
        return False
    if description_present(original) or not description_present(incoming):
        return False
    for node in original.findall("desc"):
        original.remove(node)
    # Insert before later XMLTV metadata, preserving the existing winning listing.
    children = list(original)
    position = max((i + 1 for i, child in enumerate(children)
                    if child.tag in ("title", "sub-title")), default=0)
    for node in incoming.findall("desc"):
        if "".join(node.itertext()).strip():
            original.insert(position, copy.deepcopy(node))
            position += 1
    return True


def safe_icon(node):
    for icon in node.findall("icon"):
        src = icon.get("src", "")
        if len(src) > 2048 or re.search(r"[{}|\s]", src):
            continue
        try:
            url = urlsplit(src)
            if (url.scheme == "https" and url.hostname and not url.username
                    and not url.password and not url.query and not url.fragment):
                return src
        except ValueError:
            continue
    return None


def build_epg(playlist: str, sources: list[str], output: Path,
              aliases: dict[str, str] | None = None, *, supplemental_sources: list[str] | None = None,
              validate_remote: bool = False) -> dict:
    """Write an atomic XMLTV/XMLTV.gz guide; preserve old file on failure."""
    supplemental_sources = supplemental_sources or []
    channels = channels_from_text(playlist)
    aliases = aliases or {}
    by_name = defaultdict(list)
    by_alias = defaultdict(list)
    by_provider_id = defaultdict(list)
    by_provider_name = defaultdict(list)
    for channel in channels:
        by_name[normalize(channel.name)].append(channel)
        alternate = normalize(channel.tvg_name)
        if alternate:
            by_provider_name[alternate].append(channel)
        if aliases.get(channel.name):
            by_alias[aliases[channel.name]].append(channel)
        elif channel.tvg_id:
            by_provider_id[channel.tvg_id].append(channel)

    alternate_match, display_match, direct_match = range(3)

    def candidates_for(source_id, display_names=()):
        if source_id in by_alias:
            return [(channel.id, direct_match) for channel in by_alias[source_id]]

        exact = by_provider_id.get(source_id, [])
        names = [normalize(name) for name in (source_id, *display_names)]
        # Multiple display aliases can identify distinct channels; never guess
        # which schedule belongs to them. Prefer a confirmed provider ID.
        name_matches = [by_name[name] for name in dict.fromkeys(names) if name and name in by_name]
        legacy = name_matches[0] if name_matches else ()
        if any({c.id for c in group} != {c.id for c in legacy} for group in name_matches[1:]):
            if not exact:
                return []
            legacy = ()
        if exact or legacy:
            candidates = {channel.id: direct_match for channel in exact}
            for channel in legacy:
                if channel.id in candidates or (exact and channel.tvg_id):
                    continue
                preferred_id = aliases.get(channel.name) or channel.tvg_id
                candidates[channel.id] = display_match if preferred_id else direct_match
            return list(candidates.items())

        alternate_ids = {channel.id: channel for name in names for channel in by_provider_name.get(name, ())}
        if len(alternate_ids) == 1:
            channel = next(iter(alternate_ids.values()))
            if not aliases.get(channel.name):
                return [(channel.id, alternate_match)]
        return []

    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    matched: set[str] = set()
    best_fallback: dict[str, int] = {}
    programmes = 0
    scanned = 0
    enriched = 0
    descriptions = 0
    icons = {}
    supplemental_failed = 0
    supplemental_added = 0

    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".epg-build-") as folder:
        temp = Path(folder)
        db = sqlite3.connect(temp / "dedup.sqlite")
        try:
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("PRAGMA synchronous=OFF")
            db.execute("PRAGMA cache_size=-4096")
            db.execute("""CREATE TABLE seen (
                channel TEXT NOT NULL, start TEXT NOT NULL, programme BLOB NOT NULL,
                described INTEGER NOT NULL, UNIQUE (channel, start)
            )""")
            db.execute("""CREATE TABLE fallback (
                channel TEXT NOT NULL, priority INTEGER NOT NULL, start TEXT NOT NULL,
                programme BLOB NOT NULL, described INTEGER NOT NULL, PRIMARY KEY (channel, priority, start)
            ) WITHOUT ROWID""")
            # Keep winning listings on disk until all sources have been examined.
            # This lets later identical broadcasts fill missing metadata without changing priority.
            all_sources = list(sources) + list(supplemental_sources)
            for index, source in enumerate(all_sources, start=1):
                supplemental = index > len(sources)
                protected = (matched | set(best_fallback)) if supplemental else set()
                if supplemental:
                    saved = (matched.copy(), best_fallback.copy(), icons.copy(), programmes, enriched)
                    db.execute("SAVEPOINT supplemental")
                print(f"Streaming EPG {index}/{len(all_sources)}...", flush=True)
                try:
                    source_ids = {}
                    root = None
                    with open_epg(source, validate_remote=validate_remote) as stream:
                        for event, item in ET.iterparse(stream, events=("start", "end")):
                            if root is None and event == "start":
                                root = item
                                if root.tag != "tv":
                                    raise ValueError("Not an XMLTV guide")
                            if event != "end":
                                continue
                            if item.tag == "channel":
                                source_id = item.get("id", "")
                                if source_id not in source_ids:
                                    source_ids[source_id] = candidates_for(
                                        source_id, [el.text or "" for el in item.findall("display-name")]
                                    )
                                icon = safe_icon(item)
                                if icon:
                                    for channel_id, priority in source_ids[source_id]:
                                        # Do not attach a guessed regional logo to an exact channel.
                                        if priority == direct_match:
                                            icons.setdefault(channel_id, icon)
                                item.clear()
                                root.clear()
                            elif item.tag == "programme":
                                scanned += 1
                                source_id = item.get("channel", "")
                                if source_id not in source_ids:
                                    source_ids[source_id] = candidates_for(source_id)
                                candidates = source_ids[source_id]
                                original_start = item.get("start")
                                instant = broadcast_time(original_start)
                                start = instant or original_start
                                valid = True
                                if supplemental:
                                    stop = broadcast_time(item.get("stop"))
                                    valid = bool(instant and stop and stop > instant)
                                if valid and start and item.findtext("title") and candidates:
                                    described = int(description_present(item))
                                    for channel_id, priority in candidates:
                                        item.set("channel", channel_id)
                                        blob = ET.tostring(item, encoding="utf-8")
                                        if channel_id in protected:
                                            if not described:
                                                continue
                                            if channel_id in matched:
                                                previous = db.execute(
                                                    "SELECT programme FROM seen WHERE channel=? AND start=? AND described=0",
                                                    (channel_id, start)).fetchone()
                                                if previous:
                                                    winner = ET.fromstring(previous[0])
                                                    if enrich_programme(winner, item):
                                                        db.execute("UPDATE seen SET programme=?,described=1 WHERE channel=? AND start=?",
                                                                   (ET.tostring(winner, encoding="utf-8"), channel_id, start))
                                                        enriched += 1
                                            else:
                                                preferred = best_fallback[channel_id]
                                                previous = db.execute(
                                                    "SELECT programme FROM fallback WHERE channel=? AND priority=? AND start=? AND described=0",
                                                    (channel_id, preferred, start)).fetchone()
                                                if previous:
                                                    winner = ET.fromstring(previous[0])
                                                    if enrich_programme(winner, item):
                                                        db.execute("UPDATE fallback SET programme=?,described=2 WHERE channel=? AND priority=? AND start=?",
                                                                   (ET.tostring(winner, encoding="utf-8"), channel_id, preferred, start))
                                            continue
                                        if priority == direct_match:
                                            row = db.execute(
                                                "INSERT OR IGNORE INTO seen(channel,start,programme,described) VALUES(?,?,?,?)",
                                                (channel_id, start, blob, described))
                                            if row.rowcount:
                                                programmes += 1
                                                matched.add(channel_id)
                                            elif described:
                                                previous = db.execute(
                                                    "SELECT programme FROM seen WHERE channel=? AND start=? AND described=0",
                                                    (channel_id, start)).fetchone()
                                                if previous:
                                                    winner = ET.fromstring(previous[0])
                                                    if enrich_programme(winner, item):
                                                        db.execute("UPDATE seen SET programme=?,described=1 WHERE channel=? AND start=?",
                                                                   (ET.tostring(winner, encoding="utf-8"), channel_id, start))
                                                        enriched += 1
                                        elif (channel_id not in matched
                                              and priority >= best_fallback.get(channel_id, alternate_match)):
                                            row = db.execute("INSERT OR IGNORE INTO fallback VALUES(?,?,?,?,?)",
                                                             (channel_id, priority, start, blob, described))
                                            if not row.rowcount and described:
                                                previous = db.execute(
                                                    "SELECT programme FROM fallback WHERE channel=? AND priority=? AND start=? AND described=0",
                                                    (channel_id, priority, start)).fetchone()
                                                if previous:
                                                    winner = ET.fromstring(previous[0])
                                                    if enrich_programme(winner, item):
                                                        db.execute("UPDATE fallback SET programme=?,described=2 WHERE channel=? AND priority=? AND start=?",
                                                                   (ET.tostring(winner, encoding="utf-8"), channel_id, priority, start))
                                            best_fallback[channel_id] = priority
                                item.clear()
                                root.clear()
                                if scanned % 25000 == 0:
                                    if not supplemental:
                                        db.commit()
                                    print(f"Scanned {scanned:,} listings; matched {programmes:,}", flush=True)
                except (OSError, ValueError, EOFError, ET.ParseError, HTTPException, zlib.error):
                    if not supplemental:
                        raise
                    db.execute("ROLLBACK TO supplemental")
                    db.execute("RELEASE supplemental")
                    matched, best_fallback, icons, programmes, enriched = saved
                    supplemental_failed += 1
                    print("Supplemental EPG unavailable; primary data retained", flush=True)
                else:
                    if supplemental:
                        db.execute("RELEASE supplemental")
                        supplemental_added += len((matched | set(best_fallback)) - protected)
                db.commit()

            with (temp / "epg.tmp").open("wb") as raw:
                writer = (gzip.GzipFile(filename="", fileobj=raw, mode="wb", compresslevel=5, mtime=0)
                          if output.name.endswith(".gz") else raw)
                try:
                    writer.write(b'<?xml version="1.0" encoding="utf-8"?>\n')
                    writer.write(b'<tv generator-info-name="Tvtest EPG merger">\n')
                    for channel in channels:
                        node = ET.Element("channel", {"id": channel.id})
                        ET.SubElement(node, "display-name").text = channel.name
                        if channel.id in icons:
                            ET.SubElement(node, "icon", {"src": icons[channel.id]})
                        writer.write(ET.tostring(node, encoding="utf-8") + b"\n")
                    for programme, described in db.execute("SELECT programme,described FROM seen ORDER BY rowid"):
                        writer.write(programme + b"\n")
                        descriptions += bool(described)
                    for channel_id, priority in best_fallback.items():
                        if channel_id in matched:
                            continue
                        for programme, described in db.execute(
                            "SELECT programme,described FROM fallback WHERE channel=? AND priority=? ORDER BY start",
                            (channel_id, priority)):
                            writer.write(programme + b"\n")
                            programmes += 1
                            descriptions += bool(described)
                            enriched += described == 2
                        matched.add(channel_id)
                    writer.write(b"</tv>\n")
                finally:
                    if writer is not raw:
                        writer.close()
                raw.flush()
                os.fsync(raw.fileno())
            if not programmes:
                raise ValueError("No matching XMLTV programmes; old guide preserved")
            os.replace(temp / "epg.tmp", output)
        finally:
            db.close()

    return {
        "channels_total": len(channels),
        "channels_with_epg": len(matched),
        "programmes": programmes,
        "scanned_programmes": scanned,
        "programmes_with_descriptions": descriptions,
        "descriptions_enriched": enriched,
        "channels_with_icons": len(icons),
        "supplemental_channels_added": supplemental_added,
        "supplemental_sources_failed": supplemental_failed,
    }
