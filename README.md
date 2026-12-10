# C9-RiftFearless v2 — Bo5 Fearless Draft MCTS, Live GRID Streaming & JetBrains MCP War-Room

**Competition**: Cloud9 × JetBrains *"Sky's The Limit"* Hackathon 2026 (`$25,000` USD Cash Pool)  
**Primary Track**: Category 2 — *League of Legends Macro Scouting & Draft Management System* (`$6,000` 1st + GDC trip / `$2,000` runner-up)  
**Bonus Track**: *Best AI-Powered Workflow Story* (`$1,000` Cash Bonus — PyCharm `.idea/`, `.junie/guidelines.md` & Native 7-Tool JetBrains MCP Server)

> **1080p Narrated Demo Video**: [Watch C9-RiftFearless v2.1 on YouTube](https://www.youtube.com/watch?v=6LLtXYYRKxI) · **Methodology Write-Up**: [METHODOLOGY.md](METHODOLOGY.md) · **AI Workflow Story (`$1,000` Bonus)**: [AI_SHOWCASE.md](AI_SHOWCASE.md) · **License**: [MIT LICENSE](LICENSE) · **Static GitHub Pages Demo**: [`docs/index.html`](docs/index.html)

---

## Why C9-RiftFearless v2 Wins in 2025–2026 Pro Fearless Draft

Under pro **Fearless Draft** rules (Bo3 / Bo5), every champion picked by either team in Games `1..(g-1)` enters the permanent **Series Graveyard** (`10` locked in G2, `20` in G3, `30` in G4, `40` in G5 — requiring up to **60 distinct champions** across a single Bo5!). Greedy single-game draft calculators ignore cross-game champion-pool exhaustion and break on 2026 **First-Selection** (`RED` First Pick) rules.

`C9-RiftFearless v2` optimizes the coupled series-horizon objective across all 5 games:

$$\text{SeriesEV}(a \mid s_t, \mathcal{G}_g) = P_{\text{MCTS}}(\text{Win}_g \mid s_t \oplus a) + \Delta_{\text{Counter/Synergy}}(a \mid s_t) + \gamma(g, G)\cdot\text{OpponentPoolPinch}\Delta(a \mid \mathcal{G}_g) + \beta H_{\text{Flex}}(a)$$

### Key Capabilities
1. **Official GRID Streaming, Category 2 Macro Scouting & Strict Causal Backtesting ([`grid_adapter.py`](grid_adapter.py))**:
   - Reads directly from an **external** clone of `cloud9esports/stl-hackathon-2026-grid-starter` via `STL_DATA_DIR` (default `../stl-hackathon-2026-grid-starter`) — **ZERO raw or derived GRID data is ever copied or committed into this repository**.
   - Streams `.jsonl.zst` line-by-line (Python 3.14 `compression.zstd` → `zstandard` → `zstd -dc` pipe with automatic `/opt/homebrew/bin/zstd` & `/usr/local/bin/zstd` fallback for Python 3.11–3.13), enforces `session_valid == True` & `finished == True`, handles multi-session feeds (`2885343`) & `series-!started-game` rollbacks, and falls back gracefully to deterministic pro-meta presets when `STL_DATA_DIR` is absent.
   - Extracts real **Category 2 Macro Scouting KPIs** from `.jsonl.zst` + `meta/games.csv`: **Dragons (1st Drake %), Voidgrubs, Rift Herald, Baron, First Tower %, First Blood %, Blue vs Red side win-rates, Deep-Fearless (G3–G5) resilience, average game duration, gold/vision tempo, and Objective Control Differential**.
   - Enforces strict causal temporal cutoffs (`exclude_series_id` & `started_at < series_start`) with **zero target-series or future leakage**, validated via a full **728-series (`1,697`-game) chronological walk-forward out-of-sample benchmark** (`64.69%` post-warmup OOS accuracy / `0.2257` Brier / `0.6427` LogLoss vs `52.28%` / `0.2499` / `0.6930` causal side baseline).
2. **Full 5-Game Bo5 Fearless PUCT/UCB1 MCTS + 2026 First-Selection Engine ([`fearless_engine.py`](fearless_engine.py))**:
   - **72-champion pro meta pool** + explicit role/archetype coverage for all **155/155 GRID LoL champions** with canonical Riot/GRID name normalization (`K'Sante`, `Renata Glasc`, `Xin Zhao`, `Swain`, `Yunara`, `Zaahen`, `Locke`).
   - Runs genuine lightweight **multi-ply alternating-side PUCT/UCB1 tree search** (Selection → Expansion → Simulation → Backpropagation), **50+ asymmetric pro counters**, **35+ pairwise synergies**, calibrated `tanh` + temperature scaling, **90% CI Win-Rate Evolution Curves**, and per-role **Opponent Fearless Pinch Cliff Radar**.
3. **Native JetBrains PyCharm & Junie MCP Server ([`jetbrains_mcp_server.py`](jetbrains_mcp_server.py))**:
   - Zero-dependency JSON-RPC 2.0 `stdio` MCP server (`protocolVersion: "2024-11-05"`) exposing **7 tools** (`c9_fearless_recommend`, `c9_fearless_winrate_curve`, `c9_grid_scout_team`, `c9_grid_macro_scouting`, `c9_grid_replay_series`, `c9_grid_causal_backtest`, `c9_fearless_ingest_grid_scouting`) and **2 resources** (`riftfearless://grid-status`, `riftfearless://methodology`).
   - Ships with committed [`.idea/runConfigurations/`](.idea/runConfigurations/) (Pytest, MCP Server, War-Room Server) and [`.junie/guidelines.md`](.junie/guidelines.md).
4. **Dual-Mode Interactive Coach War-Room ([`web/index.html`](web/index.html) / [`docs/index.html`](docs/index.html) + [`warroom_server.py`](warroom_server.py))**:
   - Automatically wires live `/api/recommend` (real Python PUCT MCTS), `/api/winrate-curve`, `/api/grid/macro`, `/api/grid/backtest`, and a **Live Multi-Series GRID Picker** (`/api/grid/series`) when `warroom_server.py` is running, with seamless standalone fallback on GitHub Pages (`docs/index.html`).

---

## Quickstart (Works With or Without External GRID Data)

### 1. Optional: Mount Official GRID Starter Data OUTSIDE This Repo
> **GRID License Rule**: Never clone or copy `stl-hackathon-2026-grid-starter` inside this project directory! Place it alongside this folder:

```bash
# From parent directory containing cloud9-riftfearless-v2/
git clone --filter=blob:none --sparse https://github.com/cloud9esports/stl-hackathon-2026-grid-starter.git
cd stl-hackathon-2026-grid-starter
git sparse-checkout set meta lol/series.csv lol/events_2953533_grid.jsonl.zst
```

If you skip this step, `C9-RiftFearless v2` automatically runs in **Built-In Pro-Meta Fallback Mode** so every test, MCP tool, and UI feature works out of the box!

### 2. Run Automated Test Suite (`pytest`)
```bash
pytest -v tests/
```

### 3. Launch Interactive War-Room UI (Live GRID API + Static Web)
```bash
# Recommended: serves web/ + live /api/grid/* and /api/recommend endpoints
STL_DATA_DIR=../stl-hackathon-2026-grid-starter python3 warroom_server.py --port 8090
# Open http://127.0.0.1:8090
```

### 4. Connect to JetBrains PyCharm / IntelliJ AI Assistant & Junie (MCP)
In **Settings → Tools → AI Assistant → Model Context Protocol (MCP)**, add:
- **Command**: `python3`
- **Arguments**: `jetbrains_mcp_server.py`
- **Working Directory**: `<path-to-cloud9-riftfearless-v2>`
- **Environment**: `STL_DATA_DIR=../stl-hackathon-2026-grid-starter`

---

## Repository Layout

```text
cloud9-riftfearless-v2/
├── .idea/runConfigurations/   # Shared PyCharm configs (Pytest, MCP Server, War-Room)
├── .junie/guidelines.md       # JetBrains Junie / Air agent guardrails & MCP spec
├── fearless_engine.py         # 72-champ (+155 GRID) Bo5 PUCT/UCB1 MCTS, Counter-Matrix & Pinch Cliff engine
├── grid_adapter.py            # Read-only external STL_DATA_DIR streaming, Macro KPIs & 728-series OOS backtest
├── jetbrains_mcp_server.py    # Zero-dependency JSON-RPC 2.0 stdio MCP server (7 tools, 2 resources)
├── warroom_server.py          # Zero-dependency local HTTP + live GRID/PUCT/Macro JSON API server
├── web/index.html             # Interactive War-Room UI (live API + Macro Dashboard + standalone fallback)
├── docs/index.html            # GitHub Pages byte-identical mirror of web/index.html
├── tests/                     # 22 pytest unit, PUCT MCTS, causal anti-leakage, MCP & zero-GRID-leak tests
├── deliverables/              # Narrated 1080p live demo video (~2m15s MP4) & Devpost submission copy
├── METHODOLOGY.md             # Formal math, GRID streaming & real-series validation write-up
├── AI_SHOWCASE.md             # $1,000 Bonus Prize: Best AI-Powered Workflow Story
└── LICENSE                    # MIT License (original code only; external GRID data excluded)
```
