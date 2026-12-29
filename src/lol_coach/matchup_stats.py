from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import logging
from pathlib import Path
import threading
import time
from typing import Any

import httpx

from lol_coach.lcu_client import ChampSelectSnapshot, DraftSlot, _canonical_pos, _normalize_pos

logger = logging.getLogger(__name__)

_OPGG_BASE_URL = "https://lol-api-champion.op.gg/api/global/champions/ranked"
_DDRAGON_VERSIONS_URL = "https://ddragon.leagueoflegends.com/api/versions.json"
_DDRAGON_CHAMPS_URL_TMPL = "https://ddragon.leagueoflegends.com/cdn/{version}/data/zh_CN/champion.json"

_STATS_CACHE_TTL_SEC = 1800.0  # 30 minutes
_DDRAGON_DISK_CACHE_TTL_SEC = 7 * 86400.0  # 7 days

_CANONICAL_TO_OPGG_POS = {
    "top": "top",
    "jungle": "jungle",
    "middle": "mid",
    "bottom": "adc",
    "utility": "support",
}

_OPGG_POS_UPPER = {
    "top": "TOP",
    "jungle": "JUNGLE",
    "mid": "MID",
    "adc": "ADC",
    "support": "SUPPORT",
}


def _format_games(play: int) -> str:
    if play >= 10000:
        return f"{play / 10000:.1f}万场"
    if play >= 1000:
        return f"{play / 1000:.1f}千场"
    return f"{play}场"


def _fmt_pct(ratio: float) -> str:
    return f"{ratio * 100:.1f}%"


class MatchupStatsProvider:
    """Fetches and caches live lane matchup winrates & Mid-Jungle 2v2 synergies from OP.GG."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        tier: str = "emerald_plus",
        timeout_sec: float = 3.5,
        proxy: str = "",
        cache_dir: Path | None = None,
    ) -> None:
        self._enabled = enabled
        self._tier = (tier or "emerald_plus").strip() or "emerald_plus"
        self._timeout_sec = max(1.0, float(timeout_sec))
        self._proxy = (proxy or "").strip() or None
        self._cache_dir = cache_dir

        self._lock = threading.Lock()
        self._id_to_name: dict[int, str] = {}
        self._name_to_id: dict[str, int] = {}
        self._ddragon_loaded = False
        self._ddragon_failed_at = 0.0

        # key -> (timestamp, list[dict])
        self._counters_cache: dict[tuple[int, str, str], tuple[float, list[dict[str, Any]]]] = {}
        self._synergies_cache: dict[tuple[int, str, str], tuple[float, list[dict[str, Any]]]] = {}

        self._client: httpx.Client | None = None

    @property
    def enabled(self) -> bool:
        return self._enabled

    def close(self) -> None:
        with self._lock:
            client = self._client
            self._client = None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    def _get_client(self) -> httpx.Client:
        with self._lock:
            if self._client is None:
                self._client = httpx.Client(
                    proxy=self._proxy,
                    timeout=self._timeout_sec,
                    headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) lol-coach/1.0"},
                    follow_redirects=True,
                )
            return self._client

    def register_champ_map(self, champ_map: dict[int, str]) -> None:
        """Register LCU champion id -> Chinese name mapping."""
        if not champ_map:
            return
        with self._lock:
            for cid, name in champ_map.items():
                clean = str(name).strip()
                if cid > 0 and clean:
                    self._id_to_name[int(cid)] = clean
                    self._name_to_id[clean] = int(cid)
                    self._name_to_id[clean.lower()] = int(cid)

    def warm(self) -> None:
        """Pre-load Data Dragon champion index in the background."""
        if not self._enabled:
            return
        try:
            self._ensure_champ_index()
        except Exception as exc:
            logger.debug("MatchupStatsProvider warm skipped: %s", exc)

    def _disk_cache_path(self) -> Path | None:
        if self._cache_dir is None:
            return None
        return self._cache_dir / "ddragon_champs_zh_cn.json"

    def _index_ddragon_data(self, champs_data: dict[str, Any]) -> None:
        with self._lock:
            for eng_id, info in champs_data.items():
                if not isinstance(info, dict):
                    continue
                try:
                    cid = int(info.get("key", 0))
                except (TypeError, ValueError):
                    continue
                if cid <= 0:
                    continue
                title = str(info.get("title", "")).strip()  # e.g. "阿狸"
                name = str(info.get("name", "")).strip()  # e.g. "九尾妖狐"
                eng = str(info.get("id", eng_id)).strip()  # e.g. "Ahri"
                display = title or name or eng
                if cid not in self._id_to_name and display:
                    self._id_to_name[cid] = display
                for alias in (title, name, eng, eng.lower()):
                    if alias:
                        self._name_to_id.setdefault(alias, cid)
            self._ddragon_loaded = True

    def _ensure_champ_index(self) -> None:
        with self._lock:
            if self._ddragon_loaded:
                return
            if self._ddragon_failed_at and (time.monotonic() - self._ddragon_failed_at) < 120.0:
                return

        cache_path = self._disk_cache_path()
        if cache_path is not None and cache_path.exists():
            try:
                age = time.time() - cache_path.stat().st_mtime
                if age < _DDRAGON_DISK_CACHE_TTL_SEC:
                    payload = json.loads(cache_path.read_text(encoding="utf-8"))
                    if isinstance(payload, dict) and payload:
                        self._index_ddragon_data(payload)
                        return
            except Exception as exc:
                logger.debug("Failed reading ddragon disk cache: %s", exc)

        try:
            client = self._get_client()
            ver_resp = client.get(_DDRAGON_VERSIONS_URL)
            ver_resp.raise_for_status()
            versions = ver_resp.json()
            if not isinstance(versions, list) or not versions:
                raise ValueError("Empty Data Dragon versions list")
            latest = str(versions[0])
            champs_resp = client.get(_DDRAGON_CHAMPS_URL_TMPL.format(version=latest))
            champs_resp.raise_for_status()
            body = champs_resp.json()
            champs_data = body.get("data") if isinstance(body, dict) else None
            if not isinstance(champs_data, dict) or not champs_data:
                raise ValueError("Invalid Data Dragon champion payload")
            self._index_ddragon_data(champs_data)
            if cache_path is not None:
                try:
                    cache_path.parent.mkdir(parents=True, exist_ok=True)
                    cache_path.write_text(json.dumps(champs_data, ensure_ascii=False), encoding="utf-8")
                except OSError:
                    pass
        except Exception as exc:
            logger.debug("Failed loading Data Dragon champion index: %s", exc)
            with self._lock:
                self._ddragon_failed_at = time.monotonic()

    def _resolve_champ_id(self, name: str) -> int | None:
        clean = name.strip()
        if not clean:
            return None
        with self._lock:
            cid = self._name_to_id.get(clean) or self._name_to_id.get(clean.lower())
        return cid

    def _resolve_champ_name(self, cid: int) -> str:
        with self._lock:
            return self._id_to_name.get(cid, f"Hero#{cid}")

    def _fetch_counters(self, champ_id: int, opgg_pos: str) -> list[dict[str, Any]]:
        key = (champ_id, opgg_pos, self._tier)
        now = time.monotonic()
        with self._lock:
            cached = self._counters_cache.get(key)
            if cached is not None and (now - cached[0]) < _STATS_CACHE_TTL_SEC:
                return cached[1]

        url = f"{_OPGG_BASE_URL}/{champ_id}/{opgg_pos}/counters"
        try:
            resp = self._get_client().get(url, params={"tier": self._tier})
            resp.raise_for_status()
            body = resp.json()
            data = body.get("data") if isinstance(body, dict) else None
            items = [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []
            with self._lock:
                self._counters_cache[key] = (now, items)
            return items
        except Exception as exc:
            logger.debug("OP.GG counters fetch failed (%s/%s): %s", champ_id, opgg_pos, exc)
            return []

    def _fetch_synergies(self, champ_id: int, opgg_pos: str) -> list[dict[str, Any]]:
        key = (champ_id, opgg_pos, self._tier)
        now = time.monotonic()
        with self._lock:
            cached = self._synergies_cache.get(key)
            if cached is not None and (now - cached[0]) < _STATS_CACHE_TTL_SEC:
                return cached[1]

        url = f"{_OPGG_BASE_URL}/{champ_id}/{opgg_pos}/synergies"
        try:
            resp = self._get_client().get(url, params={"tier": self._tier})
            resp.raise_for_status()
            body = resp.json()
            data = body.get("data") if isinstance(body, dict) else None
            items = [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []
            with self._lock:
                self._synergies_cache[key] = (now, items)
            return items
        except Exception as exc:
            logger.debug("OP.GG synergies fetch failed (%s/%s): %s", champ_id, opgg_pos, exc)
            return []

    @staticmethod
    def _find_slot_by_pos(slots: list[DraftSlot], canonical_pos: str) -> DraftSlot | None:
        for s in slots:
            if _canonical_pos(s.position) == canonical_pos:
                return s
        return None

    @staticmethod
    def _slot_champ(slot: DraftSlot | None, *, include_intent: bool = True) -> str:
        if slot is None:
            return ""
        if slot.champion:
            return slot.champion
        return slot.intent if include_intent else ""

    def build_draft_context(self, draft: ChampSelectSnapshot) -> dict[str, Any]:
        """Build a compact OP.GG lane matchup & Mid-Jungle 2v2 stats context for BP prompt injection."""
        if not self._enabled:
            return {}

        self._ensure_champ_index()

        my_canon = _canonical_pos(draft.my_position)
        my_opgg_pos = _CANONICAL_TO_OPGG_POS.get(my_canon, "")

        unavailable_ids: set[int] = set()
        for name in draft.ally_bans + draft.enemy_bans:
            cid = self._resolve_champ_id(name)
            if cid:
                unavailable_ids.add(cid)
        for s in draft.ally_slots + draft.enemy_slots:
            if s.champion:
                cid = self._resolve_champ_id(s.champion)
                if cid:
                    unavailable_ids.add(cid)

        # Identify enemy lane opponent & Mid/Jungle slots on both teams
        enemy_lane_slot = self._find_slot_by_pos(draft.enemy_slots, my_canon) if my_canon else None
        enemy_lane_champ = self._slot_champ(enemy_lane_slot, include_intent=False)
        enemy_lane_id = self._resolve_champ_id(enemy_lane_champ) if enemy_lane_champ else None

        ally_mid_slot = self._find_slot_by_pos(draft.ally_slots, "middle")
        ally_jg_slot = self._find_slot_by_pos(draft.ally_slots, "jungle")
        enemy_mid_slot = self._find_slot_by_pos(draft.enemy_slots, "middle")
        enemy_jg_slot = self._find_slot_by_pos(draft.enemy_slots, "jungle")

        ally_mid_champ = self._slot_champ(ally_mid_slot, include_intent=True)
        ally_jg_champ = self._slot_champ(ally_jg_slot, include_intent=True)
        enemy_mid_champ = self._slot_champ(enemy_mid_slot, include_intent=False)
        enemy_jg_champ = self._slot_champ(enemy_jg_slot, include_intent=False)

        ally_mid_id = self._resolve_champ_id(ally_mid_champ) if ally_mid_champ else None
        ally_jg_id = self._resolve_champ_id(ally_jg_champ) if ally_jg_champ else None
        enemy_mid_id = self._resolve_champ_id(enemy_mid_champ) if enemy_mid_champ else None
        enemy_jg_id = self._resolve_champ_id(enemy_jg_champ) if enemy_jg_champ else None

        # Decide which OP.GG calls to dispatch in parallel
        tasks: dict[str, tuple[str, int, str]] = {}
        if enemy_lane_id and my_opgg_pos:
            tasks["enemy_lane_counters"] = ("counters", enemy_lane_id, my_opgg_pos)
        if enemy_mid_id and ally_mid_id and my_canon != "middle":
            tasks["enemy_mid_counters"] = ("counters", enemy_mid_id, "mid")
        if enemy_jg_id and ally_jg_id and my_canon != "jungle":
            tasks["enemy_jg_counters"] = ("counters", enemy_jg_id, "jungle")

        # Mid-Jungle 2v2 synergy queries
        if ally_jg_id and (my_canon == "middle" or ally_mid_id):
            tasks["ally_jg_synergies"] = ("synergies", ally_jg_id, "jungle")
        if ally_mid_id and (my_canon == "jungle" or (ally_jg_id and "ally_jg_synergies" not in tasks)):
            tasks["ally_mid_synergies"] = ("synergies", ally_mid_id, "mid")
        if enemy_mid_id and enemy_jg_id:
            tasks["enemy_mid_synergies"] = ("synergies", enemy_mid_id, "mid")

        if not tasks:
            return {}

        fetched: dict[str, list[dict[str, Any]]] = {}
        with ThreadPoolExecutor(max_workers=min(4, len(tasks)), thread_name_prefix="opgg-stats") as pool:
            futs = {
                key: pool.submit(
                    self._fetch_counters if kind == "counters" else self._fetch_synergies,
                    cid,
                    pos,
                )
                for key, (kind, cid, pos) in tasks.items()
            }
            for key, fut in futs.items():
                try:
                    fetched[key] = fut.result(timeout=self._timeout_sec + 0.5)
                except Exception as exc:
                    logger.debug("OP.GG task %s failed: %s", key, exc)
                    fetched[key] = []

        context: dict[str, Any] = {}

        # 1. Lane matchup winrate vs enemy lane opponent
        enemy_lane_counters = fetched.get("enemy_lane_counters") or []
        if enemy_lane_id and enemy_lane_counters:
            lane_block = self._build_lane_matchup_block(
                draft=draft,
                enemy_champ=enemy_lane_champ,
                counters=enemy_lane_counters,
                unavailable_ids=unavailable_ids,
            )
            if lane_block:
                context["lane_matchup"] = lane_block

        # 2. Mid-Jungle 2v2 synergy & direct Mid/Jungle matchups
        mj_block = self._build_mid_jungle_block(
            draft=draft,
            my_canon=my_canon,
            ally_mid=(ally_mid_champ, ally_mid_id),
            ally_jg=(ally_jg_champ, ally_jg_id),
            enemy_mid=(enemy_mid_champ, enemy_mid_id),
            enemy_jg=(enemy_jg_champ, enemy_jg_id),
            fetched=fetched,
            unavailable_ids=unavailable_ids,
        )
        if mj_block:
            context["mid_jungle_2v2"] = mj_block

        if not context:
            return {}

        context["source"] = f"OP.GG({self._tier})"
        return context

    def _build_lane_matchup_block(
        self,
        *,
        draft: ChampSelectSnapshot,
        enemy_champ: str,
        counters: list[dict[str, Any]],
        unavailable_ids: set[int],
    ) -> dict[str, Any]:
        # Each counter item gives enemy_champ's win/play against champion_id.
        # Therefore our winrate as champion_id vs enemy_champ is (play - win) / play.
        our_wr_by_id: dict[int, tuple[float, int]] = {}
        for item in counters:
            try:
                cid = int(item.get("champion_id", 0))
                play = int(item.get("play", 0))
                enemy_win = int(item.get("win", 0))
            except (TypeError, ValueError):
                continue
            if cid <= 0 or play < 30:
                continue
            our_wr = (play - enemy_win) / play
            our_wr_by_id[cid] = (our_wr, play)

        if not our_wr_by_id:
            return {}

        pool_names = list(dict.fromkeys(draft.preferred_pool + draft.mastery_pool))
        pool_entries: list[tuple[float, int, str]] = []
        seen_ids: set[int] = set()
        for name in pool_names:
            cid = self._resolve_champ_id(name)
            if not cid or cid in seen_ids or cid in unavailable_ids:
                continue
            if cid in our_wr_by_id:
                wr, play = our_wr_by_id[cid]
                pool_entries.append((wr, play, name))
                seen_ids.add(cid)
        pool_entries.sort(key=lambda x: (x[0], x[1]), reverse=True)

        # Top statistical counters (prefer >=200 games, fallback >=50)
        candidates = [
            (wr, play, cid)
            for cid, (wr, play) in our_wr_by_id.items()
            if cid not in unavailable_ids and play >= 200
        ]
        if len(candidates) < 5:
            candidates = [
                (wr, play, cid)
                for cid, (wr, play) in our_wr_by_id.items()
                if cid not in unavailable_ids and play >= 50
            ]
        candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)

        block: dict[str, Any] = {
            "my_position": _normalize_pos(draft.my_position),
            "enemy_lane_champ": enemy_champ,
        }
        if pool_entries:
            block["pool_vs_enemy"] = [
                f"{name} {_fmt_pct(wr)}({_format_games(play)})"
                for wr, play, name in pool_entries[:8]
            ]
        if candidates:
            block["top_counters"] = [
                f"{self._resolve_champ_name(cid)} {_fmt_pct(wr)}({_format_games(play)})"
                for wr, play, cid in candidates[:5]
            ]
        return block

    def _build_mid_jungle_block(
        self,
        *,
        draft: ChampSelectSnapshot,
        my_canon: str,
        ally_mid: tuple[str, int | None],
        ally_jg: tuple[str, int | None],
        enemy_mid: tuple[str, int | None],
        enemy_jg: tuple[str, int | None],
        fetched: dict[str, list[dict[str, Any]]],
        unavailable_ids: set[int],
    ) -> dict[str, Any]:
        block: dict[str, Any] = {}
        ally_mid_name, ally_mid_id = ally_mid
        ally_jg_name, ally_jg_id = ally_jg
        enemy_mid_name, enemy_mid_id = enemy_mid
        enemy_jg_name, enemy_jg_id = enemy_jg

        def _extract_synergy_map(items: list[dict[str, Any]], target_pos_upper: str) -> dict[int, tuple[float, int]]:
            res: dict[int, tuple[float, int]] = {}
            for item in items:
                if str(item.get("synergy_position", "")).upper() != target_pos_upper:
                    continue
                try:
                    sid = int(item.get("synergy_champion_id", 0))
                    play = int(item.get("play", 0))
                    wr = float(item.get("win_rate", 0.0))
                    if wr <= 0.0 and play > 0:
                        wr = int(item.get("win", 0)) / play
                except (TypeError, ValueError):
                    continue
                if sid > 0 and play >= 50:
                    res[sid] = (wr, play)
            return res

        # Recommend synergistic Mid partners for Ally Jungle (when player is Mid)
        if my_canon == "middle" and ally_jg_id:
            mid_syns = _extract_synergy_map(fetched.get("ally_jg_synergies") or [], "MID")
            if mid_syns:
                ranked = sorted(
                    ((wr, play, cid) for cid, (wr, play) in mid_syns.items() if cid not in unavailable_ids),
                    key=lambda x: (x[0], x[1]),
                    reverse=True,
                )
                if ranked:
                    block["best_mid_with_ally_jg"] = {
                        "ally_jungle": ally_jg_name,
                        "top_synergies": [
                            f"{self._resolve_champ_name(cid)} {_fmt_pct(wr)}({_format_games(play)})"
                            for wr, play, cid in ranked[:5]
                        ],
                    }

        # Recommend synergistic Jungle partners for Ally Mid (when player is Jungle)
        if my_canon == "jungle" and ally_mid_id:
            jg_syns = _extract_synergy_map(fetched.get("ally_mid_synergies") or [], "JUNGLE")
            if jg_syns:
                ranked = sorted(
                    ((wr, play, cid) for cid, (wr, play) in jg_syns.items() if cid not in unavailable_ids),
                    key=lambda x: (x[0], x[1]),
                    reverse=True,
                )
                if ranked:
                    block["best_jg_with_ally_mid"] = {
                        "ally_mid": ally_mid_name,
                        "top_synergies": [
                            f"{self._resolve_champ_name(cid)} {_fmt_pct(wr)}({_format_games(play)})"
                            for wr, play, cid in ranked[:5]
                        ],
                    }

        # Direct ally Mid+Jungle duo synergy if both known
        if ally_mid_id and ally_jg_id:
            ally_jg_syns = _extract_synergy_map(fetched.get("ally_jg_synergies") or [], "MID")
            ally_mid_syns = _extract_synergy_map(fetched.get("ally_mid_synergies") or [], "JUNGLE")
            pair = ally_jg_syns.get(ally_mid_id) or ally_mid_syns.get(ally_jg_id)
            if pair:
                wr, play = pair
                block["ally_pair_synergy"] = f"{ally_mid_name}+{ally_jg_name} {_fmt_pct(wr)}({_format_games(play)})"

        # Direct enemy Mid+Jungle duo synergy if both known
        if enemy_mid_id and enemy_jg_id:
            enemy_syns = _extract_synergy_map(fetched.get("enemy_mid_synergies") or [], "JUNGLE")
            pair = enemy_syns.get(enemy_jg_id)
            if pair:
                wr, play = pair
                block["enemy_pair_synergy"] = f"{enemy_mid_name}+{enemy_jg_name} {_fmt_pct(wr)}({_format_games(play)})"

        # Direct Mid/Jungle 1v1 matchup winrates when both sides picked (for 2v2 context)
        def _lookup_our_wr(counters: list[dict[str, Any]], our_cid: int) -> tuple[float, int] | None:
            for item in counters:
                try:
                    if int(item.get("champion_id", 0)) == our_cid:
                        play = int(item.get("play", 0))
                        enemy_win = int(item.get("win", 0))
                        if play >= 30:
                            return (play - enemy_win) / play, play
                except (TypeError, ValueError):
                    continue
            return None

        if ally_mid_id and enemy_mid_id and my_canon != "middle":
            m = _lookup_our_wr(fetched.get("enemy_mid_counters") or [], ally_mid_id)
            if m:
                block["mid_matchup"] = f"{ally_mid_name} vs {enemy_mid_name} {_fmt_pct(m[0])}({_format_games(m[1])})"

        if ally_jg_id and enemy_jg_id and my_canon != "jungle":
            m = _lookup_our_wr(fetched.get("enemy_jg_counters") or [], ally_jg_id)
            if m:
                block["jungle_matchup"] = f"{ally_jg_name} vs {enemy_jg_name} {_fmt_pct(m[0])}({_format_games(m[1])})"

        return block
