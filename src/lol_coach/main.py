from __future__ import annotations

import argparse
import logging
from pathlib import Path
import signal
import sys
import threading
import time
from typing import Any

from pynput import keyboard

from lol_coach.agy_bridge import (
    AgyAuthError,
    AgyCoachSession,
    AgyPreGameAdvisor,
    AgyVisionSession,
    ChampPickAdvice,
    ChampRecommendation,
    CoachDecision,
    PreGamePlan,
    VisionAnalysis,
)
from lol_coach.archive import MatchArchiveManager, compute_review_stats, list_archived_matches
from lol_coach.collector import (
    GameSnapshot,
    LiveClientCollector,
    format_game_time,
    parse_all_game_data,
)
from lol_coach.config import AppConfig, load_config, save_config_updates
from lol_coach.lcu_client import (
    ChampSelectSnapshot,
    ChampionStat,
    LcuClient,
    PlayerProfile,
    PositionStat,
    parse_champ_select_session,
)
from lol_coach.logging_utils import setup_logging
from lol_coach.matchup_stats import MatchupStatsProvider
from lol_coach.overlay import ClickThroughOverlay
from lol_coach.trigger import EventTrigger, TriggerDecision
from lol_coach.vision import (
    ScreenCapturer,
    capture_screen_preview,
    generate_mock_screen,
)

logger = logging.getLogger("lol_coach")


def _setup_logging(
    verbose: bool,
    cfg: AppConfig | None = None,
    *,
    is_web_ui: bool = False,
) -> None:
    log_dir = cfg.logging.logs_dir if cfg is not None else None
    max_bytes = cfg.logging.max_bytes if cfg is not None else 5 * 1024 * 1024
    backup_count = cfg.logging.backup_count if cfg is not None else 3
    setup_logging(
        log_dir=log_dir,
        verbose=verbose,
        app_filename="web_ui.log" if is_web_ui else "app.log",
        error_filename="web_ui_error.log" if is_web_ui else "error.log",
        max_bytes=max_bytes,
        backup_count=backup_count,
    )


def _match_hotkey(key: keyboard.Key | keyboard.KeyCode | None, target_name: str) -> bool:
    if key is None:
        return False
    target = target_name.strip().lower()
    if isinstance(key, keyboard.Key):
        return key.name.lower() == target
    if isinstance(key, keyboard.KeyCode) and key.char:
        return key.char.lower() == target
    return False


def _check_decision_staleness(
    before_snap: GameSnapshot,
    after_snap: GameSnapshot | None,
    decision: CoachDecision,
    trigger_reason: str,
    *,
    is_manual: bool = False,
    max_auto_latency_sec: float = 12.0,
) -> str:
    """Return a non-empty reason if an in-game decision has gone stale before display."""
    if after_snap is not None and after_snap.game_ended:
        return "对局已结束"
    if is_manual:
        return ""
    if decision.duration_sec > max_auto_latency_sec:
        return f"分析耗时过长({decision.duration_sec:.1f}s>{max_auto_latency_sec:.0f}s)"
    if after_snap is not None:
        if (not before_snap.active_is_dead) and after_snap.active_is_dead:
            return "分析期间己方已阵亡"
        before_dragons = before_snap.objectives.ally_dragons + before_snap.objectives.enemy_dragons
        after_dragons = after_snap.objectives.ally_dragons + after_snap.objectives.enemy_dragons
        if ("小龙" in trigger_reason or "远古龙" in trigger_reason) and after_dragons > before_dragons:
            return "目标小龙已被击杀"
        before_barons = before_snap.objectives.ally_barons + before_snap.objectives.enemy_barons
        after_barons = after_snap.objectives.ally_barons + after_snap.objectives.enemy_barons
        if "大龙" in trigger_reason and after_barons > before_barons:
            return "目标大龙已被击杀"
    return ""


def _check_vision_staleness(
    after_snap: GameSnapshot | None,
    vision: VisionAnalysis,
    *,
    is_manual: bool = False,
    max_stale_sec: float = 45.0,
) -> str:
    """Return a non-empty reason if an async vision analysis has gone stale before display."""
    if after_snap is not None and after_snap.game_ended:
        return "对局已结束"
    if is_manual:
        return ""
    if vision.duration_sec > max_stale_sec:
        return f"视觉分析耗时过长({vision.duration_sec:.1f}s>{max_stale_sec:.0f}s)"
    return ""


def _log_champ_picks(advice: ChampPickAdvice) -> None:
    rec_text = " | ".join(f"{r.champion}({r.reason})" for r in advice.recommendations)
    unfam_text = " | ".join(f"{r.champion}({r.reason})" for r in advice.unfamiliar_recommendations)
    extra_parts: list[str] = []
    if advice.win_probability is not None or advice.winrate_assessment:
        prob_str = f"{advice.win_probability}% " if advice.win_probability is not None else ""
        extra_parts.append(f"胜算:{prob_str}{advice.winrate_assessment}".strip())
    if advice.dodge_advice:
        extra_parts.append(f"秒退:{advice.dodge_advice}")
    if advice.swap_suggestion:
        extra_parts.append(f"换位:{advice.swap_suggestion}")
    if advice.teammate_notes:
        extra_parts.append(f"画像:{advice.teammate_notes}")
    extra_str = f" [{' | '.join(extra_parts)}]" if extra_parts else ""
    unfam_str = f" || 阵容补强(非熟练): {unfam_text}" if unfam_text else ""
    logger.info(
        "[局前BP推荐 %.1fs] %s%s => 常用: %s%s",
        advice.duration_sec,
        advice.draft_summary,
        extra_str,
        rec_text,
        unfam_str,
    )


def _log_pregame_plan(plan: PreGamePlan, champion: str) -> None:
    wr_line = ""
    if plan.win_probability is not None or plan.winrate_assessment:
        prob_str = f"{plan.win_probability}% · " if plan.win_probability is not None else ""
        wr_line = f"  胜算评估: {prob_str}{plan.winrate_assessment}\n"
    dodge_line = f"  秒退建议: {plan.dodge_advice}\n" if plan.dodge_advice else ""
    win_cond_line = f"  制胜条件: {plan.win_condition}\n" if plan.win_condition else ""
    logger.info(
        "[局前战术简报 %s %.1fs]\n"
        "%s%s"
        "  身份定位: %s\n"
        "%s"
        "  技能核心: %s\n"
        "  前期(0-14m): %s\n"
        "  中期(14-25m): %s\n"
        "  后期(25m+): %s\n"
        "  团战打法: %s",
        champion or "?",
        plan.duration_sec,
        wr_line,
        dodge_line,
        plan.role_identity,
        win_cond_line,
        plan.skill_tips,
        plan.early_game,
        plan.mid_game,
        plan.late_game,
        plan.teamfight_plan,
    )


class LiveCoachRunner:
    """Background orchestrator: handles LCU pre-game BP/plan + Live API in-game macro loop."""

    def __init__(self, cfg: AppConfig, overlay: ClickThroughOverlay) -> None:
        self._cfg = cfg
        self._overlay = overlay
        self._stop_event = threading.Event()
        self._manual_event = threading.Event()
        self._collector = LiveClientCollector(
            cfg.live_api,
            cfg.trigger,
            cache_dir=cfg.root_dir / "runtime",
            proxy=cfg.agy.https_proxy or cfg.agy.http_proxy,
        )
        self._lcu = LcuClient(cfg.pregame)
        self._trigger = EventTrigger(cfg.trigger)
        self._capturer = ScreenCapturer(
            cfg.display,
            cfg.capture,
            cfg.agy.frames_dir,
            mindset_cfg=cfg.mindset,
        )
        self._matchup_stats = MatchupStatsProvider(
            enabled=cfg.pregame.matchup_stats_enabled,
            tier=cfg.pregame.matchup_stats_tier,
            timeout_sec=cfg.pregame.matchup_stats_timeout_sec,
            proxy=cfg.agy.https_proxy or cfg.agy.http_proxy,
            cache_dir=cfg.root_dir / "runtime",
        )
        self._pregame_advisor = AgyPreGameAdvisor(
            cfg.agy,
            cwd=cfg.root_dir,
            matchup_stats=self._matchup_stats,
            learning_goals=cfg.mindset.learning_goals,
        )
        self._session = AgyCoachSession(
            cfg.agy,
            cwd=cfg.root_dir,
            learning_goals=cfg.mindset.learning_goals,
        )
        self._vision_session = AgyVisionSession(cfg.agy, cwd=cfg.root_dir)
        self._archive = MatchArchiveManager(
            cfg.archive,
            cfg.agy,
            learning_goals=cfg.mindset.learning_goals,
        )
        self._hotkey_listener: keyboard.Listener | None = None
        self._last_pick_fp = ""
        self._last_plan_fp = ""
        self._last_pick_ts = 0.0
        self._last_pick_pos = ""
        self._last_pick_turn = False
        self._last_locked_count = 0
        self._last_ban_count = 0
        self._ready_check_warmed = False
        self._pick_session_closed_for_stage2 = False
        self._in_game = False
        self._missed_polls = 0
        self._in_champ_select = False
        self._pick_gen = 0
        self._pick_lock = threading.Lock()
        self._pick_in_flight = False
        self._pending_pick: tuple[ChampSelectSnapshot, bool] | None = None
        self._plan_gen = 0
        self._plan_lock = threading.Lock()
        self._plan_in_flight = False
        self._macro_gen = 0
        self._macro_lock = threading.Lock()
        self._macro_in_flight = False
        self._pending_macro: tuple[GameSnapshot, TriggerDecision, Path | None, Path | None, float | None] | None = None
        self._vision_gen = 0
        self._vision_lock = threading.Lock()
        self._vision_in_flight = False
        self._pending_vision: tuple[GameSnapshot, str, Path, bool] | None = None
        self._snap_lock = threading.Lock()
        self._latest_snap: GameSnapshot | None = None
        self._in_game_lineup_profiles: dict[str, list[str]] | None = None
        self._last_live_champion: str = ""
        self._refresh_recent_mistake_tags()

    def _set_latest_snap(self, snap: GameSnapshot | None) -> None:
        with self._snap_lock:
            self._latest_snap = snap

    def _get_latest_snap(self) -> GameSnapshot | None:
        with self._snap_lock:
            return self._latest_snap

    def _refresh_recent_mistake_tags(self) -> None:
        """Summarize recurring death-cause tags from recent archived matches and feed to coach."""
        try:
            matches = list_archived_matches(self._cfg.archive.matches_dir, limit=10)
            stats = compute_review_stats(matches)
            top_tags = stats.get("top_death_tags") or []
            formatted = [
                f"{item['tag']}({item['count']}次)"
                for item in top_tags[:3]
                if isinstance(item, dict) and item.get("tag") and int(item.get("count", 0)) >= 2
            ]
            if not formatted:
                formatted = [
                    f"{item['tag']}({item['count']}次)"
                    for item in top_tags[:2]
                    if isinstance(item, dict) and item.get("tag") and int(item.get("count", 0)) >= 1
                ]
            self._pregame_advisor.set_recent_mistake_tags(formatted)
            self._session.set_recent_mistake_tags(formatted)
            if formatted:
                logger.info("Loaded recent recurring mistake tags: %s", "、".join(formatted))
        except Exception as exc:
            logger.debug("Skipping recent mistake tag summary: %s", exc)

    def reload_learning_goals(self, goals: list[str]) -> None:
        """Hot-reload learning goals across pre-game, in-game, archive, and overlay."""
        cleaned = [g.strip() for g in goals if g.strip()][:2]
        self._cfg.mindset.learning_goals = list(cleaned)
        self._pregame_advisor.set_learning_goals(cleaned)
        self._session.set_learning_goals(cleaned)
        self._archive.set_learning_goals(cleaned)
        self._overlay.set_learning_goals(cleaned)
        logger.info("Hot-reloaded learning goals: %s", cleaned)

    def start_background(self) -> threading.Thread:
        self._start_hotkey_listener()
        t = threading.Thread(target=self._run_loop, daemon=True, name="coach-loop")
        t.start()
        return t

    def trigger_manual(self) -> None:
        self._manual_event.set()

    def toggle_history_panel(self) -> None:
        self._overlay.toggle_history_panel()

    def stop(self) -> None:
        self._stop_event.set()
        if self._hotkey_listener is not None:
            try:
                self._hotkey_listener.stop()
            except Exception:
                pass
        self._cancel_pending_plan()
        self._cancel_pending_macro()
        self._cancel_pending_vision()
        self._archive.finish_match(end_reason="interrupted")
        self._pregame_advisor.close()
        self._matchup_stats.close()
        self._session.close()
        self._vision_session.close()
        self._collector.close()
        self._lcu.close()
        self._overlay.stop()

    def _cancel_pending_plan(self) -> None:
        with self._plan_lock:
            self._plan_gen += 1

    def _cancel_pending_macro(self) -> None:
        with self._macro_lock:
            self._macro_gen += 1
            old_pending = self._pending_macro
            self._pending_macro = None
        if old_pending is not None:
            _, _, old_screen, old_pre_death, _ = old_pending
            self._capturer.unpin_frame(old_screen)
            self._capturer.unpin_frame(old_pre_death)

    def _cancel_pending_vision(self) -> None:
        with self._vision_lock:
            self._vision_gen += 1
            old_pending = self._pending_vision
            self._pending_vision = None
        if old_pending is not None:
            _, _, old_screen, _ = old_pending
            self._capturer.unpin_frame(old_screen)

    def _dispatch_vision_analysis(
        self,
        *,
        snapshot: GameSnapshot,
        trigger_reason: str,
        screen_path: Path,
        is_manual: bool,
    ) -> None:
        if not self._cfg.agy.vision_enabled or not screen_path.exists():
            return
        self._capturer.pin_frame(screen_path)
        old_screen: Path | None = None
        with self._vision_lock:
            gen = self._vision_gen
            if self._vision_in_flight:
                if self._pending_vision is not None:
                    old_screen = self._pending_vision[2]
                self._pending_vision = (snapshot, trigger_reason, screen_path, is_manual)
                if old_screen is not None and old_screen != screen_path:
                    self._capturer.unpin_frame(old_screen)
                return
            self._vision_in_flight = True

        threading.Thread(
            target=self._run_vision_worker,
            args=(snapshot, trigger_reason, screen_path, is_manual, gen),
            daemon=True,
            name="vision-worker",
        ).start()

    def _run_vision_worker(
        self,
        snapshot: GameSnapshot,
        trigger_reason: str,
        screen_path: Path,
        is_manual: bool,
        gen: int,
    ) -> None:
        cur_snap = snapshot
        cur_reason = trigger_reason
        cur_screen = screen_path
        cur_manual = is_manual
        cur_gen = gen
        try:
            while not self._stop_event.is_set():
                minimap_path: Path | None = None
                try:
                    if cur_screen.exists():
                        minimap_path = self._capturer.save_minimap_crop(cur_screen)
                        self._capturer.pin_frame(minimap_path)
                        game_time_str = format_game_time(cur_snap.game_time)
                        try:
                            vision = self._vision_session.analyze(
                                snapshot=cur_snap,
                                trigger_reason=cur_reason,
                                screen_path=cur_screen,
                                minimap_path=minimap_path,
                                is_manual=cur_manual,
                            )
                        except AgyAuthError as exc:
                            logger.error("Async vision auth error: %s", exc)
                            break
                        except Exception as exc:
                            logger.exception("Async vision analysis failed: %s", exc)
                            vision = None

                        with self._vision_lock:
                            gen_stale = cur_gen != self._vision_gen or not self._in_game

                        if not gen_stale and vision is not None:
                            stale_reason = ""
                            if not vision.raw_error and vision.should_notify and (
                                vision.next_minute_action or vision.missing_prediction
                            ):
                                latest_snap = self._get_latest_snap()
                                stale_reason = _check_vision_staleness(
                                    latest_snap,
                                    vision,
                                    is_manual=cur_manual,
                                    max_stale_sec=self._cfg.agy.vision_max_stale_sec,
                                )
                                if stale_reason:
                                    logger.info(
                                        "[%s] Suppressed stale vision analysis (%s, %.1fs): %s",
                                        game_time_str,
                                        stale_reason,
                                        vision.duration_sec,
                                        vision.next_minute_action,
                                    )
                                    vision.should_notify = False

                            self._archive.record_vision_analysis(
                                snapshot=cur_snap,
                                trigger_reason=cur_reason,
                                vision=vision,
                                screen_path=cur_screen,
                                is_manual=cur_manual,
                                stale_reason=stale_reason,
                            )

                            if vision.raw_error:
                                logger.warning("Async vision returned error: %s", vision.raw_error)
                            else:
                                logger.info(
                                    "[%s] Vision (notify=%s, urgency=%s, %.1fs): [%s] 1分钟后: %s | 敌方去向: %s | %s",
                                    game_time_str,
                                    vision.should_notify,
                                    vision.urgency,
                                    vision.duration_sec,
                                    vision.next_objective or "视野预判",
                                    vision.next_minute_action,
                                    vision.missing_prediction,
                                    vision.reason,
                                )
                                if vision.should_notify and (
                                    vision.next_minute_action or vision.missing_prediction
                                ):
                                    self._vision_session.mark_notified(
                                        vision.next_minute_action,
                                        vision.missing_prediction,
                                    )
                                    self._overlay.show_vision_analysis(vision, game_time_str)
                finally:
                    self._capturer.unpin_frame(cur_screen)
                    self._capturer.unpin_frame(minimap_path)

                with self._vision_lock:
                    pending = self._pending_vision
                    self._pending_vision = None
                    if (
                        pending is None
                        or cur_gen != self._vision_gen
                        or not self._in_game
                        or self._stop_event.is_set()
                    ):
                        if pending is not None:
                            self._capturer.unpin_frame(pending[2])
                        break
                    cur_snap, cur_reason, cur_screen, cur_manual = pending
        finally:
            with self._vision_lock:
                self._vision_in_flight = False

    def _dispatch_pregame_plan(self, draft: ChampSelectSnapshot, manual_now: bool) -> None:
        with self._plan_lock:
            if self._plan_in_flight and not manual_now:
                return
            self._plan_gen += 1
            gen = self._plan_gen
            self._plan_in_flight = True

        threading.Thread(
            target=self._run_pregame_plan_worker,
            args=(draft, manual_now, gen),
            daemon=True,
            name="bp-plan-worker",
        ).start()

    def _run_pregame_plan_worker(
        self,
        draft: ChampSelectSnapshot,
        manual_now: bool,
        gen: int,
    ) -> None:
        try:
            try:
                plan = self._pregame_advisor.generate_plan_from_draft(draft)
            except AgyAuthError as exc:
                logger.error("%s", exc)
                self._overlay.show_status(str(exc), duration_sec=10.0)
                return
            except Exception as exc:
                logger.exception("Pre-game tactical plan failed: %s", exc)
                return

            with self._plan_lock:
                stale = gen != self._plan_gen or self._stop_event.is_set()
            if stale:
                return

            if plan.raw_error:
                logger.warning("Pre-game plan error: %s", plan.raw_error)
                if manual_now:
                    self._overlay.show_status("局前战术生成失败，可按 F8 重试", duration_sec=5.0)
                return

            _log_pregame_plan(plan, draft.my_champion)
            self._archive.record_pregame_plan(
                plan,
                source="champ_select",
                champion=draft.my_champion,
                draft=draft,
            )
            self._session.set_pregame_plan(plan)
            self._vision_session.set_pregame_plan(plan)
            self._overlay.show_pregame_plan(plan, champion=draft.my_champion)
            threading.Thread(
                target=self._session.warm_session,
                daemon=True,
                name="ingame-warm",
            ).start()
            if self._cfg.agy.vision_enabled:
                threading.Thread(
                    target=self._vision_session.warm_session,
                    daemon=True,
                    name="vision-warm",
                ).start()
        finally:
            with self._plan_lock:
                if gen == self._plan_gen:
                    self._plan_in_flight = False

    def _dispatch_macro_analysis(
        self,
        *,
        snapshot: GameSnapshot,
        trigger: TriggerDecision,
        screen_path: Path | None,
        pre_death_path: Path | None,
        pre_death_ts: float | None,
    ) -> None:
        self._capturer.pin_frame(screen_path)
        self._capturer.pin_frame(pre_death_path)
        old_pending: tuple[GameSnapshot, TriggerDecision, Path | None, Path | None, float | None] | None = None
        with self._macro_lock:
            gen = self._macro_gen
            if self._macro_in_flight:
                old_pending = self._pending_macro
                self._pending_macro = (snapshot, trigger, screen_path, pre_death_path, pre_death_ts)
                if old_pending is not None:
                    _, _, old_screen, old_pre_death, _ = old_pending
                    if old_screen is not None and old_screen != screen_path:
                        self._capturer.unpin_frame(old_screen)
                    if old_pre_death is not None and old_pre_death != pre_death_path:
                        self._capturer.unpin_frame(old_pre_death)
                return
            self._macro_in_flight = True

        threading.Thread(
            target=self._run_macro_worker,
            args=(snapshot, trigger, screen_path, pre_death_path, pre_death_ts, gen),
            daemon=True,
            name="macro-worker",
        ).start()

    def _run_macro_worker(
        self,
        snapshot: GameSnapshot,
        trigger: TriggerDecision,
        screen_path: Path | None,
        pre_death_path: Path | None,
        pre_death_ts: float | None,
        gen: int,
    ) -> None:
        cur_snap = snapshot
        cur_trigger = trigger
        cur_screen = screen_path
        cur_pre_death = pre_death_path
        cur_pre_death_ts = pre_death_ts
        cur_gen = gen
        try:
            while not self._stop_event.is_set():
                try:
                    game_time_str = format_game_time(cur_snap.game_time)

                    # Fallback: if coach launched after Champ Select, generate full tactical briefing once at 0:15
                    if (
                        cur_trigger.is_opening
                        and self._cfg.pregame.fallback_briefing_in_game
                        and not self._session.has_pregame_plan()
                    ):
                        handled_fallback = False
                        try:
                            plan = self._pregame_advisor.generate_plan_from_live(
                                cur_snap,
                                lineup_profiles=self._in_game_lineup_profiles,
                            )
                            with self._macro_lock:
                                gen_stale = cur_gen != self._macro_gen or not self._in_game
                            if not gen_stale and not plan.raw_error and plan.role_identity:
                                _log_pregame_plan(plan, cur_snap.active_champion)
                                self._archive.record_pregame_plan(
                                    plan,
                                    source="live_opening",
                                    champion=cur_snap.active_champion,
                                    snapshot=cur_snap,
                                )
                                self._session.set_pregame_plan(plan)
                                self._vision_session.set_pregame_plan(plan)
                                self._overlay.show_pregame_plan(
                                    plan,
                                    champion=cur_snap.active_champion,
                                    duration_sec=32.0,
                                )
                                handled_fallback = True
                        except AgyAuthError as exc:
                            logger.error("%s", exc)
                            self._overlay.show_status(str(exc), duration_sec=10.0)
                            break
                        except Exception as exc:
                            logger.warning("Fallback opening briefing failed: %s", exc)

                        if handled_fallback:
                            continue

                    try:
                        coach_decision = self._session.analyze(
                            snapshot=cur_snap,
                            trigger_reason=cur_trigger.reason,
                            screen_path=cur_screen,
                            is_opening=cur_trigger.is_opening,
                            is_manual=cur_trigger.is_manual,
                            is_death=cur_trigger.is_death,
                        )
                    except AgyAuthError as exc:
                        logger.error("%s", exc)
                        self._overlay.show_status(str(exc), duration_sec=10.0)
                        break
                    except Exception as exc:
                        logger.exception("Failed during agy analysis: %s", exc)
                        coach_decision = None

                    with self._macro_lock:
                        gen_stale = cur_gen != self._macro_gen or not self._in_game

                    if not gen_stale and coach_decision is not None:
                        stale_reason = ""
                        if (
                            not coach_decision.raw_error
                            and coach_decision.should_notify
                            and coach_decision.direction
                        ):
                            latest_snap = self._get_latest_snap()
                            stale_reason = _check_decision_staleness(
                                cur_snap,
                                latest_snap,
                                coach_decision,
                                cur_trigger.reason,
                                is_manual=cur_trigger.is_manual,
                                max_auto_latency_sec=self._cfg.trigger.max_auto_latency_sec,
                            )
                            if stale_reason:
                                logger.info(
                                    "[%s] Suppressed stale decision (%s, %.1fs): %s",
                                    game_time_str,
                                    stale_reason,
                                    coach_decision.duration_sec,
                                    coach_decision.direction,
                                )
                                coach_decision.should_notify = False

                        self._archive.record_analysis(
                            snapshot=cur_snap,
                            trigger_reason=cur_trigger.reason,
                            decision=coach_decision,
                            screen_path=cur_screen,
                            is_opening=cur_trigger.is_opening,
                            is_manual=cur_trigger.is_manual,
                            is_death=cur_trigger.is_death,
                            pre_death_screen_path=cur_pre_death,
                            pre_death_game_time_sec=cur_pre_death_ts,
                            stale_reason=stale_reason,
                        )

                        if coach_decision.raw_error:
                            logger.warning("agy returned error: %s", coach_decision.raw_error)
                            if cur_trigger.is_manual:
                                self._overlay.show_status("分析超时或出错，请稍后重试", duration_sec=4.0)
                        else:
                            logger.info(
                                "[%s] Decision (notify=%s, urgency=%s, %.1fs): [%s] %s | %s%s",
                                game_time_str,
                                coach_decision.should_notify,
                                coach_decision.urgency,
                                coach_decision.duration_sec,
                                coach_decision.next_objective,
                                coach_decision.direction,
                                coach_decision.reason,
                                f" | 制胜:{coach_decision.win_condition}" if coach_decision.win_condition else "",
                            )
                            if coach_decision.should_notify and coach_decision.direction:
                                self._session.mark_notified(coach_decision.direction)
                                self._overlay.show_decision(coach_decision, game_time_str)
                finally:
                    self._capturer.unpin_frame(cur_screen)
                    self._capturer.unpin_frame(cur_pre_death)

                with self._macro_lock:
                    pending = self._pending_macro
                    self._pending_macro = None
                    if (
                        pending is None
                        or cur_gen != self._macro_gen
                        or not self._in_game
                        or self._stop_event.is_set()
                    ):
                        if pending is not None:
                            self._capturer.unpin_frame(pending[2])
                            self._capturer.unpin_frame(pending[3])
                        break
                    cur_snap, cur_trigger, cur_screen, cur_pre_death, cur_pre_death_ts = pending
        finally:
            with self._macro_lock:
                self._macro_in_flight = False

    def _start_hotkey_listener(self) -> None:
        hotkey_name = self._cfg.trigger.hotkey.strip()
        plan_hotkey_name = self._cfg.trigger.plan_hotkey.strip()
        if not hotkey_name and not plan_hotkey_name:
            return

        def _on_press(key: keyboard.Key | keyboard.KeyCode | None) -> None:
            if hotkey_name and _match_hotkey(key, hotkey_name):
                logger.info("Manual hotkey [%s] pressed.", hotkey_name.upper())
                self._manual_event.set()
            elif plan_hotkey_name and _match_hotkey(key, plan_hotkey_name):
                logger.info("History/tactical panel toggle hotkey [%s] pressed.", plan_hotkey_name.upper())
                self._overlay.toggle_history_panel()

        try:
            self._hotkey_listener = keyboard.Listener(on_press=_on_press)
            self._hotkey_listener.daemon = True
            self._hotkey_listener.start()
            logger.info(
                "Global hotkeys listening: analysis=[%s], tactical_plan=[%s].",
                hotkey_name.upper() if hotkey_name else "OFF",
                plan_hotkey_name.upper() if plan_hotkey_name else "OFF",
            )
        except Exception as exc:
            logger.warning("Could not start hotkey listener: %s", exc)

    def _reset_pregame_tracking(self) -> None:
        with self._pick_lock:
            self._pick_gen += 1
            self._pending_pick = None
        self._in_champ_select = False
        self._last_pick_fp = ""
        self._last_plan_fp = ""
        self._last_pick_ts = 0.0
        self._last_pick_pos = ""
        self._last_pick_turn = False
        self._last_locked_count = 0
        self._last_ban_count = 0
        self._ready_check_warmed = False
        self._pick_session_closed_for_stage2 = False

    def _record_pick_dispatch(self, draft: ChampSelectSnapshot, now: float) -> None:
        self._last_pick_fp = draft.pick_fingerprint()
        self._last_pick_ts = now
        self._last_pick_pos = draft.my_position
        self._last_pick_turn = draft.my_pick_in_progress
        self._last_locked_count = sum(
            1 for s in draft.ally_slots if s.locked and s.champion
        ) + sum(1 for s in draft.enemy_slots if s.locked and s.champion)
        self._last_ban_count = len(set(draft.ally_bans + draft.enemy_bans))

    def _dispatch_pick_recommendation(
        self,
        draft: ChampSelectSnapshot,
        manual_now: bool,
    ) -> None:
        with self._pick_lock:
            gen = self._pick_gen
            if self._pick_in_flight:
                self._pending_pick = (draft, manual_now)
                return
            self._pick_in_flight = True
            self._record_pick_dispatch(draft, time.monotonic())

        t = threading.Thread(
            target=self._run_pick_worker,
            args=(draft, manual_now, gen),
            daemon=True,
            name="bp-pick-worker",
        )
        t.start()

    def _run_pick_worker(
        self,
        draft: ChampSelectSnapshot,
        manual_now: bool,
        gen: int,
    ) -> None:
        cur_draft = draft
        cur_manual = manual_now
        cur_gen = gen
        try:
            while not self._stop_event.is_set():
                try:
                    advice = self._pregame_advisor.recommend_champions(cur_draft)
                except AgyAuthError as exc:
                    logger.error("%s", exc)
                    self._overlay.show_status(str(exc), duration_sec=10.0)
                    break
                except Exception as exc:
                    logger.exception("Pre-game hero recommendation failed: %s", exc)
                    advice = None

                with self._pick_lock:
                    stale = cur_gen != self._pick_gen or not self._in_champ_select

                if not stale and advice is not None:
                    if advice.raw_error:
                        logger.warning("Pre-game recommendation error: %s", advice.raw_error)
                        if cur_manual:
                            self._overlay.show_status("BP 推荐超时或失败，可按 F8 重试", duration_sec=5.0)
                    else:
                        _log_champ_picks(advice)
                        self._archive.record_champ_pick(cur_draft, advice)
                        if (
                            advice.recommendations
                            or advice.unfamiliar_recommendations
                            or advice.winrate_assessment
                            or advice.dodge_advice
                        ):
                            self._overlay.show_champ_picks(advice)

                with self._pick_lock:
                    pending = self._pending_pick
                    self._pending_pick = None
                    if (
                        pending is None
                        or cur_gen != self._pick_gen
                        or not self._in_champ_select
                        or self._stop_event.is_set()
                    ):
                        break
                    next_draft, next_manual = pending
                    if next_draft.my_pick_completed:
                        break
                    if not next_manual and next_draft.pick_fingerprint() == self._last_pick_fp:
                        break
                    self._record_pick_dispatch(next_draft, time.monotonic())
                    cur_draft = next_draft
                    cur_manual = next_manual
        finally:
            with self._pick_lock:
                self._pick_in_flight = False

    def _handle_pregame(self, manual_now: bool) -> None:
        draft = self._lcu.fetch_champ_select()
        if draft is None:
            phase = self._lcu.get_gameflow_phase()
            if phase in {"None", "Lobby", "Matchmaking"}:
                if self._last_plan_fp:
                    self._overlay.clear_pregame_plan()
                if self._in_champ_select:
                    self._overlay.hide()
                self._archive.finish_pregame_only(end_reason=f"phase:{phase}")
                self._cancel_pending_plan()
                self._reset_pregame_tracking()
                self._pregame_advisor.reset_pick_session()
            elif phase == "ReadyCheck":
                if not self._ready_check_warmed:
                    self._reset_pregame_tracking()
                    self._ready_check_warmed = True
                    threading.Thread(
                        target=self._pregame_advisor.warm_pick_session,
                        daemon=True,
                        name="bp-warm",
                    ).start()
            if manual_now:
                if not self._lcu.is_connected:
                    self._overlay.show_status(
                        "未连接到 LoL 客户端 (LCU)，请确认客户端已运行",
                        duration_sec=5.0,
                    )
                else:
                    self._overlay.show_status(
                        f"当前客户端状态：{phase or '大厅'}，进入选人或对局后将自动触发",
                        duration_sec=4.0,
                    )
            return

        self._in_champ_select = True
        if self._lcu.champ_map:
            self._matchup_stats.register_champ_map(self._lcu.champ_map)

        # Stage 1: Before locking in -> Role-Swap Analysis (PLANNING) & Proactive Hero Recommendation
        if not draft.my_pick_completed:
            fp = draft.pick_fingerprint()
            now = time.monotonic()
            has_context = bool(
                (draft.enemy_slots and any(s.champion for s in draft.enemy_slots))
                or any(s.champion or s.intent for s in draft.ally_slots)
                or draft.ally_bans
                or draft.enemy_bans
            )
            initial_trigger = self._last_pick_fp == "" and (
                draft.has_swap_analysis_context() or has_context
            )
            locked_count = sum(
                1 for s in draft.ally_slots if s.locked and s.champion
            ) + sum(1 for s in draft.enemy_slots if s.locked and s.champion)
            ban_count = len(set(draft.ally_bans + draft.enemy_bans))

            pos_changed = bool(self._last_pick_pos and draft.my_position != self._last_pick_pos)
            turn_started = draft.my_pick_in_progress and not self._last_pick_turn
            bans_ready = ban_count >= 6 and self._last_ban_count < 6
            picks_progressed = locked_count > self._last_locked_count
            elapsed = now - self._last_pick_ts

            should_recommend = manual_now or (
                fp != self._last_pick_fp
                and (
                    initial_trigger
                    or pos_changed
                    or turn_started
                    or (draft.my_pick_in_progress and elapsed >= 4.0)
                    or (
                        not draft.my_pick_in_progress
                        and (picks_progressed or (bans_ready and locked_count > 0))
                        and elapsed >= 8.0
                    )
                )
            )
            if should_recommend:
                self._dispatch_pick_recommendation(draft, manual_now)
            return

        # Pick completed: stop any pending pick recommendations and close warm pick session once
        if not self._pick_session_closed_for_stage2:
            self._pick_session_closed_for_stage2 = True
            with self._pick_lock:
                if self._pending_pick is not None:
                    self._pending_pick = None
                self._pick_gen += 1
            threading.Thread(
                target=self._pregame_advisor.reset_pick_session,
                daemon=True,
                name="bp-pick-close",
            ).start()

        # Stage 2: Finalized (or locked + manual F8) -> Full Tactical Briefing (async)
        if draft.is_finalized or manual_now:
            final_fp = draft.final_fingerprint()
            if manual_now or final_fp != self._last_plan_fp:
                self._last_plan_fp = final_fp
                self._dispatch_pregame_plan(draft, manual_now)

    def _run_loop(self) -> None:
        logger.info(
            "Waiting for LoL Champ Select (LCU) or live match (%s) ...",
            self._cfg.live_api.url,
        )
        self._overlay.show_status("LoL 宏观教练已就绪，监听选人阶段与对局中...", duration_sec=5.0)

        while not self._stop_event.is_set():
            try:
                self._run_loop_inner()
            except Exception as exc:
                logger.exception("Unexpected error in live coach loop; recovering: %s", exc)
                self._stop_event.wait(1.0)

    def _run_loop_inner(self) -> None:
        while not self._stop_event.is_set():
            manual_now = self._manual_event.is_set()
            if manual_now:
                self._manual_event.clear()

            snap = self._collector.fetch()
            self._set_latest_snap(snap)
            if snap is None:
                if self._in_game:
                    self._missed_polls += 1
                    if self._missed_polls >= 5:
                        logger.info("Match ended or client closed. Resetting session.")
                        fallback_result = ""
                        if self._cfg.pregame.enabled:
                            fallback_result = self._lcu.fetch_latest_match_result(
                                expected_champion=self._last_live_champion,
                            )
                        self._in_game = False
                        self._missed_polls = 0
                        self._last_pick_fp = ""
                        self._last_plan_fp = ""
                        self._last_live_champion = ""
                        self._in_game_lineup_profiles = None
                        self._cancel_pending_plan()
                        self._cancel_pending_macro()
                        self._cancel_pending_vision()
                        self._archive.finish_match(
                            end_reason="client_disconnected",
                            fallback_result=fallback_result,
                        )
                        self._refresh_recent_mistake_tags()
                        self._trigger.reset()
                        self._capturer.reset()
                        self._session.reset_match(keep_pregame_plan=False)
                        self._vision_session.reset_match(keep_pregame_plan=False)
                        self._overlay.clear_pregame_plan()
                        self._overlay.hide()
                    self._stop_event.wait(1.0)
                else:
                    if self._cfg.pregame.enabled:
                        self._handle_pregame(manual_now=manual_now)
                    wait_sec = (
                        min(1.0, self._cfg.pregame.poll_interval_sec)
                        if self._in_champ_select
                        else self._cfg.pregame.poll_interval_sec
                    )
                    self._stop_event.wait(wait_sec)
                continue

            self._missed_polls = 0
            if not self._in_game:
                # Guard against transient incomplete Live API snapshots during loading screen
                if (
                    (not snap.active_champion or snap.active_champion == "Unknown")
                    and snap.game_time < 30.0
                ):
                    self._stop_event.wait(self._cfg.trigger.poll_interval_sec)
                    continue

                self._reset_pregame_tracking()
                self._in_game = True
                self._last_live_champion = snap.active_champion
                self._pregame_advisor.reset_pick_session()
                self._refresh_recent_mistake_tags()
                self._trigger.reset()
                self._capturer.reset()
                # Preserve pre-game tactical plan and any pre-warmed 0-turn session before warming!
                self._cancel_pending_macro()
                self._cancel_pending_vision()
                self._session.reset_match(keep_pregame_plan=True)
                self._vision_session.reset_match(keep_pregame_plan=True)
                threading.Thread(
                    target=self._session.warm_session,
                    daemon=True,
                    name="ingame-warm",
                ).start()
                if self._cfg.agy.vision_enabled:
                    threading.Thread(
                        target=self._vision_session.warm_session,
                        daemon=True,
                        name="vision-warm",
                    ).start()
                self._in_game_lineup_profiles = None
                if self._cfg.pregame.enabled and self._cfg.pregame.analyze_teammates:
                    try:
                        self._in_game_lineup_profiles = self._lcu.fetch_in_game_lineup_profiles()
                    except Exception as exc:
                        logger.debug("Failed to fetch in-game lineup profiles via LCU: %s", exc)
                self._session.set_lineup_profiles(self._in_game_lineup_profiles)
                self._vision_session.set_lineup_profiles(self._in_game_lineup_profiles)
                self._archive.start_live_match(snap)
                if self._in_game_lineup_profiles:
                    self._archive.record_lineup_profiles(self._in_game_lineup_profiles)
                    logger.info(
                        "Loaded official 10-player recent SoloQ profiles (allies=%d, enemies=%d).",
                        len(self._in_game_lineup_profiles.get("allies", [])),
                        len(self._in_game_lineup_profiles.get("enemies", [])),
                    )
                logger.info(
                    "Match detected: %s (%s, %s, pregame_plan=%s)",
                    snap.active_champion,
                    snap.active_position or "?",
                    snap.game_mode,
                    self._session.has_pregame_plan(),
                )
                if not self._session.has_pregame_plan():
                    self._overlay.show_status(
                        f"已接入对局：{snap.active_champion} · 开局自动生成战术简报",
                        duration_sec=5.0,
                    )

            if (
                (not self._last_live_champion or self._last_live_champion == "Unknown")
                and snap.active_champion
                and snap.active_champion != "Unknown"
            ):
                self._last_live_champion = snap.active_champion
            self._archive.update_latest_snapshot(snap)

            if snap.game_ended:
                logger.info("GameEnd event received. Closing agy session.")
                self._in_game = False
                self._last_pick_fp = ""
                self._last_plan_fp = ""
                self._in_game_lineup_profiles = None
                self._cancel_pending_plan()
                self._cancel_pending_macro()
                self._cancel_pending_vision()
                self._archive.finish_match(end_reason="game_end", final_snapshot=snap)
                self._refresh_recent_mistake_tags()
                self._trigger.reset()
                self._capturer.reset()
                self._session.reset_match(keep_pregame_plan=False)
                self._vision_session.reset_match(keep_pregame_plan=False)
                self._overlay.clear_pregame_plan()
                self._overlay.hide()
                self._stop_event.wait(3.0)
                continue

            decision_trigger = self._trigger.evaluate(snap, manual_requested=manual_now)
            if not snap.active_is_dead and not decision_trigger.is_death:
                self._capturer.maybe_buffer_frame(snap.game_time)

            if decision_trigger.should_analyze:
                game_time_str = format_game_time(snap.game_time)
                logger.info("[%s] Triggered: %s", game_time_str, decision_trigger.reason)

                if decision_trigger.is_manual and self._cfg.overlay.show_manual_thinking:
                    self._overlay.show_status("正在分析下一步宏观节奏...", duration_sec=6.0)

                # Capture full-screen frame for post-match review & async vision analysis
                pre_death_path: Path | None = None
                pre_death_ts: float | None = None
                if decision_trigger.is_death:
                    pre_death_path, pre_death_ts = self._capturer.save_pre_death_frame(snap.game_time)
                screen_path = self._capturer.capture_for_analysis(
                    game_time_sec=snap.game_time,
                    force=decision_trigger.is_manual,
                )
                is_fallback_opening = (
                    decision_trigger.is_opening
                    and self._cfg.pregame.fallback_briefing_in_game
                    and not self._session.has_pregame_plan()
                )
                if screen_path is not None and self._cfg.agy.vision_enabled and not is_fallback_opening:
                    self._dispatch_vision_analysis(
                        snapshot=snap,
                        trigger_reason=decision_trigger.reason,
                        screen_path=screen_path,
                        is_manual=decision_trigger.is_manual,
                    )
                self._dispatch_macro_analysis(
                    snapshot=snap,
                    trigger=decision_trigger,
                    screen_path=screen_path,
                    pre_death_path=pre_death_path,
                    pre_death_ts=pre_death_ts,
                )

            self._stop_event.wait(self._cfg.trigger.poll_interval_sec)


def _sample_mock_champ_select(finalized: bool = False) -> ChampSelectSnapshot:
    champ_map = {
        266: "亚托克斯",
        234: "佛耶戈",
        103: "阿狸",
        145: "卡莎",
        111: "诺提勒斯",
        58: "雷克顿",
        64: "李青",
        61: "奥莉安娜",
        222: "金克丝",
        412: "锤石",
        134: "辛德拉",
        517: "塞拉斯",
        7: "乐芙兰",
        157: "亚索",
    }
    raw: dict[str, Any] = {
        "localPlayerCellId": 2,
        "timer": {"phase": "FINALIZATION" if finalized else "BAN_PICK"},
        "bans": {"myTeamBans": [157, 7], "theirTeamBans": [517]},
        "myTeam": [
            {
                "cellId": 0,
                "assignedPosition": "top",
                "championId": 266,
                "championPickIntent": 0,
                "nameVisibilityType": "HIDDEN",
                "puuid": "",
                "isAutofilled": False,
            },
            {
                "cellId": 1,
                "assignedPosition": "jungle",
                "championId": 234,
                "championPickIntent": 0,
                "nameVisibilityType": "VISIBLE",
                "puuid": "duo-jg-puuid",
                "isAutofilled": True,
            },
            {
                "cellId": 2,
                "assignedPosition": "middle",
                "championId": 103 if finalized else 0,
                "championPickIntent": 103,
                "nameVisibilityType": "VISIBLE",
                "puuid": "local-mid-puuid",
                "isAutofilled": False,
            },
            {
                "cellId": 3,
                "assignedPosition": "bottom",
                "championId": 145 if finalized else 0,
                "championPickIntent": 145,
                "nameVisibilityType": "HIDDEN",
                "puuid": "",
                "isAutofilled": False,
            },
            {
                "cellId": 4,
                "assignedPosition": "utility",
                "championId": 111,
                "championPickIntent": 0,
                "nameVisibilityType": "HIDDEN",
                "puuid": "",
                "isAutofilled": True,
            },
        ],
        "theirTeam": [
            {"cellId": 5, "assignedPosition": "top", "championId": 58, "championPickIntent": 0},
            {"cellId": 6, "assignedPosition": "jungle", "championId": 64, "championPickIntent": 0},
            {"cellId": 7, "assignedPosition": "middle", "championId": 61, "championPickIntent": 0},
            {"cellId": 8, "assignedPosition": "bottom", "championId": 222 if finalized else 0, "championPickIntent": 0},
            {"cellId": 9, "assignedPosition": "utility", "championId": 412 if finalized else 0, "championPickIntent": 0},
        ],
        "actions": [
            [
                {"type": "pick", "actorCellId": 0, "championId": 266, "completed": True, "isInProgress": False},
                {"type": "pick", "actorCellId": 1, "championId": 234, "completed": True, "isInProgress": False},
                {"type": "pick", "actorCellId": 4, "championId": 111, "completed": True, "isInProgress": False},
                {"type": "pick", "actorCellId": 5, "championId": 58, "completed": True, "isInProgress": False},
                {"type": "pick", "actorCellId": 6, "championId": 64, "completed": True, "isInProgress": False},
                {"type": "pick", "actorCellId": 7, "championId": 61, "completed": True, "isInProgress": False},
                {
                    "type": "pick",
                    "actorCellId": 2,
                    "championId": 103 if finalized else 0,
                    "completed": finalized,
                    "isInProgress": not finalized,
                },
            ]
        ],
    }
    mock_profiles = {
        "local-mid-puuid": PlayerProfile(
            puuid="local-mid-puuid",
            recent_positions=[PositionStat("middle", 7, 5), PositionStat("jungle", 3, 2)],
            recent_champions=[
                ChampionStat("阿狸", 5, 4, kills=35, deaths=12, assists=40),
                ChampionStat("辛德拉", 3, 2, kills=20, deaths=9, assists=21),
                ChampionStat("李青", 2, 1, kills=11, deaths=8, assists=17),
            ],
            champion_stats={
                "阿狸": ChampionStat("阿狸", 5, 4, kills=35, deaths=12, assists=40),
                "辛德拉": ChampionStat("辛德拉", 3, 2, kills=20, deaths=9, assists=21),
                "李青": ChampionStat("李青", 2, 1, kills=11, deaths=8, assists=17),
            },
            recent_games=10,
            recent_wins=7,
            recent_kills=66,
            recent_deaths=29,
            recent_assists=78,
            streak_type="win",
            streak_count=3,
        ),
        "duo-jg-puuid": PlayerProfile(
            puuid="duo-jg-puuid",
            recent_positions=[PositionStat("middle", 7, 5), PositionStat("top", 3, 1)],
            recent_champions=[
                ChampionStat("奥莉安娜", 5, 4, kills=28, deaths=11, assists=42),
                ChampionStat("辛德拉", 3, 2, kills=18, deaths=10, assists=19),
            ],
            champion_stats={
                "奥莉安娜": ChampionStat("奥莉安娜", 5, 4, kills=28, deaths=11, assists=42),
                "辛德拉": ChampionStat("辛德拉", 3, 2, kills=18, deaths=10, assists=19),
            },
            recent_games=10,
            recent_wins=6,
            recent_kills=52,
            recent_deaths=30,
            recent_assists=71,
            streak_type="loss",
            streak_count=2,
        ),
    }
    return parse_champ_select_session(
        raw_session=raw,
        champ_map=champ_map,
        preferred_pool=["阿狸", "辛德拉", "奥莉安娜", "岩雀"],
        recent_pool=["阿狸", "辛德拉", "维克托"],
        profiles=mock_profiles,
        local_puuid="local-mid-puuid",
    )


def _sample_mock_raw_game_data() -> dict[str, Any]:
    """Realistic 12:20 mid-game payload matching Riot Live Client Data API format."""
    return {
        "activePlayer": {
            "riotId": "MePlayer#CN1",
            "riotIdGameName": "MePlayer",
            "level": 10,
            "currentGold": 1150,
            "championStats": {"currentHealth": 1180.0, "maxHealth": 1420.0},
        },
        "allPlayers": [
            {
                "riotId": "TopAlly#CN1",
                "championName": "Aatrox",
                "team": "ORDER",
                "position": "TOP",
                "level": 10,
                "isDead": False,
                "respawnTimer": 0.0,
                "scores": {"kills": 2, "deaths": 1, "assists": 1, "creepScore": 98, "wardScore": 8.0},
                "items": [{"displayName": "Sundered Sky", "price": 3100, "count": 1}],
                "summonerSpells": {"summonerSpellOne": {"displayName": "Flash"}, "summonerSpellTwo": {"displayName": "Teleport"}},
            },
            {
                "riotId": "JgAlly#CN1",
                "championName": "Viego",
                "team": "ORDER",
                "position": "JUNGLE",
                "level": 9,
                "isDead": False,
                "respawnTimer": 0.0,
                "scores": {"kills": 3, "deaths": 1, "assists": 4, "creepScore": 84, "wardScore": 11.0},
                "items": [{"displayName": "Kraken Slayer", "price": 3100, "count": 1}],
                "summonerSpells": {"summonerSpellOne": {"displayName": "Flash"}, "summonerSpellTwo": {"displayName": "Smite"}},
            },
            {
                "riotId": "MePlayer#CN1",
                "championName": "Ahri",
                "team": "ORDER",
                "position": "MIDDLE",
                "level": 10,
                "isDead": False,
                "respawnTimer": 0.0,
                "scores": {"kills": 4, "deaths": 1, "assists": 2, "creepScore": 106, "wardScore": 10.0},
                "items": [{"displayName": "Malignance", "price": 2700, "count": 1}],
                "summonerSpells": {"summonerSpellOne": {"displayName": "Flash"}, "summonerSpellTwo": {"displayName": "Ignite"}},
            },
            {
                "riotId": "AdcAlly#CN1",
                "championName": "Kai'Sa",
                "team": "ORDER",
                "position": "BOTTOM",
                "level": 8,
                "isDead": False,
                "respawnTimer": 0.0,
                "scores": {"kills": 2, "deaths": 2, "assists": 3, "creepScore": 96, "wardScore": 7.0},
                "items": [{"displayName": "Statikk Shiv", "price": 2700, "count": 1}],
                "summonerSpells": {"summonerSpellOne": {"displayName": "Flash"}, "summonerSpellTwo": {"displayName": "Barrier"}},
            },
            {
                "riotId": "SupAlly#CN1",
                "championName": "Nautilus",
                "team": "ORDER",
                "position": "UTILITY",
                "level": 7,
                "isDead": False,
                "respawnTimer": 0.0,
                "scores": {"kills": 0, "deaths": 2, "assists": 6, "creepScore": 18, "wardScore": 24.0},
                "items": [],
                "summonerSpells": {"summonerSpellOne": {"displayName": "Flash"}, "summonerSpellTwo": {"displayName": "Ignite"}},
            },
            {
                "riotId": "TopEnemy#CN1",
                "championName": "Renekton",
                "team": "CHAOS",
                "position": "TOP",
                "level": 9,
                "isDead": False,
                "respawnTimer": 0.0,
                "scores": {"kills": 1, "deaths": 2, "assists": 1, "creepScore": 92, "wardScore": 6.0},
                "items": [{"displayName": "Eclipse", "price": 2900, "count": 1}],
                "summonerSpells": {"summonerSpellOne": {"displayName": "Flash"}, "summonerSpellTwo": {"displayName": "Teleport"}},
            },
            {
                "riotId": "JgEnemy#CN1",
                "championName": "Lee Sin",
                "team": "CHAOS",
                "position": "JUNGLE",
                "level": 9,
                "isDead": False,
                "respawnTimer": 0.0,
                "scores": {"kills": 2, "deaths": 2, "assists": 3, "creepScore": 78, "wardScore": 12.0},
                "items": [{"displayName": "Eclipse", "price": 2900, "count": 1}],
                "summonerSpells": {"summonerSpellOne": {"displayName": "Flash"}, "summonerSpellTwo": {"displayName": "Smite"}},
            },
            {
                "riotId": "MidEnemy#CN1",
                "championName": "Orianna",
                "team": "CHAOS",
                "position": "MIDDLE",
                "level": 9,
                "isDead": False,
                "respawnTimer": 0.0,
                "scores": {"kills": 1, "deaths": 3, "assists": 2, "creepScore": 95, "wardScore": 9.0},
                "items": [{"displayName": "Archangel's Staff", "price": 2900, "count": 1}],
                "summonerSpells": {"summonerSpellOne": {"displayName": "Flash"}, "summonerSpellTwo": {"displayName": "Teleport"}},
            },
            {
                "riotId": "AdcEnemy#CN1",
                "championName": "Jinx",
                "team": "CHAOS",
                "position": "BOTTOM",
                "level": 8,
                "isDead": False,
                "respawnTimer": 0.0,
                "scores": {"kills": 3, "deaths": 2, "assists": 1, "creepScore": 102, "wardScore": 7.0},
                "items": [{"displayName": "Yun Tal Wildarrows", "price": 3000, "count": 1}],
                "summonerSpells": {"summonerSpellOne": {"displayName": "Flash"}, "summonerSpellTwo": {"displayName": "Barrier"}},
            },
            {
                "riotId": "SupEnemy#CN1",
                "championName": "Thresh",
                "team": "CHAOS",
                "position": "UTILITY",
                "level": 7,
                "isDead": True,
                "respawnTimer": 19.0,
                "scores": {"kills": 0, "deaths": 2, "assists": 4, "creepScore": 16, "wardScore": 21.0},
                "items": [],
                "summonerSpells": {"summonerSpellOne": {"displayName": "Flash"}, "summonerSpellTwo": {"displayName": "Ignite"}},
            },
        ],
        "events": {
            "Events": [
                {"EventID": 1, "EventName": "GameStart", "EventTime": 0.0},
                {"EventID": 2, "EventName": "DragonKill", "EventTime": 480.0, "DragonType": "Infernal", "KillerName": "JgAlly"},
                {"EventID": 3, "EventName": "ChampionKill", "EventTime": 728.0, "KillerName": "AdcAlly", "VictimName": "SupEnemy"},
            ]
        },
        "gameData": {"gameMode": "CLASSIC", "gameTime": 740.0, "mapName": "Map11"},
    }


def _cmd_run(cfg: AppConfig, watch_stdin: bool = False) -> int:
    def _save_pregame_pos(x: int, y: int) -> None:
        try:
            save_config_updates(cfg, {"pregame_x": x, "pregame_y": y})
        except Exception as exc:
            logger.debug("Could not save pregame overlay position (%d, %d): %s", x, y, exc)

    overlay = ClickThroughOverlay(
        cfg.overlay,
        plan_hotkey=cfg.trigger.plan_hotkey,
        learning_goals=cfg.mindset.learning_goals,
        on_pregame_position_change=_save_pregame_pos,
    )
    runner = LiveCoachRunner(cfg, overlay)

    def _handle_sigint(_sig: int, _frame: Any) -> None:
        logger.info("Shutting down...")
        runner.stop()

    signal.signal(signal.SIGINT, _handle_sigint)

    if watch_stdin:
        def _watch_stdin_commands() -> None:
            try:
                for raw in sys.stdin:
                    cmd = raw.strip().lower()
                    if cmd == "stop":
                        logger.info("Received stop command from Web UI.")
                        runner.stop()
                        return
                    if cmd == "analyze":
                        logger.info("Received manual analyze command from Web UI.")
                        runner.trigger_manual()
                    elif cmd == "toggle_panel":
                        logger.info("Received toggle panel command from Web UI.")
                        runner.toggle_history_panel()
                    elif cmd == "reload_goals":
                        logger.info("Received reload_goals command from Web UI.")
                        try:
                            fresh = load_config(cfg.config_path)
                            runner.reload_learning_goals(fresh.mindset.learning_goals)
                        except Exception as exc:
                            logger.warning("Failed to hot-reload learning goals: %s", exc)
            except Exception as exc:
                logger.debug("stdin watcher ended: %s", exc)
            finally:
                # Parent closed stdin -> shut down cleanly so no orphan coach stays alive
                runner.stop()

        threading.Thread(target=_watch_stdin_commands, daemon=True, name="stdin-cmd-watcher").start()

    runner.start_background()
    try:
        overlay.run_mainloop()
    finally:
        runner.stop()
    return 0


def _cmd_calibrate(cfg: AppConfig) -> int:
    out_dir = cfg.root_dir / "runtime"
    preview, size = capture_screen_preview(cfg.display, cfg.capture, out_dir)
    print(f"已生成全屏截图预览: {preview} (分辨率 {size[0]}x{size[1]})")
    print(f"当前显示器序号: monitor_index={cfg.display.monitor_index}")
    print("如截取的不是游戏所在屏幕，请在 config/settings.toml 的 [display] 中修改 monitor_index。")
    return 0


def _cmd_preview_overlay(cfg: AppConfig, seconds: float) -> int:
    overlay = ClickThroughOverlay(cfg.overlay, plan_hotkey=cfg.trigger.plan_hotkey)

    def _feed_samples() -> None:
        step = max(3.5, seconds / 4.0)
        overlay.show_champ_picks(
            ChampPickAdvice(
                draft_summary="我方已有剑魔+佛耶戈+泰坦，缺稳定AP先手与游走节奏",
                swap_suggestion="可与打野换位：打野双排队友主玩中单且被补位，你次玩打野胜率60%",
                teammate_notes="打野(佛耶戈低熟练/补位)，辅助匿名但被官方标记补位",
                win_probability=48,
                winrate_assessment="选对AP中单可拉回均势，打野补位是主要风险",
                dodge_advice="建议正常对局：若成功换位或补足AP控制则有胜算",
                recommendations=[
                    ChampRecommendation("阿狸", "配泰坦/佛耶戈秒人极强，打发条有推线游走权"),
                    ChampRecommendation("辛德拉", "补足高爆发AP，中后期稳定先手压制金克丝"),
                    ChampRecommendation("岩雀", "完美封锁盲僧鳄鱼突进，半图支援打小龙"),
                ],
                duration_sec=2.3,
            ),
            duration_sec=step,
        )
        time.sleep(step)

        overlay.show_pregame_plan(
            PreGamePlan(
                role_identity="中期节奏发动机与二次抓单手（配合泰坦/佛耶戈控图）",
                win_condition="中野辅抓单滚雪球控小龙，掐断发条+金克丝拉扯团战",
                win_probability=52,
                winrate_assessment="中野联动抓单强，团战容错高于敌方无位移双C",
                dodge_advice="建议正常对局：中辅联动抓单优势明显",
                skill_tips="W加速走位骗发条Q，E闪/R接近贴脸保命中；始终留一段R防盲僧踢回与鳄鱼闪W",
                early_game="抢2级线权压发条，6级后优先帮佛耶戈控第一波巢虫与河道蟹",
                mid_game="下路换线后转边线单带，利用大招机动性先推线再靠中控二三条小龙",
                late_game="围绕大龙区做绕后视野，先手魅惑逼金克丝闪现或直接秒C",
                teamfight_plan="等泰坦/剑魔吃掉第一波发条大招后再侧翼进场，盯紧金克丝与发条，防盲僧R踢回",
                compact_memory="中期节奏抓单核，抢线帮打野控资源，团战侧翼盯金克丝。",
                duration_sec=2.9,
            ),
            champion="阿狸",
            duration_sec=step,
        )
        time.sleep(step)

        overlay.show_decision(
            CoachDecision(
                should_notify=True,
                urgency="medium",
                direction="先推中线再靠上河道，配合打野抢第一波巢虫",
                reason="发条刚回家补给，中路有线权且敌方打野在下路露头",
                next_objective="巢虫 0:35",
                win_condition="抢中线权联动佛耶戈控巢虫滚雪球",
                duration_sec=1.9,
            ),
            "05:25",
        )
        time.sleep(1.5)

        overlay.show_decision(
            CoachDecision(
                should_notify=True,
                urgency="high",
                direction="中线推完立刻抢小龙河道视野，别去上路",
                reason="小龙40秒刷新，敌方打野上路露头且敌辅助阵亡",
                next_objective="小龙 0:40",
                win_condition="控小龙听牌团战先手秒金克丝",
                duration_sec=2.1,
            ),
            "12:20",
        )
        time.sleep(step)

        overlay.toggle_history_panel()
        time.sleep(step + 1.5)
        overlay.stop()

    print(
        f"正在屏幕坐标 ({cfg.overlay.x}, {cfg.overlay.y}) 依次预览「BP推荐 -> 局前战术 -> 局中文字条 -> 本局战报/历史列表」（约 {seconds:.0f}s）..."
    )
    threading.Thread(target=_feed_samples, daemon=True).start()
    overlay.run_mainloop()
    return 0


def _cmd_mock_pregame(cfg: AppConfig, stage: str, use_agy: bool, show_overlay: bool) -> int:
    matchup_stats = MatchupStatsProvider(
        enabled=cfg.pregame.matchup_stats_enabled,
        tier=cfg.pregame.matchup_stats_tier,
        timeout_sec=cfg.pregame.matchup_stats_timeout_sec,
        proxy=cfg.agy.https_proxy or cfg.agy.http_proxy,
        cache_dir=cfg.root_dir / "runtime",
    )
    advisor = AgyPreGameAdvisor(cfg.agy, cwd=cfg.root_dir, matchup_stats=matchup_stats)
    pick_advice: ChampPickAdvice | None = None
    plan: PreGamePlan | None = None

    if stage in {"pick", "both"}:
        draft_pick = _sample_mock_champ_select(finalized=False)
        if use_agy:
            try:
                pick_advice = advisor.recommend_champions(draft_pick)
            except AgyAuthError as exc:
                print(f"[错误] {exc}", file=sys.stderr)
                return 2
            if pick_advice.raw_error:
                print(f"[agy BP推荐错误] {pick_advice.raw_error}", file=sys.stderr)
                return 1
        else:
            pick_advice = ChampPickAdvice(
                draft_summary="我方缺稳定AP输出与先手跟进，敌方中野前期偏强势",
                swap_suggestion="建议考虑与打野换位：双排打野主玩中单且本局补位，你次玩打野",
                teammate_notes="打野佛耶戈低熟练(1.8万)且补位；辅助匿名但有官方补位标记",
                win_probability=44,
                winrate_assessment="打野补位低熟练且己方缺AP，若不换位前期偏劣",
                dodge_advice="可考虑秒退：双排补位若未换位置且敌方中野强势",
                recommendations=[
                    ChampRecommendation("阿狸", "配泰坦佛耶戈抓单强，6级防盲僧抓人很稳"),
                    ChampRecommendation("辛德拉", "高爆发AP补足伤害，中后期压制敌方后排"),
                    ChampRecommendation("岩雀", "E技能天克盲僧鳄鱼突进，大招控龙极强"),
                ],
            )
        print(f"=== 局前 BP 推荐（{pick_advice.duration_sec:.1f}s）===")
        print(f"阵容缺口：{pick_advice.draft_summary}")
        if pick_advice.win_probability is not None or pick_advice.winrate_assessment:
            prob_str = f"{pick_advice.win_probability}% · " if pick_advice.win_probability is not None else ""
            print(f"胜算评估：{prob_str}{pick_advice.winrate_assessment}")
        if pick_advice.dodge_advice:
            print(f"秒退建议：{pick_advice.dodge_advice}")
        if pick_advice.swap_suggestion:
            print(f"换位建议：{pick_advice.swap_suggestion}")
        if pick_advice.teammate_notes:
            print(f"队友画像：{pick_advice.teammate_notes}")
        for idx, rec in enumerate(pick_advice.recommendations, 1):
            print(f"  {idx}. {rec.champion} — {rec.reason}")

    if stage in {"plan", "both"}:
        draft_final = _sample_mock_champ_select(finalized=True)
        if use_agy:
            try:
                plan = advisor.generate_plan_from_draft(draft_final)
            except AgyAuthError as exc:
                print(f"[错误] {exc}", file=sys.stderr)
                return 2
            if plan.raw_error:
                print(f"[agy 局前战术错误] {plan.raw_error}", file=sys.stderr)
                return 1
        else:
            plan = PreGamePlan(
                role_identity="中期节奏发动机与侧翼抓单核心（配合佛耶戈+泰坦联动）",
                win_condition="中野辅抓单滚雪球控小龙，掐断发条+金克丝拉扯团战",
                win_probability=51,
                winrate_assessment="我方前排控制足，阿狸+泰坦抓单容错高于敌方双C",
                dodge_advice="建议正常对局：阵容均衡且己方开团抓单链路清晰",
                skill_tips="W加速拉扯打AQ换血，R贴脸起手提E命中率；团战至少捏一段R防盲僧踢回",
                early_game="抢中路线权压发条，6级后游走上下帮打野控巢虫与第一条小龙",
                mid_game="换线后推边线转中路先手抓单，帮辅助抢二三条小龙河道视野",
                late_game="围绕大龙做侧翼视野，逼团前先手魅惑消耗或秒掉敌方无位移双C",
                teamfight_plan="等泰坦/剑魔先手吸收发条大招后再R进场，优先集火金克丝/发条，留R防盲僧踢回",
                compact_memory="阿狸中期节奏抓单核，抢线控资源，团战等前排吃控后侧翼秒双C。",
            )
        print(f"\n=== 局前战术简报（{draft_final.my_champion} · {plan.duration_sec:.1f}s）===")
        if plan.win_probability is not None or plan.winrate_assessment:
            prob_str = f"{plan.win_probability}% · " if plan.win_probability is not None else ""
            print(f"胜算评估：{prob_str}{plan.winrate_assessment}")
        if plan.dodge_advice:
            print(f"秒退建议：{plan.dodge_advice}")
        print(f"身份定位：{plan.role_identity}")
        if plan.win_condition:
            print(f"制胜条件：{plan.win_condition}")
        if plan.skill_tips:
            print(f"技能核心：{plan.skill_tips}")
        print(f"前期(0-14m)：{plan.early_game}")
        print(f"中期(14-25m)：{plan.mid_game}")
        print(f"后期(25m+)：{plan.late_game}")
        print(f"团战打法：{plan.teamfight_plan}")

    if not use_agy:
        print("\n（离线模式未调用真实 agy；加 `--use-agy` 可通过 127.0.0.1:7890 代理实测本地 agy CLI）")

    if show_overlay and (pick_advice or plan):
        overlay = ClickThroughOverlay(cfg.overlay, plan_hotkey=cfg.trigger.plan_hotkey)

        def _show() -> None:
            if pick_advice:
                overlay.show_champ_picks(pick_advice, duration_sec=5.5)
                time.sleep(5.5)
            if plan:
                overlay.show_pregame_plan(plan, champion="阿狸", duration_sec=7.0)
                time.sleep(7.0)
            overlay.stop()

        threading.Thread(target=_show, daemon=True).start()
        overlay.run_mainloop()
    return 0


def _cmd_mock(cfg: AppConfig, use_agy: bool, show_overlay: bool) -> int:
    snap = parse_all_game_data(_sample_mock_raw_game_data(), cfg.trigger)
    mock_img = generate_mock_screen(
        cfg.agy.frames_dir / "screen_mock_t0740.jpg",
        width=cfg.display.width,
        height=cfg.display.height,
    )
    print(f"已生成模拟全屏游戏截图: {mock_img} ({cfg.display.width}x{cfg.display.height})")
    print(f"模拟战况时间: {format_game_time(snap.game_time)} | 英雄: {snap.active_champion}")

    if use_agy:
        session = AgyCoachSession(cfg.agy, cwd=cfg.root_dir)
        try:
            decision = session.analyze(
                snapshot=snap,
                trigger_reason="小龙还有约40秒刷新，提前布局兵线与视野",
                screen_path=mock_img,
                is_manual=True,
            )
        except AgyAuthError as exc:
            print(f"[错误] {exc}", file=sys.stderr)
            return 2
        finally:
            session.close()

        if decision.raw_error:
            print(f"[agy 返回错误] {decision.raw_error}", file=sys.stderr)
            return 1
    else:
        decision = CoachDecision(
            should_notify=True,
            urgency="high",
            direction="推完中线立刻抢小龙河道视野，准备控龙",
            reason="小龙40秒刷新，敌打野在上路露头且敌辅助阵亡",
            next_objective="小龙 0:40",
            win_condition="控小龙听牌团战先手秒金克丝",
            duration_sec=0.0,
        )
        print("（离线模式未调用真实 agy；加 `--use-agy` 可通过 127.0.0.1:7890 代理端到端实测本地 agy CLI）")

    print(
        f"决策输出 => notify={decision.should_notify}, urgency={decision.urgency}, "
        f"tag=[{decision.next_objective}], direction={decision.direction} | reason={decision.reason}"
        + (f" | win_condition={decision.win_condition}" if decision.win_condition else "")
    )

    if show_overlay and decision.direction:
        overlay = ClickThroughOverlay(cfg.overlay)

        def _show_and_exit() -> None:
            overlay.show_decision(decision, format_game_time(snap.game_time))
            time.sleep(6.0)
            overlay.stop()

        threading.Thread(target=_show_and_exit, daemon=True).start()
        overlay.run_mainloop()
    return 0


def cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="lol-coach",
        description="Real-time LoL macro coach using LCU + Live Client API + minimap VLM via local agy CLI.",
    )
    parser.add_argument("--config", type=Path, default=None, help="Path to settings.toml")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")

    sub = parser.add_subparsers(dest="command")
    p_run = sub.add_parser("run", help="Run live coach (pre-game BP/plan + in-game macro bar)")
    p_run.add_argument("--watch-stdin", action="store_true", help=argparse.SUPPRESS)

    p_ui = sub.add_parser("ui", help="Launch local Web UI dashboard for match history & live coach control")
    p_ui.add_argument("--host", type=str, default=None, help="Bind host (default from settings.toml)")
    p_ui.add_argument("--port", type=int, default=None, help="Bind port (default from settings.toml)")
    p_ui.add_argument("--no-browser", action="store_true", help="Do not auto-open the browser")
    p_ui.add_argument(
        "--start-coach",
        action="store_true",
        help="Automatically start the live coach alongside the Web UI",
    )

    sub.add_parser("calibrate", help="Capture a full-screen preview to verify monitor selection")

    p_prev = sub.add_parser("preview-overlay", help="Preview pre-game cards & in-game overlay bar")
    p_prev.add_argument("--seconds", type=float, default=14.0, help="Total preview duration in seconds")

    p_mock = sub.add_parser("mock", help="Run an offline mid-game mock scenario")
    p_mock.add_argument("--use-agy", action="store_true", help="Call local agy CLI for real inference")
    p_mock.add_argument("--no-overlay", action="store_true", help="Skip overlay popup in mock mode")

    p_pre = sub.add_parser("mock-pregame", help="Run offline pre-game BP recommendation & tactical briefing")
    p_pre.add_argument(
        "--stage",
        choices=["pick", "plan", "both"],
        default="both",
        help="Which pre-game stage to simulate",
    )
    p_pre.add_argument("--use-agy", action="store_true", help="Call local agy CLI for real inference")
    p_pre.add_argument("--no-overlay", action="store_true", help="Skip overlay popup in mock mode")

    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    cmd = args.command or "run"
    _setup_logging(args.verbose, cfg, is_web_ui=(cmd == "ui"))
    if cmd == "run":
        return _cmd_run(cfg, watch_stdin=bool(getattr(args, "watch_stdin", False)))
    if cmd == "ui":
        from lol_coach.web_ui import run_web_ui

        return run_web_ui(
            cfg,
            host=args.host,
            port=args.port,
            open_browser=False if args.no_browser else None,
            auto_start_coach=bool(args.start_coach),
        )
    if cmd == "calibrate":
        return _cmd_calibrate(cfg)
    if cmd == "preview-overlay":
        return _cmd_preview_overlay(cfg, seconds=args.seconds)
    if cmd == "mock":
        return _cmd_mock(cfg, use_agy=args.use_agy, show_overlay=not args.no_overlay)
    if cmd == "mock-pregame":
        return _cmd_mock_pregame(
            cfg,
            stage=args.stage,
            use_agy=args.use_agy,
            show_overlay=not args.no_overlay,
        )
    return 1


def cli_ui(argv: list[str] | None = None) -> int:
    extra = list(argv) if argv is not None else sys.argv[1:]
    return cli(["ui", *extra])


if __name__ == "__main__":
    raise SystemExit(cli())
