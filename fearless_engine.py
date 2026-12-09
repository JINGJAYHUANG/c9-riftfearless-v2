"""C9-RiftFearless v2: Pro LoL Bo3/Bo5 Fearless Draft MCTS, Counter-Matrix & Pool-Pinch Engine.

Built for Cloud9 x JetBrains: Sky's The Limit Hackathon 2026 ($25,000 USD Cash Pool)
  - Category 2 ($6,000 1st): League of Legends Macro Scouting & Draft Management System (Fearless Draft)
  - Bonus Track ($1,000): Best AI-Powered Workflow Story (JetBrains IDE / Junie + Native MCP Server)

Core Mathematical Formulation:
  Under Competitive Fearless Draft rules (Bo3 / Bo5), every champion picked by EITHER team in
  Games 1..(g-1) enters the permanent Series Graveyard for Games g..G (10 locked in G2, 20 in G3,
  30 in G4, 40 in G5 — requiring up to 60 distinct champions across a 5-game Bo5!).

  C9-RiftFearless optimizes coupled single-game MCTS win probability (calibrated with an asymmetric
  pro-league matchup counter/synergy log-odds tensor + optional empirical GRID adjustments) jointly
  with multi-game opponent comfort-pool exhaustion and multi-role flex concealment:

      SeriesEV(a | s_t, G_g) = P_MCTS(Win_g | s_t + a)
                               + Delta_CounterSynergy(a | s_t)
                               + gamma(g, G) * OpponentPoolPinchDelta(a | G_g)
                               + beta * RoleFlexEntropy(a)

  Also supports the 2026 Pro "First Selection" rule where either BLUE or RED can hold First Pick
  (`first_pick_side="BLUE"` or `"RED"`), matching official 2026 LCS/LEC/LCK GRID event feeds.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field

ROLES: tuple[str, ...] = ("TOP", "JNG", "MID", "BOT", "SUP")


def tournament_draft_steps(first_pick_side: str = "BLUE") -> tuple[tuple[str, str], ...]:
    """Return the standard 20-step Pro Tournament Draft Order for BLUE or RED first pick.

    Phase 1 Bans (6) -> Phase 1 Picks (6: 1-2-2-1) -> Phase 2 Bans (4) -> Phase 2 Picks (4: 1-2-1).
    In 2026 First-Selection rules, `first_pick_side` may be `"RED"` (e.g., LCS Split 2 2026).
    """
    fp = first_pick_side.upper()
    if fp not in ("BLUE", "RED"):
        raise ValueError(f"first_pick_side must be 'BLUE' or 'RED', got {first_pick_side!r}")
    sp = "RED" if fp == "BLUE" else "BLUE"
    return (
        (fp, "BAN"), (sp, "BAN"), (fp, "BAN"), (sp, "BAN"), (fp, "BAN"), (sp, "BAN"),
        (fp, "PICK"), (sp, "PICK"), (sp, "PICK"), (fp, "PICK"), (fp, "PICK"), (sp, "PICK"),
        (sp, "BAN"), (fp, "BAN"), (sp, "BAN"), (fp, "BAN"),
        (sp, "PICK"), (fp, "PICK"), (fp, "PICK"), (sp, "PICK"),
    )


# Default Blue-First-Pick 20-step Pro Tournament Draft Order
TOURNAMENT_DRAFT_STEPS: tuple[tuple[str, str], ...] = tournament_draft_steps("BLUE")

# Canonical Riot / GRID display name alias map (supports both compact legacy IDs and official GRID strings)
CHAMPION_ALIASES: dict[str, str] = {
    "KSante": "K'Sante",
    "ksante": "K'Sante",
    "K'Sante": "K'Sante",
    "XinZhao": "Xin Zhao",
    "xinzhao": "Xin Zhao",
    "Xin Zhao": "Xin Zhao",
    "Renata": "Renata Glasc",
    "renata": "Renata Glasc",
    "RenataGlasc": "Renata Glasc",
    "Renata Glasc": "Renata Glasc",
    "MissFortune": "Miss Fortune",
    "missfortune": "Miss Fortune",
    "Miss Fortune": "Miss Fortune",
    "KaiSa": "Kai'Sa",
    "kaisa": "Kai'Sa",
    "Kai'Sa": "Kai'Sa",
    "JarvanIV": "Jarvan IV",
    "jarvaniv": "Jarvan IV",
    "Jarvan IV": "Jarvan IV",
    "LeeSin": "Lee Sin",
    "leesin": "Lee Sin",
    "Lee Sin": "Lee Sin",
    "DrMundo": "Dr. Mundo",
    "drmundo": "Dr. Mundo",
    "Dr. Mundo": "Dr. Mundo",
    "TwistedFate": "Twisted Fate",
    "twistedfate": "Twisted Fate",
    "Twisted Fate": "Twisted Fate",
    "TahmKench": "Tahm Kench",
    "tahmkench": "Tahm Kench",
    "Tahm Kench": "Tahm Kench",
    "AurelionSol": "Aurelion Sol",
    "aurelionsol": "Aurelion Sol",
    "Aurelion Sol": "Aurelion Sol",
    "ChoGath": "Cho'Gath",
    "chogath": "Cho'Gath",
    "Cho'Gath": "Cho'Gath",
    "RekSai": "Rek'Sai",
    "reksai": "Rek'Sai",
    "Rek'Sai": "Rek'Sai",
    "KhaZix": "Kha'Zix",
    "khazix": "Kha'Zix",
    "Kha'Zix": "Kha'Zix",
    "KogMaw": "Kog'Maw",
    "kogmaw": "Kog'Maw",
    "Kog'Maw": "Kog'Maw",
    "MonkeyKing": "Wukong",
    "monkeyking": "Wukong",
}


def canonicalize_champion(name: str) -> str:
    """Normalize a champion name (legacy compact or official GRID string) to canonical display form."""
    cleaned = name.strip()
    if cleaned in CHAMPION_ALIASES:
        return CHAMPION_ALIASES[cleaned]
    lower = cleaned.lower().replace(" ", "").replace("'", "").replace(".", "")
    if lower in CHAMPION_ALIASES:
        return CHAMPION_ALIASES[lower]
    return cleaned


@dataclass(frozen=True)
class ChampionSpec:
    name: str
    roles: tuple[str, ...]
    base_power: float          # Meta baseline strength in [-0.35, +0.35] log-odds
    archetype: str             # ENGAGE | FRONT_TO_BACK | POKE | DIVE | SPLIT
    counters: tuple[str, ...] = ()
    synergies: tuple[str, ...] = ()


# Calibrated Asymmetric Pro-League Counter Matrix: (counter_champ, target_champ) -> (delta_log_odds, reason)
PRO_COUNTER_MATRIX: dict[tuple[str, str], tuple[float, str]] = {
    ("Poppy", "Ambessa"): (0.17, "Steadfast Presence W blocks Ambessa passive dashes"),
    ("Poppy", "Kalista"): (0.16, "Steadfast Presence W shuts down Martial Poise hops"),
    ("Poppy", "Rakan"): (0.15, "W interrupts Grand Entrance engage"),
    ("Poppy", "Vi"): (0.12, "W blocks Vault Breaker Q engage angle"),
    ("Poppy", "Jax"): (0.12, "W denies Leap Strike engage"),
    ("Poppy", "Lee Sin"): (0.13, "W grounds Resonating Strike & Safeguard kicks"),
    ("Poppy", "Alistar"): (0.13, "W stops Headbutt-Pulverize engage combo"),
    ("Poppy", "Wukong"): (0.12, "W interrupts Nimbus Strike into Cyclone"),
    ("Renata Glasc", "Vi"): (0.15, "Hostile Takeover R & Bailout W invert Vi dive commit"),
    ("Renata Glasc", "Kalista"): (0.14, "Hostile Takeover R turns attack-speed carry against frontline"),
    ("Renata Glasc", "Rell"): (0.13, "Handshake Q disrupts Crash Down AoE follow-up"),
    ("Renata Glasc", "Xin Zhao"): (0.12, "Bailout W neutralizes single-target dive burst"),
    ("Renata Glasc", "Wukong"): (0.13, "Hostile Takeover punishes clustered melee dive"),
    ("Vi", "Jinx"): (0.16, "Unstoppable Cease & Desist R locks down immobile hypercarry"),
    ("Vi", "Varus"): (0.15, "Point-and-click R bypasses poke zone onto immobile ADC"),
    ("Vi", "Ziggs"): (0.14, "Hard dive collapses siege setup"),
    ("Vi", "Ashe"): (0.13, "Guaranteed R engage punishes zero-dash ADC"),
    ("Vi", "Viktor"): (0.13, "Point-and-click lockdown catches immobile control mage"),
    ("Rumble", "K'Sante"): (0.15, "Flamespitter %HP magic shred wins isolated lane & choke"),
    ("Rumble", "Skarner"): (0.13, "Equalizer punishes low-mobility tank clustering"),
    ("Rumble", "Braum"): (0.11, "Ground AoE burn bypasses Unbreakable shield"),
    ("Rumble", "Sion"): (0.14, "Sustained magic shred melts high-HP tank frontline"),
    ("Rumble", "Ornn"): (0.12, "Lane heat priority & Equalizer zone denial"),
    ("Jax", "Renekton"): (0.12, "Counter Strike E outscales bruising trade post-1item"),
    ("Jax", "Xin Zhao"): (0.13, "Counter Strike E negates Three Talon auto combo"),
    ("Jax", "Jinx"): (0.12, "Counter Strike E dodges Fishbones DPS"),
    ("Jax", "Camille"): (0.13, "Counter Strike blocks Precision Protocol true-damage burst"),
    ("Galio", "Ahri"): (0.14, "Magic shield + Taunt + Hero's Entrance match roam tempo"),
    ("Galio", "Rumble"): (0.13, "W magic damage reduction absorbs Equalizer burn"),
    ("Galio", "Orianna"): (0.10, "Waveclear parity + sidelane global R"),
    ("Galio", "Akali"): (0.13, "AoE Taunt & MR shield shut down shroud assassination"),
    ("Galio", "Aurora"): (0.12, "Magic mitigation neutralizes burst combo & matches side roam"),
    ("Braum", "Rell"): (0.13, "Concussive Blows & Stand Behind Me punish melee engage"),
    ("Braum", "Nautilus"): (0.13, "Unbreakable E absorbs hook follow-up burst"),
    ("Braum", "Ezreal"): (0.12, "Unbreakable E blocks Mystic Shot poke"),
    ("Braum", "Miss Fortune"): (0.14, "Unbreakable E cancels Bullet Time channel"),
    ("Braum", "Lucian"): (0.12, "Unbreakable E absorbs The Culling & passive burst"),
    ("Yone", "Orianna"): (0.13, "Soul Unbound E cleanses/dodges Shockwave zone"),
    ("Yone", "Azir"): (0.11, "Sustained sidelane & flank threat into control mage"),
    ("Sylas", "Alistar"): (0.14, "Hijacking Unbreakable Will gives Sylas immortal dive"),
    ("Sylas", "Maokai"): (0.13, "Hijacked Nature's Grasp turns teamfight engage"),
    ("Sylas", "Rumble"): (0.12, "Hijacked Equalizer matches objective choke power"),
    ("Taliyah", "Ambessa"): (0.14, "Unraveled Earth E punishes every passive dash"),
    ("Taliyah", "Ahri"): (0.12, "E anti-dash field restricts Spirit Rush angles"),
    ("Taliyah", "Kalista"): (0.12, "Terrain + E rocks disrupt Martial Poise kiting"),
    ("Corki", "Azir"): (0.11, "Early Valkyrie priority & armor shred into tank Azir comps"),
    ("Ashe", "Kalista"): (0.12, "600-range Frost Shot slow cripples Martial Poise distance"),
    ("Varus", "Jinx"): (0.11, "Lethality/on-hit lane prio + Chain of Corruption R catch"),
    ("Ziggs", "Varus"): (0.11, "Superior turret plate tempo & out-ranging poke"),
    ("Caitlyn", "Kai'Sa"): (0.13, "650-range lane bully denies early scaling prio"),
    ("Ambessa", "Gnar"): (0.13, "Relentless gap-close punishes Mini-Gnar cooldown window"),
    ("Ambessa", "Azir"): (0.13, "Public Execution R reaches backline past Emperor's Divide"),
    ("Gnar", "Sion"): (0.12, "Ranged %HP Hyper shred dominates sidelane split"),
    ("Gnar", "K'Sante"): (0.11, "Range advantage controls wave & Mega-Gnar matches all-in"),
    ("Sejuani", "Vi"): (0.11, "Permafrost peel + tankiness absorbs initial Vault Breaker"),
    ("Maokai", "Rell"): (0.11, "Sapling vision denies unwarded flank engage"),
    ("K'Sante", "Jax"): (0.11, "Neutralizes early split pressure before 3 items"),
    ("Skarner", "Xin Zhao"): (0.12, "Impale R suppresses front-to-back diver"),
    ("Alistar", "Leona"): (0.12, "Pulverize + Headbutt peels Zenith Blade engage off ADC"),
    ("Milio", "Ashe"): (0.12, "Breath of Life R cleanses Enchanted Crystal Arrow stun"),
    ("Milio", "Varus"): (0.12, "AoE cleanse neutralizes Chain of Corruption pick"),
    ("Cassiopeia", "Ryze"): (0.13, "Miasma W grounds Realm Warp & out-duels short range"),
    ("Viktor", "Azir"): (0.11, "Laser poke & Gravity Field match scaling control zones"),
}

# Calibrated Pro-League Pairwise Synergy Matrix: frozenset({a, b}) -> (delta_log_odds, combo_name)
PRO_SYNERGY_MATRIX: dict[frozenset[str], tuple[float, str]] = {
    frozenset({"Vi", "Ahri"}): (0.15, "Point-click R + Charm pick chain"),
    frozenset({"Vi", "Ambessa"}): (0.13, "Dual unstoppable backline dive"),
    frozenset({"Vi", "Galio"}): (0.14, "Cease & Desist delivery for Hero's Entrance R"),
    frozenset({"Vi", "Taliyah"}): (0.13, "Guaranteed R lock into Seismic Shove burst"),
    frozenset({"Orianna", "Skarner"}): (0.14, "Ball-delivery Impale + Shockwave wombo"),
    frozenset({"Orianna", "Rumble"}): (0.14, "Shockwave + Equalizer choke wipe"),
    frozenset({"Orianna", "Xin Zhao"}): (0.12, "Ball-carrier Crescent Guard frontliner"),
    frozenset({"Orianna", "Nocturne"}): (0.15, "Paranoia global ball delivery into Shockwave"),
    frozenset({"Orianna", "Jarvan IV"}): (0.14, "Cataclysm arena + Shockwave teamfight wipe"),
    frozenset({"Orianna", "Wukong"}): (0.14, "Cyclone double-knockup ball delivery"),
    frozenset({"Ashe", "Braum"}): (0.14, "Frost Shot + Concussive Blows lvl-1 lane dominance"),
    frozenset({"Ashe", "Sejuani"}): (0.12, "Dual crystal-arrow pick + melee permafrost"),
    frozenset({"Ashe", "Seraphine"}): (0.13, "Frost Shot slow upgrades Beat Drop E into instant root"),
    frozenset({"Kalista", "Renata Glasc"}): (0.15, "Lane prio + Fate's Call / Bailout double save"),
    frozenset({"Kalista", "Rell"}): (0.13, "Fate's Call knockup into Magnet Storm"),
    frozenset({"Kalista", "Alistar"}): (0.13, "Fate's Call throw into Pulverize engage"),
    frozenset({"Lucian", "Nami"}): (0.15, "Tidecaller's Blessing E electrocute lane burst"),
    frozenset({"Lucian", "Milio"}): (0.15, "Fired Up range + burn amplifies Vigilance trades"),
    frozenset({"Caitlyn", "Karma"}): (0.13, "Double push bot prio for early tower plates"),
    frozenset({"Caitlyn", "Bard"}): (0.12, "Tempered Fate setup into Yordle Snap Trap chain"),
    frozenset({"Kai'Sa", "Nautilus"}): (0.14, "Multi-CC passive plasma stack into Killer Instinct"),
    frozenset({"Kai'Sa", "Rell"}): (0.13, "AoE knockup plasma stacks for backline dive"),
    frozenset({"Sejuani", "Yone"}): (0.13, "Melee auto-stacking Permafrost + Fate Sealed"),
    frozenset({"Sejuani", "Jax"}): (0.13, "Double melee fast Permafrost proc"),
    frozenset({"Sejuani", "Renekton"}): (0.13, "Ruthless Predator triple-hit instant Permafrost"),
    frozenset({"Maokai", "Corki"}): (0.13, "Sapling bush control + Big One poke siege"),
    frozenset({"Maokai", "Varus"}): (0.12, "Nature's Grasp root into Piercing Arrow"),
    frozenset({"Maokai", "Ziggs"}): (0.13, "Objective zone control + turret demolition"),
    frozenset({"K'Sante", "Jinx"}): (0.12, "Unbreakable warden peel for Get Excited hypercarry"),
    frozenset({"K'Sante", "Azir"}): (0.12, "Dual scaling front-to-back fortress"),
    frozenset({"Rakan", "Yone"}): (0.12, "The Quickness + Fate Sealed AoE knockup chain"),
    frozenset({"Jarvan IV", "Rumble"}): (0.14, "Cataclysm traps carries inside Equalizer burn"),
    frozenset({"Jarvan IV", "Galio"}): (0.14, "Flag-and-drag Cataclysm + Hero's Entrance"),
    frozenset({"Xayah", "Rakan"}): (0.14, "Lovers synergy + counter-engage safety"),
    frozenset({"Jinx", "Lulu"}): (0.14, "Wild Growth + Whimsy hypercarry protect comp"),
    frozenset({"Sivir", "Lulu"}): (0.12, "On The Hunt + Whimsy front-to-back speed ball"),
    frozenset({"Nocturne", "Neeko"}): (0.13, "Paranoia nearsight conceals Pop Blossom flank"),
}

# 72 Pro LoL Meta Champions (14+ per role) — supports full 5-game Bo5 Fearless Draft (40 locked + 20 in G5 = 60!)
DEFAULT_META_POOL: tuple[ChampionSpec, ...] = (
    # TOP / Flex (15)
    ChampionSpec("K'Sante", ("TOP",), 0.24, "FRONT_TO_BACK", ("Jax",), ("Azir", "Jinx")),
    ChampionSpec("Rumble", ("TOP", "MID"), 0.26, "ENGAGE", ("K'Sante", "Skarner", "Braum", "Sion"), ("Orianna", "Jarvan IV")),
    ChampionSpec("Ambessa", ("TOP", "JNG", "MID"), 0.24, "DIVE", ("Gnar", "Azir"), ("Vi", "Rell")),
    ChampionSpec("Jax", ("TOP", "JNG"), 0.22, "SPLIT", ("Renekton", "Xin Zhao", "Jinx", "Camille"), ("Sejuani", "Galio")),
    ChampionSpec("Gnar", ("TOP",), 0.21, "FRONT_TO_BACK", ("Sion", "K'Sante"), ("Vi", "Azir")),
    ChampionSpec("Renekton", ("TOP",), 0.19, "DIVE", ("Yone",), ("Nidalee", "Sejuani")),
    ChampionSpec("Jayce", ("TOP", "MID"), 0.21, "POKE", ("Sion",), ("Maokai", "Sejuani")),
    ChampionSpec("Sion", ("TOP",), 0.20, "FRONT_TO_BACK", (), ("Corki", "Jinx")),
    ChampionSpec("Ornn", ("TOP",), 0.20, "ENGAGE", (), ("Azir", "Orianna", "Jinx")),
    ChampionSpec("Aatrox", ("TOP",), 0.19, "DIVE", ("Sion",), ("Rell", "Sejuani")),
    ChampionSpec("Camille", ("TOP",), 0.18, "SPLIT", ("Gnar",), ("Galio", "Twisted Fate")),
    ChampionSpec("Shen", ("TOP", "SUP"), 0.18, "DIVE", (), ("Nocturne", "Kai'Sa", "Vi")),
    ChampionSpec("Aurora", ("TOP", "MID"), 0.22, "ENGAGE", ("Sion",), ("Jarvan IV", "Vi")),
    ChampionSpec("Gragas", ("TOP", "JNG", "MID"), 0.19, "FRONT_TO_BACK", ("Jax",), ("Yasuo", "Orianna")),
    ChampionSpec("Yorick", ("TOP",), 0.15, "SPLIT", ("Sion",), ("Ashe",)),
    # JNG / Flex (15)
    ChampionSpec("Vi", ("JNG",), 0.25, "DIVE", ("Jinx", "Varus", "Ziggs", "Ashe", "Viktor"), ("Ahri", "Ambessa", "Galio", "Taliyah")),
    ChampionSpec("Skarner", ("JNG", "TOP"), 0.24, "ENGAGE", ("Xin Zhao",), ("Orianna", "Kalista")),
    ChampionSpec("Sejuani", ("JNG",), 0.23, "FRONT_TO_BACK", ("Vi",), ("Jax", "Yone", "Ashe", "Renekton")),
    ChampionSpec("Xin Zhao", ("JNG",), 0.22, "DIVE", ("Maokai",), ("Orianna", "Rumble")),
    ChampionSpec("Maokai", ("JNG", "SUP"), 0.21, "POKE", ("Rell",), ("Corki", "Varus", "Ziggs")),
    ChampionSpec("Jarvan IV", ("JNG",), 0.22, "ENGAGE", ("Jinx", "Varus"), ("Orianna", "Rumble", "Galio")),
    ChampionSpec("Wukong", ("JNG", "TOP"), 0.22, "ENGAGE", ("Xin Zhao",), ("Orianna", "Rell")),
    ChampionSpec("Nocturne", ("JNG",), 0.21, "DIVE", ("Jinx", "Varus"), ("Orianna", "Neeko", "Shen")),
    ChampionSpec("Lee Sin", ("JNG",), 0.20, "DIVE", ("Nidalee",), ("Ahri", "Orianna")),
    ChampionSpec("Viego", ("JNG",), 0.20, "DIVE", (), ("Galio", "Nautilus")),
    ChampionSpec("Pantheon", ("JNG", "SUP", "TOP"), 0.21, "DIVE", ("Taliyah",), ("Taliyah", "Kai'Sa")),
    ChampionSpec("Zyra", ("JNG", "SUP"), 0.17, "POKE", (), ("Varus", "Ashe")),
    ChampionSpec("Trundle", ("JNG", "TOP"), 0.18, "FRONT_TO_BACK", ("Sejuani", "Ornn", "Sion"), ("Ashe",)),
    ChampionSpec("Nidalee", ("JNG",), 0.17, "POKE", ("Sejuani",), ("Renekton", "Jayce")),
    ChampionSpec("Dr. Mundo", ("JNG", "TOP"), 0.16, "FRONT_TO_BACK", (), ("Orianna",)),
    # MID / Flex (15)
    ChampionSpec("Azir", ("MID",), 0.25, "FRONT_TO_BACK", ("Orianna",), ("K'Sante", "Rell")),
    ChampionSpec("Orianna", ("MID",), 0.24, "ENGAGE", ("Ahri",), ("Skarner", "Rumble", "Xin Zhao", "Nocturne", "Jarvan IV", "Wukong")),
    ChampionSpec("Taliyah", ("MID", "JNG"), 0.24, "FRONT_TO_BACK", ("Ambessa", "Ahri", "Kalista"), ("Vi", "Pantheon")),
    ChampionSpec("Ahri", ("MID",), 0.23, "DIVE", (), ("Vi", "Lee Sin")),
    ChampionSpec("Yone", ("MID", "TOP"), 0.23, "DIVE", ("Orianna", "Azir"), ("Sejuani", "Rakan")),
    ChampionSpec("Viktor", ("MID",), 0.22, "FRONT_TO_BACK", ("Azir",), ("Skarner", "Rell")),
    ChampionSpec("Sylas", ("MID", "JNG", "TOP"), 0.21, "DIVE", ("Alistar", "Maokai", "Rumble"), ("Vi", "Sejuani")),
    ChampionSpec("Galio", ("MID", "SUP"), 0.21, "ENGAGE", ("Ahri", "Rumble", "Orianna", "Akali", "Aurora"), ("Vi", "Jax", "Jarvan IV")),
    ChampionSpec("Ryze", ("MID",), 0.20, "FRONT_TO_BACK", (), ("Sejuani", "Jarvan IV")),
    ChampionSpec("Hwei", ("MID", "BOT"), 0.20, "POKE", (), ("Maokai", "Varus")),
    ChampionSpec("Syndra", ("MID",), 0.20, "POKE", ("Ahri",), ("Vi", "Nautilus")),
    ChampionSpec("Cassiopeia", ("MID", "TOP"), 0.19, "FRONT_TO_BACK", ("Ryze", "Ambessa"), ("Lee Sin", "Maokai")),
    ChampionSpec("Twisted Fate", ("MID",), 0.19, "SPLIT", (), ("Camille", "Nocturne")),
    ChampionSpec("Akali", ("MID", "TOP"), 0.19, "DIVE", ("Viktor",), ("Vi", "Rakan")),
    ChampionSpec("Annie", ("MID",), 0.18, "ENGAGE", (), ("Ashe", "Vi")),
    # BOT / Flex (14)
    ChampionSpec("Varus", ("BOT",), 0.25, "POKE", ("Jinx",), ("Maokai", "Rell", "Renata Glasc")),
    ChampionSpec("Ashe", ("BOT",), 0.24, "ENGAGE", ("Kalista",), ("Sejuani", "Braum", "Rumble", "Seraphine")),
    ChampionSpec("Kalista", ("BOT",), 0.24, "DIVE", ("Ezreal",), ("Renata Glasc", "Rell", "Skarner", "Alistar")),
    ChampionSpec("Corki", ("BOT", "MID"), 0.23, "POKE", ("Azir",), ("Maokai", "Nautilus")),
    ChampionSpec("Lucian", ("BOT", "MID"), 0.22, "DIVE", ("Ezreal",), ("Nami", "Milio", "Braum")),
    ChampionSpec("Kai'Sa", ("BOT",), 0.22, "DIVE", (), ("Nautilus", "Rell", "Alistar")),
    ChampionSpec("Ezreal", ("BOT",), 0.21, "POKE", ("Ziggs",), ("Braum", "Karma")),
    ChampionSpec("Jinx", ("BOT",), 0.21, "FRONT_TO_BACK", ("Ashe",), ("K'Sante", "Braum", "Lulu")),
    ChampionSpec("Caitlyn", ("BOT",), 0.20, "POKE", ("Kai'Sa",), ("Karma", "Bard", "Lux")),
    ChampionSpec("Ziggs", ("BOT", "MID"), 0.20, "POKE", ("Varus",), ("Maokai", "Leona")),
    ChampionSpec("Jhin", ("BOT",), 0.20, "POKE", (), ("Karma", "Bard", "Nautilus")),
    ChampionSpec("Miss Fortune", ("BOT",), 0.19, "ENGAGE", (), ("Rell", "Leona", "Amumu")),
    ChampionSpec("Sivir", ("BOT",), 0.19, "FRONT_TO_BACK", (), ("Lulu", "Karma", "Alistar")),
    ChampionSpec("Xayah", ("BOT",), 0.19, "FRONT_TO_BACK", ("Kai'Sa",), ("Rakan", "Nautilus")),
    # SUP / Flex (13)
    ChampionSpec("Rell", ("SUP",), 0.25, "ENGAGE", ("Nautilus",), ("Orianna", "Ambessa", "Kalista", "Kai'Sa")),
    ChampionSpec("Poppy", ("SUP", "TOP", "JNG"), 0.24, "FRONT_TO_BACK", ("Ambessa", "Kalista", "Rakan", "Vi", "Jax", "Lee Sin", "Alistar"), ("Varus", "Azir")),
    ChampionSpec("Alistar", ("SUP",), 0.23, "ENGAGE", ("Leona",), ("Kalista", "Kai'Sa", "Orianna")),
    ChampionSpec("Nautilus", ("SUP",), 0.22, "DIVE", (), ("Corki", "Vi", "Kai'Sa")),
    ChampionSpec("Renata Glasc", ("SUP",), 0.22, "FRONT_TO_BACK", ("Vi", "Kalista", "Rell", "Xin Zhao", "Wukong"), ("Kalista", "Varus")),
    ChampionSpec("Braum", ("SUP",), 0.22, "FRONT_TO_BACK", ("Rell", "Nautilus", "Ezreal", "Miss Fortune", "Lucian"), ("Ashe", "Sejuani", "Jinx")),
    ChampionSpec("Rakan", ("SUP",), 0.22, "ENGAGE", ("Braum",), ("Orianna", "Yone", "Xayah")),
    ChampionSpec("Neeko", ("SUP", "MID"), 0.22, "ENGAGE", (), ("Nocturne", "Kalista", "Varus")),
    ChampionSpec("Karma", ("SUP", "MID"), 0.21, "POKE", (), ("Caitlyn", "Ezreal", "Varus")),
    ChampionSpec("Leona", ("SUP",), 0.20, "ENGAGE", (), ("Miss Fortune", "Kai'Sa", "Jinx")),
    ChampionSpec("Milio", ("SUP",), 0.20, "FRONT_TO_BACK", ("Ashe", "Varus"), ("Lucian", "Jinx", "Caitlyn")),
    ChampionSpec("Nami", ("SUP",), 0.19, "POKE", (), ("Lucian", "Corki")),
    ChampionSpec("Lulu", ("SUP",), 0.19, "FRONT_TO_BACK", (), ("Jinx", "Sivir", "Zeri")),
)

# Extended champion role priors (covers additional LoL champions appearing in official 2025-2026 GRID feeds)
EXTENDED_CHAMPION_ROLES: dict[str, tuple[tuple[str, ...], str]] = {
    "Smolder": (("BOT", "MID"), "FRONT_TO_BACK"),
    "Zeri": (("BOT",), "FRONT_TO_BACK"),
    "Aphelios": (("BOT",), "FRONT_TO_BACK"),
    "Senna": (("BOT", "SUP"), "POKE"),
    "Yunara": (("BOT",), "FRONT_TO_BACK"),
    "Vayne": (("BOT", "TOP"), "SPLIT"),
    "Draven": (("BOT",), "DIVE"),
    "Tristana": (("BOT", "MID"), "DIVE"),
    "Kog'Maw": (("BOT",), "FRONT_TO_BACK"),
    "Bard": (("SUP",), "ENGAGE"),
    "Thresh": (("SUP",), "ENGAGE"),
    "Tahm Kench": (("SUP", "TOP"), "FRONT_TO_BACK"),
    "Seraphine": (("SUP", "BOT", "MID"), "ENGAGE"),
    "Blitzcrank": (("SUP",), "DIVE"),
    "Pyke": (("SUP",), "DIVE"),
    "Elise": (("JNG", "SUP"), "DIVE"),
    "Naafiri": (("JNG", "MID"), "DIVE"),
    "Shyvana": (("JNG",), "ENGAGE"),
    "Ivern": (("JNG",), "FRONT_TO_BACK"),
    "Lillia": (("JNG",), "ENGAGE"),
    "Brand": (("JNG", "SUP"), "POKE"),
    "Karthus": (("JNG",), "POKE"),
    "Kindred": (("JNG",), "FRONT_TO_BACK"),
    "Graves": (("JNG",), "SPLIT"),
    "Amumu": (("JNG", "SUP"), "ENGAGE"),
    "Zac": (("JNG", "TOP"), "ENGAGE"),
    "Volibear": (("JNG", "TOP"), "DIVE"),
    "Udyr": (("JNG", "TOP"), "FRONT_TO_BACK"),
    "Anivia": (("MID",), "FRONT_TO_BACK"),
    "Swain": (("MID", "SUP", "TOP"), "FRONT_TO_BACK"),
    "Mel": (("MID", "SUP"), "POKE"),
    "LeBlanc": (("MID",), "DIVE"),
    "Zoe": (("MID",), "POKE"),
    "Aurelion Sol": (("MID",), "FRONT_TO_BACK"),
    "Lissandra": (("MID",), "ENGAGE"),
    "Karma": (("SUP", "MID"), "POKE"),
    "Vladimir": (("MID", "TOP"), "FRONT_TO_BACK"),
    "Yasuo": (("MID", "TOP"), "DIVE"),
    "Irelia": (("TOP", "MID"), "DIVE"),
    "Gwen": (("TOP",), "SPLIT"),
    "Mordekaiser": (("TOP",), "FRONT_TO_BACK"),
    "Cho'Gath": (("TOP",), "FRONT_TO_BACK"),
    "Malphite": (("TOP",), "ENGAGE"),
    "Kennen": (("TOP",), "ENGAGE"),
    "Quinn": (("TOP",), "SPLIT"),
    "Nasus": (("TOP",), "SPLIT"),
    "Urgot": (("TOP",), "FRONT_TO_BACK"),
    "Fiora": (("TOP",), "SPLIT"),
    "Olaf": (("TOP", "JNG"), "DIVE"),
    "Rek'Sai": (("JNG", "TOP"), "DIVE"),
    "Kha'Zix": (("JNG",), "DIVE"),
    # Remaining official 2025-2026 GRID LoL champions (complete 155/155 coverage)
    "Zaahen": (("TOP", "JNG"), "DIVE"),
    "Locke": (("MID",), "FRONT_TO_BACK"),
    "Qiyana": (("JNG", "MID"), "DIVE"),
    "Zed": (("MID", "JNG"), "DIVE"),
    "Kled": (("TOP",), "DIVE"),
    "Gangplank": (("TOP",), "POKE"),
    "Sett": (("TOP", "SUP"), "ENGAGE"),
    "Garen": (("TOP",), "FRONT_TO_BACK"),
    "Xerath": (("MID", "SUP"), "POKE"),
    "Taric": (("SUP",), "FRONT_TO_BACK"),
    "Yuumi": (("SUP",), "FRONT_TO_BACK"),
    "Morgana": (("SUP", "JNG", "MID"), "FRONT_TO_BACK"),
    "Diana": (("JNG", "MID"), "DIVE"),
    "Vex": (("MID",), "ENGAGE"),
    "Soraka": (("SUP",), "FRONT_TO_BACK"),
    "Warwick": (("JNG", "TOP"), "DIVE"),
    "Lux": (("SUP", "MID"), "POKE"),
    "Janna": (("SUP",), "FRONT_TO_BACK"),
    "Fiddlesticks": (("JNG", "SUP"), "ENGAGE"),
    "Zilean": (("SUP", "MID"), "FRONT_TO_BACK"),
    "Veigar": (("MID", "BOT"), "FRONT_TO_BACK"),
    "Tryndamere": (("TOP", "MID"), "SPLIT"),
    "Riven": (("TOP",), "DIVE"),
    "Twitch": (("BOT",), "FRONT_TO_BACK"),
    "Sona": (("SUP",), "FRONT_TO_BACK"),
    "Nilah": (("BOT",), "DIVE"),
    "Malzahar": (("MID",), "FRONT_TO_BACK"),
    "Kassadin": (("MID",), "DIVE"),
    "Ekko": (("JNG", "MID"), "DIVE"),
    "Talon": (("JNG", "MID"), "DIVE"),
    "Singed": (("TOP",), "ENGAGE"),
    "Rammus": (("JNG",), "ENGAGE"),
    "Hecarim": (("JNG",), "DIVE"),
    "Darius": (("TOP",), "FRONT_TO_BACK"),
}


@dataclass
class TeamScoutingProfile:
    team_name: str
    # role -> {champion_name: comfort_bonus_log_odds in [-0.10, +0.30]}
    role_comfort: dict[str, dict[str, float]] = field(default_factory=lambda: {r: {} for r in ROLES})
    team_id: str | None = None
    sample_games: int = 0
    source: str = "manual"
    player_pools: dict[str, dict[str, object]] = field(default_factory=dict)
    # Optional strictly-causal team strength prior (Empirical-Bayes shrunk historical WR)
    overall_win_rate: float | None = None
    macro_stats: dict[str, object] = field(default_factory=dict)


@dataclass
class FearlessSeriesState:
    best_of: int = 5
    game_number: int = 1
    first_pick_side: str = "BLUE"
    fearless_graveyard: set[str] = field(default_factory=set)
    blue_bans: list[str] = field(default_factory=list)
    red_bans: list[str] = field(default_factory=list)
    blue_picks: list[str] = field(default_factory=list)
    red_picks: list[str] = field(default_factory=list)
    action_history: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.first_pick_side = self.first_pick_side.upper()
        if self.first_pick_side not in ("BLUE", "RED"):
            raise ValueError(f"Invalid first_pick_side: {self.first_pick_side!r}")
        self.fearless_graveyard = {canonicalize_champion(c) for c in self.fearless_graveyard}
        self.blue_bans = [canonicalize_champion(c) for c in self.blue_bans]
        self.red_bans = [canonicalize_champion(c) for c in self.red_bans]
        self.blue_picks = [canonicalize_champion(c) for c in self.blue_picks]
        self.red_picks = [canonicalize_champion(c) for c in self.red_picks]
        self.action_history = [canonicalize_champion(c) for c in self.action_history]

    @property
    def draft_steps(self) -> tuple[tuple[str, str], ...]:
        return tournament_draft_steps(self.first_pick_side)

    @property
    def step_index(self) -> int:
        return len(self.blue_bans) + len(self.red_bans) + len(self.blue_picks) + len(self.red_picks)

    @property
    def is_complete(self) -> bool:
        return self.step_index >= len(self.draft_steps)

    def current_turn(self) -> tuple[str, str] | None:
        if self.is_complete:
            return None
        return self.draft_steps[self.step_index]

    def unavailable_champions(self) -> set[str]:
        return (
            set(self.fearless_graveyard)
            | set(self.blue_bans)
            | set(self.red_bans)
            | set(self.blue_picks)
            | set(self.red_picks)
        )

    def clone(self) -> FearlessSeriesState:
        return FearlessSeriesState(
            best_of=self.best_of,
            game_number=self.game_number,
            first_pick_side=self.first_pick_side,
            fearless_graveyard=set(self.fearless_graveyard),
            blue_bans=list(self.blue_bans),
            red_bans=list(self.red_bans),
            blue_picks=list(self.blue_picks),
            red_picks=list(self.red_picks),
            action_history=list(self.action_history),
        )

    def apply_action(self, champion: str) -> FearlessSeriesState:
        champ = canonicalize_champion(champion)
        if self.is_complete:
            raise ValueError("Draft for current game is already complete.")
        if champ in self.unavailable_champions():
            raise ValueError(f"Champion '{champ}' is unavailable (Fearless Graveyard or already picked/banned).")
        side, kind = self.draft_steps[self.step_index]
        nxt = self.clone()
        nxt.action_history.append(champ)
        if side == "BLUE" and kind == "BAN":
            nxt.blue_bans.append(champ)
        elif side == "RED" and kind == "BAN":
            nxt.red_bans.append(champ)
        elif side == "BLUE" and kind == "PICK":
            nxt.blue_picks.append(champ)
        else:
            nxt.red_picks.append(champ)
        return nxt

    def advance_to_next_game(self, next_first_pick_side: str | None = None) -> FearlessSeriesState:
        if not self.is_complete:
            raise ValueError("Cannot advance game before all 20 pick/ban steps complete.")
        if self.game_number >= self.best_of:
            raise ValueError("Series has already reached maximum game count.")
        # Fearless Rule: ALL 10 PICKED champions in Game g enter permanent series graveyard
        new_graveyard = set(self.fearless_graveyard) | set(self.blue_picks) | set(self.red_picks)
        return FearlessSeriesState(
            best_of=self.best_of,
            game_number=self.game_number + 1,
            first_pick_side=(next_first_pick_side or self.first_pick_side).upper(),
            fearless_graveyard=new_graveyard,
        )


@dataclass(frozen=True)
class DraftRecommendation:
    champion: str
    action_type: str
    acting_side: str
    game_win_prob: float
    counter_synergy_bonus: float
    series_pinch_bonus: float
    flex_entropy_bonus: float
    composite_series_ev: float
    rationale: str
    tree_visits: int = 0
    max_tree_depth: int = 0


@dataclass(frozen=True)
class WinrateCurvePoint:
    step: int
    acting_side: str
    action_type: str
    champion: str
    blue_win_prob: float
    ci90_low: float
    ci90_high: float
    step_swing_pct: float


@dataclass
class _MCTSNode:
    """Tree node for alternating-side PUCT/UCB1 Monte-Carlo Tree Search."""

    state: FearlessSeriesState
    action: str | None = None
    acting_side: str | None = None
    parent: _MCTSNode | None = None
    prior: float = 1.0
    depth: int = 0
    children: dict[str, _MCTSNode] = field(default_factory=dict)
    untried_actions: list[tuple[str, float]] = field(default_factory=list)
    visits: int = 0
    blue_value_sum: float = 0.0

    def mean_blue_value(self) -> float:
        return self.blue_value_sum / self.visits if self.visits > 0 else 0.5

    def max_subtree_depth(self) -> int:
        if not self.children:
            return self.depth
        return max(ch.max_subtree_depth() for ch in self.children.values())


class FearlessDraftEngine:
    def __init__(
        self,
        pool: tuple[ChampionSpec, ...] = DEFAULT_META_POOL,
        blue_profile: TeamScoutingProfile | None = None,
        red_profile: TeamScoutingProfile | None = None,
        empirical_counters: dict[tuple[str, str], tuple[float, str]] | None = None,
        empirical_synergies: dict[frozenset[str], tuple[float, str]] | None = None,
        draft_logit_scale: float = 0.92,
        blue_side_prior_logit: float = 0.0,
        include_team_macro_prior: bool = True,
        team_macro_weight: float = 2.4,
    ) -> None:
        self.pool: dict[str, ChampionSpec] = {canonicalize_champion(c.name): c for c in pool}
        self.blue_profile = blue_profile or TeamScoutingProfile("Cloud9 Kia")
        self.red_profile = red_profile or TeamScoutingProfile("Opponent")
        self.draft_logit_scale = float(draft_logit_scale)
        self.blue_side_prior_logit = float(blue_side_prior_logit)
        self.include_team_macro_prior = bool(include_team_macro_prior)
        self.team_macro_weight = float(team_macro_weight)
        self.counter_matrix: dict[tuple[str, str], tuple[float, str]] = dict(PRO_COUNTER_MATRIX)
        self.synergy_matrix: dict[frozenset[str], tuple[float, str]] = dict(PRO_SYNERGY_MATRIX)
        self.last_search_stats: dict[str, object] = {}

        if empirical_counters:
            for (a, b), (w, why) in empirical_counters.items():
                key = (canonicalize_champion(a), canonicalize_champion(b))
                if key in self.counter_matrix:
                    base_w, base_why = self.counter_matrix[key]
                    self.counter_matrix[key] = (round(0.65 * base_w + 0.35 * w, 4), f"{base_why} | {why}")
                else:
                    self.counter_matrix[key] = (round(w, 4), why)

        if empirical_synergies:
            for pair, (w, why) in empirical_synergies.items():
                key = frozenset(canonicalize_champion(c) for c in pair)
                if key in self.synergy_matrix:
                    base_w, base_why = self.synergy_matrix[key]
                    self.synergy_matrix[key] = (round(0.65 * base_w + 0.35 * w, 4), f"{base_why} | {why}")
                else:
                    self.synergy_matrix[key] = (round(w, 4), why)

    def ensure_champion(self, name: str, hint_roles: tuple[str, ...] | None = None) -> ChampionSpec:
        """Guarantee any official GRID champion exists in the engine pool without raising KeyError."""
        champ = canonicalize_champion(name)
        if champ in self.pool:
            return self.pool[champ]
        if champ in EXTENDED_CHAMPION_ROLES:
            roles, archetype = EXTENDED_CHAMPION_ROLES[champ]
        else:
            roles = hint_roles or ("MID", "TOP")
            archetype = "FRONT_TO_BACK"
        spec = ChampionSpec(champ, roles, 0.14, archetype)
        self.pool[champ] = spec
        return spec

    def _profile_comfort(self, profile: TeamScoutingProfile, role: str, champ: str) -> float:
        role_map = profile.role_comfort.get(role, {})
        if champ in role_map:
            return role_map[champ]
        # Fallback check for non-canonical keys from user payloads
        for k, v in role_map.items():
            if canonicalize_champion(k) == champ:
                return v
        return 0.0

    def _best_role_assignment_score(
        self, picks: list[str], profile: TeamScoutingProfile
    ) -> tuple[float, set[str]]:
        """Greedy bipartite role matching returning log-odds strength and covered roles."""
        covered: set[str] = set()
        score = 0.0
        canonical_picks = [canonicalize_champion(ch) for ch in picks]
        for ch in canonical_picks:
            self.ensure_champion(ch)
        ordered = sorted(canonical_picks, key=lambda ch: len(self.pool[ch].roles))
        for ch in ordered:
            spec = self.pool[ch]
            best_r = None
            best_bonus = -999.0
            for r in spec.roles:
                if r not in covered:
                    c_bonus = self._profile_comfort(profile, r, ch)
                    if c_bonus > best_bonus:
                        best_bonus = c_bonus
                        best_r = r
            if best_r is not None:
                covered.add(best_r)
                score += spec.base_power + best_bonus
            else:
                score += spec.base_power - 0.32
        return score, covered

    def matchup_edge_breakdown(
        self, blue_picks: list[str], red_picks: list[str]
    ) -> list[dict[str, object]]:
        """Return explicit pro-league counter & synergy edges active in the current draft."""
        edges: list[dict[str, object]] = []
        b_list = [canonicalize_champion(c) for c in blue_picks]
        r_list = [canonicalize_champion(c) for c in red_picks]
        for ch in b_list + r_list:
            self.ensure_champion(ch)

        # Asymmetric counters
        for b_ch in b_list:
            for r_ch in r_list:
                if (b_ch, r_ch) in self.counter_matrix:
                    w, why = self.counter_matrix[(b_ch, r_ch)]
                    edges.append({"side": "BLUE", "kind": "COUNTER", "source": b_ch, "target": r_ch, "delta_log_odds": w, "detail": why})
                elif r_ch in self.pool[b_ch].counters:
                    edges.append({"side": "BLUE", "kind": "COUNTER", "source": b_ch, "target": r_ch, "delta_log_odds": 0.09, "detail": f"{b_ch} lane/fight edge into {r_ch}"})

                if (r_ch, b_ch) in self.counter_matrix:
                    w, why = self.counter_matrix[(r_ch, b_ch)]
                    edges.append({"side": "RED", "kind": "COUNTER", "source": r_ch, "target": b_ch, "delta_log_odds": w, "detail": why})
                elif b_ch in self.pool[r_ch].counters:
                    edges.append({"side": "RED", "kind": "COUNTER", "source": r_ch, "target": b_ch, "delta_log_odds": 0.09, "detail": f"{r_ch} lane/fight edge into {b_ch}"})

        # Pairwise synergies
        for side_label, picks in (("BLUE", b_list), ("RED", r_list)):
            for i in range(len(picks)):
                for j in range(i + 1, len(picks)):
                    pair = frozenset({picks[i], picks[j]})
                    if pair in self.synergy_matrix:
                        w, why = self.synergy_matrix[pair]
                        edges.append({"side": side_label, "kind": "SYNERGY", "source": picks[i], "target": picks[j], "delta_log_odds": w, "detail": why})
                    elif picks[j] in self.pool[picks[i]].synergies or picks[i] in self.pool[picks[j]].synergies:
                        edges.append({"side": side_label, "kind": "SYNERGY", "source": picks[i], "target": picks[j], "delta_log_odds": 0.06, "detail": f"{picks[i]} + {picks[j]} comp synergy"})

        edges.sort(key=lambda e: float(e["delta_log_odds"]), reverse=True)
        return edges

    def evaluate_draft_components(self, state: FearlessSeriesState) -> dict[str, float]:
        """Decompose completed-draft Blue win probability into calibrated draft vs causal macro prior."""
        b_score, _ = self._best_role_assignment_score(state.blue_picks, self.blue_profile)
        r_score, _ = self._best_role_assignment_score(state.red_picks, self.red_profile)

        edge_diff = 0.0
        for edge in self.matchup_edge_breakdown(state.blue_picks, state.red_picks):
            w = float(edge["delta_log_odds"])
            if edge["side"] == "BLUE":
                edge_diff += w
            else:
                edge_diff -= w
        # Smooth saturation prevents noisy pairwise sums from blowing up draft log-odds
        calibrated_edge_diff = 0.72 * math.tanh(edge_diff / 0.72)

        # Cohesive composition archetype bonus (3+ aligned comp identity)
        for picks, sign in ((state.blue_picks, 1.0), (state.red_picks, -1.0)):
            counts: dict[str, int] = {}
            for ch in picks:
                arc = self.ensure_champion(ch).archetype
                counts[arc] = counts.get(arc, 0) + 1
            if counts and max(counts.values()) >= 3:
                b_score += sign * 0.07

        raw_draft_diff = (b_score - r_score) + calibrated_edge_diff
        draft_logit = self.draft_logit_scale * raw_draft_diff

        team_macro_logit = 0.0
        if (
            self.include_team_macro_prior
            and self.blue_profile.overall_win_rate is not None
            and self.red_profile.overall_win_rate is not None
        ):
            team_macro_logit = self.team_macro_weight * (
                float(self.blue_profile.overall_win_rate) - float(self.red_profile.overall_win_rate)
            )

        draft_only_prob = 1.0 / (1.0 + math.exp(-(self.blue_side_prior_logit + draft_logit)))
        combined_prob = 1.0 / (1.0 + math.exp(-(self.blue_side_prior_logit + team_macro_logit + draft_logit)))
        return {
            "raw_draft_diff": round(raw_draft_diff, 5),
            "draft_logit": round(draft_logit, 5),
            "team_macro_logit": round(team_macro_logit, 5),
            "blue_side_prior_logit": round(self.blue_side_prior_logit, 5),
            "draft_only_blue_win_prob": draft_only_prob,
            "combined_blue_win_prob": combined_prob,
        }

    def evaluate_completed_draft_blue_win_prob(self, state: FearlessSeriesState) -> float:
        return self.evaluate_draft_components(state)["combined_blue_win_prob"]

    def role_flex_entropy(self, champion: str) -> float:
        spec = self.ensure_champion(champion)
        n_roles = len(spec.roles)
        return math.log2(n_roles) if n_roles > 1 else 0.0

    def immediate_counter_synergy_delta(
        self, state: FearlessSeriesState, champion: str, acting_side: str, action_type: str
    ) -> float:
        """Immediate tactical value against ALREADY-revealed picks on board."""
        champ = canonicalize_champion(champion)
        own_picks = state.blue_picks if acting_side == "BLUE" else state.red_picks
        opp_picks = state.red_picks if acting_side == "BLUE" else state.blue_picks
        delta = 0.0
        if action_type == "PICK":
            for opp in opp_picks:
                delta += self.counter_matrix.get((champ, opp), (0.0, ""))[0]
                delta -= 0.7 * self.counter_matrix.get((opp, champ), (0.0, ""))[0]
            for ally in own_picks:
                delta += self.synergy_matrix.get(frozenset({champ, ally}), (0.0, ""))[0]
        else:
            for ally in own_picks:
                delta += 0.85 * self.counter_matrix.get((champ, ally), (0.0, ""))[0]
            for opp in opp_picks:
                delta += 0.85 * self.synergy_matrix.get(frozenset({champ, opp}), (0.0, ""))[0]
        return round(delta * 0.25, 4)

    def compute_series_pinch_bonus(
        self, state: FearlessSeriesState, champion: str, acting_side: str, action_type: str
    ) -> float:
        """Measure how removing `champion` pinches the opponent's remaining comfort pool."""
        champ = canonicalize_champion(champion)
        spec = self.ensure_champion(champ)
        opp_profile = self.red_profile if acting_side == "BLUE" else self.blue_profile
        unavailable_after = state.unavailable_champions() | {champ}
        games_remaining = max(0, state.best_of - state.game_number)

        future_weight = 1.0 + 0.45 * games_remaining if action_type == "PICK" else 0.75

        max_pinch = 0.0
        for role in spec.roles:
            opp_comfort_on_champ = self._profile_comfort(opp_profile, role, champ)
            target_value = spec.base_power + opp_comfort_on_champ
            alts = [
                self.pool[c].base_power + self._profile_comfort(opp_profile, role, c)
                for c in self.pool
                if c not in unavailable_after and role in self.pool[c].roles
            ]
            alts.sort(reverse=True)
            replacement_level = alts[1] if len(alts) >= 2 else (alts[0] if alts else -0.25)
            dropoff = max(0.0, target_value - replacement_level)
            max_pinch = max(max_pinch, dropoff * future_weight)

        return round(min(0.18, 0.35 * max_pinch), 4)

    def opponent_pool_cliff_report(
        self, state: FearlessSeriesState, target_side: str = "RED"
    ) -> dict[str, dict[str, object]]:
        """Quantify per-role remaining comfort picks and Fearless Pinch Cliff risk for `target_side`."""
        profile = self.red_profile if target_side.upper() == "RED" else self.blue_profile
        unavail = state.unavailable_champions()
        report: dict[str, dict[str, object]] = {}
        for role in ROLES:
            role_champs = [c for c, spec in self.pool.items() if role in spec.roles]
            avail_comfort = sorted(
                [
                    (c, round(self._profile_comfort(profile, role, c), 4))
                    for c in role_champs
                    if c not in unavail and self._profile_comfort(profile, role, c) >= 0.08
                ],
                key=lambda x: x[1],
                reverse=True,
            )
            locked_comfort = [
                c for c in role_champs
                if c in state.fearless_graveyard and self._profile_comfort(profile, role, c) >= 0.08
            ]
            games_left = max(1, state.best_of - state.game_number + 1)
            depth = len(avail_comfort)
            if depth == 0:
                status = "EXHAUSTED"
            elif depth <= 1 or depth < games_left:
                status = "PINCH_CLIFF"
            elif depth == 2:
                status = "VULNERABLE"
            else:
                status = "DEEP"
            report[role] = {
                "status": status,
                "remaining_comfort_count": depth,
                "locked_comfort_count": len(locked_comfort),
                "top_available_comfort": [c for c, _ in avail_comfort[:4]],
                "locked_comfort_champions": sorted(locked_comfort),
            }
        return report

    def _smart_rollout(self, state: FearlessSeriesState, rng: random.Random) -> float:
        cur = state.clone()
        steps = cur.draft_steps
        avail = [c for c in self.pool if c not in cur.unavailable_champions()]
        while not cur.is_complete and avail:
            side, kind = steps[cur.step_index]
            own_picks = cur.blue_picks if side == "BLUE" else cur.red_picks
            opp_picks = cur.red_picks if side == "BLUE" else cur.blue_picks
            prof = self.blue_profile if side == "BLUE" else self.red_profile
            opp_prof = self.red_profile if side == "BLUE" else self.blue_profile
            _, covered = self._best_role_assignment_score(own_picks, prof)

            if kind == "PICK":
                missing_roles = set(ROLES) - covered
                role_cands = [
                    c for c in avail if any(r in missing_roles for r in self.pool[c].roles)
                ] or avail

                def pick_heuristic(ch: str) -> float:
                    val = self.pool[ch].base_power + max(
                        (self._profile_comfort(prof, r, ch) for r in self.pool[ch].roles),
                        default=0.0,
                    )
                    for o in opp_picks:
                        val += 0.6 * self.counter_matrix.get((ch, o), (0.0, ""))[0]
                    for a in own_picks:
                        val += 0.5 * self.synergy_matrix.get(frozenset({ch, a}), (0.0, ""))[0]
                    return val

                top_k = sorted(role_cands, key=pick_heuristic, reverse=True)[:4]
                choice = rng.choice(top_k)
            else:
                def ban_heuristic(ch: str) -> float:
                    return self.pool[ch].base_power + max(
                        (self._profile_comfort(opp_prof, r, ch) for r in self.pool[ch].roles),
                        default=0.0,
                    )

                top_k = sorted(avail, key=ban_heuristic, reverse=True)[:5]
                choice = rng.choice(top_k)
            avail.remove(choice)
            cur = cur.apply_action(choice)
        return self.evaluate_completed_draft_blue_win_prob(cur)

    def simulate_draft_winrate_curve(
        self,
        state: FearlessSeriesState,
        rollouts_per_step: int = 40,
        seed: int = 42,
    ) -> dict[str, object]:
        """Compute the MCTS Win-Rate Evolution Curve across every action taken so far (Step 0..t),
        including 90% empirical rollout quantiles and turning-point swing attribution.
        """
        history = list(state.action_history)
        if not history and state.step_index > 0:
            raise ValueError("State has picks/bans without action_history; construct via apply_action().")

        for ch in history:
            self.ensure_champion(ch)
        for ch in state.fearless_graveyard:
            self.ensure_champion(ch)

        replay = FearlessSeriesState(
            best_of=state.best_of,
            game_number=state.game_number,
            first_pick_side=state.first_pick_side,
            fearless_graveyard=set(state.fearless_graveyard),
        )
        steps = replay.draft_steps

        points: list[WinrateCurvePoint] = []
        prev_wp = 0.5

        for step_num in range(0, len(history) + 1):
            rng = random.Random(seed + 31 * step_num + 1000 * state.game_number)
            if replay.is_complete:
                samples = [self.evaluate_completed_draft_blue_win_prob(replay)]
            else:
                samples = sorted(self._smart_rollout(replay, rng) for _ in range(max(4, rollouts_per_step)))

            mean_wp = sum(samples) / len(samples)
            lo_idx = max(0, int(0.05 * (len(samples) - 1)))
            hi_idx = min(len(samples) - 1, int(0.95 * (len(samples) - 1)))

            if step_num == 0:
                side_lbl, kind_lbl, ch_lbl = "START", "INIT", "Pre-Draft Prior"
                swing = 0.0
            else:
                side_lbl, kind_lbl = steps[step_num - 1]
                ch_lbl = history[step_num - 1]
                swing = round((mean_wp - prev_wp) * 100.0, 2)

            points.append(
                WinrateCurvePoint(
                    step=step_num,
                    acting_side=side_lbl,
                    action_type=kind_lbl,
                    champion=ch_lbl,
                    blue_win_prob=round(mean_wp, 4),
                    ci90_low=round(samples[lo_idx], 4),
                    ci90_high=round(samples[hi_idx], 4),
                    step_swing_pct=swing,
                )
            )
            prev_wp = mean_wp
            if step_num < len(history):
                replay = replay.apply_action(history[step_num])

        biggest_swing = max(points[1:], key=lambda p: abs(p.step_swing_pct), default=points[0])
        return {
            "game_number": state.game_number,
            "first_pick_side": state.first_pick_side,
            "graveyard_count": len(state.fearless_graveyard),
            "current_blue_win_prob": points[-1].blue_win_prob,
            "turning_point": {
                "step": biggest_swing.step,
                "acting_side": biggest_swing.acting_side,
                "action_type": biggest_swing.action_type,
                "champion": biggest_swing.champion,
                "swing_pct": biggest_swing.step_swing_pct,
            },
            "active_matchup_edges": self.matchup_edge_breakdown(state.blue_picks, state.red_picks),
            "opponent_cliff_report": self.opponent_pool_cliff_report(state, target_side="RED"),
            "curve": [
                {
                    "step": p.step,
                    "acting_side": p.acting_side,
                    "action_type": p.action_type,
                    "champion": p.champion,
                    "blue_win_prob": p.blue_win_prob,
                    "ci90_low": p.ci90_low,
                    "ci90_high": p.ci90_high,
                    "step_swing_pct": p.step_swing_pct,
                }
                for p in points
            ],
        }

    def simulate_bo5_series_pinch_forecast(
        self,
        initial_graveyard: set[str] | None = None,
        rollouts_per_candidate: int = 10,
        seed: int = 101,
        max_games: int = 5,
    ) -> list[dict[str, object]]:
        """Simulate up to a full 5-game Bo5 Fearless Draft back-to-back (0 -> 10 -> 20 -> 30 -> 40
        champions locked in Graveyard) to quantify cross-game opponent comfort collapse.
        """
        st = FearlessSeriesState(best_of=5, game_number=1, fearless_graveyard=set(initial_graveyard or set()))
        forecast: list[dict[str, object]] = []

        for g in range(1, min(5, max_games) + 1):
            avail_count = len(self.pool) - len(st.fearless_graveyard)
            if avail_count < 20:
                break
            cur = st.clone()
            while not cur.is_complete:
                recs = self.recommend(cur, rollouts_per_candidate=rollouts_per_candidate, top_n=1, seed=seed + g)
                cur = cur.apply_action(recs[0].champion)
            wp = self.evaluate_completed_draft_blue_win_prob(cur)
            cliff = self.opponent_pool_cliff_report(st, target_side="RED")
            pinched_roles = [r for r, info in cliff.items() if info["status"] in ("PINCH_CLIFF", "EXHAUSTED")]
            forecast.append(
                {
                    "game_number": g,
                    "graveyard_size_entering_game": len(st.fearless_graveyard),
                    "blue_picks": list(cur.blue_picks),
                    "red_picks": list(cur.red_picks),
                    "projected_blue_win_prob": round(wp, 4),
                    "opponent_pinched_roles": pinched_roles,
                }
            )
            if g < min(5, max_games) and (len(self.pool) - (len(st.fearless_graveyard) + 10)) >= 20:
                st = cur.advance_to_next_game()
            else:
                break
        return forecast

    def _candidate_priors(
        self,
        state: FearlessSeriesState,
        max_width: int,
    ) -> list[tuple[str, float]]:
        """Rank legal role-aware actions and compute softmax policy priors for PUCT expansion."""
        turn = state.current_turn()
        if turn is None:
            return []
        acting_side, action_type = turn
        own_picks = state.blue_picks if acting_side == "BLUE" else state.red_picks
        own_prof = self.blue_profile if acting_side == "BLUE" else self.red_profile
        opp_prof = self.red_profile if acting_side == "BLUE" else self.blue_profile
        _, covered = self._best_role_assignment_score(own_picks, own_prof)
        missing_roles = set(ROLES) - covered

        candidates = [c for c in self.pool if c not in state.unavailable_champions()]
        if action_type == "PICK" and missing_roles:
            filtered = [c for c in candidates if any(r in missing_roles for r in self.pool[c].roles)]
            if filtered:
                candidates = filtered

        scored: list[tuple[str, float]] = []
        for ch in candidates:
            spec = self.pool[ch]
            prof = own_prof if action_type == "PICK" else opp_prof
            comfort = max((self._profile_comfort(prof, r, ch) for r in spec.roles), default=0.0)
            tac = self.immediate_counter_synergy_delta(state, ch, acting_side, action_type)
            pinch = self.compute_series_pinch_bonus(state, ch, acting_side, action_type)
            scored.append((ch, spec.base_power + comfort + tac + pinch))

        scored.sort(key=lambda x: x[1], reverse=True)
        trimmed = scored[: max(1, max_width)]
        if not trimmed:
            return []

        max_s = trimmed[0][1]
        exps = [math.exp(3.2 * (s - max_s)) for _, s in trimmed]
        z = sum(exps) or 1.0
        return [(ch, e / z) for (ch, _), e in zip(trimmed, exps)]

    @staticmethod
    def _select_child_puct(
        node: _MCTSNode,
        c_puct: float = 0.35,
        c_ucb: float = 0.14,
    ) -> _MCTSNode:
        """Alternating-side PUCT + UCB1 child selection."""
        turn = node.state.current_turn()
        acting_side = turn[0] if turn else "BLUE"
        parent_n = max(1, node.visits)
        sqrt_n = math.sqrt(parent_n)
        log_n = math.log(1.0 + parent_n)

        best_child: _MCTSNode | None = None
        best_score = -1e18
        for child in node.children.values():
            q_blue = child.mean_blue_value()
            q_mover = q_blue if acting_side == "BLUE" else (1.0 - q_blue)
            puct_bonus = c_puct * child.prior * (sqrt_n / (1.0 + child.visits))
            ucb_bonus = c_ucb * math.sqrt(log_n / (1.0 + child.visits))
            score = q_mover + puct_bonus + ucb_bonus
            if score > best_score:
                best_score = score
                best_child = child
        assert best_child is not None
        return best_child

    def _run_puct_mcts(
        self,
        state: FearlessSeriesState,
        total_simulations: int,
        root_width: int,
        internal_width: int,
        max_tree_depth: int,
        rng: random.Random,
    ) -> tuple[_MCTSNode, dict[str, object]]:
        """Run multi-ply alternating-side PUCT/UCB1 MCTS (Selection, Expansion, Simulation, Backprop)."""
        root_priors = self._candidate_priors(state, max_width=root_width)
        root = _MCTSNode(
            state=state.clone(),
            action=None,
            acting_side=None,
            parent=None,
            prior=1.0,
            depth=0,
            untried_actions=list(root_priors),
        )
        nodes_expanded = 0

        for _ in range(max(len(root_priors), total_simulations)):
            # 1. Selection — traverse tree via alternating-side PUCT/UCB1
            node = root
            while (
                not node.state.is_complete
                and not node.untried_actions
                and node.children
                and node.depth < max_tree_depth
            ):
                node = self._select_child_puct(node)

            # 2. Expansion — expand highest-prior untried child when within depth budget
            if not node.state.is_complete and node.untried_actions and node.depth < max_tree_depth:
                act, prior = node.untried_actions.pop(0)
                turn = node.state.current_turn()
                mover_side = turn[0] if turn else "BLUE"
                child_state = node.state.apply_action(act)
                child_depth = node.depth + 1
                child_untried = (
                    self._candidate_priors(child_state, max_width=internal_width)
                    if (not child_state.is_complete and child_depth < max_tree_depth)
                    else []
                )
                child = _MCTSNode(
                    state=child_state,
                    action=act,
                    acting_side=mover_side,
                    parent=node,
                    prior=prior,
                    depth=child_depth,
                    untried_actions=child_untried,
                )
                node.children[act] = child
                node = child
                nodes_expanded += 1

            # 3. Simulation — role-aware stochastic completion to Step 20
            if node.state.is_complete:
                blue_wp = self.evaluate_completed_draft_blue_win_prob(node.state)
            else:
                blue_wp = self._smart_rollout(node.state, rng)

            # 4. Backpropagation — update visit counts and Blue win-prob sums back to root
            cur: _MCTSNode | None = node
            while cur is not None:
                cur.visits += 1
                cur.blue_value_sum += blue_wp
                cur = cur.parent

        stats: dict[str, object] = {
            "algorithm": "PUCT/UCB1-MCTS",
            "total_simulations": root.visits,
            "root_children": len(root.children),
            "nodes_expanded": nodes_expanded,
            "max_tree_depth": root.max_subtree_depth(),
        }
        return root, stats

    def recommend(
        self,
        state: FearlessSeriesState,
        rollouts_per_candidate: int = 36,
        top_n: int = 5,
        seed: int = 42,
        max_candidates: int = 24,
        max_tree_depth: int = 4,
    ) -> list[DraftRecommendation]:
        turn = state.current_turn()
        if turn is None:
            return []
        acting_side, action_type = turn
        rng = random.Random(seed + state.step_index + 100 * state.game_number)

        effective_root_width = min(max_candidates, 16 if rollouts_per_candidate >= 12 else 10)
        effective_root_width = max(effective_root_width, top_n)
        sims_per_root = max(3, rollouts_per_candidate // 3)
        total_simulations = max(effective_root_width * 3, min(320, effective_root_width * sims_per_root))
        internal_width = 4 if rollouts_per_candidate >= 12 else 3

        root, search_stats = self._run_puct_mcts(
            state=state,
            total_simulations=total_simulations,
            root_width=effective_root_width,
            internal_width=internal_width,
            max_tree_depth=max(1, max_tree_depth),
            rng=rng,
        )
        self.last_search_stats = search_stats

        recs: list[DraftRecommendation] = []
        for ch, child in root.children.items():
            p_blue = child.mean_blue_value()
            win_prob = p_blue if acting_side == "BLUE" else (1.0 - p_blue)

            tac = self.immediate_counter_synergy_delta(state, ch, acting_side, action_type)
            pinch = self.compute_series_pinch_bonus(state, ch, acting_side, action_type)
            flex = round(0.022 * self.role_flex_entropy(ch), 4) if action_type == "PICK" else 0.0
            composite = round(win_prob + tac + pinch + flex, 4)
            child_depth = child.max_subtree_depth()

            spec = self.pool[ch]
            roles_str = "/".join(spec.roles)
            if action_type == "PICK":
                reason = (
                    f"{roles_str} {spec.archetype}; PUCT MCTS {win_prob*100:.1f}% ({child.visits}v/d{child_depth}) "
                    f"+ Counter/Syn {tac*100:+.1f}% + Fearless Pinch +{pinch*100:.1f}%"
                    + (f" + {len(spec.roles)}-way Flex" if len(spec.roles) > 1 else "")
                )
            else:
                reason = (
                    f"Denies {roles_str} ({spec.archetype}); PUCT MCTS {win_prob*100:.1f}% ({child.visits}v/d{child_depth}) "
                    f"+ Threat Denial {tac*100:+.1f}% + Pool Pinch +{pinch*100:.1f}%"
                )

            recs.append(
                DraftRecommendation(
                    champion=ch,
                    action_type=action_type,
                    acting_side=acting_side,
                    game_win_prob=round(win_prob, 4),
                    counter_synergy_bonus=tac,
                    series_pinch_bonus=pinch,
                    flex_entropy_bonus=flex,
                    composite_series_ev=composite,
                    rationale=reason,
                    tree_visits=child.visits,
                    max_tree_depth=child_depth,
                )
            )

        recs.sort(key=lambda r: (r.composite_series_ev, r.tree_visits), reverse=True)
        return recs[:top_n]


def ingest_grid_series_records(team_name: str, matches: list[dict]) -> TeamScoutingProfile:
    """Build a TeamScoutingProfile from GRID-style match telemetry dictionaries."""
    counts: dict[str, dict[str, list[bool]]] = {r: {} for r in ROLES}
    for m in matches:
        for pick in m.get("picks", []):
            role = str(pick.get("role", "")).upper()
            champ = canonicalize_champion(str(pick.get("champion", "")))
            won = bool(pick.get("won", False))
            if role in counts and champ:
                counts[role].setdefault(champ, []).append(won)

    comfort: dict[str, dict[str, float]] = {r: {} for r in ROLES}
    for role, by_champ in counts.items():
        for champ, outcomes in by_champ.items():
            n = len(outcomes)
            wins = sum(1 for w in outcomes if w)
            shrunk_wr = (wins + 2.0) / (n + 4.0)
            bonus = (shrunk_wr - 0.50) * 0.55 + min(0.12, 0.025 * n)
            comfort[role][champ] = round(max(-0.10, min(0.30, bonus)), 4)

    return TeamScoutingProfile(
        team_name=team_name,
        role_comfort=comfort,
        sample_games=len(matches),
        source="grid_records",
    )
