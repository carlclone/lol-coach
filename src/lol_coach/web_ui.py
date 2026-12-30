from __future__ import annotations

from collections import deque
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import mimetypes
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.parse import quote, unquote, urlparse
import webbrowser

from lol_coach.agy_bridge import (
    ChampPickAdvice,
    ChampRecommendation,
    CoachDecision,
    PreGamePlan,
)
from lol_coach.archive import (
    DEATH_CAUSE_TAGS,
    MatchArchiveManager,
    compute_review_stats,
    delete_archived_match,
    list_archived_matches,
    load_archived_match,
    resolve_archived_frame,
    resolve_match_dir,
    save_match_review,
)
from lol_coach.collector import parse_all_game_data
from lol_coach.config import AppConfig, list_available_agy_models, save_config_updates
from lol_coach.vision import generate_mock_screen

logger = logging.getLogger(__name__)

ASSETS_DIR = Path(__file__).resolve().parent / "web_assets"


def _now_hms() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _open_in_file_manager(path: Path) -> bool:
    """Open a local directory in the OS file explorer."""
    try:
        path.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(str(path))  # type: ignore[attr-defined]
            return True
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
            return True
        subprocess.Popen(["xdg-open", str(path)])
        return True
    except OSError as exc:
        logger.warning("Failed to open folder %s: %s", path, exc)
        return False


class CoachProcessController:
    """Manages starting, stopping, and signaling the live LoL coach subprocess."""

    def __init__(self, cfg: AppConfig) -> None:
        self._cfg = cfg
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._started_at: str = ""
        self._last_exit_code: int | None = None
        self._logs: deque[dict[str, str]] = deque(maxlen=200)

    def _append_log(self, text: str, level: str = "info") -> None:
        line = text.rstrip()
        if not line:
            return
        with self._lock:
            self._logs.append({"time": _now_hms(), "level": level, "text": line})

    def is_running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return {"ok": True, "already_running": True, "pid": self._proc.pid}

            cmd = [sys.executable, "-m", "lol_coach.main"]
            if self._cfg.config_path is not None:
                cmd.extend(["--config", str(self._cfg.config_path)])
            cmd.extend(["run", "--watch-stdin"])

            env = os.environ.copy()
            env["PYTHONUTF8"] = "1"
            env["PYTHONUNBUFFERED"] = "1"
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(self._cfg.root_dir),
                    env=env,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    creationflags=creationflags,
                )
            except OSError as exc:
                self._logs.append({"time": _now_hms(), "level": "error", "text": f"启动实时教练失败: {exc}"})
                return {"ok": False, "error": str(exc)}

            self._proc = proc
            self._started_at = _now_iso()
            self._last_exit_code = None
            self._logs.append(
                {
                    "time": _now_hms(),
                    "level": "system",
                    "text": f"实时教练已启动 (PID {proc.pid})，正在监听选人阶段与对局...",
                }
            )
            threading.Thread(
                target=self._pump_output,
                args=(proc,),
                daemon=True,
                name=f"coach-ui-pump-{proc.pid}",
            ).start()
            return {"ok": True, "already_running": False, "pid": proc.pid}

    def _pump_output(self, proc: subprocess.Popen[str]) -> None:
        if proc.stdout is not None:
            try:
                for raw in proc.stdout:
                    text = raw.rstrip()
                    if not text:
                        continue
                    lvl = "info"
                    if "[ERROR]" in text or "ERROR" in text[:25]:
                        lvl = "error"
                    elif "[WARNING]" in text or "WARNING" in text[:25]:
                        lvl = "warn"
                    self._append_log(text, level=lvl)
            except OSError:
                pass

        rc = proc.wait()
        with self._lock:
            self._last_exit_code = rc
            if self._proc is proc:
                self._proc = None
            self._logs.append(
                {
                    "time": _now_hms(),
                    "level": "system" if rc == 0 else "warn",
                    "text": f"实时教练已停止 (退出码 {rc})",
                }
            )

    def _send_command(self, command: str) -> bool:
        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None or proc.stdin is None or proc.stdin.closed:
                return False
            try:
                proc.stdin.write(command.strip() + "\n")
                proc.stdin.flush()
                return True
            except OSError:
                return False

    def trigger_analyze(self) -> dict[str, Any]:
        if self._send_command("analyze"):
            self._append_log("已从控制面板触发手动分析 (等同 F8)", level="system")
            return {"ok": True}
        return {"ok": False, "error": "实时教练未在运行中"}

    def toggle_overlay_panel(self) -> dict[str, Any]:
        if self._send_command("toggle_panel"):
            self._append_log("已从控制面板切换游戏内战报浮窗 (等同 F7)", level="system")
            return {"ok": True}
        return {"ok": False, "error": "实时教练未在运行中"}

    def reload_learning_goals(self) -> bool:
        if self._send_command("reload_goals"):
            self._append_log("已实时热更新学习目标到运行中的教练与游戏内浮窗", level="system")
            return True
        return False

    def stop(self, timeout_sec: float = 5.0) -> dict[str, Any]:
        with self._lock:
            proc = self._proc
        if proc is None or proc.poll() is not None:
            return {"ok": True, "already_stopped": True}

        self._append_log("正在安全停止实时教练并保存未完成对局...", level="system")
        self._send_command("stop")
        try:
            proc.wait(timeout=timeout_sec)
        except subprocess.TimeoutExpired:
            logger.warning("Live coach did not stop within %.1fs; terminating.", timeout_sec)
            try:
                proc.terminate()
                proc.wait(timeout=2.5)
            except subprocess.TimeoutExpired:
                proc.kill()
        with self._lock:
            self._last_exit_code = proc.returncode
            if self._proc is proc:
                self._proc = None
        return {"ok": True, "already_stopped": False}

    def status(self) -> dict[str, Any]:
        with self._lock:
            running = self._proc is not None and self._proc.poll() is None
            pid = self._proc.pid if running and self._proc is not None else None
            return {
                "running": running,
                "pid": pid,
                "started_at": self._started_at if running else "",
                "last_exit_code": self._last_exit_code,
                "logs": list(self._logs),
            }


def create_demo_match_archive(cfg: AppConfig) -> str:
    """Create a realistic demo archived match with BP, tactical plan, analyses, and screenshots."""
    from lol_coach.main import _sample_mock_champ_select, _sample_mock_raw_game_data

    mgr = MatchArchiveManager(
        cfg.archive,
        cfg.agy,
        learning_goals=cfg.mindset.learning_goals or ["压线前确认敌方打野位置", "落后时不强行1v2送头"],
    )

    # 1. BP Recommendation
    draft_pick = _sample_mock_champ_select(finalized=False)
    mgr.record_champ_pick(
        draft_pick,
        ChampPickAdvice(
            draft_summary="我方已有剑魔+佛耶戈+泰坦，缺稳定AP先手与游走支援节奏",
            win_probability=49,
            winrate_assessment="补足AP先手后阵容接近均势，需注意打野前期节奏",
            dodge_advice="建议正常对局：阵容开团与抓单链路完整",
            recommendations=[
                ChampRecommendation("阿狸", "配泰坦/佛耶戈秒人极强，打发条有推线游走权且6级防盲僧"),
                ChampRecommendation("辛德拉", "补足高爆发AP，中后期超远距离先手压制金克丝"),
                ChampRecommendation("岩雀", "E技能完美限制盲僧鳄鱼进场，大招封路控资源极强"),
            ],
            duration_sec=2.1,
        ),
    )

    # 2. Pre-game Tactical Briefing
    draft_final = _sample_mock_champ_select(finalized=True)
    mgr.record_pregame_plan(
        PreGamePlan(
            role_identity="中期节奏发动机与侧翼抓单核心（配合泰坦/佛耶戈控图）",
            win_condition="中野辅抓单滚雪球控小龙，掐断发条+金克丝拉扯团战",
            win_probability=52,
            winrate_assessment="我方开团抓单点多，中期节奏主动权高于敌方",
            dodge_advice="建议正常对局：双C输出环境较好，抓单容错高",
            skill_tips="W加速走位骗发条Q，R贴脸起手保E魅惑命中；团战始终捏住一段R防盲僧踢回与鳄鱼闪W",
            early_game="抢2级中路线权压发条补刀，6级后推线先靠上河道帮佛耶戈控第一波巢虫",
            mid_game="下路换线后转边线单带，利用大招机动性先推线再靠中抢二三条小龙河道视野",
            late_game="围绕大龙区做侧翼盲视野，先手魅惑逼金克丝闪现或直接秒掉无位移双C",
            teamfight_plan="等泰坦/剑魔吃掉第一波发条大招后再R侧翼切入，优先集火金克丝与发条，严防盲僧绕后回旋踢",
            compact_memory="阿狸中期节奏抓单核，抢线帮打野控资源，团战等前排吃控后侧翼盯金克丝。",
            duration_sec=2.8,
        ),
        source="champ_select",
        champion="阿狸",
        draft=draft_final,
    )

    # 3. Enter live match + 3 analyses with archived screenshots + 1 silent check
    raw_early = _sample_mock_raw_game_data()
    raw_early["gameData"]["gameTime"] = 325.0
    snap_early = parse_all_game_data(raw_early, cfg.trigger)
    mgr.start_live_match(snap_early)

    with tempfile.TemporaryDirectory(prefix="lol_coach_demo_") as tmp_dir:
        tmp_path = Path(tmp_dir)

        f1 = generate_mock_screen(
            tmp_path / "screen_t0325_demo.jpg",
            width=cfg.display.width,
            height=cfg.display.height,
        )
        mgr.record_analysis(
            snap_early,
            trigger_reason="虚空巢虫还有约35秒刷新，提前抢中路线权",
            decision=CoachDecision(
                should_notify=True,
                urgency="medium",
                direction="先推中线再靠上河道，配合佛耶戈抢第一波巢虫",
                reason="发条刚回家补泪滴，中路有线权且敌方打野在下路露头",
                next_objective="巢虫 0:35",
                win_condition="抢中线权联动佛耶戈控巢虫滚雪球",
                duration_sec=1.9,
            ),
            screen_path=f1,
            is_opening=True,
        )

        raw_mid = _sample_mock_raw_game_data()
        snap_mid = parse_all_game_data(raw_mid, cfg.trigger)
        f2 = generate_mock_screen(
            tmp_path / "screen_t0740_demo.jpg",
            width=cfg.display.width,
            height=cfg.display.height,
        )
        mgr.record_analysis(
            snap_mid,
            trigger_reason="小龙还有约40秒刷新，提前布局兵线与视野",
            decision=CoachDecision(
                should_notify=True,
                urgency="high",
                direction="中线推完立刻抢小龙河道视野，别去上路补线",
                reason="小龙40秒刷新，敌方盲僧上路露头且锤石刚阵亡19秒",
                next_objective="小龙 0:40",
                win_condition="控小龙听牌团战先手秒金克丝",
                duration_sec=2.3,
            ),
            screen_path=f2,
            is_manual=True,
        )

        raw_quiet = _sample_mock_raw_game_data()
        raw_quiet["gameData"]["gameTime"] = 1045.0
        snap_quiet = parse_all_game_data(raw_quiet, cfg.trigger)
        mgr.record_analysis(
            snap_quiet,
            trigger_reason="定时巡检",
            decision=CoachDecision(
                should_notify=False,
                urgency="low",
                direction="",
                reason="小龙已控且大龙尚未刷新，继续边线带线发育即可",
                next_objective="",
                duration_sec=1.4,
            ),
            screen_path=None,
        )

        raw_death = _sample_mock_raw_game_data()
        raw_death["gameData"]["gameTime"] = 910.0
        for p in raw_death["allPlayers"]:
            if p["championName"] == "Ahri":
                p["isDead"] = True
                p["respawnTimer"] = 24.0
                p["scores"]["deaths"] = 2
        snap_death = parse_all_game_data(raw_death, cfg.trigger)
        f_pre_death = generate_mock_screen(
            tmp_path / "predeath_t0902_demo.jpg",
            width=cfg.display.width,
            height=cfg.display.height,
        )
        f_death = generate_mock_screen(
            tmp_path / "screen_t0910_demo.jpg",
            width=cfg.display.width,
            height=cfg.display.height,
        )
        mgr.record_analysis(
            snap_death,
            trigger_reason="己方阵亡，规划复活后转线与补装方向",
            decision=CoachDecision(
                should_notify=True,
                urgency="medium",
                direction="复活后先吃安全中线补发育，别急着强开",
                reason="刚被敌方打野抓死，我方打野佛耶戈发育领先，稳住即可翻",
                next_objective="稳住发育",
                duration_sec=1.8,
            ),
            screen_path=f_death,
            is_death=True,
            pre_death_screen_path=f_pre_death,
            pre_death_game_time_sec=902.0,
        )

        raw_late = _sample_mock_raw_game_data()
        raw_late["gameData"]["gameTime"] = 1520.0
        for p in raw_late["allPlayers"]:
            if p["championName"] == "Ahri":
                p["level"] = 15
                p["scores"]["kills"] = 8
                p["scores"]["deaths"] = 2
                p["scores"]["assists"] = 7
                p["scores"]["creepScore"] = 214
                p["scores"]["wardScore"] = 23.0
                p["items"].append({"displayName": "Zhonya's Hourglass", "price": 3250, "count": 1})
                p["items"].append({"displayName": "Rabadon's Deathcap", "price": 3600, "count": 1})
        snap_late = parse_all_game_data(raw_late, cfg.trigger)
        f3 = generate_mock_screen(
            tmp_path / "screen_t1520_demo.jpg",
            width=cfg.display.width,
            height=cfg.display.height,
        )
        mgr.record_analysis(
            snap_late,
            trigger_reason="大龙逼团与敌方上单下路带线",
            decision=CoachDecision(
                should_notify=True,
                urgency="high",
                direction="立刻集结大龙坑逼团，鳄鱼下路无TP形成5打4",
                reason="我方三件套领先3400经济，敌方上单在下路露头且无传送",
                next_objective="大龙逼团",
                duration_sec=2.0,
            ),
            screen_path=f3,
            is_manual=True,
        )

        raw_late["gameData"]["gameTime"] = 1715.0
        raw_late["events"]["Events"].append(
            {"EventID": 99, "EventName": "GameEnd", "EventTime": 1715.0, "Result": "Win"}
        )
        snap_end = parse_all_game_data(raw_late, cfg.trigger)
        out_dir = mgr.finish_match(end_reason="game_end", final_snapshot=snap_end)

    assert out_dir is not None
    return out_dir.name


class CoachWebApp:
    """Application state & HTTP server for the local LoL Macro Coach Web UI."""

    def __init__(self, cfg: AppConfig, controller: CoachProcessController | None = None) -> None:
        self.cfg = cfg
        self.controller = controller or CoachProcessController(cfg)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._models_cache: list[dict[str, str]] | None = None
        self._models_cache_ts: float = 0.0

    @property
    def matches_dir(self) -> Path:
        return self.cfg.archive.matches_dir

    def build_status_payload(self) -> dict[str, Any]:
        matches = list_archived_matches(self.matches_dir)
        live_match = next(
            (m for m in matches if m.get("status") in {"pregame", "in_game"}),
            None,
        )
        return {
            "coach": self.controller.status(),
            "active_match_id": live_match["match_id"] if live_match else "",
            "active_match_status": live_match["status"] if live_match else "",
            "config": {
                "model": self.cfg.agy.model,
                "opening_model": self.cfg.agy.opening_model,
                "vision_enabled": self.cfg.agy.vision_enabled,
                "vision_model": self.cfg.agy.vision_model,
                "http_proxy": self.cfg.agy.http_proxy,
                "hotkey": self.cfg.trigger.hotkey.upper(),
                "plan_hotkey": self.cfg.trigger.plan_hotkey.upper(),
                "archive_enabled": self.cfg.archive.enabled,
                "archive_frames": self.cfg.archive.archive_frames,
                "matches_dir": str(self.matches_dir),
                "learning_goals": list(self.cfg.mindset.learning_goals),
                "pre_death_buffer_enabled": self.cfg.mindset.pre_death_buffer_enabled,
                "review_rate_target_pct": self.cfg.mindset.review_rate_target_pct,
                "death_cause_tags": list(DEATH_CAUSE_TAGS),
            },
            "server_time": _now_iso(),
        }

    def get_available_models(self, force_refresh: bool = False) -> list[dict[str, str]]:
        now = time.monotonic()
        if force_refresh or self._models_cache is None or (now - self._models_cache_ts) > 120.0:
            self._models_cache = list_available_agy_models(self.cfg.agy.executable)
            self._models_cache_ts = now
        return list(self._models_cache)

    def build_config_payload(self, force_refresh_models: bool = False) -> dict[str, Any]:
        models = self.get_available_models(force_refresh=force_refresh_models)
        known_ids = {m["id"] for m in models}
        for current_id in (self.cfg.agy.model, self.cfg.agy.opening_model, self.cfg.agy.vision_model):
            if current_id and current_id not in known_ids:
                models.insert(0, {"id": current_id, "label": f"{current_id} (当前配置)"})
                known_ids.add(current_id)

        return {
            "config": {
                "model": self.cfg.agy.model,
                "opening_model": self.cfg.agy.opening_model,
                "vision_enabled": self.cfg.agy.vision_enabled,
                "vision_model": self.cfg.agy.vision_model,
                "http_proxy": self.cfg.agy.http_proxy,
                "https_proxy": self.cfg.agy.https_proxy,
                "only_when_lol_foreground": self.cfg.capture.only_when_lol_foreground,
                "archive_enabled": self.cfg.archive.enabled,
                "archive_frames": self.cfg.archive.archive_frames,
                "learning_goals": list(self.cfg.mindset.learning_goals),
                "pre_death_buffer_enabled": self.cfg.mindset.pre_death_buffer_enabled,
                "hotkey": self.cfg.trigger.hotkey.upper(),
                "plan_hotkey": self.cfg.trigger.plan_hotkey.upper(),
                "config_path": str(self.cfg.config_path or (self.cfg.root_dir / "config" / "settings.toml")),
            },
            "available_models": models,
            "coach_running": bool(self.controller.status().get("running")),
        }

    def update_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        restart_requested = bool(payload.get("restart_coach", False))
        updates = {
            k: payload[k]
            for k in (
                "model",
                "opening_model",
                "vision_enabled",
                "vision_model",
                "http_proxy",
                "https_proxy",
                "only_when_lol_foreground",
                "archive_enabled",
                "archive_frames",
                "learning_goals",
                "pre_death_buffer_enabled",
            )
            if k in payload
        }
        save_config_updates(self.cfg, updates)
        was_running = bool(self.controller.status().get("running"))
        restarted = False
        if restart_requested and was_running:
            self.controller.stop()
            start_res = self.controller.start()
            restarted = bool(start_res.get("ok"))
        elif was_running and "learning_goals" in updates:
            self.controller.reload_learning_goals()
        result = self.build_config_payload()
        result["ok"] = True
        result["restarted"] = restarted
        non_hot_keys = set(updates.keys()) - {"learning_goals"}
        result["restart_required"] = was_running and not restarted and bool(non_hot_keys)
        return result

    def build_matches_payload(self) -> dict[str, Any]:
        matches = list_archived_matches(self.matches_dir)
        total_analyses = sum(m["stats"]["total_analyses"] for m in matches)
        total_frames = sum(m["stats"]["archived_frames_count"] for m in matches)
        wins = sum(1 for m in matches if m["result"].lower() == "win")
        losses = sum(1 for m in matches if m["result"].lower() in {"lose", "loss"})
        in_progress = sum(1 for m in matches if m["status"] in {"pregame", "in_game"})
        review_stats = compute_review_stats(
            matches,
            recent_window=10,
            target_pct=self.cfg.mindset.review_rate_target_pct,
        )
        return {
            "matches": matches,
            "summary": {
                "total_matches": len(matches),
                "total_analyses": total_analyses,
                "total_frames": total_frames,
                "wins": wins,
                "losses": losses,
                "in_progress": in_progress,
            },
            "review_stats": review_stats,
            "learning_goals": list(self.cfg.mindset.learning_goals),
            "death_cause_tags": list(DEATH_CAUSE_TAGS),
            "matches_dir": str(self.matches_dir),
        }

    def update_learning_goals(self, goals: list[str] | str) -> dict[str, Any]:
        save_config_updates(self.cfg, {"learning_goals": goals})
        was_running = bool(self.controller.status().get("running"))
        hot_reloaded = self.controller.reload_learning_goals() if was_running else False
        return {
            "ok": True,
            "learning_goals": list(self.cfg.mindset.learning_goals),
            "hot_reloaded": hot_reloaded,
            "restart_required": was_running and not hot_reloaded,
        }

    def submit_match_review(self, match_id: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        detail = save_match_review(self.matches_dir, match_id, payload)
        if detail is None:
            return None
        goals_updated = False
        if payload.get("set_as_next_goal"):
            takeaway = str(payload.get("next_game_takeaway") or "").strip()
            if takeaway:
                existing = [g for g in self.cfg.mindset.learning_goals if g != takeaway]
                new_goals = [takeaway, *existing][:2]
                save_config_updates(self.cfg, {"learning_goals": new_goals})
                goals_updated = True
                if self.controller.status().get("running"):
                    self.controller.reload_learning_goals()
        return {
            "ok": True,
            "match": detail,
            "goals_updated": goals_updated,
            "learning_goals": list(self.cfg.mindset.learning_goals),
        }

    def start(self, host: str | None = None, port: int | None = None) -> tuple[str, int]:
        bind_host = host or self.cfg.ui.host
        bind_port = self.cfg.ui.port if port is None else port
        handler_cls = _make_handler(self)

        last_exc: OSError | None = None
        candidates = [bind_port] if bind_port == 0 else list(range(bind_port, bind_port + 15))
        for p in candidates:
            try:
                server = ThreadingHTTPServer((bind_host, p), handler_cls)
                server.daemon_threads = True
                self._server = server
                actual_host, actual_port = server.server_address[:2]
                self._thread = threading.Thread(
                    target=server.serve_forever,
                    kwargs={"poll_interval": 0.25},
                    daemon=True,
                    name="lol-coach-web-ui",
                )
                self._thread.start()
                return str(actual_host), int(actual_port)
            except OSError as exc:
                last_exc = exc
                continue
        raise RuntimeError(f"无法绑定本地 Web UI 端口 ({bind_host}:{bind_port}): {last_exc}")

    def stop(self) -> None:
        self.controller.stop()
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None


def _make_handler(app: CoachWebApp) -> type[BaseHTTPRequestHandler]:
    class CoachRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            logger.debug("WebUI %s - %s", self.address_string(), format % args)

        def _send_bytes(
            self,
            payload: bytes,
            *,
            content_type: str,
            status: int = HTTPStatus.OK,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(payload)

        def _send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self._send_bytes(
                body,
                content_type="application/json; charset=utf-8",
                status=status,
                extra_headers={"Cache-Control": "no-store"},
            )

        def _serve_asset(self, rel_name: str) -> None:
            target = (ASSETS_DIR / rel_name).resolve()
            if target.parent != ASSETS_DIR.resolve() or not target.is_file():
                self._send_json({"error": "Asset not found"}, status=HTTPStatus.NOT_FOUND)
                return
            mime, _ = mimetypes.guess_type(target.name)
            ctype = mime or "application/octet-stream"
            if ctype.startswith("text/") or ctype in {"application/javascript", "text/javascript"}:
                ctype = f"{ctype}; charset=utf-8"
            self._send_bytes(
                target.read_bytes(),
                content_type=ctype,
                extra_headers={"Cache-Control": "no-cache"},
            )

        def _read_json_body(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length", "0")
            try:
                length = int(raw_len)
            except ValueError:
                return {}
            if length <= 0 or length > 1_000_000:
                return {}
            raw = self.rfile.read(length)
            try:
                parsed = json.loads(raw.decode("utf-8"))
                return parsed if isinstance(parsed, dict) else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                return {}

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path

            if path in {"/", "/index.html"}:
                self._serve_asset("index.html")
                return
            if path.startswith("/assets/"):
                rel = unquote(path[len("/assets/") :])
                self._serve_asset(rel)
                return

            if path == "/api/status":
                self._send_json(app.build_status_payload())
                return

            if path == "/api/config":
                refresh_models = "refresh=1" in parsed.query
                self._send_json(app.build_config_payload(force_refresh_models=refresh_models))
                return

            if path == "/api/matches":
                self._send_json(app.build_matches_payload())
                return

            if path.startswith("/api/matches/"):
                rest = path[len("/api/matches/") :].strip("/")
                parts = [unquote(p) for p in rest.split("/") if p]

                if len(parts) == 1:
                    match_id = parts[0]
                    detail = load_archived_match(app.matches_dir, match_id)
                    if detail is None:
                        self._send_json({"error": "找不到该对局记录"}, status=HTTPStatus.NOT_FOUND)
                        return
                    self._send_json(detail)
                    return

                if len(parts) == 2 and parts[1] == "report.md":
                    match_id = parts[0]
                    detail = load_archived_match(app.matches_dir, match_id)
                    if detail is None:
                        self._send_json({"error": "找不到该对局记录"}, status=HTTPStatus.NOT_FOUND)
                        return
                    md_bytes = str(detail.get("report_md", "")).encode("utf-8")
                    filename = f"{match_id}_report.md"
                    self._send_bytes(
                        md_bytes,
                        content_type="text/markdown; charset=utf-8",
                        extra_headers={
                            "Cache-Control": "no-store",
                            "Content-Disposition": (
                                f"attachment; filename=\"report.md\"; "
                                f"filename*=UTF-8''{quote(filename, safe='')}"
                            ),
                        },
                    )
                    return

                if len(parts) == 3 and parts[1] == "frames":
                    match_id, filename = parts[0], parts[2]
                    frame_path = resolve_archived_frame(app.matches_dir, match_id, filename)
                    if frame_path is None:
                        self._send_json({"error": "截图文件不存在"}, status=HTTPStatus.NOT_FOUND)
                        return
                    mime, _ = mimetypes.guess_type(frame_path.name)
                    self._send_bytes(
                        frame_path.read_bytes(),
                        content_type=mime or "image/jpeg",
                        extra_headers={"Cache-Control": "public, max-age=3600"},
                    )
                    return

            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            body = self._read_json_body()

            if path == "/api/config":
                try:
                    res = app.update_config(body)
                    self._send_json(res)
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                except Exception as exc:
                    logger.exception("Failed to update config: %s", exc)
                    self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            if path == "/api/mindset/goals":
                try:
                    res = app.update_learning_goals(body.get("learning_goals", []))
                    self._send_json(res)
                except Exception as exc:
                    logger.exception("Failed to update learning goals: %s", exc)
                    self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            if path == "/api/coach/start":
                res = app.controller.start()
                code = HTTPStatus.OK if res.get("ok") else HTTPStatus.INTERNAL_SERVER_ERROR
                self._send_json(res, status=code)
                return

            if path == "/api/coach/stop":
                res = app.controller.stop()
                self._send_json(res)
                return

            if path == "/api/coach/analyze":
                res = app.controller.trigger_analyze()
                code = HTTPStatus.OK if res.get("ok") else HTTPStatus.CONFLICT
                self._send_json(res, status=code)
                return

            if path == "/api/coach/toggle-panel":
                res = app.controller.toggle_overlay_panel()
                code = HTTPStatus.OK if res.get("ok") else HTTPStatus.CONFLICT
                self._send_json(res, status=code)
                return

            if path == "/api/matches/demo":
                try:
                    match_id = create_demo_match_archive(app.cfg)
                    self._send_json({"ok": True, "match_id": match_id}, status=HTTPStatus.CREATED)
                except Exception as exc:
                    logger.exception("Failed to create demo match archive: %s", exc)
                    self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            if path == "/api/matches/open-root":
                ok = _open_in_file_manager(app.matches_dir)
                self._send_json({"ok": ok, "path": str(app.matches_dir)})
                return

            if path.startswith("/api/matches/") and path.endswith("/review"):
                rest = path[len("/api/matches/") : -len("/review")].strip("/")
                match_id = unquote(rest)
                try:
                    res = app.submit_match_review(match_id, body)
                except Exception as exc:
                    logger.exception("Failed to save match review for %s: %s", match_id, exc)
                    self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                    return
                if res is None:
                    self._send_json({"ok": False, "error": "找不到该对局记录"}, status=HTTPStatus.NOT_FOUND)
                    return
                self._send_json(res)
                return

            if path.startswith("/api/matches/") and path.endswith("/open-folder"):
                rest = path[len("/api/matches/") : -len("/open-folder")].strip("/")
                match_id = unquote(rest)
                match_dir = resolve_match_dir(app.matches_dir, match_id)
                if match_dir is None:
                    self._send_json({"ok": False, "error": "找不到该对局目录"}, status=HTTPStatus.NOT_FOUND)
                    return
                ok = _open_in_file_manager(match_dir)
                self._send_json({"ok": ok, "path": str(match_dir)})
                return

            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

        def do_DELETE(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path

            if path.startswith("/api/matches/"):
                match_id = unquote(path[len("/api/matches/") :].strip("/"))
                if "/" in match_id:
                    self._send_json({"error": "Invalid match_id"}, status=HTTPStatus.BAD_REQUEST)
                    return
                deleted = delete_archived_match(app.matches_dir, match_id)
                if not deleted:
                    self._send_json({"ok": False, "error": "找不到该对局记录"}, status=HTTPStatus.NOT_FOUND)
                    return
                self._send_json({"ok": True, "match_id": match_id})
                return

            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    return CoachRequestHandler


def run_web_ui(
    cfg: AppConfig,
    *,
    host: str | None = None,
    port: int | None = None,
    open_browser: bool | None = None,
    auto_start_coach: bool = False,
) -> int:
    """Start the local Web UI server and block until interrupted (Ctrl+C)."""
    app = CoachWebApp(cfg)
    actual_host, actual_port = app.start(host=host, port=port)
    url = f"http://{actual_host}:{actual_port}"
    print(f"LoL Macro Coach 控制台已启动: {url}")
    print(f"历史对局归档目录: {cfg.archive.matches_dir}")
    print("按 Ctrl+C 退出界面并安全停止实时教练。")

    if auto_start_coach:
        res = app.controller.start()
        if res.get("ok"):
            print(f"已自动启动实时教练 (PID {res.get('pid')})")
        else:
            print(f"[警告] 自动启动实时教练失败: {res.get('error')}")

    should_open = cfg.ui.auto_open_browser if open_browser is None else open_browser
    if should_open:
        threading.Timer(0.35, lambda: webbrowser.open(url)).start()

    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\n正在关闭 LoL Macro Coach 控制台...")
    finally:
        app.stop()
    return 0
