# C9-RiftFearless v2 — Technical Methodology & Validation Write-Up

> Required Methodology Write-Up for **Cloud9 × JetBrains: Sky's The Limit Hackathon 2026**  
> **Track**: Category 2 — *League of Legends Macro Scouting & Draft Management System* (`$6,000` 1st Prize)

---

## 1. Problem Statement: Why Greedy Single-Game Draft Tools Fail Under Fearless Rules

Starting in the 2025–2026 professional League of Legends seasons (LCK, LEC, LTA, and LCS), competitive Best-of-3 (Bo3) and Best-of-5 (Bo5) series enforce **Fearless Draft**: every champion picked by **either** team in Games `1..(g-1)` is permanently removed from the legal champion pool for Games `g..G`.

- **Game 1**: `0` champions locked in the Series Graveyard  
- **Game 2**: `10` champions locked  
- **Game 3**: `20` champions locked  
- **Game 4**: `30` champions locked  
- **Game 5**: `40` champions locked (`+ 20` active picks/bans = `60` distinct champions required!)

Traditional single-game win-rate predictors maximize $P(\text{Win}_g \mid s_t \oplus a)$ myopically. In a Bo5 Fearless series, that greedy policy leaves massive series equity on the table:
1. It ignores **asymmetric opponent pool exhaustion** ("pinching" a rival whose ADC or Mid starter has only 2 high-comfort meta champions left).
2. It misses **cross-game resource asymmetry**: picking a contested comfort champion in Game 1 permanently locks it for both sides in Games 2–5, whereas banning it removes it for only one game.
3. It fails on **2026 First-Selection draft orders** observed in real LCS 2026 GRID feeds, where side selection (`BLUE`/`RED`) and first-pick priority (`first_pick_side`) are decoupled (e.g., `RED` holding First Pick across Games 1–5 of `series_id=2953533`).

---

## 2. Mathematical Formulation

### 2.1 Coupled Series-Horizon Objective (`SeriesEV`)

For any legal candidate action $a \in \mathcal{A}(s_t, \mathcal{G}_g)$ at step $t \in \{0,\dots,19\}$ of Game $g \in \{1,\dots,G\}$ with permanent Fearless Graveyard $\mathcal{G}_g$, `FearlessDraftEngine.recommend()` evaluates:

$$\text{SeriesEV}(a \mid s_t, \mathcal{G}_g) = P_{\text{MCTS}}(\text{Win}_g \mid s_t \oplus a) + \Delta_{\text{Tac}}(a \mid s_t) + \Delta_{\text{Pinch}}(a \mid s_t, \mathcal{G}_g, g, G) + \beta H_{\text{Flex}}(a)$$

Where each component has an explicit, coach-auditable interpretation:

1. **Smart-Policy Monte-Carlo Tree Search Rollouts ($P_{\text{MCTS}}$)**:
   - Starting from the post-action draft state $s_t \oplus a$, the engine runs $K$ stochastic role-aware draft completions through Step 20.
   - Rollout policies fill uncovered roles (`TOP`, `JNG`, `MID`, `BOT`, `SUP`) using each team's Empirical-Bayes comfort profile plus counter/synergy heuristics, sampling uniformly from the top-$k$ actions ($k=4$ for picks, $k=5$ for bans) to represent realistic pro draft uncertainty.
   - Completed 5v5 boards are scored via bipartite greedy role matching + composition cohesion bonus (`+0.07` log-odds for 3+ champions sharing a strategic identity: `ENGAGE`, `FRONT_TO_BACK`, `POKE`, `DIVE`, `SPLIT`) + calibrated matchup edge differential:
     $$P(\text{Blue Win}) = \sigma\!\Big(1.85 \cdot \big[(S_{\text{Blue}} - S_{\text{Red}}) + 0.72 \tanh(\Delta_{\text{Matchup}} / 0.72)\big]\Big)$$
   - The smooth `0.72 * tanh(x / 0.72)` saturation cap prevents noisy pairwise counter/synergy sums from over-inflating extreme log-odds when hundreds of empirical GRID matchup edges are active simultaneously.

2. **Immediate Tactical Counter & Synergy Tensor ($\Delta_{\text{Tac}}$)**:
   - Combines **50+ calibrated pro-league asymmetric counter pairs** (`PRO_COUNTER_MATRIX`, e.g., `Poppy -> Ambessa (+0.17)`, `Renata Glasc -> Vi (+0.15)`, `Taliyah -> Ambessa (+0.14)`) and **35+ pairwise synergies** (`PRO_SYNERGY_MATRIX`, e.g., `Vi + Ahri (+0.15)`, `Lucian + Milio (+0.15)`, `Nocturne + Orianna (+0.15)`), dynamically blended (`65%` domain prior + `35%` empirical lift) with live shrinkage-stabilized GRID pair statistics when `STL_DATA_DIR` is mounted.
   - For `PICK` steps, rewards countering revealed enemy picks, penalizes walking into revealed enemy counters (`-0.7x`), and rewards ally combo synergy. For `BAN` steps, rewards denying counters to revealed allies and breaking opponent combos (`0.85x`).

3. **Coupled Multi-Game Opponent Pool-Pinch Operator ($\Delta_{\text{Pinch}}$)**:
   - Measures the **replacement-level comfort drop-off** inflicted on the opponent if champion $a$ becomes unavailable:
     $$\text{Dropoff}_r(a) = \max\!\Big(0,\; \big(b_a + c^{\text{opp}}_{r,a}\big) - \text{Replacement}_r(\mathcal{U} \cup \{a\})\Big)$$
     where $\text{Replacement}_r$ is the opponent's 2nd-best remaining legal champion in role $r$.
   - Multiplies drop-off by the **series horizon discount**:
     $$\gamma(g, G, \text{kind}) = \begin{cases} 1.0 + 0.45 \cdot (G - g) & \text{if action is PICK (permanent Graveyard lock)} \\ 0.75 & \text{if action is BAN (single-game denial)} \end{cases}$$
   - Bounded by `min(0.18, 0.35 * max_pinch)` so pinch pressure steers close decisions without hallucinating unwinnable Game-$g$ drafts.

4. **Role-Flex Concealment Entropy ($\beta H_{\text{Flex}}$)**:
   - Rewards multi-role flex picks (e.g., `Poppy` in `SUP/TOP/JNG`, `Ambessa` in `TOP/JNG/MID`, `Gragas` in `TOP/JNG/MID`) with $\beta \log_2(|\text{Roles}(a)|)$ ($\beta = 0.022$) on `PICK` turns, preserving draft ambiguity into Phase 2.

### 2.2 Step-by-Step MCTS Win-Rate Evolution Curve & Turning-Point Attribution

For any partial or completed 20-step draft (`action_history`), `simulate_draft_winrate_curve()` replays steps `0 → t`, estimating mean Blue win probability and empirical **90% rollout confidence bounds** (`[q05, q95]`) at every turn, then isolates the single largest step-to-step swing (`turning_point`) for instant post-game coach review.

### 2.3 Opponent Fearless Pinch Cliff Radar

`opponent_pool_cliff_report()` tracks remaining comfort picks per role (`TOP/JNG/MID/BOT/SUP`) against remaining games in the Bo5, classifying each enemy role into four coach-actionable states: `DEEP`, `VULNERABLE`, `PINCH_CLIFF`, or `EXHAUSTED`.

---

## 3. Official GRID Telemetry Integration & Data Engineering Architecture

`grid_adapter.py` interfaces directly with an external clone of `cloud9esports/stl-hackathon-2026-grid-starter` via `STL_DATA_DIR` (default `../stl-hackathon-2026-grid-starter`), strictly enforcing the hackathon's **zero-redistribution license rule**:

```mermaid
flowchart LR
    EXT["External STL_DATA_DIR\n(meta/*.csv + lol/series.csv + .jsonl.zst)"] -->|"Read-only streaming\n(zero disk copy)"| GA["grid_adapter.py\nGridScoutingAdapter"]
    FB["Deterministic Built-In\nPro-Meta Fallback"] -.->|"Auto-activates if\nSTL_DATA_DIR absent"| GA
    GA -->|"TeamScoutingProfile +\nEmpirical Matchup Matrix"| ENG["fearless_engine.py\n72-Champ Bo5 MCTS"]
    GA -->|"GridSeriesReplay\n(2026 First-Selection aware)"| ENG
    ENG --> MCP["jetbrains_mcp_server.py\nJSON-RPC 2.0 stdio (5 tools)"]
    ENG --> API["warroom_server.py\nLocal HTTP/JSON API"]
    API --> UI["web/index.html & docs/index.html\nInteractive Coach War-Room"]
    MCP --> JB["PyCharm / IntelliJ / Junie"]
```

### Key GRID Data Contract & Caveat Handling (`AGENTS.md` Compliance)
1. **Index-First Lookup**: Reads `meta/teams.csv`, `meta/games.csv`, `meta/rosters.csv`, and `lol/series.csv` joined strictly on `(title == "lol", string_id)` before touching any compressed feed.
2. **Validity Filtering**: Excludes invalid or incomplete feed sessions (`session_valid == True` and `finished == True`), protecting scouting models from the 18 invalid LoL series documented in the GRID starter repository.
3. **Zero-Disk Line Streaming**: `stream_jsonl_zst()` streams `.jsonl.zst` line-by-line via Python 3.14 `compression.zstd`, `zstandard`, or a zero-dependency `zstd -dc` pipe — never decompressing gigabytes to disk and never writing caches into the repo.
4. **Multi-Session & Rollback Safety**: `parse_grid_series_stream()` detects `grid-started-feed` / `sequenceNumber == 1` restarts (such as multi-session LCS series `2885343`), selects the authoritative valid session, drops game IDs reverted by `series-!started-game`, and extracts authoritative box scores & `draftActions` from the final `includesFullState: true` snapshot.
5. **Zero-Hardcode Automatic Role Inference**: Because GRID's `player.roles` array is empty (`[]`) in LoL feeds, `GridScoutingAdapter` infers each player's primary role from their cross-game champion history in `meta/rosters.csv` and performs per-game distinct-role assignment.
6. **Empirical-Bayes Comfort Shrinkage**: Converts raw win/loss counts per `(role, champion)` into shrinkage-stabilized comfort bonuses:
   $$\hat{p}_{\text{EB}} = \frac{\text{wins} + 2}{n + 4}, \qquad c_{r,a} = \text{clip}\!\big(0.55(\hat{p}_{\text{EB}} - 0.50) + \min(0.12,\; 0.022n),\; -0.10,\; +0.30\big)$$

---

## 4. Validation & Real-Series Benchmarks

All benchmarks below were executed directly against our external sparse-checkout of `cloud9esports/stl-hackathon-2026-grid-starter`:

### 4.1 Automatic Roster Role Recovery (Zero Hardcoded Player Tables)
- **Cloud9 Kia (`team_id=47351`, 120 recent valid LoL games)**:
  - `TOP`: Thanatos (22 unique champs) · `JNG`: Blaber (20 unique) · `MID`: Loki (18 unique) · `BOT`: Zven (20 unique) · `SUP`: Vulcan (18 unique) — **5/5 roles accurately recovered**.
- **FlyQuest (`team_id=340`, 113 recent valid LoL games)**:
  - `TOP`: Bwipo (21 unique) · `JNG`: Inspired (17 unique) · `MID`: Quad (21 unique) · `BOT`: Massu (20 unique) · `SUP`: Busio (15 unique) — **5/5 roles accurately recovered**.
- **Empirical Matchup Extraction**: `381` shrinkage-filtered counter edges and `131` duo synergy edges extracted across `728` valid LoL series (`45` pro teams across LCK, LEC, LTA, and LCS).

### 4.2 Real 5-Game Fearless Bo5 Replay Audit (`series_id=2953533`, LCS Split 2 2026 — Cloud9 Kia 3–2 FlyQuest)
Streaming `lol/events_2953533_grid.jsonl.zst` (4,300 JSON envelopes, Patch `16.10`):
- **Fearless Integrity**: `50/50` unique picked champions across Games 1–5 (`0` Fearless violations).
- **2026 First-Selection Detection**: Automatically detected `first_pick_side="RED"` across all 5 games.
- **Side-Aware Draft Win-Prob Calibration**: Aligned with the actual winner side in **4 out of 5 games** (Games 2, 3, 4, and Game 5 at 40 Graveyard locks, where Cloud9 Kia on Red was projected at `56.0%` vs FlyQuest `44.0%` and won Game 5), with Game 1 projected near coin-flip (`53.0%`).

### 4.3 Automated Test Suite & License Hygiene Verification
- `tests/test_fearless_engine.py` validates **18 deterministic unit & integration tests** covering:
  - 20-step tournament draft + Game 1→5 Bo5 Fearless Graveyard progression (`0 → 10 → 20 → 30 → 40`)
  - 2026 `first_pick_side="RED"` mirror order & alias canonicalization (`K'Sante`, `Renata Glasc`, `Xin Zhao`, unseen GRID champions)
  - Shallow-pool opponent pinch cliff prioritization & smooth `tanh` win-prob calibration
  - Synthetic multi-session & `series-!started-game` rollback stream parsing
  - Live external `STL_DATA_DIR` scouting & `.jsonl.zst` replay + unmounted fallback mode
  - Native JetBrains MCP JSON-RPC 2.0 `stdio` protocol (`initialize`, `tools/list`, `tools/call` across all 5 tools, `resources/list`, `resources/read`)
  - Local War-Room HTTP API endpoints (`/api/grid/status`, `/api/recommend`, `/api/winrate-curve`)
  - Automated **Zero GRID Data Redistribution Hygiene Guard** asserting zero `.zst`, `.jsonl`, `meta/*.csv`, `series.csv`, or derived cache files exist inside the repository.
