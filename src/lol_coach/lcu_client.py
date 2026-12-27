from __future__ import annotations

from dataclasses import dataclass, field
import logging
from pathlib import Path
import re
import subprocess
from typing import Any

import httpx

from lol_coach.config import PreGameConfig

logger = logging.getLogger(__name__)

POSITION_LABELS = {
    "top": "上单",
    "jungle": "打野",
    "middle": "中单",
    "mid": "中单",
    "bottom": "ADC",
    "adc": "ADC",
    "utility": "辅助",
    "support": "辅助",
}


@dataclass(slots=True)
class DraftSlot:
    cell_id: int
    position: str
    champion: str
    intent: str
    locked: bool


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

    @property
    def is_finalized(self) -> bool:
        if self.timer_phase.upper() == "FINALIZATION":
            return True
        if not self.my_pick_completed or not self.my_champion:
            return False
        ally_locked = sum(1 for s in self.ally_slots if s.locked and s.champion)
        enemy_locked = sum(1 for s in self.enemy_slots if s.locked and s.champion)
        return ally_locked >= len(self.ally_slots) and enemy_locked >= len(self.enemy_slots) and enemy_locked > 0

    def pick_fingerprint(self) -> str:
        allies = ",".join(f"{s.position}:{s.champion or s.intent}" for s in self.ally_slots)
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
            if s.champion:
                state = "已锁" if s.locked else "预选"
                return f"{pos}:{s.champion}({state})"
            if s.intent:
                return f"{pos}:{s.intent}(预选)"
            return f"{pos}:未选"

        return {
            "phase": self.timer_phase or "BAN_PICK",
            "my_position": _normalize_pos(self.my_position),
            "my_champion": self.my_champion or "未锁定",
            "my_intent": self.my_intent or "",
            "my_turn_to_pick": self.my_pick_in_progress,
            "allies": [_fmt_slot(s) for s in self.ally_slots],
            "enemies": [_fmt_slot(s) for s in self.enemy_slots],
            "bans": sorted(set(self.ally_bans + self.enemy_bans)),
            "preferred_pool": self.preferred_pool[:12],
            "mastery_pool": self.mastery_pool[:12],
        }


def _normalize_pos(raw_pos: str) -> str:
    key = raw_pos.strip().lower()
    return POSITION_LABELS.get(key, raw_pos or "补位")


def parse_champ_select_session(
    raw_session: dict[str, Any],
    champ_map: dict[int, str],
    preferred_pool: list[str] | None = None,
    mastery_pool: list[str] | None = None,
) -> ChampSelectSnapshot:
    """Parse LCU `/lol-champ-select/v1/session` JSON into a ChampSelectSnapshot."""
    local_cell_id = int(raw_session.get("localPlayerCellId", -1))
    timer_phase = str(raw_session.get("timer", {}).get("phase", ""))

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

    def _build_slots(team_list: list[dict[str, Any]]) -> list[DraftSlot]:
        slots: list[DraftSlot] = []
        for member in team_list:
            cell_id = int(member.get("cellId", -1))
            cid = int(member.get("championId", 0))
            intent_id = int(member.get("championPickIntent", 0))
            locked = cell_id in completed_picks or (timer_phase.upper() == "FINALIZATION" and cid > 0)
            resolved_cid = cid or completed_picks.get(cell_id, 0)
            slots.append(
                DraftSlot(
                    cell_id=cell_id,
                    position=str(member.get("assignedPosition", "")),
                    champion=_champ_name(resolved_cid),
                    intent=_champ_name(intent_id),
                    locked=locked,
                )
            )
        return slots

    ally_slots = _build_slots(raw_session.get("myTeam", []))
    enemy_slots = _build_slots(raw_session.get("theirTeam", []))

    my_slot = next((s for s in ally_slots if s.cell_id == local_cell_id), None)
    my_position = my_slot.position if my_slot else ""
    my_champion = my_slot.champion if my_slot else ""
    my_intent = my_slot.intent if my_slot else ""
    my_pick_completed = bool(my_slot.locked and my_slot.champion) if my_slot else False
    my_pick_in_progress = local_cell_id in in_progress_picks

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
    )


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
        self._champ_map: dict[int, str] = {}
        self._mastery_pool: list[str] = []

    @property
    def is_connected(self) -> bool:
        return self._client is not None

    def _ensure_connected(self) -> bool:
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
            timeout=1.5,
            trust_env=False,
        )
        logger.info("Connected to local LCU API on port %d.", self._port)
        self._load_static_caches()
        return True

    def _disconnect(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None
        self._port = None
        self._token = None

    def _get_json(self, path: str) -> Any | None:
        if not self._ensure_connected() or self._client is None:
            return None
        try:
            resp = self._client.get(path)
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code in {401, 403}:
                self._disconnect()
            return None
        except (httpx.HTTPError, ValueError):
            self._disconnect()
            return None

    def _load_static_caches(self) -> None:
        if not self._champ_map:
            summary = self._get_json("/lol-game-data/assets/v1/champion-summary.json")
            if isinstance(summary, list):
                for item in summary:
                    cid = int(item.get("id", 0))
                    name = str(item.get("name", "")).strip()
                    if cid > 0 and name:
                        self._champ_map[cid] = name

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
        if not self._champ_map:
            self._load_static_caches()
        return parse_champ_select_session(
            raw_session=raw_session,
            champ_map=self._champ_map,
            preferred_pool=self._cfg.preferred_champions,
            mastery_pool=self._mastery_pool,
        )

    def close(self) -> None:
        self._disconnect()
