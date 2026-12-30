from __future__ import annotations

from dataclasses import dataclass

from lol_coach.collector import GameSnapshot
from lol_coach.config import TriggerConfig


@dataclass(slots=True)
class TriggerDecision:
    should_analyze: bool
    reason: str = ""
    is_opening: bool = False
    is_manual: bool = False
    is_death: bool = False


class EventTrigger:
    """Decides when to invoke the macro agent, balancing responsiveness and quota."""

    def __init__(self, cfg: TriggerConfig) -> None:
        self._cfg = cfg
        self.reset()

    def reset(self) -> None:
        self._opening_sent = False
        self._last_trigger_game_time: float = -999.0
        self._last_death_trigger_time: float = -999.0
        self._last_seen_event_id: int = -1
        self._prev_dead: bool = False
        self._prev_major_items: set[str] = set()
        self._warned_objectives: set[str] = set()

    def evaluate(self, snap: GameSnapshot, manual_requested: bool = False) -> TriggerDecision:
        if snap.game_ended:
            return TriggerDecision(should_analyze=False)

        # Manual hotkey always bypasses cooldown
        if manual_requested:
            self._sync_state(snap)
            self._last_trigger_game_time = snap.game_time
            return TriggerDecision(
                should_analyze=True,
                reason="玩家手动触发(热键询问当前大方向)",
                is_manual=True,
            )

        # 1. Opening draft / game plan around 0:15 (or immediately if joined mid-game)
        if not self._opening_sent and snap.game_time >= 15.0:
            self._opening_sent = True
            self._sync_state(snap)
            self._last_trigger_game_time = snap.game_time
            return TriggerDecision(
                should_analyze=True,
                reason="开局阵容与发力期初始化分析",
                is_opening=True,
            )

        # Collect new events since last poll
        new_events = [
            ev for ev in snap.events if int(ev.get("EventID", -1)) > self._last_seen_event_id
        ]
        self._last_seen_event_id = max(
            (int(ev.get("EventID", -1)) for ev in snap.events),
            default=self._last_seen_event_id,
        )

        # Track player death / item spike transitions
        just_died = (not self._prev_dead) and snap.active_is_dead
        self._prev_dead = snap.active_is_dead

        curr_items = set(snap.active_major_items)
        new_items = curr_items - self._prev_major_items
        self._prev_major_items = curr_items

        elapsed = snap.game_time - self._last_trigger_game_time
        in_cooldown = elapsed < self._cfg.min_cooldown_sec

        # 2. High-priority objective spawn lead warnings (e.g. 50s before Dragon/Baron/Herald)
        if not in_cooldown:
            obj_reason = self._check_objective_warnings(snap)
            if obj_reason:
                self._last_trigger_game_time = snap.game_time
                if just_died:
                    self._last_death_trigger_time = snap.game_time
                return TriggerDecision(should_analyze=True, reason=obj_reason, is_death=just_died)

        # 3. High-impact live events (turret/inhib/epic monster kill)
        for ev in new_events:
            ev_name = ev.get("EventName", "")
            if ev_name in {"TurretKilled", "InhibKilled", "DragonKill", "BaronKill", "HeraldKill", "AtakhanKill"}:
                if not in_cooldown:
                    self._last_trigger_game_time = snap.game_time
                    if just_died:
                        self._last_death_trigger_time = snap.game_time
                    return TriggerDecision(
                        should_analyze=True,
                        reason=f"重大事件({ev_name})后规划下一步节奏",
                        is_death=just_died,
                    )

        # 4. Teamfight burst (>= 2 champion kills within last 15s) -> fast 2-5s response handles post-fight conversion
        recent_kills = [
            ev
            for ev in snap.events
            if ev.get("EventName") == "ChampionKill"
            and (snap.game_time - float(ev.get("EventTime", 0.0))) <= 15.0
        ]
        if len(recent_kills) >= 2 and any(ev.get("EventName") == "ChampionKill" for ev in new_events):
            if not in_cooldown:
                self._last_trigger_game_time = snap.game_time
                if just_died:
                    self._last_death_trigger_time = snap.game_time
                return TriggerDecision(
                    should_analyze=True,
                    reason="团战爆发后残局与资源转化判断",
                    is_death=just_died,
                )

        # 5. Player died -> bypass regular cooldown (use short 8s debounce) so death review & pre-death frame are never lost
        if just_died and (snap.game_time - self._last_death_trigger_time) >= 8.0:
            self._last_trigger_game_time = snap.game_time
            self._last_death_trigger_time = snap.game_time
            return TriggerDecision(
                should_analyze=True,
                reason="己方阵亡，规划复活后转线与补装方向",
                is_death=True,
            )

        # 6. Player completed a major legendary item spike
        if new_items and not in_cooldown:
            self._last_trigger_game_time = snap.game_time
            return TriggerDecision(
                should_analyze=True,
                reason=f"关键大件成型({', '.join(sorted(new_items))})，评估强势期进攻节奏",
            )

        # 7. Periodic fallback
        if self._opening_sent and elapsed >= self._cfg.periodic_fallback_sec:
            self._last_trigger_game_time = snap.game_time
            return TriggerDecision(should_analyze=True, reason="定时宏观局势巡检")

        return TriggerDecision(should_analyze=False)

    def _sync_state(self, snap: GameSnapshot) -> None:
        self._last_seen_event_id = max(
            (int(ev.get("EventID", -1)) for ev in snap.events),
            default=self._last_seen_event_id,
        )
        self._prev_dead = snap.active_is_dead
        self._prev_major_items = set(snap.active_major_items)

    def _check_objective_warnings(self, snap: GameSnapshot) -> str | None:
        lead = self._cfg.objective_lead_sec
        obj = snap.objectives
        checks = [
            ("dragon", "远古龙" if obj.dragon_is_elder else "小龙", obj.next_dragon_in, obj.ally_dragons + obj.enemy_dragons),
            ("baron", "大龙", obj.next_baron_in, obj.ally_barons + obj.enemy_barons),
            ("herald", "峡谷先锋", obj.next_herald_in, 0),
            ("grubs", "巢虫", obj.next_grubs_in, 0),
        ]
        for key, label, secs, count in checks:
            if secs is None:
                continue
            token = f"{key}:{count}"
            if 5 <= secs <= lead and token not in self._warned_objectives:
                self._warned_objectives.add(token)
                return f"{label}还有约{secs}秒刷新，提前布局兵线、回城与视野"
        return None
