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

from lol_coach.agy_bridge import AgyAuthError, AgyCoachSession, CoachDecision
from lol_coach.collector import (
    LiveClientCollector,
    format_game_time,
    parse_all_game_data,
)
from lol_coach.config import AppConfig, load_config
from lol_coach.overlay import ClickThroughOverlay
from lol_coach.trigger import EventTrigger
from lol_coach.vision import (
    MinimapCapturer,
    capture_calibration_preview,
    generate_mock_minimap,
)

logger = logging.getLogger("lol_coach")


def _setup_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def _match_hotkey(key: keyboard.Key | keyboard.KeyCode | None, target_name: str) -> bool:
    if key is None:
        return False
    target = target_name.strip().lower()
    if isinstance(key, keyboard.Key):
        return key.name.lower() == target
    if isinstance(key, keyboard.KeyCode) and key.char:
        return key.char.lower() == target
    return False


class LiveCoachRunner:
    """Background orchestrator: polls Live API, captures minimap, queries local agy, pushes to overlay."""

    def __init__(self, cfg: AppConfig, overlay: ClickThroughOverlay) -> None:
        self._cfg = cfg
        self._overlay = overlay
        self._stop_event = threading.Event()
        self._manual_event = threading.Event()
        self._collector = LiveClientCollector(cfg.live_api, cfg.trigger)
        self._trigger = EventTrigger(cfg.trigger)
        self._capturer = MinimapCapturer(cfg.display, cfg.minimap, cfg.agy.frames_dir)
        self._session = AgyCoachSession(cfg.agy, cwd=cfg.root_dir)
        self._hotkey_listener: keyboard.Listener | None = None

    def start_background(self) -> threading.Thread:
        self._start_hotkey_listener()
        t = threading.Thread(target=self._run_loop, daemon=True, name="coach-loop")
        t.start()
        return t

    def stop(self) -> None:
        self._stop_event.set()
        if self._hotkey_listener is not None:
            try:
                self._hotkey_listener.stop()
            except Exception:
                pass
        self._session.close()
        self._collector.close()
        self._overlay.stop()

    def _start_hotkey_listener(self) -> None:
        hotkey_name = self._cfg.trigger.hotkey
        if not hotkey_name:
            return

        def _on_press(key: keyboard.Key | keyboard.KeyCode | None) -> None:
            if _match_hotkey(key, hotkey_name):
                logger.info("Manual hotkey [%s] pressed.", hotkey_name.upper())
                self._manual_event.set()

        try:
            self._hotkey_listener = keyboard.Listener(on_press=_on_press)
            self._hotkey_listener.daemon = True
            self._hotkey_listener.start()
            logger.info("Global hotkey listening on [%s].", hotkey_name.upper())
        except Exception as exc:
            logger.warning("Could not start hotkey listener: %s", exc)

    def _run_loop(self) -> None:
        in_game = False
        missed_polls = 0
        logger.info("Waiting for League of Legends match on %s ...", self._cfg.live_api.url)
        self._overlay.show_status("LoL 宏观教练已就绪，等待进入对局...", duration_sec=5.0)

        while not self._stop_event.is_set():
            snap = self._collector.fetch()
            if snap is None:
                if in_game:
                    missed_polls += 1
                    if missed_polls >= 5:
                        logger.info("Match ended or client closed. Resetting session.")
                        in_game = False
                        missed_polls = 0
                        self._trigger.reset()
                        self._capturer.reset()
                        self._session.reset_match()
                        self._overlay.hide()
                self._stop_event.wait(2.0 if not in_game else 1.0)
                continue

            missed_polls = 0
            if not in_game:
                in_game = True
                self._trigger.reset()
                self._capturer.reset()
                self._session.reset_match()
                logger.info(
                    "Match detected: %s (%s, %s)",
                    snap.active_champion,
                    snap.active_position or "?",
                    snap.game_mode,
                )
                self._overlay.show_status(
                    f"已接入对局：{snap.active_champion} · 开局后自动分析",
                    duration_sec=5.0,
                )

            if snap.game_ended:
                logger.info("GameEnd event received. Closing agy session.")
                in_game = False
                self._trigger.reset()
                self._capturer.reset()
                self._session.reset_match()
                self._overlay.hide()
                self._stop_event.wait(3.0)
                continue

            # Sample background minimap frame so we can build a prev-vs-now pair on trigger
            self._capturer.sample_background_frame()

            manual_now = self._manual_event.is_set()
            if manual_now:
                self._manual_event.clear()

            decision_trigger = self._trigger.evaluate(snap, manual_requested=manual_now)
            if decision_trigger.should_analyze:
                game_time_str = format_game_time(snap.game_time)
                logger.info(
                    "[%s] Triggered: %s",
                    game_time_str,
                    decision_trigger.reason,
                )
                if decision_trigger.is_manual and self._cfg.overlay.show_manual_thinking:
                    self._overlay.show_status("正在结合小地图分析局势...", duration_sec=8.0)

                minimap_path = self._capturer.capture_for_analysis(
                    game_time_sec=snap.game_time,
                    force=decision_trigger.is_manual,
                )
                try:
                    coach_decision = self._session.analyze(
                        snapshot=snap,
                        trigger_reason=decision_trigger.reason,
                        minimap_path=minimap_path,
                        is_opening=decision_trigger.is_opening,
                        is_manual=decision_trigger.is_manual,
                    )
                except AgyAuthError as exc:
                    logger.error("%s", exc)
                    self._overlay.show_status(str(exc), duration_sec=10.0)
                    self._stop_event.wait(10.0)
                    continue
                except Exception as exc:
                    logger.exception("Failed during agy analysis: %s", exc)
                    continue

                if coach_decision.raw_error:
                    logger.warning("agy returned error: %s", coach_decision.raw_error)
                    if decision_trigger.is_manual:
                        self._overlay.show_status("分析超时或出错，请稍后重试", duration_sec=4.0)
                    continue

                logger.info(
                    "[%s] Decision (notify=%s, urgency=%s, %.1fs): [%s] %s | %s",
                    game_time_str,
                    coach_decision.should_notify,
                    coach_decision.urgency,
                    coach_decision.duration_sec,
                    coach_decision.next_objective,
                    coach_decision.direction,
                    coach_decision.reason,
                )
                if coach_decision.should_notify and coach_decision.direction:
                    self._overlay.show_decision(coach_decision, game_time_str)

            self._stop_event.wait(self._cfg.trigger.poll_interval_sec)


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


def _cmd_run(cfg: AppConfig) -> int:
    overlay = ClickThroughOverlay(cfg.overlay)
    runner = LiveCoachRunner(cfg, overlay)

    def _handle_sigint(_sig: int, _frame: Any) -> None:
        logger.info("Shutting down...")
        runner.stop()

    signal.signal(signal.SIGINT, _handle_sigint)
    runner.start_background()
    try:
        overlay.run_mainloop()
    finally:
        runner.stop()
    return 0


def _cmd_calibrate(cfg: AppConfig) -> int:
    out_dir = cfg.root_dir / "runtime"
    preview, crop = capture_calibration_preview(cfg.display, cfg.minimap, out_dir)
    print(f"已生成校准预览图: {preview}")
    print(f"已生成小地图裁剪图: {crop}")
    print(
        f"当前配置: left={cfg.minimap.left}, top={cfg.minimap.top}, "
        f"width={cfg.minimap.width}, height={cfg.minimap.height}"
    )
    print("如红框未精准框住小地图，请在 config/settings.toml 的 [minimap] 中微调后重跑此命令。")
    return 0


def _cmd_preview_overlay(cfg: AppConfig, seconds: float) -> int:
    overlay = ClickThroughOverlay(cfg.overlay)

    def _feed_samples() -> None:
        samples = [
            (
                CoachDecision(
                    should_notify=True,
                    urgency="high",
                    direction="中线推完立刻抢小龙河道视野，别去上路",
                    reason="小龙40秒刷新，敌方打野上路露头且敌辅助阵亡",
                    next_objective="小龙 0:40",
                    duration_sec=2.1,
                ),
                "12:20",
            ),
            (
                CoachDecision(
                    should_notify=True,
                    urgency="medium",
                    direction="先回城补真眼和法穿鞋，再接中路兵线",
                    reason="身上已有1150金币，大件刚成型先转化战力",
                    next_objective="回城整补",
                    duration_sec=1.8,
                ),
                "13:05",
            ),
            (
                CoachDecision(
                    should_notify=True,
                    urgency="low",
                    direction="稳住中线防敌方中野联动，等己方上单TP",
                    reason="当前无大资源，敌方中路有TP不要过深压线",
                    next_objective="发育过渡",
                    duration_sec=1.6,
                ),
                "14:10",
            ),
        ]
        per_sample = max(2.5, seconds / len(samples))
        for dec, t_str in samples:
            overlay.show_decision(dec, t_str)
            time.sleep(per_sample)
        overlay.stop()

    print(
        f"正在屏幕坐标 ({cfg.overlay.x}, {cfg.overlay.y}) 预览鼠标穿透文字条（持续 {seconds:.0f}s）..."
    )
    threading.Thread(target=_feed_samples, daemon=True).start()
    overlay.run_mainloop()
    return 0


def _cmd_mock(cfg: AppConfig, use_agy: bool, show_overlay: bool) -> int:
    snap = parse_all_game_data(_sample_mock_raw_game_data(), cfg.trigger)
    mock_img = generate_mock_minimap(cfg.agy.frames_dir / "minimap_mock_t0740.png")
    print(f"已生成模拟双帧小地图: {mock_img}")
    print(f"模拟战况时间: {format_game_time(snap.game_time)} | 英雄: {snap.active_champion}")

    if use_agy:
        session = AgyCoachSession(cfg.agy, cwd=cfg.root_dir)
        try:
            decision = session.analyze(
                snapshot=snap,
                trigger_reason="小龙还有约40秒刷新，提前布局兵线与视野",
                minimap_path=mock_img,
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
            duration_sec=0.0,
        )
        print("（离线模式未调用真实 agy；加 `--use-agy` 可端到端实测本地 agy CLI）")

    print(
        f"决策输出 => notify={decision.should_notify}, urgency={decision.urgency}, "
        f"tag=[{decision.next_objective}], direction={decision.direction} | reason={decision.reason}"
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
        description="Real-time LoL macro coach using Live Client API + minimap VLM via local agy CLI.",
    )
    parser.add_argument("--config", type=Path, default=None, help="Path to settings.toml")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")

    sub = parser.add_subparsers(dest="command")
    sub.add_parser("run", help="Run live coach with click-through overlay (default)")
    sub.add_parser("calibrate", help="Capture 1680x1050 screen with red minimap crop box")

    p_prev = sub.add_parser("preview-overlay", help="Preview the click-through overlay text bar")
    p_prev.add_argument("--seconds", type=float, default=10.0, help="Preview duration in seconds")

    p_mock = sub.add_parser("mock", help="Run an offline mid-game mock scenario")
    p_mock.add_argument("--use-agy", action="store_true", help="Call local agy CLI for real inference")
    p_mock.add_argument("--no-overlay", action="store_true", help="Skip overlay popup in mock mode")

    args = parser.parse_args(argv)
    _setup_logging(args.verbose)
    cfg = load_config(args.config)

    cmd = args.command or "run"
    if cmd == "run":
        return _cmd_run(cfg)
    if cmd == "calibrate":
        return _cmd_calibrate(cfg)
    if cmd == "preview-overlay":
        return _cmd_preview_overlay(cfg, seconds=args.seconds)
    if cmd == "mock":
        return _cmd_mock(cfg, use_agy=args.use_agy, show_overlay=not args.no_overlay)
    return 1


if __name__ == "__main__":
    raise SystemExit(cli())
