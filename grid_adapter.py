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
import os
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


def stream_jsonl_zst(path: str | Path) -> Iterator[dict[str, Any]]:
    """Stream JSON envelopes line-by-line from a `.jsonl.zst` (or plain `.jsonl`) file.

    Never writes decompressed bytes to disk. Supports:
      1. Plain `.jsonl` / `.json` files (used in unit tests with synthetic non-GRID fixtures)
      2. Python 3.14+ stdlib `compression.zstd`
      3. Third-party `zstandard` (`pip install zstandard`)
      4. `zstd -dc` streaming subprocess pipe (zero Python dependencies)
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

    # 3) Zero-dependency `zstd -dc` streaming pipe
    zstd_bin = shutil.which("zstd")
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
    blue_kills: int = 0
    red_kills: int = 0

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
                duration_str=str(g.get("duration", "")),
                blue_kills=int(blue_t.get("score", 0) or 0),
                red_kills=int(red_t.get("score", 0) or 0),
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


class GridScoutingAdapter:
    """High-level interface bridging official GRID starter files (or built-in fallback) to `FearlessDraftEngine`."""

    def __init__(self, data_dir: str | Path | None = None) -> None:
        self.data_dir: Path = resolve_stl_data_dir(data_dir)
        self._meta_dir = self.data_dir / "meta"
        self._lol_dir = self.data_dir / "lol"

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

    def build_team_scouting_profile(
        self,
        team_query: str,
        recent_games_limit: int = 120,
    ) -> TeamScoutingProfile:
        """Build an Empirical-Bayes `TeamScoutingProfile` + per-player Fearless depth stats."""
        if not self.is_live_available:
            q = team_query.strip().lower()
            preset = None
            for k, v in _BUILTIN_PROFILES.items():
                if q in k or k in q:
                    preset = v
                    break
            preset = preset or _BUILTIN_PROFILES["shallow-pool rival"]
            return TeamScoutingProfile(
                team_name=preset["team_name"],
                team_id=preset["team_id"],
                role_comfort={r: dict(preset["role_comfort"].get(r, {})) for r in ROLES},
                sample_games=int(preset["sample_games"]),
                source="builtin_fallback",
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
            return TeamScoutingProfile(team_name=team_query, source="live_grid_not_found")
        target_tid = team_rec["team_id"]

        # Step 1: Collect valid finished LoL games involving target_tid
        valid_games: dict[tuple[str, str], dict[str, Any]] = {}
        with (self._meta_dir / "games.csv").open("rt", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                if (
                    row.get("title") != "lol"
                    or row.get("session_valid", "").lower() != "true"
                    or row.get("finished", "").lower() != "true"
                ):
                    continue
                if row.get("team1_id") == target_tid or row.get("team2_id") == target_tid:
                    key = (str(row["game_id"]), str(row["session"]))
                    valid_games[key] = {
                        "started_at": row.get("started_at", ""),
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

        for key, entries in game_rosters.items():
            won = bool(valid_games[key]["won"])
            for role, entry in self._assign_game_roles(entries, player_primary_roles):
                champ = canonicalize_champion(entry["character_name"])
                pname = entry.get("player_name", str(entry["player_id"])).strip()
                role_outcomes[role][champ].append(won)
                role_player_outcomes[role][pname][champ].append(won)

        # Step 4: Empirical-Bayes shrinkage comfort scores + player Fearless depth summary
        comfort: dict[str, dict[str, float]] = {r: {} for r in ROLES}
        player_pools: dict[str, dict[str, object]] = {}

        for role in ROLES:
            for champ, outcomes in role_outcomes[role].items():
                n = len(outcomes)
                wins = sum(1 for w in outcomes if w)
                shrunk_wr = (wins + 2.0) / (n + 4.0)
                bonus = (shrunk_wr - 0.50) * 0.55 + min(0.12, 0.022 * n)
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

        return TeamScoutingProfile(
            team_name=team_rec["name"],
            team_id=target_tid,
            role_comfort=comfort,
            sample_games=len(game_rosters),
            source="live_grid",
            player_pools=player_pools,
        )

    def extract_empirical_matchup_matrices(
        self,
        min_pair_games: int = 8,
    ) -> tuple[dict[tuple[str, str], tuple[float, str]], dict[frozenset[str], tuple[float, str]]]:
        """Compute shrinkage-stabilized pro counter & synergy adjustments directly from `meta/games.csv` + `rosters.csv`.

        Strictly uses valid finished LoL games; returns empty dicts in fallback mode.
        """
        if not self.is_live_available:
            return {}, {}

        game_winners: dict[tuple[str, str], str] = {}
        with (self._meta_dir / "games.csv").open("rt", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                if (
                    row.get("title") == "lol"
                    and row.get("session_valid", "").lower() == "true"
                    and row.get("finished", "").lower() == "true"
                    and row.get("winner_team_id")
                ):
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

    def parse_series_feed(self, series_id: str) -> GridSeriesReplay:
        """Stream and parse a real GRID `.jsonl.zst` LoL series feed from external `STL_DATA_DIR`."""
        feed_path = self._lol_dir / f"events_{series_id}_grid.jsonl.zst"
        if not feed_path.is_file():
            # Graceful deterministic fallback replay when live feed isn't checked out locally
            if series_id == "builtin-bo5-demo" or not self.is_live_available:
                return self._builtin_fallback_series_replay()
            raise FileNotFoundError(
                f"GRID feed {feed_path.name} not present in external STL_DATA_DIR "
                f"(sparse-checkout `/lol/{feed_path.name}` or clone the full starter repo)."
            )
        return parse_grid_series_stream(
            stream_jsonl_zst(feed_path),
            series_id_hint=str(series_id),
            source_mode="live_grid",
        )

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
    ) -> tuple[FearlessDraftEngine, dict[str, Any]]:
        """Instantiate a `FearlessDraftEngine` preloaded with live GRID (or fallback) scouting."""
        blue_prof = self.build_team_scouting_profile(blue_team)
        red_prof = self.build_team_scouting_profile(red_team)
        emp_c, emp_s = (
            self.extract_empirical_matchup_matrices(min_pair_games=10)
            if include_empirical_matchups and self.is_live_available
            else ({}, {})
        )
        engine = FearlessDraftEngine(
            blue_profile=blue_prof,
            red_profile=red_prof,
            empirical_counters=emp_c,
            empirical_synergies=emp_s,
        )
        meta = {
            "source_mode": self.source_mode,
            "blue_team": blue_prof.team_name,
            "blue_sample_games": blue_prof.sample_games,
            "red_team": red_prof.team_name,
            "red_sample_games": red_prof.sample_games,
            "empirical_counter_edges_loaded": len(emp_c),
            "empirical_synergy_edges_loaded": len(emp_s),
        }
        return engine, meta

    def audit_series_drafts(
        self,
        series_id: str,
        rollouts_per_step: int = 20,
        seed: int = 42,
    ) -> dict[str, Any]:
        """Stream a series feed and run side-aware MCTS win-rate curve audits across every game."""
        replay = self.parse_series_feed(series_id)
        emp_c, emp_s = (
            self.extract_empirical_matchup_matrices(min_pair_games=10)
            if self.is_live_available
            else ({}, {})
        )
        profile_cache: dict[str, TeamScoutingProfile] = {}

        def get_profile(tname: str) -> TeamScoutingProfile:
            if tname not in profile_cache:
                profile_cache[tname] = self.build_team_scouting_profile(tname)
            return profile_cache[tname]

        audited_games: list[dict[str, Any]] = []
        for g in replay.games:
            b_prof = get_profile(g.blue_team_name)
            r_prof = get_profile(g.red_team_name)
            engine = FearlessDraftEngine(
                blue_profile=b_prof,
                red_profile=r_prof,
                empirical_counters=emp_c,
                empirical_synergies=emp_s,
            )
            st = g.to_fearless_state(best_of=replay.best_of)
            curve = engine.simulate_draft_winrate_curve(
                st, rollouts_per_step=rollouts_per_step, seed=seed + g.game_number * 17
            )
            audited_games.append(
                {
                    "game_number": g.game_number,
                    "game_id": g.game_id,
                    "patch": g.patch,
                    "blue_team": g.blue_team_name,
                    "red_team": g.red_team_name,
                    "first_pick_side": g.first_pick_side,
                    "actual_winner_side": g.winner_side,
                    "graveyard_count": len(g.fearless_graveyard_entering),
                    "graveyard_entering": sorted(g.fearless_graveyard_entering),
                    "blue_picks": g.blue_picks,
                    "red_picks": g.red_picks,
                    "blue_bans": g.blue_bans,
                    "red_bans": g.red_bans,
                    "projected_blue_win_prob": curve["current_blue_win_prob"],
                    "turning_point": curve["turning_point"],
                    "active_matchup_edges": curve["active_matchup_edges"][:6],
                    "curve": curve["curve"],
                }
            )

        return {
            "series_id": replay.series_id,
            "format": replay.format_name,
            "source_mode": replay.source_mode,
            "valid": replay.valid,
            "session_count": replay.session_count,
            "rolled_back_games": replay.rolled_back_games,
            "total_unique_picks": replay.total_unique_picks,
            "fearless_violation_count": replay.fearless_violation_count,
            "teams": replay.teams,
            "games": audited_games,
        }
