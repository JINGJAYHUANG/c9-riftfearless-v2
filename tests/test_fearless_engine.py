from __future__ import annotations

import csv
import http.client
import json
import subprocess
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pytest

from fearless_engine import (
    DEFAULT_META_POOL,
    FearlessDraftEngine,
    FearlessSeriesState,
    TOURNAMENT_DRAFT_STEPS,
    canonicalize_champion,
    ingest_grid_series_records,
    tournament_draft_steps,
)
from grid_adapter import GridScoutingAdapter, _find_zstd_binary, parse_grid_series_stream
from warroom_server import create_handler


def test_20_step_tournament_draft_and_fearless_cross_game_graveyard() -> None:
    state = FearlessSeriesState(best_of=5, game_number=1)
    names = [c.name for c in DEFAULT_META_POOL[:20]]
    for idx, ch in enumerate(names):
        assert state.current_turn() == TOURNAMENT_DRAFT_STEPS[idx]
        state = state.apply_action(ch)

    assert state.is_complete
    assert len(state.blue_picks) == 5
    assert len(state.red_picks) == 5
    assert len(state.blue_bans) == 5
    assert len(state.red_bans) == 5

    g1_picks = set(state.blue_picks) | set(state.red_picks)
    g1_bans = set(state.blue_bans) | set(state.red_bans)

    g2 = state.advance_to_next_game()
    assert g2.game_number == 2
    assert g2.fearless_graveyard == g1_picks
    assert not (g2.fearless_graveyard & g1_bans)

    picked_champ = next(iter(g1_picks))
    with pytest.raises(ValueError, match="unavailable"):
        g2.apply_action(picked_champ)


def test_full_5_game_bo5_fearless_graveyard_progression() -> None:
    assert len(DEFAULT_META_POOL) >= 70
    state = FearlessSeriesState(best_of=5, game_number=1)
    all_picks: list[str] = []

    for g in range(1, 6):
        assert state.game_number == g
        assert len(state.fearless_graveyard) == (g - 1) * 10
        avail = [c.name for c in DEFAULT_META_POOL if c.name not in state.unavailable_champions()]
        assert len(avail) >= 20
        for ch in avail[:20]:
            state = state.apply_action(ch)
        assert state.is_complete
        all_picks.extend(state.blue_picks + state.red_picks)
        if g < 5:
            state = state.advance_to_next_game()

    assert len(all_picks) == 50
    assert len(set(all_picks)) == 50


def test_2026_first_selection_red_first_pick_order() -> None:
    red_steps = tournament_draft_steps("RED")
    assert len(red_steps) == 20
    assert red_steps[0] == ("RED", "BAN")
    assert red_steps[6] == ("RED", "PICK")
    assert red_steps[7] == ("BLUE", "PICK")
    assert red_steps[8] == ("BLUE", "PICK")
    assert red_steps[12] == ("BLUE", "BAN")
    assert red_steps[19] == ("BLUE", "PICK")

    st = FearlessSeriesState(best_of=5, game_number=1, first_pick_side="RED")
    for ch in [c.name for c in DEFAULT_META_POOL[:20]]:
        st = st.apply_action(ch)
    assert st.is_complete
    assert st.red_picks[0] == DEFAULT_META_POOL[6].name
    assert st.blue_picks[0] == DEFAULT_META_POOL[7].name


def test_canonical_champion_aliases_and_dynamic_registration() -> None:
    assert canonicalize_champion("KSante") == "K'Sante"
    assert canonicalize_champion("Renata") == "Renata Glasc"
    assert canonicalize_champion("XinZhao") == "Xin Zhao"
    assert canonicalize_champion("MissFortune") == "Miss Fortune"

    engine = FearlessDraftEngine()
    spec = engine.ensure_champion("Yunara")
    assert spec.name == "Yunara"
    assert "BOT" in spec.roles
    custom = engine.ensure_champion("FutureChamp2027")
    assert custom.name == "FutureChamp2027"
    assert engine.role_flex_entropy("FutureChamp2027") >= 0.0


def test_series_pinch_prioritizes_shallow_opponent_comfort_pool() -> None:
    opp_matches = [
        {"picks": [{"role": "BOT", "champion": "Ashe", "won": True}]} for _ in range(6)
    ] + [
        {"picks": [{"role": "BOT", "champion": "Kalista", "won": True}]} for _ in range(5)
    ]
    red_prof = ingest_grid_series_records("ShallowBotTeam", opp_matches)
    assert red_prof.role_comfort["BOT"]["Ashe"] > 0.20

    engine = FearlessDraftEngine(red_profile=red_prof)
    state = FearlessSeriesState(best_of=5, game_number=2, fearless_graveyard={"Kalista"})
    pinch_ashe = engine.compute_series_pinch_bonus(state, "Ashe", acting_side="BLUE", action_type="BAN")
    pinch_ezreal = engine.compute_series_pinch_bonus(state, "Ezreal", acting_side="BLUE", action_type="BAN")
    assert pinch_ashe > pinch_ezreal + 0.03

    recs = engine.recommend(state, rollouts_per_candidate=20, top_n=5, seed=7)
    assert len(recs) == 5
    assert recs[0].acting_side == "BLUE"
    assert recs[0].action_type == "BAN"
    assert 0.0 < recs[0].game_win_prob < 1.0
    assert recs[0].composite_series_ev >= recs[-1].composite_series_ev


def test_opponent_pool_cliff_report_detects_exhaustion() -> None:
    opp_matches = [
        {"picks": [{"role": "BOT", "champion": "Ashe", "won": True}]} for _ in range(5)
    ] + [
        {"picks": [{"role": "BOT", "champion": "Kalista", "won": True}]} for _ in range(5)
    ]
    engine = FearlessDraftEngine(red_profile=ingest_grid_series_records("ShallowBot", opp_matches))
    st_g1 = FearlessSeriesState(best_of=5, game_number=1)
    cliff_g1 = engine.opponent_pool_cliff_report(st_g1, target_side="RED")
    assert cliff_g1["BOT"]["status"] == "PINCH_CLIFF"

    st_g3 = FearlessSeriesState(best_of=5, game_number=3, fearless_graveyard={"Ashe", "Kalista"})
    cliff_g3 = engine.opponent_pool_cliff_report(st_g3, target_side="RED")
    assert cliff_g3["BOT"]["status"] == "EXHAUSTED"
    assert cliff_g3["BOT"]["remaining_comfort_count"] == 0


def test_pro_counter_matrix_and_mcts_winrate_evolution_curve() -> None:
    engine = FearlessDraftEngine()
    edges = engine.matchup_edge_breakdown(
        ["KSante", "Sejuani", "Galio", "Jinx", "Poppy"],
        ["Ambessa", "Vi", "Ahri", "Kalista", "Rakan"],
    )
    blue_counter_weight = sum(
        float(e["delta_log_odds"]) for e in edges if e["side"] == "BLUE" and e["kind"] == "COUNTER"
    )
    assert blue_counter_weight >= 0.55

    st = FearlessSeriesState(best_of=5, game_number=1)
    scripted_actions = [
        "Rumble", "Azir", "Orianna", "Rell", "Skarner", "Maokai",
        "Vi", "Ambessa", "Kalista", "Poppy",
    ]
    for ch in scripted_actions:
        st = st.apply_action(ch)

    curve_report = engine.simulate_draft_winrate_curve(st, rollouts_per_step=28, seed=42)
    pts = curve_report["curve"]
    assert len(pts) == 11
    for pt in pts:
        assert pt["ci90_low"] <= pt["blue_win_prob"] <= pt["ci90_high"]
    assert pts[10]["blue_win_prob"] > pts[9]["blue_win_prob"]
    assert curve_report["turning_point"]["step"] >= 1


def test_smooth_tanh_matchup_calibration_prevents_logit_blowup() -> None:
    emp_counters = {
        (b, r): (0.14, "synthetic high edge")
        for b in ["K'Sante", "Vi", "Orianna", "Jinx", "Poppy"]
        for r in ["Gnar", "Xin Zhao", "Ahri", "Varus", "Rakan"]
    }
    engine = FearlessDraftEngine(empirical_counters=emp_counters)
    st = FearlessSeriesState(
        blue_picks=["K'Sante", "Vi", "Orianna", "Jinx", "Poppy"],
        red_picks=["Gnar", "Xin Zhao", "Ahri", "Varus", "Rakan"],
    )
    wp = engine.evaluate_completed_draft_blue_win_prob(st)
    # Without tanh saturation, 25*0.14=3.5 log-odds would pin wp > 0.998
    assert 0.55 < wp < 0.92


def test_bo5_series_pinch_forecast_runs_all_5_games() -> None:
    engine = FearlessDraftEngine()
    forecast = engine.simulate_bo5_series_pinch_forecast(rollouts_per_candidate=4, seed=11, max_games=5)
    assert len(forecast) == 5
    assert [row["graveyard_size_entering_game"] for row in forecast] == [0, 10, 20, 30, 40]
    all_picks = [ch for row in forecast for ch in (row["blue_picks"] + row["red_picks"])]
    assert len(set(all_picks)) == 50


def test_grid_stream_parser_handles_multi_session_and_rollback() -> None:
    # Synthetic non-GRID envelopes verifying AGENTS.md caveats: multi-session reset & series-!started-game rollback
    envelopes = [
        {"sequenceNumber": 1, "seriesId": "synth-99", "events": [{"type": "grid-started-feed"}]},
        {
            "sequenceNumber": 2,
            "seriesId": "synth-99",
            "events": [
                {"type": "series-!started-game", "target": {"id": "abandoned-g1"}},
                {
                    "type": "series-ended-game",
                    "includesFullState": True,
                    "seriesState": {
                        "id": "synth-99",
                        "format": "best-of-3",
                        "valid": True,
                        "finished": True,
                        "teams": [{"id": "1", "name": "Alpha"}, {"id": "2", "name": "Beta"}],
                        "games": [
                            {"id": "abandoned-g1", "sequenceNumber": 1, "teams": [], "draftActions": []},
                            {
                                "id": "real-g1",
                                "sequenceNumber": 1,
                                "titleVersion": {"name": "16.10"},
                                "teams": [
                                    {"id": "1", "name": "Alpha", "side": "blue", "won": True, "score": 14},
                                    {"id": "2", "name": "Beta", "side": "red", "won": False, "score": 5},
                                ],
                                "draftActions": [
                                    {"sequenceNumber": 1, "type": "ban", "drafter": {"id": "1"}, "draftable": {"name": "Varus"}},
                                    {"sequenceNumber": 2, "type": "pick", "drafter": {"id": "1"}, "draftable": {"name": "K'Sante"}},
                                    {"sequenceNumber": 3, "type": "pick", "drafter": {"id": "2"}, "draftable": {"name": "Rumble"}},
                                ],
                            },
                        ],
                    },
                },
            ],
        },
        # Second invalid feed session restarting sequenceNumber at 1 (mirrors 2885343 caveat)
        {"sequenceNumber": 1, "seriesId": "synth-99", "events": [{"type": "grid-started-feed"}]},
        {
            "sequenceNumber": 2,
            "seriesId": "synth-99",
            "events": [
                {
                    "type": "grid-ended-feed",
                    "includesFullState": True,
                    "seriesState": {"id": "synth-99", "valid": False, "finished": False, "games": []},
                }
            ],
        },
    ]

    replay = parse_grid_series_stream(iter(envelopes), series_id_hint="synth-99", source_mode="synthetic_feed")
    assert replay.session_count == 2
    assert replay.valid is True
    assert replay.rolled_back_games == ["abandoned-g1"]
    assert len(replay.games) == 1
    assert replay.games[0].game_id == "real-g1"
    assert replay.games[0].blue_picks == ["K'Sante"]
    assert replay.games[0].red_picks == ["Rumble"]


def test_grid_adapter_builtin_fallback_when_stl_data_dir_unmounted(tmp_path: Path) -> None:
    adapter = GridScoutingAdapter(data_dir=tmp_path / "missing_grid_dir")
    assert adapter.is_live_available is False
    status = adapter.status_summary()
    assert status["mode"] == "builtin_fallback"

    prof = adapter.build_team_scouting_profile("Cloud9 Kia")
    assert prof.source == "builtin_fallback"
    assert prof.team_name == "Cloud9 Kia"
    assert prof.role_comfort["JNG"]["Vi"] > 0.15

    audit = adapter.audit_series_drafts("builtin-bo5-demo", rollouts_per_step=8)
    assert audit["source_mode"] == "builtin_fallback"
    assert len(audit["games"]) == 2
    assert audit["fearless_violation_count"] == 0


def test_grid_adapter_mock_stl_data_dir_end_to_end(tmp_path: Path) -> None:
    meta = tmp_path / "meta"
    lol = tmp_path / "lol"
    meta.mkdir()
    lol.mkdir()

    with (meta / "teams.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["title", "team_id", "name", "other_names", "series_count", "events", "first_seen", "last_seen"])
        w.writerow(["lol", "100", "Mock Cloud9", "", "10", "Mock LCS", "2026-01-01", "2026-05-01"])
        w.writerow(["lol", "200", "Mock Rival", "", "10", "Mock LCS", "2026-01-01", "2026-05-01"])

    with (meta / "games.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["title", "series_id", "game_id", "game_number", "map", "patch", "started_at", "finished", "winner_team_id", "team1_id", "team1_name", "team1_side", "team1_score", "team2_id", "team2_name", "team2_side", "team2_score", "session", "session_valid"])
        for i in range(1, 10):
            w.writerow(["lol", f"s{i}", f"g{i}", "1", "Summoner's Rift", "16.10", f"2026-05-0{i}T00:00:00Z", "True", "100", "100", "Mock Cloud9", "blue", "15", "200", "Mock Rival", "red", "5", "1", "True"])
        # Invalid game that MUST be excluded
        w.writerow(["lol", "s_bad", "g_bad", "1", "Summoner's Rift", "16.10", "2026-05-10T00:00:00Z", "True", "200", "100", "Mock Cloud9", "blue", "0", "200", "Mock Rival", "red", "1", "1", "False"])

    with (meta / "rosters.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["title", "series_id", "game_id", "game_number", "team_id", "team_name", "side", "player_id", "player_name", "character_id", "character_name", "participation_status", "session"])
        c9_roster = [("p1", "TopA", "Rumble"), ("p2", "JngA", "Vi"), ("p3", "MidA", "Orianna"), ("p4", "BotA", "Ashe"), ("p5", "SupA", "Poppy")]
        opp_roster = [("q1", "TopB", "K'Sante"), ("q2", "JngB", "Skarner"), ("q3", "MidB", "Azir"), ("q4", "BotB", "Kalista"), ("q5", "SupB", "Rell")]
        for i in range(1, 10):
            for pid, pn, ch in c9_roster:
                w.writerow(["lol", f"s{i}", f"g{i}", "1", "100", "Mock Cloud9", "blue", pid, pn, ch, ch, "active", "1"])
            for pid, pn, ch in opp_roster:
                w.writerow(["lol", f"s{i}", f"g{i}", "1", "200", "Mock Rival", "red", pid, pn, ch, ch, "active", "1"])

    with (lol / "series.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["series_id", "event", "stage", "scheduled_start", "teams", "file"])
        w.writerow(["s1", "Mock LCS", "Playoffs", "2026-05-01T00:00:00Z", "Mock Cloud9 vs Mock Rival", "lol/events_s1_grid.jsonl.zst"])

    adapter = GridScoutingAdapter(data_dir=tmp_path)
    assert adapter.is_live_available is True
    prof = adapter.build_team_scouting_profile("Mock Cloud9")
    assert prof.sample_games == 9  # invalid game g_bad excluded!
    assert prof.player_pools["TOP"]["player_name"] == "TopA"
    assert prof.player_pools["JNG"]["player_name"] == "JngA"
    assert prof.role_comfort["JNG"]["Vi"] > 0.20

    emp_c, emp_s = adapter.extract_empirical_matchup_matrices(min_pair_games=8)
    assert ("Rumble", "K'Sante") in emp_c
    assert frozenset({"Vi", "Orianna"}) in emp_s


def test_grid_adapter_live_external_stl_data_dir_when_present() -> None:
    adapter = GridScoutingAdapter()
    if not adapter.is_live_available:
        assert adapter.source_mode == "builtin_fallback"
        return

    status = adapter.status_summary()
    assert status["mode"] == "live_grid"
    assert status["lol_teams_indexed"] >= 30
    assert status["lol_series_indexed"] >= 500

    c9 = adapter.build_team_scouting_profile("Cloud9 Kia")
    assert c9.sample_games >= 40
    assert c9.team_id == "47351"
    assert len(c9.player_pools) == 5

    # If the 5-game Cloud9 Kia vs FlyQuest feed is checked out externally, stream & verify it
    if (adapter.data_dir / "lol" / "events_2953533_grid.jsonl.zst").is_file():
        replay = adapter.parse_series_feed("2953533")
        assert len(replay.games) == 5
        assert replay.total_unique_picks == 50
        assert replay.fearless_violation_count == 0
        assert replay.games[0].first_pick_side == "RED"


def test_jetbrains_mcp_server_stdio_jsonrpc_protocol_all_5_tools() -> None:
    mcp_script = ROOT / "jetbrains_mcp_server.py"
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "resources/list"},
        {"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": "riftfearless://grid-status"}},
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "c9_fearless_winrate_curve",
                "arguments": {
                    "best_of": 5,
                    "game_number": 2,
                    "fearless_graveyard": ["Azir", "Orianna"],
                    "action_history": ["Rumble", "Rell", "Skarner", "Maokai", "Ashe", "Varus", "Vi", "Ambessa", "Kalista", "Poppy"],
                    "rollouts_per_step": 12,
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "c9_grid_scout_team",
                "arguments": {"team_query": "Cloud9 Kia", "recent_games_limit": 40},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "c9_fearless_recommend",
                "arguments": {
                    "best_of": 5,
                    "game_number": 3,
                    "first_pick_side": "RED",
                    "fearless_graveyard": ["Azir", "Orianna", "Vi", "Skarner"],
                    "top_n": 3,
                    "rollouts": 10,
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {
                "name": "c9_grid_replay_series",
                "arguments": {"series_id": "builtin-bo5-demo", "rollouts_per_step": 6},
            },
        },
    ]
    stdin_payload = "\n".join(json.dumps(r) for r in requests) + "\n"
    proc = subprocess.run(
        [sys.executable, str(mcp_script)],
        input=stdin_payload,
        text=True,
        capture_output=True,
        timeout=30,
        check=True,
    )
    lines = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
    assert len(lines) == 8  # notification produces no response
    assert lines[0]["result"]["serverInfo"]["name"] == "c9-riftfearless-jetbrains-mcp"
    assert lines[0]["result"]["serverInfo"]["version"] == "2.0.0"

    tool_names = [t["name"] for t in lines[1]["result"]["tools"]]
    for expected in (
        "c9_fearless_recommend",
        "c9_fearless_winrate_curve",
        "c9_fearless_ingest_grid_scouting",
        "c9_grid_scout_team",
        "c9_grid_replay_series",
        "c9_grid_macro_scouting",
        "c9_grid_causal_backtest",
    ):
        assert expected in tool_names

    assert len(lines[2]["result"]["resources"]) == 2
    grid_status = json.loads(lines[3]["result"]["contents"][0]["text"])
    assert grid_status["mode"] in ("live_grid", "builtin_fallback")

    curve_payload = json.loads(lines[4]["result"]["content"][0]["text"])
    assert curve_payload["graveyard_count"] == 2
    assert len(curve_payload["curve"]) == 11

    scout_payload = json.loads(lines[5]["result"]["content"][0]["text"])
    assert "Cloud9" in scout_payload["team_name"]

    rec_payload = json.loads(lines[6]["result"]["content"][0]["text"])
    assert rec_payload["first_pick_side"] == "RED"
    assert len(rec_payload["recommendations"]) == 3

    replay_payload = json.loads(lines[7]["result"]["content"][0]["text"])
    assert replay_payload["fearless_violation_count"] == 0


def test_jetbrains_mcp_error_handling_unknown_tool_and_method() -> None:
    from jetbrains_mcp_server import handle_jsonrpc_message

    resp_bad_method = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 99, "method": "no/such_method"})
    assert resp_bad_method is not None
    assert resp_bad_method["error"]["code"] == -32601

    resp_bad_tool = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 100, "method": "tools/call", "params": {"name": "nonexistent_tool", "arguments": {}}}
    )
    assert resp_bad_tool is not None
    assert resp_bad_tool["result"]["isError"] is True


def test_warroom_http_server_endpoints(tmp_path: Path) -> None:
    adapter = GridScoutingAdapter(data_dir=tmp_path / "missing_dir")
    server = ThreadingHTTPServer(("127.0.0.1", 0), create_handler(adapter))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/api/grid/status")
        resp = conn.getresponse()
        assert resp.status == 200
        st = json.loads(resp.read().decode("utf-8"))
        assert st["mode"] == "builtin_fallback"

        conn.request("GET", "/api/grid/scout?team=Cloud9%20Kia")
        resp = conn.getresponse()
        assert resp.status == 200
        sc = json.loads(resp.read().decode("utf-8"))
        assert sc["team_name"] == "Cloud9 Kia"

        payload = json.dumps(
            {"best_of": 5, "game_number": 2, "fearless_graveyard": ["Azir"], "top_n": 3, "rollouts": 8}
        ).encode("utf-8")
        conn.request("POST", "/api/recommend", body=payload, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        assert resp.status == 200
        rec = json.loads(resp.read().decode("utf-8"))
        assert len(rec["recommendations"]) == 3
        assert rec["search_stats"]["algorithm"] == "PUCT/UCB1-MCTS"
        assert rec["search_stats"]["max_tree_depth"] >= 2

        conn.request("GET", "/api/grid/macro?team=Cloud9%20Kia&opponent=FlyQuest")
        resp = conn.getresponse()
        assert resp.status == 200
        mac = json.loads(resp.read().decode("utf-8"))
        assert mac["team"]["team_name"] == "Cloud9 Kia"
        assert mac["opponent"]["team_name"] == "FlyQuest"
        assert mac["team"]["avg_dragons"] > 0

        conn.request("GET", "/api/grid/backtest")
        resp = conn.getresponse()
        assert resp.status == 200
        bt = json.loads(resp.read().decode("utf-8"))
        assert bt["causal_zero_leakage"] is True
        conn.close()
    finally:
        server.shutdown()
        server.server_close()


def test_web_and_docs_html_parity_and_no_pii_leaks() -> None:
    web_html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    docs_html = (ROOT / "docs" / "index.html").read_text(encoding="utf-8")
    assert web_html == docs_html

    for req_file in (
        ROOT / "LICENSE",
        ROOT / "METHODOLOGY.md",
        ROOT / "AI_SHOWCASE.md",
        ROOT / ".junie" / "guidelines.md",
        ROOT / ".idea" / "runConfigurations" / "Pytest_Full_Suite.xml",
        ROOT / ".idea" / "runConfigurations" / "JetBrains_MCP_Server.xml",
        ROOT / ".idea" / "runConfigurations" / "War_Room_Server.xml",
    ):
        assert req_file.is_file(), f"Missing required deliverable: {req_file}"

    # Verify zero host home path leaks anywhere in project text files
    forbidden_home = "/" + "Users/"
    text_exts = {".py", ".md", ".html", ".xml", ".iml", ".toml", ".json", ".txt"}
    for p in ROOT.rglob("*"):
        if any(part in {".git", "__pycache__", ".pytest_cache", "demo_frames"} for part in p.parts):
            continue
        if p.is_file() and (p.suffix in text_exts or p.name in {"LICENSE", ".gitignore"}):
            content = p.read_text(encoding="utf-8", errors="ignore")
            assert forbidden_home not in content, f"Host home path leaked in {p.relative_to(ROOT)}"


def test_zero_grid_data_redistribution_hygiene() -> None:
    """Hard license compliance guard: ZERO raw or derived GRID data files inside repository."""
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    for required_rule in (
        "stl-hackathon-2026-grid-starter/",
        "*.zst",
        "*.jsonl",
        "meta/",
        "series.csv",
        "*.parquet",
        "*.sqlite",
        "*.duckdb",
    ):
        assert required_rule in gitignore, f".gitignore missing required GRID rule: {required_rule}"

    forbidden_exts = {".zst", ".jsonl", ".parquet", ".sqlite", ".sqlite3", ".duckdb"}
    forbidden_names = {"series.csv", "teams.csv", "players.csv", "games.csv", "rosters.csv", "characters.csv", "tournaments.csv"}

    for p in ROOT.rglob("*"):
        if ".git" in p.parts:
            continue
        if p.is_file():
            assert p.suffix.lower() not in forbidden_exts, f"Forbidden GRID data file in repo: {p}"
            assert p.name.lower() not in forbidden_names, f"Forbidden GRID metadata CSV in repo: {p}"
            assert "stl-hackathon-2026-grid-starter" not in p.parts, f"GRID starter dir inside repo: {p}"
            assert "meta" not in p.relative_to(ROOT).parts, f"meta/ directory inside repo: {p}"


def test_puct_mcts_multi_ply_tree_depth_and_visit_allocation() -> None:
    """Verify recommend() executes genuine multi-ply PUCT/UCB1 tree search (not flat 1-ply rollouts)."""
    engine = FearlessDraftEngine()
    st = FearlessSeriesState(best_of=5, game_number=3, first_pick_side="RED", fearless_graveyard={"Azir", "Orianna", "Vi", "Skarner"})
    recs = engine.recommend(st, rollouts_per_candidate=24, top_n=5, seed=99)
    stats = engine.last_search_stats

    assert stats["algorithm"] == "PUCT/UCB1-MCTS"
    assert int(stats["total_simulations"]) >= 64
    assert int(stats["max_tree_depth"]) >= 2
    assert int(stats["nodes_expanded"]) > int(stats["root_children"])
    assert len(recs) == 5
    assert all(r.tree_visits >= 1 for r in recs)
    assert any(r.max_tree_depth >= 2 for r in recs)


def test_strict_causal_cutoffs_prevent_target_series_and_future_leakage(tmp_path: Path) -> None:
    """Verify exclude_series_id + as_of_started_at strictly exclude target and future series."""
    meta = tmp_path / "meta"
    lol = tmp_path / "lol"
    meta.mkdir()
    lol.mkdir()

    with (meta / "teams.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["title", "team_id", "name", "other_names", "series_count", "events", "first_seen", "last_seen"])
        w.writerow(["lol", "10", "Team Alpha", "", "3", "Mock LCS", "2026-01-01", "2026-05-01"])
        w.writerow(["lol", "20", "Team Beta", "", "3", "Mock LCS", "2026-01-01", "2026-05-01"])

    with (meta / "games.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["title", "series_id", "game_id", "game_number", "map", "patch", "started_at", "finished", "winner_team_id", "team1_id", "team1_name", "team1_side", "team1_score", "team2_id", "team2_name", "team2_side", "team2_score", "session", "session_valid"])
        # s1: earlier (Alpha wins with Rumble)
        w.writerow(["lol", "s1", "g1", "1", "Summoner's Rift", "16.10", "2026-05-01T10:00:00Z", "True", "10", "10", "Team Alpha", "blue", "18", "20", "Team Beta", "red", "4", "1", "True"])
        # s2: target series (Alpha loses with Gnar)
        w.writerow(["lol", "s2", "g2", "1", "Summoner's Rift", "16.10", "2026-05-05T10:00:00Z", "True", "20", "10", "Team Alpha", "blue", "5", "20", "Team Beta", "red", "15", "1", "True"])
        # s3: future series (Alpha wins with Sion)
        w.writerow(["lol", "s3", "g3", "1", "Summoner's Rift", "16.10", "2026-05-10T10:00:00Z", "True", "10", "10", "Team Alpha", "red", "20", "20", "Team Beta", "blue", "8", "1", "True"])

    with (meta / "rosters.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["title", "series_id", "game_id", "game_number", "team_id", "team_name", "side", "player_id", "player_name", "character_id", "character_name", "participation_status", "session"])
        configs = [
            ("s1", "g1", ["Rumble", "Vi", "Orianna", "Ashe", "Poppy"], ["K'Sante", "Skarner", "Azir", "Kalista", "Rell"]),
            ("s2", "g2", ["Gnar", "Sejuani", "Ahri", "Varus", "Braum"], ["Renekton", "Xin Zhao", "Viktor", "Jinx", "Alistar"]),
            ("s3", "g3", ["Sion", "Nocturne", "Taliyah", "Corki", "Nautilus"], ["Ornn", "Maokai", "Syndra", "Ezreal", "Rakan"]),
        ]
        for sid, gid, a_ch, b_ch in configs:
            for i, ch in enumerate(a_ch, 1):
                w.writerow(["lol", sid, gid, "1", "10", "Team Alpha", "blue", f"a{i}", f"Alpha{i}", ch, ch, "active", "1"])
            for i, ch in enumerate(b_ch, 1):
                w.writerow(["lol", sid, gid, "1", "20", "Team Beta", "red", f"b{i}", f"Beta{i}", ch, ch, "active", "1"])

    adapter = GridScoutingAdapter(data_dir=tmp_path)
    s2_ts = adapter.get_series_start_timestamp("s2")
    assert s2_ts == "2026-05-05T10:00:00Z"

    causal_prof = adapter.build_team_scouting_profile("Team Alpha", exclude_series_id="s2", as_of_started_at=s2_ts)
    assert causal_prof.sample_games == 1
    assert "Rumble" in causal_prof.role_comfort["TOP"]
    assert "Gnar" not in causal_prof.role_comfort["TOP"]  # target series excluded
    assert "Sion" not in causal_prof.role_comfort["TOP"]  # future series excluded

    bt = adapter.run_causal_walkforward_backtest(warmup_series=1, use_cache=False)
    assert bt["causal_zero_leakage"] is True
    assert bt["series_evaluated"] == 3
    assert bt["games_evaluated"] == 3


def test_macro_telemetry_extraction_and_zstd_fallback_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify Category 2 Macro objective parsing and zstd fallback binary resolution."""
    envelopes = [
        {
            "sequenceNumber": 1,
            "seriesId": "macro-synth",
            "events": [
                {
                    "type": "series-ended-game",
                    "includesFullState": True,
                    "seriesState": {
                        "id": "macro-synth",
                        "format": "best-of-3",
                        "valid": True,
                        "finished": True,
                        "teams": [{"id": "1", "name": "Cloud9 Kia"}, {"id": "2", "name": "FlyQuest"}],
                        "games": [
                            {
                                "id": "mg1",
                                "sequenceNumber": 1,
                                "duration": "PT28M15.4S",
                                "clock": {"currentSeconds": 1695},
                                "titleVersion": {"name": "16.10"},
                                "teams": [
                                    {
                                        "id": "1", "name": "Cloud9 Kia", "side": "blue", "won": True, "kills": 16, "deaths": 5,
                                        "totalMoneyEarned": 62000, "visionScorePerMinute": 9.2, "firstKill": True,
                                        "objectives": [
                                            {"type": "slayDragon", "completionCount": 4, "completedFirst": True},
                                            {"type": "slayVoidGrub", "completionCount": 3, "completedFirst": True},
                                            {"type": "slayRiftHerald", "completionCount": 1, "completedFirst": True},
                                            {"type": "slayBaron", "completionCount": 1, "completedFirst": True},
                                            {"type": "destroyTower", "completionCount": 9, "completedFirst": True},
                                        ],
                                    },
                                    {
                                        "id": "2", "name": "FlyQuest", "side": "red", "won": False, "kills": 5, "deaths": 16,
                                        "totalMoneyEarned": 51000, "visionScorePerMinute": 8.1, "firstKill": False,
                                        "objectives": [
                                            {"type": "slayDragon", "completionCount": 1, "completedFirst": False},
                                            {"type": "destroyTower", "completionCount": 2, "completedFirst": False},
                                        ],
                                    },
                                ],
                                "draftActions": [
                                    {"sequenceNumber": 1, "type": "pick", "drafter": {"id": "1"}, "draftable": {"name": "Rumble"}},
                                    {"sequenceNumber": 2, "type": "pick", "drafter": {"id": "2"}, "draftable": {"name": "Swain"}},
                                ],
                            }
                        ],
                    },
                }
            ],
        }
    ]
    replay = parse_grid_series_stream(iter(envelopes), series_id_hint="macro-synth", source_mode="synthetic_feed")
    g = replay.games[0]
    assert g.duration_seconds == 1695
    assert g.blue_macro["dragons"] == 4
    assert g.blue_macro["voidgrubs"] == 3
    assert g.blue_macro["heralds"] == 1
    assert g.blue_macro["barons"] == 1
    assert g.blue_macro["towers"] == 9
    assert g.blue_macro["first_tower"] is True
    assert g.objective_control_diff_blue > 10.0

    # Verify fallback lookup still finds standard /opt/homebrew/bin/zstd or /usr/local/bin/zstd if PATH omits it
    monkeypatch.setattr("grid_adapter.shutil.which", lambda _name: None)
    fallback_bin = _find_zstd_binary()
    if any(Path(c).is_file() for c in ("/opt/homebrew/bin/zstd", "/usr/local/bin/zstd", "/usr/bin/zstd")):
        assert fallback_bin is not None


def test_live_grid_causal_backtest_and_macro_scouting_when_present() -> None:
    """When external STL_DATA_DIR is mounted, verify strict causal 728-series OOS & live Macro KPIs."""
    adapter = GridScoutingAdapter()
    if not adapter.is_live_available:
        mac = adapter.build_team_macro_scouting("Cloud9 Kia")
        assert mac["source_mode"] == "builtin_fallback"
        assert mac["avg_dragons"] > 0
        return

    c9_macro = adapter.build_team_macro_scouting("Cloud9 Kia")
    assert c9_macro["source_mode"] == "live_grid"
    assert c9_macro["games_played"] >= 100
    assert 0.0 < c9_macro["blue_win_rate"] <= 1.0
    assert 0.0 < c9_macro["red_win_rate"] <= 1.0
    if c9_macro["objective_telemetry_available"]:
        assert c9_macro["avg_dragons"] > 0
        assert c9_macro["avg_game_duration_sec"] > 1000

    bt = adapter.run_causal_walkforward_backtest(warmup_series=100)
    assert bt["causal_zero_leakage"] is True
    assert bt["series_evaluated"] >= 700
    pw = bt["post_warmup_metrics"]
    assert pw["causal_draft_only"]["log_loss"] < pw["naive_50_50"]["log_loss"]
    assert pw["causal_macro_plus_draft"]["log_loss"] < pw["causal_team_macro_only"]["log_loss"]
    assert pw["causal_macro_plus_draft"]["accuracy"] > pw["naive_50_50"]["accuracy"] + 0.08

    # Verify MCP stdio server handles new tools c9_grid_macro_scouting & c9_grid_causal_backtest
    from jetbrains_mcp_server import handle_tool_call
    mcp_macro = handle_tool_call("c9_grid_macro_scouting", {"team_query": "Cloud9 Kia", "opponent_query": "FlyQuest"}, adapter=adapter)
    assert mcp_macro["team"]["team_name"] == "Cloud9 Kia"
    assert mcp_macro["opponent"]["team_name"] == "FlyQuest"
    mcp_bt = handle_tool_call("c9_grid_causal_backtest", {"warmup_series": 100}, adapter=adapter)
    assert mcp_bt["series_evaluated"] >= 700
