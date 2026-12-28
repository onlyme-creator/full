#!/usr/bin/env python3
"""
merge.py — IPTV Playlist & EPG builder (runs on GitHub Actions)

Inputs  : my_channels        (your #EXTINF lines only)
          local_streams.m3u  (hand-kept streams that live in THIS repo)
          remote M3U / XML sources listed below
Outputs : playlist.m3u, epg.xml, report.txt
"""

import concurrent.futures as cf
import datetime
import gzip
import io
import os
import re
import sys
import xml.etree.ElementTree as ET

import requests

# ─────────────────────────────────────────────────────────────────────────────
# 1.  SOURCES  ← paste / edit URLs here (one per line, keep the trailing comma)
# ─────────────────────────────────────────────────────────────────────────────

# Remote M3U sources. Earlier in the list = higher priority.
M3U_SOURCES = [
    "https://raw.githubusercontent.com/BuddyChewChew/tcl-playlist-generator/refs/heads/main/tcl.m3u8",
    "https://raw.githubusercontent.com/BuddyChewChew/plex-alt-fast-channels/refs/heads/main/playlists/plex_us.m3u",
    "https://raw.githubusercontent.com/BuddyChewChew/My-Streams/refs/heads/main/tv.m3u",
    "https://raw.githubusercontent.com/BuddyChewChew/samsungtvplus/refs/heads/main/output/samsung_tvplus.m3u",
    "https://raw.githubusercontent.com/BuddyChewChew/pluto/refs/heads/main/pluto_us.m3u",
    # your restored myt1 repo (kept last so the sources above win ties)
    "https://raw.githubusercontent.com/onlyme-creator/myt1/refs/heads/main/playlist.m3u",
    # ← add more M3U/M3U8 source URLs here
]

# Files inside THIS repo that hold streams (replaces the deleted myt1 repo).
# Searched FIRST, so anything you put here wins over the remote sources.
LOCAL_M3U_FILES = [
    "local_streams.m3u",
]

# Live-event playlists copied into playlist.m3u exactly as they are.
PASSTHROUGH_SOURCES = [
    # ← add live-event source URLs here when you find a good one
]

# Remote EPG sources (.xml or .xml.gz). Only your channels are kept.
XML_SOURCES = [
    "https://raw.githubusercontent.com/doms9/iptv/refs/heads/default/M3U8/TV.xml",
    "https://github.com/matthuisman/i.mjh.nz/raw/master/Plex/us.xml.gz",
    "https://raw.githubusercontent.com/BuddyChewChew/tcl-playlist-generator/refs/heads/main/tcl_epg.xml",
    "https://raw.githubusercontent.com/BuddyChewChew/samsungtvplus/refs/heads/main/output/samsung_tvplus.xml",
    "https://github.com/matthuisman/i.mjh.nz/raw/master/PlutoTV/us.xml.gz",
    "https://epgshare01.online/epgshare01/epg_ripper_DUMMY_CHANNELS.xml.gz",
    # These cover the *.us2 / *.us_locals1 ids that shrunk_epg.xml used to carry:
    "https://epgshare01.online/epgshare01/epg_ripper_US2.xml.gz",
    "https://epgshare01.online/epgshare01/epg_ripper_US_LOCALS1.xml.gz",
    # your restored myt1 repo's guide
    "https://raw.githubusercontent.com/onlyme-creator/myt1/refs/heads/main/shrunk_epg.xml",
    # ← add more EPG source URLs here
]

# ─────────────────────────────────────────────────────────────────────────────
# 2.  SETTINGS
# ─────────────────────────────────────────────────────────────────────────────

MY_CHANNELS_FILE = "my_channels"
OUTPUT_PLAYLIST  = "playlist.m3u"
OUTPUT_EPG       = "epg.xml"
OUTPUT_REPORT    = "report.txt"

# Only these two categories appear in the finished playlist.
TV_GROUP         = "TV"
LIVE_GROUP       = "Live Events"

REQUEST_TIMEOUT  = 60
# Report-only: dead streams are listed in report.txt, never removed.
CHECK_STREAMS    = os.environ.get("CHECK_STREAMS", "1") == "1"
# Safety net: if fewer than this share of your channels resolve, the run stops
# and your last good playlist.m3u / epg.xml stay untouched.
MIN_MATCH_RATIO  = 0.5

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                         "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"}

SOURCE_LOG = []   # (kind, url, status) for report.txt

# ─────────────────────────────────────────────────────────────────────────────
# 3.  HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def fetch_bytes(url, kind):
    last = ""
    for _ in range(2):
        try:
            r = requests.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
            r.raise_for_status()
            data = r.content
            if url.endswith(".gz") or data[:2] == b"\x1f\x8b":
                data = gzip.decompress(data)
            SOURCE_LOG.append((kind, url, "OK"))
            return data
        except Exception as exc:
            last = f"{type(exc).__name__}: {str(exc)[:80]}"
    print(f"  [WARN] {url} -> {last}")
    SOURCE_LOG.append((kind, url, f"FAILED ({last})"))
    return None


def fetch_text(url, kind):
    data = fetch_bytes(url, kind)
    return data.decode("utf-8", errors="replace") if data is not None else ""


# Programmes that ended more than a day ago are useless; skipping them also
# stops an out-of-date guide source from padding epg.xml.
CUTOFF = (datetime.datetime.now(datetime.timezone.utc)
          - datetime.timedelta(hours=24)).strftime("%Y%m%d%H%M%S")


def already_over(stop):
    return bool(stop) and stop[:14] < CUTOFF


def normalise(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


def attr(line, name):
    m = re.search(rf'{name}="([^"]*)"', line)
    return m.group(1) if m else ""


def display_name(line):
    return line.rsplit(",", 1)[-1].strip() if "," in line else ""

def set_group(extinf, group):
    if 'group-title="' in extinf:
        return re.sub(r'group-title="[^"]*"', f'group-title="{group}"', extinf, count=1)
    return re.sub(r"^(#EXTINF:\S+)", rf'\g<1> group-title="{group}"', extinf, count=1)

# ─────────────────────────────────────────────────────────────────────────────
# 4.  my_channels
# ─────────────────────────────────────────────────────────────────────────────

def load_my_channels(path):
    channels, seen = [], set()
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line.startswith("#EXTINF"):
                continue
            tvg_id = attr(line, "tvg-id")
            name   = display_name(line)
            match  = attr(line, "tvg-name") or name
            key = (tvg_id, normalise(match), normalise(name))
            if key in seen:
                continue
            seen.add(key)
            channels.append({"extinf": line, "name": name,
                             "norm_name": normalise(match), "tvg_id": tvg_id})
    print(f"[INFO] {len(channels)} channels loaded from '{path}'")
    return channels

# ─────────────────────────────────────────────────────────────────────────────
# 5.  Stream lookup (local files first, then remote sources in order)
# ─────────────────────────────────────────────────────────────────────────────

def index_m3u(text, id_map, name_map):
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        raw = lines[i].strip()
        if not raw.startswith("#EXTINF"):
            i += 1
            continue
        j = i + 1
        url = ""
        while j < len(lines):
            c = lines[j].strip()
            if c and not c.startswith("#"):
                url = c
                break
            j += 1
        if url:
            tid = attr(raw, "tvg-id")
            nm  = normalise(attr(raw, "tvg-name") or display_name(raw))
            if tid and tid not in id_map:
                id_map[tid] = url
            if nm and nm not in name_map:
                name_map[nm] = url
        i = j + 1


def build_lookup():
    id_map, name_map = {}, {}
    for path in LOCAL_M3U_FILES:
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                index_m3u(fh.read(), id_map, name_map)
            SOURCE_LOG.append(("M3U (local)", path, "OK"))
            print(f"[INFO] local file: {path}")
        else:
            SOURCE_LOG.append(("M3U (local)", path, "MISSING"))
            print(f"  [WARN] local file not found: {path}")
    for url in M3U_SOURCES:
        print(f"[INFO] M3U: {url}")
        index_m3u(fetch_text(url, "M3U"), id_map, name_map)
    print(f"[INFO] lookup: {len(id_map)} ids, {len(name_map)} names")
    return id_map, name_map

# ─────────────────────────────────────────────────────────────────────────────
# 6.  Resolve + check streams
# ─────────────────────────────────────────────────────────────────────────────

def resolve(channels, id_map, name_map):
    resolved, unmatched = [], []
    for ch in channels:
        url = id_map.get(ch["tvg_id"], "")
        # ".alt" channels must come from their own id, never the name fallback,
        # otherwise they would just duplicate the main stream.
        if not url and not ch["tvg_id"].endswith(".alt"):
            url = name_map.get(ch["norm_name"], "")
        if url:
            resolved.append((ch, url))
        else:
            unmatched.append(ch["name"])
    return resolved, unmatched


def check_stream(url):
    try:
        with requests.get(url, headers=HEADERS, timeout=(6, 8), stream=True) as r:
            if r.status_code >= 400:
                return f"HTTP {r.status_code}"
            if not next(r.iter_content(1024), b""):
                return "empty response"
        return "ok"
    except Exception as exc:
        return type(exc).__name__


def check_all(resolved):
    print(f"[INFO] checking {len(resolved)} streams (report only)...")
    with cf.ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(lambda cu: check_stream(cu[1]), resolved))
    return [(ch["name"], url, res) for (ch, url), res in zip(resolved, results) if res != "ok"]

# ─────────────────────────────────────────────────────────────────────────────
# 7.  playlist.m3u
# ─────────────────────────────────────────────────────────────────────────────

def write_playlist(resolved, out_path):
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    header = "#EXTM3U"
    if "/" in repo:
        owner, name = repo.split("/", 1)
        header += f' x-tvg-url="https://{owner.lower()}.github.io/{name}/epg.xml"'
    live = 0
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(header + "\n")
        for ch, url in resolved:
            is_live = attr(ch["extinf"], "group-title").strip().lower() == LIVE_GROUP.lower()
            line = set_group(ch["extinf"], LIVE_GROUP if is_live else TV_GROUP)
            fh.write(line + "\n" + url + "\n")
        for src in PASSTHROUGH_SOURCES:
            print(f"[INFO] passthrough: {src}")
            for line in fetch_text(src, "Passthrough").splitlines():
                line = line.strip()
                if not line or line.startswith("#EXTM3U"):
                    continue
                if line.startswith("#EXTINF"):
                    line = set_group(line, LIVE_GROUP)
                    live += 1
                fh.write(line + "\n")
    print(f"[INFO] {out_path}: {len(resolved)} channels + {live} live entries")

# ─────────────────────────────────────────────────────────────────────────────
# 8.  epg.xml  (proper XML parsing, de-duplicated)
# ─────────────────────────────────────────────────────────────────────────────

def write_epg(channels, out_path):
    wanted = {c["tvg_id"] for c in channels if c["tvg_id"]}
    chans, progs, seen, have = {}, [], set(), set()
    for url in XML_SOURCES:
        print(f"[INFO] EPG: {url}")
        data = fetch_bytes(url, "EPG")
        if data is None:
            continue
        try:
            for _, el in ET.iterparse(io.BytesIO(data), events=("end",)):
                if el.tag == "channel":
                    cid = el.get("id", "")
                    if cid in wanted and cid not in chans:
                        chans[cid] = ET.tostring(el, encoding="unicode").strip()
                    el.clear()
                elif el.tag == "programme":
                    cid = el.get("channel", "")
                    if cid in wanted and not already_over(el.get("stop", "")):
                        key = (cid, el.get("start"), el.get("stop"))
                        if key not in seen:
                            seen.add(key)
                            have.add(cid)
                            progs.append(ET.tostring(el, encoding="unicode").strip())
                    el.clear()
        except ET.ParseError as exc:
            print(f"  [WARN] XML parse problem in {url}: {exc}")
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write('<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="merge.py">\n')
        fh.write("\n".join(chans.values()) + "\n")
        fh.write("\n".join(progs) + "\n</tv>\n")
    no_epg = sorted(w for w in wanted if w not in have)
    print(f"[INFO] {out_path}: {len(chans)} channels, {len(progs)} programmes")
    return len(chans), len(progs), no_epg

# ─────────────────────────────────────────────────────────────────────────────
# 9.  report.txt  (this is your "link test" – read it in the repo after each run)
# ─────────────────────────────────────────────────────────────────────────────

def write_report(path, total, resolved, unmatched, dead, epg_stats):
    n_chan, n_prog, no_epg = epg_stats
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    out = [f"IPTV build report — {now}", "",
           f"Channels in my_channels : {total}",
           f"Matched to a stream     : {len(resolved)}",
           f"No stream found         : {len(unmatched)}",
           f"EPG                     : {n_chan} channels, {n_prog} programmes", "",
           "SOURCES"]
    out += [f"  [{k}] {s}  {u}" for k, u, s in SOURCE_LOG]
    out += ["", "CHANNELS WITH NO STREAM (fix the id/name, or add the stream to local_streams.m3u)"]
    out += [f"  - {n}" for n in unmatched] or ["  none"]
    if CHECK_STREAMS:
        out += ["", "STREAMS THAT DID NOT RESPOND FROM GITHUB'S SERVERS (informational only)"]
        out += [f"  - {n}: {r}  {u}" for n, u, r in dead] or ["  none"]
    out += ["", "CHANNELS WITH NO CURRENT GUIDE DATA"]
    out += [f"  - {i}" for i in no_epg] or ["  none"]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out) + "\n")

# ─────────────────────────────────────────────────────────────────────────────
# 10.  MAIN
# ─────────────────────────────────────────────────────────────────────────────

def main():
    channels = load_my_channels(MY_CHANNELS_FILE)
    id_map, name_map = build_lookup()
    resolved, unmatched = resolve(channels, id_map, name_map)

    if not channels or len(resolved) < len(channels) * MIN_MATCH_RATIO:
        print(f"[ERROR] only {len(resolved)}/{len(channels)} channels matched — "
              "sources look broken. Keeping the previous playlist and EPG.")
        sys.exit(1)

    dead = check_all(resolved) if CHECK_STREAMS else []
    write_playlist(resolved, OUTPUT_PLAYLIST)
    epg_stats = write_epg(channels, OUTPUT_EPG)
    write_report(OUTPUT_REPORT, len(channels), resolved, unmatched, dead, epg_stats)
    print("[DONE] playlist.m3u, epg.xml, report.txt written")


if __name__ == "__main__":
    main()
