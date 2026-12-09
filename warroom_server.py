#!/usr/bin/env python3
"""C9-RiftFearless v2 Local War-Room Web & Live GRID API Server (Zero External Dependencies).

Serves `web/index.html` and exposes live JSON endpoints powered by `grid_adapter.py` + `fearless_engine.py`:
  - GET  /api/grid/status        -> STL_DATA_DIR readiness (`live_grid` vs `builtin_fallback`)
  - GET  /api/grid/teams         -> Indexed LoL teams from `meta/teams.csv` (or fallback)
  - GET  /api/grid/series        -> Indexed LoL series from `lol/series.csv` (filterable by `team`, `min_games`, `only_local`)
  - GET  /api/grid/scout         -> Empirical-Bayes scouting profile + starter champion pools (`?team=Cloud9 Kia`)
  - GET  /api/grid/macro         -> Category 2 Macro Scouting KPIs: Dragons, Voidgrubs, Herald, Baron, First Tower, side WR, duration (`?team=...&opponent=...`)
  - GET  /api/grid/backtest      -> Strict causal walk-forward OOS benchmark across all 728 valid GRID LoL series (zero leakage)
  - GET  /api/grid/series-audit  -> Stream `.jsonl.zst` & run strictly causal side-aware Bo5 Fearless MCTS + Macro audit (`?series_id=2953533`)
  - POST /api/recommend          -> Real-time PUCT/UCB1 MCTS + Pro Counter-Matrix + Fearless Pool-Pinch recommendations
  - POST /api/winrate-curve      -> Step-by-step 0..20 MCTS Win-Rate Evolution Curve

Note: `web/index.html` (and `docs/index.html`) also operates 100% standalone on GitHub Pages
without this server by automatically falling back to its built-in client-side engine.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from fearless_engine import FearlessSeriesState
from grid_adapter import GridScoutingAdapter

REPO_ROOT = Path(__file__).resolve().parent
WEB_DIR = REPO_ROOT / "web"


def create_handler(adapter: GridScoutingAdapter):
    # Strictly RAM-only memoization so interactive UI /api/recommend clicks stay <50ms
    engine_cache: dict[tuple[str, str], tuple[Any, dict[str, Any]]] = {}

    def _get_engine(blue_team: str, red_team: str) -> tuple[Any, dict[str, Any]]:
        key = (blue_team.strip().lower(), red_team.strip().lower())
        if key not in engine_cache:
            engine_cache[key] = adapter.create_scouted_engine(blue_team=blue_team, red_team=red_team)
        return engine_cache[key]

    class WarRoomHandler(SimpleHTTPRequestHandler):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, directory=str(WEB_DIR), **kwargs)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

        def _send_json(self, payload: dict[str, Any] | list[Any], status: int = 200) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)

            if parsed.path == "/api/grid/status":
                self._send_json(adapter.status_summary())
                return

            if parsed.path == "/api/grid/teams":
                self._send_json({"mode": adapter.source_mode, "teams": adapter.list_lol_teams()})
                return

            if parsed.path == "/api/grid/series":
                team = (qs.get("team") or [None])[0]
                min_games = int((qs.get("min_games") or ["1"])[0])
                only_local = ((qs.get("only_local") or ["false"])[0]).lower() == "true"
                limit = int((qs.get("limit") or ["25"])[0])
                rows = adapter.list_lol_series(
                    team_filter=team,
                    min_games=min_games,
                    only_local_feeds=only_local,
                    limit=limit,
                )
                self._send_json({"mode": adapter.source_mode, "series": rows})
                return

            if parsed.path == "/api/grid/scout":
                team_q = (qs.get("team") or ["Cloud9 Kia"])[0]
                prof = adapter.build_team_scouting_profile(team_q)
                self._send_json(
                    {
                        "source_mode": prof.source,
                        "team_id": prof.team_id,
                        "team_name": prof.team_name,
                        "sample_games": prof.sample_games,
                        "overall_win_rate": prof.overall_win_rate,
                        "player_pools": prof.player_pools,
                        "role_comfort": prof.role_comfort,
                    }
                )
                return

            if parsed.path == "/api/grid/macro":
                team_q = (qs.get("team") or ["Cloud9 Kia"])[0]
                opp_q = (qs.get("opponent") or [None])[0]
                team_macro = adapter.build_team_macro_scouting(team_q)
                if opp_q:
                    opp_macro = adapter.build_team_macro_scouting(opp_q)
                    self._send_json(
                        {
                            "source_mode": adapter.source_mode,
                            "team": team_macro,
                            "opponent": opp_macro,
                        }
                    )
                else:
                    self._send_json(team_macro)
                return

            if parsed.path == "/api/grid/backtest":
                warmup = int((qs.get("warmup_series") or ["100"])[0])
                self._send_json(adapter.run_causal_walkforward_backtest(warmup_series=warmup))
                return

            if parsed.path == "/api/grid/series-audit":
                sid = (qs.get("series_id") or ["builtin-bo5-demo"])[0]
                rollouts = int((qs.get("rollouts") or ["12"])[0])
                causal = ((qs.get("causal") or ["true"])[0]).lower() != "false"
                try:
                    audit = adapter.audit_series_drafts(series_id=sid, rollouts_per_step=rollouts, causal=causal)
                    self._send_json(audit)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=400)
                return

            super().do_GET()

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}

            try:
                engine, meta = _get_engine(
                    blue_team=str(body.get("blue_team", "Cloud9 Kia")),
                    red_team=str(body.get("red_team", "FlyQuest")),
                )
                st = FearlessSeriesState(
                    best_of=int(body.get("best_of", 5)),
                    game_number=int(body.get("game_number", 1)),
                    first_pick_side=str(body.get("first_pick_side", "BLUE")).upper(),
                    fearless_graveyard=set(body.get("fearless_graveyard") or []),
                )
                for ch in body.get("action_history") or []:
                    st = st.apply_action(str(ch))

                cliff_side = str(body.get("target_cliff_side", "RED")).upper()
                if parsed.path == "/api/recommend":
                    recs = engine.recommend(
                        st,
                        rollouts_per_candidate=int(body.get("rollouts", 24)),
                        top_n=int(body.get("top_n", 5)),
                    )
                    self._send_json(
                        {
                            "meta": meta,
                            "turn": st.current_turn(),
                            "search_stats": engine.last_search_stats,
                            "opponent_cliff_report": engine.opponent_pool_cliff_report(st, target_side=cliff_side),
                            "recommendations": [dataclasses.asdict(r) for r in recs],
                        }
                    )
                    return

                if parsed.path == "/api/winrate-curve":
                    curve = engine.simulate_draft_winrate_curve(
                        st, rollouts_per_step=int(body.get("rollouts_per_step", 24))
                    )
                    curve["opponent_cliff_report"] = engine.opponent_pool_cliff_report(st, target_side=cliff_side)
                    curve["meta"] = meta
                    self._send_json(curve)
                    return

                self._send_json({"error": f"Unknown endpoint: {parsed.path}"}, status=404)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=400)

    return WarRoomHandler


def main() -> None:
    parser = argparse.ArgumentParser(description="Launch C9-RiftFearless v2 War-Room Server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--data-dir", default=None, help="Override STL_DATA_DIR path")
    args = parser.parse_args()

    adapter = GridScoutingAdapter(data_dir=args.data_dir)
    status = adapter.status_summary()
    print(f"C9-RiftFearless v2 War-Room starting on http://{args.host}:{args.port} (mode={status['mode']})")
    server = ThreadingHTTPServer((args.host, args.port), create_handler(adapter))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
