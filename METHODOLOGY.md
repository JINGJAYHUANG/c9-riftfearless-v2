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

1. **Multi-Ply Alternating-Side PUCT/UCB1 Monte-Carlo Tree Search ($P_{\text{MCTS}}$)**:
   - Starting from the current draft state $s_t$, `FearlessDraftEngine._run_puct_mcts()` executes explicit **Selection → Expansion → Simulation → Backpropagation** cycles across multi-ply alternating BLUE/RED draft states (up to depth $d \le 4$):
     $$\text{PUCT}(u, c) = Q_{\text{mover}}(c) + c_{\text{puct}} P(c) \frac{\sqrt{N(u)}}{1 + N(c)} + c_{\text{ucb}} \sqrt{\frac{\ln(1 + N(u))}{1 + N(c)}}$$
     where $Q_{\text{mover}}(c) = \bar{v}_{\text{Blue}}(c)$ on BLUE turns and $1 - \bar{v}_{\text{Blue}}(c)$ on RED turns, and $P(c)$ is a softmax policy prior over role-filtered legal actions.
   - Leaf states are completed through Step 20 via role-aware stochastic rollouts and scored via bipartite role matching + composition cohesion (`+0.07` log-odds for 3+ aligned archetypes) + calibrated matchup saturation + optional strictly-causal team macro strength prior:
     $$P(\text{Blue Win}) = \sigma\!\Big(\ell_{\text{side}} + w_{\text{macro}}(\hat{r}_{\text{Blue}} - \hat{r}_{\text{Red}}) + \tau \cdot \big[(S_{\text{Blue}} - S_{\text{Red}}) + 0.72 \tanh(\Delta_{\text{Matchup}} / 0.72)\big]\Big)$$
   - Temperature calibration ($\tau = 0.92$, validated strictly out-of-sample across all 728 series) prevents overconfident log-loss blowup (`0.6974` uncalibrated at $\tau=1.85$ vs `0.6753` calibrated Draft-Only and `0.6427` Macro+Draft!).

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
    ENG --> MCP["jetbrains_mcp_server.py\nJSON-RPC 2.0 stdio (7 tools)"]
    ENG --> API["warroom_server.py\nLocal HTTP/JSON API"]
    API --> UI["web/index.html & docs/index.html\nInteractive Coach War-Room"]
    MCP --> JB["PyCharm / IntelliJ / Junie"]
```

### Key GRID Data Contract, Anti-Leakage & Macro Extraction (`AGENTS.md` Compliance)
1. **Index-First Lookup**: Reads `meta/teams.csv`, `meta/games.csv`, `meta/rosters.csv`, and `lol/series.csv` joined strictly on `(title == "lol", string_id)` before touching any compressed feed.
2. **Validity Filtering**: Excludes invalid or incomplete feed sessions (`session_valid == True` and `finished == True`), protecting scouting models from the 18 invalid LoL series documented in the GRID starter repository.
3. **Zero-Disk Line Streaming (Python 3.11–3.14 Portable)**: `stream_jsonl_zst()` streams `.jsonl.zst` line-by-line via Python 3.14 `compression.zstd`, `zstandard`, or a zero-dependency `zstd -dc` pipe probing both `PATH` and standard `/opt/homebrew/bin/zstd` / `/usr/local/bin/zstd` paths — never decompressing to disk and never writing caches into the repo.
4. **Strict Causal Temporal Cutoffs (Zero Leakage)**: `build_team_scouting_profile()`, `extract_empirical_matchup_matrices()`, and `audit_series_drafts(causal=True)` strictly enforce `series_id != target_series_id` and `started_at < target_series_start`.
5. **Multi-Session & Rollback Safety**: `parse_grid_series_stream()` detects `grid-started-feed` / `sequenceNumber == 1` restarts (such as multi-session LCS series `2885343`), selects the authoritative valid session, drops game IDs reverted by `series-!started-game`, and extracts authoritative box scores, `draftActions`, and in-game objective telemetry from the final `includesFullState: true` snapshot.
6. **Zero-Hardcode Automatic Role Inference & Rate-Normalized Comfort**: Infers each player's primary role from cross-game champion history against all **155/155 GRID champions**, and normalizes familiarity by pick-share (`n / total_games`) so teams with fewer total series are not systematically penalized:
   $$\hat{p}_{\text{EB}} = \frac{\text{wins} + 2}{n + 4}, \qquad c_{r,a} = \text{clip}\!\big(0.55(\hat{p}_{\text{EB}} - 0.50) + \min(0.12,\; 0.70 \cdot \tfrac{n}{N_{\text{team}}}),\; -0.10,\; +0.30\big)$$
7. **Category 2 Macro Scouting Telemetry**: Combines full-corpus `meta/games.csv` metrics (Blue vs Red WR, early G1–G2 vs deep-Fearless G3–G5 WR, kill tempo) with live `.jsonl.zst` objective telemetry (`slayDragon`, `slayVoidGrub`, `slayRiftHerald`, `slayBaron`, `destroyTower`, `firstKill`, game duration, gold diff, vision/min, and weighted **Objective Control Differential**).

---

## 4. Validation & Strict Causal Walk-Forward OOS Benchmarks

All benchmarks below were executed strictly read-only against external `cloud9esports/stl-hackathon-2026-grid-starter` (`728` valid LoL series, `1,697` valid finished 5v5 games, `45` pro teams, Jan 2025 – Oct 2026).

### 4.1 Strict Chronological Walk-Forward Out-of-Sample Benchmark (`728` Series / `1,697` Games, Zero Leakage)
Using `GridScoutingAdapter.run_causal_walkforward_backtest()`, series are processed strictly chronologically by `started_at`. Every game in series $S$ is scored using **only** games from series strictly earlier than $S$; comfort profiles, empirical matchup edges, team macro win-rates, and Blue-side priors are updated **only after** series $S$ finishes:

| Model (Strictly Causal, Zero Leakage) | All 728 Series (`1,697`g) Acc | All Brier ↓ | All LogLoss ↓ | Post-Warmup (`628`s / `1,515`g) Acc | Post-Warmup Brier ↓ | Post-Warmup LogLoss ↓ |
|---|---:|---:|---:|---:|---:|---:|
| Naive `50/50` Baseline | `52.68%` | `0.2500` | `0.6931` | `52.28%` | `0.2500` | `0.6931` |
| Causal Blue-Side Prior (`52.68%` global) | `52.68%` | `0.2500` | `0.6931` | `52.28%` | `0.2499` | `0.6930` |
| **Causal Draft-Only** (Comfort + Matchups + Cohesion) | **`56.51%`** | **`0.2421`** | **`0.6770`** | **`57.03%`** | **`0.2412`** | **`0.6753`** |
| Causal Team-Macro Prior Only (`Beta(6,6)` WR + Side) | `62.11%` | `0.2297` | `0.6515` | `62.77%` | `0.2281` | `0.6481` |
| **Causal Full Macro + Fearless Draft** | **`63.94%`** | **`0.2275`** | **`0.6464`** | **`64.69%`** | **`0.2257`** | **`0.6427`** |

Key statistical takeaways:
- Pure **Draft-Only** signal (zero team-strength prior!) improves post-warmup OOS accuracy by **`+4.75%`**, Brier by **`-0.0087`**, and Log-Loss by **`-0.0177`** over the causal Blue-side baseline.
- Adding the Fearless Draft engine on top of **Causal Team Macro Strength** provides clean orthogonal lift across all three metrics (**`+1.92%` Acc**, **`-0.0024` Brier**, **`-0.0054` Log-Loss**).

### 4.2 Category 2 Live GRID Macro Scouting Findings (`.jsonl.zst` + `meta/games.csv`)
- **Cloud9 Kia (`team_id=47351`, `142` valid games / `53` series + `14` `.jsonl.zst` feed games)**:
  - **Side Asymmetry**: `72.46%` Blue WR (`69g`) vs `54.79%` Red WR (`73g`, **`+17.67%` Blue edge**).
  - **Fearless Series Depth**: `66.33%` WR in G1–G2 vs `56.82%` in deep Fearless G3–G5; `2.79` Dragons/game (`57.1%` 1st Drake), `1.71` Voidgrubs/game (`64.3%` 1st Voidgrub), `9.04` vision/min, `32:47` avg duration.
- **FlyQuest (`team_id=340`, `113` valid games / `44` series + `10` `.jsonl.zst` feed games)**:
  - **Deep-Fearless Vulnerability**: `71.25%` WR in G1–G2 drops **`-16.70%`** to `54.55%` in Games 3–5! Stronger Rift Herald control (`60.0%`) vs `50.0%` 1st Dragon, `33:08` avg duration.
- **Objective Control Differential Alignment**: Across all `14` streamed playoff games in local `.jsonl.zst` feeds (`2953533`, `2796222`, `3000374`), the team finishing with a positive Objective Control Differential won **`14 / 14` games (`100%`)**.

### 4.3 Honest Strictly-Causal Replay Audits Across All 3 Local `.jsonl.zst` Series (Zero Leakage)
Running `audit_series_drafts(causal=True)` (strictly excluding each target series and all future matches):
- **`2953533`** (LCS Split 2 2026, Cloud9 Kia 3–2 FlyQuest, cutoff `< 2026-05-23`, `50/50` unique picks, `0` violations, `RED` 1st pick): **`3/5`** directional match (Game 5 projected coin-flip `50.7%` vs `49.3%`, C9 won on RED with `+10.2` Objective Diff).
- **`2796222`** (LTA North 2025, FlyQuest 3–2 Cloud9 Kia, cutoff `< 2025-06-15`, `50/50` unique picks, `0` violations, `BLUE` 1st pick): **`4/5`** directional match.
- **`3000374`** (2026 Playoffs upset, Team Liquid Alienware 3–1 Cloud9 Kia, cutoff `< 2026-09-27`, `40/40` unique picks, `0` violations): **`1/4`** directional match (TL entered as the pre-series underdog and outperformed macro projections with `+4,030` avg gold diff and `+1.95` Obj Diff).
- **Combined 3-Series Causal Playoff Total**: **`8/14` (`57.1%`)** — consistent with the unbiased `57.0%–64.7%` 728-series OOS regime without in-sample inflation.

### 4.4 Automated Test Suite & License Hygiene Verification
- `tests/test_fearless_engine.py` validates **22 deterministic unit & integration tests** passing on both **Python 3.13** (with minimal `PATH` verifying `/opt/homebrew/bin/zstd` fallback!) and **Python 3.14**, covering:
  - 20-step tournament draft + Game 1→5 Bo5 Fearless Graveyard (`0 → 10 → 20 → 30 → 40`) & 2026 RED First Pick
  - Genuine multi-ply **PUCT/UCB1 MCTS** tree depth (`>= 2`) and node expansion verification
  - Strict causal anti-leakage cutoff assertions (`exclude_series_id` + `as_of_started_at`)
  - Category 2 Macro objective extraction (Dragons, Voidgrubs, Herald, Baron, First Tower, duration, Objective Diff) & full 728-series walk-forward OOS backtest assertions
  - Native 7-tool JetBrains MCP JSON-RPC 2.0 `stdio` protocol & War-Room HTTP API endpoints (`/api/recommend`, `/api/winrate-curve`, `/api/grid/macro`, `/api/grid/backtest`, `/api/grid/series-audit`)
  - Automated **Zero GRID Data Redistribution Hygiene Guard** and byte-identical `web/index.html == docs/index.html` parity check.
