# AI-Powered Workflow Story — Building C9-RiftFearless v2 with JetBrains IDEs, Junie & Native MCP

> Submission Story for the **$1,000 Bonus Prize: Best AI-Powered Workflow Story**  
> **Cloud9 × JetBrains: Sky's The Limit Hackathon 2026**

---

## TL;DR — Why Our JetBrains + AI Workflow Worked Both *During Development* and *Inside the Product*

Most hackathon projects use AI only as a one-way code generator. With **C9-RiftFearless v2**, we closed a **two-way JetBrains AI loop**:

1. **Building WITH JetBrains PyCharm + Junie / Air**: We committed explicit agent guardrails in [`.junie/guidelines.md`](.junie/guidelines.md) and portable shared run configurations in [`.idea/runConfigurations/`](.idea/runConfigurations/), letting JetBrains Junie safely explore the external official GRID dataset (`../stl-hackathon-2026-grid-starter`), catch four subtle 2026 pro-esports data bugs, and verify every refactor through one-click PyCharm `pytest` runs without ever risking a GRID license violation.
2. **Shipping A Native JetBrains MCP Server FOR Cloud9 Analysts**: We turned the Fearless Draft PUCT MCTS engine, live GRID Macro Scouting extractor, and 728-series causal validator into a zero-dependency JSON-RPC 2.0 `stdio` **Model Context Protocol (MCP) server** ([`jetbrains_mcp_server.py`](jetbrains_mcp_server.py)) exposing **7 tools and 2 resources** directly inside PyCharm AI Assistant, IntelliJ, WebStorm, and Junie.

---

## Act I — Guardrailed Agentic Engineering with `.junie/guidelines.md`

The #1 operational hazard in **Sky's The Limit 2026** is accidental GRID data redistribution: committing even a single `.jsonl.zst`, `meta/*.csv`, or derived cache file into a repository violates the proprietary GRID license.

Before letting our coding agent touch any code, we codified three hard invariants inside [`.junie/guidelines.md`](.junie/guidelines.md):
- **External Read-Only Boundary**: Always read GRID files from `STL_DATA_DIR` (default `../stl-hackathon-2026-grid-starter`) via streaming pipes; never decompress or cache inside the repo.
- **Test-First Verification**: Every change must keep the PyCharm `Pytest Full Suite` run configuration green—including an automated filesystem & `.gitignore` hygiene test (`test_zero_grid_data_redistribution_hygiene`) that fails loudly if any `.zst`, `.jsonl`, `meta/`, or `series.csv` file ever enters the workspace.
- **Zero-Dependency Portability**: Keep core Python modules (`fearless_engine.py`, `grid_adapter.py`, `jetbrains_mcp_server.py`, `warroom_server.py`) pure Python standard library (with `zstd -dc` pipe fallback alongside Python 3.14 `compression.zstd` and `zstandard`) so any judge or Cloud9 coach can run them in PyCharm immediately.

Because `.junie/guidelines.md` lived in the repo alongside `.idea/runConfigurations/`, every agent iteration started with exact domain constraints instead of repeating boilerplate prompt instructions.

---

## Act II — Four Real-World Pro-Esports Bugs Caught by Steering Junie on Official 2026 GRID Feeds

Our Wave 1 prototype passed 4 unit tests on a 30-champion synthetic meta pool. The moment we pointed our JetBrains + Junie workflow at real 2025–2026 GRID feeds (`cloud9esports/stl-hackathon-2026-grid-starter`), our agent-assisted inspection surfaced **four real bugs that would have broken on live LCS data**:

### Bug 1: 2026 "First Selection" Broke Hardcoded Blue-First-Pick Assumptions
- **Discovery**: Streaming Cloud9 Kia's 5-game LCS Split 2 2026 Playoffs series (`series_id=2953533`, Cloud9 Kia vs FlyQuest, Patch `16.10`) revealed that `draft-action-1` belonged to the **RED** side across all five games—matching Riot's 2026 First-Selection rule separating map side from draft order.
- **Agent-Steered Fix**: We prompted Junie to refactor `TOURNAMENT_DRAFT_STEPS` into `tournament_draft_steps(first_pick_side="BLUE" | "RED")`, persist `first_pick_side` in `FearlessSeriesState`, auto-detect it from `draftActions[0]` in `grid_adapter.py`, and add a 1-click `1st Pick: BLUE / RED` toggle to the War-Room UI.

### Bug 2: 30-Champion Meta Pools Crash Before Game 5 of a Real Bo5
- **Discovery**: In `2953533`, Cloud9 Kia and FlyQuest locked **50 unique picked champions across 5 games** (40 in the Game 5 Graveyard + 20 active bans/picks = **60 champions needed**), including newer pro picks like `Yunara`, `Aurora`, `Ambessa`, and `Naafiri`, plus Riot display strings with apostrophes/spaces (`K'Sante`, `Renata Glasc`, `Xin Zhao`, `Jarvan IV`).
- **Agent-Steered Fix**: Expanded `DEFAULT_META_POOL` to **72 pro champions** (13–15 per role), added `canonicalize_champion()` alias mapping (keeping full backward compatibility with legacy compact names), and added `ensure_champion()` dynamic registration so the engine never raises `KeyError` on any of the 155 champions in `meta/characters.csv`.

### Bug 3: GRID `player.roles` Is Empty (`[]`) and Roster Ordering Is Arbitrary
- **Discovery**: Inspecting `meta/rosters.csv` and `seriesState.games[0].teams[0].players` showed `roles: []` and non-lane ordering (`APA, Vulcan, Zven, Blaber, Thanatos`).
- **Agent-Steered Fix**: Instead of brittle hardcoded player tables, we steered Junie to implement a two-stage role inference pipeline in `grid_adapter.py`: vote each player's primary role from their cross-game champion history against `CHAMPION_ROLE_PRIOR`, then resolve each 5-player game via ambiguity-ordered distinct-role matching. On live GRID data, it recovered **10/10 starters across Cloud9 Kia and FlyQuest** (`Thanatos/Blaber/Loki/Zven/Vulcan` and `Bwipo/Inspired/Quad/Massu/Busio`) with zero hardcoded names.

### Bug 4: In-Sample Leakage & Log-Odds Overconfidence Caught by Strict Causal Walk-Forward Auditing
- **Discovery**: Our initial 1-series sanity check looked good (`4/5` on `2953533`), but an adversarial self-audit revealed two statistical flaws: (a) `audit_series_drafts()` had not excluded the target `series_id` or future matches from `meta/games.csv`, causing subtle in-sample leakage; and (b) the uncalibrated `1.85` sigmoid slope yielded an overconfident `0.6974` OOS Log-Loss (worse than a `0.6931` coin flip!).
- **Agent-Steered Fix**: We steered Junie to add strict `exclude_series_id` and `as_of_started_at` temporal cutoffs across all scouting/matchup loaders, smooth `0.72 * tanh` saturation + calibrated `0.92` temperature scaling, rate-normalized champion familiarity, genuine multi-ply **PUCT/UCB1 tree search**, and an automated **728-series (`1,697`-game) chronological walk-forward OOS backtest** (`run_causal_walkforward_backtest()`). Post-warmup OOS across `1,515` games cleanly improved to **`57.03%` Acc / `0.6753` LogLoss (Draft-Only)** and **`64.69%` Acc / `0.2257` Brier / `0.6427` LogLoss (Macro + Fearless Draft)** — verified with zero leakage and `22/22` pytest assertions!

---

## Act III — Shipping a Native JetBrains MCP Server Inside the Analyst's IDE

Esports data scientists and coaching analysts already live in **PyCharm** when writing scouting notebooks and Python scripts. Rather than forcing them to copy-paste JSON into a browser tab, we wired our entire engine directly into JetBrains AI Assistant & Junie via [`jetbrains_mcp_server.py`](jetbrains_mcp_server.py):

### One-Minute Setup in PyCharm / IntelliJ / WebStorm
1. Open **Settings → Tools → AI Assistant → Model Context Protocol (MCP)**.
2. Click **Add (`+`) → As JSON** (or Stdio command):
   ```json
   {
     "mcpServers": {
       "c9-riftfearless": {
         "command": "python3",
         "args": ["jetbrains_mcp_server.py"],
         "env": {
           "STL_DATA_DIR": "../stl-hackathon-2026-grid-starter"
         }
       }
     }
   }
   ```
3. Ask PyCharm AI Assistant / Junie natural coaching questions directly in the IDE:
   - *"Use `c9_grid_scout_team` to inspect FlyQuest's champion pool depth and flag which roles hit a Fearless Pinch Cliff in Games 3–5."*
   - *"Run `c9_grid_replay_series` on LCS Split 2 Bo5 series `2953533` and summarize the biggest turning-point draft swings in Games 1–5."*
   - *"We're entering Game 4 against FlyQuest with RED First Pick and 30 champs in the graveyard — call `c9_fearless_recommend` for our Phase 1 bans."*

---

## Measurable Workflow Acceleration Summary

| Dimension | Wave 1 Baseline | v2 With JetBrains + Junie + Native MCP |
|---|---|---|
| Supported Pro Champions | 30 static champions (capped at Game 2–3) | **72-champ full Bo5 pool + dynamic 155-champ GRID support** |
| Official GRID Integration | Manual dict ingestion only | **Zero-disk `.jsonl.zst` streaming + `meta/*.csv` auto-scouting (728 valid LoL series, 45 teams)** |
| 2026 Rules Fidelity | Hardcoded Blue First Pick | **Full 2026 First-Selection (`BLUE` / `RED`) + multi-session & `!` rollback guards** |
| JetBrains MCP Capabilities | 3 basic tools | **7 MCP tools (incl. Macro Scouting & 728-Series Causal Backtest) + 2 MCP resources** |
| Automated Verification | 4 pytest tests | **22 pytest tests incl. PUCT MCTS depth, anti-leakage, Macro KPIs, live GRID, MCP stdio & license guard** |
| Shared IDE Ergonomics | None | **Committed `.idea/runConfigurations/` (3 one-click configs) + `.junie/guidelines.md`** |

Every `.idea` run configuration, `.junie/guidelines.md` rule, MCP stdio handler, and pytest assertion is committed transparently in this repository for judges to inspect and execute directly inside JetBrains PyCharm.
