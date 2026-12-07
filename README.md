# Aaron Dessner Collaboration Network

An end-to-end data science pipeline and interactive network explorer mapping Aaron Dessner's musical collaborations across time, roles, and genres using MusicBrainz liner-note relationships.

## Live Interactive Explorer

> **[Launch Interactive Explorer](https://darrrrrrragh.github.io/aaron-dessner-network/)**

Once pushed to GitHub, [pages.yml](.github/workflows/pages.yml) automatically deploys the `app/` directory to GitHub Pages.
To enable it in your repository:
1. Go to **Settings → Pages**
2. Under **Build and deployment → Source**, select **GitHub Actions**
3. Push to `main` (or run the workflow manually from the **Actions** tab)

## Project Structure

- `src/mb_cache.py` — Rate-limited MusicBrainz WS/2 client backed by `data/mb_cache.sqlite` (1 req/sec + persistent response caching).
- `src/scout.py` — Discovery script measuring Aaron Dessner's relationship counts and band discographies.
- `src/ingest.py` — Stage 1 ingestion: pulls core bands, external recordings, canonical releases, and release-groups into SQLite.
- `src/build_graph.py` — Stage 2 cleaning & modeling: builds the normalized bipartite graph (`artists.csv`, `works.csv`, `credits.csv`, `band_memberships.csv`, `graph_bundle.json`, and `app/graph_data.js`).
- `src/analyze.py` — Stage 3 network science analysis: temporal era projections, Louvain clustering, and betweenness bridges (`data/processed/analysis_summary.json`).
- `notebooks/01_aaron_dessner_network.ipynb` — Exploratory notebook + `notebooks/era_genre_timeline.png`.
- `app/index.html` — Interactive D3.js network explorer with year-range slider, era presets, genre & role filters, timeline chart, and liner-note edge evidence drawer.

## Quickstart

1. **Rebuild graph & analysis offline (from cached MusicBrainz data):**
   ```bash
   python3 src/build_graph.py
   python3 src/analyze.py
   ```
2. **Open the Interactive Explorer:**
   - Open `app/index.html` directly in your browser (it loads `app/graph_data.js` offline), **or**
   - Serve locally:
     ```bash
     python3 -m http.server 8000
     # then visit http://localhost:8000/app/
     ```
3. **Refresh MusicBrainz data (optional):**
   ```bash
   python3 src/ingest.py
   ```
