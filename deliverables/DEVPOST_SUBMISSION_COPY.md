# Devpost Submission Copy — C9-RiftFearless v2

> **Hackathon**: Cloud9 × JetBrains — *"Sky's The Limit"* Hackathon 2026  
> **Primary Track**: Category 2 — *League of Legends Macro Scouting & Draft Management System* (`$6,000` 1st Prize)  
> **Bonus Track**: *Best AI-Powered Workflow Story* (`$1,000` Cash Bonus — see `AI_SHOWCASE.md`)

---

## Project Title
**C9-RiftFearless v2 — Bo5 Fearless Draft MCTS, Live GRID Streaming & JetBrains MCP War-Room**

## Tagline (<= 140 chars)
Bo5 Fearless PUCT MCTS, causal 728-series GRID Macro Scouting (Dragons/Barons/side WR), Pinch-Cliff Radar & 7-tool JetBrains MCP Server.

---

## Inspiration
Under 2025–2026 professional **Fearless Draft** rules in the LCK, LEC, LTA, and LCS, every champion picked by either team in Games `1..(g-1)` enters the permanent **Series Graveyard**—locking `10` champions in Game 2, `20` in Game 3, `30` in Game 4, and **`40` champions in Game 5** (`60` distinct champions required in a single Bo5!). Standard draft win-rate calculators greedily optimize Game $g$ in isolation, ignoring multi-game champion-pool exhaustion and breaking on 2026 **First-Selection** rules where either `BLUE` or `RED` can hold First Pick.

We built **C9-RiftFearless v2** to give Cloud9 coaches and analysts a real-time **coupled series-horizon draft engine** backed directly by official GRID match streams—and natively embedded inside **JetBrains PyCharm & Junie** via the Model Context Protocol (MCP).

---

## What It Does
1. **Coupled 5-Game Bo5 Fearless PUCT/UCB1 MCTS Engine (`fearless_engine.py`)**:
   - Evaluates every legal pick/ban across a **72-champion pro meta pool** (+ explicit role/archetype coverage for all **155/155 GRID LoL champions**) via genuine multi-ply alternating-side **PUCT/UCB1 tree search** (Selection → Expansion → Simulation → Backpropagation):
     `SeriesEV = P_PUCT_MCTS(Win_g) + ProCounterSynergyDelta + gamma(g, G) * OpponentPoolPinchDelta + beta * RoleFlexEntropy`
   - Supports **2026 First-Selection** (`first_pick_side = "BLUE" | "RED"`), **50+ asymmetric pro counters**, **35+ pairwise synergies**, temperature-calibrated `0.72 * tanh` matchup saturation, **Step 0→20 MCTS Win-Rate Evolution Curves with 90% confidence bands**, and an **Opponent Fearless Pinch Cliff Radar** (`DEEP` / `VULNERABLE` / `PINCH_CLIFF` / `EXHAUSTED` per role).
2. **Official GRID Streaming, Category 2 Macro Scouting & Strict Causal Backtesting (`grid_adapter.py`)**:
   - Reads directly from an **external** clone of `cloud9esports/stl-hackathon-2026-grid-starter` via `STL_DATA_DIR` (`../stl-hackathon-2026-grid-starter`) — strictly honoring the GRID license with **ZERO raw or derived match data copied or committed into the repository**.
   - Streams `.jsonl.zst` feeds line-by-line across Python 3.11–3.14 (`compression.zstd` → `zstandard` → `zstd -dc` with `/opt/homebrew/bin/zstd` & `/usr/local/bin/zstd` fallback), extracts **Category 2 Macro Scouting KPIs** (**Dragons, Voidgrubs, Rift Herald, Baron, First Tower %, First Blood %, Blue vs Red WR, Deep-Fearless G3–G5 WR, duration, gold/vision tempo, Objective Control Differential**), and enforces strict causal cutoffs (`exclude_series_id` + `started_at < series_start`) verified across **728 valid LoL series (`1,697` games)**.
   - Automatically activates a **deterministic Built-In Pro-Meta Fallback** when `STL_DATA_DIR` is not mounted so judges can test every single feature out of the box.
3. **Native JetBrains PyCharm / IntelliJ / Junie MCP Server (`jetbrains_mcp_server.py`)**:
   - Zero-dependency JSON-RPC 2.0 `stdio` MCP server exposing **7 tools** (`c9_fearless_recommend`, `c9_fearless_winrate_curve`, `c9_grid_scout_team`, `c9_grid_macro_scouting`, `c9_grid_replay_series`, `c9_grid_causal_backtest`, `c9_fearless_ingest_grid_scouting`) and **2 resources** (`riftfearless://grid-status`, `riftfearless://methodology`).
   - Ships with committed `.idea/runConfigurations/` (Pytest, MCP Server, War-Room Server) and `.junie/guidelines.md`.
4. **Dual-Mode Coach War-Room (`web/index.html`, `docs/index.html`, `warroom_server.py`)**:
   - Calls live `/api/recommend` (Python PUCT MCTS), `/api/winrate-curve`, `/api/grid/macro`, `/api/grid/backtest`, and a **Live Multi-Series GRID Picker** (`/api/grid/series`) when `warroom_server.py` is running, or runs 100% standalone on GitHub Pages (`docs/index.html`).

---

## How We Built It & JetBrains AI Workflow Story (`$1,000` Bonus Track)
Full story in **[`AI_SHOWCASE.md`](../AI_SHOWCASE.md)** and agent rules in **[`.junie/guidelines.md`](../.junie/guidelines.md)**.

Using **PyCharm + JetBrains Junie / Air** with committed `.idea/runConfigurations/` and `.junie/guidelines.md`, we caught and resolved **four real 2026 pro-esports data & ML pitfalls** on official GRID feeds:
- Discovered **2026 RED First-Pick** (`first_pick_side="RED"`) in live LCS Split 2 feeds (`2953533`) and generalized the 20-step draft state machine.
- Expanded from 30 champions to 72 base champions + full **155/155 GRID LoL champion** role coverage & Riot alias canonicalization (`K'Sante`, `Renata Glasc`, `Swain`, `Yunara`, `Zaahen`, `Locke`).
- Discovered `player.roles == []` in GRID feeds and built two-stage cross-game champion-prior role inference + bipartite per-game role assignment recovering 10/10 starters across Cloud9 Kia and FlyQuest.
- Eliminated in-sample leakage and log-odds overconfidence via strict causal temporal cutoffs (`exclude_series_id`, `started_at < series_start`), temperature calibration (`0.92`), and a full **728-series (`1,697`-game) chronological walk-forward OOS benchmark** achieving **`64.69%` post-warmup OOS accuracy / `0.2257` Brier / `0.6427` LogLoss** (and **`57.03%` / `0.6753` Draft-Only**, beating `52.28%` / `0.6930` causal baselines with zero leakage!).

---

## Methodology & Verification Summary
See **[`METHODOLOGY.md`](../METHODOLOGY.md)** for full equations, GRID schema contracts, and strict causal benchmarks:
- **22 / 22 `pytest` suite PASS** on both Python 3.13 (including minimal-`PATH` `zstd` fallback!) and Python 3.14, covering Bo5 Fearless Graveyard (`0 → 10 → 20 → 30 → 40`), genuine multi-ply PUCT MCTS tree depth/visits, strict causal anti-leakage cutoffs, Category 2 Macro objective extraction, 728-series walk-forward OOS backtest, 7-tool JetBrains MCP stdio JSON-RPC, local HTTP API, and an automated **Zero GRID Data Redistribution Hygiene Guard**.
- **Responsive UI Visual QA**: Verified `0px` horizontal overflow and `0` console errors across both desktop (`1440px`) and split-screen (`820px`) viewports via Playwright.

---

## Built With
`Python 3` · `PUCT/UCB1 Monte-Carlo Tree Search` · `GRID Esports Data (.jsonl.zst / CSV)` · `Model Context Protocol (JSON-RPC 2.0 stdio)` · `JetBrains PyCharm` · `JetBrains Junie` · `HTML5 / SVG / Vanilla JS` · `pytest`

## Links & Checklist
- **Demo Video**: `deliverables/c9_riftfearless_v2_demo.mp4` (`1920x1080` H.264 + AAC 48kHz stereo narrated live demo, `~2m15s`, strictly under the 3-minute Devpost cap)
- **Methodology Write-Up**: `METHODOLOGY.md`
- **AI-Powered Workflow Story (`$1,000` Bonus)**: `AI_SHOWCASE.md`
- **JetBrains Workflow Evidence**: `.idea/runConfigurations/` + `.junie/guidelines.md` + `jetbrains_mcp_server.py`
- **Interactive Static Demo**: `docs/index.html` (GitHub Pages ready)
- **License**: MIT (`LICENSE`) — zero GRID data redistributed
