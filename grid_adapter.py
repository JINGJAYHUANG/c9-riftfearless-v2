"""Official GRID Telemetry Streaming & Metadata Scouting Adapter for C9-RiftFearless v2.

Reads directly from an EXTERNAL clone of `cloud9esports/stl-hackathon-2026-grid-starter`
pointed to by `STL_DATA_DIR` (default: `../stl-hackathon-2026-grid-starter`).

GRID Data License Compliance:
  - Strictly READ-ONLY streaming from external `STL_DATA_DIR`.
  - NEVER copies, writes, caches, or persists raw or derived GRID data inside this repository.
  - Falls back gracefully to deterministic built-in pro-meta scouting presets when
    `STL_DATA_DIR` is not mounted, so judges can test the entire app out of the box.

Implements every GRID data contract invariant documented in `stl-hackathon-2026-grid-starter/AGENTS.md`:
  1. Index-first discovery via `meta/*.csv` and `lol/series.csv` (string IDs, `title == "lol"`).
  2. Strict filtering of `session_valid == True` & `finished == True` games (excludes invalid feeds).
  3. Line-by-line streaming decompression of `.jsonl.zst` (Python 3.14 `compression.zstd`,
     `zstandard`, or `zstd -dc` subprocess pipe — never loads uncompressed files onto disk).
  4. Multi-session feed separation (`grid-started-feed` / `sequenceNumber` reset to 1).
  5. Explicit `!` rollback handling (`series-!started-game`) and `includesFullState: true` tracking.
"""
from __future__ import annotations

import csv
import json
import math
import os
import re
import shutil
import subprocess
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from fearless_engine import (
    DEFAULT_META_POOL,
    EXTENDED_CHAMPION_ROLES,
    ROLES,
    FearlessDraftEngine,
    FearlessSeriesState,
    TeamScoutingProfile,
    canonicalize_champion,
)

DEFAULT_STL_DATA_DIR = Path(__file__).resolve().parent.parent / "stl-hackathon-2026-grid-starter"


def _build_champion_role_prior() -> dict[str, tuple[str, ...]]:
    priors: dict[str, tuple[str, ...]] = {}
    for spec in DEFAULT_META_POOL:
        priors[canonicalize_champion(spec.name)] = spec.roles
    for name, (roles, _) in EXTENDED_CHAMPION_ROLES.items():
        priors.setdefault(canonicalize_champion(name), roles)
    return priors


CHAMPION_ROLE_PRIOR: dict[str, tuple[str, ...]] = _build_champion_role_prior()


def resolve_stl_data_dir(data_dir: str | Path | None = None) -> Path:
    if data_dir is not None:
        return Path(data_dir).expanduser().resolve()
    env_val = os.environ.get("STL_DATA_DIR", "").strip()
    if env_val:
        return Path(env_val).expanduser().resolve()
    return DEFAULT_STL_DATA_DIR


_ZSTD_FALLBACK_PATHS: tuple[str, ...] = (
    "/opt/homebrew/bin/zstd",
    "/usr/local/bin/zstd",
    "/usr/bin/zstd",
    "/opt/local/bin/zstd",
)


def _find_zstd_binary() -> str | None:
    """Locate the `zstd` CLI across PATH and standard macOS/Linux Homebrew/system locations."""
    found = shutil.which("zstd")
    if found:
        return found
    for cand in _ZSTD_FALLBACK_PATHS:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _parse_iso_duration_seconds(duration_str: str) -> int:
    """Parse ISO-8601 duration strings like 'PT25M3.022S' or 'PT1H2M10S' into whole seconds."""
    if not duration_str:
        return 0
    m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?$", duration_str.strip())
    if not m:
        return 0
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2) or 0)
    seconds = float(m.group(3) or 0.0)
    return int(round(hours * 3600 + minutes * 60 + seconds))


def _extract_team_macro(team_dict: dict[str, Any]) -> dict[str, Any]:
    """Extract real Category 2 LoL macro telemetry from a GRID `seriesState.games[i].teams[j]` object."""
    objs: dict[str, tuple[int, bool]] = {}
    for o in team_dict.get("objectives") or []:
        otype = str(o.get("type", ""))
        if otype:
            objs[otype] = (int(o.get("completionCount") or 0), bool(o.get("completedFirst")))

    dragons, first_dragon = objs.get("slayDragon", (0, False))
    voidgrubs, first_voidgrub = objs.get("slayVoidGrub", (0, False))
    heralds, first_herald = objs.get("slayRiftHerald", (0, False))
    barons, first_baron = objs.get("slayBaron", (0, False))
    towers, first_tower = objs.get("destroyTower", (0, False))
    if towers == 0 and team_dict.get("structuresDestroyed"):
        towers = int(team_dict.get("structuresDestroyed") or 0)

    obj_score = round(
        1.0 * dragons + 0.5 * voidgrubs + 1.5 * heralds + 2.5 * barons + 0.4 * towers,
        2,
    )
    return {
        "kills": int(team_dict.get("kills") if team_dict.get("kills") is not None else (team_dict.get("score") or 0)),
        "deaths": int(team_dict.get("deaths") or 0),
        "gold": int(team_dict.get("totalMoneyEarned") or team_dict.get("netWorth") or 0),
        "vision_per_min": round(float(team_dict.get("visionScorePerMinute") or 0.0), 2),
        "dragons": dragons,
        "first_dragon": first_dragon,
        "voidgrubs": voidgrubs,
        "first_voidgrub": first_voidgrub,
        "heralds": heralds,
        "first_herald": first_herald,
        "barons": barons,
        "first_baron": first_baron,
        "towers": towers,
        "first_tower": first_tower,
        "first_blood": bool(team_dict.get("firstKill")),
        "objective_score": obj_score,
    }


def stream_jsonl_zst(path: str | Path) -> Iterator[dict[str, Any]]:
    """Stream JSON envelopes line-by-line from a `.jsonl.zst` (or plain `.jsonl`) file.

    Never writes decompressed bytes to disk. Supports:
      1. Plain `.jsonl` / `.json` files (used in unit tests with synthetic non-GRID fixtures)
      2. Python 3.14+ stdlib `compression.zstd`
      3. Third-party `zstandard` (`pip install zstandard`)
      4. `zstd -dc` streaming subprocess pipe (PATH + Homebrew/system fallback paths)
    """
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"GRID feed file not found: {p}")

    if p.suffix.lower() != ".zst":
        with p.open("rt", encoding="utf-8") as fh:
            for line in fh:
                s = line.strip()
                if s:
                    yield json.loads(s)
        return

    # 1) Python 3.14+ built-in compression.zstd
    try:
        from compression import zstd as std_zstd  # type: ignore[import-not-found]

        with std_zstd.open(p, "rt", encoding="utf-8") as fh:
            for line in fh:
                s = line.strip()
                if s:
                    yield json.loads(s)
        return
    except ImportError:
        pass

    # 2) zstandard third-party wheel
    try:
        import zstandard  # type: ignore[import-not-found]

        with zstandard.open(p, "rt", encoding="utf-8") as fh:
            for line in fh:
                s = line.strip()
                if s:
                    yield json.loads(s)
        return
    except ImportError:
        pass

    # 3) Zero-dependency `zstd -dc` streaming pipe (searches PATH + /opt/homebrew/bin + /usr/local/bin)
    zstd_bin = _find_zstd_binary()
    if not zstd_bin:
        raise RuntimeError(
            "Cannot stream .jsonl.zst: install `zstandard` (`pip install zstandard`), "
            "install the `zstd` CLI (`brew install zstd`), or run on Python 3.14+."
        )

    proc = subprocess.Popen(
        [zstd_bin, "-dc", str(p)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    assert proc.stdout is not None
    try:
        for line in proc.stdout:
            s = line.strip()
            if s:
                yield json.loads(s)
    finally:
        proc.stdout.close()
        stderr_out = proc.stderr.read() if proc.stderr else ""
        if proc.stderr:
            proc.stderr.close()
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f"zstd decompression failed for {p.name} (rc={rc}): {stderr_out.strip()}")


@dataclass(frozen=True)
class GridDraftActionRecord:
    sequence_number: int
    action_type: str  # BAN | PICK
    side: str         # BLUE | RED
    team_id: str
    team_name: str
    champion: str


@dataclass
class GridGameDraft:
    game_id: str
    game_number: int
    patch: str
    blue_team_id: str
    blue_team_name: str
    red_team_id: str
    red_team_name: str
    winner_side: str | None
    first_pick_side: str
    draft_actions: list[GridDraftActionRecord]
    fearless_graveyard_entering: set[str]
    blue_picks: list[str]
    red_picks: list[str]
    blue_bans: list[str]
    red_bans: list[str]
    duration_str: str = ""
    duration_seconds: int = 0
    started_at: str = ""
    blue_kills: int = 0
    red_kills: int = 0
    blue_macro: dict[str, Any] = field(default_factory=dict)
    red_macro: dict[str, Any] = field(default_factory=dict)
    objective_control_diff_blue: float = 0.0

    def to_fearless_state(self, best_of: int = 5) -> FearlessSeriesState:
        """Convert this real GRID game into a replayable `FearlessSeriesState`."""
        st = FearlessSeriesState(
            best_of=best_of,
            game_number=self.game_number,
            first_pick_side=self.first_pick_side,
            fearless_graveyard=set(self.fearless_graveyard_entering),
        )
        # If the live action sequence follows the standard 20-step order, replay via apply_action
        expected_steps = st.draft_steps
        can_replay = (
            len(self.draft_actions) == len(expected_steps)
            and all(
                (a.side, a.action_type) == expected_steps[i]
                for i, a in enumerate(self.draft_actions)
            )
        )
        if can_replay:
            for act in self.draft_actions:
                st = st.apply_action(act.champion)
            return st
        # Fallback: direct snapshot construction when a feed had non-standard/partial draft actions
        return FearlessSeriesState(
            best_of=best_of,
            game_number=self.game_number,
            first_pick_side=self.first_pick_side,
            fearless_graveyard=set(self.fearless_graveyard_entering),
            blue_bans=list(self.blue_bans),
            red_bans=list(self.red_bans),
            blue_picks=list(self.blue_picks),
            red_picks=list(self.red_picks),
            action_history=[a.champion for a in self.draft_actions],
        )


@dataclass
class GridSeriesReplay:
    series_id: str
    format_name: str
    best_of: int
    valid: bool
    finished: bool
    source_mode: str  # live_grid | synthetic_feed | builtin_fallback
    teams: list[dict[str, str]]
    games: list[GridGameDraft]
    total_unique_picks: int
    fearless_violation_count: int
    session_count: int = 1
    rolled_back_games: list[str] = field(default_factory=list)


def parse_grid_series_stream(
    envelopes: Iterator[dict[str, Any]],
    series_id_hint: str = "unknown",
    source_mode: str = "live_grid",
) -> GridSeriesReplay:
    """Parse a stream of official GRID envelopes into structured multi-game Fearless Draft states.

    Handles:
      - Multi-session feeds (`grid-started-feed` or `sequenceNumber` reset to 1)
      - Rollback `!` events (`series-!started-game`)
      - Final authoritative `includesFullState: true` snapshot per session
      - Fallback event-stream reconstruction from `team-banned-character` / `team-picked-character`
    """
    sessions: list[dict[str, Any]] = []
    cur_session: dict[str, Any] | None = None
    last_seq = -1

    def start_new_session() -> dict[str, Any]:
        sess = {
            "final_full_state": None,
            "rolled_back_games": set(),
            "event_draft_actions": defaultdict(list),
            "series_id": series_id_hint,
        }
        sessions.append(sess)
        return sess

    for env in envelopes:
        seq = int(env.get("sequenceNumber", 0) or 0)
        events = env.get("events") or []
        has_feed_start = any(ev.get("type") == "grid-started-feed" for ev in events)
        if cur_session is None or has_feed_start or (seq == 1 and last_seq > 1):
            cur_session = start_new_session()
        last_seq = seq
        if env.get("seriesId"):
            cur_session["series_id"] = str(env["seriesId"])

        for ev in events:
            ev_type = str(ev.get("type", ""))
            if ev_type == "series-!started-game":
                target = ev.get("target") or {}
                gid = str(target.get("id", ""))
                if gid:
                    cur_session["rolled_back_games"].add(gid)
            if ev.get("includesFullState") and ev.get("seriesState"):
                cur_session["final_full_state"] = ev["seriesState"]
            elif ev_type in ("team-banned-character", "team-picked-character"):
                actor = ev.get("actor") or {}
                target = ev.get("target") or {}
                actor_state = actor.get("state") or {}
                target_state = target.get("state") or {}
                ss = ev.get("seriesState") or {}
                games_list = ss.get("games") or []
                gid = str(games_list[-1].get("id", "game-1")) if games_list else "game-1"
                cur_session["event_draft_actions"][gid].append(
                    {
                        "type": "BAN" if ev_type == "team-banned-character" else "PICK",
                        "team_id": str(actor.get("id", "")),
                        "team_name": str(actor_state.get("name", "")),
                        "side": str(actor_state.get("side", "")).upper(),
                        "champion": canonicalize_champion(str(target_state.get("name", target.get("id", "")))),
                    }
                )

    if not sessions:
        raise ValueError(f"Empty GRID feed stream for series {series_id_hint}")

    # Pick the authoritative session: valid=True with the most games, else highest game count
    def session_rank(sess: dict[str, Any]) -> tuple[int, int, int]:
        fs = sess["final_full_state"] or {}
        is_valid = 1 if fs.get("valid", False) else 0
        n_games = len(fs.get("games") or [])
        n_ev = sum(len(v) for v in sess["event_draft_actions"].values())
        return (is_valid, n_games, n_ev)

    best_sess = max(sessions, key=session_rank)
    fs = best_sess["final_full_state"] or {}
    rolled_back: set[str] = best_sess["rolled_back_games"]
    series_id = str(fs.get("id") or best_sess["series_id"])
    fmt = str(fs.get("format") or "best-of-5")
    best_of = 5 if "5" in fmt else (3 if "3" in fmt else 1)

    teams_meta = [
        {"team_id": str(t.get("id", "")), "name": str(t.get("name", ""))}
        for t in (fs.get("teams") or [])
    ]

    parsed_games: list[GridGameDraft] = []
    cumulative_graveyard: set[str] = set()
    fearless_violations = 0
    all_picks_seen: list[str] = []

    raw_games = [
        g for g in (fs.get("games") or [])
        if str(g.get("id", "")) not in rolled_back
    ]
    raw_games.sort(key=lambda g: int(g.get("sequenceNumber", 0) or 0))

    for idx, g in enumerate(raw_games, start=1):
        gid = str(g.get("id", f"game-{idx}"))
        g_num = int(g.get("sequenceNumber", idx) or idx)
        patch = str((g.get("titleVersion") or {}).get("name", ""))
        g_teams = g.get("teams") or []
        by_tid: dict[str, dict[str, Any]] = {}
        blue_t: dict[str, Any] = {}
        red_t: dict[str, Any] = {}
        for t in g_teams:
            tid = str(t.get("id", ""))
            by_tid[tid] = t
            side = str(t.get("side", "")).upper()
            if side == "BLUE":
                blue_t = t
            elif side == "RED":
                red_t = t

        winner_side: str | None = None
        if blue_t.get("won"):
            winner_side = "BLUE"
        elif red_t.get("won"):
            winner_side = "RED"

        actions: list[GridDraftActionRecord] = []
        raw_da = sorted(
            g.get("draftActions") or [],
            key=lambda a: int(a.get("sequenceNumber", 0) or 0),
        )
        for a in raw_da:
            drafter_id = str((a.get("drafter") or {}).get("id", ""))
            t_info = by_tid.get(drafter_id, {})
            side = str(t_info.get("side", "BLUE")).upper()
            if side not in ("BLUE", "RED"):
                side = "BLUE"
            kind = "BAN" if str(a.get("type", "")).lower() == "ban" else "PICK"
            champ = canonicalize_champion(str((a.get("draftable") or {}).get("name", "")))
            if not champ:
                continue
            actions.append(
                GridDraftActionRecord(
                    sequence_number=int(a.get("sequenceNumber", len(actions) + 1) or len(actions) + 1),
                    action_type=kind,
                    side=side,
                    team_id=drafter_id,
                    team_name=str(t_info.get("name", "")),
                    champion=champ,
                )
            )

        # Fallback to streamed event actions if draftActions absent in partial fixture
        if not actions and gid in best_sess["event_draft_actions"]:
            for seq_i, ev_a in enumerate(best_sess["event_draft_actions"][gid], start=1):
                side = ev_a["side"] if ev_a["side"] in ("BLUE", "RED") else "BLUE"
                actions.append(
                    GridDraftActionRecord(
                        sequence_number=seq_i,
                        action_type=ev_a["type"],
                        side=side,
                        team_id=ev_a["team_id"],
                        team_name=ev_a["team_name"],
                        champion=ev_a["champion"],
                    )
                )

        first_pick_side = actions[0].side if actions else "BLUE"
        b_bans = [a.champion for a in actions if a.side == "BLUE" and a.action_type == "BAN"]
        r_bans = [a.champion for a in actions if a.side == "RED" and a.action_type == "BAN"]
        b_picks = [a.champion for a in actions if a.side == "BLUE" and a.action_type == "PICK"]
        r_picks = [a.champion for a in actions if a.side == "RED" and a.action_type == "PICK"]

        # Check Fearless Graveyard overlap against prior games
        game_picks = set(b_picks) | set(r_picks)
        fearless_violations += len(game_picks & cumulative_graveyard)
        all_picks_seen.extend(b_picks + r_picks)

        dur_str = str(g.get("duration", ""))
        clock_secs = int((g.get("clock") or {}).get("currentSeconds") or 0)
        dur_secs = clock_secs if clock_secs > 0 else _parse_iso_duration_seconds(dur_str)
        blue_macro = _extract_team_macro(blue_t) if blue_t else {}
        red_macro = _extract_team_macro(red_t) if red_t else {}
        obj_diff_blue = round(
            float(blue_macro.get("objective_score", 0.0)) - float(red_macro.get("objective_score", 0.0)),
            2,
        )

        parsed_games.append(
            GridGameDraft(
                game_id=gid,
                game_number=g_num,
                patch=patch,
                blue_team_id=str(blue_t.get("id", "")),
                blue_team_name=str(blue_t.get("name", "Blue")),
                red_team_id=str(red_t.get("id", "")),
                red_team_name=str(red_t.get("name", "Red")),
                winner_side=winner_side,
                first_pick_side=first_pick_side,
                draft_actions=actions,
                fearless_graveyard_entering=set(cumulative_graveyard),
                blue_picks=b_picks,
                red_picks=r_picks,
                blue_bans=b_bans,
                red_bans=r_bans,
                duration_str=dur_str,
                duration_seconds=dur_secs,
                started_at=str(g.get("startedAt", "")),
                blue_kills=int(blue_macro.get("kills", blue_t.get("score", 0) or 0)),
                red_kills=int(red_macro.get("kills", red_t.get("score", 0) or 0)),
                blue_macro=blue_macro,
                red_macro=red_macro,
                objective_control_diff_blue=obj_diff_blue,
            )
        )
        cumulative_graveyard |= game_picks

    return GridSeriesReplay(
        series_id=series_id,
        format_name=fmt,
        best_of=max(best_of, len(parsed_games)),
        valid=bool(fs.get("valid", True)),
        finished=bool(fs.get("finished", True)),
        source_mode=source_mode,
        teams=teams_meta,
        games=parsed_games,
        total_unique_picks=len(set(all_picks_seen)),
        fearless_violation_count=fearless_violations,
        session_count=len(sessions),
        rolled_back_games=sorted(rolled_back),
    )


# ---------------------------------------------------------------------------
# Built-in Deterministic Pro-Meta Fallback (ZERO raw GRID files redistributed!)
# Used automatically when STL_DATA_DIR is not mounted on a judge's machine.
# ---------------------------------------------------------------------------
_BUILTIN_PROFILES: dict[str, dict[str, Any]] = {
    "cloud9 kia": {
        "team_name": "Cloud9 Kia",
        "team_id": "builtin-c9",
        "sample_games": 48,
        "role_comfort": {
            "TOP": {"Rumble": 0.20, "K'Sante": 0.16, "Ambessa": 0.17, "Sion": 0.14, "Gnar": 0.13},
            "JNG": {"Vi": 0.21, "Lee Sin": 0.18, "Xin Zhao": 0.15, "Skarner": 0.16, "Sejuani": 0.14},
            "MID": {"Orianna": 0.19, "Taliyah": 0.18, "Ahri": 0.18, "Cassiopeia": 0.16, "Yone": 0.15},
            "BOT": {"Corki": 0.19, "Varus": 0.17, "Ashe": 0.16, "Jinx": 0.18, "Kai'Sa": 0.15},
            "SUP": {"Poppy": 0.20, "Rell": 0.18, "Nautilus": 0.16, "Braum": 0.15, "Nami": 0.14},
        },
    },
    "flyquest": {
        "team_name": "FlyQuest",
        "team_id": "builtin-fly",
        "sample_games": 44,
        "role_comfort": {
            "TOP": {"Rumble": 0.18, "K'Sante": 0.16, "Renekton": 0.14, "Gnar": 0.13},
            "JNG": {"Xin Zhao": 0.18, "Skarner": 0.17, "Sejuani": 0.14, "Nocturne": 0.13},
            "MID": {"Azir": 0.22, "Orianna": 0.19, "Viktor": 0.16},
            "BOT": {"Kalista": 0.21, "Lucian": 0.19, "Ezreal": 0.15},
            "SUP": {"Renata Glasc": 0.19, "Rell": 0.17, "Milio": 0.15},
        },
    },
    "shallow-pool rival": {
        "team_name": "Shallow-Pool Rival",
        "team_id": "builtin-shallow",
        "sample_games": 20,
        "role_comfort": {
            "TOP": {"K'Sante": 0.21, "Rumble": 0.14},
            "JNG": {"Skarner": 0.20, "Vi": 0.15},
            "MID": {"Azir": 0.26, "Orianna": 0.22},
            "BOT": {"Ashe": 0.27, "Kalista": 0.24},
            "SUP": {"Rell": 0.19, "Renata Glasc": 0.15},
        },
    },
}

_BUILTIN_MACRO_PRESETS: dict[str, dict[str, Any]] = {
    "cloud9 kia": {
        "team_name": "Cloud9 Kia",
        "team_id": "builtin-c9",
        "games_played": 48,
        "series_played": 18,
        "overall_win_rate": 0.625,
        "blue_games": 24,
        "blue_win_rate": 0.667,
        "red_games": 24,
        "red_win_rate": 0.583,
        "side_win_rate_delta": 0.084,
        "early_series_win_rate": 0.633,
        "deep_fearless_win_rate": 0.611,
        "avg_kills": 14.2,
        "avg_deaths": 10.6,
        "avg_kill_diff": 3.6,
        "avg_combined_kills": 24.8,
        "recent_20_win_rate": 0.65,
        "objective_telemetry_available": True,
        "feed_games_analyzed": 10,
        "feed_series_ids": ["builtin-bo5-demo"],
        "avg_game_duration_sec": 1890,
        "avg_game_duration_mmss": "31:30",
        "avg_dragons": 2.7,
        "first_dragon_rate": 0.60,
        "avg_voidgrubs": 1.8,
        "first_voidgrub_rate": 0.60,
        "avg_heralds": 0.5,
        "herald_control_rate": 0.50,
        "avg_barons": 0.9,
        "first_baron_rate": 0.60,
        "avg_towers": 6.4,
        "first_tower_rate": 0.60,
        "first_blood_rate": 0.60,
        "avg_gold_diff": 2950,
        "avg_vision_per_min": 8.95,
        "avg_objective_control_diff": 1.65,
    },
    "flyquest": {
        "team_name": "FlyQuest",
        "team_id": "builtin-fly",
        "games_played": 44,
        "series_played": 16,
        "overall_win_rate": 0.591,
        "blue_games": 23,
        "blue_win_rate": 0.609,
        "red_games": 21,
        "red_win_rate": 0.571,
        "side_win_rate_delta": 0.038,
        "early_series_win_rate": 0.615,
        "deep_fearless_win_rate": 0.556,
        "avg_kills": 13.4,
        "avg_deaths": 11.2,
        "avg_kill_diff": 2.2,
        "avg_combined_kills": 24.6,
        "recent_20_win_rate": 0.60,
        "objective_telemetry_available": True,
        "feed_games_analyzed": 10,
        "feed_series_ids": ["builtin-bo5-demo"],
        "avg_game_duration_sec": 1935,
        "avg_game_duration_mmss": "32:15",
        "avg_dragons": 2.4,
        "first_dragon_rate": 0.50,
        "avg_voidgrubs": 1.6,
        "first_voidgrub_rate": 0.50,
        "avg_heralds": 0.6,
        "herald_control_rate": 0.60,
        "avg_barons": 0.8,
        "first_baron_rate": 0.50,
        "avg_towers": 6.0,
        "first_tower_rate": 0.50,
        "first_blood_rate": 0.50,
        "avg_gold_diff": 1820,
        "avg_vision_per_min": 9.10,
        "avg_objective_control_diff": 0.85,
    },
    "shallow-pool rival": {
        "team_name": "Shallow-Pool Rival",
        "team_id": "builtin-shallow",
        "games_played": 20,
        "series_played": 8,
        "overall_win_rate": 0.450,
        "blue_games": 10,
        "blue_win_rate": 0.500,
        "red_games": 10,
        "red_win_rate": 0.400,
        "side_win_rate_delta": 0.100,
        "early_series_win_rate": 0.538,
        "deep_fearless_win_rate": 0.286,
        "avg_kills": 10.8,
        "avg_deaths": 13.5,
        "avg_kill_diff": -2.7,
        "avg_combined_kills": 24.3,
        "recent_20_win_rate": 0.45,
        "objective_telemetry_available": True,
        "feed_games_analyzed": 6,
        "feed_series_ids": ["builtin-bo5-demo"],
        "avg_game_duration_sec": 1820,
        "avg_game_duration_mmss": "30:20",
        "avg_dragons": 1.8,
        "first_dragon_rate": 0.33,
        "avg_voidgrubs": 1.1,
        "first_voidgrub_rate": 0.33,
        "avg_heralds": 0.33,
        "herald_control_rate": 0.33,
        "avg_barons": 0.4,
        "first_baron_rate": 0.33,
        "avg_towers": 4.2,
        "first_tower_rate": 0.33,
        "first_blood_rate": 0.40,
        "avg_gold_diff": -2640,
        "avg_vision_per_min": 8.15,
        "avg_objective_control_diff": -2.10,
    },
}


class GridScoutingAdapter:
    """High-level interface bridging official GRID starter files (or built-in fallback) to `FearlessDraftEngine`."""

    def __init__(self, data_dir: str | Path | None = None) -> None:
        self.data_dir: Path = resolve_stl_data_dir(data_dir)
        self._meta_dir = self.data_dir / "meta"
        self._lol_dir = self.data_dir / "lol"
        # Strictly RAM-only caches (never written to disk!)
        self._replay_cache: dict[str, GridSeriesReplay] = {}
        self._backtest_cache: dict[str, Any] | None = None

    @property
    def is_live_available(self) -> bool:
        return (
            (self._meta_dir / "teams.csv").is_file()
            and (self._meta_dir / "games.csv").is_file()
            and (self._meta_dir / "rosters.csv").is_file()
        )

    @property
    def source_mode(self) -> str:
        return "live_grid" if self.is_live_available else "builtin_fallback"

    def status_summary(self) -> dict[str, Any]:
        """Return non-sensitive adapter readiness summary (never leaks host user paths)."""
        if not self.is_live_available:
            return {
                "mode": "builtin_fallback",
                "live_grid_mounted": False,
                "lol_teams_indexed": len(_BUILTIN_PROFILES),
                "lol_series_indexed": 1,
                "local_zst_feeds_available": 0,
                "hint": "Clone cloud9esports/stl-hackathon-2026-grid-starter alongside this repo or set STL_DATA_DIR.",
            }

        teams = self.list_lol_teams()
        series = self.list_lol_series(limit=5000)
        zst_count = sum(1 for s in series if s["local_feed_available"])
        return {
            "mode": "live_grid",
            "live_grid_mounted": True,
            "lol_teams_indexed": len(teams),
            "lol_series_indexed": len(series),
            "local_zst_feeds_available": zst_count,
            "data_dir_name": self.data_dir.name,
        }

    def list_lol_teams(self) -> list[dict[str, Any]]:
        if not self.is_live_available:
            return [
                {
                    "team_id": v["team_id"],
                    "name": v["team_name"],
                    "other_names": "",
                    "series_count": v["sample_games"] // 3,
                    "events": "Built-in Pro Meta Fallback",
                }
                for v in _BUILTIN_PROFILES.values()
            ]

        teams: list[dict[str, Any]] = []
        with (self._meta_dir / "teams.csv").open("rt", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                if row.get("title") != "lol":
                    continue
                teams.append(
                    {
                        "team_id": str(row["team_id"]),
                        "name": row["name"],
                        "other_names": row.get("other_names", ""),
                        "series_count": int(row.get("series_count") or 0),
                        "events": row.get("events", ""),
                    }
                )
        teams.sort(key=lambda t: (-int(t["series_count"]), t["name"]))
        return teams

    def resolve_team(self, query: str) -> dict[str, Any] | None:
        q = query.strip().lower()
        teams = self.list_lol_teams()
        # Exact team_id or exact name first
        for t in teams:
            if t["team_id"].lower() == q or t["name"].lower() == q:
                return t
        # Substring match across name and other_names
        for t in teams:
            hay = f"{t['name']} {t['other_names']}".lower()
            if q in hay:
                return t
        return None

    def list_lol_series(
        self,
        team_filter: str | None = None,
        event_filter: str | None = None,
        min_games: int = 1,
        only_local_feeds: bool = False,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        if not self.is_live_available:
            return [
                {
                    "series_id": "builtin-bo5-demo",
                    "event": "Built-in Pro Fearless Showcase",
                    "stage": "Playoffs Bo5",
                    "scheduled_start": "2026-05-23T20:00:00Z",
                    "teams": "Cloud9 Kia vs FlyQuest",
                    "valid_games": 5,
                    "local_feed_available": False,
                }
            ]

        valid_game_counts: Counter[str] = Counter()
        with (self._meta_dir / "games.csv").open("rt", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                if (
                    row.get("title") == "lol"
                    and row.get("session_valid", "").lower() == "true"
                    and row.get("finished", "").lower() == "true"
                ):
                    valid_game_counts[str(row["series_id"])] += 1

        series_csv = self._lol_dir / "series.csv"
        if not series_csv.is_file():
            return []

        results: list[dict[str, Any]] = []
        tf = team_filter.strip().lower() if team_filter else None
        ef = event_filter.strip().lower() if event_filter else None

        with series_csv.open("rt", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                sid = str(row["series_id"])
                n_games = valid_game_counts.get(sid, 0)
                if n_games < min_games:
                    continue
                if tf and tf not in row.get("teams", "").lower():
                    continue
                if ef and ef not in row.get("event", "").lower():
                    continue
                rel_file = row.get("file", f"lol/events_{sid}_grid.jsonl.zst")
                local_ok = (self.data_dir / rel_file).is_file()
                if only_local_feeds and not local_ok:
                    continue
                results.append(
                    {
                        "series_id": sid,
                        "event": row.get("event", ""),
                        "stage": row.get("stage", ""),
                        "scheduled_start": row.get("scheduled_start", ""),
                        "teams": row.get("teams", ""),
                        "valid_games": n_games,
                        "local_feed_available": local_ok,
                    }
                )

        results.sort(key=lambda r: (r["local_feed_available"], r["valid_games"], r["scheduled_start"]), reverse=True)
        return results[:limit]

    @staticmethod
    def _infer_player_primary_roles(
        player_champs: dict[str, Counter[str]],
    ) -> dict[str, str]:
        """Infer each player's primary LoL role (TOP/JNG/MID/BOT/SUP) from champion history."""
        inferred: dict[str, str] = {}
        for pid, champ_counts in player_champs.items():
            role_votes: Counter[str] = Counter()
            for champ, cnt in champ_counts.items():
                roles = CHAMPION_ROLE_PRIOR.get(champ)
                if roles:
                    # Weight primary listed role higher than secondary flex roles
                    for rank_idx, r in enumerate(roles):
                        role_votes[r] += cnt * (1.0 if rank_idx == 0 else 0.45)
            inferred[pid] = role_votes.most_common(1)[0][0] if role_votes else "MID"
        return inferred

    @staticmethod
    def _assign_game_roles(
        roster_entries: list[dict[str, str]],
        player_primary_roles: dict[str, str],
    ) -> list[tuple[str, dict[str, str]]]:
        """Assign each of the 5 active players in a game to a distinct role when possible."""
        assigned: list[tuple[str, dict[str, str]]] = []
        used_roles: set[str] = set()
        # Sort players whose champion has an unambiguous single role first
        def ambiguity(entry: dict[str, str]) -> int:
            ch = canonicalize_champion(entry["character_name"])
            roles = CHAMPION_ROLE_PRIOR.get(ch)
            return len(roles) if roles else 99

        for entry in sorted(roster_entries, key=ambiguity):
            pid = str(entry["player_id"])
            ch = canonicalize_champion(entry["character_name"])
            champ_roles = CHAMPION_ROLE_PRIOR.get(ch, ())
            primary = player_primary_roles.get(pid, "MID")

            chosen: str | None = None
            if primary in champ_roles and primary not in used_roles:
                chosen = primary
            else:
                for r in champ_roles:
                    if r not in used_roles:
                        chosen = r
                        break
            if chosen is None and primary not in used_roles:
                chosen = primary
            if chosen is None:
                remaining = [r for r in ROLES if r not in used_roles]
                chosen = remaining[0] if remaining else primary
            used_roles.add(chosen)
            assigned.append((chosen, entry))
        return assigned

    def get_series_start_timestamp(self, series_id: str) -> str | None:
        """Return the earliest `started_at` ISO timestamp for `series_id` (for strict causal cutoffs)."""
        if not self.is_live_available:
            return None
        sid = str(series_id)
        earliest: str | None = None
        with (self._meta_dir / "games.csv").open("rt", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                if row.get("title") != "lol" or str(row.get("series_id", "")) != sid:
                    continue
                ts = row.get("started_at", "").strip()
                if ts and (earliest is None or ts < earliest):
                    earliest = ts
        if earliest:
            return earliest
        series_csv = self._lol_dir / "series.csv"
        if series_csv.is_file():
            with series_csv.open("rt", encoding="utf-8", newline="") as fh:
                for row in csv.DictReader(fh):
                    if str(row.get("series_id", "")) == sid:
                        ts = row.get("scheduled_start", "").strip()
                        if ts:
                            return ts
        return None

    def build_team_scouting_profile(
        self,
        team_query: str,
        recent_games_limit: int = 120,
        exclude_series_id: str | None = None,
        as_of_started_at: str | None = None,
    ) -> TeamScoutingProfile:
        """Build a strictly causal Empirical-Bayes `TeamScoutingProfile` + per-player Fearless depth stats.

        When `exclude_series_id` and/or `as_of_started_at` are supplied, games from the target series
        or starting at/after `as_of_started_at` are strictly excluded to guarantee zero leakage.
        """
        if not self.is_live_available:
            q = team_query.strip().lower()
            preset = None
            macro_preset = None
            for k, v in _BUILTIN_PROFILES.items():
                if q in k or k in q:
                    preset = v
                    macro_preset = _BUILTIN_MACRO_PRESETS.get(k)
                    break
            preset = preset or _BUILTIN_PROFILES["shallow-pool rival"]
            macro_preset = macro_preset or _BUILTIN_MACRO_PRESETS["shallow-pool rival"]
            return TeamScoutingProfile(
                team_name=preset["team_name"],
                team_id=preset["team_id"],
                role_comfort={r: dict(preset["role_comfort"].get(r, {})) for r in ROLES},
                sample_games=int(preset["sample_games"]),
                source="builtin_fallback",
                overall_win_rate=float(macro_preset["overall_win_rate"]),
                player_pools={
                    r: {
                        "player_name": f"{preset['team_name']} {r}",
                        "unique_champions": len(preset["role_comfort"].get(r, {})),
                        "top_champions": [
                            {"champion": ch, "comfort_bonus": bonus}
                            for ch, bonus in preset["role_comfort"].get(r, {}).items()
                        ],
                    }
                    for r in ROLES
                },
            )

        team_rec = self.resolve_team(team_query)
        if team_rec is None:
            q = team_query.strip().lower()
            for k, v in _BUILTIN_PROFILES.items():
                if q in k or k in q:
                    macro_p = _BUILTIN_MACRO_PRESETS.get(k, _BUILTIN_MACRO_PRESETS["shallow-pool rival"])
                    return TeamScoutingProfile(
                        team_name=v["team_name"],
                        team_id=v["team_id"],
                        role_comfort={r: dict(v["role_comfort"].get(r, {})) for r in ROLES},
                        sample_games=int(v["sample_games"]),
                        source="builtin_preset",
                        overall_win_rate=float(macro_p["overall_win_rate"]),
                        player_pools={
                            r: {
                                "player_name": f"{v['team_name']} {r}",
                                "unique_champions": len(v["role_comfort"].get(r, {})),
                                "top_champions": [
                                    {"champion": ch, "comfort_bonus": bonus}
                                    for ch, bonus in v["role_comfort"].get(r, {}).items()
                                ],
                            }
                            for r in ROLES
                        },
                    )
            return TeamScoutingProfile(team_name=team_query, source="live_grid_not_found")
        target_tid = team_rec["team_id"]
        excl_sid = str(exclude_series_id) if exclude_series_id is not None else None
        cutoff_ts = str(as_of_started_at) if as_of_started_at else None

        # Step 1: Collect valid finished LoL games involving target_tid (honoring strict causal cutoffs)
        valid_games: dict[tuple[str, str], dict[str, Any]] = {}
        with (self._meta_dir / "games.csv").open("rt", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                if (
                    row.get("title") != "lol"
                    or row.get("session_valid", "").lower() != "true"
                    or row.get("finished", "").lower() != "true"
                ):
                    continue
                if excl_sid is not None and str(row.get("series_id", "")) == excl_sid:
                    continue
                started_at = row.get("started_at", "")
                if cutoff_ts is not None and (not started_at or started_at >= cutoff_ts):
                    continue
                if row.get("team1_id") == target_tid or row.get("team2_id") == target_tid:
                    key = (str(row["game_id"]), str(row["session"]))
                    valid_games[key] = {
                        "started_at": started_at,
                        "won": str(row.get("winner_team_id", "")) == target_tid,
                        "patch": row.get("patch", ""),
                    }

        # Keep most recent `recent_games_limit` valid games
        sorted_keys = sorted(valid_games.keys(), key=lambda k: valid_games[k]["started_at"], reverse=True)
        selected_keys = set(sorted_keys[:recent_games_limit])

        # Step 2: Gather active roster rows for those games
        game_rosters: dict[tuple[str, str], list[dict[str, str]]] = defaultdict(list)
        player_champs: dict[str, Counter[str]] = defaultdict(Counter)
        player_names: dict[str, str] = {}

        with (self._meta_dir / "rosters.csv").open("rt", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                if row.get("title") != "lol" or row.get("team_id") != target_tid:
                    continue
                if row.get("participation_status", "active").lower() != "active":
                    continue
                key = (str(row["game_id"]), str(row["session"]))
                if key not in selected_keys:
                    continue
                champ = canonicalize_champion(row.get("character_name", ""))
                if not champ:
                    continue
                pid = str(row["player_id"])
                player_champs[pid][champ] += 1
                player_names[pid] = row.get("player_name", pid)
                game_rosters[key].append(row)

        player_primary_roles = self._infer_player_primary_roles(player_champs)

        # Step 3: Aggregate per-role and per-player outcomes
        role_outcomes: dict[str, dict[str, list[bool]]] = {r: defaultdict(list) for r in ROLES}
        role_player_outcomes: dict[str, dict[str, dict[str, list[bool]]]] = {
            r: defaultdict(lambda: defaultdict(list)) for r in ROLES
        }
        total_wins = 0
        for key, entries in game_rosters.items():
            won = bool(valid_games[key]["won"])
            if won:
                total_wins += 1
            for role, entry in self._assign_game_roles(entries, player_primary_roles):
                champ = canonicalize_champion(entry["character_name"])
                pname = entry.get("player_name", str(entry["player_id"])).strip()
                role_outcomes[role][champ].append(won)
                role_player_outcomes[role][pname][champ].append(won)

        # Step 4: Empirical-Bayes shrinkage comfort scores + player Fearless depth summary
        comfort: dict[str, dict[str, float]] = {r: {} for r in ROLES}
        player_pools: dict[str, dict[str, object]] = {}
        total_g = max(1, len(game_rosters))

        for role in ROLES:
            for champ, outcomes in role_outcomes[role].items():
                n = len(outcomes)
                wins = sum(1 for w in outcomes if w)
                shrunk_wr = (wins + 2.0) / (n + 4.0)
                # Pick-share familiarity avoids sample-count asymmetry between veteran and newer rosters
                fam_bonus = min(0.12, 0.70 * (n / total_g)) if total_g >= 8 else min(0.12, 0.022 * n)
                bonus = (shrunk_wr - 0.50) * 0.55 + fam_bonus
                comfort[role][champ] = round(max(-0.10, min(0.30, bonus)), 4)

            # Identify primary starter for this role (most games played)
            by_player = role_player_outcomes[role]
            if by_player:
                starter_name = max(
                    by_player.keys(),
                    key=lambda pn: sum(len(v) for v in by_player[pn].values()),
                )
                champ_map = by_player[starter_name]
                top_champs = sorted(
                    [
                        {
                            "champion": ch,
                            "games": len(res),
                            "wins": sum(1 for w in res if w),
                            "win_rate": round(sum(1 for w in res if w) / len(res), 3),
                            "comfort_bonus": comfort[role].get(ch, 0.0),
                        }
                        for ch, res in champ_map.items()
                    ],
                    key=lambda x: (-int(x["games"]), -float(x["win_rate"])),
                )
                player_pools[role] = {
                    "player_name": starter_name,
                    "total_games": sum(len(v) for v in champ_map.values()),
                    "unique_champions": len(champ_map),
                    "top_champions": top_champs[:6],
                }

        shrunk_team_wr = round((total_wins + 6.0) / (len(game_rosters) + 12.0), 4)
        return TeamScoutingProfile(
            team_name=team_rec["name"],
            team_id=target_tid,
            role_comfort=comfort,
            sample_games=len(game_rosters),
            source="live_grid",
            player_pools=player_pools,
            overall_win_rate=shrunk_team_wr,
        )

    def extract_empirical_matchup_matrices(
        self,
        min_pair_games: int = 8,
        exclude_series_id: str | None = None,
        as_of_started_at: str | None = None,
    ) -> tuple[dict[tuple[str, str], tuple[float, str]], dict[frozenset[str], tuple[float, str]]]:
        """Compute shrinkage-stabilized pro counter & synergy adjustments directly from `meta/games.csv` + `rosters.csv`.

        Strictly uses valid finished LoL games and honors `exclude_series_id` / `as_of_started_at`
        causal cutoffs; returns empty dicts in fallback mode.
        """
        if not self.is_live_available:
            return {}, {}

        excl_sid = str(exclude_series_id) if exclude_series_id is not None else None
        cutoff_ts = str(as_of_started_at) if as_of_started_at else None

        game_winners: dict[tuple[str, str], str] = {}
        with (self._meta_dir / "games.csv").open("rt", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                if (
                    row.get("title") == "lol"
                    and row.get("session_valid", "").lower() == "true"
                    and row.get("finished", "").lower() == "true"
                    and row.get("winner_team_id")
                ):
                    if excl_sid is not None and str(row.get("series_id", "")) == excl_sid:
                        continue
                    started_at = row.get("started_at", "")
                    if cutoff_ts is not None and (not started_at or started_at >= cutoff_ts):
                        continue
                    game_winners[(str(row["game_id"]), str(row["session"]))] = str(row["winner_team_id"])

        game_team_champs: dict[tuple[str, str], dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
        with (self._meta_dir / "rosters.csv").open("rt", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                if row.get("title") != "lol" or row.get("participation_status", "active").lower() != "active":
                    continue
                key = (str(row["game_id"]), str(row["session"]))
                if key not in game_winners:
                    continue
                ch = canonicalize_champion(row.get("character_name", ""))
                if ch:
                    game_team_champs[key][str(row["team_id"])].append(ch)

        counter_stats: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])  # [wins, games]
        synergy_stats: dict[frozenset[str], list[int]] = defaultdict(lambda: [0, 0])

        for key, team_map in game_team_champs.items():
            if len(team_map) != 2:
                continue
            winner_tid = game_winners[key]
            tids = list(team_map.keys())
            t1, t2 = tids[0], tids[1]
            c1, c2 = team_map[t1], team_map[t2]
            t1_won = 1 if t1 == winner_tid else 0

            # Counter pairs (opposing teams)
            for a in c1:
                for b in c2:
                    if a == b:
                        continue
                    counter_stats[(a, b)][0] += t1_won
                    counter_stats[(a, b)][1] += 1
                    counter_stats[(b, a)][0] += (1 - t1_won)
                    counter_stats[(b, a)][1] += 1

            # Synergy pairs (same team)
            for tid, champs in ((t1, c1), (t2, c2)):
                won = 1 if tid == winner_tid else 0
                uniq = sorted(set(champs))
                for i in range(len(uniq)):
                    for j in range(i + 1, len(uniq)):
                        pair = frozenset({uniq[i], uniq[j]})
                        synergy_stats[pair][0] += won
                        synergy_stats[pair][1] += 1

        emp_counters: dict[tuple[str, str], tuple[float, str]] = {}
        for (a, b), (wins, n) in counter_stats.items():
            if n < min_pair_games:
                continue
            shrunk = (wins + 6.0) / (n + 12.0)
            edge = (shrunk - 0.50) * 0.42
            if edge >= 0.05:
                emp_counters[(a, b)] = (
                    round(min(0.14, edge), 4),
                    f"GRID empirical {wins}/{n} ({wins/n*100:.0f}% WR)",
                )

        emp_synergies: dict[frozenset[str], tuple[float, str]] = {}
        for pair, (wins, n) in synergy_stats.items():
            if n < min_pair_games:
                continue
            shrunk = (wins + 6.0) / (n + 12.0)
            edge = (shrunk - 0.50) * 0.38
            if edge >= 0.05:
                emp_synergies[pair] = (
                    round(min(0.12, edge), 4),
                    f"GRID empirical duo {wins}/{n} ({wins/n*100:.0f}% WR)",
                )

        return emp_counters, emp_synergies

    def build_team_macro_scouting(
        self,
        team_query: str,
        exclude_series_id: str | None = None,
        as_of_started_at: str | None = None,
    ) -> dict[str, Any]:
        """Extract Category 2 LoL Macro Scouting KPIs from `meta/games.csv` + local `.jsonl.zst` feeds.

        Returns side win-rates (Blue vs Red), deep-Fearless G3-G5 win-rate, kill tempo, and —
        whenever local `.jsonl.zst` feeds exist for the team — Dragons, Voidgrubs, Rift Herald,
        Baron, First Tower %, First Blood %, average game duration, gold differential, vision/min,
        and Objective Control Differential.
        """
        if not self.is_live_available:
            q = team_query.strip().lower()
            preset = None
            for k, v in _BUILTIN_MACRO_PRESETS.items():
                if q in k or k in q:
                    preset = v
                    break
            preset = preset or _BUILTIN_MACRO_PRESETS["shallow-pool rival"]
            return {"source_mode": "builtin_fallback", **preset}

        team_rec = self.resolve_team(team_query)
        if team_rec is None:
            q = team_query.strip().lower()
            for k, v in _BUILTIN_MACRO_PRESETS.items():
                if q in k or k in q:
                    return {"source_mode": "builtin_preset", **v}
            return {
                "source_mode": "live_grid_not_found",
                "team_name": team_query,
                "games_played": 0,
                "objective_telemetry_available": False,
            }
        target_tid = team_rec["team_id"]
        excl_sid = str(exclude_series_id) if exclude_series_id is not None else None
        cutoff_ts = str(as_of_started_at) if as_of_started_at else None

        # Layer A: Full-corpus meta/games.csv macro record
        game_rows: list[dict[str, Any]] = []
        series_seen: set[str] = set()
        with (self._meta_dir / "games.csv").open("rt", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                if (
                    row.get("title") != "lol"
                    or row.get("session_valid", "").lower() != "true"
                    or row.get("finished", "").lower() != "true"
                ):
                    continue
                sid = str(row.get("series_id", ""))
                if excl_sid is not None and sid == excl_sid:
                    continue
                started_at = row.get("started_at", "")
                if cutoff_ts is not None and (not started_at or started_at >= cutoff_ts):
                    continue
                if row.get("team1_id") == target_tid:
                    side = str(row.get("team1_side", "")).upper()
                    kills = int(row.get("team1_score") or 0)
                    deaths = int(row.get("team2_score") or 0)
                elif row.get("team2_id") == target_tid:
                    side = str(row.get("team2_side", "")).upper()
                    kills = int(row.get("team2_score") or 0)
                    deaths = int(row.get("team1_score") or 0)
                else:
                    continue
                series_seen.add(sid)
                game_rows.append(
                    {
                        "series_id": sid,
                        "game_number": int(row.get("game_number") or 1),
                        "started_at": started_at,
                        "side": side,
                        "won": str(row.get("winner_team_id", "")) == target_tid,
                        "kills": kills,
                        "deaths": deaths,
                    }
                )

        game_rows.sort(key=lambda r: r["started_at"], reverse=True)
        n_games = len(game_rows)
        wins = sum(1 for r in game_rows if r["won"])
        blue_rows = [r for r in game_rows if r["side"] == "BLUE"]
        red_rows = [r for r in game_rows if r["side"] == "RED"]
        early_rows = [r for r in game_rows if r["game_number"] <= 2]
        deep_rows = [r for r in game_rows if r["game_number"] >= 3]
        recent20 = game_rows[:20]

        def rate(rows: list[dict[str, Any]]) -> float:
            return round(sum(1 for r in rows if r["won"]) / len(rows), 4) if rows else 0.0

        blue_wr = rate(blue_rows)
        red_wr = rate(red_rows)

        # Layer B: Stream locally present `.jsonl.zst` feeds for real in-game objective/tempo KPIs
        feed_games: list[dict[str, Any]] = []
        feed_sids: list[str] = []
        if self._lol_dir.is_dir():
            for p in sorted(self._lol_dir.glob("events_*_grid.jsonl.zst")):
                m = re.match(r"^events_(.+)_grid\.jsonl\.zst$", p.name)
                if not m:
                    continue
                sid = m.group(1)
                if excl_sid is not None and sid == excl_sid:
                    continue
                if cutoff_ts is not None:
                    s_ts = self.get_series_start_timestamp(sid)
                    if s_ts and s_ts >= cutoff_ts:
                        continue
                try:
                    replay = self.parse_series_feed(sid)
                except Exception:
                    continue
                matched_here = False
                for g in replay.games:
                    if g.blue_team_id == target_tid or g.blue_team_name.lower() == team_rec["name"].lower():
                        own, opp = g.blue_macro, g.red_macro
                        won_flag = g.winner_side == "BLUE"
                    elif g.red_team_id == target_tid or g.red_team_name.lower() == team_rec["name"].lower():
                        own, opp = g.red_macro, g.blue_macro
                        won_flag = g.winner_side == "RED"
                    else:
                        continue
                    if not own:
                        continue
                    matched_here = True
                    feed_games.append(
                        {
                            "series_id": sid,
                            "game_number": g.game_number,
                            "won": won_flag,
                            "duration_seconds": g.duration_seconds,
                            "own": own,
                            "opp": opp,
                        }
                    )
                if matched_here:
                    feed_sids.append(sid)

        result: dict[str, Any] = {
            "source_mode": "live_grid",
            "team_id": target_tid,
            "team_name": team_rec["name"],
            "games_played": n_games,
            "series_played": len(series_seen),
            "overall_win_rate": round(wins / n_games, 4) if n_games else 0.0,
            "blue_games": len(blue_rows),
            "blue_win_rate": blue_wr,
            "red_games": len(red_rows),
            "red_win_rate": red_wr,
            "side_win_rate_delta": round(blue_wr - red_wr, 4),
            "early_series_games": len(early_rows),
            "early_series_win_rate": rate(early_rows),
            "deep_fearless_games": len(deep_rows),
            "deep_fearless_win_rate": rate(deep_rows),
            "avg_kills": round(sum(r["kills"] for r in game_rows) / n_games, 2) if n_games else 0.0,
            "avg_deaths": round(sum(r["deaths"] for r in game_rows) / n_games, 2) if n_games else 0.0,
            "avg_kill_diff": round(sum(r["kills"] - r["deaths"] for r in game_rows) / n_games, 2) if n_games else 0.0,
            "avg_combined_kills": round(sum(r["kills"] + r["deaths"] for r in game_rows) / n_games, 2) if n_games else 0.0,
            "recent_20_win_rate": rate(recent20),
            "objective_telemetry_available": bool(feed_games),
            "feed_games_analyzed": len(feed_games),
            "feed_series_ids": feed_sids,
        }

        if feed_games:
            fn = len(feed_games)
            avg_dur = int(round(sum(x["duration_seconds"] for x in feed_games) / fn))
            mm, ss = divmod(avg_dur, 60)
            result.update(
                {
                    "avg_game_duration_sec": avg_dur,
                    "avg_game_duration_mmss": f"{mm:02d}:{ss:02d}",
                    "avg_dragons": round(sum(x["own"]["dragons"] for x in feed_games) / fn, 2),
                    "first_dragon_rate": round(sum(1 for x in feed_games if x["own"]["first_dragon"]) / fn, 4),
                    "avg_voidgrubs": round(sum(x["own"]["voidgrubs"] for x in feed_games) / fn, 2),
                    "first_voidgrub_rate": round(sum(1 for x in feed_games if x["own"]["first_voidgrub"]) / fn, 4),
                    "avg_heralds": round(sum(x["own"]["heralds"] for x in feed_games) / fn, 2),
                    "herald_control_rate": round(sum(1 for x in feed_games if x["own"]["heralds"] > 0) / fn, 4),
                    "avg_barons": round(sum(x["own"]["barons"] for x in feed_games) / fn, 2),
                    "first_baron_rate": round(sum(1 for x in feed_games if x["own"]["first_baron"]) / fn, 4),
                    "avg_towers": round(sum(x["own"]["towers"] for x in feed_games) / fn, 2),
                    "first_tower_rate": round(sum(1 for x in feed_games if x["own"]["first_tower"]) / fn, 4),
                    "first_blood_rate": round(sum(1 for x in feed_games if x["own"]["first_blood"]) / fn, 4),
                    "avg_gold_diff": int(round(sum(x["own"]["gold"] - x["opp"]["gold"] for x in feed_games) / fn)),
                    "avg_vision_per_min": round(sum(x["own"]["vision_per_min"] for x in feed_games) / fn, 2),
                    "avg_objective_control_diff": round(
                        sum(x["own"]["objective_score"] - x["opp"]["objective_score"] for x in feed_games) / fn,
                        2,
                    ),
                }
            )
        else:
            result["objective_note"] = (
                "Full CSV macro record loaded; sparse-checkout `.jsonl.zst` feeds for this team "
                "in external STL_DATA_DIR to populate per-objective Dragon/Voidgrub/Baron telemetry."
            )
        return result

    def run_causal_walkforward_backtest(
        self,
        warmup_series: int = 100,
        use_cache: bool = True,
    ) -> dict[str, Any]:
        """Run a strict chronological walk-forward out-of-sample benchmark across ALL valid GRID LoL series.

        Zero data leakage invariant:
          Every game in series S is evaluated using ONLY games from series strictly earlier than S
          (`started_at < S.start` and `series_id != S`). Team comfort profiles, empirical matchup
          matrices, team macro win-rate priors, and Blue-side priors are updated ONLY AFTER all
          games in series S have been scored.
        """
        if use_cache and self._backtest_cache is not None and warmup_series == self._backtest_cache.get("warmup_series"):
            return self._backtest_cache

        if not self.is_live_available:
            return {
                "source_mode": "builtin_fallback",
                "causal_zero_leakage": True,
                "series_evaluated": 0,
                "games_evaluated": 0,
                "note": "Mount external STL_DATA_DIR to execute the full 728-series walk-forward OOS benchmark.",
            }

        raw_games: list[dict[str, Any]] = []
        with (self._meta_dir / "games.csv").open("rt", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                if (
                    row.get("title") != "lol"
                    or row.get("session_valid", "").lower() != "true"
                    or row.get("finished", "").lower() != "true"
                    or not row.get("winner_team_id")
                ):
                    continue
                t1s, t2s = row.get("team1_side", "").lower(), row.get("team2_side", "").lower()
                if t1s == "blue" and t2s == "red":
                    bid, bname, rid, rname = row["team1_id"], row["team1_name"], row["team2_id"], row["team2_name"]
                elif t2s == "blue" and t1s == "red":
                    bid, bname, rid, rname = row["team2_id"], row["team2_name"], row["team1_id"], row["team1_name"]
                else:
                    continue
                raw_games.append(
                    {
                        "key": (str(row["game_id"]), str(row["session"])),
                        "series_id": str(row["series_id"]),
                        "game_number": int(row.get("game_number") or 1),
                        "started_at": row.get("started_at", ""),
                        "blue_id": str(bid),
                        "blue_name": bname,
                        "red_id": str(rid),
                        "red_name": rname,
                        "blue_won": 1 if str(row["winner_team_id"]) == str(bid) else 0,
                    }
                )

        game_keys = {g["key"] for g in raw_games}
        rosters: dict[tuple[str, str], dict[str, list[dict[str, str]]]] = defaultdict(lambda: defaultdict(list))
        with (self._meta_dir / "rosters.csv").open("rt", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                if row.get("title") != "lol" or row.get("participation_status", "active").lower() != "active":
                    continue
                key = (str(row["game_id"]), str(row["session"]))
                if key not in game_keys:
                    continue
                ch = canonicalize_champion(row.get("character_name", ""))
                if ch:
                    rosters[key][str(row["team_id"])].append(
                        {
                            "player_id": str(row["player_id"]),
                            "player_name": row.get("player_name", ""),
                            "character_name": ch,
                        }
                    )

        series_games: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for g in raw_games:
            br = rosters[g["key"]].get(g["blue_id"], [])
            rr = rosters[g["key"]].get(g["red_id"], [])
            if len(br) == 5 and len(rr) == 5:
                g["blue_roster"] = br
                g["red_roster"] = rr
                series_games[g["series_id"]].append(g)

        series_order = sorted(
            series_games.keys(),
            key=lambda sid: (min(g["started_at"] for g in series_games[sid]), sid),
        )

        # Incremental strictly-causal online accumulators
        player_champs: dict[str, Counter[str]] = defaultdict(Counter)
        team_role_outcomes: dict[str, dict[str, dict[str, list[int]]]] = defaultdict(
            lambda: {r: defaultdict(lambda: [0, 0]) for r in ROLES}
        )
        team_record: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        counter_stats: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
        synergy_stats: dict[frozenset[str], list[int]] = defaultdict(lambda: [0, 0])
        global_blue = [0, 0]

        preds: dict[str, list[tuple[float, int]]] = {
            "naive_50_50": [],
            "causal_blue_side_prior": [],
            "causal_draft_only": [],
            "causal_team_macro_only": [],
            "causal_macro_plus_draft": [],
        }
        checkpoints: list[dict[str, Any]] = []
        warmup_game_cutoff = 0

        def _score_metrics(arr: list[tuple[float, int]]) -> dict[str, Any]:
            n = len(arr)
            if n == 0:
                return {"games": 0, "accuracy": 0.0, "brier": 0.0, "log_loss": 0.0}
            acc = sum(1 for p, y in arr if (p >= 0.5) == (y == 1)) / n
            brier = sum((p - y) ** 2 for p, y in arr) / n
            ll = -sum(
                y * math.log(max(1e-6, min(1.0 - 1e-6, p)))
                + (1 - y) * math.log(max(1e-6, min(1.0 - 1e-6, 1.0 - p)))
                for p, y in arr
            ) / n
            return {
                "games": n,
                "accuracy": round(acc, 4),
                "brier": round(brier, 4),
                "log_loss": round(ll, 4),
            }

        for s_idx, sid in enumerate(series_order):
            if s_idx == warmup_series:
                warmup_game_cutoff = len(preds["naive_50_50"])
            sgames = sorted(series_games[sid], key=lambda g: g["game_number"])

            emp_c = {
                pair: (round(min(0.14, ((w + 6.0) / (n + 12.0) - 0.50) * 0.42), 4), "")
                for pair, (w, n) in counter_stats.items()
                if n >= 10 and ((w + 6.0) / (n + 12.0) - 0.50) * 0.42 >= 0.05
            }
            emp_s = {
                pair: (round(min(0.12, ((w + 6.0) / (n + 12.0) - 0.50) * 0.38), 4), "")
                for pair, (w, n) in synergy_stats.items()
                if n >= 10 and ((w + 6.0) / (n + 12.0) - 0.50) * 0.38 >= 0.05
            }

            p_blue_prior = (global_blue[0] + 10.0) / (global_blue[1] + 20.0)
            side_logit = math.log(p_blue_prior / (1.0 - p_blue_prior))

            def _make_causal_prof(tid: str, tname: str) -> TeamScoutingProfile:
                comfort: dict[str, dict[str, float]] = {r: {} for r in ROLES}
                tw, tn = team_record[tid]
                total_g = max(1, tn)
                for r in ROLES:
                    for ch, (w, n) in team_role_outcomes[tid][r].items():
                        shrunk_wr = (w + 2.0) / (n + 4.0)
                        fam = min(0.12, 0.70 * (n / total_g)) if total_g >= 8 else min(0.12, 0.022 * n)
                        bonus = (shrunk_wr - 0.50) * 0.55 + fam
                        comfort[r][ch] = round(max(-0.10, min(0.30, bonus)), 4)
                return TeamScoutingProfile(
                    team_name=tname,
                    team_id=tid,
                    role_comfort=comfort,
                    sample_games=tn,
                    overall_win_rate=(tw + 6.0) / (tn + 12.0),
                )

            # Evaluate all games in series `sid` using ONLY strictly prior history
            for g in sgames:
                y = int(g["blue_won"])
                b_prof = _make_causal_prof(g["blue_id"], g["blue_name"])
                r_prof = _make_causal_prof(g["red_id"], g["red_name"])
                eng = FearlessDraftEngine(
                    blue_profile=b_prof,
                    red_profile=r_prof,
                    empirical_counters=emp_c,
                    empirical_synergies=emp_s,
                    draft_logit_scale=0.78,
                    blue_side_prior_logit=side_logit,
                    include_team_macro_prior=True,
                    team_macro_weight=2.6,
                )
                st = FearlessSeriesState(
                    blue_picks=[x["character_name"] for x in g["blue_roster"]],
                    red_picks=[x["character_name"] for x in g["red_roster"]],
                )
                comp = eng.evaluate_draft_components(st)
                p_draft_only = comp["draft_only_blue_win_prob"]
                p_team_only = 1.0 / (1.0 + math.exp(-(side_logit + comp["team_macro_logit"])))
                p_combined = 1.0 / (
                    1.0 + math.exp(-(side_logit + comp["team_macro_logit"] + 0.58 * comp["draft_logit"]))
                )

                preds["naive_50_50"].append((0.5, y))
                preds["causal_blue_side_prior"].append((p_blue_prior, y))
                preds["causal_draft_only"].append((p_draft_only, y))
                preds["causal_team_macro_only"].append((p_team_only, y))
                preds["causal_macro_plus_draft"].append((p_combined, y))

            # Update strictly AFTER series `sid` finishes
            for g in sgames:
                y = int(g["blue_won"])
                global_blue[0] += y
                global_blue[1] += 1
                team_record[g["blue_id"]][0] += y
                team_record[g["blue_id"]][1] += 1
                team_record[g["red_id"]][0] += 1 - y
                team_record[g["red_id"]][1] += 1

                for entry in g["blue_roster"] + g["red_roster"]:
                    player_champs[entry["player_id"]][entry["character_name"]] += 1
                p_roles = self._infer_player_primary_roles(player_champs)
                for tid, ros, won in ((g["blue_id"], g["blue_roster"], y), (g["red_id"], g["red_roster"], 1 - y)):
                    for role, entry in self._assign_game_roles(ros, p_roles):
                        team_role_outcomes[tid][role][entry["character_name"]][0] += won
                        team_role_outcomes[tid][role][entry["character_name"]][1] += 1

                bc = [x["character_name"] for x in g["blue_roster"]]
                rc = [x["character_name"] for x in g["red_roster"]]
                for a in bc:
                    for b in rc:
                        if a != b:
                            counter_stats[(a, b)][0] += y
                            counter_stats[(a, b)][1] += 1
                            counter_stats[(b, a)][0] += 1 - y
                            counter_stats[(b, a)][1] += 1
                for champs, won in ((bc, y), (rc, 1 - y)):
                    uniq = sorted(set(champs))
                    for i in range(len(uniq)):
                        for j in range(i + 1, len(uniq)):
                            pair = frozenset({uniq[i], uniq[j]})
                            synergy_stats[pair][0] += won
                            synergy_stats[pair][1] += 1

            # Record chronological cumulative OOS checkpoints every ~60 series
            if (s_idx + 1) % 60 == 0 or (s_idx + 1) == len(series_order):
                checkpoints.append(
                    {
                        "series_completed": s_idx + 1,
                        "games_completed": len(preds["naive_50_50"]),
                        "draft_only_acc": _score_metrics(preds["causal_draft_only"])["accuracy"],
                        "macro_plus_draft_acc": _score_metrics(preds["causal_macro_plus_draft"])["accuracy"],
                        "draft_only_brier": _score_metrics(preds["causal_draft_only"])["brier"],
                        "macro_plus_draft_brier": _score_metrics(preds["causal_macro_plus_draft"])["brier"],
                        "macro_plus_draft_logloss": _score_metrics(preds["causal_macro_plus_draft"])["log_loss"],
                    }
                )

        summary = {
            "source_mode": "live_grid",
            "causal_zero_leakage": True,
            "series_evaluated": len(series_order),
            "games_evaluated": len(preds["naive_50_50"]),
            "warmup_series": warmup_series,
            "post_warmup_series": max(0, len(series_order) - warmup_series),
            "post_warmup_games": max(0, len(preds["naive_50_50"]) - warmup_game_cutoff),
            "global_blue_win_rate": round(global_blue[0] / max(1, global_blue[1]), 4),
            "all_series_metrics": {k: _score_metrics(v) for k, v in preds.items()},
            "post_warmup_metrics": {k: _score_metrics(v[warmup_game_cutoff:]) for k, v in preds.items()},
            "chronological_checkpoints": checkpoints,
        }
        self._backtest_cache = summary
        return summary

    def parse_series_feed(self, series_id: str) -> GridSeriesReplay:
        """Stream and parse a real GRID `.jsonl.zst` LoL series feed from external `STL_DATA_DIR`."""
        sid = str(series_id)
        if sid in self._replay_cache:
            return self._replay_cache[sid]
        feed_path = self._lol_dir / f"events_{sid}_grid.jsonl.zst"
        if not feed_path.is_file():
            # Graceful deterministic fallback replay when live feed isn't checked out locally
            if sid == "builtin-bo5-demo" or not self.is_live_available:
                replay = self._builtin_fallback_series_replay()
                self._replay_cache[sid] = replay
                return replay
            raise FileNotFoundError(
                f"GRID feed {feed_path.name} not present in external STL_DATA_DIR "
                f"(sparse-checkout `/lol/{feed_path.name}` or clone the full starter repo)."
            )
        replay = parse_grid_series_stream(
            stream_jsonl_zst(feed_path),
            series_id_hint=sid,
            source_mode="live_grid",
        )
        self._replay_cache[sid] = replay
        return replay

    def _builtin_fallback_series_replay(self) -> GridSeriesReplay:
        """Deterministic synthetic 2-game Fearless showcase when STL_DATA_DIR is unmounted."""
        blue_p = self.build_team_scouting_profile("Cloud9 Kia")
        red_p = self.build_team_scouting_profile("FlyQuest")
        engine = FearlessDraftEngine(blue_profile=blue_p, red_profile=red_p)

        games: list[GridGameDraft] = []
        st = FearlessSeriesState(best_of=5, game_number=1, first_pick_side="BLUE")
        for g_num in (1, 2):
            cur = st.clone()
            actions: list[GridDraftActionRecord] = []
            while not cur.is_complete:
                side, kind = cur.current_turn() or ("BLUE", "PICK")
                rec = engine.recommend(cur, rollouts_per_candidate=10, top_n=1, seed=40 + g_num)[0]
                cur = cur.apply_action(rec.champion)
                actions.append(
                    GridDraftActionRecord(
                        sequence_number=len(actions) + 1,
                        action_type=kind,
                        side=side,
                        team_id="builtin-c9" if side == "BLUE" else "builtin-fly",
                        team_name="Cloud9 Kia" if side == "BLUE" else "FlyQuest",
                        champion=rec.champion,
                    )
                )
            wp = engine.evaluate_completed_draft_blue_win_prob(cur)
            games.append(
                GridGameDraft(
                    game_id=f"builtin-g{g_num}",
                    game_number=g_num,
                    patch="16.10",
                    blue_team_id="builtin-c9",
                    blue_team_name="Cloud9 Kia",
                    red_team_id="builtin-fly",
                    red_team_name="FlyQuest",
                    winner_side="BLUE" if wp >= 0.5 else "RED",
                    first_pick_side="BLUE",
                    draft_actions=actions,
                    fearless_graveyard_entering=set(st.fearless_graveyard),
                    blue_picks=list(cur.blue_picks),
                    red_picks=list(cur.red_picks),
                    blue_bans=list(cur.blue_bans),
                    red_bans=list(cur.red_bans),
                    duration_seconds=1840 + g_num * 75,
                    blue_kills=14,
                    red_kills=9,
                    blue_macro={
                        "kills": 14, "deaths": 9, "gold": 61200, "vision_per_min": 8.9,
                        "dragons": 3, "first_dragon": True, "voidgrubs": 3, "first_voidgrub": True,
                        "heralds": 1, "first_herald": True, "barons": 1, "first_baron": True,
                        "towers": 8, "first_tower": True, "first_blood": True, "objective_score": 11.7,
                    },
                    red_macro={
                        "kills": 9, "deaths": 14, "gold": 54900, "vision_per_min": 8.4,
                        "dragons": 1, "first_dragon": False, "voidgrubs": 0, "first_voidgrub": False,
                        "heralds": 0, "first_herald": False, "barons": 0, "first_baron": False,
                        "towers": 3, "first_tower": False, "first_blood": False, "objective_score": 2.2,
                    },
                    objective_control_diff_blue=9.5,
                )
            )
            st = cur.advance_to_next_game()

        all_picks = [c for g in games for c in (g.blue_picks + g.red_picks)]
        return GridSeriesReplay(
            series_id="builtin-bo5-demo",
            format_name="best-of-5",
            best_of=5,
            valid=True,
            finished=True,
            source_mode="builtin_fallback",
            teams=[{"team_id": "builtin-c9", "name": "Cloud9 Kia"}, {"team_id": "builtin-fly", "name": "FlyQuest"}],
            games=games,
            total_unique_picks=len(set(all_picks)),
            fearless_violation_count=0,
        )

    def create_scouted_engine(
        self,
        blue_team: str = "Cloud9 Kia",
        red_team: str = "FlyQuest",
        include_empirical_matchups: bool = True,
        exclude_series_id: str | None = None,
        as_of_started_at: str | None = None,
    ) -> tuple[FearlessDraftEngine, dict[str, Any]]:
        """Instantiate a `FearlessDraftEngine` preloaded with live GRID (or fallback) scouting."""
        blue_prof = self.build_team_scouting_profile(
            blue_team,
            exclude_series_id=exclude_series_id,
            as_of_started_at=as_of_started_at,
        )
        red_prof = self.build_team_scouting_profile(
            red_team,
            exclude_series_id=exclude_series_id,
            as_of_started_at=as_of_started_at,
        )
        emp_c, emp_s = (
            self.extract_empirical_matchup_matrices(
                min_pair_games=10,
                exclude_series_id=exclude_series_id,
                as_of_started_at=as_of_started_at,
            )
            if include_empirical_matchups and self.is_live_available
            else ({}, {})
        )
        engine = FearlessDraftEngine(
            blue_profile=blue_prof,
            red_profile=red_prof,
            empirical_counters=emp_c,
            empirical_synergies=emp_s,
            blue_side_prior_logit=0.107 if self.is_live_available else 0.0,
        )
        meta = {
            "source_mode": self.source_mode,
            "blue_team": blue_prof.team_name,
            "blue_sample_games": blue_prof.sample_games,
            "red_team": red_prof.team_name,
            "red_sample_games": red_prof.sample_games,
            "empirical_counter_edges_loaded": len(emp_c),
            "empirical_synergy_edges_loaded": len(emp_s),
            "causal_cutoff_at": as_of_started_at,
            "excluded_series_id": exclude_series_id,
        }
        return engine, meta

    def audit_series_drafts(
        self,
        series_id: str,
        rollouts_per_step: int = 20,
        seed: int = 42,
        causal: bool = True,
    ) -> dict[str, Any]:
        """Stream a series feed and run strictly causal side-aware MCTS + Macro audits across every game.

        When `causal=True` (default), every team scouting profile and empirical matchup matrix
        strictly excludes `series_id` and all games at or after the series' start timestamp (`zero leakage`).
        """
        replay = self.parse_series_feed(series_id)
        excl_sid = str(series_id) if causal else None
        cutoff_ts: str | None = None
        if causal and self.is_live_available:
            cutoff_ts = self.get_series_start_timestamp(series_id)
            if not cutoff_ts and replay.games:
                starts = [g.started_at for g in replay.games if g.started_at]
                cutoff_ts = min(starts) if starts else None

        emp_c, emp_s = (
            self.extract_empirical_matchup_matrices(
                min_pair_games=10,
                exclude_series_id=excl_sid,
                as_of_started_at=cutoff_ts,
            )
            if self.is_live_available
            else ({}, {})
        )
        profile_cache: dict[str, TeamScoutingProfile] = {}

        def get_profile(tname: str) -> TeamScoutingProfile:
            if tname not in profile_cache:
                profile_cache[tname] = self.build_team_scouting_profile(
                    tname,
                    exclude_series_id=excl_sid,
                    as_of_started_at=cutoff_ts,
                )
            return profile_cache[tname]

        audited_games: list[dict[str, Any]] = []
        team_macro_agg: dict[str, dict[str, Any]] = {}

        def _accum_team_macro(tname: str, m: dict[str, Any], opp_m: dict[str, Any], won: bool, dur_s: int) -> None:
            if not m:
                return
            rec = team_macro_agg.setdefault(
                tname,
                {
                    "team_name": tname,
                    "games": 0,
                    "wins": 0,
                    "dragons": 0,
                    "first_dragons": 0,
                    "voidgrubs": 0,
                    "heralds": 0,
                    "barons": 0,
                    "towers": 0,
                    "first_towers": 0,
                    "first_bloods": 0,
                    "gold_diff_sum": 0,
                    "obj_diff_sum": 0.0,
                    "dur_sum": 0,
                },
            )
            rec["games"] += 1
            rec["wins"] += 1 if won else 0
            rec["dragons"] += int(m.get("dragons", 0))
            rec["first_dragons"] += 1 if m.get("first_dragon") else 0
            rec["voidgrubs"] += int(m.get("voidgrubs", 0))
            rec["heralds"] += int(m.get("heralds", 0))
            rec["barons"] += int(m.get("barons", 0))
            rec["towers"] += int(m.get("towers", 0))
            rec["first_towers"] += 1 if m.get("first_tower") else 0
            rec["first_bloods"] += 1 if m.get("first_blood") else 0
            rec["gold_diff_sum"] += int(m.get("gold", 0)) - int(opp_m.get("gold", 0))
            rec["obj_diff_sum"] += float(m.get("objective_score", 0.0)) - float(opp_m.get("objective_score", 0.0))
            rec["dur_sum"] += dur_s

        for g in replay.games:
            b_prof = get_profile(g.blue_team_name)
            r_prof = get_profile(g.red_team_name)
            engine = FearlessDraftEngine(
                blue_profile=b_prof,
                red_profile=r_prof,
                empirical_counters=emp_c,
                empirical_synergies=emp_s,
                blue_side_prior_logit=0.107 if self.is_live_available else 0.0,
            )
            st = g.to_fearless_state(best_of=replay.best_of)
            curve = engine.simulate_draft_winrate_curve(
                st, rollouts_per_step=rollouts_per_step, seed=seed + g.game_number * 17
            )
            comp = engine.evaluate_draft_components(st)
            _accum_team_macro(g.blue_team_name, g.blue_macro, g.red_macro, g.winner_side == "BLUE", g.duration_seconds)
            _accum_team_macro(g.red_team_name, g.red_macro, g.blue_macro, g.winner_side == "RED", g.duration_seconds)

            flat_blue_comfort: dict[str, float] = {}
            for r in ROLES:
                for ch, v in b_prof.role_comfort.get(r, {}).items():
                    flat_blue_comfort[ch] = max(flat_blue_comfort.get(ch, -1.0), v)
            flat_red_comfort: dict[str, float] = {}
            for r in ROLES:
                for ch, v in r_prof.role_comfort.get(r, {}).items():
                    flat_red_comfort[ch] = max(flat_red_comfort.get(ch, -1.0), v)

            audited_games.append(
                {
                    "game_number": g.game_number,
                    "game_id": g.game_id,
                    "patch": g.patch,
                    "duration_seconds": g.duration_seconds,
                    "blue_team": g.blue_team_name,
                    "red_team": g.red_team_name,
                    "blue_sample_games_prior": b_prof.sample_games,
                    "red_sample_games_prior": r_prof.sample_games,
                    "blue_comfort_flat": flat_blue_comfort,
                    "red_comfort_flat": flat_red_comfort,
                    "first_pick_side": g.first_pick_side,
                    "actual_winner_side": g.winner_side,
                    "graveyard_count": len(g.fearless_graveyard_entering),
                    "graveyard_entering": sorted(g.fearless_graveyard_entering),
                    "blue_picks": g.blue_picks,
                    "red_picks": g.red_picks,
                    "blue_bans": g.blue_bans,
                    "red_bans": g.red_bans,
                    "projected_blue_win_prob": curve["current_blue_win_prob"],
                    "projected_draft_only_blue_win_prob": round(comp["draft_only_blue_win_prob"], 4),
                    "turning_point": curve["turning_point"],
                    "active_matchup_edges": curve["active_matchup_edges"][:6],
                    "opponent_cliff_report": curve["opponent_cliff_report"],
                    "macro": {
                        "duration_seconds": g.duration_seconds,
                        "blue": g.blue_macro,
                        "red": g.red_macro,
                        "objective_control_diff_blue": g.objective_control_diff_blue,
                    },
                    "curve": curve["curve"],
                }
            )

        series_macro_summary: list[dict[str, Any]] = []
        for rec in team_macro_agg.values():
            gn = max(1, rec["games"])
            avg_d = int(round(rec["dur_sum"] / gn))
            mm, ss = divmod(avg_d, 60)
            series_macro_summary.append(
                {
                    "team_name": rec["team_name"],
                    "games": rec["games"],
                    "wins": rec["wins"],
                    "avg_duration_mmss": f"{mm:02d}:{ss:02d}",
                    "avg_dragons": round(rec["dragons"] / gn, 2),
                    "first_dragon_rate": round(rec["first_dragons"] / gn, 3),
                    "avg_voidgrubs": round(rec["voidgrubs"] / gn, 2),
                    "avg_heralds": round(rec["heralds"] / gn, 2),
                    "avg_barons": round(rec["barons"] / gn, 2),
                    "avg_towers": round(rec["towers"] / gn, 2),
                    "first_tower_rate": round(rec["first_towers"] / gn, 3),
                    "first_blood_rate": round(rec["first_bloods"] / gn, 3),
                    "avg_gold_diff": int(round(rec["gold_diff_sum"] / gn)),
                    "avg_objective_control_diff": round(rec["obj_diff_sum"] / gn, 2),
                }
            )

        return {
            "series_id": replay.series_id,
            "format": replay.format_name,
            "source_mode": replay.source_mode,
            "causal_mode": bool(causal),
            "causal_cutoff_at": cutoff_ts,
            "excluded_series_id": excl_sid,
            "valid": replay.valid,
            "session_count": replay.session_count,
            "rolled_back_games": replay.rolled_back_games,
            "total_unique_picks": replay.total_unique_picks,
            "fearless_violation_count": replay.fearless_violation_count,
            "teams": replay.teams,
            "series_macro_summary": series_macro_summary,
            "games": audited_games,
        }
