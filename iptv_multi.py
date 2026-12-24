#!/usr/bin/env python3
"""LAN-only on-demand multi-channel HLS gateway.

The channel catalog does not expose upstream URLs. One worker/cache is started
per active channel and stopped when idle. This is a testing mode, not an
internet-facing family streaming server.
"""
from __future__ import annotations

import argparse
import ipaddress
import hashlib
import hmac
import http.client
import os
import stat
from email.utils import formatdate, parsedate_to_datetime
import json
import os
import re
import secrets
import threading
import time
import urllib.parse
import weakref
from contextlib import nullcontext
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from iptv_gateway import (
    Gateway, load_or_create_token, private_playlist_text, safe_error,
)
from iptv_telemetry import Telemetry


@dataclass(frozen=True)
class Channel:
    id: str
    name: str
    group: str
    url: str
    tvg_id: str = ""
    tvg_name: str = ""


def channels_from_entries(entries: list[tuple[str, str, str]]) -> list[Channel]:
    """Stable public IDs depend on channel identity, not a private URL."""
    return _catalogue((name, group, group, url) for name, group, url in entries)


def _catalogue(rows) -> list[Channel]:
    seen: dict[tuple[str, str], int] = {}
    channels = []
    for name, id_group, group, url, *metadata in rows:
        if not name or urllib.parse.urlsplit(url).scheme not in ("http", "https"):
            continue
        # Existing TV and EPG IDs include only the separate EXTGRP tag.
        identity = (name.casefold(), id_group.casefold())
        ordinal = seen.get(identity, 0)
        seen[identity] = ordinal + 1
        marker = f"{identity[0]}\x00{identity[1]}\x00{ordinal}".encode("utf-8")
        cid = hashlib.sha256(marker).hexdigest()[:20]
        channels.append(Channel(cid, name, group, url, *metadata))
    return channels


def channels_from_text(text: str) -> list[Channel]:
    """Private playlist parsing without exposing its URLs to a TV."""
    name = None
    result = []
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#EXTINF:"):
            meta, _, title = line.rpartition(",")
            name = title.strip()
            inline_group = ""
            tvg_id = tvg_name = ""
            for attr in re.finditer(r'''\s+([\w-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s,]+))''', meta):
                key = attr[1].casefold()
                value = (attr[2] or attr[3] or attr[4] or "").strip()
                if key == "group-title":
                    inline_group = value
                elif key == "tvg-id":
                    tvg_id = value
                elif key == "tvg-name":
                    tvg_name = value
            group = ""
        elif line.startswith("#EXTGRP:"):
            group = line[len("#EXTGRP:"):].strip()
        elif line and not line.startswith("#") and name is not None:
            result.append((name, group, group or inline_group, line, tvg_id, tvg_name))
            name = None
    return _catalogue(result)


class UpstreamSlots:
    """Resizable admission gate. Existing permit holders drain normally."""
    def __init__(self, limit):
        self.limit = limit
        self.in_use = 0
        self.condition = threading.Condition()
        self.waiters = []
        self.group_id = secrets.token_hex(8)

    def acquire(self, timeout=None, *, stop=None):
        # A worker filling its initial cache must yield to other channels
        # between segments, even if it immediately asks for another permit.
        ticket = object()
        deadline = None if timeout is None else time.monotonic() + timeout
        with self.condition:
            self.waiters.append(ticket)
            try:
                while stop is None or not stop.is_set():
                    if self.waiters[0] is ticket and self.in_use < self.limit:
                        self.in_use += 1
                        return True
                    wait = None if deadline is None else deadline - time.monotonic()
                    if wait is not None and wait <= 0:
                        break
                    if stop is not None:
                        wait = min(wait, 0.25) if wait is not None else 0.25
                    self.condition.wait(wait)
                return False
            finally:
                self.waiters.remove(ticket)
                self.condition.notify_all()

    def release(self):
        with self.condition:
            if self.in_use <= 0:
                raise ValueError("Upstream permit released twice")
            self.in_use -= 1
            self.condition.notify_all()

    def snapshot(self):
        with self.condition:
            return {"upstream_request_limit": self.limit,
                    "upstream_requests_active": self.in_use,
                    "upstream_requests_waiting": len(self.waiters)}

    def resize(self, limit):
        with self.condition:
            self.limit = limit
            self.condition.notify_all()


class ActiveStream:
    def __init__(self, channel: Channel, gateway: Gateway,
                 pinned: bool = False, standby: bool = False, session_slots=None, wait_for=None):
        self.channel = channel
        self.delivery_generation = str(time.monotonic_ns())
        self.gateway = gateway
        self.pinned = pinned
        self.standby = standby
        self.accessed = time.monotonic()
        self.pending_requests = 0
        self.finished = threading.Event()
        self.wait_for = wait_for
        self.upstream_started_at = None
        self.owns_session = session_slots is not None

        def run():
            try:
                if wait_for is not None:
                    wait_for.wait()
                if not gateway.stop.is_set():
                    self.upstream_started_at = time.monotonic()
                    gateway.run()
            finally:
                if session_slots is not None:
                    with session_slots.condition:
                        if self.owns_session:
                            session_slots.release()
                            self.owns_session = False
                self.finished.set()
        self.worker = threading.Thread(target=run, daemon=True)
        self.worker.start()

    def close(self):
        self.gateway.stop.set()


class MultiGateway:
    def __init__(self, channels: list[Channel], playlist_path: Path,
                 private_url: str | None = None, delay: int = 30,
                 timeout: float = 12, poll: float = 2, cache_mib: int = 128,
                 max_streams: int = 3, idle_seconds: float = 90,
                 startup_wait: float = 18, switch_grace: float = 20,
                 startup_reserve: float = 30, telemetry: Telemetry | None = None,
                 profile_slot: int = 1, require_startup_reserve: bool = False,
                 prefer_owner_tuning: bool = False, upstream_slots=None, session_slots=None):
        self.telemetry = telemetry
        self.profile_slot = profile_slot
        self.prefer_owner_tuning = prefer_owner_tuning
        # Explicitly allocated cabinet capacity is owned by the cabinet.
        # The registry enables this only outside shared-ceiling alias groups.
        self.owner_reserved = False
        self.set_channels(channels)
        self.path = playlist_path
        self.private_url = private_url
        self.delay = delay
        self.timeout = timeout
        self.poll = poll
        self.cache_mib = cache_mib
        self.max_streams = max_streams
        self.upstream_slots = upstream_slots or UpstreamSlots(max_streams)
        self.session_slots = session_slots
        self.idle_seconds = idle_seconds
        self.startup_wait = startup_wait
        self.startup_reserve = min(startup_reserve, delay)
        self.require_startup_reserve = require_startup_reserve
        self.switch_grace = switch_grace
        self.warmup_successes = 0
        self.warmup_timeouts = 0
        self.stream_limit_denials = 0
        self.recycled_idle_streams = 0
        self.lock = threading.RLock()
        self.active: dict[str, ActiveStream] = {}
        self.draining_reserves = weakref.WeakSet()
        self.stop = threading.Event()
        # The previous single-channel TV playlist pointed at /index.m3u8
        # and /segment/<seq>.ts. Keep those URLs working for one explicitly
        # prewarmed channel while the TV app refreshes its saved catalog.
        self.legacy_channel_id: str | None = None
        self.catalog_requests = 0
        self.legacy_manifest_requests = 0
        self.legacy_segment_requests = 0

    def set_channels(self, channels: list[Channel]):
        self.channels = {c.id: c for c in channels}
        self.order = list(self.channels)
        self.channels_by_name = {}
        for channel in channels:
            name = " ".join(channel.name.casefold().split())
            self.channels_by_name.setdefault(name, []).append(channel)

    def telemetry_channel_id(self, cid: str) -> str:
        # Keep existing profile-1 history stable. Distinguish otherwise
        # identical channels watched through separate subscription cabinets.
        return cid if self.profile_slot == 1 else f"p{self.profile_slot}:{cid}"

    def _new_stream(self, channel: Channel, pinned: bool, standby: bool = False, wait_for=None,
                    *, verify_sequence_restarts: bool = False) -> ActiveStream:
        def refresh() -> str:
            text = private_playlist_text(self.path, self.private_url, self.timeout)
            updated = next((c for c in channels_from_text(text)
                            if c.id == channel.id), None)
            if updated is None or updated.group != channel.group:
                raise ValueError("missing_channel_after_refresh")
            return updated.url

        def record_event(kind, detail, duration):
            source = gateway_ref()
            if source is not None:
                self.telemetry.incident(self.telemetry_channel_id(channel.id), kind, detail,
                                        duration, diagnostics=source.source_diagnostics())

        gateway = Gateway(channel.url, delay=self.delay, timeout=self.timeout,
                          poll=self.poll, max_bytes=self.cache_mib * 1048576,
                          source_refresher=refresh, upstream_slots=self.upstream_slots,
                          startup_reserve=None if pinned else self.startup_reserve,
                          fast_start=not pinned, standby=standby,
                          require_startup_reserve=self.require_startup_reserve,
                          on_event=record_event if self.telemetry else None)
        gateway.verify_sequence_restarts = verify_sequence_restarts
        # The callback belongs to the gateway; a strong reference would retain its cache.
        gateway_ref = weakref.ref(gateway)
        return ActiveStream(channel, gateway, pinned, standby, self.session_slots, wait_for)

    def start(self, cid: str, *, pinned: bool = False, standby: bool = False,
              denial: dict | None = None, superseded=None, protected=(),
              count_denial: bool = True, external_reserve=None,
              verify_sequence_restarts: bool = False) -> ActiveStream | None:
        """Start a requested channel; do not silently evict active viewers."""
        with self.lock:
            if self.stop.is_set() or cid not in self.channels:
                return None
            if cid in self.active:
                stream = self.active[cid]
                if verify_sequence_restarts:
                    with stream.gateway.lock:
                        stream.gateway.verify_sequence_restarts = True
                # Background probes cannot extend a real viewer's lifetime.
                # Otherwise an abandoned VF session fills the one-stream cap
                # forever while the primary TV periodically probes backups.
                if not standby or stream.standby:
                    stream.accessed = time.monotonic()
                if pinned:
                    stream.pinned = True
                if not standby:
                    stream.standby = False  # Real viewers take precedence.
                    stream.gateway.standby = False
                return stream
            self.sweep_locked()
            slots = self.session_slots
            with slots.condition if slots is not None else nullcontext():
                if len(self.active) > self.max_streams or (slots and slots.in_use > slots.limit):
                    self.record_capacity_denial(denial, count=count_denial)
                    return None
                full = len(self.active) >= self.max_streams or (slots and slots.in_use >= slots.limit)
                old = None
                old_manager = self
                # The registry holds both manager locks for an external handoff.
                # Never borrow a real viewer's reservation or exceed local capacity.
                if (external_reserve is not None and not standby and slots is not None
                        and slots.in_use == slots.limit and len(self.active) < self.max_streams):
                    donor, candidate = external_reserve
                    if (donor is not self and donor.session_slots is slots
                            and candidate.owns_session and candidate.standby
                            and not candidate.pinned and not candidate.pending_requests
                            and donor.active.get(candidate.channel.id) is candidate):
                        old, old_manager = candidate, donor
                if old is None and full and len(self.active) < self.max_streams:
                    old = next((item for item in self.draining_reserves if item.owns_session), None)
                if (old is None and full and not standby and superseded is not None
                        and superseded not in protected and not superseded.pinned
                        and self.active.get(superseded.channel.id) is superseded):
                    old = superseded
                if old is None and full and not standby:
                    idle = [item for item in self.active.values()
                            if item.standby and not item.pinned and not item.pending_requests
                            and item not in protected]
                    if not idle:
                        now = time.monotonic()
                        idle = [item for item in self.active.values()
                                if not item.pinned and item not in protected
                                and (item is superseded or (not item.pending_requests and
                                     (self.prefer_owner_tuning or now - item.accessed >= self.switch_grace)))]
                    old = min(idle, key=lambda item: item.accessed, default=None)
                if old is None and full:
                    self.record_capacity_denial(denial, count=count_denial)
                    return None

                # Transfer the old reservation atomically. The successor may read
                # only after the previous worker finishes its last provider read.
                transfer = old is not None and old.owns_session
                if slots and not transfer and not slots.acquire(timeout=0):
                    self.record_capacity_denial(denial, count=count_denial)
                    return None
                try:
                    stream = self._new_stream(self.channels[cid], pinned, standby,
                                              old.finished if transfer else None,
                                              verify_sequence_restarts=verify_sequence_restarts)
                except BaseException:
                    if slots and not transfer:
                        slots.release()
                    raise
                if old is not None:
                    old.owns_session = False
                    old.close()
                    old_manager.draining_reserves.discard(old)
                    if old_manager.active.get(old.channel.id) is old:
                        del old_manager.active[old.channel.id]
                    if not old.standby:
                        self.recycled_idle_streams += 1
            self.active[cid] = stream
            return stream

    def record_capacity_denial(self, denial, *, count=True):
        with self.lock:
            if denial is not None:
                now = time.monotonic()
                denial.update(max_streams=self.max_streams, active=[
                    {"channel_id": self.telemetry_channel_id(sid), "pinned": item.pinned,
                     "standby": item.standby, "pending_requests": item.pending_requests,
                     "idle_seconds": round(now - item.accessed, 1)}
                    for sid, item in self.active.items()])
            if count:
                self.stream_limit_denials += 1

    def active_stream(self, cid: str) -> ActiveStream | None:
        with self.lock:
            stream = self.active.get(cid)
            if stream:
                stream.accessed = time.monotonic()
            return stream

    def sweep_locked(self):
        now = time.monotonic()
        for cid, stream in list(self.active.items()):
            if not stream.pinned and stream.pending_requests == 0 and now - stream.accessed >= self.idle_seconds:
                # An expired worker can still have a provider request in flight.
                # Retain its permit for an atomic handoff to its own cabinet.
                self.draining_reserves.add(stream)
                stream.close()
                del self.active[cid]

    def sweep(self):
        with self.lock:
            self.sweep_locked()

    def cleanup_loop(self):
        while not self.stop.wait(5):
            self.sweep()

    def close(self):
        self.stop.set()
        with self.lock:
            for stream in self.active.values():
                stream.close()
            self.active.clear()

    def status(self, *, include_standby: bool = False) -> bytes:
        with self.lock:
            summaries = []
            for stream in self.active.values():
                if stream.standby and not include_standby:
                    continue
                details = json.loads(stream.gateway.status())
                summaries.append({
                    "id": stream.channel.id,
                    "channel": stream.channel.name,
                    "pinned": stream.pinned,
                    "standby": stream.standby,
                    "ready": details["ready"],
                    "buffer_state": details["buffer_state"],
                    "contiguous_tail_seconds": details["contiguous_tail_seconds"],
                    "effective_buffer_delay_seconds": details["effective_buffer_delay_seconds"],
                    "startup_reserve_seconds": details["startup_reserve_seconds"],
                    "last_published_sequence": details["last_published_sequence"],
                    "seconds_since_published_advance": details["seconds_since_published_advance"],
                    "recovery_mode": details["recovery_mode"],
                    "last_downloaded_sequence": details["last_downloaded_sequence"],
                    "latest_upstream_sequence": details["latest_upstream_sequence"],
                    "seconds_since_new_segment": details["seconds_since_new_segment"],
                    "seconds_since_segment_download": details["seconds_since_segment_download"],
                    "slow_segments": details["slow_segments"],
                    "error_breakdown": details["error_breakdown"],
                    "last_upstream_failure": details["last_upstream_failure"],
                    "seconds_since_last_upstream_failure": details["seconds_since_last_upstream_failure"],
                    "recent_upstream_failures": details["recent_upstream_failures"],
                    "client_manifest_503": details["client_manifest_503"],
                    "client_segment_404": details["client_segment_404"],
                    "recent_client_segment_404": details["recent_client_segment_404"],
                    "pending_requests": stream.pending_requests,
                    "upstream_stalled": details["upstream_stalled"],
                    "errors": details["errors"],
                    "last_error": details["last_error"],
                    "cached_mib": details["cached_mib"],
                    "client_manifest_200": details["client_manifest_200"],
                    "client_segment_200": details["client_segment_200"],
                    "client_segment_206": details["client_segment_206"],
                    "seconds_since_access": round(time.monotonic() - stream.accessed, 1),
                })
            return json.dumps({
                "telemetry_enabled": self.telemetry is not None,
                "telemetry_dropped": self.telemetry.dropped if self.telemetry else 0,
                "channels": len(self.channels),
                "active_streams": len(summaries),
                "max_streams": self.max_streams,
                **(self.upstream_slots.snapshot() if include_standby else
                   {"upstream_request_limit": self.upstream_slots.limit}),
                **({"subscription_group": self.upstream_slots.group_id,
                    "subscription_stream_limit": self.session_slots.snapshot()["upstream_request_limit"],
                    "subscription_streams_active": self.session_slots.snapshot()["upstream_requests_active"]}
                   if include_standby and self.session_slots is not None else {}),
                "delay_seconds": self.delay,
                "startup_wait_seconds": self.startup_wait,
                "warmup_successes": self.warmup_successes,
                "warmup_timeouts": self.warmup_timeouts,
                "stream_limit_denials": self.stream_limit_denials,
                "recycled_idle_streams": self.recycled_idle_streams,
                "legacy_channel": (self.channels[self.legacy_channel_id].name
                                   if self.legacy_channel_id in self.channels else None),
                "catalog_requests": self.catalog_requests,
                "legacy_manifest_requests": self.legacy_manifest_requests,
                "legacy_segment_requests": self.legacy_segment_requests,
                "streams": summaries,
            }, ensure_ascii=False).encode("utf-8")

    def playlist(self, token: str, host: str, *, filter_names: list[str] | None = None,
                 public_base_url: str | None = None, epg_enabled: bool = False,
                 device: str | None = None) -> bytes:
        base_url = public_base_url or f"http://{host}"
        lines = [(
            f'#EXTM3U x-tvg-url="{base_url}/{token}/epg.xml.gz" '
            f'url-tvg="{base_url}/{token}/epg.xml.gz"'
        ) if epg_enabled else "#EXTM3U"]
        allowed = set(filter_names) if filter_names is not None else None
        suffix = "?" + urllib.parse.urlencode({"device": device}) if device else ""
        for cid in self.order:
            c = self.channels[cid]
            if allowed is not None and cid not in allowed:
                continue
            name = c.name.replace("\r", " ").replace("\n", " ").replace('"', "")
            group = c.group.replace("\r", " ").replace("\n", " ").replace('"', "")
            meta = f' tvg-id="{cid}"' + (f' group-title="{group}"' if group else "")
            lines.append(f'#EXTINF:-1{meta},{name}')
            lines.append(f'{base_url}/{token}/channel/{cid}/index.m3u8{suffix}')
        return ("\n".join(lines) + "\n").encode("utf-8")


def make_multi_handler(manager: MultiGateway, token: str,
                       public_base_url: str | None = None,
                       epg_file: Path | None = None,
                       profile_registry=None):
    configured_epg_file = epg_file

    class Handler(BaseHTTPRequestHandler):
        def viewer_signature(self):
            ip = self.client_address[0]
            # Only trust proxy headers when the actual TCP peer is localhost.
            # Never keep original IP or user-agent in SQLite.
            if ip in ("127.0.0.1", "::1"):
                forwarded = self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
                try:
                    if forwarded:
                        ip = str(ipaddress.ip_address(forwarded))
                except ValueError:
                    pass
            return ip, self.headers.get("User-Agent", "")

        def viewer_identity(self):
            telemetry = self._request_manager.telemetry
            return telemetry.viewer(*self.viewer_signature()) if telemetry else ""

        def playback_parameters(self, query):
            values = urllib.parse.parse_qs(query, keep_blank_values=True, max_num_fields=16)
            device, = values.get("device", [None])
            session, = values.get("session", [None])
            if device is not None and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", device) is None:
                raise ValueError("Invalid device")
            if session is not None and (not device or re.fullmatch(r"[a-f0-9]{24}", session) is None):
                raise ValueError("Invalid session")
            return device, session

        def track_client_failure(self, cid, reason, status, route, diagnostics=None):
            manager = self._request_manager
            if manager.telemetry is not None and not self._head:
                manager.telemetry.incident(manager.telemetry_channel_id(cid), "client_error",
                                           f"HTTP_{status}_{reason}", diagnostics={
                                               **(diagnostics or {}), "route": route,
                                               "client": self.viewer_identity()})

        def log_message(self, *_args):
            pass  # No token, viewer IP, or upstream URLs in logs.

        def do_HEAD(self):
            self.serve(True)

        def do_GET(self):
            self.serve(False)

        def respond(self, status, body, content_type, head, extra=None):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            if body is not None:
                self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if not head:
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    return False
            return True

        def serve_epg(self, head: bool, epg_file: Path):
            """Conditional and streaming EPG delivery without reading the 43 MB
            gzip into memory for every HEAD/GET request.
            """
            try:
                with epg_file.open("rb") as source:
                    meta = os.fstat(source.fileno())
                    if not stat.S_ISREG(meta.st_mode) or source.read(2) != b"\x1f\x8b":
                        return self.respond(503, b"Invalid EPG", "text/plain", head)
                    source.seek(0)
                    # Weak validators reflect a file version (not a content hash).
                    etag = f'W/"{meta.st_size:x}-{meta.st_mtime_ns:x}"'
                    modified = formatdate(meta.st_mtime, usegmt=True)
                    headers = {
                        "ETag": etag,
                        "Last-Modified": modified,
                        "Cache-Control": "private, max-age=300, must-revalidate",
                        "X-Content-Type-Options": "nosniff",
                        "Content-Type": "application/gzip",
                    }

                    inm = self.headers.get("If-None-Match")
                    not_modified = False
                    if inm is not None:
                        # RFC 9110: If-None-Match takes precedence over
                        # If-Modified-Since and uses weak comparison.
                        expected = etag.removeprefix("W/")
                        not_modified = any(
                            value.strip().removeprefix("W/") == expected or
                            value.strip() == "*"
                            for value in inm.split(",")
                        )
                    elif self.headers.get("If-Modified-Since"):
                        try:
                            date = parsedate_to_datetime(self.headers["If-Modified-Since"])
                            if date.tzinfo is not None:
                                not_modified = (
                                    int(meta.st_mtime) <= int(date.timestamp())
                                )
                        except (ValueError, TypeError, OverflowError):
                            pass

                    self.send_response(304 if not_modified else 200)
                    for key, value in headers.items():
                        self.send_header(key, value)
                    if not not_modified:
                        self.send_header("Content-Length", str(meta.st_size))
                    self.end_headers()
                    if not head and not not_modified:
                        try:
                            while True:
                                chunk = source.read(256 * 1024)
                                if not chunk:
                                    break
                                self.wfile.write(chunk)
                        except (BrokenPipeError, ConnectionResetError):
                            pass
            except OSError:
                return self.respond(503, b"EPG not generated yet", "text/plain", head)

        def serve(self, head: bool):
            self._head = head
            url = urllib.parse.urlsplit(self.path)
            path = url.path
            preview = re.fullmatch(r"/_admin-preview/([0-9a-f]{24})/(?:index\.m3u8|segment/([0-9]{1,20})\.ts)", path)
            if preview:
                credential = self.headers.get("Authorization", "")
                if (profile_registry is None or self.client_address[0] not in ("127.0.0.1", "::1")
                        or not credential.isascii()
                        or not hmac.compare_digest(credential, "Bearer " + profile_registry.store.monitor_token)):
                    return self.respond(404, b"Not found", "text/plain", head)
                sequence = int(preview[2]) if preview[2] is not None else None
                body = profile_registry.monitor_preview(preview[1], sequence)
                if body is None:
                    return self.respond(404, b"Preview unavailable", "text/plain", head)
                mime = "video/mp2t" if sequence is not None else "application/vnd.apple.mpegurl"
                return self.respond(200, body, mime, head)
            requested_token = path.split("/", 2)[1] if path.startswith("/") else ""
            if profile_registry is None:
                resolved = (manager, token, configured_epg_file) if requested_token == token else None
            else:
                resolved = profile_registry.resolve(requested_token)
            if resolved is None:
                return self.respond(404, b"Not found", "text/plain", head)
            request_manager, active_token, active_epg_file = resolved
            self._request_manager = request_manager
            prefix = "/" + active_token
            if not path.startswith(prefix + "/"):
                return self.respond(404, b"Not found", "text/plain", head)
            route = path[len(prefix) + 1:].split("/")
            if route == ["epg.xml.gz"] and active_epg_file is not None:
                return self.serve_epg(head, active_epg_file)
            if route == ["status"]:
                credential = self.headers.get("Authorization", "")
                include_standby = (profile_registry is not None and credential.isascii()
                                   and hmac.compare_digest(credential, "Bearer " + profile_registry.store.monitor_token))
                if include_standby and url.query == "scope=cabinets":
                    snapshot = {"cabinet_statuses": profile_registry.monitor_snapshot()}
                    return self.respond(200, json.dumps(snapshot, ensure_ascii=False).encode("utf-8"),
                                        "application/json", head)
                data = json.loads(request_manager.status(include_standby=include_standby))
                if profile_registry is not None:
                    pilot = profile_registry.failover_status(active_token)
                    if pilot is not None:
                        data["multi_cdn"] = pilot
                    diagnostics = profile_registry.pilot_diagnostics(active_token)
                    if diagnostics is not None:
                        data["multi_cdn_diagnostics"] = diagnostics
                return self.respond(200, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                                    "application/json", head)
            if route == ["channels.m3u"]:
                try:
                    device, _ = self.playback_parameters(url.query)
                except ValueError:
                    return self.respond(400, b"Invalid playback parameters", "text/plain", head)
                host = self.headers.get("Host", "")
                if not re.fullmatch(r"[A-Za-z0-9.:\-\[\]]{1,255}", host):
                    return self.respond(400, b"Invalid host", "text/plain", head)
                with request_manager.lock:
                    request_manager.catalog_requests += 1
                return self.respond(200, request_manager.playlist(active_token, host,
                                                          public_base_url=public_base_url,
                                                          epg_enabled=active_epg_file is not None,
                                                          device=device),
                                    "audio/x-mpegurl", head)
            # Saved TV favorites may retain the old single-channel URLs
            # even after the catalog URL has been reloaded. Alias only to
            # the explicit first --prewarm channel, not any guessed source.
            with request_manager.lock:
                legacy_id = request_manager.legacy_channel_id
            if legacy_id is not None and route == ["index.m3u8"]:
                with request_manager.lock:
                    request_manager.legacy_manifest_requests += 1
                route = ["channel", legacy_id, "index.m3u8"]
            elif (legacy_id is not None and len(route) == 2
                  and route[0] == "segment" and route[1].endswith(".ts")):
                with request_manager.lock:
                    request_manager.legacy_segment_requests += 1
                route = ["channel", legacy_id, "segment", route[1]]
            if len(route) < 3 or route[0] != "channel":
                return self.respond(404, b"Not found", "text/plain", head)
            cid, resource = route[1], route[2]
            if cid not in request_manager.channels:
                return self.respond(404, b"Unknown channel", "text/plain", head)
            if len(route) == 3 and resource == "index.m3u8":
                if head:
                    # The catalog entry exists. Its live representation and length
                    # are determined on GET, when the TV actually tunes the channel.
                    return self.respond(200, None, "application/vnd.apple.mpegurl", head)
                denial = {} if request_manager.telemetry else None
                try:
                    device, session = self.playback_parameters(url.query)
                except ValueError:
                    return self.respond(400, b"Invalid playback parameters", "text/plain", head)
                player = device or self.viewer_signature()
                manifest_started_at = time.monotonic()
                selection = (profile_registry.begin_manifest(active_token, cid, player, session=session, denial=denial)
                             if profile_registry is not None else None)
                if (selection is not None and selection.superseded) or (session and selection is None):
                    return self.respond(409, b"Channel selection changed", "text/plain", head)
                if selection is None:
                    tuning = None
                    raw = None
                    stream = (profile_registry.start_home(request_manager, cid, denial=denial)
                              if profile_registry is not None else request_manager.start(cid, denial=denial))
                    if stream is not None:
                        with request_manager.lock:
                            stream.pending_requests += 1
                else:
                    tuning, stream, raw = selection.tuning, selection.worker, selection.playlist
                if tuning is None and stream is None:
                    self.track_client_failure(cid, "STREAM_LIMIT", 503, "manifest", denial)
                    return self.respond(503, b"Too many active streams",
                                        "text/plain", head, {"Retry-After": "10"})

                def playlist():
                    if tuning is not None:
                        return profile_registry.publish_failover(tuning.mux, active_token, request=tuning, player=player)
                    return stream.gateway.playlist(active_token)

                # Hold a cold manifest while one of its sources warms up.
                cancelled = tuning.ended if tuning is not None else stream.gateway.stop
                try:
                    if tuning is not None and device and session is None:
                        query = urllib.parse.urlencode({"device": device, "session": tuning.checkpoint.manifest_id(device)})
                        location = f"{prefix}/channel/{cid}/index.m3u8?{query}"
                        return self.respond(307, b"", "text/plain", head, {"Location": location})
                    if tuning is None:
                        raw = playlist()
                    waited = False
                    requested_at = time.monotonic()
                    deadline = requested_at + request_manager.startup_wait
                    handoff_stream = (selection.handoff_worker
                                      if selection is not None and selection.handoff_worker is not None
                                      else stream)
                    handoff = (handoff_stream is not None and handoff_stream.wait_for is not None
                               and handoff_stream.upstream_started_at is None)
                    admission_pending = selection is not None and selection.admission_pending
                    if handoff or admission_pending:
                        # Draining an old request is not warming a new channel.
                        # Bound a stuck transport separately from the new source.
                        deadline += max(request_manager.timeout * 2, 1.0)
                    rotation_budget_added = False
                    delayed_rotation_at = None
                    rotation_hard_deadline = None
                    normal_rotation_deadline = None
                    while raw is None and not request_manager.stop.is_set():
                        if admission_pending and tuning.adaptive_first_upstream_at is not None:
                            deadline = max(requested_at, tuning.adaptive_first_upstream_at) + request_manager.startup_wait
                            admission_pending = False
                            handoff = False
                        if handoff and handoff_stream.upstream_started_at is not None:
                            deadline = max(requested_at, handoff_stream.upstream_started_at) + request_manager.startup_wait
                            handoff = False
                        rotation_at = tuning.adaptive_last_rotation_at if tuning is not None else None
                        if (rotation_at is not None and not rotation_budget_added
                                and not handoff and not admission_pending):
                            rotated_during_request = rotation_at >= manifest_started_at
                            shared_deadline = (rotation_at + max(request_manager.timeout * 2, 1.0)
                                               + request_manager.startup_wait
                                               if tuning.adaptive_rotation_delayed else None)
                            joining_delayed_rotation = (shared_deadline is not None
                                                         and requested_at < shared_deadline)
                            if rotated_during_request or joining_delayed_rotation:
                                rotation_budget_added = True
                                if rotated_during_request and shared_deadline is None:
                                    # One extra bounded window per original request.
                                    deadline += request_manager.startup_wait
                                if shared_deadline is not None:
                                    # A retry during drain inherits the same absolute cap;
                                    # it must not restart the rotation's wait budget.
                                    delayed_rotation_at = rotation_at
                                    normal_rotation_deadline = deadline
                                    rotation_hard_deadline = shared_deadline
                                    deadline = rotation_hard_deadline
                        if (delayed_rotation_at is not None
                                and tuning.adaptive_last_rotation_at == delayed_rotation_at
                                and tuning.adaptive_rotation_upstream_at is not None):
                            deadline = min(rotation_hard_deadline, max(
                                normal_rotation_deadline, tuning.adaptive_rotation_upstream_at
                                + request_manager.startup_wait))
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        waited = True
                        if cancelled.wait(min(0.25, remaining)):
                            break
                        raw = playlist()
                    replaced, context = (profile_registry.finish_manifest(tuning, timed_out=raw is None)
                                         if tuning is not None else (cancelled.is_set(), {}))
                    admission_timeout = context.get("admission_reason") == "POOL_ADMISSION_TIMEOUT"
                    with request_manager.lock:
                        if waited and not replaced and not admission_timeout:
                            if raw is not None:
                                request_manager.warmup_successes += 1
                            else:
                                request_manager.warmup_timeouts += 1
                finally:
                    if stream is not None:
                        with request_manager.lock:
                            stream.pending_requests -= 1
                            stream.accessed = time.monotonic()
                if replaced:
                    return self.respond(409, b"Channel selection changed", "text/plain", head)
                if admission_timeout:
                    self.track_client_failure(cid, "POOL_ADMISSION_TIMEOUT", 503, "manifest", context)
                    return self.respond(503, b"Timed out waiting for stream capacity",
                                        "text/plain", head, {"Retry-After": "2"})
                if raw is None:
                    self.track_client_failure(cid, "MANIFEST_WARMUP", 503, "manifest")
                    if request_manager.telemetry is not None and not head:
                        context["startup_wait_seconds"] = request_manager.startup_wait
                        context["manifest_wait_elapsed_seconds"] = round(time.monotonic() - requested_at, 2)
                        if delayed_rotation_at is not None:
                            context["rotation_waited_for_drain"] = True
                            context["rotation_replacement_admitted"] = (
                                tuning.adaptive_last_rotation_at == delayed_rotation_at
                                and tuning.adaptive_rotation_upstream_at is not None)
                        request_manager.telemetry.incident(request_manager.telemetry_channel_id(cid),
                                                           "startup_timeout", "MANIFEST_WARMUP_TIMEOUT",
                                                           diagnostics=context)
                    if stream is not None:
                        stream.gateway.record_client("manifest", 503)
                    return self.respond(503, b"Buffer warming up; reselect channel",
                                        "text/plain", head, {"Retry-After": "2"})
                # The legacy single-channel gateway outputs /TOKEN/segment/...
                # Inject this channel's stable ID without touching source URLs.
                before = f"/{active_token}/segment/".encode()
                after = f"/{active_token}/channel/{cid}/segment/".encode()
                if profile_registry is not None and tuning is None:
                    after += b"native."
                if stream is not None:
                    stream.gateway.record_client("manifest", 200)
                sent = self.respond(200, raw.replace(before, after), "application/vnd.apple.mpegurl", head)
                if sent and request_manager.telemetry is not None:
                    # Extract only the public sequence and target duration from the exact response.
                    edge = re.search(rb"[/.]([0-9]+)\.ts\s*$", raw)
                    target = re.search(rb"#EXT-X-TARGETDURATION:(\d+)", raw)
                    if edge and target:
                        generation = tuning.mux.generation if tuning is not None else stream.delivery_generation
                        request_manager.telemetry.observe_manifest(
                            request_manager.telemetry_channel_id(cid), self.viewer_identity(),
                            generation + "." + edge[1].decode("ascii"), int(target[1]),
                            window_seconds=sum(float(value) for value in re.findall(rb"#EXTINF:([0-9.]+),", raw)))
                return
            if len(route) == 4 and resource == "segment" and route[3].endswith(".ts"):
                match = re.fullmatch(r"(?:(native|[a-f0-9]{24})\.)?([0-9]{1,20})\.ts", route[3])
                if match is None:
                    return self.respond(404, b"Invalid segment", "text/plain", head)
                generation, seq = match[1], int(match[2])
                # Older virtual and native manifests both used bare numbers.
                # Only the original prewarm alias is unambiguously native.
                if generation is None and profile_registry is not None and path.startswith(prefix + "/channel/"):
                    self.track_client_failure(cid, "STREAM_EXPIRED", 404, "segment")
                    return self.respond(404, b"Segment expired", "text/plain", head)
                mux = None
                if generation not in (None, "native"):
                    mux = profile_registry.existing_failover(active_token, cid) if profile_registry else None
                    if mux is None or mux.generation != generation:
                        self.track_client_failure(cid, "STREAM_EXPIRED", 404, "segment")
                        return self.respond(404, b"Segment expired", "text/plain", head)
                # An expired stream is not restarted on a stale segment URL.
                stream = request_manager.active_stream(cid)
                if mux is None and stream is None:
                    self.track_client_failure(cid, "STREAM_EXPIRED", 404, "segment")
                    return self.respond(404, b"Stream expired", "text/plain", head)
                source = request_manager.profile_slot
                if mux is not None:
                    record = mux.segment_record(seq)
                    data = record.content if record else None
                    if record:
                        source = record.source_slot
                    piece = f"{generation}.{seq}"
                else:
                    with stream.gateway.lock:
                        data = stream.gateway.segment(seq, record_miss=True)
                        piece = f"{stream.delivery_generation}.{stream.gateway.cache_epoch}.{seq}"
                if data is None:
                    self.track_client_failure(cid, "SEGMENT_CACHE_MISS", 404, "segment")
                    return self.respond(404, b"Segment not in cache", "text/plain", head)
                extra = {"Accept-Ranges": "bytes"}
                requested_range = self.headers.get("Range")
                if requested_range:
                    match = re.fullmatch(r"bytes=(\d*)-(\d*)", requested_range)
                    if not match or not any(match.groups()):
                        return self.respond(416, b"", "video/mp2t", head,
                                            {"Content-Range": f"bytes */{len(data)}"})
                    if match.group(1):
                        first = int(match.group(1))
                        last = int(match.group(2)) if match.group(2) else len(data) - 1
                    else:
                        suffix = int(match.group(2))
                        first, last = max(0, len(data) - suffix), len(data) - 1
                    if first >= len(data) or last < first:
                        return self.respond(416, b"", "video/mp2t", head,
                                            {"Content-Range": f"bytes */{len(data)}"})
                    last = min(last, len(data) - 1)
                    extra["Content-Range"] = f"bytes {first}-{last}/{len(data)}"
                    data = data[first:last + 1]
                status = 206 if requested_range else 200
                if stream is not None:
                    stream.gateway.record_client("segment", status)
                if self.respond(status, data, "video/mp2t", head, extra) and not head and request_manager.telemetry:
                    request_manager.telemetry.observe_segment(request_manager.telemetry_channel_id(cid),
                                                             self.viewer_identity(), piece=piece, source=source)
                return
            return self.respond(404, b"Not found", "text/plain", head)

    return Handler


def main(argv=None):
    p = argparse.ArgumentParser(description="On-demand multi-channel LAN IPTV gateway")
    p.add_argument("--playlist", type=Path, required=True)
    p.add_argument("--delay", type=int, default=30)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--advertise-host", default=None)
    p.add_argument("--public-base-url", default=None,
                   help="HTTPS origin advertised in M3U links when served behind a TLS reverse proxy")
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--timeout", type=float, default=12)
    p.add_argument("--poll", type=float, default=2)
    p.add_argument("--cache-mib", type=int, default=128,
                   help="Per-active-channel cache limit in MiB")
    p.add_argument("--max-streams", type=int, default=3)
    p.add_argument("--idle-seconds", type=float, default=90)
    p.add_argument("--startup-wait", type=float,
                   help="Hold a cold channel's first manifest request up to N seconds "
                        "(default 18s, plus the startup reserve when required)")
    p.add_argument("--startup-reserve", type=float, default=30,
                   help="Extra cached video requested at startup (default 30s, capped at --delay)")
    p.add_argument("--require-startup-reserve", action="store_true",
                   help="Wait for the startup reserve even after the 3-second fast-start deadline")
    p.add_argument("--switch-grace", type=float, default=20,
                   help="At stream limit, reclaim non-pinned channels idle for N seconds")
    p.add_argument("--prewarm", action="append", default=[],
                   help="Exact channel name to keep buffered; repeatable")
    p.add_argument("--filter", action="append", default=[],
                   help="Show only channels whose names contain this text; repeatable")
    p.add_argument("--token-file", type=Path, default=Path(".iptv_gateway_token"))
    p.add_argument("--telemetry-db", type=Path, default=None,
                   help="Opt-in SQLite viewing estimates and incident history; stored outside GitHub")
    p.add_argument("--epg-file", type=Path, default=None,
                   help="Generated private XMLTV gzip file served at /TOKEN/epg.xml.gz")
    p.add_argument("--playlist-url-env", default=None)
    p.add_argument("--profiles-dir", type=Path, default=Path(".iptv_profiles"),
                   help="Owner-only persisted five-TV-profile configuration")
    args = p.parse_args(argv)
    if (args.profiles_dir / "two-streams-per-cabinet.enabled").exists():
        args.max_streams = 2
    if args.startup_wait is None:
        args.startup_wait = 18
        if args.require_startup_reserve:
            args.startup_wait += min(args.startup_reserve, args.delay)
    if not (15 <= args.delay <= 120 and args.poll > 0 and args.timeout > 0
            and 32 <= args.cache_mib <= 2048 and 1 <= args.max_streams <= 8
            and args.idle_seconds >= 15 and 0 <= args.startup_wait <= 180
            and 0 < args.startup_reserve <= 120
            and 10 <= args.switch_grace <= args.idle_seconds
            and 1 <= args.port <= 65535):
        p.error("Invalid delay, poll, timeout, cache-mib, max-streams, idle-seconds, startup-wait, startup-reserve, switch-grace, or port")
    if args.public_base_url and not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?/?", args.public_base_url):
        p.error("--public-base-url must be an HTTPS origin without a path, e.g. https://tv.example.com")
    public_base_url = args.public_base_url.rstrip("/") if args.public_base_url else None
    private_url = os.environ.get(args.playlist_url_env) if args.playlist_url_env else None
    if args.playlist_url_env and not private_url:
        p.error("Playlist URL environment variable was not set")

    # Prefer a fresh authorized playlist on startup; fall back to the local
    # private M3U if the source service is temporarily unavailable.
    channels = []
    if private_url:
        try:
            source = private_playlist_text(args.playlist, private_url, args.timeout)
            channels = channels_from_text(source)
            if not channels:
                print("Remote playlist contains no channels; using local M3U.")
        except (OSError, ValueError, http.client.HTTPException) as exc:
            print(f"Remote playlist unavailable ({safe_error(exc)}); using local M3U.")
    if not channels:
        try:
            channels = channels_from_text(args.playlist.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            p.error("Could not read local M3U playlist")
    if args.filter:
        patterns = [x.casefold() for x in args.filter]
        channels = [c for c in channels if any(q in c.name.casefold() for q in patterns)]
    if not channels:
        p.error("No channels found")
    if len({c.id for c in channels}) != len(channels):
        p.error("Channel ID collision")
    from iptv_profiles import ProfileStore
    from iptv_profile_gateway import create_profile_registry
    store = ProfileStore(args.profiles_dir, args.playlist, args.epg_file, args.token_file)
    primary_profile = store.get(1)
    legacy_limit = primary_profile.get("max_streams", args.max_streams)
    telemetry = Telemetry(args.telemetry_db) if args.telemetry_db else None
    manager = MultiGateway(channels, args.playlist, private_url, args.delay,
                           args.timeout, args.poll, args.cache_mib,
                           args.max_streams, args.idle_seconds,
                           args.startup_wait, args.switch_grace, args.startup_reserve,
                           telemetry=telemetry, upstream_slots=UpstreamSlots(legacy_limit),
                           require_startup_reserve=args.require_startup_reserve)
    try:
        token = load_or_create_token(args.token_file)
    except (OSError, UnicodeError, ValueError):
        p.error("Could not load persistent token")
    prewarm = []
    for name in args.prewarm:
        found = [c for c in channels if c.name.casefold() == name.casefold()]
        if len(found) != 1:
            p.error(f"Expected exactly one prewarm channel named {name!r}, got {len(found)}")
        prewarm.append(found[0].id)
    prewarm = list(dict.fromkeys(prewarm))
    if len(prewarm) > args.max_streams:
        p.error("More prewarm channels than max-streams")
    # Preserve old /TOKEN/index.m3u8 and /TOKEN/segment/NN.ts links
    # only when the operator explicitly selects a known legacy channel.
    if prewarm:
        manager.legacy_channel_id = prewarm[0]
    profile_registry = create_profile_registry(
        store, manager, token, args.epg_file,
        dict(delay=args.delay, timeout=args.timeout, poll=args.poll,
             cache_mib=args.cache_mib, max_streams=args.max_streams,
             idle_seconds=args.idle_seconds, startup_wait=args.startup_wait,
             switch_grace=args.switch_grace, startup_reserve=args.startup_reserve,
             telemetry=telemetry, require_startup_reserve=args.require_startup_reserve))
    if not profile_registry.legacy_detached:
        for cid in prewarm:
            if manager.start(cid, pinned=True) is None:
                break
    server = ThreadingHTTPServer((args.host, args.port),
                                 make_multi_handler(manager, token, public_base_url,
                                                    args.epg_file, profile_registry))
    server.daemon_threads = True
    sweep_thread = threading.Thread(target=manager.cleanup_loop, daemon=True)
    sweep_thread.start()
    shown = args.advertise_host or ("<PC_LAN_IP>" if args.host == "0.0.0.0" else args.host)
    print(f"Loaded {len(channels)} channels; prewarming {len(prewarm)}. Source URLs hidden.")
    shown_base = public_base_url or f"http://{shown}:{args.port}"
    print(f"TV playlist URL: {shown_base}/{token}/channels.m3u")
    print(f"Status: {shown_base}/{token}/status")
    if args.epg_file:
        print(f"EPG URL: {shown_base}/{token}/epg.xml.gz")
    print("Cold channels take time to buffer; prewarm favorites. Ctrl+C to stop.")
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        profile_registry.close()
        manager.close()
        if telemetry is not None:
            telemetry.close()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
