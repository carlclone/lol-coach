from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
from pathlib import Path
import re
import threading
import time
from typing import Any
import httpx

from lol_coach.config import LiveApiConfig, TriggerConfig

logger = logging.getLogger(__name__)

_DDRAGON_VERSIONS_URL = "https://ddragon.leagueoflegends.com/api/versions.json"
_DDRAGON_ITEMS_URL_TMPL = "https://ddragon.leagueoflegends.com/cdn/{version}/data/zh_CN/item.json"


class ItemPriceCatalog:
    """Resolves real total item gold and completed-item status via Data Dragon item.json."""

    def __init__(self, cache_dir: Path | None = None, proxy: str = "") -> None:
        self._cache_dir = cache_dir
        self._proxy = proxy.strip()
        self._lock = threading.Lock()
        self._loaded = False
        self._failed_at = 0.0
        # item_id -> (total_gold, is_major_completed)
        self._items: dict[int, tuple[int, bool]] = {}

    def _cache_path(self) -> Path | None:
        if self._cache_dir is None:
            return None
        return self._cache_dir / "ddragon_items_zh_cn.json"

    def _index_payload(self, items_data: dict[str, Any]) -> None:
        parsed: dict[int, tuple[int, bool]] = {}
        for raw_id, info in items_data.items():
            if not isinstance(info, dict):
                continue
            try:
                item_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            gold_info = info.get("gold")
            if not isinstance(gold_info, dict):
                continue
            total_gold = int(gold_info.get("total", 0) or 0)
            tags = {str(t) for t in (info.get("tags") or [])}
            is_consumable_or_trinket = bool(tags & {"Consumable", "Trinket", "Vision"})
            is_major = total_gold >= 2200 and not is_consumable_or_trinket
            parsed[item_id] = (total_gold, is_major)
        if parsed:
            self._items = parsed
            self._loaded = True

    def warm(self) -> None:
        with self._lock:
            if self._loaded:
                return
            if self._failed_at and (time.monotonic() - self._failed_at) < 120.0:
                return

        cache_path = self._cache_path()
        if cache_path is not None and cache_path.exists():
            try:
                raw = json.loads(cache_path.read_text(encoding="utf-8"))
                data = raw.get("data") if isinstance(raw, dict) else None
                if isinstance(data, dict) and data:
                    with self._lock:
                        self._index_payload(data)
                    return
            except Exception as exc:
                logger.debug("Failed reading ddragon item cache: %s", exc)

        try:
            client_kwargs: dict[str, Any] = {"timeout": 6.0, "follow_redirects": True}
            if self._proxy:
                client_kwargs["proxy"] = self._proxy
            with httpx.Client(**client_kwargs) as client:
                ver_resp = client.get(_DDRAGON_VERSIONS_URL)
                ver_resp.raise_for_status()
                versions = ver_resp.json()
                if not isinstance(versions, list) or not versions:
                    raise ValueError("Empty DDragon versions")
                latest = str(versions[0])
                items_resp = client.get(_DDRAGON_ITEMS_URL_TMPL.format(version=latest))
                items_resp.raise_for_status()
                items_json = items_resp.json()
                data = items_json.get("data") if isinstance(items_json, dict) else None
                if not isinstance(data, dict) or not data:
                    raise ValueError("Empty DDragon item data")
                with self._lock:
                    self._index_payload(data)
                if cache_path is not None:
                    cache_path.parent.mkdir(parents=True, exist_ok=True)
                    cache_path.write_text(
                        json.dumps({"version": latest, "data": data}, ensure_ascii=False),
                        encoding="utf-8",
                    )
                logger.info("Loaded DDragon item catalog v%s (%d items).", latest, len(self._items))
        except Exception as exc:
            with self._lock:
                self._failed_at = time.monotonic()
            logger.debug("DDragon item catalog fetch skipped: %s", exc)

    def lookup(self, item_id: int | None) -> tuple[int, bool] | None:
        if item_id is None:
            return None
        return self._items.get(item_id)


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
    active_resource_pct: int | None = None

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

        actor_map: dict[str, str] = {}
        for side_prefix, group in (("己方", self.allies), ("敌方", self.enemies)):
            for p in group:
                label = f"{side_prefix}{p.champion}"
                if p.name:
                    actor_map[p.name] = label
                    if "#" in p.name:
                        actor_map[p.name.split("#", 1)[0]] = label
                if p.champion and p.champion not in actor_map:
                    actor_map[p.champion] = label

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
                recent_events.append(
                    _format_event(ev, actor_map=actor_map, active_team=self.active_team)
                )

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

        me_block: dict[str, Any] = {
            "champion": self.active_champion,
            "pos": self.active_position or "?",
            "lv": self.active_level,
            "gold": self.active_gold,
            "hp_pct": self.active_hp_pct,
            "dead": self.active_is_dead,
            "respawn_s": int(self.active_respawn),
        }
        if self.active_resource_pct is not None:
            me_block["mp_pct"] = self.active_resource_pct
        if self.active_major_items:
            me_block["items"] = list(self.active_major_items)

        return {
            "time": format_game_time(self.game_time),
            "side": "蓝方(左下)" if self.active_team == "ORDER" else "红方(右上)",
            "me": me_block,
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


def _resolve_actor(raw_name: Any, actor_map: dict[str, str] | None) -> str:
    name = str(raw_name or "?").strip() or "?"
    if not actor_map:
        return name
    if name in actor_map:
        return actor_map[name]
    if "#" in name:
        base = name.split("#", 1)[0]
        if base in actor_map:
            return actor_map[base]
    return name


def _format_structure(raw_id: Any, active_team: str, *, is_inhib: bool = False) -> str:
    text = str(raw_id or "?").strip()
    if not text:
        return "?"
    upper = text.upper()

    side_team = ""
    if re.search(r"(?:^|_)T1(?:00)?(?:_|$)|ORDER", upper):
        side_team = "ORDER"
    elif re.search(r"(?:^|_)T2(?:00)?(?:_|$)|CHAOS", upper):
        side_team = "CHAOS"
    if not side_team:
        return text

    side_label = "己方" if side_team == active_team else "敌方"

    lane_label = ""
    if re.search(r"(?:^|_)L0(?:_|$)|(?:^|_)R(?:_|$)", upper):
        lane_label = "下路"
    elif re.search(r"(?:^|_)L1(?:_|$)|(?:^|_)C(?:_|$)", upper):
        lane_label = "中路"
    elif re.search(r"(?:^|_)L2(?:_|$)|(?:^|_)L(?:_|$)", upper):
        lane_label = "上路"

    if is_inhib:
        return f"{side_label}{lane_label}水晶"

    if re.search(r"(?:^|_)P[45](?:_|$)", upper):
        return f"{side_label}门牙塔"
    if re.search(r"(?:^|_)P1(?:_|$)|(?:^|_)01(?:_|$)", upper):
        tier_label = "高地塔"
    elif re.search(r"(?:^|_)P2(?:_|$)|(?:^|_)02(?:_|$)", upper):
        tier_label = "二塔"
    elif re.search(r"(?:^|_)P3(?:_|$)|(?:^|_)03(?:_|$)", upper):
        tier_label = "一塔"
    else:
        tier_label = "防御塔"
    return f"{side_label}{lane_label}{tier_label}"


def _format_event(
    ev: dict[str, Any],
    *,
    actor_map: dict[str, str] | None = None,
    active_team: str = "ORDER",
) -> str:
    t = format_game_time(float(ev.get("EventTime", 0.0)))
    name = ev.get("EventName", "")
    killer = _resolve_actor(ev.get("KillerName", "?"), actor_map)
    if name == "ChampionKill":
        victim = _resolve_actor(ev.get("VictimName", "?"), actor_map)
        return f"{t} 击杀: {killer} 击杀 {victim}"
    if name == "TurretKilled":
        turret = _format_structure(ev.get("TurretKilled", "?"), active_team, is_inhib=False)
        return f"{t} 推塔: {turret} (by {killer})"
    if name == "InhibKilled":
        inhib = _format_structure(ev.get("InhibKilled", "?"), active_team, is_inhib=True)
        return f"{t} 破水晶: {inhib}"
    if name == "DragonKill":
        return f"{t} 小龙({ev.get('DragonType', '')}): {killer} 击杀"
    if name == "BaronKill":
        return f"{t} 大龙: {killer} 击杀"
    if name == "HeraldKill":
        return f"{t} 先锋: {killer} 击杀"
    if name == "HordeKill":
        return f"{t} 巢虫: {killer} 击杀"
    if name == "AtakhanKill":
        return f"{t} 厄塔汗: {killer} 击杀"
    return f"{t} {name}"


def parse_all_game_data(
    raw: dict[str, Any],
    trigger_cfg: TriggerConfig,
    item_catalog: ItemPriceCatalog | None = None,
) -> GameSnapshot:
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
            raw_item_id = item.get("itemID")
            item_id: int | None = None
            if raw_item_id is not None:
                try:
                    item_id = int(raw_item_id)
                except (TypeError, ValueError):
                    item_id = None

            count = max(1, int(item.get("count", 1) or 1))
            catalog_hit = item_catalog.lookup(item_id) if item_catalog is not None else None
            if catalog_hit is not None:
                total_gold, is_major = catalog_hit
                item_gold += total_gold * count
                if is_major:
                    major_items.append(str(item.get("displayName", "")))
            else:
                # Fallback when offline or mock items omit itemID
                price = int(item.get("price", 0) or 0)
                item_gold += price * count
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
        if summary.champion and summary.champion not in name_to_team:
            name_to_team[summary.champion] = summary.team

        if active_player_summary is None and (active_ids & p_ids):
            active_player_summary = summary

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

    resource_type = str(champ_stats.get("resourceType", "")).upper()
    max_res = float(champ_stats.get("resourceMax", 0.0) or 0.0)
    cur_res = float(champ_stats.get("resourceValue", 0.0) or 0.0)
    resource_pct: int | None = None
    if max_res > 0 and resource_type not in {"NONE", "SHIELD", "BLOODWELL"}:
        resource_pct = max(0, min(100, int(round(cur_res / max_res * 100))))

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
        active_resource_pct=resource_pct,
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
            turret_name = str(ev.get("TurretKilled", "")).upper()
            # Support Riot turret naming variants:
            # - ORDER (blue): Turret_T1_*, Turret_T100_*, Turret_Order_*
            # - CHAOS (red):  Turret_T2_*, Turret_T200_*, Turret_Chaos_*
            if re.search(r"(?:^|_)T1(?:00)?(?:_|$)|ORDER", turret_name):
                if active_team == "CHAOS":
                    ally_turrets += 1
                else:
                    enemy_turrets += 1
            elif re.search(r"(?:^|_)T2(?:00)?(?:_|$)|CHAOS", turret_name):
                if active_team == "ORDER":
                    ally_turrets += 1
                else:
                    enemy_turrets += 1
            elif killer_team is not None:
                if killer_team == active_team:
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

    def __init__(
        self,
        live_cfg: LiveApiConfig,
        trigger_cfg: TriggerConfig,
        *,
        cache_dir: Path | None = None,
        proxy: str = "",
    ) -> None:
        self._live_cfg = live_cfg
        self._trigger_cfg = trigger_cfg
        self._item_catalog = ItemPriceCatalog(cache_dir=cache_dir, proxy=proxy)
        threading.Thread(
            target=self._item_catalog.warm,
            daemon=True,
            name="ddragon-items-warm",
        ).start()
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
            return parse_all_game_data(
                resp.json(),
                self._trigger_cfg,
                item_catalog=self._item_catalog,
            )
        except (httpx.HTTPError, ValueError):
            return None

    def close(self) -> None:
        self._client.close()
