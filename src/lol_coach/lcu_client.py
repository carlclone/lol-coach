from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import logging
from pathlib import Path
import re
import subprocess
import threading
import time
from typing import Any

import httpx

from lol_coach.config import PreGameConfig

logger = logging.getLogger(__name__)

EMPTY_PUUID = "00000000-0000-0000-0000-000000000000"
_PROFILE_CACHE_TTL_SEC = 600.0

POSITION_LABELS = {
    "top": "上单",
    "jungle": "打野",
    "middle": "中单",
    "mid": "中单",
    "bottom": "ADC",
    "bot": "ADC",
    "adc": "ADC",
    "utility": "辅助",
    "support": "辅助",
    "sup": "辅助",
}

_CANONICAL_POS_MAP = {
    "top": "top",
    "上单": "top",
    "上路": "top",
    "上": "top",
    "jungle": "jungle",
    "jg": "jungle",
    "打野": "jungle",
    "野": "jungle",
    "middle": "middle",
    "mid": "middle",
    "中单": "middle",
    "中路": "middle",
    "中": "middle",
    "bottom": "bottom",
    "bot": "bottom",
    "adc": "bottom",
    "下路": "bottom",
    "下": "bottom",
    "utility": "utility",
    "support": "utility",
    "sup": "utility",
    "辅助": "utility",
    "辅": "utility",
}


def _canonical_pos(raw_pos: str) -> str:
    key = raw_pos.strip().lower()
    if not key:
        return ""
    return _CANONICAL_POS_MAP.get(key, _CANONICAL_POS_MAP.get(raw_pos.strip(), ""))


def _normalize_pos(raw_pos: str) -> str:
    canon = _canonical_pos(raw_pos)
    if canon:
        return POSITION_LABELS.get(canon, canon)
    key = raw_pos.strip().lower()
    return POSITION_LABELS.get(key, raw_pos or "补位")


def _format_mastery_points(points: int) -> str:
    if points >= 10000:
        return f"{points / 10000:.1f}万"
    if points >= 1000:
        return f"{points / 1000:.1f}千"
    return str(max(0, points))


def _is_valid_puuid(puuid: str) -> bool:
    cleaned = puuid.strip()
    return bool(cleaned) and cleaned != EMPTY_PUUID


@dataclass(slots=True)
class PositionStat:
    position: str  # canonical: top | jungle | middle | bottom | utility
    games: int
    wins: int

    @property
    def winrate_pct(self) -> int:
        if self.games <= 0:
            return 0
        return int(round(self.wins / self.games * 100))

    @property
    def label(self) -> str:
        return _normalize_pos(self.position)


@dataclass(slots=True)
class PlayerProfile:
    puuid: str
    top_mastery: list[tuple[str, int, int]] = field(default_factory=list)  # (champ, level, points)
    mastery_by_champ: dict[str, tuple[int, int]] = field(default_factory=dict)  # champ -> (level, points)
    recent_positions: list[PositionStat] = field(default_factory=list)
    recent_games: int = 0
    recent_wins: int = 0
    history_hidden: bool = False

    def primary_positions(self, limit: int = 2) -> list[str]:
        if not self.recent_positions:
            return []
        result: list[str] = []
        for idx, stat in enumerate(self.recent_positions[:limit]):
            if idx == 0 or stat.games >= 2:
                result.append(stat.position)
        return result

    def position_fit(self, assigned_pos: str) -> str:
        canon = _canonical_pos(assigned_pos)
        if not canon or self.recent_games < 3 or not self.recent_positions:
            return ""
        for idx, stat in enumerate(self.recent_positions):
            if stat.position == canon:
                share = stat.games / self.recent_games
                if idx == 0 and share >= 0.30:
                    return "主玩"
                if stat.games >= 3 or share >= 0.20:
                    return "次玩"
                return "少玩/偏补位"
        return "疑似补位"

    def champion_mastery_label(self, champion: str) -> str:
        if not champion:
            return ""
        info = self.mastery_by_champ.get(champion)
        if info is None:
            return "无熟练度记录(疑似练英雄)" if self.mastery_by_champ else ""
        level, points = info
        if points >= 100000 or level >= 10:
            return f"绝活(Lv{level}/{_format_mastery_points(points)})"
        if points >= 30000 or level >= 5:
            return f"熟练(Lv{level}/{_format_mastery_points(points)})"
        return f"低熟练(Lv{level}/{_format_mastery_points(points)})"

    def to_compact_summary(self, assigned_pos: str = "", target_champ: str = "") -> str:
        parts: list[str] = []
        fit = self.position_fit(assigned_pos)
        if fit:
            parts.append(f"位置匹配:{fit}")

        if self.recent_positions:
            pos_str = "/".join(
                f"{p.label}({p.games}场{p.winrate_pct}%)" for p in self.recent_positions[:2]
            )
            overall_wr = int(round(self.recent_wins / self.recent_games * 100)) if self.recent_games > 0 else 0
            if self.recent_games >= 3:
                parts.append(f"近{self.recent_games}场胜率:{overall_wr}% | 近期主玩:{pos_str}")
            else:
                parts.append(f"近期主玩:{pos_str}")
        elif self.history_hidden:
            parts.append("近期战绩隐藏")

        if self.top_mastery:
            top_str = ",".join(
                f"{name}({_format_mastery_points(pts)})" for name, _lv, pts in self.top_mastery[:3]
            )
            parts.append(f"高熟练池:{top_str}")

        if target_champ:
            m_label = self.champion_mastery_label(target_champ)
            if m_label:
                parts.append(f"当前{target_champ}:{m_label}")

        return " | ".join(parts) if parts else "暂无足够历史数据"


@dataclass(slots=True)
class DraftSlot:
    cell_id: int
    position: str
    champion: str
    intent: str
    locked: bool
    puuid: str = ""
    name_visibility: str = ""
    is_autofilled: bool = False
    is_local: bool = False
    profile: PlayerProfile | None = None


@dataclass(slots=True)
class ChampSelectSnapshot:
    timer_phase: str  # PLANNING | BAN_PICK | FINALIZATION | ""
    local_cell_id: int
    my_position: str
    my_champion: str
    my_intent: str
    my_pick_completed: bool
    my_pick_in_progress: bool
    ally_slots: list[DraftSlot] = field(default_factory=list)
    enemy_slots: list[DraftSlot] = field(default_factory=list)
    ally_bans: list[str] = field(default_factory=list)
    enemy_bans: list[str] = field(default_factory=list)
    preferred_pool: list[str] = field(default_factory=list)
    mastery_pool: list[str] = field(default_factory=list)
    my_preferred_positions: list[str] = field(default_factory=list)
    my_is_autofilled: bool = False
    my_profile: PlayerProfile | None = None

    @property
    def is_finalized(self) -> bool:
        if self.timer_phase.upper() == "FINALIZATION":
            return True
        if not self.my_pick_completed or not self.my_champion:
            return False
        ally_locked = sum(1 for s in self.ally_slots if s.locked and s.champion)
        enemy_locked = sum(1 for s in self.enemy_slots if s.locked and s.champion)
        return ally_locked >= len(self.ally_slots) and enemy_locked >= len(self.enemy_slots) and enemy_locked > 0

    def has_swap_analysis_context(self) -> bool:
        """True when we have enough role/profile/autofill info to run immediate PLANNING swap analysis."""
        if not self.my_position:
            return False
        if self.my_is_autofilled or self.my_preferred_positions or self.my_profile is not None:
            return True
        return any(s.is_autofilled or (not s.is_local and s.profile is not None) for s in self.ally_slots)

    def pick_fingerprint(self) -> str:
        allies = ",".join(
            f"{s.position}:{s.champion or s.intent}:{'AF' if s.is_autofilled else ''}:{'P' if s.profile else ''}"
            for s in self.ally_slots
        )
        enemies = ",".join(f"{s.position}:{s.champion}" for s in self.enemy_slots)
        bans = ",".join(sorted(self.ally_bans + self.enemy_bans))
        return f"{self.my_position}|{self.my_pick_in_progress}|{allies}|{enemies}|{bans}"

    def final_fingerprint(self) -> str:
        allies = ",".join(f"{s.position}:{s.champion}" for s in self.ally_slots)
        enemies = ",".join(f"{s.position}:{s.champion}" for s in self.enemy_slots)
        return f"{self.my_champion}|{self.my_position}|{allies}|{enemies}"

    def to_compact_dict(self) -> dict[str, Any]:
        def _fmt_slot(s: DraftSlot) -> str:
            pos = _normalize_pos(s.position)
            af_tag = ",官方补位" if s.is_autofilled else ""
            if s.champion:
                state = "已锁" if s.locked else "预选"
                return f"{pos}:{s.champion}({state}{af_tag})"
            if s.intent:
                return f"{pos}:{s.intent}(预选{af_tag})"
            return f"{pos}:未选{f'({af_tag.lstrip(',')})' if af_tag else ''}"

        ally_profiles: list[str] = []
        for s in self.ally_slots:
            pos = _normalize_pos(s.position)
            target_champ = s.champion or s.intent
            tags: list[str] = []
            if s.is_local:
                tags.append("我")
            elif s.name_visibility.upper() == "HIDDEN" and s.profile is None:
                tags.append("匿名路人")
            else:
                tags.append("可见队友")
            if s.is_autofilled:
                tags.append("官方标记补位")
            tag_str = ",".join(tags)
            if s.profile is not None:
                detail = s.profile.to_compact_summary(assigned_pos=s.position, target_champ=target_champ)
            elif s.name_visibility.upper() == "HIDDEN":
                detail = "单双排匿名(无历史战绩)"
            else:
                detail = "暂无战绩数据"
            ally_profiles.append(f"{pos}({tag_str}): {detail}")

        my_pos_fit = self.my_profile.position_fit(self.my_position) if self.my_profile else ""
        if not my_pos_fit and self.my_preferred_positions and self.my_position:
            my_canon = _canonical_pos(self.my_position)
            if my_canon and my_canon in self.my_preferred_positions:
                my_pos_fit = "主玩" if my_canon == self.my_preferred_positions[0] else "次玩"
            elif my_canon:
                my_pos_fit = "非擅长位置"

        return {
            "phase": self.timer_phase or "BAN_PICK",
            "my_position": _normalize_pos(self.my_position),
            "my_position_fit": my_pos_fit or "未知",
            "my_is_autofilled": self.my_is_autofilled,
            "my_preferred_positions": [_normalize_pos(p) for p in self.my_preferred_positions[:3]],
            "my_champion": self.my_champion or "未锁定",
            "my_intent": self.my_intent or "",
            "my_turn_to_pick": self.my_pick_in_progress,
            "allies": [_fmt_slot(s) for s in self.ally_slots],
            "ally_profiles": ally_profiles,
            "enemies": [_fmt_slot(s) for s in self.enemy_slots],
            "bans": sorted(set(self.ally_bans + self.enemy_bans)),
            "preferred_pool": self.preferred_pool[:12],
            "mastery_pool": self.mastery_pool[:12],
        }


def _infer_match_position(participant: dict[str, Any]) -> str:
    """Infer canonical Summoner's Rift position from an LCU match-history participant."""
    for key in ("teamPosition", "individualPosition"):
        raw = str(participant.get(key, "")).strip()
        canon = _canonical_pos(raw)
        if canon:
            return canon

    timeline = participant.get("timeline")
    if not isinstance(timeline, dict):
        return ""
    lane = str(timeline.get("lane", "")).strip().upper()
    role = str(timeline.get("role", "")).strip().upper()

    if lane == "TOP":
        return "top"
    if lane == "JUNGLE":
        return "jungle"
    if lane in {"MID", "MIDDLE"}:
        return "middle"
    if lane == "BOTTOM":
        return "utility" if "SUPPORT" in role else "bottom"
    if "SUPPORT" in role:
        return "utility"
    return ""


def _extract_player_participant(game: dict[str, Any], puuid: str) -> dict[str, Any] | None:
    participants = game.get("participants")
    if not isinstance(participants, list) or not participants:
        return None
    if len(participants) == 1:
        return participants[0] if isinstance(participants[0], dict) else None

    identities = game.get("participantIdentities")
    if isinstance(identities, list) and puuid:
        for ident in identities:
            if not isinstance(ident, dict):
                continue
            player = ident.get("player")
            if isinstance(player, dict) and str(player.get("puuid", "")).strip() == puuid:
                pid = ident.get("participantId")
                for part in participants:
                    if isinstance(part, dict) and part.get("participantId") == pid:
                        return part
    return participants[0] if isinstance(participants[0], dict) else None


def build_player_profile(
    puuid: str,
    masteries: list[dict[str, Any]] | None,
    match_history: dict[str, Any] | None,
    champ_map: dict[int, str],
    *,
    history_hidden: bool = False,
) -> PlayerProfile:
    """Build a compact PlayerProfile from official LCU mastery & match-history JSON."""
    mastery_by_champ: dict[str, tuple[int, int]] = {}
    top_mastery: list[tuple[str, int, int]] = []
    if isinstance(masteries, list):
        sorted_m = sorted(
            (m for m in masteries if isinstance(m, dict)),
            key=lambda m: int(m.get("championPoints", 0)),
            reverse=True,
        )
        for m in sorted_m:
            cid = int(m.get("championId", 0))
            name = champ_map.get(cid, "")
            if not name:
                continue
            lv = int(m.get("championLevel", 0))
            pts = int(m.get("championPoints", 0))
            mastery_by_champ[name] = (lv, pts)
            if len(top_mastery) < 6:
                top_mastery.append((name, lv, pts))

    pos_games: Counter[str] = Counter()
    pos_wins: Counter[str] = Counter()
    recent_games = 0
    recent_wins = 0

    raw_games: list[dict[str, Any]] = []
    if isinstance(match_history, dict):
        games_obj = match_history.get("games")
        if isinstance(games_obj, dict) and isinstance(games_obj.get("games"), list):
            raw_games = [g for g in games_obj["games"] if isinstance(g, dict)]
        elif isinstance(games_obj, list):
            raw_games = [g for g in games_obj if isinstance(g, dict)]

    for g in raw_games:
        # Ignore remakes (< 4 min) and non-Summoner's Rift modes (e.g. ARAM / Arena)
        duration = int(g.get("gameDuration", 0))
        if duration > 0 and duration < 240:
            continue
        mode = str(g.get("gameMode", "")).upper()
        map_id = int(g.get("mapId", 0))
        if mode and mode != "CLASSIC" and map_id != 11:
            continue

        part = _extract_player_participant(g, puuid)
        if part is None:
            continue
        pos = _infer_match_position(part)
        stats = part.get("stats") if isinstance(part.get("stats"), dict) else {}
        won = bool(stats.get("win", False))
        recent_games += 1
        if won:
            recent_wins += 1
        if pos:
            pos_games[pos] += 1
            if won:
                pos_wins[pos] += 1

    recent_positions = [
        PositionStat(position=pos, games=cnt, wins=pos_wins[pos])
        for pos, cnt in pos_games.most_common()
    ]

    return PlayerProfile(
        puuid=puuid,
        top_mastery=top_mastery,
        mastery_by_champ=mastery_by_champ,
        recent_positions=recent_positions,
        recent_games=recent_games,
        recent_wins=recent_wins,
        history_hidden=history_hidden or (match_history is not None and not raw_games),
    )


def parse_champ_select_session(
    raw_session: dict[str, Any],
    champ_map: dict[int, str],
    preferred_pool: list[str] | None = None,
    mastery_pool: list[str] | None = None,
    profiles: dict[str, PlayerProfile] | None = None,
    preferred_positions: list[str] | None = None,
    local_puuid: str = "",
) -> ChampSelectSnapshot:
    """Parse LCU `/lol-champ-select/v1/session` JSON into a ChampSelectSnapshot."""
    local_cell_id = int(raw_session.get("localPlayerCellId", -1))
    timer_phase = str(raw_session.get("timer", {}).get("phase", ""))
    profile_map = profiles or {}

    completed_picks: dict[int, int] = {}
    in_progress_picks: dict[int, int] = {}
    ban_ids: list[int] = []

    for action_group in raw_session.get("actions", []):
        if not isinstance(action_group, list):
            continue
        for action in action_group:
            a_type = str(action.get("type", "")).lower()
            actor = int(action.get("actorCellId", -1))
            cid = int(action.get("championId", 0))
            completed = bool(action.get("completed", False))
            in_prog = bool(action.get("isInProgress", False))

            if a_type == "pick":
                if completed and cid > 0:
                    completed_picks[actor] = cid
                elif in_prog:
                    in_progress_picks[actor] = cid
            elif a_type == "ban" and completed and cid > 0:
                ban_ids.append(cid)

    def _champ_name(cid: int) -> str:
        if cid <= 0:
            return ""
        return champ_map.get(cid, f"Hero#{cid}")

    def _build_slots(team_list: list[dict[str, Any]], *, is_my_team: bool) -> list[DraftSlot]:
        slots: list[DraftSlot] = []
        for member in team_list:
            cell_id = int(member.get("cellId", -1))
            cid = int(member.get("championId", 0))
            intent_id = int(member.get("championPickIntent", 0))
            locked = cell_id in completed_picks or (timer_phase.upper() == "FINALIZATION" and cid > 0)
            resolved_cid = cid or completed_picks.get(cell_id, 0)
            is_local = is_my_team and cell_id == local_cell_id
            visibility = str(member.get("nameVisibilityType", "")).strip()

            raw_puuid = str(member.get("puuid", "")).strip()
            if is_local and not _is_valid_puuid(raw_puuid) and _is_valid_puuid(local_puuid):
                raw_puuid = local_puuid
            # Respect official anonymity: never attempt to unmask HIDDEN teammates
            if not is_local and visibility.upper() == "HIDDEN":
                visible_puuid = ""
            else:
                visible_puuid = raw_puuid if _is_valid_puuid(raw_puuid) else ""

            slots.append(
                DraftSlot(
                    cell_id=cell_id,
                    position=str(member.get("assignedPosition", "")),
                    champion=_champ_name(resolved_cid),
                    intent=_champ_name(intent_id),
                    locked=locked,
                    puuid=visible_puuid,
                    name_visibility=visibility,
                    is_autofilled=bool(member.get("isAutofilled", False)),
                    is_local=is_local,
                    profile=profile_map.get(visible_puuid) if visible_puuid else None,
                )
            )
        return slots

    ally_slots = _build_slots(raw_session.get("myTeam", []), is_my_team=True)
    enemy_slots = _build_slots(raw_session.get("theirTeam", []), is_my_team=False)

    my_slot = next((s for s in ally_slots if s.cell_id == local_cell_id), None)
    my_position = my_slot.position if my_slot else ""
    my_champion = my_slot.champion if my_slot else ""
    my_intent = my_slot.intent if my_slot else ""
    my_pick_completed = bool(my_slot.locked and my_slot.champion) if my_slot else False
    my_pick_in_progress = local_cell_id in in_progress_picks
    my_is_autofilled = bool(my_slot.is_autofilled) if my_slot else False
    my_profile = my_slot.profile if my_slot else (profile_map.get(local_puuid) if local_puuid else None)

    resolved_pref_positions = [
        canon for p in (preferred_positions or []) if (canon := _canonical_pos(p))
    ]
    if not resolved_pref_positions and my_profile is not None:
        resolved_pref_positions = my_profile.primary_positions(limit=2)

    bans_obj = raw_session.get("bans", {})
    ally_ban_ids = [int(x) for x in bans_obj.get("myTeamBans", []) if int(x) > 0]
    enemy_ban_ids = [int(x) for x in bans_obj.get("theirTeamBans", []) if int(x) > 0]
    if not ally_ban_ids and not enemy_ban_ids and ban_ids:
        enemy_ban_ids = ban_ids

    return ChampSelectSnapshot(
        timer_phase=timer_phase,
        local_cell_id=local_cell_id,
        my_position=my_position,
        my_champion=my_champion,
        my_intent=my_intent,
        my_pick_completed=my_pick_completed,
        my_pick_in_progress=my_pick_in_progress,
        ally_slots=ally_slots,
        enemy_slots=enemy_slots,
        ally_bans=[_champ_name(c) for c in ally_ban_ids if _champ_name(c)],
        enemy_bans=[_champ_name(c) for c in enemy_ban_ids if _champ_name(c)],
        preferred_pool=list(preferred_pool or []),
        mastery_pool=list(mastery_pool or []),
        my_preferred_positions=resolved_pref_positions,
        my_is_autofilled=my_is_autofilled,
        my_profile=my_profile,
    )


def parse_gameflow_lineup(
    raw_session: dict[str, Any],
    local_puuid: str,
    champ_map: dict[int, str],
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Parse `/lol-gameflow/v1/session` into (ally_members, enemy_members) with official puuid/champion/position."""
    game_data = raw_session.get("gameData")
    if not isinstance(game_data, dict):
        return [], []

    sel_by_puuid: dict[str, int] = {}
    for sel in game_data.get("playerChampionSelections", []):
        if isinstance(sel, dict):
            p = str(sel.get("puuid", "")).strip()
            cid = int(sel.get("championId", 0))
            if _is_valid_puuid(p) and cid > 0:
                sel_by_puuid[p] = cid

    def _pack_team(raw_team: Any) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        if not isinstance(raw_team, list):
            return out
        for m in raw_team:
            if not isinstance(m, dict):
                continue
            puuid = str(m.get("puuid", "")).strip()
            if not _is_valid_puuid(puuid):
                continue
            cid = int(m.get("championId", 0)) or sel_by_puuid.get(puuid, 0)
            champ = champ_map.get(cid, f"Hero#{cid}") if cid > 0 else ""
            pos = str(m.get("selectedPosition", "")).strip()
            out.append({"puuid": puuid, "champion": champ, "position": pos})
        return out

    team_one = _pack_team(game_data.get("teamOne"))
    team_two = _pack_team(game_data.get("teamTwo"))
    if not team_one and not team_two:
        return [], []

    if local_puuid and any(m["puuid"] == local_puuid for m in team_two):
        return team_two, team_one
    return team_one, team_two


def _parse_lockfile(path: Path) -> tuple[int, str] | None:
    try:
        content = path.read_text(encoding="utf-8", errors="ignore").strip()
        parts = content.split(":")
        if len(parts) >= 5:
            return int(parts[2]), parts[3]
    except (OSError, ValueError):
        return None
    return None


def _parse_cmdline_credentials(text: str) -> tuple[int, str] | None:
    port_m = re.search(r"--app-port=(\d+)", text)
    token_m = re.search(r"--remoting-auth-token=([\w\-]+)", text)
    if port_m and token_m:
        return int(port_m.group(1)), token_m.group(1)
    return None


def _query_lcu_processes() -> tuple[tuple[int, str] | None, set[int], set[int]]:
    """Query LeagueClientUx / LeagueClient processes via PowerShell CIM.

    Returns (cmdline_creds, ux_pids, app_pids).
    Note: On Tencent WeGame CN client, LeagueClientUx.exe often runs elevated so
    CommandLine is empty for non-admin callers, while ProcessId is still visible.
    """
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    ps_cmd = (
        "Get-CimInstance Win32_Process "
        "-Filter \"Name='LeagueClientUx.exe' OR Name='LeagueClient.exe'\" "
        "| ForEach-Object { \"$($_.Name)|$($_.ProcessId)|$($_.CommandLine)\" }"
    )
    ux_pids: set[int] = set()
    app_pids: set[int] = set()
    try:
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=3.5,
            creationflags=creationflags,
        )
    except Exception:
        return None, ux_pids, app_pids

    for raw_line in out.splitlines():
        line = raw_line.strip()
        if not line or "|" not in line:
            continue
        parts = line.split("|", 2)
        if len(parts) < 2:
            continue
        name = parts[0].strip().lower()
        try:
            pid = int(parts[1].strip())
        except ValueError:
            continue
        cmdline = parts[2] if len(parts) > 2 else ""

        if name == "leagueclientux.exe":
            ux_pids.add(pid)
            if cmdline:
                creds = _parse_cmdline_credentials(cmdline)
                if creds:
                    return creds, ux_pids, app_pids
        elif name == "leagueclient.exe":
            app_pids.add(pid)

    return None, ux_pids, app_pids


def _candidate_install_roots(lockfile_override: str = "") -> list[Path]:
    roots: list[Path] = []
    if lockfile_override:
        p = Path(lockfile_override)
        roots.append(p.parent if p.is_file() or p.suffix or p.name == "lockfile" else p)

    drives = ("C", "D", "E", "F")
    rel_dirs = (
        r"WeGameApps\英雄联盟\LeagueClient",
        r"Tencent Games\英雄联盟\LeagueClient",
        r"Program Files\WeGameApps\英雄联盟\LeagueClient",
        r"英雄联盟\LeagueClient",
        r"Riot Games\League of Legends",
        r"Riot Games\League of Legends\Logs\LeagueClient Logs",
    )
    for d in drives:
        drive_root = Path(f"{d}:\\")
        if not drive_root.exists():
            continue
        for rel in rel_dirs:
            cand = drive_root / rel
            if cand.exists():
                roots.append(cand)
    return roots


def _discover_from_ux_logs(
    ux_pids: set[int],
    app_pids: set[int],
    search_dirs: list[Path],
) -> tuple[int, str] | None:
    """Fallback for WeGame CN / elevated LeagueClientUx: parse --app-port & token from live *_LeagueClientUx.log."""
    if not ux_pids and not app_pids:
        return None

    log_files: list[Path] = []
    for d in search_dirs:
        try:
            if d.is_dir():
                log_files.extend(d.glob("*_LeagueClientUx.log"))
        except OSError:
            continue

    if not log_files:
        return None

    def _sort_key(path: Path) -> tuple[int, float]:
        name = path.name
        exact_ux = any(f"_{pid}_LeagueClientUx.log" in name for pid in ux_pids)
        exact_app = any(f"_{pid}_" in name for pid in app_pids)
        priority = 2 if exact_ux else (1 if exact_app else 0)
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        return (priority, mtime)

    log_files.sort(key=_sort_key, reverse=True)

    for log_path in log_files[:8]:
        try:
            with log_path.open("rb") as fh:
                head = fh.read(8192).decode("utf-8", errors="ignore")
        except OSError:
            continue

        creds = _parse_cmdline_credentials(head)
        if not creds:
            continue

        # Ensure this log belongs to the currently running LeagueClient session (avoid stale logs)
        app_pid_m = re.search(r"--app-pid=(\d+)", head)
        if app_pid_m and app_pids:
            log_app_pid = int(app_pid_m.group(1))
            if log_app_pid not in app_pids:
                continue

        logger.debug("Discovered LCU credentials from Ux log: %s", log_path)
        return creds

    return None


def _discover_lcu_credentials(lockfile_override: str = "") -> tuple[int, str] | None:
    """Discover local League Client Update (LCU) HTTPS port & auth token safely."""
    if lockfile_override:
        parsed = _parse_lockfile(Path(lockfile_override))
        if parsed:
            return parsed

    # Method 1: Read LeagueClientUx.exe command line via PowerShell CIM (works when not elevated / Global client)
    cmdline_creds, ux_pids, app_pids = _query_lcu_processes()
    if cmdline_creds:
        return cmdline_creds

    search_dirs = _candidate_install_roots(lockfile_override)

    # Method 2: Check non-empty lockfile in common Riot / WeGame directories
    for root in search_dirs:
        lockfile = root / "lockfile"
        if lockfile.exists():
            parsed = _parse_lockfile(lockfile)
            if parsed:
                return parsed

    # Method 3: Parse live *_LeagueClientUx.log (works on WeGame CN even without Admin privileges)
    return _discover_from_ux_logs(ux_pids=ux_pids, app_pids=app_pids, search_dirs=search_dirs)


class LcuClient:
    """Read-only client for the official local League Client Update (LCU) API."""

    def __init__(self, cfg: PreGameConfig) -> None:
        self._cfg = cfg
        self._port: int | None = None
        self._token: str | None = None
        self._client: httpx.Client | None = None
        self._conn_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._champ_map: dict[int, str] = {}
        self._mastery_pool: list[str] = []
        self._local_puuid: str = ""
        self._profile_cache: dict[str, tuple[float, PlayerProfile]] = {}

    @property
    def is_connected(self) -> bool:
        return self._client is not None

    @property
    def champ_map(self) -> dict[int, str]:
        return dict(self._champ_map)

    def _ensure_connected(self) -> bool:
        with self._conn_lock:
            if self._client is not None:
                return True
            creds = _discover_lcu_credentials(self._cfg.lockfile_path)
            if creds is None:
                return False
            self._port, self._token = creds
            self._client = httpx.Client(
                base_url=f"https://127.0.0.1:{self._port}",
                auth=("riot", self._token),
                verify=False,
                timeout=2.0,
                trust_env=False,
            )
            logger.info("Connected to local LCU API on port %d.", self._port)
        self._load_static_caches()
        return True

    def _disconnect(self) -> None:
        with self._conn_lock:
            if self._client is not None:
                try:
                    self._client.close()
                except Exception:
                    pass
                self._client = None
            self._port = None
            self._token = None

    def _get_json_with_status(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        disconnect_on_error: bool = True,
    ) -> tuple[int, Any | None]:
        if not self._ensure_connected():
            return 0, None
        client = self._client
        if client is None:
            return 0, None
        try:
            resp = client.get(path, params=params)
            if resp.status_code == 200:
                return 200, resp.json()
            if disconnect_on_error and resp.status_code in {401, 403}:
                self._disconnect()
            return resp.status_code, None
        except (httpx.HTTPError, ValueError):
            if disconnect_on_error:
                self._disconnect()
            return 0, None

    def _get_json(self, path: str) -> Any | None:
        status, data = self._get_json_with_status(path, disconnect_on_error=True)
        return data if status == 200 else None

    def _load_static_caches(self) -> None:
        if not self._champ_map:
            summary = self._get_json("/lol-game-data/assets/v1/champion-summary.json")
            if isinstance(summary, list):
                for item in summary:
                    cid = int(item.get("id", 0))
                    name = str(item.get("name", "")).strip()
                    if cid > 0 and name:
                        self._champ_map[cid] = name

        if not self._local_puuid:
            me = self._get_json("/lol-summoner/v1/current-summoner")
            if isinstance(me, dict):
                puuid = str(me.get("puuid", "")).strip()
                if _is_valid_puuid(puuid):
                    self._local_puuid = puuid

        if not self._mastery_pool and self._champ_map:
            masteries = self._get_json("/lol-champion-mastery/v1/local-player/champion-mastery")
            if isinstance(masteries, list):
                sorted_m = sorted(
                    masteries,
                    key=lambda m: int(m.get("championPoints", 0)),
                    reverse=True,
                )
                self._mastery_pool = [
                    self._champ_map[int(m.get("championId", 0))]
                    for m in sorted_m[:15]
                    if int(m.get("championId", 0)) in self._champ_map
                ]

    def _fetch_player_profile(self, puuid: str) -> PlayerProfile | None:
        if not _is_valid_puuid(puuid) or not self._champ_map:
            return None

        now = time.monotonic()
        with self._cache_lock:
            cached = self._profile_cache.get(puuid)
            if cached is not None and (now - cached[0]) < _PROFILE_CACHE_TTL_SEC:
                return cached[1]

        m_status, masteries = self._get_json_with_status(
            f"/lol-champion-mastery/v1/{puuid}/champion-mastery",
            disconnect_on_error=False,
        )
        count = max(1, min(20, int(self._cfg.teammate_recent_matches)))
        h_status, history = self._get_json_with_status(
            f"/lol-match-history/v1/products/lol/{puuid}/matches",
            params={"begIndex": 0, "endIndex": count - 1},
            disconnect_on_error=False,
        )

        if m_status == 0 and h_status == 0:
            return None

        history_hidden = h_status in {403, 404}
        profile = build_player_profile(
            puuid=puuid,
            masteries=masteries if isinstance(masteries, list) else None,
            match_history=history if isinstance(history, dict) else None,
            champ_map=self._champ_map,
            history_hidden=history_hidden,
        )
        with self._cache_lock:
            self._profile_cache[puuid] = (now, profile)
        return profile

    def _fetch_profiles_batch(self, puuids: list[str]) -> dict[str, PlayerProfile]:
        unique = list(dict.fromkeys(p for p in puuids if _is_valid_puuid(p)))
        if not unique:
            return {}
        results: dict[str, PlayerProfile] = {}
        to_fetch: list[str] = []
        now = time.monotonic()
        with self._cache_lock:
            for p in unique:
                cached = self._profile_cache.get(p)
                if cached is not None and (now - cached[0]) < _PROFILE_CACHE_TTL_SEC:
                    results[p] = cached[1]
                else:
                    to_fetch.append(p)

        if not to_fetch:
            return results

        workers = min(5, len(to_fetch))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="lcu-prof") as pool:
            futures = {pool.submit(self._fetch_player_profile, p): p for p in to_fetch}
            for fut, p in futures.items():
                try:
                    prof = fut.result(timeout=4.0)
                    if prof is not None:
                        results[p] = prof
                except Exception as exc:
                    logger.debug("Profile fetch failed for %s: %s", p[:8], exc)
        return results

    def get_gameflow_phase(self) -> str | None:
        phase = self._get_json("/lol-gameflow/v1/gameflow-phase")
        return str(phase) if isinstance(phase, str) else None

    def fetch_champ_select(self) -> ChampSelectSnapshot | None:
        if not self._cfg.enabled:
            return None
        phase = self.get_gameflow_phase()
        if phase != "ChampSelect":
            return None
        raw_session = self._get_json("/lol-champ-select/v1/session")
        if not isinstance(raw_session, dict):
            return None
        if not self._champ_map or not self._local_puuid:
            self._load_static_caches()

        profiles: dict[str, PlayerProfile] = {}
        if self._cfg.analyze_teammates and self._champ_map:
            local_cell_id = int(raw_session.get("localPlayerCellId", -1))
            visible_puuids: list[str] = []
            for member in raw_session.get("myTeam", []):
                if not isinstance(member, dict):
                    continue
                cell_id = int(member.get("cellId", -1))
                is_local = cell_id == local_cell_id
                visibility = str(member.get("nameVisibilityType", "")).strip().upper()
                puuid = str(member.get("puuid", "")).strip()
                if is_local and not _is_valid_puuid(puuid):
                    puuid = self._local_puuid
                if (is_local or visibility != "HIDDEN") and _is_valid_puuid(puuid):
                    visible_puuids.append(puuid)
            if visible_puuids:
                profiles = self._fetch_profiles_batch(visible_puuids)

        return parse_champ_select_session(
            raw_session=raw_session,
            champ_map=self._champ_map,
            preferred_pool=self._cfg.preferred_champions,
            mastery_pool=self._mastery_pool,
            profiles=profiles,
            preferred_positions=self._cfg.preferred_positions,
            local_puuid=self._local_puuid,
        )

    def fetch_in_game_lineup_profiles(self) -> dict[str, list[str]] | None:
        """Fetch official 10-player mastery & recent role profiles once gameflow enters GameStart/InProgress."""
        if not self._cfg.enabled or not self._cfg.analyze_teammates:
            return None
        if not self._champ_map or not self._local_puuid:
            self._load_static_caches()
        raw_session = self._get_json("/lol-gameflow/v1/session")
        if not isinstance(raw_session, dict):
            return None

        allies_raw, enemies_raw = parse_gameflow_lineup(raw_session, self._local_puuid, self._champ_map)
        if not allies_raw and not enemies_raw:
            return None

        all_puuids = [m["puuid"] for m in allies_raw + enemies_raw]
        profiles = self._fetch_profiles_batch(all_puuids)
        if not profiles:
            return None

        def _format_side(members: list[dict[str, str]]) -> list[str]:
            lines: list[str] = []
            for m in members:
                pos = _normalize_pos(m["position"]) if m["position"] else "未知"
                champ = m["champion"] or "未知英雄"
                tag = "(我)" if m["puuid"] == self._local_puuid else ""
                prof = profiles.get(m["puuid"])
                summary = (
                    prof.to_compact_summary(assigned_pos=m["position"], target_champ=m["champion"])
                    if prof is not None
                    else "暂无数据"
                )
                lines.append(f"{pos}:{champ}{tag} — {summary}")
            return lines

        return {
            "allies": _format_side(allies_raw),
            "enemies": _format_side(enemies_raw),
        }

    def close(self) -> None:
        self._disconnect()
