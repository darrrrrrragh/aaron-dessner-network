"""Stage 1: Ingest Aaron Dessner's MusicBrainz ego network into local SQLite cache.

This script is idempotent: every MusicBrainz response is stored in
data/mb_cache.sqlite, so re-running it skips cached calls and only fetches
missing entities.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from mb_cache import MusicBrainzClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CACHE_DB = PROJECT_ROOT / "data" / "mb_cache.sqlite"
EXPORT_INDEX = PROJECT_ROOT / "data" / "ingest_manifest.json"
AARON_MBID = "1890e726-4817-42f4-92e7-ca78bef6692a"


def pick_canonical_release(releases: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Choose the earliest official (or earliest available) release for a recording."""
    if not releases:
        return None

    def sort_key(rel: dict[str, Any]) -> tuple[int, str, str]:
        status = (rel.get("status") or "").lower()
        is_non_official = 0 if status == "official" else 1
        date = rel.get("date") or "9999-99-99"
        if len(date) == 4:
            date = f"{date}-99-99"
        elif len(date) == 7:
            date = f"{date}-99"
        return (is_non_official, date, rel.get("id", ""))

    return min(releases, key=sort_key)


def main() -> None:
    with MusicBrainzClient(CACHE_DB) as mb:
        print("1/6 Loading Aaron Dessner artist & relationship records...")
        aaron_base = mb.get(
            f"artist/{AARON_MBID}",
            {"inc": "artist-rels genres tags url-rels"},
        )
        aaron_rels = list(aaron_base.get("relations", []))
        for inc in ("recording-rels", "release-rels", "work-rels"):
            part = mb.get(f"artist/{AARON_MBID}", {"inc": inc})
            aaron_rels.extend(part.get("relations", []))

        band_ids = sorted(
            {
                r["artist"]["id"]
                for r in aaron_rels
                if r.get("target-type") == "artist"
                and r.get("type") == "member of band"
                and r.get("artist", {}).get("id")
            }
        )
        print(f"    Found {len(band_ids)} bands.")

        print("2/6 Fetching band artist metadata & member relationships...")
        band_artists: dict[str, dict[str, Any]] = {}
        for bid in band_ids:
            band_artists[bid] = mb.get(
                f"artist/{bid}", {"inc": "artist-rels genres tags url-rels"}
            )

        print("3/6 Browsing release-groups & releases for Aaron + his bands...")
        covered_recording_ids: set[str] = set()
        covered_release_ids: set[str] = set()
        covered_rg_ids: set[str] = set()
        core_artist_ids = [AARON_MBID] + band_ids

        for aid in core_artist_ids:
            rgs = mb.browse_all("release-group", "artist", aid, inc="genres tags")
            for rg in rgs:
                covered_rg_ids.add(rg["id"])

            releases = mb.browse_all(
                "release",
                "artist",
                aid,
                inc="recordings recording-level-rels artist-credits artist-rels release-groups genres tags",
                limit=50,
            )
            for rel in releases:
                covered_release_ids.add(rel["id"])
                rg = rel.get("release-group")
                if rg and rg.get("id"):
                    covered_rg_ids.add(rg["id"])
                for medium in rel.get("media", []):
                    for track in medium.get("tracks", []):
                        rec = track.get("recording")
                        if rec and rec.get("id"):
                            covered_recording_ids.add(rec["id"])

        print(
            f"    Covered from core discographies: "
            f"{len(covered_rg_ids)} release-groups, "
            f"{len(covered_release_ids)} releases, "
            f"{len(covered_recording_ids)} recordings."
        )

        # Direct recording-rels on Aaron's profile that are outside his core bands
        direct_rec_ids = sorted(
            {
                r["recording"]["id"]
                for r in aaron_rels
                if r.get("target-type") == "recording" and r.get("recording", {}).get("id")
            }
        )
        external_rec_ids = [rid for rid in direct_rec_ids if rid not in covered_recording_ids]
        print(
            f"4/6 Fetching {len(external_rec_ids)} external recordings "
            f"(out of {len(direct_rec_ids)} total Aaron recording-rels)..."
        )

        candidate_release_ids: set[str] = set()
        collab_artist_ids: set[str] = set()

        for idx, rid in enumerate(external_rec_ids, 1):
            rec = mb.get(
                f"recording/{rid}",
                {"inc": "artist-credits artist-rels releases genres tags"},
            )
            for ac in rec.get("artist-credit", []):
                if ac.get("artist", {}).get("id"):
                    collab_artist_ids.add(ac["artist"]["id"])
            for rel_item in rec.get("relations", []):
                if rel_item.get("target-type") == "artist" and rel_item.get("artist", {}).get("id"):
                    collab_artist_ids.add(rel_item["artist"]["id"])

            canon_rel = pick_canonical_release(rec.get("releases", []))
            if canon_rel and canon_rel.get("id"):
                if canon_rel["id"] not in covered_release_ids:
                    candidate_release_ids.add(canon_rel["id"])

            if idx % 25 == 0 or idx == len(external_rec_ids):
                print(f"    Recordings fetched: {idx}/{len(external_rec_ids)}")

        # Also include Aaron's direct release-rels
        for r in aaron_rels:
            if r.get("target-type") == "release" and r.get("release", {}).get("id"):
                rel_id = r["release"]["id"]
                if rel_id not in covered_release_ids:
                    candidate_release_ids.add(rel_id)

        sorted_rel_ids = sorted(candidate_release_ids)
        print(f"5/6 Fetching {len(sorted_rel_ids)} canonical external releases for release-group & genre metadata...")
        external_rg_ids: set[str] = set()
        for idx, rel_id in enumerate(sorted_rel_ids, 1):
            rel = mb.get(
                f"release/{rel_id}",
                {"inc": "artist-credits artist-rels release-groups genres tags"},
            )
            rg = rel.get("release-group")
            if rg and rg.get("id") and rg["id"] not in covered_rg_ids:
                external_rg_ids.add(rg["id"])
            for ac in rel.get("artist-credit", []):
                if ac.get("artist", {}).get("id"):
                    collab_artist_ids.add(ac["artist"]["id"])
            for rel_item in rel.get("relations", []):
                if rel_item.get("target-type") == "artist" and rel_item.get("artist", {}).get("id"):
                    collab_artist_ids.add(rel_item["artist"]["id"])
            if idx % 25 == 0 or idx == len(sorted_rel_ids):
                print(f"    Releases fetched: {idx}/{len(sorted_rel_ids)}")

        sorted_rg_ids = sorted(external_rg_ids)
        print(f"6/6 Fetching {len(sorted_rg_ids)} external release-groups (for genres & original dates)...")
        for idx, rg_id in enumerate(sorted_rg_ids, 1):
            mb.get(f"release-group/{rg_id}", {"inc": "artist-credits genres tags"})
            if idx % 25 == 0 or idx == len(sorted_rg_ids):
                print(f"    Release-groups fetched: {idx}/{len(sorted_rg_ids)}")

        # Also collect collaborator IDs from core releases so we can enrich genres/types
        manifest = {
            "aaron_mbid": AARON_MBID,
            "band_ids": band_ids,
            "external_recording_ids": external_rec_ids,
            "external_release_ids": sorted_rel_ids,
            "external_release_group_ids": sorted_rg_ids,
            "initial_collaborator_count": len(collab_artist_ids),
        }
        EXPORT_INDEX.parent.mkdir(parents=True, exist_ok=True)
        EXPORT_INDEX.write_text(json.dumps(manifest, indent=2))
        print("\nIngestion complete! Manifest written to:", EXPORT_INDEX)
        print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
