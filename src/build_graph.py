"""Stage 2: Transform cached MusicBrainz JSON into a clean bipartite credit graph
and time/genre-filterable exports.

Outputs in data/processed/:
  - artists.csv        (node table: people & groups)
  - works.csv          (node table: release groups / recordings with year & genres)
  - credits.csv        (bipartite edge table: artist <-> work with role & year)
  - graph_bundle.json  (complete structured dataset for analysis & web explorer)
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CACHE_DB = PROJECT_ROOT / "data" / "mb_cache.sqlite"
MANIFEST_PATH = PROJECT_ROOT / "data" / "ingest_manifest.json"
OUT_DIR = PROJECT_ROOT / "data" / "processed"

AARON_MBID = "1890e726-4817-42f4-92e7-ca78bef6692a"

# Map raw MusicBrainz relation types into clean analytical role buckets.
ROLE_MAP: dict[str, str] = {
    "primary": "primary",
    "producer": "producer",
    "co-producer": "producer",
    "executive producer": "producer",
    "instrument": "performer",
    "vocal": "performer",
    "performer": "performer",
    "programming": "performer",
    "performing orchestra": "performer",
    "conductor": "arranger",
    "arranger": "arranger",
    "orchestrator": "arranger",
    "instrument arranger": "arranger",
    "vocal arranger": "arranger",
    "remixer": "arranger",
    "writer": "writer",
    "composer": "writer",
    "lyricist": "writer",
    "recording": "technical",
    "mix": "technical",
    "engineer": "technical",
    "mastering": "technical",
    "audio": "technical",
    "member_of_band": "band_member",
}

IGNORED_REL_TYPES = {
    "phonographic copyright",
    "copyright",
    "video director",
    "misc",
    "sibling",
}

MACRO_GENRE_RULES: list[tuple[str, set[str]]] = [
    (
        "Folk & Americana",
        {
            "indie folk",
            "folk",
            "folk rock",
            "folk pop",
            "singer-songwriter",
            "americana",
            "contemporary folk",
            "avant-folk",
            "chamber folk",
            "alternative folk",
            "progressive folk",
            "folktronica",
            "alternative country",
            "alt-country",
            "roots rock",
            "acoustic rock",
            "country folk",
        },
    ),
    (
        "Indie & Alternative",
        {
            "indie rock",
            "alternative rock",
            "post-punk",
            "post-punk revival",
            "chamber pop",
            "indie pop",
            "art pop",
            "alternative pop",
            "indietronica",
            "rock",
            "art rock",
            "psychedelic rock",
            "gothic rock",
            "dream pop",
            "jangle pop",
            "post-rock",
            "piano rock",
            "heartland rock",
            "arena rock",
            "soft rock",
            "emo",
            "punk",
            "pop punk",
            "krautrock",
            "glam rock",
            "math rock",
            "shoegaze",
            "slowcore",
            "noise rock",
            "experimental rock",
        },
    ),
    (
        "Pop",
        {
            "pop",
            "pop rock",
            "synth-pop",
            "electropop",
            "dance-pop",
            "teen pop",
            "power pop",
            "europop",
            "traditional pop",
            "bedroom pop",
            "ambient pop",
            "baroque pop",
        },
    ),
    (
        "Country",
        {
            "country",
            "country pop",
            "contemporary country",
            "country rock",
        },
    ),
    (
        "Electronic & Ambient",
        {
            "electronic",
            "ambient",
            "downtempo",
            "experimental",
            "glitch pop",
            "electro",
            "electroacoustic",
            "post-dubstep",
            "chillwave",
            "house",
            "trance",
            "dance",
            "dubstep",
            "idm",
            "trip hop",
            "minimal",
            "glitch",
        },
    ),
    (
        "Classical & Score",
        {
            "classical",
            "contemporary classical",
            "modern classical",
            "cinematic classical",
            "chamber music",
            "orchestral",
            "film score",
            "neoclassical",
        },
    ),
]


def parse_year(date_str: str | None) -> int | None:
    if not date_str:
        return None
    m = re.match(r"^(\d{4})", str(date_str).strip())
    if not m:
        return None
    yr = int(m.group(1))
    return yr if 1950 <= yr <= 2030 else None


def map_macro_genres(raw_genres: list[str] | Counter) -> list[str]:
    """Map exact MusicBrainz genre strings to macro-genres, keeping top-voted signals."""
    if isinstance(raw_genres, Counter):
        counts = raw_genres
    else:
        counts = Counter({g.lower().strip(): 1 for g in raw_genres if g})

    macro_scores: Counter = Counter()
    for raw_g, cnt in counts.items():
        g = raw_g.lower().strip()
        for macro, keywords in MACRO_GENRE_RULES:
            if g in keywords:
                macro_scores[macro] += cnt

    if not macro_scores:
        return []
    top_score = macro_scores.most_common(1)[0][1]
    return [
        macro
        for macro, score in macro_scores.most_common(2)
        if score >= 0.25 * top_score
    ]


def classify_release_kind(primary: str | None, secondary: list[str]) -> str:
    sec = {s.lower() for s in secondary}
    if "live" in sec:
        return "Live"
    if "compilation" in sec:
        return "Compilation"
    if "soundtrack" in sec:
        return "Soundtrack"
    if (primary or "").lower() == "album":
        return "Studio Album"
    if (primary or "").lower() in {"single", "ep"}:
        return "Single / EP"
    return primary or "Other"


def main() -> None:
    if not CACHE_DB.exists():
        raise FileNotFoundError(f"Missing cache DB: {CACHE_DB}")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    manifest = json.loads(MANIFEST_PATH.read_text()) if MANIFEST_PATH.exists() else {}
    core_band_ids = set(manifest.get("band_ids", []))

    conn = sqlite3.connect(f"file:{CACHE_DB}?mode=ro", uri=True)
    rows = conn.execute("SELECT cache_key, payload FROM http_cache").fetchall()
    conn.close()

    artists: dict[str, dict[str, Any]] = {}
    release_groups: dict[str, dict[str, Any]] = {}
    releases: dict[str, dict[str, Any]] = {}
    recordings: dict[str, dict[str, Any]] = {}
    band_memberships: list[dict[str, Any]] = []
    aaron_direct_rec_ids: set[str] = set()

    def upsert_artist(a: dict[str, Any] | None) -> str | None:
        if not a or not a.get("id"):
            return None
        aid = a["id"]
        existing = artists.get(aid)
        if existing is None:
            artists[aid] = {
                "id": aid,
                "name": a.get("name") or "Unknown",
                "type": a.get("type") or "Unknown",
                "country": a.get("country") or "",
                "disambiguation": a.get("disambiguation") or "",
                "genres": Counter(),
                "is_core_band": aid in core_band_ids,
            }
        else:
            if a.get("name") and existing["name"] == "Unknown":
                existing["name"] = a["name"]
            if a.get("type") and existing["type"] == "Unknown":
                existing["type"] = a["type"]
            if a.get("country") and not existing["country"]:
                existing["country"] = a["country"]
        for g in a.get("genres", []):
            if g.get("name"):
                artists[aid]["genres"][g["name"].lower()] += max(1, int(g.get("count") or 1))
        return aid

    def upsert_rg(rg: dict[str, Any] | None) -> str | None:
        if not rg or not rg.get("id"):
            return None
        rg_id = rg["id"]
        existing = release_groups.get(rg_id)
        if existing is None:
            release_groups[rg_id] = {
                "id": rg_id,
                "title": rg.get("title") or "Untitled",
                "primary_type": rg.get("primary-type") or "",
                "secondary_types": list(rg.get("secondary-types") or []),
                "first_release_date": rg.get("first-release-date") or "",
                "genres": Counter(),
                "primary_artists": [],
            }
        else:
            if rg.get("first-release-date") and (
                not existing["first_release_date"]
                or rg["first-release-date"] < existing["first_release_date"]
            ):
                existing["first_release_date"] = rg["first-release-date"]
            if rg.get("primary-type") and not existing["primary_type"]:
                existing["primary_type"] = rg["primary-type"]
            if rg.get("secondary-types") and not existing["secondary_types"]:
                existing["secondary_types"] = list(rg["secondary-types"])
        for g in rg.get("genres", []):
            if g.get("name"):
                release_groups[rg_id]["genres"][g["name"].lower()] += max(1, int(g.get("count") or 1))
        for t in rg.get("tags", []):
            if t.get("name") and map_macro_genres([t["name"]]):
                release_groups[rg_id]["genres"][t["name"].lower()] += max(1, int(t.get("count") or 1))
        for ac in rg.get("artist-credit", []):
            aid = upsert_artist(ac.get("artist"))
            if aid and aid not in release_groups[rg_id]["primary_artists"]:
                release_groups[rg_id]["primary_artists"].append(aid)
        return rg_id

    def merge_recording(rec: dict[str, Any], rel_id: str | None = None, rg_id: str | None = None) -> None:
        rid = rec.get("id")
        if not rid:
            return
        entry = recordings.setdefault(
            rid,
            {
                "id": rid,
                "title": rec.get("title") or "Untitled",
                "first_release_date": rec.get("first-release-date") or "",
                "genres": Counter(),
                "release_ids": set(),
                "rg_ids": set(),
                "credits": [],  # list of (artist_id, raw_role, role_bucket, detail)
            },
        )
        if rec.get("first-release-date") and (
            not entry["first_release_date"]
            or rec["first-release-date"] < entry["first_release_date"]
        ):
            entry["first_release_date"] = rec["first-release-date"]

        for g in rec.get("genres", []):
            if g.get("name"):
                entry["genres"][g["name"].lower()] += max(1, int(g.get("count") or 1))
        for t in rec.get("tags", []):
            if t.get("name") and map_macro_genres([t["name"]]):
                entry["genres"][t["name"].lower()] += max(1, int(t.get("count") or 1))

        if rel_id:
            entry["release_ids"].add(rel_id)
        if rg_id:
            entry["rg_ids"].add(rg_id)

        for r in rec.get("releases", []):
            if r.get("id"):
                entry["release_ids"].add(r["id"])
                releases.setdefault(
                    r["id"],
                    {
                        "id": r["id"],
                        "title": r.get("title") or "",
                        "date": r.get("date") or "",
                        "status": r.get("status") or "",
                        "rg_id": (r.get("release-group") or {}).get("id"),
                        "credits": [],
                    },
                )

        for ac in rec.get("artist-credit", []):
            aid = upsert_artist(ac.get("artist"))
            if aid:
                entry["credits"].append((aid, "primary", "primary", ""))

        for rel_item in rec.get("relations", []):
            if rel_item.get("target-type") != "artist":
                continue
            raw_type = (rel_item.get("type") or "").lower()
            if raw_type in IGNORED_REL_TYPES:
                continue
            bucket = ROLE_MAP.get(raw_type)
            if not bucket:
                continue
            aid = upsert_artist(rel_item.get("artist"))
            if aid:
                attrs = ", ".join(rel_item.get("attributes") or [])
                entry["credits"].append((aid, raw_type, bucket, attrs))

    # Pass 1: parse all cached JSON payloads
    for key, payload in rows:
        data = json.loads(payload)

        if key.startswith("artist/") and "relations" in data:
            entity_id = data.get("id")
            upsert_artist(data)
            for rel_item in data.get("relations", []):
                ttype = rel_item.get("target-type")
                if ttype == "recording" and entity_id == AARON_MBID:
                    rec = rel_item.get("recording") or {}
                    if rec.get("id"):
                        aaron_direct_rec_ids.add(rec["id"])
                        raw_type = (rel_item.get("type") or "").lower()
                        bucket = ROLE_MAP.get(raw_type)
                        merge_recording(rec)
                        if bucket and raw_type not in IGNORED_REL_TYPES:
                            attrs = ", ".join(rel_item.get("attributes") or [])
                            recordings[rec["id"]]["credits"].append(
                                (AARON_MBID, raw_type, bucket, attrs)
                            )
                elif ttype == "artist" and rel_item.get("type") == "member of band":
                    other = rel_item.get("artist") or {}
                    other_id = upsert_artist(other)
                    if not other_id:
                        continue
                    # Normalize direction: person -> band
                    if entity_id in core_band_ids:
                        person_id, band_id = other_id, entity_id
                    elif other_id in core_band_ids:
                        person_id, band_id = entity_id, other_id
                    else:
                        continue
                    band_memberships.append(
                        {
                            "person_id": person_id,
                            "band_id": band_id,
                            "begin_year": parse_year(rel_item.get("begin")),
                            "end_year": parse_year(rel_item.get("end")),
                        }
                    )

        elif key.startswith("release-group?"):
            for rg in data.get("release-groups", []):
                upsert_rg(rg)

        elif key.startswith("release-group/"):
            upsert_rg(data)

        elif key.startswith("release?") or key.startswith("release/"):
            rel_list = data.get("releases", [data]) if "releases" in data else [data]
            for rel in rel_list:
                rel_id = rel.get("id")
                if not rel_id:
                    continue
                rg_id = upsert_rg(rel.get("release-group"))
                rel_entry = releases.setdefault(
                    rel_id,
                    {
                        "id": rel_id,
                        "title": rel.get("title") or "",
                        "date": rel.get("date") or "",
                        "status": rel.get("status") or "",
                        "rg_id": rg_id,
                        "credits": [],
                    },
                )
                if rg_id and not rel_entry["rg_id"]:
                    rel_entry["rg_id"] = rg_id
                if rel.get("date") and (not rel_entry["date"] or rel["date"] < rel_entry["date"]):
                    rel_entry["date"] = rel["date"]
                for rel_item in rel.get("relations", []):
                    if rel_item.get("target-type") != "artist":
                        continue
                    raw_type = (rel_item.get("type") or "").lower()
                    bucket = ROLE_MAP.get(raw_type)
                    if not bucket or raw_type in IGNORED_REL_TYPES:
                        continue
                    aid = upsert_artist(rel_item.get("artist"))
                    if aid:
                        attrs = ", ".join(rel_item.get("attributes") or [])
                        rel_entry["credits"].append((aid, raw_type, bucket, attrs))
                for medium in rel.get("media", []):
                    for track in medium.get("tracks", []):
                        rec = track.get("recording")
                        if rec:
                            merge_recording(rec, rel_id=rel_id, rg_id=rg_id)

        elif key.startswith("recording/"):
            merge_recording(data)

    # Link recordings to their earliest canonical release-group
    work_rows: list[dict[str, Any]] = []
    credit_rows: list[dict[str, Any]] = []
    seen_credits: set[tuple[str, str, str, str]] = set()

    def pick_best_rg(rec: dict[str, Any]) -> str | None:
        candidate_rgs: set[str] = set(rec["rg_ids"])
        for rel_id in rec["release_ids"]:
            rel = releases.get(rel_id)
            if rel and rel.get("rg_id"):
                candidate_rgs.add(rel["rg_id"])
        if not candidate_rgs:
            return None

        def rg_sort_key(rg_id: str) -> tuple[int, int, str]:
            rg = release_groups.get(rg_id, {})
            sec = {s.lower() for s in rg.get("secondary_types", [])}
            is_comp = 1 if "compilation" in sec else 0
            is_live = 1 if "live" in sec else 0
            yr = parse_year(rg.get("first_release_date")) or 9999
            return (is_comp, is_live, f"{yr:04d}-{rg_id}")

        return min(candidate_rgs, key=rg_sort_key)

    # Build canonical Work nodes at Recording level (linked to Release Group metadata)
    for rid, rec in recordings.items():
        rg_id = pick_best_rg(rec)
        rg = release_groups.get(rg_id) if rg_id else None

        year = None
        if rg:
            year = parse_year(rg.get("first_release_date"))
        if year is None:
            year = parse_year(rec.get("first_release_date"))
        if year is None:
            rel_years = [
                parse_year(releases[rel_id].get("date"))
                for rel_id in rec["release_ids"]
                if rel_id in releases
            ]
            rel_years = [y for y in rel_years if y is not None]
            year = min(rel_years) if rel_years else None

        combined_genres: Counter = Counter()
        if rg:
            combined_genres.update(rg["genres"])
        combined_genres.update(rec["genres"])
        raw_genre_list = [g for g, _ in combined_genres.most_common(8)]
        macro_genres = map_macro_genres(combined_genres)

        release_kind = (
            classify_release_kind(rg.get("primary_type"), rg.get("secondary_types", []))
            if rg
            else "Other"
        )
        rg_title_l = (rg["title"] if rg else rec["title"]).lower()
        if release_kind == "Other" and ("live from" in rg_title_l or "live at" in rg_title_l):
            release_kind = "Live"
        if not macro_genres and (
            "motion picture score" in rg_title_l
            or any(s in rg_title_l for s in ("cyrano:", "dandelion (original motion picture", "transpecos"))
        ):
            macro_genres = ["Classical & Score"]

        work_id = f"rec:{rid}"
        work_rows.append(
            {
                "work_id": work_id,
                "recording_id": rid,
                "title": rec["title"],
                "rg_id": rg_id or "",
                "rg_title": rg["title"] if rg else rec["title"],
                "release_kind": release_kind,
                "year": year,
                "aaron_direct": rid in aaron_direct_rec_ids,
                "raw_genres": raw_genre_list,
                "macro_genres": macro_genres if macro_genres else ["Uncategorized"],
            }
        )

        # Combine recording credits + canonical release-level credits if any
        all_credits = list(rec["credits"])
        for rel_id in rec["release_ids"]:
            rel = releases.get(rel_id)
            if rel and rel.get("rg_id") == rg_id:
                all_credits.extend(rel.get("credits", []))

        # Propagate core band memberships when a core band is primary on the recording
        primary_ids_on_rec = {
            aid for aid, _, bucket, _ in all_credits if bucket == "primary" and aid in core_band_ids
        }
        for band_id in primary_ids_on_rec:
            for bm in band_memberships:
                if bm["band_id"] != band_id:
                    continue
                b_yr, e_yr = bm["begin_year"], bm["end_year"]
                if year is not None:
                    if b_yr is not None and year < b_yr:
                        continue
                    if e_yr is not None and year > e_yr:
                        continue
                all_credits.append((bm["person_id"], "member of band", "band_member", artists[band_id]["name"]))

        for aid, raw_role, bucket, detail in all_credits:
            sig = (aid, work_id, bucket, raw_role)
            if sig in seen_credits:
                continue
            seen_credits.add(sig)
            credit_rows.append(
                {
                    "artist_id": aid,
                    "work_id": work_id,
                    "role_bucket": bucket,
                    "raw_role": raw_role,
                    "detail": detail,
                    "year": year,
                }
            )

    # Filter out recordings where Aaron is not involved AND not a core band recording?
    # Actually every recording came from Aaron's recording-rels or Aaron/core-band discographies.
    # Let's keep works that have >= 2 distinct artists (or Aaron + >=1 artist) so every work contributes edges,
    # while keeping full artist nodes for everyone referenced in credits or band memberships.
    artists_in_credits = {c["artist_id"] for c in credit_rows}
    for bm in band_memberships:
        artists_in_credits.add(bm["person_id"])
        artists_in_credits.add(bm["band_id"])

    # Infer artist macro-genres from the works they appear on if artist lacks direct genres
    artist_work_genres: dict[str, Counter] = defaultdict(Counter)
    primary_artist_genres: dict[str, Counter] = defaultdict(Counter)
    work_lookup = {w["work_id"]: w for w in work_rows}
    for c in credit_rows:
        w = work_lookup[c["work_id"]]
        for mg in w["macro_genres"]:
            if mg != "Uncategorized":
                artist_work_genres[c["artist_id"]][mg] += 1
                if c["role_bucket"] == "primary":
                    primary_artist_genres[c["artist_id"]][mg] += 1

    # Propagate primary-artist macro-genres to any remaining Uncategorized works
    work_primaries: dict[str, list[str]] = defaultdict(list)
    for c in credit_rows:
        if c["role_bucket"] == "primary":
            work_primaries[c["work_id"]].append(c["artist_id"])

    for w in work_rows:
        if w["macro_genres"] == ["Uncategorized"]:
            inferred: Counter = Counter()
            primaries = work_primaries.get(w["work_id"], [])
            non_aaron_primaries = [p for p in primaries if p != AARON_MBID]
            target_primaries = non_aaron_primaries if non_aaron_primaries else primaries
            for paid in target_primaries:
                ag = map_macro_genres([g for g, _ in artists[paid]["genres"].most_common(6)])
                for g in ag:
                    inferred[g] += 3
                inferred.update(primary_artist_genres.get(paid, {}))
            if inferred:
                w["macro_genres"] = [g for g, _ in inferred.most_common(2)]

    # Recompute artist_work_genres after work genre inference so non-primary collaborators inherit them
    artist_work_genres = defaultdict(Counter)
    for c in credit_rows:
        w = work_lookup[c["work_id"]]
        for mg in w["macro_genres"]:
            if mg != "Uncategorized":
                artist_work_genres[c["artist_id"]][mg] += 1

    artist_rows: list[dict[str, Any]] = []
    for aid in sorted(artists_in_credits):
        a = artists[aid]
        raw_ag = [g for g, _ in a["genres"].most_common(6)]
        macro_ag = map_macro_genres(a["genres"])
        if not macro_ag and artist_work_genres[aid]:
            macro_ag = [g for g, _ in artist_work_genres[aid].most_common(2)]
        artist_rows.append(
            {
                "artist_id": aid,
                "name": a["name"],
                "artist_type": a["type"],
                "country": a["country"],
                "disambiguation": a["disambiguation"],
                "is_aaron": aid == AARON_MBID,
                "is_core_band": a["is_core_band"],
                "raw_genres": raw_ag,
                "macro_genres": macro_ag if macro_ag else ["Uncategorized"],
            }
        )

    # Save CSVs for pandas/notebook inspection
    pd.DataFrame(artist_rows).to_csv(OUT_DIR / "artists.csv", index=False)
    pd.DataFrame(work_rows).to_csv(OUT_DIR / "works.csv", index=False)
    pd.DataFrame(credit_rows).to_csv(OUT_DIR / "credits.csv", index=False)
    pd.DataFrame(band_memberships).drop_duplicates().to_csv(
        OUT_DIR / "band_memberships.csv", index=False
    )

    # Save complete bundle JSON
    bundle = {
        "aaron_id": AARON_MBID,
        "artists": artist_rows,
        "works": work_rows,
        "credits": credit_rows,
        "band_memberships": pd.DataFrame(band_memberships)
        .drop_duplicates()
        .to_dict(orient="records")
        if band_memberships
        else [],
    }
    (OUT_DIR / "graph_bundle.json").write_text(json.dumps(bundle))
    app_data_path = PROJECT_ROOT / "app" / "graph_data.js"
    app_data_path.parent.mkdir(parents=True, exist_ok=True)
    app_data_path.write_text("window.GRAPH_BUNDLE = " + json.dumps(bundle) + ";\n")

    # Summary stats
    years = [w["year"] for w in work_rows if w["year"] is not None]
    role_counts = Counter(c["role_bucket"] for c in credit_rows)
    macro_counts = Counter(mg for w in work_rows for mg in w["macro_genres"])
    print(f"Artists: {len(artist_rows)}")
    print(f"Works (recordings): {len(work_rows)} (with year: {len(years)}, range: {min(years)}-{max(years)})")
    print(f"Bipartite credits: {len(credit_rows)}")
    print(f"Band memberships: {len(bundle['band_memberships'])}")
    print("Role buckets:", dict(role_counts.most_common()))
    print("Work macro-genres:", dict(macro_counts.most_common()))


if __name__ == "__main__":
    main()
