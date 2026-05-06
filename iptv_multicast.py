#!/usr/bin/env python3
"""
iptv_multicast.py — IPTV to UDP Multicast manager
Parses an M3U playlist, lets you pick channels, assigns multicast
addresses, generates systemd services and a client M3U.

Usage:
  python3 iptv_multicast.py select  -m playlist.m3u [-c config.json]
  python3 iptv_multicast.py generate [-c config.json] [-o ./services]
  python3 iptv_multicast.py status  [-c config.json]
"""

import argparse
import concurrent.futures
import curses
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional


# ---------------------------------------------------------------------------
# M3U parsing
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# HLS quality resolver
# ---------------------------------------------------------------------------

def _parse_hls_attrs(line: str) -> dict[str, str]:
    """Parse HLS tag attributes from a line such as #EXT-X-STREAM-INF:..."""
    _, _, attrs = line.partition(":")
    parsed = {}
    for key, value in re.findall(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', attrs):
        parsed[key] = value.strip('"')
    return parsed


def _resolve_hls_uri(base_url: str, uri: str) -> str:
    return urllib.parse.urljoin(base_url, uri)


def resolve_hls_stream(url: str, target_height: Optional[int] = None) -> dict[str, object]:
    """
    Resolve a channel URL into the source URL and optional ffmpeg maps.

    For ordinary HLS masters, this returns the selected video sub-playlist.
    For HLS masters with separate EXT-X-MEDIA audio tracks, ffmpeg must read
    the master playlist and map the selected video rendition plus the first
    audio track, otherwise the generated service emits video only.
    """
    default = {"source_url": url, "stream_maps": "", "separate_audio": False}
    if target_height is None:
        return default

    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        # Follow redirects
        with urllib.request.urlopen(req, timeout=8) as resp:
            final_url = resp.url          # URL after redirects
            content   = resp.read().decode("utf-8", errors="replace")
    except Exception as e:
        print(f"  {YELLOW}Warning: could not resolve HLS variants for {url}: {e}{RESET}")
        return default

    if "#EXT-X-STREAM-INF" not in content:
        return default   # not a master playlist

    # Parse variants and alternate audio groups in playlist order. FFmpeg exposes
    # each media playlist as an input stream in this same order, so keeping the
    # absolute stream indexes lets generated -map options be explicit.
    audio_groups: dict[str, int] = {}
    stream_index = 0
    variants = []
    lines = content.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-MEDIA") and "TYPE=AUDIO" in line:
            attrs = _parse_hls_attrs(line)
            group_id = attrs.get("GROUP-ID")
            uri = attrs.get("URI")
            if group_id and uri and group_id not in audio_groups:
                audio_groups[group_id] = stream_index
            if uri:
                stream_index += 1
        elif line.startswith("#EXT-X-STREAM-INF"):
            attrs = _parse_hls_attrs(line)
            res_m = re.search(r'\d+x(\d+)', attrs.get("RESOLUTION", ""))
            height = int(res_m.group(1)) if res_m else 0
            bw = int(attrs.get("BANDWIDTH", "0") or 0)
            audio_group = attrs.get("AUDIO", "")
            # Next non-empty line is the URI
            j = i + 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            if j < len(lines):
                uri = lines[j].strip()
                variants.append({
                    "height": height,
                    "bandwidth": bw,
                    "uri": uri,
                    "audio_group": audio_group,
                    "video_index": stream_index,
                })
                stream_index += 1

    if not variants:
        return default

    # Pick variant whose height is closest to target_height
    best = min(variants, key=lambda v: abs(v["height"] - target_height))
    audio_group = best.get("audio_group", "")

    if audio_group and audio_group in audio_groups:
        return {
            "source_url": final_url,
            "stream_maps": f"-map 0:{best['video_index']} -map 0:{audio_groups[audio_group]}",
            "separate_audio": True,
            "selected_height": best["height"],
            "bandwidth": best["bandwidth"],
        }

    return {
        "source_url": _resolve_hls_uri(final_url, str(best["uri"])),
        "stream_maps": "",
        "separate_audio": False,
        "selected_height": best["height"],
        "bandwidth": best["bandwidth"],
    }


def resolve_hls_url(url: str, target_height: Optional[int] = None) -> str:
    """Backward-compatible helper returning only the selected source URL."""
    return str(resolve_hls_stream(url, target_height=target_height)["source_url"])


def compute_eit_muxrate(stream: dict[str, object]) -> str:
    """Return an internal ffmpeg -muxrate value with enough stuffing for EIT."""
    try:
        bandwidth = int(stream.get("bandwidth") or 0)
    except (TypeError, ValueError):
        bandwidth = 0

    # HLS BANDWIDTH is bits/sec, but some live sources exceed it in short
    # bursts. This muxrate is only used inside the local FFmpeg -> TSDuck pipe;
    # leftover stuffing is removed before multicast output.
    eit_allowance = 64_000
    minimum_muxrate = 1_000_000
    muxrate = max(minimum_muxrate, int((bandwidth + eit_allowance) * 1.5))
    muxrate = ((muxrate + 999) // 1000) * 1000
    return f"{muxrate // 1000}k"


def fetch_m3u(source: str) -> str:
    """Fetch M3U content from a URL or local file path. Returns raw text."""
    if source.startswith("http://") or source.startswith("https://"):
        print(f"Fetching M3U from URL: {source}")
        req = urllib.request.Request(source, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read().decode("utf-8", errors="replace")
    else:
        path = Path(source)
        if not path.exists():
            sys.exit(f"Error: M3U file not found: {path}")
        return path.read_text(encoding="utf-8", errors="replace")


def parse_m3u(path: str) -> list[dict]:
    """Parse an M3U playlist (file path or URL) and return a list of channel dicts."""
    channels = []
    content = fetch_m3u(path)
    lines = content.splitlines()

    i = 0
    if lines and lines[0].startswith("#EXTM3U"):
        i = 1

    while i < len(lines):
        line = lines[i].strip()
        if line.startswith("#EXTINF"):
            info_line = line
            # Find the next non-empty, non-comment line (the URL)
            j = i + 1
            while j < len(lines) and (not lines[j].strip() or lines[j].strip().startswith("#")):
                j += 1

            url = lines[j].strip() if j < len(lines) else ""
            channel = _parse_extinf(info_line, url)
            if url and not url.startswith("#"):
                channels.append(channel)
            i = j + 1
        else:
            i += 1

    return channels


def _parse_extinf(info_line: str, url: str) -> dict:
    """Extract metadata from a #EXTINF line."""
    # Channel display name: everything after the last comma
    name_match = re.search(r',(.+)$', info_line)
    name = name_match.group(1).strip() if name_match else "Unknown"

    def attr(key):
        m = re.search(rf'{key}="([^"]*)"', info_line, re.IGNORECASE)
        return m.group(1) if m else ""

    return {
        "name": name,
        "tvg_id": attr("tvg-id"),
        "tvg_name": attr("tvg-name"),
        "tvg_logo": attr("tvg-logo"),
        "group": attr("group-title"),
        "url": url,
        "multicast_addr": "",
        "multicast_port": 1234,
        "quality": None,   # None = auto (ffmpeg picks highest); or int height e.g. 720
    }


# ---------------------------------------------------------------------------
# Multicast address helpers
# ---------------------------------------------------------------------------

def auto_assign_addresses(channels: list[dict], base: str = "239.1.1.1", port: int = 1234):
    """Auto-assign sequential multicast addresses starting from base."""
    addr = ipaddress.IPv4Address(base)
    for ch in channels:
        if not ch.get("multicast_addr"):
            ch["multicast_addr"] = str(addr)
            ch["multicast_port"] = port
            # Increment address, wrapping .x from 1–254
            addr = _next_multicast_addr(addr)


def _next_multicast_addr(addr: ipaddress.IPv4Address) -> ipaddress.IPv4Address:
    packed = int(addr) + 1
    # Skip .0 and .255 in last octet
    candidate = ipaddress.IPv4Address(packed)
    while candidate.packed[-1] in (0, 255):
        packed += 1
        candidate = ipaddress.IPv4Address(packed)
    return candidate


def validate_multicast(addr: str) -> bool:
    try:
        ip = ipaddress.IPv4Address(addr)
        return ip.is_multicast
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# Interactive channel selector
# ---------------------------------------------------------------------------

CLEAR = "\033[2J\033[H"
BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
CYAN = "\033[36m"
RESET = "\033[0m"


def run_select(m3u_path: str, config_path: str):
    print(f"\n{BOLD}Parsing M3U:{RESET} {m3u_path}")
    all_channels = parse_m3u(m3u_path)
    if not all_channels:
        sys.exit("No channels found in M3U file.")
    print(f"Found {len(all_channels)} channels.\n")

    # Group listing
    groups = sorted({ch["group"] for ch in all_channels if ch["group"]})
    if groups:
        print(f"{BOLD}Groups available:{RESET}")
        for g in groups:
            count = sum(1 for ch in all_channels if ch["group"] == g)
            print(f"  {DIM}{g}{RESET} ({count} channels)")
        print()

    # Load existing config if present
    existing_config = {}
    existing = {}
    cfg_path = Path(config_path)
    if cfg_path.exists():
        with open(cfg_path) as f:
            existing_config = json.load(f)
        existing_list = existing_config.get("channels", [])
        existing = {ch["url"]: ch for ch in existing_list}
        print(f"{YELLOW}Loaded existing config from {config_path}{RESET}\n")

    print(f"Opening channel selector TUI...\n")
    selected_channels = tui_select(all_channels, existing)

    if not selected_channels:
        sys.exit("No channels selected. Exiting.")

    print(f"\n{GREEN}Selected {len(selected_channels)} channels.{RESET}")

    # Merge with existing config (preserve existing multicast addrs)
    for ch in selected_channels:
        if ch["url"] in existing:
            ch["multicast_addr"] = existing[ch["url"]]["multicast_addr"]
            ch["multicast_port"] = existing[ch["url"]]["multicast_port"]
            # quality comes from the TUI (already set); only fall back to existing if TUI left it None
            if ch.get("quality") is None and existing[ch["url"]].get("quality") is not None:
                ch["quality"] = existing[ch["url"]]["quality"]

    # Ask for base multicast address — default from existing config
    default_base = existing_config.get("base_multicast", "239.1.1.1")
    base_input = input(f"\nBase multicast address [{default_base}]: ").strip()
    base_addr = base_input if base_input else default_base

    if not validate_multicast(base_addr):
        print(f"{YELLOW}Warning: {base_addr} doesn't look like a valid multicast address. Using {default_base}.{RESET}")
        base_addr = default_base

    default_port = existing_config.get("default_port", 1234)
    port_input = input(f"Multicast port [{default_port}]: ").strip()
    try:
        port = int(port_input) if port_input else default_port
    except ValueError:
        port = default_port

    # XMLTV EPG URL — default from existing config
    existing_xmltv = existing_config.get("xmltv_url", "")
    xmltv_prompt = f"XMLTV guide URL [{existing_xmltv}]: " if existing_xmltv else "XMLTV guide URL (leave blank to skip): "
    xmltv_input = input(f"\n{xmltv_prompt}").strip()
    xmltv_url = xmltv_input if xmltv_input else existing_xmltv

    auto_assign_addresses(selected_channels, base=base_addr, port=port)

    # Summary
    print(f"\n{BOLD}{'#':<4} {'Channel':<38} {'Quality':<8} {'Multicast Address':<20} {'Source URL'}{RESET}")
    print("-" * 110)
    for i, ch in enumerate(selected_channels, 1):
        url_short = ch["url"][:45] + "..." if len(ch["url"]) > 48 else ch["url"]
        q_str = "auto" if ch.get("quality") is None else f"{ch['quality']}p"
        print(f"{i:<4} {ch['name'][:38]:<38} {q_str:<8} {ch['multicast_addr']+':'+str(ch['multicast_port']):<20} {DIM}{url_short}{RESET}")

    confirm = input(f"\n{BOLD}Save this configuration? [Y/n]:{RESET} ").strip().lower()
    if confirm in ("n", "no"):
        sys.exit("Aborted.")

    config = {
        "m3u_source": m3u_path if m3u_path.startswith(("http://", "https://")) else str(Path(m3u_path).resolve()),
        "base_multicast": base_addr,
        "default_port": port,
        "xmltv_url": xmltv_url,
        "channels": selected_channels,
    }
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    with open(cfg_path, "w") as f:
        json.dump(config, f, indent=2)

    print(f"\n{GREEN}Config saved to {config_path}{RESET}")
    print(f"Run {BOLD}python3 iptv_multicast.py generate{RESET} to create systemd services and client M3U.\n")


# ---------------------------------------------------------------------------
# Curses TUI channel selector
# ---------------------------------------------------------------------------

# Colour pair IDs
_C_NORMAL   = 1
_C_SELECTED = 2
_C_CURSOR   = 3
_C_CUR_SEL  = 4
_C_HEADER   = 5
_C_FILTER   = 6
_C_DIM      = 7


_QUALITY_PRESETS = [None, 1080, 720, 540, 480, 360]   # None = auto/highest


def tui_select(channels: list[dict], existing: dict) -> list[dict]:
    """Launch the interactive curses TUI and return chosen channels."""
    pre_selected = {i for i, ch in enumerate(channels) if ch["url"] in existing}
    # Pre-populate quality from existing config
    pre_qualities = {
        i: existing[ch["url"]].get("quality")
        for i, ch in enumerate(channels)
        if ch["url"] in existing and existing[ch["url"]].get("quality") is not None
    }
    result = curses.wrapper(_tui_main, channels, pre_selected, pre_qualities)
    return result


def _tui_main(stdscr, channels: list[dict], pre_selected: set,
              pre_qualities: dict = None) -> list[dict]:
    # ── Curses setup ──────────────────────────────────────────────────────────
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(_C_NORMAL,   curses.COLOR_WHITE,  -1)
    curses.init_pair(_C_SELECTED, curses.COLOR_GREEN,  -1)
    curses.init_pair(_C_CURSOR,   curses.COLOR_BLACK,  curses.COLOR_WHITE)
    curses.init_pair(_C_CUR_SEL,  curses.COLOR_GREEN,  curses.COLOR_WHITE)
    curses.init_pair(_C_HEADER,   curses.COLOR_CYAN,   -1)
    curses.init_pair(_C_FILTER,   curses.COLOR_YELLOW, -1)
    curses.init_pair(_C_DIM,      curses.COLOR_WHITE,  -1)
    curses.curs_set(0)
    stdscr.keypad(True)

    selected    = set(pre_selected)
    qualities   = dict(pre_qualities or {})   # index → int height or None (auto)
    filter_str  = ""
    filter_mode = False
    cursor      = 0
    scroll      = 0

    def visible_indices() -> list[int]:
        if not filter_str:
            return list(range(len(channels)))
        f = filter_str.lower()
        return [i for i, ch in enumerate(channels)
                if f in ch["name"].lower() or f in ch["group"].lower()]

    while True:
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        vis = visible_indices()

        # Clamp cursor
        if vis:
            cursor = max(0, min(cursor, len(vis) - 1))

        list_h = max(1, h - 5)   # rows available for the channel list

        # Adjust scroll so cursor stays in view
        if vis:
            if cursor < scroll:
                scroll = cursor
            elif cursor >= scroll + list_h:
                scroll = cursor - list_h + 1

        # ── Header ────────────────────────────────────────────────────────────
        sel_badge = f"  {len(selected)} selected  "
        title     = " IPTV Channel Selector"
        pad       = w - len(title) - len(sel_badge)
        try:
            stdscr.attron(curses.color_pair(_C_HEADER) | curses.A_BOLD)
            stdscr.addstr(0, 0, (title + " " * max(0, pad) + sel_badge)[:w])
            stdscr.attroff(curses.color_pair(_C_HEADER) | curses.A_BOLD)
        except curses.error:
            pass

        # ── Filter bar ────────────────────────────────────────────────────────
        if filter_mode:
            bar = f" Filter: {filter_str}█"
            attr = curses.color_pair(_C_FILTER) | curses.A_BOLD
        elif filter_str:
            bar = f" Filter: {filter_str}  (ESC to clear)"
            attr = curses.color_pair(_C_FILTER)
        else:
            bar = " / to filter by name or group"
            attr = curses.color_pair(_C_DIM) | curses.A_DIM
        try:
            stdscr.attron(attr)
            stdscr.addstr(1, 0, (bar + " " * w)[:w])
            stdscr.attroff(attr)
        except curses.error:
            pass

        # ── Separator ─────────────────────────────────────────────────────────
        try:
            stdscr.addstr(2, 0, ("─" * w)[:w])
        except curses.error:
            pass

        # ── Channel list ──────────────────────────────────────────────────────
        qual_w  = 6   # "auto  " / "1080p " / "720p  " etc.
        group_w = 16
        name_w  = max(10, w - 7 - qual_w - group_w - 3)

        for row, vi in enumerate(vis[scroll : scroll + list_h]):
            ch         = channels[vi]
            is_sel     = vi in selected
            is_cur     = (scroll + row) == cursor

            checkbox = "[x]" if is_sel else "[ ]"
            name     = ch["name"][:name_w].ljust(name_w)
            group    = ch["group"][:group_w].rjust(group_w)
            q_val    = qualities.get(vi)
            qual_str = ("auto" if q_val is None else f"{q_val}p").ljust(qual_w)
            line     = f" {checkbox} {name} {qual_str}{group} "

            if is_cur and is_sel:
                attr = curses.color_pair(_C_CUR_SEL) | curses.A_BOLD
            elif is_cur:
                attr = curses.color_pair(_C_CURSOR) | curses.A_BOLD
            elif is_sel:
                attr = curses.color_pair(_C_SELECTED)
            else:
                attr = curses.color_pair(_C_NORMAL)

            try:
                stdscr.attron(attr)
                stdscr.addstr(3 + row, 0, line[:w])
                stdscr.attroff(attr)
            except curses.error:
                pass

        # ── Scrollbar hint ────────────────────────────────────────────────────
        if vis and len(vis) > list_h:
            pct = int(scroll / max(1, len(vis) - list_h) * (list_h - 1))
            try:
                stdscr.addstr(3 + pct, w - 1, "█")
            except curses.error:
                pass

        # ── Footer ────────────────────────────────────────────────────────────
        footer = " ↑↓/jk Nav  SPACE Toggle  A All/None  R Quality  / Filter  ESC Clear  ENTER Confirm  Q Quit"
        try:
            stdscr.attron(curses.A_REVERSE)
            stdscr.addstr(h - 1, 0, (footer + " " * w)[:w])
            stdscr.attroff(curses.A_REVERSE)
        except curses.error:
            pass

        stdscr.refresh()

        # ── Input handling ────────────────────────────────────────────────────
        key = stdscr.getch()

        if filter_mode:
            if key == 27:                          # ESC — cancel filter
                filter_mode = False
                filter_str  = ""
                cursor      = 0
            elif key in (curses.KEY_ENTER, 10, 13):
                filter_mode = False
                cursor      = 0
            elif key in (curses.KEY_BACKSPACE, 127, 8):
                filter_str = filter_str[:-1]
            elif 32 <= key <= 126:
                filter_str += chr(key)
        else:
            if key in (curses.KEY_UP, ord('k')):
                cursor = max(0, cursor - 1)
            elif key in (curses.KEY_DOWN, ord('j')):
                cursor = min(len(vis) - 1, cursor + 1) if vis else 0
            elif key == curses.KEY_PPAGE:
                cursor = max(0, cursor - list_h)
            elif key == curses.KEY_NPAGE:
                cursor = min(len(vis) - 1, cursor + list_h) if vis else 0
            elif key == curses.KEY_HOME:
                cursor = 0
            elif key == curses.KEY_END:
                cursor = max(0, len(vis) - 1)
            elif key == ord(' '):
                if vis:
                    vi = vis[cursor]
                    if vi in selected:
                        selected.discard(vi)
                    else:
                        selected.add(vi)
                    # Auto-advance
                    cursor = min(len(vis) - 1, cursor + 1)
            elif key in (ord('a'), ord('A')):
                if len(selected) == len(channels):
                    selected.clear()
                else:
                    selected = set(range(len(channels)))
            elif key in (ord('r'), ord('R')):
                # Cycle quality preset for the channel under the cursor
                if vis:
                    vi = vis[cursor]
                    cur_q = qualities.get(vi)
                    idx   = _QUALITY_PRESETS.index(cur_q) if cur_q in _QUALITY_PRESETS else 0
                    next_q = _QUALITY_PRESETS[(idx + 1) % len(_QUALITY_PRESETS)]
                    if next_q is None:
                        qualities.pop(vi, None)
                    else:
                        qualities[vi] = next_q
            elif key == ord('/'):
                filter_mode = True
            elif key == 27:                        # ESC — clear filter
                filter_str = ""
                cursor     = 0
            elif key in (curses.KEY_ENTER, 10, 13):
                if selected:
                    result = []
                    for i in sorted(selected):
                        ch = dict(channels[i])
                        ch["quality"] = qualities.get(i)  # None = auto
                        result.append(ch)
                    return result
            elif key in (ord('q'), ord('Q')):
                return []

    return []


# ---------------------------------------------------------------------------
# Service / M3U generator
# ---------------------------------------------------------------------------

RADIO_ASSET_DIR = "/opt/iptv-multicast/assets"

SERVICE_TEMPLATE = """\
[Unit]
Description=IPTV Multicast: {name}
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=60
StartLimitBurst=5

[Service]
Type=simple
Restart=always
RestartSec=10
ExecStart=/bin/bash -c '/usr/bin/ffmpeg \
    -hide_banner -loglevel warning \
    -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 \
    -fflags +genpts+discardcorrupt \
    -i "{source_url}" {stream_maps} \
    -c copy -f mpegts pipe:1 2>/dev/null | \
  /usr/bin/ffmpeg \
    -hide_banner -loglevel warning \
    -re -thread_queue_size 8192 \
    -f mpegts -i pipe:0 \
    -c copy -f mpegts \
    "udp://{multicast_addr}:{port}?pkt_size=1316&ttl=5&buffer_size=2097152"'
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
"""

# Service template with tsduck EIT injection as a third pipe stage.
# Requires tsp (tsduck) and a pre-generated EIT XML file.
SERVICE_TEMPLATE_EIT = """\
[Unit]
Description=IPTV Multicast: {name}
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=60
StartLimitBurst=5

[Service]
Type=simple
Restart=always
RestartSec=10
ExecStart=/bin/bash -c '/usr/bin/ffmpeg \
    -hide_banner -loglevel warning \
    -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 \
    -fflags +genpts+discardcorrupt \
    -i "{source_url}" {stream_maps} \
    -c copy -f mpegts pipe:1 2>/dev/null | \
  /usr/bin/ffmpeg \
    -hide_banner -loglevel warning \
    -re -thread_queue_size 8192 \
    -f mpegts -i pipe:0 \
    -c copy -mpegts_service_id {service_id} \
    -muxrate {muxrate} -f mpegts pipe:1 2>/dev/null | \
  /usr/bin/tsp \
    -I file /dev/stdin \
    -P filter --negate --pid 18 \
    -P inject "{eit_file}" --poll-files --bitrate 30000 --pid 18 \
    -P filter --negate --pid 0x1FFF \
    -P continuity --fix \
    -O ip {multicast_addr}:{port} --ttl 5 --packet-burst 7'
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
"""

SERVICE_TEMPLATE_RADIO_LOGO = """\
[Unit]
Description=IPTV Multicast: {name}
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=60
StartLimitBurst=5

[Service]
Type=simple
Restart=always
RestartSec=10
ExecStart=/bin/bash -c '/usr/bin/ffmpeg \
    -hide_banner -loglevel warning \
    -stream_loop -1 -re -i "{video_asset}" \
    -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 \
    -fflags +genpts+discardcorrupt \
    -i "{source_url}" \
    -map 0:v:0 -map 1:a:0 \
    -c:v copy \
    -c:a ac3_fixed -b:a 128k -ar 48000 -ac 2 \
    -af "aresample=async=1000:first_pts=0" \
    -mpegts_service_id {service_id} \
    -muxdelay 0.5 -muxpreload 0.5 \
    -f mpegts "udp://{multicast_addr}:{port}?pkt_size=1316&ttl=5&buffer_size=2097152"'
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
"""


def render_stream_service(ch: dict, stream: dict[str, object], service_id: int,
                          use_eit: bool, eit_file: str) -> str:
    stream_maps = str(stream.get("stream_maps") or "")
    source_url = str(stream.get("source_url") or ch["url"])

    radio_asset = stream.get("radio_video_asset")
    if radio_asset:
        return SERVICE_TEMPLATE_RADIO_LOGO.format(
            name=ch["name"],
            source_url=source_url,
            video_asset=radio_asset,
            multicast_addr=ch["multicast_addr"],
            port=ch["multicast_port"],
            service_id=service_id,
        )

    # Some HLS masters expose audio as a separate rendition. These streams can
    # be remuxed and sent by ffmpeg directly, but TSDuck's stdin-to-IP path can
    # stall on them, so skip EIT injection for this case.
    if use_eit and not stream.get("separate_audio") and Path(eit_file).exists():
        return SERVICE_TEMPLATE_EIT.format(
            name=ch["name"],
            source_url=source_url,
            stream_maps=stream_maps,
            multicast_addr=ch["multicast_addr"],
            port=ch["multicast_port"],
            service_id=service_id,
            eit_file=eit_file,
            muxrate=compute_eit_muxrate(stream),
        )

    return SERVICE_TEMPLATE.format(
        name=ch["name"],
        source_url=source_url,
        stream_maps=stream_maps,
        multicast_addr=ch["multicast_addr"],
        port=ch["multicast_port"],
    )


def is_radio_channel(ch: dict) -> bool:
    url = ch.get("url", "").lower()
    name = ch.get("name", "").lower()
    if "/radio-" in url or "radio-" in url:
        return True
    markers = (" fm", "fm ", "newstalk", "the hits", "the breeze", "coast", "the cheese", "zm ")
    return ch.get("quality") is None and any(marker in f" {name} " for marker in markers)


def build_radio_logo_asset(ch: dict, output_dir: Path) -> Optional[str]:
    logo_url = ch.get("tvg_logo", "").strip()
    if not logo_url.startswith(("http://", "https://")):
        return None
    if not is_radio_channel(ch):
        return None

    assets_dir = output_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    sname = service_name(ch["name"])
    logo_path = assets_dir / f"{sname}-logo"
    loop_path = assets_dir / f"{sname}-radio-loop.ts"

    try:
        req = urllib.request.Request(logo_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            logo_path.write_bytes(resp.read())
    except Exception as e:
        print(f"  {YELLOW}radio logo skipped{RESET} {ch['name']}: {e}")
        return None

    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-loop", "1", "-framerate", "5", "-t", "30",
        "-i", str(logo_path),
        "-vf", "scale=260:120:force_original_aspect_ratio=decrease,"
               "pad=320:180:(ow-iw)/2:(oh-ih)/2:color=black,format=yuv420p",
        "-an",
        "-c:v", "libx264", "-profile:v", "baseline", "-preset", "veryslow",
        "-tune", "stillimage",
        "-b:v", "80k", "-maxrate", "80k", "-bufsize", "160k",
        "-r", "5", "-g", "10",
        "-f", "mpegts", str(loop_path),
    ]

    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True)
    except Exception as e:
        detail = ""
        if isinstance(e, subprocess.CalledProcessError):
            detail = f": {e.stderr.strip()}"
        print(f"  {YELLOW}radio logo skipped{RESET} {ch['name']}{detail}")
        return None

    return f"{RADIO_ASSET_DIR}/{loop_path.name}"

EIT_SERVICE_TMPL = """\
[Unit]
Description=IPTV EIT EPG Refresh
After=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 {script_path} eit -c {config_path} --eit-dir {eit_dir}
StandardOutput=journal
StandardError=journal
"""

EIT_TIMER_TMPL = """\
[Unit]
Description=Hourly IPTV EIT EPG Refresh

[Timer]
OnCalendar=hourly
RandomizedDelaySec=60
Persistent=true

[Install]
WantedBy=timers.target
"""

EIT_DIR_DEFAULT = "/opt/iptv-multicast/eit"


def service_name(channel_name: str) -> str:
    """Convert a channel name to a safe systemd service name."""
    safe = re.sub(r'[^a-zA-Z0-9_.-]', '-', channel_name)
    safe = re.sub(r'-{2,}', '-', safe).strip('-').lower()
    return f"iptv-{safe}"


# ---------------------------------------------------------------------------
# EIT (DVB Event Information Table) generation from XMLTV
# ---------------------------------------------------------------------------

def _parse_xmltv_time(t: str) -> datetime:
    """Parse XMLTV timestamp 'YYYYMMDDHHmmss ±HHMM' to UTC-aware datetime."""
    t = t.strip()
    dt_str, _, tz_str = t.partition(' ')
    if not tz_str:
        tz_str = '+0000'
    dt = datetime.strptime(dt_str[:14], '%Y%m%d%H%M%S')
    sign  = 1 if tz_str[0] == '+' else -1
    tz_h  = int(tz_str[1:3])
    tz_m  = int(tz_str[3:5]) if len(tz_str) >= 5 else 0
    offset = timedelta(hours=tz_h * sign, minutes=tz_m * sign)
    return (dt - offset).replace(tzinfo=timezone.utc)


def _xml_esc(s: Optional[str]) -> str:
    if not s:
        return ''
    return (s.replace('&', '&amp;').replace('<', '&lt;')
             .replace('>', '&gt;').replace('"', '&quot;'))


def _dur_str(start: datetime, stop: datetime) -> str:
    secs = max(0, int((stop - start).total_seconds()))
    return f"{secs // 3600:02d}:{(secs % 3600) // 60:02d}:{secs % 60:02d}"


def generate_eit_xml(channels: list[dict], xmltv_source: str, eit_dir: str) -> int:
    """
    Fetch XMLTV and write per-channel EIT XML files in tsduck format.
    Generates both EIT p/f (now+next) and EIT schedule (next 48 h).
    Returns number of channels with EPG data written.
    """
    print(f"  Fetching XMLTV: {xmltv_source}")
    try:
        raw = fetch_m3u(xmltv_source)
    except Exception as e:
        print(f"  {YELLOW}Could not fetch XMLTV: {e}{RESET}")
        return 0

    try:
        root = ET.fromstring(raw if isinstance(raw, bytes) else raw.encode('utf-8', errors='replace'))
    except ET.ParseError as e:
        print(f"  {YELLOW}XMLTV parse error: {e}{RESET}")
        return 0

    eit_path = Path(eit_dir)
    eit_path.mkdir(parents=True, exist_ok=True)

    now    = datetime.now(timezone.utc)
    cutoff = now + timedelta(hours=48)

    count = 0
    for idx, ch in enumerate(channels):
        service_id = idx + 1

        # Match XMLTV programmes by tvg_id, tvg_name, then channel name
        programmes = []
        for key in filter(None, [ch.get('tvg_id', '').strip(),
                                  ch.get('tvg_name', '').strip(),
                                  ch.get('name', '').strip()]):
            progs = root.findall(f'programme[@channel="{key}"]')
            if progs:
                programmes = progs
                break

        if not programmes:
            continue

        # Parse and filter to next 48 h window
        events = []
        for prog in programmes:
            try:
                start = _parse_xmltv_time(prog.get('start', ''))
                stop_s = prog.get('stop', '')
                stop   = _parse_xmltv_time(stop_s) if stop_s else start + timedelta(hours=1)
                if stop > now and start < cutoff:
                    events.append((start, stop, prog))
            except Exception:
                continue

        if not events:
            continue

        events.sort(key=lambda x: x[0])

        def _ev_xml(ev_id, start, stop, prog, running_status):
            title_el = prog.find('title')
            desc_el  = prog.find('desc')
            # DVB short_event_descriptor payload limit: 255 bytes total.
            # Layout: 3 (lang) + 1 (name_len) + name + 1 (text_len) + text ≤ 255
            # → name_bytes + text_bytes ≤ 250. Encode first, then XML-escape.
            title_raw = (title_el.text if title_el is not None and title_el.text else 'Unknown').strip()
            desc_raw  = (desc_el.text  if desc_el  is not None and desc_el.text  else '').strip()
            title_b   = title_raw.encode('utf-8', errors='replace')[:80]
            title_raw = title_b.decode('utf-8', errors='ignore')
            desc_b    = desc_raw.encode('utf-8', errors='replace')[:max(0, 245 - len(title_b))]
            desc_raw  = desc_b.decode('utf-8', errors='ignore')
            title = _xml_esc(title_raw) or 'Unknown'
            desc  = _xml_esc(desc_raw)
            return [
                f'    <event event_id="{ev_id}" start_time="{start.strftime("%Y-%m-%d %H:%M:%S")}"',
                f'           duration="{_dur_str(start, stop)}" running_status="{running_status}" CA_mode="false">',
                f'      <short_event_descriptor language_code="eng">',
                f'        <event_name>{title}</event_name>',
                f'        <text>{desc}</text>',
                f'      </short_event_descriptor>',
                f'    </event>',
            ]

        lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<tsduck>']

        # EIT present/following (table_id 0x4E) — now + next programme.
        # running_status values per tsduck schema: undefined|not-running|starting|pausing|running|off-air
        lines += [
            f'  <EIT type="pf" version="0" current="true" actual="true"',
            f'       service_id="{service_id}" transport_stream_id="1" original_network_id="1">',
        ]
        for ev_id, (start, stop, prog) in enumerate(events[:2], 1):
            status = 'running' if ev_id == 1 else 'not-running'
            lines.extend(_ev_xml(ev_id, start, stop, prog, status))
        lines.append('  </EIT>')

        # EIT schedule actual — each 3-hour DVB subtable slot (type 0..15 → table_id 0x50..0x5F).
        # Group events by their 3-hour slot offset from the current day boundary.
        slot_events: dict[int, list] = {}
        day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
        for start, stop, prog in events:
            slot = int((start - day0).total_seconds() // (3 * 3600))
            slot = max(0, min(slot, 15))
            slot_events.setdefault(slot, []).append((start, stop, prog))

        for slot, slot_evs in sorted(slot_events.items()):
            lines += [
                f'  <EIT type="{slot}" version="0" current="true" actual="true"',
                f'       service_id="{service_id}" transport_stream_id="1" original_network_id="1">',
            ]
            for ev_id, (start, stop, prog) in enumerate(slot_evs, 1):
                lines.extend(_ev_xml(ev_id, start, stop, prog, 'undefined'))
            lines.append('  </EIT>')

        lines.append('</tsduck>')

        xml_out = eit_path / f"eit_{service_id}.xml"
        xml_out.write_text('\n'.join(lines), encoding='utf-8')
        count += 1
        print(f"  {GREEN}✓{RESET}  {ch['name'][:50]} ({len(events)} events)")

    return count


def run_eit(config_path: str, eit_dir: str = EIT_DIR_DEFAULT):
    """Regenerate EIT XML files from XMLTV for all channels."""
    cfg_path = Path(config_path)
    if not cfg_path.exists():
        sys.exit(f"Config not found: {config_path}. Run 'select' first.")

    with open(cfg_path) as f:
        config = json.load(f)

    xmltv_url = config.get('xmltv_url', '').strip()
    if not xmltv_url:
        sys.exit("No xmltv_url in config. Re-run 'select' and enter an XMLTV URL.")

    print(f"\n{BOLD}Generating EIT from XMLTV{RESET}")
    n = generate_eit_xml(config['channels'], xmltv_url, eit_dir)
    if n:
        print(f"\n{GREEN}EIT XML written for {n}/{len(config['channels'])} channel(s) to {eit_dir}{RESET}")
        if not shutil.which('tsp'):
            print(f"\n{YELLOW}Note: tsp (tsduck) not found. Install it to enable EIT injection:{RESET}")
            print("  apt install tsduck")
    else:
        print(f"\n{YELLOW}No EPG data found — check your XMLTV URL and tvg-id values.{RESET}")
    print()


def write_eit_timer(config_path: str, output_dir: str):
    """Write systemd .service and .timer for hourly EIT regeneration."""
    out     = Path(output_dir)
    svc_dir = out / "systemd"
    svc_dir.mkdir(parents=True, exist_ok=True)

    script_path = "/opt/iptv-multicast/iptv_multicast.py"
    config_abs  = str(Path(config_path).resolve())

    (svc_dir / "iptv-eit.service").write_text(
        EIT_SERVICE_TMPL.format(
            script_path=script_path,
            config_path=config_abs,
            eit_dir=EIT_DIR_DEFAULT,
        )
    )
    (svc_dir / "iptv-eit.timer").write_text(EIT_TIMER_TMPL)
    print(f"  iptv-eit.service + iptv-eit.timer written to {svc_dir}/")


def run_generate(config_path: str, output_dir: str, xmltv_override: Optional[str] = None,
                 quality: Optional[int] = None):
    cfg_path = Path(config_path)
    if not cfg_path.exists():
        sys.exit(f"Config not found: {config_path}. Run 'select' first.")

    with open(cfg_path) as f:
        config = json.load(f)

    channels = config["channels"]
    out = Path(output_dir)
    services_dir = out / "systemd"
    services_dir.mkdir(parents=True, exist_ok=True)

    xmltv_url = (xmltv_override or config.get("xmltv_url", "")).strip()

    service_names = []
    extm3u_header = '#EXTM3U'
    if xmltv_url:
        extm3u_header += f' x-tvg-url="{xmltv_url}"'
    client_m3u_lines = [extm3u_header]

    # Resolve HLS quality variants in parallel
    # Per-channel quality takes priority; global --quality is the fallback for channels set to auto
    resolved_streams: dict[str, dict[str, object]] = {
        ch["url"]: {"source_url": ch["url"], "stream_maps": "", "separate_audio": False}
        for ch in channels
    }
    needs_resolve = [ch for ch in channels if (ch.get("quality") or quality)]
    if needs_resolve:
        print(f"Resolving HLS quality variants in parallel...")
        def _resolve(ch):
            target = ch.get("quality") or quality   # per-channel overrides global
            r = resolve_hls_stream(ch["url"], target_height=target)
            return ch["url"], r, target

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            for orig, stream, target in pool.map(_resolve, needs_resolve):
                resolved_streams[orig] = stream
                if stream.get("source_url") != orig or stream.get("stream_maps"):
                    name = next(c["name"] for c in channels if c["url"] == orig)
                    audio = " + audio" if stream.get("separate_audio") else ""
                    print(f"  {GREEN}✓{RESET} {name[:45]} → {target}p{audio}")
        print()

    radio_assets = 0
    if shutil.which("ffmpeg"):
        for ch in channels:
            asset = build_radio_logo_asset(ch, out)
            if asset:
                resolved_streams[ch["url"]]["radio_video_asset"] = asset
                radio_assets += 1
        if radio_assets:
            print(f"Generated {radio_assets} radio logo loop asset(s).\n")
    else:
        print(f"{YELLOW}ffmpeg not found — radio logo loops disabled.{RESET}\n")

    # EIT injection — generate EIT XML if XMLTV is configured and tsduck is available
    has_tsp = bool(shutil.which('tsp'))
    use_eit = bool(xmltv_url) and has_tsp
    eit_dir = EIT_DIR_DEFAULT

    if xmltv_url and not has_tsp:
        print(f"{YELLOW}tsp (tsduck) not found — EIT injection disabled.{RESET}")
        print(f"  Install with: apt install tsduck  then re-run generate.\n")

    if use_eit:
        print(f"Generating EIT XML for DVB EPG injection...")
        n_eit = generate_eit_xml(channels, xmltv_url, eit_dir)
        if n_eit == 0:
            print(f"{YELLOW}No EIT data generated — falling back to standard template.{RESET}\n")
            use_eit = False
        else:
            print()

    for idx, ch in enumerate(channels):
        service_id = idx + 1
        sname = service_name(ch["name"])
        service_names.append(sname)

        stream = resolved_streams[ch["url"]]
        eit_file   = str(Path(eit_dir) / f"eit_{service_id}.xml")

        service_content = render_stream_service(ch, stream, service_id, use_eit, eit_file)

        svc_file = services_dir / f"{sname}.service"
        svc_file.write_text(service_content)

        # Client M3U entry
        client_url = f"udp://@{ch['multicast_addr']}:{ch['multicast_port']}"
        extinf = f'#EXTINF:-1 tvg-id="{ch["tvg_id"]}" tvg-name="{ch["tvg_name"]}" tvg-logo="{ch["tvg_logo"]}" group-title="{ch["group"]}",{ch["name"]}'
        client_m3u_lines.append(extinf)
        client_m3u_lines.append(client_url)

    # Write client M3U
    client_m3u = out / "client.m3u"
    client_m3u.write_text("\n".join(client_m3u_lines) + "\n")

    # Write SAP announcer service
    script_path = "/opt/iptv-multicast/iptv_multicast.py"
    config_abs  = str(Path(config_path).resolve())
    sap_svc_content = SAP_SERVICE.format(
        script_path=script_path,
        config_path=config_abs,
    )
    sap_svc_file = services_dir / "iptv-sap-announce.service"
    sap_svc_file.write_text(sap_svc_content)

    # Write refresh timer
    write_refresh_timer(config_path, str(out))

    # Write EIT hourly timer (if EIT injection is active)
    if use_eit:
        write_eit_timer(config_path, str(out))

    # Write deploy script
    _write_deploy_script(out, services_dir, service_names, with_eit=use_eit)

    eit_note = " + EIT injection" if use_eit else ""
    print(f"\n{GREEN}Generated{eit_note}:{RESET}")
    print(f"  {services_dir}/               — {len(service_names)} stream + 1 SAP systemd service files")
    print(f"  {client_m3u}     — client M3U (point your IPTV app here)")
    print(f"  {out}/deploy.sh             — deployment script\n")
    print(f"To deploy, run:  {BOLD}sudo bash {out}/deploy.sh{RESET}\n")


def _write_deploy_script(out: Path, services_dir: Path, service_names: list[str],
                         with_eit: bool = False):
    all_services = service_names + ["iptv-sap-announce"]
    timer_units  = ["iptv-refresh"]
    if with_eit:
        timer_units.append("iptv-eit")
    lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        "",
        "# Deploy IPTV multicast systemd services (streams + SAP announcer + refresh timer)",
        "# Run as root: sudo bash deploy.sh",
        "",
        "if [[ $EUID -ne 0 ]]; then",
        "  echo 'Please run as root (sudo bash deploy.sh)'",
        "  exit 1",
        "fi",
        "",
        "SERVICES_DIR=\"$(dirname \"$0\")/systemd\"",
        "ASSETS_DIR=\"$(dirname \"$0\")/assets\"",
        "",
        "if [[ -d \"$ASSETS_DIR\" ]]; then",
        "  echo '==> Copying radio logo loop assets to /opt/iptv-multicast/assets/'",
        "  mkdir -p /opt/iptv-multicast/assets",
        "  cp \"$ASSETS_DIR\"/* /opt/iptv-multicast/assets/ 2>/dev/null || true",
        "fi",
        "",
        "echo '==> Copying service files to /etc/systemd/system/'",
    ]
    for sname in all_services:
        lines.append(f'cp "$SERVICES_DIR/{sname}.service" /etc/systemd/system/')
    for tname in timer_units:
        lines.append(f'cp "$SERVICES_DIR/{tname}.service" /etc/systemd/system/')
        lines.append(f'cp "$SERVICES_DIR/{tname}.timer"   /etc/systemd/system/')

    lines += [
        "",
        "echo '==> Reloading systemd daemon'",
        "systemctl daemon-reload",
        "",
        "echo '==> Enabling and restarting services'",
    ]
    for sname in all_services:
        lines += [
            f"systemctl enable {sname}.service",
            f"systemctl restart {sname}.service",
        ]

    lines += [
        "",
        "echo '==> Enabling refresh timer (runs daily)'",
    ]
    for tname in timer_units:
        lines += [
            f"systemctl enable {tname}.timer",
            f"systemctl start  {tname}.timer",
        ]

    lines += [
        "",
        "echo ''",
        "echo '==> Status'",
    ]
    for sname in all_services:
        lines.append(f"systemctl is-active --quiet {sname}.service "
                     f"&& echo '  ✓ {sname}' || echo '  ✗ {sname} (failed)'")
    for tname in timer_units:
        lines.append(f"systemctl is-active --quiet {tname}.timer "
                     f"&& echo '  ✓ {tname}.timer' || echo '  ✗ {tname}.timer (failed)'")

    lines += [
        "",
        "echo ''",
        "echo 'Done! Streams are live, SAP is broadcasting, and URLs refresh daily.'",
        "echo 'VLC: View > Playlist > Local Network > SAP sessions'",
    ]

    deploy = out / "deploy.sh"
    deploy.write_text("\n".join(lines) + "\n")
    deploy.chmod(0o755)


# ---------------------------------------------------------------------------
# Status checker
# ---------------------------------------------------------------------------

def run_status(config_path: str):
    cfg_path = Path(config_path)
    if not cfg_path.exists():
        sys.exit(f"Config not found: {config_path}")

    with open(cfg_path) as f:
        channels = json.load(f)["channels"]

    print(f"\n{BOLD}{'Service':<45} {'Status':<12} {'Multicast'}{RESET}")
    print("-" * 80)

    for ch in channels:
        sname = service_name(ch["name"])
        try:
            result = subprocess.run(
                ["systemctl", "is-active", f"{sname}.service"],
                capture_output=True, text=True
            )
            status_str = result.stdout.strip()
        except FileNotFoundError:
            status_str = "systemctl not available"

        if status_str == "active":
            color = GREEN
        elif status_str == "inactive":
            color = DIM
        else:
            color = YELLOW

        addr = f"{ch['multicast_addr']}:{ch['multicast_port']}"
        print(f"  {sname[:43]:<43} {color}{status_str:<12}{RESET} {addr}")

    print()


# ---------------------------------------------------------------------------
# Multicast connectivity test
# ---------------------------------------------------------------------------

TEST_ADDR    = "239.254.254.254"
TEST_PORT    = 5007
TEST_MAGIC   = b"IPTV-MCAST-TEST"


def run_test(config_path: str, duration: int = 10, iface: str = ""):
    """
    Send test multicast packets from this host and show a receiver one-liner.
    Also prints local IGMP memberships and per-channel join status.
    """
    print(f"\n{BOLD}Multicast connectivity test{RESET}")
    print("=" * 60)

    # ── 1. Local IGMP memberships ─────────────────────────────────
    print(f"\n{BOLD}1. Active IGMP group memberships on this host:{RESET}")
    try:
        out = subprocess.run(["ip", "maddr", "show"], capture_output=True, text=True)
        lines = [l for l in out.stdout.splitlines()
                 if "239." in l or "224." in l or l.startswith(("2", "3", "4", "5", "6", "7", "8", "9")) and not l.startswith(" ")]
        if lines:
            for l in lines:
                print(f"  {l}")
        else:
            print(f"  {DIM}(none — streams may not have been subscribed to yet){RESET}")
    except FileNotFoundError:
        print(f"  {YELLOW}ip command not available{RESET}")

    # ── 2. Test packet sender ──────────────────────────────────────
    print(f"\n{BOLD}2. Sending test packets to {TEST_ADDR}:{TEST_PORT} for {duration}s...{RESET}")

    sock_tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock_tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 5)
    if iface:
        sock_tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                           socket.inet_aton(iface))

    origin = _local_ip()
    sent = 0
    t_end = time.time() + duration
    seq = 0
    try:
        while time.time() < t_end:
            payload = TEST_MAGIC + f" seq={seq} from={origin}".encode()
            sock_tx.sendto(payload, (TEST_ADDR, TEST_PORT))
            sent += 1
            seq  += 1
            time.sleep(0.5)
    finally:
        sock_tx.close()

    print(f"  Sent {sent} packets.")

    # ── 3. Receiver instructions ───────────────────────────────────
    print(f"\n{BOLD}3. To receive test packets on another host, run:{RESET}")
    print(f"""
  {CYAN}# Python (any OS with Python 3):{RESET}
  python3 -c "
import socket, struct
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(('', {TEST_PORT}))
mreq = struct.pack('4sL', socket.inet_aton('{TEST_ADDR}'), socket.INADDR_ANY)
s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
s.settimeout(15)
print('Listening for {duration}s ...')
count = 0
try:
  while True:
    d, a = s.recvfrom(256)
    print(f'  RX from {{a[0]}}: {{d.decode()}}')
    count += 1
except socket.timeout:
  pass
print(f'Received {{count}} packet(s). {{"OK - multicast is working!" if count else "FAIL - no packets received."}}')
"

  {CYAN}# Or with socat:{RESET}
  socat UDP4-RECVFROM:{TEST_PORT},ip-add-membership={TEST_ADDR}:0.0.0.0,fork -
""")

    # ── 4. Live stream check ───────────────────────────────────────
    cfg_path = Path(config_path)
    if cfg_path.exists():
        with open(cfg_path) as f:
            channels = json.load(f)["channels"]
        print(f"{BOLD}4. Spot-check a live stream (run on a client):{RESET}")
        if channels:
            ch = channels[0]
            print(f"""
  {CYAN}# Check that packets are arriving for: {ch['name']}{RESET}
  python3 -c "
import socket, struct, time
addr, port = '{ch['multicast_addr']}', {ch['multicast_port']}
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(('', port))
mreq = struct.pack('4sL', socket.inet_aton(addr), socket.INADDR_ANY)
s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
s.settimeout(5)
total = 0
t = time.time()
try:
  while time.time() - t < 5:
    data, _ = s.recvfrom(65536)
    total += len(data)
except socket.timeout: pass
rate = total * 8 / 5 / 1_000_000
print(f'Received {{total}} bytes in 5s = {{rate:.2f}} Mbit/s')
print('OK - stream is flowing!' if total else 'FAIL - no data received.')
"
""")

    # ── 5. Common fixes ────────────────────────────────────────────
    print(f"{BOLD}5. Common fixes if multicast isn't reaching wireless clients:{RESET}")
    print(f"""
  {YELLOW}Managed switch:{RESET}
    • Enable IGMP Snooping
    • Enable an IGMP Querier (or set the server/router as querier)
    • Check IGMP Snooping fast-leave settings

  {YELLOW}UniFi APs:{RESET}
    • Network → Advanced → IGMP Snooping → enable
    • Enable "Multicast Enhancement" (converts multicast → unicast per client)
    • Disable "Block LAN to WLAN Multicast and Broadcast Data" if set

  {YELLOW}OpenWRT / consumer router APs:{RESET}
    • Install and enable igmpproxy or smcrouted
    • Disable "Multicast Filtering" if present
    • Set multicast_to_unicast=1 in hostapd config

  {YELLOW}If wireless clients still fail:{RESET}
    • Consider udpxy: converts multicast → HTTP for clients that can't do multicast
      (apt install udpxy)  then clients use: http://<server>:4022/udp/{ch['multicast_addr']}:{ch['multicast_port']}
""")


# ---------------------------------------------------------------------------
# M3U refresh — detect URL changes and hot-reload affected services
# ---------------------------------------------------------------------------

def _normalise_name(name: str) -> str:
    """Lowercase, strip punctuation/spaces for fuzzy name matching."""
    return re.sub(r'[^a-z0-9]', '', name.lower())


def _match_channel(old: dict, new_channels: list[dict]) -> Optional[dict]:
    """
    Find the best match for an existing channel in a freshly-parsed M3U.
    Priority: exact tvg-id → exact name → normalised name.
    """
    old_id   = old.get("tvg_id", "").strip()
    old_name = old.get("name", "").strip()
    old_norm = _normalise_name(old_name)

    # 1. tvg-id match (most reliable)
    if old_id:
        for ch in new_channels:
            if ch.get("tvg_id", "").strip() == old_id:
                return ch

    # 2. Exact name match
    for ch in new_channels:
        if ch.get("name", "").strip() == old_name:
            return ch

    # 3. Normalised name match
    for ch in new_channels:
        if _normalise_name(ch.get("name", "")) == old_norm:
            return ch

    return None


REFRESH_SERVICE = """\
[Unit]
Description=IPTV Multicast URL Refresh
After=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 {script_path} refresh -c {config_path}
StandardOutput=journal
StandardError=journal
"""

REFRESH_TIMER = """\
[Unit]
Description=Daily IPTV Multicast URL Refresh

[Timer]
OnCalendar=daily
RandomizedDelaySec=300
Persistent=true

[Install]
WantedBy=timers.target
"""


def run_refresh(config_path: str, services_dir: str = "/etc/systemd/system",
                dry_run: bool = False):
    cfg_path = Path(config_path)
    if not cfg_path.exists():
        sys.exit(f"Config not found: {config_path}. Run 'select' first.")

    with open(cfg_path) as f:
        config = json.load(f)

    m3u_source = config.get("m3u_source", "")
    if not m3u_source:
        sys.exit("No m3u_source in config. Re-run 'select' with -m to set it.")

    print(f"\n{BOLD}Refreshing M3U:{RESET} {m3u_source}")
    try:
        new_channels = parse_m3u(m3u_source)
    except Exception as e:
        sys.exit(f"Failed to fetch M3U: {e}")
    print(f"Fetched {len(new_channels)} channels from source.\n")

    changed   = []
    unmatched = []

    for old_ch in config["channels"]:
        match = _match_channel(old_ch, new_channels)
        if match is None:
            unmatched.append(old_ch)
            print(f"  {YELLOW}NOT FOUND{RESET}  {old_ch['name']}")
            continue

        if match["url"] != old_ch["url"]:
            changed.append((old_ch, match))
            print(f"  {GREEN}URL CHANGED{RESET}  {old_ch['name']}")
            print(f"    old: {DIM}{old_ch['url']}{RESET}")
            print(f"    new: {old_ch['url'] if dry_run else match['url']}")
        else:
            print(f"  {DIM}ok{RESET}           {old_ch['name']}")

    if not changed:
        print(f"\n{GREEN}All URLs are current — nothing to update.{RESET}\n")
        return

    if dry_run:
        print(f"\n{YELLOW}Dry run — no changes written.{RESET}\n")
        return

    print(f"\n{BOLD}Applying {len(changed)} change(s)...{RESET}")

    svc_dir = Path(services_dir)
    restarted = []

    has_tsp = bool(shutil.which('tsp'))
    use_eit = bool(config.get("xmltv_url", "").strip()) and has_tsp
    channel_ids = {id(ch): idx + 1 for idx, ch in enumerate(config["channels"])}

    for old_ch, new_ch in changed:
        # Update URL in config
        old_ch["url"] = new_ch["url"]

        # Rewrite the service file
        sname    = service_name(old_ch["name"])
        svc_file = svc_dir / f"{sname}.service"
        if svc_file.exists():
            target = old_ch.get("quality")
            stream = resolve_hls_stream(new_ch["url"], target_height=target)
            service_id = channel_ids.get(id(old_ch), 1)
            eit_file = str(Path(EIT_DIR_DEFAULT) / f"eit_{service_id}.xml")
            radio_asset = Path(RADIO_ASSET_DIR) / f"{sname}-radio-loop.ts"
            if is_radio_channel(old_ch) and radio_asset.exists():
                stream["radio_video_asset"] = str(radio_asset)
            new_content = render_stream_service(old_ch, stream, service_id, use_eit, eit_file)
            svc_file.write_text(new_content)
            print(f"  Wrote {svc_file}")
            restarted.append(sname)
        else:
            print(f"  {YELLOW}Service file not found:{RESET} {svc_file} (skipping restart)")

    # Save updated config
    with open(cfg_path, "w") as f:
        json.dump(config, f, indent=2)
    print(f"  Config updated: {cfg_path}")

    # Reload systemd and restart affected services
    if restarted:
        print(f"\n{BOLD}Reloading systemd and restarting {len(restarted)} service(s)...{RESET}")
        subprocess.run(["systemctl", "daemon-reload"], check=False)
        for sname in restarted:
            result = subprocess.run(
                ["systemctl", "restart", f"{sname}.service"],
                capture_output=True, text=True
            )
            status = f"{GREEN}restarted{RESET}" if result.returncode == 0 else f"{YELLOW}restart failed{RESET}"
            print(f"  {sname}: {status}")

    if unmatched:
        print(f"\n{YELLOW}Warning: {len(unmatched)} channel(s) not found in new M3U:{RESET}")
        for ch in unmatched:
            print(f"  {ch['name']} (tvg-id={ch.get('tvg_id', 'none')})")
        print("  These channels are unchanged. Re-run 'select' if they've been renamed.")

    print(f"\n{GREEN}Refresh complete.{RESET}\n")


def write_refresh_timer(config_path: str, output_dir: str):
    """Write systemd .service and .timer files for scheduled refresh."""
    out = Path(output_dir)
    svc_dir = out / "systemd"
    svc_dir.mkdir(parents=True, exist_ok=True)

    script_path = "/opt/iptv-multicast/iptv_multicast.py"
    config_abs  = str(Path(config_path).resolve())

    (svc_dir / "iptv-refresh.service").write_text(
        REFRESH_SERVICE.format(script_path=script_path, config_path=config_abs)
    )
    (svc_dir / "iptv-refresh.timer").write_text(REFRESH_TIMER)
    print(f"  iptv-refresh.service + iptv-refresh.timer written to {svc_dir}/")


# ---------------------------------------------------------------------------
# SAP (Session Announcement Protocol, RFC 2974) announcer
# ---------------------------------------------------------------------------

SAP_ADDR    = "224.2.127.254"
SAP_PORT    = 9875
SAP_TTL     = 255
SAP_INTERVAL = 30   # seconds between re-announcements

# Client discovery beacon (custom multicast group)
BEACON_ADDR     = "239.255.43.21"
BEACON_PORT     = 4321
BEACON_TTL      = 4
BEACON_INTERVAL = 30   # seconds between beacon transmissions

# HTTP file server
SERVE_PORT = 8765


def _local_ip() -> str:
    """Best-guess local IP by probing a UDP route (no packet sent)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _build_sdp(ch: dict, origin_ip: str, session_id: int) -> str:
    """Build an SDP description for a single MPEG-TS over UDP multicast stream."""
    name = ch["name"].replace("\r", "").replace("\n", " ")
    addr = ch["multicast_addr"]
    port = ch["multicast_port"]
    return "\r\n".join([
        "v=0",
        f"o=- {session_id} {session_id} IN IP4 {origin_ip}",
        f"s={name}",
        f"i=IPTV Multicast",
        f"c=IN IP4 {addr}/5",
        "t=0 0",
        "a=recvonly",
        f"m=video {port} udp 33",
        "",   # trailing CRLF required by SDP
    ])


def _build_sap_packet(msg_id: int, origin_ip: str, sdp: str, deletion: bool = False) -> bytes:
    """Build a SAP v1 packet (RFC 2974 §4)."""
    # Byte 0: V=1 (bits 7-5=001), A=0, R=0, T=deletion, E=0, C=0
    flags = 0x20
    if deletion:
        flags |= 0x04
    origin = socket.inet_aton(origin_ip)
    header = struct.pack("!BBH", flags, 0, msg_id & 0xFFFF) + origin
    return header + b"application/sdp\x00" + sdp.encode("utf-8")


def _msg_id_for(url: str) -> int:
    """Stable 16-bit message ID derived from the stream URL."""
    h = 0
    for c in url.encode():
        h = (h * 31 + c) & 0xFFFF
    return h or 1


def run_announce(config_path: str, interval: int = SAP_INTERVAL):
    cfg_path = Path(config_path)
    if not cfg_path.exists():
        sys.exit(f"Config not found: {config_path}. Run 'select' first.")

    with open(cfg_path) as f:
        channels = json.load(f)["channels"]

    origin_ip = _local_ip()
    print(f"SAP announcer  origin={origin_ip}  dest={SAP_ADDR}:{SAP_PORT}  interval={interval}s")
    print(f"Announcing {len(channels)} channel(s). Press Ctrl-C to stop.\n")

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, SAP_TTL)

    # Pre-build announce and deletion packets
    entries = []
    for ch in channels:
        sid    = abs(hash(ch["url"])) & 0xFFFFFFFF
        mid    = _msg_id_for(ch["url"])
        sdp    = _build_sdp(ch, origin_ip, sid)
        ann    = _build_sap_packet(mid, origin_ip, sdp, deletion=False)
        dele   = _build_sap_packet(mid, origin_ip, sdp, deletion=True)
        entries.append((ch["name"], ann, dele))
        print(f"  {ch['multicast_addr']}:{ch['multicast_port']}  {ch['name']}")

    print()

    running = True
    def _stop(sig, frame):
        nonlocal running
        running = False
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT,  _stop)

    try:
        while running:
            for name, ann, _ in entries:
                try:
                    sock.sendto(ann, (SAP_ADDR, SAP_PORT))
                except OSError as e:
                    print(f"  warn: {name}: {e}", file=sys.stderr)
            # Sleep in 0.1 s ticks so SIGTERM is handled quickly
            for _ in range(interval * 10):
                if not running:
                    break
                time.sleep(0.1)
    finally:
        print("\nSending SAP deletion packets...")
        for name, _, dele in entries:
            try:
                sock.sendto(dele, (SAP_ADDR, SAP_PORT))
            except OSError:
                pass
        sock.close()
        print("SAP announcer stopped.")


SAP_SERVICE = """\
[Unit]
Description=IPTV SAP Announcer
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
Restart=always
RestartSec=10
ExecStart=/usr/bin/python3 {script_path} announce -c {config_path}
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
"""


# ---------------------------------------------------------------------------
# Client discovery beacon
# ---------------------------------------------------------------------------

def run_beacon(config_path: str, output_dir: str, port: int = SERVE_PORT,
               interval: int = BEACON_INTERVAL):
    """Multicast a JSON discovery beacon so clients can find the server."""
    import platform
    cfg_path = Path(config_path)
    if not cfg_path.exists():
        sys.exit(f"Config not found: {config_path}. Run 'generate' first.")

    origin_ip = _local_ip()
    base_url   = f"http://{origin_ip}:{port}"
    server_name = platform.node() or "iptv-server"

    payload = json.dumps({
        "type":        "iptv-multicast",
        "version":     1,
        "server_name": server_name,
        "base_url":    base_url,
        "m3u_url":     f"{base_url}/client.m3u",
        "config_url":  f"{base_url}/clients/{{mac}}.json",
        "xmltv_url":   f"{base_url}/epg.xml",
    }).encode()

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, BEACON_TTL)

    print(f"Beacon  {origin_ip} → {BEACON_ADDR}:{BEACON_PORT}  every {interval}s")
    print(f"  base_url : {base_url}")
    print(f"  m3u_url  : {base_url}/client.m3u")
    print(f"  configs  : {base_url}/clients/<mac>.json")
    print("Press Ctrl-C to stop.\n")

    running = True
    def _stop(sig, frame):
        nonlocal running
        running = False
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT,  _stop)

    try:
        while running:
            try:
                sock.sendto(payload, (BEACON_ADDR, BEACON_PORT))
            except OSError as e:
                print(f"  warn: {e}", file=sys.stderr)
            for _ in range(interval * 10):
                if not running:
                    break
                time.sleep(0.1)
    finally:
        sock.close()
        print("Beacon stopped.")


BEACON_SERVICE = """\
[Unit]
Description=IPTV Client Discovery Beacon
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
Restart=always
RestartSec=10
ExecStart=/usr/bin/python3 {script_path} beacon -c {config_path} -o {output_dir}
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
"""


# ---------------------------------------------------------------------------
# HTTP file server (serves output_dir to clients)
# ---------------------------------------------------------------------------

def run_serve(output_dir: str, port: int = SERVE_PORT):
    """Serve the output directory over HTTP for client consumption."""
    import http.server
    out = Path(output_dir).resolve()
    if not out.exists():
        sys.exit(f"Output directory not found: {output_dir}. Run 'generate' first.")

    class _Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(out), **kw)
        def log_message(self, fmt, *args):
            print(f"  {self.address_string()} {fmt % args}")

    origin_ip = _local_ip()
    print(f"Serving {out}")
    print(f"  http://{origin_ip}:{port}/client.m3u")
    print(f"  http://{origin_ip}:{port}/clients/<mac>.json")
    print("Press Ctrl-C to stop.\n")

    with http.server.ThreadingHTTPServer(("", port), _Handler) as httpd:
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nServer stopped.")


SERVE_SERVICE = """\
[Unit]
Description=IPTV HTTP File Server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
Restart=always
RestartSec=10
ExecStart=/usr/bin/python3 {script_path} serve -o {output_dir} --port {port}
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
"""


# ---------------------------------------------------------------------------
# Per-client config management (keyed by MAC address)
# ---------------------------------------------------------------------------

def _client_config_dir(output_dir: str) -> Path:
    d = Path(output_dir) / "clients"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _normalise_mac(mac: str) -> str:
    """Normalise MAC to lower-case colon-separated form."""
    digits = re.sub(r"[^0-9a-fA-F]", "", mac)
    if len(digits) != 12:
        sys.exit(f"Invalid MAC address: {mac!r}")
    return ":".join(digits[i:i+2].lower() for i in range(0, 12, 2))


def run_client_config(subcommand: str, output_dir: str, mac: str = "",
                      name: str = "", start_channel: str = "",
                      volume: int = -1, push: bool = False):
    client_dir = _client_config_dir(output_dir)

    if subcommand == "list":
        files = sorted(client_dir.glob("*.json"))
        if not files:
            print("No client configs found.")
            return
        print(f"\n{'MAC':<20} {'Name':<25} {'Start channel':<30} {'Vol'}")
        print("-" * 80)
        for f in files:
            try:
                c = json.loads(f.read_text())
                vol = str(c.get("volume", "-"))
                print(f"  {c.get('mac','?'):<18} {c.get('name','-'):<25} "
                      f"{c.get('start_channel','-'):<30} {vol}")
            except Exception:
                print(f"  {f.name}  (unreadable)")
        print()
        return

    if not mac:
        sys.exit("--mac is required for get/set/push")
    mac = _normalise_mac(mac)
    cfg_file = client_dir / f"{mac.replace(':','')}.json"

    if subcommand == "get":
        if not cfg_file.exists():
            print(f"No config for {mac}")
            return
        print(json.dumps(json.loads(cfg_file.read_text()), indent=2))
        return

    if subcommand == "set":
        cfg = {}
        if cfg_file.exists():
            cfg = json.loads(cfg_file.read_text())
        cfg["mac"] = mac
        if name:
            cfg["name"] = name
        if start_channel:
            cfg["start_channel"] = start_channel
        if volume >= 0:
            cfg["volume"] = volume
        cfg["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        cfg_file.write_text(json.dumps(cfg, indent=2))
        print(f"{GREEN}Saved{RESET} {cfg_file}")

        if push:
            _push_client_reload(cfg, output_dir)
        return

    if subcommand == "push":
        if not cfg_file.exists():
            sys.exit(f"No config for {mac} — run 'set' first")
        cfg = json.loads(cfg_file.read_text())
        _push_client_reload(cfg, output_dir)
        return

    sys.exit(f"Unknown client-config subcommand: {subcommand!r}")


def _push_client_reload(cfg: dict, output_dir: str):
    """Send a UDP 'reload' poke to a specific client if its IP is known."""
    client_ip = cfg.get("last_ip")
    mac = cfg.get("mac", "?")
    if not client_ip:
        print(f"  {YELLOW}No IP recorded for {mac} — client will pick up changes at next poll.{RESET}")
        return
    poke = json.dumps({"type": "iptv-reload"}).encode()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.sendto(poke, (client_ip, BEACON_PORT + 1))
        print(f"  {GREEN}Sent reload poke to {mac} ({client_ip}){RESET}")
    except OSError as e:
        print(f"  {YELLOW}Could not poke {mac} ({client_ip}): {e}{RESET}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="IPTV → UDP Multicast manager",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # select
    sel = sub.add_parser("select", help="Interactively pick channels from an M3U")
    sel.add_argument("-m", "--m3u", default=None,
                     help="Path or URL to M3U playlist (optional if already saved in config)")
    sel.add_argument("-c", "--config", default="multicast_config.json",
                     help="Config file to write (default: multicast_config.json)")

    # generate
    gen = sub.add_parser("generate", help="Generate systemd services and client M3U")
    gen.add_argument("-c", "--config", default="multicast_config.json")
    gen.add_argument("-o", "--output", default="./multicast_output",
                     help="Output directory (default: ./multicast_output)")
    gen.add_argument("--xmltv", default=None,
                     help="Override XMLTV EPG URL written into client.m3u header")
    gen.add_argument("--quality", type=int, default=None, metavar="HEIGHT",
                     help="Target video height for HLS variant selection, e.g. 720, 540, 480. "
                          "Omit to let ffmpeg pick (usually highest).")

    # status
    sta = sub.add_parser("status", help="Show status of running multicast services")
    sta.add_argument("-c", "--config", default="multicast_config.json")

    # announce
    ann = sub.add_parser("announce", help="Broadcast SAP/SDP announcements so clients auto-discover streams")
    ann.add_argument("-c", "--config", default="multicast_config.json")
    ann.add_argument("--interval", type=int, default=SAP_INTERVAL,
                     help=f"Seconds between re-announcements (default: {SAP_INTERVAL})")

    # test
    tst = sub.add_parser("test", help="Send test multicast packets and print receiver one-liners to diagnose IGMP/switch issues")
    tst.add_argument("-c", "--config", default="multicast_config.json")
    tst.add_argument("--duration", type=int, default=10,
                     help="Seconds to send test packets (default: 10)")
    tst.add_argument("--iface", default="",
                     help="Source interface IP address (optional)")

    # refresh
    ref = sub.add_parser("refresh", help="Re-fetch M3U, detect URL changes, update services")
    ref.add_argument("-c", "--config", default="multicast_config.json")
    ref.add_argument("--services-dir", default="/etc/systemd/system",
                     help="Directory containing deployed .service files (default: /etc/systemd/system)")
    ref.add_argument("--dry-run", action="store_true",
                     help="Show what would change without applying anything")

    # eit
    eit_p = sub.add_parser("eit", help="Regenerate EIT XML files from XMLTV for DVB EPG injection")
    eit_p.add_argument("-c", "--config", default="multicast_config.json")
    eit_p.add_argument("--eit-dir", default=EIT_DIR_DEFAULT,
                       help=f"Directory to write EIT XML files (default: {EIT_DIR_DEFAULT})")

    # beacon
    bea = sub.add_parser("beacon", help="Multicast discovery beacon so thin clients auto-find the server")
    bea.add_argument("-c", "--config", default="multicast_config.json")
    bea.add_argument("-o", "--output", default="./multicast_output",
                     help="Output directory (must match 'generate' output dir)")
    bea.add_argument("--port", type=int, default=SERVE_PORT,
                     help=f"HTTP serve port advertised in beacon (default: {SERVE_PORT})")
    bea.add_argument("--interval", type=int, default=BEACON_INTERVAL,
                     help=f"Seconds between beacons (default: {BEACON_INTERVAL})")

    # serve
    srv = sub.add_parser("serve", help="Serve output directory over HTTP for thin clients")
    srv.add_argument("-o", "--output", default="./multicast_output")
    srv.add_argument("--port", type=int, default=SERVE_PORT,
                     help=f"Port to listen on (default: {SERVE_PORT})")

    # client-config
    ccp = sub.add_parser("client-config", help="Manage per-client configuration (keyed by MAC address)")
    ccp.add_argument("subcommand", choices=["list", "get", "set", "push"],
                     help="list all clients | get/set/push config for a specific MAC")
    ccp.add_argument("-o", "--output", default="./multicast_output")
    ccp.add_argument("--mac", default="", help="Client MAC address (required for get/set/push)")
    ccp.add_argument("--name", default="", help="Friendly name for this client")
    ccp.add_argument("--start-channel", default="", dest="start_channel",
                     help="Channel name to tune on startup")
    ccp.add_argument("--volume", type=int, default=-1, help="Default volume 0-100")
    ccp.add_argument("--push", action="store_true",
                     help="After set, immediately poke client to reload (requires last_ip in config)")

    args = parser.parse_args()

    if args.command == "select":
        # Resolve M3U source: CLI flag > existing config > error
        m3u = args.m3u
        if not m3u:
            cfg = Path(args.config)
            if cfg.exists():
                with open(cfg) as f:
                    m3u = json.load(f).get("m3u_source", "")
            if not m3u:
                parser.error("argument -m/--m3u is required (no existing config found)")
        run_select(m3u, args.config)
    elif args.command == "generate":
        run_generate(args.config, args.output, xmltv_override=args.xmltv, quality=args.quality)
    elif args.command == "status":
        run_status(args.config)
    elif args.command == "announce":
        run_announce(args.config, interval=args.interval)
    elif args.command == "test":
        run_test(args.config, duration=args.duration, iface=args.iface)
    elif args.command == "refresh":
        run_refresh(args.config, services_dir=args.services_dir, dry_run=args.dry_run)
    elif args.command == "eit":
        run_eit(args.config, eit_dir=args.eit_dir)
    elif args.command == "beacon":
        run_beacon(args.config, args.output, port=args.port, interval=args.interval)
    elif args.command == "serve":
        run_serve(args.output, port=args.port)
    elif args.command == "client-config":
        run_client_config(
            args.subcommand, args.output,
            mac=args.mac, name=args.name,
            start_channel=args.start_channel,
            volume=args.volume, push=args.push,
        )


if __name__ == "__main__":
    main()
