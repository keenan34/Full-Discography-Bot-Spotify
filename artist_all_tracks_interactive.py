#!/usr/bin/env python3
import argparse
import csv
import json
import os
import sys
import re
import time
from datetime import date
from typing import Dict, Iterable, List, Optional, Set, Tuple

from dotenv import load_dotenv
import spotipy
from spotipy.oauth2 import SpotifyOAuth
from spotipy.client import SpotifyException

# ----- Config -----
INCLUDE_GROUPS = "album,single,compilation,appears_on"
PAGE_LIMIT = 50
ADD_CHUNK = 100
TRACKS_ENRICH_CHUNK = 50
PLAYLIST_MAX = 10_000
SLEEP = 0.05
MARKET = "US"
SEARCH_PAGE_CAP = 1000
# -------------------


# ---------- Deduplication helpers ----------
def _title_base(name: Optional[str]) -> str:
    """
    Normalize title JUST enough to merge clean vs explicit.
    Strips explicit/clean tokens, trims whitespace.
    Keeps remix/edit/etc intact.
    """
    s = (name or "").lower().strip()
    s = re.sub(r"[\s\-\(\[\{]*explicit(?:\s*version)?[\)\]\}]*", " ", s, flags=re.I)
    s = re.sub(r"[\s\-\(\[\{]*clean(?:\s*version)?[\)\]\}]*", " ", s, flags=re.I)
    s = re.sub(r"\s{2,}", " ", s).strip()
    return s


def _primary_artist(artists_csv: Optional[str]) -> str:
    """Return the first credited artist only (lowercased)."""
    if not artists_csv:
        return ""
    return artists_csv.split(",")[0].strip().lower()


def dedupe_rows(rows: List[dict]) -> List[dict]:
    """
    Deduplicate with strong preference rules:
      1) Collapse exact same recording by ISRC.
      2) Collapse across ALL rows by (title_base, primary_artist, duration bucket ~7s).
         This merges clean/explicit pairs and variants with different feature lists.
    Preference order: explicit > non-explicit, album/single > compilation,
                      earlier release date > later, higher popularity > lower.
    """

    def album_type_rank(album_type: Optional[str]) -> int:
        return 0 if album_type in {"album", "single"} else 1

    def pref_key(r: dict) -> tuple:
        exp_rank = 0 if r.get("explicit") else 1
        alb_rank = album_type_rank(r.get("album_type"))
        rel = r.get("album_release_date") or "9999-99-99"
        pop = r.get("popularity", -1) or -1
        return (exp_rank, alb_rank, rel, -pop)

    # Pass 1: collapse by ISRC
    by_isrc: Dict[str, dict] = {}
    remainder: List[dict] = []
    for r in rows:
        isrc = (r.get("isrc") or "").strip()
        if isrc:
            best = by_isrc.get(isrc)
            if best is None or pref_key(r) < pref_key(best):
                by_isrc[isrc] = r
        else:
            remainder.append(r)
    collapsed = list(by_isrc.values()) + remainder

    # Pass 2: heuristic collapse (handles explicit vs clean)
    buckets: Dict[tuple, dict] = {}
    for r in collapsed:
        title_key = _title_base(r.get("track_name"))
        primary = _primary_artist(r.get("track_artists"))
        dur_ms = r.get("duration_ms") or 0
        dur_bucket = int(round(dur_ms / 7000.0))  # ~7s tolerance
        key = (title_key, primary, dur_bucket)
        best = buckets.get(key)
        if best is None or pref_key(r) < pref_key(best):
            buckets[key] = r

    return list(buckets.values())


# --------------------------------------------


def get_spotify(scope: str) -> spotipy.Spotify:
    load_dotenv()
    cid = os.getenv("SPOTIPY_CLIENT_ID")
    secret = os.getenv("SPOTIPY_CLIENT_SECRET")
    redirect = os.getenv("SPOTIPY_REDIRECT_URI", "http://127.0.0.1:9090/callback")
    missing = [
        k
        for k, v in {
            "SPOTIPY_CLIENT_ID": cid,
            "SPOTIPY_CLIENT_SECRET": secret,
            "SPOTIPY_REDIRECT_URI": redirect,
        }.items()
        if not v
    ]
    if missing:
        raise RuntimeError(f"Missing env vars: {', '.join(missing)}")

    oauth = SpotifyOAuth(
        scope=scope,
        client_id=cid,
        client_secret=secret,
        redirect_uri=redirect,
        open_browser=True,
        cache_path=".spotify_cache",
    )
    return spotipy.Spotify(auth_manager=oauth)


def paginate(
    func, *args, key: str, limit: int = PAGE_LIMIT, **kwargs
) -> Iterable[dict]:
    offset = 0
    while True:
        time.sleep(SLEEP)
        page = func(*args, limit=limit, offset=offset, **kwargs)
        items = page.get(key, [])
        if not items:
            break
        for it in items:
            yield it
        if len(items) < limit:
            break
        offset += limit


def search_artist_candidates(
    sp: spotipy.Spotify, query: str, limit: int = 10
) -> List[dict]:
    resp = sp.search(q=f'artist:"{query}"', type="artist", limit=limit)
    items = resp.get("artists", {}).get("items", []) or []
    exact = [a for a in items if a["name"].lower() == query.lower()]
    others = [a for a in items if a not in exact]
    exact.sort(
        key=lambda a: (a.get("followers", {}).get("total", 0), a.get("popularity", 0)),
        reverse=True,
    )
    others.sort(
        key=lambda a: (a.get("followers", {}).get("total", 0), a.get("popularity", 0)),
        reverse=True,
    )
    return exact + others


def pick_artist_interactive(
    sp: spotipy.Spotify, initial_query: Optional[str]
) -> Tuple[str, str]:
    while True:
        q = (
            initial_query
            or input('Which artist do you want? (e.g., "Kevin Gates"): ').strip()
        )
        if not q:
            print("Please enter a non-empty artist name.")
            initial_query = None
            continue
        cands = search_artist_candidates(sp, q, limit=10)
        if not cands:
            print(f'No artists found for "{q}". Try again.')
            initial_query = None
            continue
        print("\nTop matches:")
        for i, a in enumerate(cands, start=1):
            followers = a.get("followers", {}).get("total", 0)
            pop = a.get("popularity", 0)
            genres = ", ".join(a.get("genres", [])[:3]) or "—"
            print(
                f"[{i}] {a['name']}  • followers: {followers:,}  • popularity: {pop}  • genres: {genres}"
            )
        choice = (
            input("Pick a number (Enter for [1], or 'r' to retry): ").strip().lower()
        )
        if choice == "r":
            initial_query = None
            continue
        idx = 1 if choice == "" else int(choice) if choice.isdigit() else -1
        if not (1 <= idx <= len(cands)):
            print("Invalid choice.")
            initial_query = q
            continue
        selected = cands[idx - 1]
        confirm = input(f'Select "{selected["name"]}"? [Y/n]: ').strip().lower()
        if confirm in ("", "y", "yes"):
            return selected["id"], selected["name"]
        initial_query = None


def fetch_all_albums(sp: spotipy.Spotify, artist_id: str) -> Dict[str, dict]:
    albums: Dict[str, dict] = {}
    for album in paginate(
        sp.artist_albums,
        artist_id,
        key="items",
        include_groups=INCLUDE_GROUPS,
        country=MARKET,
    ):
        albums[album["id"]] = album
    return albums


def collect_album_tracks_with_artist(
    sp: spotipy.Spotify, album_id: str, album_obj: dict, artist_id: str
) -> List[dict]:
    rows: List[dict] = []
    for track in paginate(sp.album_tracks, album_id, key="items", market=MARKET):
        artists = track.get("artists") or []
        if any(a.get("id") == artist_id for a in artists):
            rows.append(
                {
                    "track_id": track["id"],
                    "track_uri": track.get("uri"),
                    "track_name": track.get("name"),
                    "track_artists": ", ".join(
                        a.get("name") for a in artists if a.get("name")
                    ),
                    "disc_number": track.get("disc_number"),
                    "track_number": track.get("track_number"),
                    "duration_ms": track.get("duration_ms"),
                    "explicit": bool(track.get("explicit")),
                    "album_id": album_obj.get("id"),
                    "album_name": album_obj.get("name"),
                    "album_type": album_obj.get("album_type"),
                    "album_release_date": album_obj.get("release_date"),
                    "album_release_date_precision": album_obj.get(
                        "release_date_precision"
                    ),
                    "album_total_tracks": album_obj.get("total_tracks"),
                }
            )
    return rows


def search_tracks_by_artist(sp: spotipy.Spotify, artist_name: str) -> Set[str]:
    found: Set[str] = set()
    q = f'artist:"{artist_name}"'
    offset = 0
    while offset < SEARCH_PAGE_CAP:
        time.sleep(SLEEP)
        page = sp.search(q=q, type="track", limit=50, offset=offset, market=MARKET)
        tracks = page.get("tracks", {}).get("items", [])
        if not tracks:
            break
        for t in tracks:
            if any(
                a["name"].lower() == artist_name.lower() for a in t.get("artists", [])
            ):
                found.add(t["id"])
        if len(tracks) < 50:
            break
        offset += 50
    return found


def chunked(xs: List[str], n: int) -> Iterable[List[str]]:
    for i in range(0, len(xs), n):
        yield xs[i : i + n]


def enrich_metadata(sp: spotipy.Spotify, rows_by_id: Dict[str, dict]) -> None:
    ids = list(rows_by_id.keys())
    for batch in chunked(ids, TRACKS_ENRICH_CHUNK):
        time.sleep(SLEEP)
        resp = sp.tracks(batch, market=MARKET)
        for t in resp.get("tracks", []) or []:
            rid = t.get("id")
            if rid and rid in rows_by_id:
                row = rows_by_id[rid]
                row["popularity"] = t.get("popularity")
                row["isrc"] = (t.get("external_ids") or {}).get("isrc")
                row["track_uri"] = t.get("uri") or row.get("track_uri")
                row["track_name"] = t.get("name") or row.get("track_name")
                row["track_artists"] = ", ".join(
                    a.get("name") for a in (t.get("artists") or [])
                ) or row.get("track_artists")
                row["disc_number"] = t.get("disc_number")
                row["track_number"] = t.get("track_number")
                row["duration_ms"] = t.get("duration_ms")
                row["explicit"] = bool(t.get("explicit"))
                alb = t.get("album") or {}
                row["album_id"] = alb.get("id")
                row["album_name"] = alb.get("name")
                row["album_type"] = alb.get("album_type")
                row["album_release_date"] = alb.get("release_date")
                row["album_release_date_precision"] = alb.get("release_date_precision")
                row["album_total_tracks"] = alb.get("total_tracks")


def ensure_playlist(
    sp: spotipy.Spotify, user_id: str, name: str, public: bool, description: str
) -> str:
    pl = sp.user_playlist_create(
        user=user_id, name=name, public=public, description=description
    )
    return pl["id"]


def export_csv(path: str, rows: List[dict]) -> None:
    if not rows:
        return
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def export_json(path: str, rows: List[dict]) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)


def main():
    ap = argparse.ArgumentParser(
        description="Pick an artist, get ALL credited tracks, export, build playlist."
    )
    ap.add_argument(
        "--artist", default="", help="Skip prompt and use this artist name directly"
    )
    ap.add_argument(
        "--public", action="store_true", help="Create public playlist (default private)"
    )
    ap.add_argument(
        "--max-tracks", type=int, default=PLAYLIST_MAX, help="Cap tracks (<= 10k)"
    )
    ap.add_argument(
        "--dry-run", action="store_true", help="Only export; do not create playlist"
    )
    ap.add_argument("--playlist-name", default="", help="Override playlist name")
    ap.add_argument("--csv", default="", help="CSV output path (default auto)")
    ap.add_argument("--json", default="", help="JSON output path (default auto)")
    ap.add_argument(
        "--no-enrich", action="store_true", help="Skip popularity/metadata enrichment"
    )
    args = ap.parse_args()

    scope = "playlist-modify-private,playlist-modify-public"
    sp = get_spotify(scope)
    me = sp.me()
    user_id = me["id"]
    print(f"✓ Authenticated as {me.get('display_name') or user_id}")

    artist_id, artist_name = pick_artist_interactive(
        sp, args.artist if args.artist else None
    )
    print(f"→ Selected artist: {artist_name} ({artist_id})")

    albums = fetch_all_albums(sp, artist_id)
    print(f"→ Found {len(albums)} releases")

    all_rows: Dict[str, dict] = {}
    for idx, (album_id, album) in enumerate(albums.items(), start=1):
        try:
            rows = collect_album_tracks_with_artist(sp, album_id, album, artist_id)
            for r in rows:
                all_rows[r["track_id"]] = r
        except SpotifyException as e:
            print(f"⚠️ Skipping album {album_id}: {e}", file=sys.stderr)
        if idx % 25 == 0:
            print(f"… scanned {idx}/{len(albums)}; {len(all_rows)} tracks so far")

    print(f'→ Running search sweep (artist:"{artist_name}") …')
    search_ids = search_tracks_by_artist(sp, artist_name)
    before = len(all_rows)
    for tid in search_ids:
        if tid not in all_rows:
            all_rows[tid] = {
                "track_id": tid,
                "track_uri": f"spotify:track:{tid}",
                "track_name": None,
                "track_artists": artist_name,
                "disc_number": None,
                "track_number": None,
                "duration_ms": None,
                "explicit": None,
                "album_id": None,
                "album_name": None,
                "album_type": None,
                "album_release_date": None,
                "album_release_date_precision": None,
                "album_total_tracks": None,
            }
    print(f"→ Search added {len(all_rows)-before} new ids (total {len(all_rows)})")

    if not args.no_enrich:
        print("→ Enriching metadata …")
        enrich_metadata(sp, all_rows)

    rows = list(all_rows.values())
    before_count = len(rows)
    rows = dedupe_rows(rows)
    print(f"✅ Deduplicated from {before_count} to {len(rows)} unique recordings")

    rows.sort(
        key=lambda r: (
            r.get("album_release_date") or "0000-00-00",
            r.get("album_name") or "",
            r.get("disc_number") or 0,
            r.get("track_number") or 0,
        )
    )

    today = date.today().isoformat()
    csv_path = args.csv or f"{artist_name.replace(' ','_').lower()}_tracks_{today}.csv"
    json_path = (
        args.json or f"{artist_name.replace(' ','_').lower()}_tracks_{today}.json"
    )
    export_csv(csv_path, rows)
    export_json(json_path, rows)
    print(f"🧾 Exported {len(rows)} → {csv_path}, {json_path}")

    if args.dry_run:
        print("DRY RUN: skipping playlist creation.")
        return

    track_ids = [r["track_id"] for r in rows if r.get("track_id")]
    final_ids = track_ids[: min(args.max_tracks, PLAYLIST_MAX)]
    playlist_name = args.playlist_name or f"ALL {artist_name} (auto-generated {today})"
    pl_id = ensure_playlist(
        sp,
        user_id,
        playlist_name,
        public=args.public,
        description=f"Every track where {artist_name} is credited.",
    )
    print(f"📀 Created playlist: {playlist_name}")

    added = 0
    for chunk in chunked(final_ids, ADD_CHUNK):
        time.sleep(SLEEP)
        sp.playlist_add_items(pl_id, chunk)
        added += len(chunk)
    print(f"✅ Added {added} tracks to '{playlist_name}'. Done.")


if __name__ == "__main__":
    main()
