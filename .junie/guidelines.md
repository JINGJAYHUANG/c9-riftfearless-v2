# JetBrains Junie & Air Project Guidelines — C9-RiftFearless v2

These guidelines govern all AI coding agent sessions (JetBrains **Junie**, **JetBrains Air**, and **PyCharm AI Assistant**) operating inside `cloud9-riftfearless-v2`.

---

## 1. Non-Negotiable GRID Data License Guardrail

- **NEVER copy, extract, cache, or commit any official GRID data inside this repository.**
  - Forbidden patterns inside the repo tree or git index: `*.zst`, `*.jsonl`, `meta/*.csv`, `series.csv`, `stl-hackathon-2026-grid-starter/`, `*.parquet`, `*.sqlite`, `*.duckdb`, or any derived raw match extract.
- Keep `cloud9esports/stl-hackathon-2026-grid-starter` strictly **OUTSIDE** this repository and reference it read-only via `STL_DATA_DIR` (default: `../stl-hackathon-2026-grid-starter`).
- Before every commit, run:
  ```bash
  git ls-files | grep -Ei '\.(zst|jsonl|parquet|sqlite|duckdb)$|^meta/|series\.csv|stl-hackathon-2026-grid-starter'
  ```
  The output MUST be empty. Also verify `tests/test_fearless_engine.py::test_zero_grid_data_redistribution_hygiene` passes.

---

## 2. Repository Architecture & Responsibilities

| File | Responsibility | Key Constraints |
|---|---|---|
| `fearless_engine.py` | Coupled Bo5 Fearless Draft MCTS, 72-champion meta pool, Pro Counter/Synergy tensor, Pool-Pinch Cliff radar, 2026 First-Selection order | Pure Python stdlib; canonicalize all champion aliases (`KSante` → `K'Sante`, `Renata` → `Renata Glasc`, `XinZhao` → `Xin Zhao`); dynamically register unseen GRID champions via `ensure_champion()`. |
| `grid_adapter.py` | Read-only streaming `.jsonl.zst` reader + `meta/*.csv` & `lol/series.csv` Empirical-Bayes scouting & matchup extraction | Zero external writes; stream line-by-line (`compression.zstd` → `zstandard` → `zstd -dc`); filter `title == "lol"`, `session_valid == True`, `finished == True`; handle multi-session resets & `series-!started-game` rollbacks; maintain deterministic fallback when `STL_DATA_DIR` is absent. |
| `jetbrains_mcp_server.py` | Native JSON-RPC 2.0 `stdio` MCP server for PyCharm / IntelliJ / Junie | Zero external dependencies; keep `initialize`, `ping`, `tools/list`, `tools/call`, `resources/list`, `resources/read` compliant with MCP `2024-11-05`. |
| `warroom_server.py` | Local zero-dependency HTTP + JSON API server bridging `grid_adapter.py` to the browser War-Room | Keep `/api/grid/*`, `/api/recommend`, `/api/winrate-curve` non-blocking and JSON-clean. |
| `web/index.html` & `docs/index.html` | Interactive Bo5 Fearless Draft War-Room (works both with `warroom_server.py` AND standalone on GitHub Pages) | Keep `web/index.html` and `docs/index.html` byte-identical; verify zero horizontal overflow and zero console errors at `1440px` and `820px`. |

---

## 3. Native JetBrains MCP Server Tool Contract

Configure inside **PyCharm / IntelliJ → Settings → Tools → AI Assistant → Model Context Protocol (MCP)**:

- **Command**: `python3`
- **Arguments**: `jetbrains_mcp_server.py`
- **Working Directory**: `<repo-root>`
- **Environment**: `STL_DATA_DIR=../stl-hackathon-2026-grid-starter`

Available MCP tools for Junie & coaching analysts:
1. `c9_fearless_recommend` — Top-N multi-ply PUCT/UCB1 MCTS + Counter/Synergy + Fearless Pool-Pinch recommendations (supports `first_pick_side`, `blue_team`, `red_team`).
2. `c9_fearless_winrate_curve` — Step-by-step `0..20` MCTS Win-Rate Evolution Curve with 90% rollout CI and turning-point swing attribution.
3. `c9_grid_scout_team` — Live `STL_DATA_DIR` (or fallback) team + starter champion-pool scouting and Game 1 Fearless Cliff risk.
4. `c9_grid_macro_scouting` — Category 2 LoL Macro Scouting KPIs (Dragons, Voidgrubs, Rift Herald, Baron, First Tower %, First Blood %, Blue vs Red WR, Deep-Fearless G3–G5 WR, duration, Objective Control Differential).
5. `c9_grid_replay_series` — Stream a real `.jsonl.zst` Bo3/Bo5 series feed and run strictly causal (zero-leakage) side-aware MCTS + Macro audits across all games.
6. `c9_grid_causal_backtest` — Run/inspect the chronological 728-series walk-forward OOS calibration benchmark (`started_at < series_start`, `series_id != target`).
7. `c9_fearless_ingest_grid_scouting` — Compute Empirical-Bayes role comfort priors from ad-hoc match payloads.

---

## 4. Verification Checklist Before Finishing Any Task

1. Run `pytest -v tests/` (must be 100% green, including live-GRID and fallback-mode tests plus hygiene guard).
2. Confirm zero personal paths, emails, tokens, or PII exist anywhere in committed files.
3. Confirm `diff -u web/index.html docs/index.html` produces zero diff.
4. Verify MCP JSON-RPC stdio round-trip (`initialize` → `tools/list` → `tools/call` → `resources/read`).
