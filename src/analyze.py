"""Stage 3: Temporal, role, and genre network analysis on the bipartite credit graph.

Projects the bipartite (Artist <-> Work) graph into weighted Artist-Artist
networks per era and computes centrality, community structure, and genre bridges.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from itertools import combinations
from pathlib import Path
from typing import Any

import networkx as nx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BUNDLE_PATH = PROJECT_ROOT / "data" / "processed" / "graph_bundle.json"
SUMMARY_OUT = PROJECT_ROOT / "data" / "processed" / "analysis_summary.json"

ERAS: list[tuple[str, int, int]] = [
    ("2000-2009 (Early The National)", 2000, 2009),
    ("2010-2016 (High Violet / Trouble Will Find Me / Indie Prod.)", 2010, 2016),
    ("2017-2019 (Sleep Well Beast / Big Red Machine)", 2017, 2019),
    ("2020-2026 (folklore / Pop & Film Scores)", 2020, 2026),
]

CREATIVE_ROLES = {"primary", "producer", "performer", "arranger", "writer", "band_member"}


def project_artist_graph(
    bundle: dict[str, Any],
    year_min: int | None = None,
    year_max: int | None = None,
    allowed_roles: set[str] | None = None,
    allowed_genres: set[str] | None = None,
    include_groups: bool = True,
    exclude_live_comp: bool = True,
) -> nx.Graph:
    """Filter the bipartite graph by time, role, and genre, then project to Artist-Artist."""
    artists = {a["artist_id"]: a for a in bundle["artists"]}
    works = {w["work_id"]: w for w in bundle["works"]}

    roles = allowed_roles if allowed_roles is not None else CREATIVE_ROLES

    # Group filtered artist participation per work
    work_participants: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for c in bundle["credits"]:
        if c["role_bucket"] not in roles:
            continue
        aid = c["artist_id"]
        a = artists.get(aid)
        if not a:
            continue
        if not include_groups and a["artist_type"] != "Person":
            continue

        w = works.get(c["work_id"])
        if not w:
            continue
        if exclude_live_comp and w["release_kind"] in {"Live", "Compilation"}:
            continue

        yr = w["year"]
        if year_min is not None and (yr is None or yr < year_min):
            continue
        if year_max is not None and (yr is None or yr > year_max):
            continue

        if allowed_genres:
            w_genres = set(w["macro_genres"])
            if not (w_genres & allowed_genres):
                continue

        work_participants[w["work_id"]][aid].add(c["role_bucket"])

    G = nx.Graph()
    edge_data: dict[tuple[str, str], dict[str, Any]] = {}

    for wid, part_map in work_participants.items():
        if len(part_map) < 2:
            continue
        w = works[wid]
        rg_key = w["rg_id"] or wid
        for u, v in combinations(sorted(part_map.keys()), 2):
            key = (u, v)
            rec = edge_data.get(key)
            if rec is None:
                rec = {
                    "track_count": 0,
                    "release_groups": set(),
                    "years": [],
                    "genres": Counter(),
                    "sample_works": [],
                }
                edge_data[key] = rec
            rec["track_count"] += 1
            rec["release_groups"].add(rg_key)
            if w["year"] is not None:
                rec["years"].append(w["year"])
            for g in w["macro_genres"]:
                if g != "Uncategorized":
                    rec["genres"][g] += 1
            if len(rec["sample_works"]) < 5 and w["rg_title"] not in rec["sample_works"]:
                rec["sample_works"].append(w["rg_title"])

    for (u, v), rec in edge_data.items():
        for node_id in (u, v):
            if node_id not in G:
                a = artists[node_id]
                G.add_node(
                    node_id,
                    name=a["name"],
                    artist_type=a["artist_type"],
                    macro_genres=a["macro_genres"],
                    is_aaron=a["is_aaron"],
                )
        # Weight balances distinct albums/projects with repeated tracks
        weight = len(rec["release_groups"]) + 0.25 * rec["track_count"]
        G.add_edge(
            u,
            v,
            weight=round(weight, 2),
            track_count=rec["track_count"],
            release_group_count=len(rec["release_groups"]),
            min_year=min(rec["years"]) if rec["years"] else None,
            max_year=max(rec["years"]) if rec["years"] else None,
            top_genre=rec["genres"].most_common(1)[0][0] if rec["genres"] else "Uncategorized",
            sample_works=rec["sample_works"],
        )

    return G


def main() -> None:
    bundle = json.loads(BUNDLE_PATH.read_text())
    aaron_id = bundle["aaron_id"]

    full_G = project_artist_graph(bundle, include_groups=False)
    print("=== Full Creative Collaboration Graph (People Only, Studio/Non-Comp) ===")
    print(f"Nodes (people): {full_G.number_of_nodes()} | Edges: {full_G.number_of_edges()}")

    if aaron_id in full_G:
        aaron_nbrs = sorted(
            full_G[aaron_id].items(),
            key=lambda kv: (kv[1]["release_group_count"], kv[1]["track_count"]),
            reverse=True,
        )
        print("\nTop 20 direct collaborators with Aaron Dessner (ranked by distinct projects + tracks):")
        for nbr_id, attrs in aaron_nbrs[:20]:
            name = full_G.nodes[nbr_id]["name"]
            print(
                f"  - {name:28s} | projects={attrs['release_group_count']:3d} "
                f"| tracks={attrs['track_count']:3d} | {attrs['min_year']}-{attrs['max_year']} "
                f"| genre={attrs['top_genre']}"
            )

    era_summaries = []
    print("\n=== Temporal Evolution Across Eras (People Only) ===")
    for label, y0, y1 in ERAS:
        G_era = project_artist_graph(bundle, year_min=y0, year_max=y1, include_groups=False)
        aaron_deg = G_era.degree(aaron_id) if aaron_id in G_era else 0
        top_nbrs = []
        if aaron_id in G_era:
            for nbr_id, attrs in sorted(
                G_era[aaron_id].items(),
                key=lambda kv: (kv[1]["release_group_count"], kv[1]["track_count"]),
                reverse=True,
            )[:8]:
                top_nbrs.append(
                    {
                        "name": G_era.nodes[nbr_id]["name"],
                        "projects": attrs["release_group_count"],
                        "tracks": attrs["track_count"],
                        "genre": attrs["top_genre"],
                    }
                )

        # Louvain communities on the era subgraph
        communities = (
            list(nx.community.louvain_communities(G_era, weight="weight", seed=42))
            if G_era.number_of_edges() > 0
            else []
        )
        genre_dist = Counter(
            d["top_genre"] for _, _, d in G_era.edges(data=True) if d["top_genre"] != "Uncategorized"
        )
        summary = {
            "era": label,
            "nodes": G_era.number_of_nodes(),
            "edges": G_era.number_of_edges(),
            "aaron_direct_collaborators": aaron_deg,
            "communities": len(communities),
            "top_edge_genres": dict(genre_dist.most_common(5)),
            "top_collaborators": top_nbrs,
        }
        era_summaries.append(summary)
        print(
            f"\n{label}: {summary['nodes']} people, {summary['edges']} edges, "
            f"{aaron_deg} direct Aaron collaborators, {len(communities)} Louvain clusters"
        )
        print("  Top edge genres:", summary["top_edge_genres"])
        print("  Top Aaron collaborators:", ", ".join(c["name"] for c in top_nbrs[:6]))

    # Compute betweenness on full people graph (excluding Aaron ego-star effect by inspecting non-Aaron bridges too)
    if full_G.number_of_nodes() > 2:
        betw = nx.betweenness_centrality(full_G, weight=None)
        non_aaron_bridges = [
            (full_G.nodes[nid]["name"], round(score, 4), full_G.degree(nid))
            for nid, score in sorted(betw.items(), key=lambda x: x[1], reverse=True)
            if nid != aaron_id
        ][:12]
        print("\nTop non-Aaron network bridges (betweenness centrality):")
        for name, score, deg in non_aaron_bridges:
            print(f"  - {name:28s} | betweenness={score:.4f} | degree={deg}")
    else:
        non_aaron_bridges = []

    out = {
        "full_people_nodes": full_G.number_of_nodes(),
        "full_people_edges": full_G.number_of_edges(),
        "eras": era_summaries,
        "top_bridges": [
            {"name": n, "betweenness": s, "degree": d} for n, s, d in non_aaron_bridges
        ],
    }
    SUMMARY_OUT.write_text(json.dumps(out, indent=2))
    print(f"\nSaved analysis summary to {SUMMARY_OUT}")


if __name__ == "__main__":
    main()
