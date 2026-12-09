#!/usr/bin/env python3
"""C9-RiftFearless v2 JetBrains IDE & Junie Model Context Protocol (MCP) Server.

Targets Cloud9 x JetBrains "Sky's The Limit" 2026:
  - Category 2 ($6,000 1st Prize): LoL Macro Scouting & Fearless Draft Management System
  - Bonus Track ($1,000): Best AI-Powered Workflow Story (JetBrains IDE / Junie / Air MCP Integration)

Protocol: JSON-RPC 2.0 over stdio (`MCP 2024-11-05` / `2025-03-26` compatible).
Zero external dependencies — runs out of the box in PyCharm / IntelliJ / WebStorm / JetBrains Air!
"""
from __future__ import annotations

import dataclasses
import json
import sys
from pathlib import Path
from typing import Any

from fearless_engine import (
    FearlessDraftEngine,
    FearlessSeriesState,
    TeamScoutingProfile,
    ingest_grid_series_records,
)
from grid_adapter import GridScoutingAdapter

SERVER_INFO = {
    "name": "c9-riftfearless-jetbrains-mcp",
    "version": "2.0.0",
}

REPO_ROOT = Path(__file__).resolve().parent

TOOLS_MANIFEST: list[dict[str, Any]] = [
    {
        "name": "c9_fearless_recommend",
        "description": (
            "Compute Top-N Monte-Carlo Tree Search (MCTS) + Pro Counter-Matrix + Bo5 Fearless Pool-Pinch "
            "pick/ban recommendations for the current step of a pro League of Legends draft. "
            "Optionally auto-scouts blue_team and red_team directly from external STL_DATA_DIR."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "best_of": {"type": "integer", "default": 5, "enum": [3, 5]},
                "game_number": {"type": "integer", "default": 1, "minimum": 1, "maximum": 5},
                "first_pick_side": {"type": "string", "default": "BLUE", "enum": ["BLUE", "RED"]},
                "fearless_graveyard": {"type": "array", "items": {"type": "string"}, "default": []},
                "action_history": {
                    "type": "array",
                    "items": {"type": "string"},
                    "default": [],
                    "description": "Ordered list of champions banned/picked in the current game so far (0..19).",
                },
                "blue_team": {"type": "string", "description": "Optional team name/ID to scout from STL_DATA_DIR."},
                "red_team": {"type": "string", "description": "Optional opponent team name/ID to scout from STL_DATA_DIR."},
                "opponent_matches": {
                    "type": "array",
                    "items": {"type": "object"},
                    "default": [],
                    "description": "Optional raw GRID telemetry match records for opponent comfort shrinkage.",
                },
                "top_n": {"type": "integer", "default": 5, "minimum": 1, "maximum": 10},
                "rollouts": {"type": "integer", "default": 32, "minimum": 8, "maximum": 200},
            },
        },
    },
    {
        "name": "c9_fearless_winrate_curve",
        "description": (
            "Generate the step-by-step MCTS Win-Rate Evolution Curve (with 90% confidence intervals, "
            "biggest turning-point swing, opponent Fearless cliff risk, and active pro counter/synergy edges)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "best_of": {"type": "integer", "default": 5},
                "game_number": {"type": "integer", "default": 1},
                "first_pick_side": {"type": "string", "default": "BLUE", "enum": ["BLUE", "RED"]},
                "fearless_graveyard": {"type": "array", "items": {"type": "string"}, "default": []},
                "action_history": {"type": "array", "items": {"type": "string"}},
                "blue_team": {"type": "string"},
                "red_team": {"type": "string"},
                "rollouts_per_step": {"type": "integer", "default": 32},
            },
            "required": ["action_history"],
        },
    },
    {
        "name": "c9_fearless_ingest_grid_scouting",
        "description": "Convert raw GRID match history records into empirical-Bayes role comfort priors.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "team_name": {"type": "string"},
                "matches": {"type": "array", "items": {"type": "object"}},
            },
            "required": ["team_name", "matches"],
        },
    },
    {
        "name": "c9_grid_scout_team",
        "description": (
            "Scout any pro LoL team (e.g. 'Cloud9 Kia', 'FlyQuest', 'Team Liquid Alienware', 'T1') directly "
            "from external STL_DATA_DIR (or built-in pro-meta fallback), returning starter champion pools, "
            "unique-champion Fearless depth, and Empirical-Bayes comfort priors."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "team_query": {"type": "string", "description": "Team name, substring, or GRID team_id."},
                "recent_games_limit": {"type": "integer", "default": 80, "minimum": 10, "maximum": 300},
            },
            "required": ["team_query"],
        },
    },
    {
        "name": "c9_grid_replay_series",
        "description": (
            "Stream an official GRID LoL `.jsonl.zst` series feed directly from external STL_DATA_DIR "
            "(never copying data into the repo), reconstruct every game's 20-step Fearless Draft, cumulative "
            "Graveyard, and in-game Macro objective telemetry, and run strictly causal (zero-leakage) "
            "side-aware PUCT MCTS win-rate turning-point audits."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "series_id": {
                    "type": "string",
                    "default": "builtin-bo5-demo",
                    "description": "GRID series_id (e.g., '2953533', '2796222', or '3000374').",
                },
                "rollouts_per_step": {"type": "integer", "default": 16, "minimum": 4, "maximum": 100},
                "causal": {
                    "type": "boolean",
                    "default": True,
                    "description": "Strictly exclude target series and future games from scouting & matchups.",
                },
            },
        },
    },
    {
        "name": "c9_grid_macro_scouting",
        "description": (
            "Extract Category 2 LoL Macro Scouting KPIs from external read-only GRID `.jsonl.zst` feeds "
            "and `meta/games.csv`: Dragons, Voidgrubs, Rift Herald, Baron, First Tower %, First Blood %, "
            "Blue vs Red side win-rate, deep-Fearless (G3-G5) win-rate, average game duration, gold/vision "
            "tempo, and Objective Control Differential. Optionally pass `opponent_query` for head-to-head comparison."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "team_query": {"type": "string", "description": "Primary team name, substring, or GRID team_id."},
                "opponent_query": {"type": "string", "description": "Optional opponent team for head-to-head comparison."},
            },
            "required": ["team_query"],
        },
    },
    {
        "name": "c9_grid_causal_backtest",
        "description": (
            "Run the strict chronological walk-forward out-of-sample (OOS) benchmark across all valid GRID LoL "
            "series (zero future or target-series leakage), reporting Accuracy, Brier score, and Log-Loss vs "
            "Naive 50/50 and Causal Blue-Side Prior baselines."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "warmup_series": {"type": "integer", "default": 100, "minimum": 0, "maximum": 400},
            },
        },
    },
]

RESOURCES_MANIFEST: list[dict[str, Any]] = [
    {
        "uri": "riftfearless://grid-status",
        "name": "GRID Data Adapter Status",
        "description": "Live readiness of external STL_DATA_DIR mount (live_grid vs builtin_fallback).",
        "mimeType": "application/json",
    },
    {
        "uri": "riftfearless://methodology",
        "name": "C9-RiftFearless Methodology Write-Up",
        "description": "Mathematical formulation of coupled Bo5 Fearless Draft MCTS, Pool-Pinch, and GRID integration.",
        "mimeType": "text/markdown",
    },
]


def _build_state(args: dict[str, Any]) -> FearlessSeriesState:
    st = FearlessSeriesState(
        best_of=int(args.get("best_of", 5)),
        game_number=int(args.get("game_number", 1)),
        first_pick_side=str(args.get("first_pick_side", "BLUE")).upper(),
        fearless_graveyard=set(args.get("fearless_graveyard") or []),
    )
    for ch in args.get("action_history") or []:
        st = st.apply_action(str(ch))
    return st


def _resolve_engine(args: dict[str, Any], adapter: GridScoutingAdapter) -> tuple[FearlessDraftEngine, str]:
    opp_matches = args.get("opponent_matches") or []
    blue_team = args.get("blue_team")
    red_team = args.get("red_team")

    if blue_team or red_team:
        engine, meta = adapter.create_scouted_engine(
            blue_team=str(blue_team or "Cloud9 Kia"),
            red_team=str(red_team or "FlyQuest"),
            include_empirical_matchups=True,
        )
        if opp_matches:
            engine.red_profile = ingest_grid_series_records("ScoutedOpponent", opp_matches)
        return engine, str(meta["source_mode"])

    red_prof = (
        ingest_grid_series_records("ScoutedOpponent", opp_matches)
        if opp_matches
        else TeamScoutingProfile("Opponent")
    )
    return FearlessDraftEngine(red_profile=red_prof), "manual"


def handle_tool_call(
    name: str,
    args: dict[str, Any],
    adapter: GridScoutingAdapter | None = None,
) -> dict[str, Any]:
    grid = adapter or GridScoutingAdapter()

    if name == "c9_fearless_recommend":
        engine, mode = _resolve_engine(args, grid)
        st = _build_state(args)
        recs = engine.recommend(
            st,
            rollouts_per_candidate=int(args.get("rollouts", 32)),
            top_n=int(args.get("top_n", 5)),
        )
        return {
            "scouting_mode": mode,
            "first_pick_side": st.first_pick_side,
            "turn": st.current_turn(),
            "step_index": st.step_index,
            "graveyard_count": len(st.fearless_graveyard),
            "search_stats": engine.last_search_stats,
            "opponent_cliff_report": engine.opponent_pool_cliff_report(st, target_side="RED"),
            "recommendations": [dataclasses.asdict(r) for r in recs],
        }

    if name == "c9_fearless_winrate_curve":
        engine, mode = _resolve_engine(args, grid)
        st = _build_state(args)
        payload = engine.simulate_draft_winrate_curve(
            st, rollouts_per_step=int(args.get("rollouts_per_step", 32))
        )
        payload["scouting_mode"] = mode
        return payload

    if name == "c9_fearless_ingest_grid_scouting":
        prof = ingest_grid_series_records(str(args["team_name"]), list(args.get("matches") or []))
        return {"team_name": prof.team_name, "role_comfort": prof.role_comfort}

    if name == "c9_grid_scout_team":
        team_query = str(args.get("team_query", "Cloud9 Kia"))
        limit = int(args.get("recent_games_limit", 80))
        prof = grid.build_team_scouting_profile(team_query, recent_games_limit=limit)
        engine = FearlessDraftEngine(red_profile=prof)
        cliff = engine.opponent_pool_cliff_report(FearlessSeriesState(best_of=5, game_number=1), target_side="RED")
        return {
            "source_mode": prof.source,
            "team_id": prof.team_id,
            "team_name": prof.team_name,
            "sample_games": prof.sample_games,
            "player_pools": prof.player_pools,
            "role_comfort": prof.role_comfort,
            "game1_fearless_cliff_risk": cliff,
        }

    if name == "c9_grid_replay_series":
        series_id = str(args.get("series_id", "builtin-bo5-demo"))
        rollouts = int(args.get("rollouts_per_step", 16))
        causal = bool(args.get("causal", True))
        return grid.audit_series_drafts(series_id=series_id, rollouts_per_step=rollouts, causal=causal)

    if name == "c9_grid_macro_scouting":
        team_query = str(args.get("team_query", "Cloud9 Kia"))
        opp_query = args.get("opponent_query")
        team_macro = grid.build_team_macro_scouting(team_query)
        if opp_query:
            return {
                "source_mode": grid.source_mode,
                "team": team_macro,
                "opponent": grid.build_team_macro_scouting(str(opp_query)),
            }
        return team_macro

    if name == "c9_grid_causal_backtest":
        warmup = int(args.get("warmup_series", 100))
        return grid.run_causal_walkforward_backtest(warmup_series=warmup)

    raise ValueError(f"Unknown MCP tool: {name}")


def handle_resource_read(uri: str, adapter: GridScoutingAdapter | None = None) -> dict[str, Any]:
    grid = adapter or GridScoutingAdapter()
    if uri == "riftfearless://grid-status":
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": json.dumps(grid.status_summary(), indent=2),
                }
            ]
        }
    if uri == "riftfearless://methodology":
        meth = REPO_ROOT / "METHODOLOGY.md"
        text = meth.read_text(encoding="utf-8") if meth.is_file() else "# C9-RiftFearless Methodology\n"
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "text/markdown",
                    "text": text,
                }
            ]
        }
    raise ValueError(f"Unknown MCP resource URI: {uri}")


def handle_jsonrpc_message(
    msg: dict[str, Any],
    adapter: GridScoutingAdapter | None = None,
) -> dict[str, Any] | None:
    method = msg.get("method")
    req_id = msg.get("id")

    # JSON-RPC notifications have no `id` and expect no response
    if req_id is None:
        return None

    try:
        if method == "initialize":
            result: dict[str, Any] = {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": SERVER_INFO,
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS_MANIFEST}
        elif method == "tools/call":
            params = msg.get("params") or {}
            payload = handle_tool_call(
                str(params.get("name", "")),
                dict(params.get("arguments") or {}),
                adapter=adapter,
            )
            result = {
                "content": [{"type": "text", "text": json.dumps(payload, indent=2)}],
                "isError": False,
            }
        elif method == "resources/list":
            result = {"resources": RESOURCES_MANIFEST}
        elif method == "resources/read":
            params = msg.get("params") or {}
            result = handle_resource_read(str(params.get("uri", "")), adapter=adapter)
        else:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        return {"jsonrpc": "2.0", "id": req_id, "result": result}
    except Exception as exc:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": f"Error: {exc}"}],
                "isError": True,
            },
        }


def serve_stdio() -> None:
    adapter = GridScoutingAdapter()
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        msg = json.loads(line)
        resp = handle_jsonrpc_message(msg, adapter=adapter)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    serve_stdio()
