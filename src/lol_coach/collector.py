from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
import httpx

from lol_coach.config import LiveApiConfig, TriggerConfig


def format_game_time(seconds: float) -> str:
    total = max(0, int(seconds))
    return f"{total // 60:02d}:{total % 60:02d}"


@dataclass(slots=True)
class PlayerSummary:
    name: str
    champion: str
    team: str  # "ORDER" (蓝方) or "CHAOS" (红方)
    position: str
    level: int
    kills: int
    deaths: int
    assists: int
    cs: int
    ward_score: float
    is_dead: bool
    respawn_timer: float
    major_items: list[str]
    item_gold: int
    spells: list[str]


@dataclass(slots=True)
class ObjectiveStatus:
    next_dragon_in: int | None
    dragon_is_elder: bool
    next_baron_in: int | None
    next_grubs_in: int | None
    next_herald_in: int | None
    ally_dragons: int
    enemy_dragons: int
    ally_turrets_taken: int
    enemy_turrets_taken: int
    ally_barons: int
    enemy_barons: int


@dataclass(slots=True)
class GameSnapshot:
    game_time: float
    game_mode: str
    map_name: str
    active_name: str
    active_champion: str
    active_team: str
    active_position: str
    active_level: int
    active_gold: int
    active_hp_pct: int
    active_is_dead: bool
    active_respawn: float
    active_major_items: list[str]
    allies: list[PlayerSummary]
    enemies: list[PlayerSummary]
    objectives: ObjectiveStatus
    events: list[dict[str, Any]] = field(default_factory=list)
    game_ended: bool = False

    def to_compact_dict(self, recent_window_sec: float = 75.0) -> dict[str, Any]:
        """Compact, high-signal game state dictionary designed for low-token LLM prompts."""
        ally_kills = sum(p.kills for p in self.allies)
        enemy_kills = sum(p.kills for p in self.enemies)
        ally_item_gold = sum(p.item_gold for p in self.allies)
        enemy_item_gold = sum(p.item_gold for p in self.enemies)

        def _pack_player(p: PlayerSummary) -> str:
            pos = p.position or "?"
            status = f"阵亡({int(p.respawn_timer)}s)" if p.is_dead else "存活"
            items = ",".join(p.major_items[:3]) if p.major_items else "散件"
            return f"{pos}:{p.champion} Lv{p.level} {p.kills}/{p.deaths}/{p.assists} CS{p.cs} [{status}] 装:{items}"

        recent_events: list[str] = []
        cutoff = self.game_time - recent_window_sec
        for ev in self.events:
            ev_time = float(ev.get("EventTime", 0.0))
            if ev_time < cutoff:
                continue
            name = ev.get("EventName", "")
            if name in {
                "ChampionKill",
                "TurretKilled",
                "InhibKilled",
                "DragonKill",
                "HeraldKill",
                "HordeKill",
                "BaronKill",
                "AtakhanKill",
            }:
                recent_events.append(_format_event(ev))

        obj = self.objectives
        timers: dict[str, str] = {}
        if obj.next_dragon_in is not None:
            label = "远古龙" if obj.dragon_is_elder else "小龙"
            timers[label] = "已刷新" if obj.next_dragon_in <= 0 else f"{obj.next_dragon_in}s后"
        if obj.next_grubs_in is not None:
            timers["巢虫"] = "已刷新" if obj.next_grubs_in <= 0 else f"{obj.next_grubs_in}s后"
        if obj.next_herald_in is not None:
            timers["峡谷先锋"] = "已刷新" if obj.next_herald_in <= 0 else f"{obj.next_herald_in}s后"
        if obj.next_baron_in is not None:
            timers["大龙"] = "已刷新" if obj.next_baron_in <= 0 else f"{obj.next_baron_in}s后"

        return {
            "time": format_game_time(self.game_time),
            "side": "蓝方(左下)" if self.active_team == "ORDER" else "红方(右上)",
            "me": {
                "champion": self.active_champion,
                "pos": self.active_position or "?",
                "lv": self.active_level,
                "gold": self.active_gold,
                "hp_pct": self.active_hp_pct,
                "dead": self.active_is_dead,
                "respawn_s": int(self.active_respawn),
            },
            "score": f"己方 {ally_kills} : {enemy_kills} 敌方",
            "item_gold_diff": ally_item_gold - enemy_item_gold,
            "objectives": {
                "ally_dragons": obj.ally_dragons,
                "enemy_dragons": obj.enemy_dragons,
                "ally_turrets": obj.ally_turrets_taken,
                "enemy_turrets": obj.enemy_turrets_taken,
                "ally_barons": obj.ally_barons,
                "enemy_barons": obj.enemy_barons,
                "timers": timers,
            },
            "allies": [_pack_player(p) for p in self.allies],
            "enemies": [_pack_player(p) for p in self.enemies],
            "recent_events": recent_events[-8:],
        }


def _player_identifier(raw_player: dict[str, Any]) -> str:
    return (
        raw_player.get("riotIdGameName")
        or raw_player.get("riotId")
        or raw_player.get("summonerName")
        or raw_player.get("championName")
        or ""
    )


def _format_event(ev: dict[str, Any]) -> str:
    t = format_game_time(float(ev.get("EventTime", 0.0)))
    name = ev.get("EventName", "")
    if name == "ChampionKill":
        return f"{t} 击杀: {ev.get('KillerName', '?')} 击杀 {ev.get('VictimName', '?')}"
    if name == "TurretKilled":
        return f"{t} 推塔: {ev.get('TurretKilled', '?')} (by {ev.get('KillerName', '?')})"
    if name == "InhibKilled":
        return f"{t} 破水晶: {ev.get('InhibKilled', '?')}"
    if name == "DragonKill":
        return f"{t} 小龙({ev.get('DragonType', '')}): {ev.get('KillerName', '?')} 击杀"
    if name == "BaronKill":
        return f"{t} 大龙: {ev.get('KillerName', '?')} 击杀"
    if name == "HeraldKill":
        return f"{t} 先锋: {ev.get('KillerName', '?')} 击杀"
    if name == "HordeKill":
        return f"{t} 巢虫: {ev.get('KillerName', '?')} 击杀"
    if name == "AtakhanKill":
        return f"{t} 厄塔汗: {ev.get('KillerName', '?')} 击杀"
    return f"{t} {name}"


def parse_all_game_data(raw: dict[str, Any], trigger_cfg: TriggerConfig) -> GameSnapshot:
    """Parse raw JSON from Riot Live Client Data API into a GameSnapshot."""
    game_data = raw.get("gameData", {})
    game_time = float(game_data.get("gameTime", 0.0))
    game_mode = str(game_data.get("gameMode", "CLASSIC"))
    map_name = str(game_data.get("mapName", "Map11"))

    active_raw = raw.get("activePlayer", {})
    active_ids = {
        str(active_raw.get("riotId", "")),
        str(active_raw.get("riotIdGameName", "")),
        str(active_raw.get("summonerName", "")),
    }
    active_ids.discard("")

    all_players_raw = raw.get("allPlayers", [])
    parsed_players: list[PlayerSummary] = []
    name_to_team: dict[str, str] = {}
    active_player_summary: PlayerSummary | None = None

    for p in all_players_raw:
        scores = p.get("scores", {})
        items_raw = p.get("items", [])
        major_items: list[str] = []
        item_gold = 0
        for item in items_raw:
            price = int(item.get("price", 0))
            count = int(item.get("count", 1))
            item_gold += price * max(1, count)
            # Completed legendary/mythic/tier-2 boots usually >= 1100g; core items >= 2200g
            if price >= 2200:
                major_items.append(str(item.get("displayName", "")))

        spells_raw = p.get("summonerSpells", {})
        spells = [
            str(spells_raw.get("summonerSpellOne", {}).get("displayName", "")),
            str(spells_raw.get("summonerSpellTwo", {}).get("displayName", "")),
        ]
        spells = [s for s in spells if s]

        p_ids = {
            str(p.get("riotId", "")),
            str(p.get("riotIdGameName", "")),
            str(p.get("summonerName", "")),
        }
        p_ids.discard("")

        summary = PlayerSummary(
            name=_player_identifier(p),
            champion=str(p.get("championName", "Unknown")),
            team=str(p.get("team", "ORDER")),
            position=str(p.get("position", "")),
            level=int(p.get("level", 1)),
            kills=int(scores.get("kills", 0)),
            deaths=int(scores.get("deaths", 0)),
            assists=int(scores.get("assists", 0)),
            cs=int(scores.get("creepScore", 0)),
            ward_score=float(scores.get("wardScore", 0.0)),
            is_dead=bool(p.get("isDead", False)),
            respawn_timer=float(p.get("respawnTimer", 0.0)),
            major_items=major_items,
            item_gold=item_gold,
            spells=spells,
        )
        parsed_players.append(summary)
        for pid in p_ids:
            name_to_team[pid] = summary.team
            if "#" in pid:
                name_to_team[pid.split("#", 1)[0]] = summary.team

        if active_player_summary is None and (active_ids & p_ids):
            active_player_summary = summary

    if active_player_summary is None and parsed_players:
        active_player_summary = parsed_players[0]

    active_team = active_player_summary.team if active_player_summary else "ORDER"
    allies = [p for p in parsed_players if p.team == active_team]
    enemies = [p for p in parsed_players if p.team != active_team]

    events = list(raw.get("events", {}).get("Events", []))
    game_ended = any(ev.get("EventName") == "GameEnd" for ev in events)

    objectives = _compute_objectives(
        events=events,
        game_time=game_time,
        active_team=active_team,
        name_to_team=name_to_team,
        cfg=trigger_cfg,
    )

    champ_stats = active_raw.get("championStats", {})
    cur_hp = float(champ_stats.get("currentHealth", 0.0))
    max_hp = float(champ_stats.get("maxHealth", 1.0)) or 1.0
    hp_pct = max(0, min(100, int(round(cur_hp / max_hp * 100))))

    return GameSnapshot(
        game_time=game_time,
        game_mode=game_mode,
        map_name=map_name,
        active_name=active_player_summary.name if active_player_summary else "",
        active_champion=active_player_summary.champion if active_player_summary else "Unknown",
        active_team=active_team,
        active_position=active_player_summary.position if active_player_summary else "",
        active_level=int(active_raw.get("level", active_player_summary.level if active_player_summary else 1)),
        active_gold=int(active_raw.get("currentGold", 0)),
        active_hp_pct=hp_pct,
        active_is_dead=active_player_summary.is_dead if active_player_summary else False,
        active_respawn=active_player_summary.respawn_timer if active_player_summary else 0.0,
        active_major_items=list(active_player_summary.major_items) if active_player_summary else [],
        allies=allies,
        enemies=enemies,
        objectives=objectives,
        events=events,
        game_ended=game_ended,
    )


def _compute_objectives(
    *,
    events: list[dict[str, Any]],
    game_time: float,
    active_team: str,
    name_to_team: dict[str, str],
    cfg: TriggerConfig,
) -> ObjectiveStatus:
    ally_dragons = 0
    enemy_dragons = 0
    ally_turrets = 0
    enemy_turrets = 0
    ally_barons = 0
    enemy_barons = 0

    last_dragon_kill: float | None = None
    last_baron_kill: float | None = None
    herald_killed = False
    grubs_killed_count = 0

    for ev in events:
        name = ev.get("EventName", "")
        ev_time = float(ev.get("EventTime", 0.0))
        killer = str(ev.get("KillerName", ""))
        killer_team = name_to_team.get(killer) or name_to_team.get(killer.split("#", 1)[0])

        if name == "DragonKill":
            last_dragon_kill = ev_time
            if killer_team == active_team:
                ally_dragons += 1
            elif killer_team is not None:
                enemy_dragons += 1
        elif name == "BaronKill":
            last_baron_kill = ev_time
            if killer_team == active_team:
                ally_barons += 1
            elif killer_team is not None:
                enemy_barons += 1
        elif name == "HeraldKill":
            herald_killed = True
        elif name == "HordeKill":
            grubs_killed_count += 1
        elif name == "TurretKilled":
            turret_name = str(ev.get("TurretKilled", ""))
            # Turret_T1_* belongs to ORDER (blue); Turret_T2_* belongs to CHAOS (red)
            if "T1" in turret_name:
                if active_team == "CHAOS":
                    ally_turrets += 1
                else:
                    enemy_turrets += 1
            elif "T2" in turret_name:
                if active_team == "ORDER":
                    ally_turrets += 1
                else:
                    enemy_turrets += 1

    dragon_is_elder = ally_dragons >= 4 or enemy_dragons >= 4
    if last_dragon_kill is None:
        next_dragon_in = int(cfg.first_dragon_sec - game_time)
    else:
        respawn = cfg.elder_respawn_sec if dragon_is_elder else cfg.dragon_respawn_sec
        next_dragon_in = int((last_dragon_kill + respawn) - game_time)

    if last_baron_kill is None:
        next_baron_in = int(cfg.first_baron_sec - game_time) if game_time >= cfg.first_herald_sec else None
    else:
        next_baron_in = int((last_baron_kill + cfg.baron_respawn_sec) - game_time)

    # Grubs exist before Herald spawns
    next_grubs_in: int | None = None
    if game_time < cfg.first_herald_sec and grubs_killed_count < 3:
        next_grubs_in = int(cfg.first_grubs_sec - game_time)

    # Herald exists between first_herald_sec and first_baron_sec if not yet killed
    next_herald_in: int | None = None
    if not herald_killed and cfg.first_grubs_sec <= game_time < cfg.first_baron_sec:
        next_herald_in = int(cfg.first_herald_sec - game_time)

    return ObjectiveStatus(
        next_dragon_in=next_dragon_in,
        dragon_is_elder=dragon_is_elder,
        next_baron_in=next_baron_in,
        next_grubs_in=next_grubs_in,
        next_herald_in=next_herald_in,
        ally_dragons=ally_dragons,
        enemy_dragons=enemy_dragons,
        ally_turrets_taken=ally_turrets,
        enemy_turrets_taken=enemy_turrets,
        ally_barons=ally_barons,
        enemy_barons=enemy_barons,
    )


class LiveClientCollector:
    """Polls Riot's official local Live Client Data API (read-only HTTPS on 127.0.0.1:2999)."""

    def __init__(self, live_cfg: LiveApiConfig, trigger_cfg: TriggerConfig) -> None:
        self._live_cfg = live_cfg
        self._trigger_cfg = trigger_cfg
        # Riot uses a self-signed certificate on localhost:2999; bypass system proxy for localhost
        self._client = httpx.Client(
            verify=False,
            timeout=live_cfg.request_timeout_sec,
            trust_env=False,
        )

    def fetch(self) -> GameSnapshot | None:
        try:
            resp = self._client.get(self._live_cfg.url)
            if resp.status_code != 200:
                return None
            return parse_all_game_data(resp.json(), self._trigger_cfg)
        except (httpx.HTTPError, ValueError):
            return None

    def close(self) -> None:
        self._client.close()
