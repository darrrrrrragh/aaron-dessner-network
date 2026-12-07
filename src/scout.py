"""Scout script to locate Aaron Dessner in MusicBrainz and measure credit volume."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from mb_cache import MusicBrainzClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CACHE_DB = PROJECT_ROOT / "data" / "mb_cache.sqlite"


def main() -> None:
    with MusicBrainzClient(CACHE_DB) as mb:
        search = mb.get("artist", {"query": 'artist:"Aaron Dessner"', "limit": 5})
        candidates = search.get("artists", [])
        if not candidates:
            raise RuntimeError("No MusicBrainz artist match found for Aaron Dessner")

        aaron_basic = candidates[0]
        mbid = aaron_basic["id"]
        print(
            f"Matched: {aaron_basic.get('name')} ({mbid}) | "
            f"type={aaron_basic.get('type')} | disambig={aaron_basic.get('disambiguation', '')}"
        )

        aaron_base = mb.get(
            f"artist/{mbid}",
            {"inc": "artist-rels genres tags url-rels"},
        )
        rels = list(aaron_base.get("relations", []))
        for extra_inc in ("recording-rels", "release-rels", "release-group-rels", "work-rels"):
            part = mb.get(f"artist/{mbid}", {"inc": extra_inc})
            rels.extend(part.get("relations", []))
        by_target = Counter(r.get("target-type") for r in rels)
        by_type = Counter((r.get("target-type"), r.get("type")) for r in rels)

        print("\nDirect relationships on Aaron Dessner's artist entity:")
        for target_type, cnt in sorted(by_target.items()):
            print(f"  target={target_type}: {cnt}")

        print("\nTop relationship types:")
        for (target_type, rel_type), cnt in by_type.most_common(20):
            print(f"  [{target_type}] {rel_type}: {cnt}")

        bands = [
            r["artist"]
            for r in rels
            if r.get("target-type") == "artist" and r.get("type") == "member of band"
        ]
        print(f"\nMember of bands ({len(bands)}):")
        for b in bands:
            rgs = mb.browse_all("release-group", "artist", b["id"], inc="genres+tags")
            recs = mb.get("recording", {"artist": b["id"], "limit": 1})
            print(
                f"  - {b['name']} ({b['id']}): "
                f"{len(rgs)} release-groups, {recs.get('recording-count', 0)} recordings"
            )

        own_rgs = mb.browse_all("release-group", "artist", mbid, inc="genres+tags")
        own_recs = mb.get("recording", {"artist": mbid, "limit": 1})
        print(
            f"\nDirect primary credits for Aaron Dessner: "
            f"{len(own_rgs)} release-groups, {own_recs.get('recording-count', 0)} recordings"
        )


if __name__ == "__main__":
    main()
