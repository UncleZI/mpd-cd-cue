#!/usr/bin/env python3
"""
mpd-cd-tagger: CLI utility to manually tag bootleg/unlisted Audio CDs,
inspect the local SQLite cache, and export/import JSON backups.
"""

import argparse
import configparser
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager

try:
    import discid
except ImportError:
    discid = None

DEFAULT_CONFIG = {
    "device": "/dev/sr0",
    "cache_db": "/var/cache/mpdcdtag/mb_cache.db",
}


def load_config(config_path: str) -> dict:
    cfg = DEFAULT_CONFIG.copy()
    if os.path.exists(config_path):
        parser = configparser.ConfigParser()
        parser.read(config_path, encoding="utf-8")
        if "general" in parser:
            cfg.update(parser["general"])
    return cfg


def normalize_string(s: str) -> str:
    """Replace typographic punctuation with ASCII equivalents while preserving Unicode letters."""
    if not s:
        return ""
    replacements = {
        "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-",
        "\u2014": "-", "\u2212": "-", "\u2026": "...",
        "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
        "\u00ab": '"', "\u00bb": '"',
    }
    for old, new in replacements.items():
        s = s.replace(old, new)
    return s.strip()


@contextmanager
def db_connection(db_path: str):
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db(db_path: str):
    with db_connection(db_path) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS discs (
                discid TEXT PRIMARY KEY,
                mcn TEXT,
                release_id TEXT,
                artist TEXT NOT NULL,
                album TEXT NOT NULL,
                date_added INTEGER NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tracks (
                discid TEXT NOT NULL,
                number INTEGER NOT NULL,
                title TEXT NOT NULL,
                track_artist TEXT NOT NULL,
                FOREIGN KEY(discid) REFERENCES discs(discid),
                PRIMARY KEY (discid, number)
            )
        """)


def get_mcn(device: str):
    try:
        res = subprocess.run(
            ["cdparanoia", "-d", device, "-sQ"],
            capture_output=True, text=True, timeout=10, check=False
        )
        combined = res.stdout + "\n" + res.stderr
        mcn_match = re.search(r"Media Catalog Number:\s*(\S+)", combined, re.IGNORECASE)
        return mcn_match.group(1) if mcn_match else None
    except Exception:
        return None


def prompt_value(label: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    val = input(f"{label}{suffix}: ").strip()
    return val if val else default


def cmd_add(cfg: dict, config_path: str):
    if os.geteuid() != 0:
        print("Error: Root privileges required to write to the cache database (use sudo).", file=sys.stderr)
        sys.exit(1)

    if discid is None:
        print("Error: python-discid is not installed.", file=sys.stderr)
        sys.exit(1)

    device = cfg["device"]
    db_path = cfg["cache_db"]
    init_db(db_path)

    print(f"Reading disc TOC from {device}...")
    try:
        disc = discid.read(device)
    except Exception as e:
        print(f"Error: Failed to read Audio CD from {device}: {e}", file=sys.stderr)
        sys.exit(1)

    disc_id = disc.id
    track_count = len(disc.tracks)
    mcn = get_mcn(device)
    print(f"Detected DiscID: {disc_id} ({track_count} tracks)")

    existing_artist = ""
    existing_album = ""
    existing_tracks = {}
    with db_connection(db_path) as conn:
        row = conn.execute("SELECT artist, album FROM discs WHERE discid = ?", (disc_id,)).fetchone()
        if row:
            print("Note: This disc already exists in the cache. Press Enter to keep current values.")
            existing_artist = row["artist"]
            existing_album = row["album"]
            t_rows = conn.execute(
                "SELECT number, title, track_artist FROM tracks WHERE discid = ?", (disc_id,)
            ).fetchall()
            for tr in t_rows:
                existing_tracks[tr["number"]] = (tr["title"], tr["track_artist"])

    print("")
    album_artist = prompt_value("Album Artist", existing_artist or "Unknown Artist")
    album_title = prompt_value("Album Title", existing_album or "Untitled Bootleg")

    va_ans = input("Different artists per track (compilation)? [y/N]: ").strip().lower()
    per_track_artist = va_ans == "y"

    print("\nEnter track titles:")
    tracks = []
    for i in range(1, track_count + 1):
        def_title, def_artist = existing_tracks.get(i, (f"Track {i}", album_artist))
        t_title = prompt_value(f"  Track {i:02d} title", def_title)
        if per_track_artist:
            t_artist = prompt_value(f"  Track {i:02d} artist", def_artist or album_artist)
        else:
            t_artist = album_artist
        tracks.append({
            "number": i,
            "title": normalize_string(t_title),
            "artist": normalize_string(t_artist),
        })

    with db_connection(db_path) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO discs (discid, mcn, release_id, artist, album, date_added) VALUES (?, ?, ?, ?, ?, ?)",
            (disc_id, mcn, None, normalize_string(album_artist), normalize_string(album_title), int(time.time())),
        )
        for t in tracks:
            conn.execute(
                "INSERT OR REPLACE INTO tracks (discid, number, title, track_artist) VALUES (?, ?, ?, ?)",
                (disc_id, t["number"], t["title"], t["artist"]),
            )

    print(f"\nSaved '{album_artist} - {album_title}' to {db_path}.")

    reload_ans = input("Reload MPD playlist now? [Y/n]: ").strip().lower()
    if reload_ans in ("", "y", "yes"):
        loader = "/usr/local/bin/mpd-cd-loader"
        if os.path.exists(loader):
            subprocess.run([loader, "--config", config_path, "--device", device], check=False)
        else:
            print(f"Warning: {loader} not found, skipping MPD reload.")


def cmd_list(cfg: dict):
    db_path = cfg["cache_db"]
    if not os.path.exists(db_path):
        print(f"Cache database not found at {db_path}.")
        return

    with db_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT discid, artist, album, release_id FROM discs ORDER BY artist, album"
        ).fetchall()

    if not rows:
        print("Cache database is empty.")
        return

    print(f"Total cached discs: {len(rows)}\n")
    for r in rows:
        tag_type = "MB" if r["release_id"] else "Manual"
        print(f"[{tag_type:6s}] {r['discid']} | {r['artist']} - {r['album']}")


def cmd_export(cfg: dict, output_path: str):
    db_path = cfg["cache_db"]
    if not os.path.exists(db_path):
        print(f"Error: Cache database not found at {db_path}.", file=sys.stderr)
        sys.exit(1)

    export_data = []
    with db_connection(db_path) as conn:
        discs = conn.execute("SELECT * FROM discs").fetchall()
        for d in discs:
            tracks = conn.execute(
                "SELECT number, title, track_artist FROM tracks WHERE discid = ? ORDER BY number",
                (d["discid"],),
            ).fetchall()
            export_data.append({
                "discid": d["discid"],
                "mcn": d["mcn"],
                "release_id": d["release_id"],
                "artist": d["artist"],
                "album": d["album"],
                "date_added": d["date_added"],
                "tracks": [dict(t) for t in tracks],
            })

    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(export_data, f, ensure_ascii=False, indent=2)

    print(f"Exported {len(export_data)} disc(s) to {output_path}.")


def cmd_import(cfg: dict, input_path: str):
    if os.geteuid() != 0:
        print("Error: Root privileges required to write to the cache database (use sudo).", file=sys.stderr)
        sys.exit(1)

    if not os.path.exists(input_path):
        print(f"Error: Backup file '{input_path}' not found.", file=sys.stderr)
        sys.exit(1)

    with open(input_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    db_path = cfg["cache_db"]
    init_db(db_path)

    with db_connection(db_path) as conn:
        for d in data:
            conn.execute(
                "INSERT OR REPLACE INTO discs (discid, mcn, release_id, artist, album, date_added) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    d["discid"],
                    d.get("mcn"),
                    d.get("release_id"),
                    normalize_string(d["artist"]),
                    normalize_string(d["album"]),
                    d.get("date_added", int(time.time())),
                ),
            )
            for t in d.get("tracks", []):
                conn.execute(
                    "INSERT OR REPLACE INTO tracks (discid, number, title, track_artist) VALUES (?, ?, ?, ?)",
                    (
                        d["discid"],
                        t["number"],
                        normalize_string(t["title"]),
                        normalize_string(t["track_artist"]),
                    ),
                )

    print(f"Imported {len(data)} disc(s) into {db_path}.")

def main():
    parser = argparse.ArgumentParser(description="Manage manual Audio CD tags and SQLite cache")
    parser.add_argument("-c", "--config", default="/etc/mpdcd.conf", help="Path to config file")
    parser.add_argument("-d", "--device", help="Override CD-ROM device (e.g. /dev/sr0)")

    subparsers = parser.add_subparsers(dest="command")
    subparsers.add_parser("add", help="Interactively tag the inserted Audio CD (default)")
    subparsers.add_parser("list", help="List all cached discs")

    exp_p = subparsers.add_parser("export", help="Export cache database to a JSON file")
    exp_p.add_argument("file", help="Output JSON file path")

    imp_p = subparsers.add_parser("import", help="Import discs from a JSON backup file")
    imp_p.add_argument("file", help="Input JSON file path")

    args = parser.parse_args()
    cfg = load_config(args.config)
    if args.device:
        cfg["device"] = args.device

    cmd = args.command or "add"
    if cmd == "add":
        cmd_add(cfg, args.config)
    elif cmd == "list":
        cmd_list(cfg)
    elif cmd == "export":
        cmd_export(cfg, args.file)
    elif cmd == "import":
        cmd_import(cfg, args.file)


if __name__ == "__main__":
    main()
