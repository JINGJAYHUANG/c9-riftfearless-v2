# Devpost Submission Copy — C9-RiftFearless v2

> **Hackathon**: Cloud9 × JetBrains — *"Sky's The Limit"* Hackathon 2026  
> **Primary Track**: Category 2 — *League of Legends Macro Scouting & Draft Management System* (`$6,000` 1st Prize)  
> **Bonus Track**: *Best AI-Powered Workflow Story* (`$1,000` Cash Bonus — see `AI_SHOWCASE.md`)

---

## Project Title
**C9-RiftFearless v2 — Bo5 Fearless Draft MCTS, Live GRID Streaming & JetBrains MCP War-Room**

## Tagline (<= 140 chars)
Coupled Bo5 Fearless Draft MCTS, read-only official GRID `.jsonl.zst` streaming, Opponent Pinch-Cliff Radar & native 5-tool JetBrains MCP Server.

---

## Inspiration
Under 2025–2026 professional **Fearless Draft** rules in the LCK, LEC, LTA, and LCS, every champion picked by either team in Games `1..(g-1)` enters the permanent **Series Graveyard**—locking `10` champions in Game 2, `20` in Game 3, `30` in Game 4, and **`40` champions in Game 5** (`60` distinct champions required in a single Bo5!). Standard draft win-rate calculators greedily optimize Game $g$ in isolation, ignoring multi-game champion-pool exhaustion and breaking on 2026 **First-Selection** rules where either `BLUE` or `RED` can hold First Pick.

We built **C9-RiftFearless v2** to give Cloud9 coaches and analysts a real-time **coupled series-horizon draft engine** backed directly by official GRID match streams—and natively embedded inside **JetBrains PyCharm & Junie** via the Model Context Protocol (MCP).

---

## What It Does
1. **Coupled 5-Game Bo5 Fearless MCTS Engine (`fearless_engine.py`)**:
   - Evaluates every legal pick/ban across a **72-champion pro meta pool** (+ dynamic registration for all **155 LoL champions** in official GRID feeds) using:
     `SeriesEV = P_MCTS(Win_g) + ProCounterSynergyDelta + gamma(g, G) * OpponentPoolPinchDelta + beta * RoleFlexEntropy`
   - Supports **2026 First-Selection** (`first_pick_side = "BLUE" | "RED"`), **50+ asymmetric pro counters**, **35+ pairwise synergies**, smooth `0.72 * tanh` matchup calibration, **Step 0→20 MCTS Win-Rate Evolution Curves with 90% rollout confidence bands**, and an **Opponent Fearless Pinch Cliff Radar** (`DEEP` / `VULNERABLE` / `PINCH_CLIFF` / `EXHAUSTED` per role).
2. **Official GRID Streaming & Index-First Scouting Adapter (`grid_adapter.py`)**:
   - Reads directly from an **external** clone of `cloud9esports/stl-hackathon-2026-grid-starter` via `STL_DATA_DIR` (`../stl-hackathon-2026-grid-starter`)—strictly honoring the GRID license with **ZERO raw or derived match data copied or committed into the repository**.
   - Streams `.jsonl.zst` feeds line-by-line without disk decompression (Python 3.14 `compression.zstd` → `zstandard` → zero-dep `zstd -dc` pipe), filters `session_valid == True` & `finished == True`, handles multi-session resets (`2885343`) and `series-!started-game` rollbacks, and infers player roles from `meta/rosters.csv` with **zero hardcoded player tables** (recovering 10/10 starters across Cloud9 Kia and FlyQuest).
   - Automatically activates a **deterministic Built-In Pro-Meta Fallback** when `STL_DATA_DIR` is not mounted so judges can test every single feature out of the box.
3. **Native JetBrains PyCharm / IntelliJ / Junie MCP Server (`jetbrains_mcp_server.py`)**:
   - Zero-dependency JSON-RPC 2.0 `stdio` MCP server exposing **5 tools** (`c9_fearless_recommend`, `c9_fearless_winrate_curve`, `c9_grid_scout_team`, `c9_grid_replay_series`, `c9_fearless_ingest_grid_scouting`) and **2 resources** (`riftfearless://grid-status`, `riftfearless://methodology`).
   - Ships with committed `.idea/runConfigurations/` (Pytest, MCP Server, War-Room Server) and `.junie/guidelines.md`.
4. **Dual-Mode Coach War-Room (`web/index.html`, `docs/index.html`, `warroom_server.py`)**:
   - Connects live to `warroom_server.py` for real GRID team scouting and 5-game `.jsonl.zst` Bo5 replay audits, or runs 100% standalone on GitHub Pages (`docs/index.html`).

---

## How We Built It & JetBrains AI Workflow Story (`$1,000` Bonus Track)
Full story in **[`AI_SHOWCASE.md`](../AI_SHOWCASE.md)** and agent rules in **[`.junie/guidelines.md`](../.junie/guidelines.md)**.

Using **PyCharm + JetBrains Junie / Air** with committed `.idea/runConfigurations/` and `.junie/guidelines.md`, we caught and resolved **four real 2026 pro-esports edge cases** when upgrading from Wave 1 to live official GRID feeds (`series_id=2953533`, LCS Split 2 2026 Cloud9 Kia 3–2 FlyQuest):
- Discovered **2026 RED First-Pick** (`first_pick_side="RED"`) in live LCS Split 2 feeds and generalized the 20-step draft state machine.
- Discovered that a 30-champion pool exhausts before Game 5 (`40` Graveyard + `20` active = `60` champions); expanded to 72 base champions + dynamic 155-champion GRID registration & Riot name alias canonicalization (`K'Sante`, `Renata Glasc`, `Xin Zhao`, `Yunara`).
- Discovered `player.roles == []` in GRID feeds and built two-stage cross-game champion-prior role inference + bipartite per-game role assignment.
- Detected pairwise empirical matchup log-odds inflation across 512 GRID pair edges and introduced smooth `tanh` saturation + side-aware per-game team binding, achieving a **4/5 directional match** against actual outcomes on `2953533` (including Game 5 at 40 locked champions!).

---

## Methodology & Verification Summary
See **[`METHODOLOGY.md`](../METHODOLOGY.md)** for full equations, GRID schema contracts, and validation benchmarks:
- **18 / 18 `pytest` suite PASS** covering Bo5 Fearless Graveyard (`0 → 10 → 20 → 30 → 40`), 2026 RED First Pick, shallow-pool pinch cliff, multi-session & `!` rollback parsing, live external `STL_DATA_DIR` + fallback mode, 5-tool JetBrains MCP stdio JSON-RPC, local HTTP API, and an automated **Zero GRID Data Redistribution Hygiene Guard**.
- **Responsive UI Visual QA**: Verified `0px` horizontal overflow and `0` console errors across both desktop (`1440px`) and split-screen (`820px`) viewports.

---

## Built With
`Python 3` · `Monte-Carlo Tree Search (MCTS)` · `GRID Esports Data (.jsonl.zst / CSV)` · `Model Context Protocol (JSON-RPC 2.0 stdio)` · `JetBrains PyCharm` · `JetBrains Junie` · `HTML5 / SVG / Vanilla JS` · `pytest`

## Links & Checklist
- **Demo Video**: `deliverables/c9_riftfearless_v2_demo.mp4` (`1920x1080` H.264 MP4, `< 1 min`, strictly under the 3-minute cap)
- **Methodology Write-Up**: `METHODOLOGY.md`
- **AI-Powered Workflow Story (`$1,000` Bonus)**: `AI_SHOWCASE.md`
- **JetBrains Workflow Evidence**: `.idea/runConfigurations/` + `.junie/guidelines.md` + `jetbrains_mcp_server.py`
- **Interactive Static Demo**: `docs/index.html` (GitHub Pages ready)
- **License**: MIT (`LICENSE`) — zero GRID data redistributed
