from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from lol_coach.agy_bridge import (
    AgyCoachSession,
    AgyPreGameAdvisor,
    ChampPickAdvice,
    ChampRecommendation,
    CoachDecision,
    PreGamePlan,
    _parse_json_fallback,
    build_agy_env,
)
from lol_coach.archive import (
    MatchArchiveManager,
    delete_archived_match,
    list_archived_matches,
    load_archived_match,
    resolve_archived_frame,
)
from lol_coach.collector import parse_all_game_data
from lol_coach.config import (
    AgyConfig,
    ArchiveConfig,
    OverlayConfig,
    TriggerConfig,
    load_config,
    save_config_updates,
)
from lol_coach.lcu_client import _discover_from_ux_logs
from lol_coach.main import _sample_mock_champ_select, _sample_mock_raw_game_data
from lol_coach.overlay import ClickThroughOverlay
from lol_coach.trigger import EventTrigger
from lol_coach.vision import generate_mock_screen


def test_load_default_config_for_1680x1050_and_proxy() -> None:
    cfg = load_config()
    assert cfg.display.width == 1680
    assert cfg.display.height == 1050
    assert cfg.capture.mode == "fullscreen"
    assert cfg.overlay.x == 500
    assert cfg.overlay.width == 680
    assert cfg.overlay.plan_toggle_display_seconds == 20.0
    assert cfg.overlay.history_max_items == 8
    assert cfg.overlay.plan_button_enabled is True
    assert cfg.trigger.plan_hotkey == "f7"
    assert cfg.agy.model == "gemini-4-hydrogen-low"
    assert cfg.agy.http_proxy == "http://127.0.0.1:7890"
    assert cfg.agy.https_proxy == "http://127.0.0.1:7890"
    assert cfg.agy.schema_path.exists()
    assert cfg.agy.champ_pick_schema_path.exists()
    assert cfg.agy.pregame_plan_schema_path.exists()
    assert cfg.archive.enabled is True
    assert cfg.archive.archive_frames is True
    assert cfg.archive.matches_dir.name == "matches"
    assert cfg.ui.host == "127.0.0.1"
    assert cfg.ui.port == 8765
    assert cfg.ui.auto_open_browser is True

    env = build_agy_env(cfg.agy)
    assert env["HTTP_PROXY"] == "http://127.0.0.1:7890"
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:7890"


def test_parse_live_game_data_and_objectives() -> None:
    cfg = TriggerConfig()
    raw = _sample_mock_raw_game_data()
    snap = parse_all_game_data(raw, cfg)

    assert snap.active_champion == "Ahri"
    assert snap.active_team == "ORDER"
    assert snap.active_gold == 1150
    assert snap.active_hp_pct == 83
    assert len(snap.allies) == 5
    assert len(snap.enemies) == 5
    assert snap.objectives.ally_dragons == 1
    assert snap.objectives.next_dragon_in == 40
    assert not snap.objectives.dragon_is_elder

    compact = snap.to_compact_dict()
    assert compact["time"] == "12:20"
    assert compact["objectives"]["timers"]["小龙"] == "40s后"
    assert len(compact["recent_events"]) >= 1


def test_parse_champ_select_pick_and_finalized() -> None:
    draft_pick = _sample_mock_champ_select(finalized=False)
    assert draft_pick.my_position == "middle"
    assert not draft_pick.my_pick_completed
    assert draft_pick.my_pick_in_progress
    assert not draft_pick.is_finalized
    compact_pick = draft_pick.to_compact_dict()
    assert compact_pick["my_position"] == "中单"
    assert "塞拉斯" in compact_pick["bans"]

    draft_final = _sample_mock_champ_select(finalized=True)
    assert draft_final.my_pick_completed
    assert draft_final.my_champion == "阿狸"
    assert draft_final.is_finalized


def test_pregame_advisor_and_session_memory_handoff(tmp_path: Path) -> None:
    cfg = load_config()
    advisor = AgyPreGameAdvisor(cfg.agy, cwd=tmp_path)

    fake_pick_json = {
        "draft_summary": "缺稳定AP先手与游走节奏",
        "recommendations": [
            {"champion": "阿狸", "reason": "配佛耶戈泰坦抓单极强"},
            {"champion": "岩雀", "reason": "限制盲僧鳄鱼突进"},
        ],
    }
    with patch("lol_coach.agy_bridge._run_oneshot_json", return_value=(fake_pick_json, 1.5, "")):
        advice = advisor.recommend_champions(_sample_mock_champ_select(finalized=False))
    assert len(advice.recommendations) == 2
    assert advice.recommendations[0].champion == "阿狸"

    fake_plan_json = {
        "role_identity": "中期节奏发动机与侧翼抓单核心",
        "skill_tips": "W加速拉扯接R贴脸保E命中，始终留一段R防盲僧踢回",
        "early_game": "抢中线权帮打野控巢虫与首条小龙",
        "mid_game": "转边线推线靠中控二三条小龙视野",
        "late_game": "围绕大龙侧翼魅惑逼金克丝闪现",
        "teamfight_plan": "等前排吃发条大招后再R进场盯金克丝，防盲僧踢回",
        "compact_memory": "阿狸中期节奏抓单核，团战侧翼盯金克丝。",
    }
    with patch("lol_coach.agy_bridge._run_oneshot_json", return_value=(fake_plan_json, 2.0, "")):
        plan = advisor.generate_plan_from_draft(_sample_mock_champ_select(finalized=True))
    assert plan.role_identity == "中期节奏发动机与侧翼抓单核心"
    assert "留一段R" in plan.skill_tips
    assert "金克丝" in plan.teamfight_plan

    # Hand off pre-game plan into in-game session and preserve across reset_match(keep_pregame_plan=True)
    session = AgyCoachSession(cfg.agy, cwd=tmp_path)
    session.set_pregame_plan(plan)
    session.reset_match(keep_pregame_plan=True)
    assert session.has_pregame_plan()

    snap = parse_all_game_data(_sample_mock_raw_game_data(), TriggerConfig())
    prompt = session._build_prompt(
        snapshot=snap,
        trigger_reason="定时巡检",
        screen_path=None,
        is_opening=False,
        is_manual=False,
    )
    assert "身份定位：中期节奏发动机与侧翼抓单核心" in prompt
    assert "技能核心：W加速拉扯接R贴脸保E命中，始终留一段R防盲僧踢回" in prompt
    assert "团战打法：等前排吃发条大招后再R进场盯金克丝，防盲僧踢回" in prompt


def test_trigger_opening_objective_cooldown_and_manual() -> None:
    cfg = TriggerConfig(min_cooldown_sec=25.0, periodic_fallback_sec=60.0, objective_lead_sec=50)
    trigger = EventTrigger(cfg)

    raw = _sample_mock_raw_game_data()
    raw["gameData"]["gameTime"] = 16.0
    raw["events"]["Events"] = [{"EventID": 1, "EventName": "GameStart", "EventTime": 0.0}]
    snap_open = parse_all_game_data(raw, cfg)

    d1 = trigger.evaluate(snap_open)
    assert d1.should_analyze and d1.is_opening

    raw["gameData"]["gameTime"] = 26.0
    d2 = trigger.evaluate(parse_all_game_data(raw, cfg))
    assert not d2.should_analyze

    d3 = trigger.evaluate(parse_all_game_data(raw, cfg), manual_requested=True)
    assert d3.should_analyze and d3.is_manual

    raw["gameData"]["gameTime"] = 260.0
    d4 = trigger.evaluate(parse_all_game_data(raw, cfg))
    assert d4.should_analyze
    assert "小龙" in d4.reason


def test_trigger_player_death_and_item_spike() -> None:
    cfg = TriggerConfig(min_cooldown_sec=20.0, periodic_fallback_sec=60.0)
    trigger = EventTrigger(cfg)
    raw = _sample_mock_raw_game_data()
    raw["gameData"]["gameTime"] = 20.0
    raw["events"]["Events"] = []
    trigger.evaluate(parse_all_game_data(raw, cfg))

    raw["gameData"]["gameTime"] = 50.0
    for p in raw["allPlayers"]:
        if p["championName"] == "Ahri":
            p["isDead"] = True
            p["respawnTimer"] = 22.0
    d_death = trigger.evaluate(parse_all_game_data(raw, cfg))
    assert d_death.should_analyze
    assert "阵亡" in d_death.reason

    raw["gameData"]["gameTime"] = 80.0
    for p in raw["allPlayers"]:
        if p["championName"] == "Ahri":
            p["isDead"] = False
            p["items"].append({"displayName": "Zhonya's Hourglass", "price": 3250, "count": 1})
    d_item = trigger.evaluate(parse_all_game_data(raw, cfg))
    assert d_item.should_analyze
    assert "Zhonya's Hourglass" in d_item.reason


def test_generate_mock_fullscreen(tmp_path: Path) -> None:
    out = generate_mock_screen(tmp_path / "mock_screen.jpg", width=1680, height=1050)
    assert out.exists()
    with Image.open(out) as im:
        assert im.size == (1680, 1050)


def test_parse_json_fallback_strips_code_fence() -> None:
    raw = '```json\n{"should_notify": true, "urgency": "high", "direction": "控小龙", "reason": "人数优势", "next_objective": "小龙 0:30"}\n```'
    parsed = _parse_json_fallback(raw)
    assert parsed["should_notify"] is True
    assert parsed["direction"] == "控小龙"


def test_agy_bridge_handles_stream_json_turn(tmp_path: Path) -> None:
    schema_file = tmp_path / "schema.json"
    schema_file.write_text(json.dumps({"type": "object"}), encoding="utf-8")
    screen_file = generate_mock_screen(tmp_path / "frames" / "screen_t0740.jpg")

    cfg = AgyConfig(
        executable="agy",
        model="gemini-4-hydrogen-low",
        frames_dir=tmp_path / "frames",
        schema_path=schema_file,
    )
    session = AgyCoachSession(cfg, cwd=tmp_path)
    snap = parse_all_game_data(_sample_mock_raw_game_data(), TriggerConfig())

    fake_result = {
        "status": "SUCCESS",
        "structured_output": {
            "should_notify": True,
            "urgency": "high",
            "direction": "推中线后立刻抢小龙视野",
            "reason": "敌方打野上路露头且辅助阵亡",
            "next_objective": "小龙 0:40",
        },
    }

    with patch.object(session, "start"), patch.object(session, "_send_turn", return_value=fake_result):
        dec = session.analyze(snap, "小龙40秒刷新", screen_file, is_manual=True)

    assert dec.should_notify is True
    assert dec.urgency == "high"
    assert dec.direction == "推中线后立刻抢小龙视野"
    assert dec.next_objective == "小龙 0:40"


def test_discover_lcu_credentials_from_ux_logs_matches_live_pid(tmp_path: Path) -> None:
    stale_log = tmp_path / "2026-12-27T10-00-00_1111_2222_LeagueClientUx.log"
    stale_log.write_text(
        "000000.000| OKAY| Command line arguments: --remoting-auth-token=OLD_TOKEN --app-port=50001 --app-pid=1111\n",
        encoding="utf-8",
    )
    live_log = tmp_path / "2026-12-27T19-24-43_19740_5820_LeagueClientUx.log"
    live_log.write_text(
        "000000.000| OKAY| Command line arguments: --remoting-auth-token=LIVE-Tok_99 --app-port=53753 --app-pid=19740\n",
        encoding="utf-8",
    )

    creds = _discover_from_ux_logs(ux_pids={5820}, app_pids={19740}, search_dirs=[tmp_path])
    assert creds == (53753, "LIVE-Tok_99")

    # When only stale log exists and does not match running app PID, return None
    no_match = _discover_from_ux_logs(ux_pids={9999}, app_pids={8888}, search_dirs=[tmp_path])
    assert no_match is None

    # When client is not running (empty PIDs), do not read stale logs
    assert _discover_from_ux_logs(ux_pids=set(), app_pids=set(), search_dirs=[tmp_path]) is None


def test_overlay_history_recording_cap_and_toggle_state() -> None:
    ov = ClickThroughOverlay(OverlayConfig(history_max_items=3, plan_toggle_display_seconds=20.0), plan_hotkey="f7")
    assert not ov._has_history_content()
    assert ov._plan_button_text(expanded=False) == "战报 F7"

    # Record 4 decisions -> keeps newest 3 in newest-first order
    for i in range(1, 5):
        ov._record_decision(
            CoachDecision(
                should_notify=True,
                urgency="high" if i == 4 else "medium",
                direction=f"动作 {i}",
                reason=f"原因 {i}",
                next_objective=f"目标 {i}",
            ),
            game_time=f"0{i}:00",
        )
    assert len(ov._decision_history) == 3
    assert [e.direction for e in ov._decision_history] == ["动作 4", "动作 3", "动作 2"]
    assert ov._has_history_content()
    assert ov._plan_button_text(expanded=False) == "战报(3) F7"
    assert ov._plan_button_text(expanded=True) == "收起战报 F7"

    # Toggle opens history panel when closed, and closes it when already open
    with patch.object(ov, "_render_history_panel") as m_render, patch.object(ov, "_hide_main_window") as m_hide:
        ov._is_visible = False
        ov._current_view = "none"
        ov._toggle_history_panel()
        m_render.assert_called_once_with(duration_sec=20.0)
        m_hide.assert_not_called()

        ov._is_visible = True
        ov._current_view = "history_panel"
        ov._toggle_history_panel()
        m_hide.assert_called_once()


def test_match_archive_full_lifecycle_json_md_and_frames(tmp_path: Path) -> None:
    archive_cfg = ArchiveConfig(
        enabled=True,
        matches_dir=tmp_path / "matches",
        archive_frames=True,
    )
    agy_cfg = AgyConfig(model="gemini-4-hydrogen-low")
    mgr = MatchArchiveManager(archive_cfg, agy_cfg)

    # 1. Pre-game BP recommendation
    draft_pick = _sample_mock_champ_select(finalized=False)
    advice = ChampPickAdvice(
        draft_summary="缺稳定AP先手与游走节奏",
        recommendations=[
            ChampRecommendation("阿狸", "配佛耶戈泰坦抓单强"),
            ChampRecommendation("岩雀", "限制盲僧突进"),
        ],
        duration_sec=1.8,
    )
    dir_after_pick = mgr.record_champ_pick(draft_pick, advice)
    assert dir_after_pick is not None
    assert (dir_after_pick / "match.json").exists()
    assert (dir_after_pick / "report.md").exists()

    # 2. Pre-game tactical plan
    draft_final = _sample_mock_champ_select(finalized=True)
    plan = PreGamePlan(
        role_identity="中期节奏发动机与侧翼抓单核心",
        skill_tips="W加速走位拉扯，留一段R防盲僧踢回",
        early_game="抢中线权帮打野控巢虫",
        mid_game="推边线靠中控小龙视野",
        late_game="大龙区侧翼魅惑逼金克丝闪现",
        teamfight_plan="等泰坦吃发条大招后再R进场",
        compact_memory="阿狸中期节奏抓单核，团战盯金克丝。",
        duration_sec=2.6,
    )
    mgr.record_pregame_plan(plan, source="champ_select", champion="阿狸", draft=draft_final)

    # 3. Enter live match -> reuses same archive & renames dir to Ahri_CLASSIC
    raw = _sample_mock_raw_game_data()
    snap = parse_all_game_data(raw, TriggerConfig())
    live_dir = mgr.start_live_match(snap)
    assert live_dir is not None
    assert live_dir.name.endswith("_Ahri_CLASSIC")

    # 4. In-game analyses: notified with screenshot + silent without screenshot + error
    src_frame = generate_mock_screen(tmp_path / "live_frames" / "screen_t0740_12345.jpg")
    mgr.record_analysis(
        snap,
        trigger_reason="小龙40秒刷新",
        decision=CoachDecision(
            should_notify=True,
            urgency="high",
            direction="推完中线立刻抢小龙河道视野",
            reason="敌打野上路露头且敌辅助阵亡",
            next_objective="小龙 0:40",
            duration_sec=2.1,
        ),
        screen_path=src_frame,
        is_manual=True,
    )
    # Remove source frame to verify match folder holds its own archived copy
    src_frame.unlink()

    mgr.record_analysis(
        snap,
        trigger_reason="定时巡检",
        decision=CoachDecision(
            should_notify=False,
            urgency="low",
            direction="",
            reason="局势平稳，维持原方向",
            next_objective="",
            duration_sec=1.5,
        ),
        screen_path=None,
    )

    mgr.record_analysis(
        snap,
        trigger_reason="手动热键",
        decision=CoachDecision(
            should_notify=False,
            urgency="low",
            direction="",
            reason="",
            next_objective="",
            duration_sec=35.0,
            raw_error="agy 响应超时(35s)",
        ),
        screen_path=None,
        is_manual=True,
    )

    # 5. Finalize on GameEnd with Win result
    raw_end = _sample_mock_raw_game_data()
    raw_end["gameData"]["gameTime"] = 1820.0
    raw_end["events"]["Events"].append(
        {"EventID": 99, "EventName": "GameEnd", "EventTime": 1820.0, "Result": "Win"}
    )
    end_snap = parse_all_game_data(raw_end, TriggerConfig())
    final_dir = mgr.finish_match(end_reason="game_end", final_snapshot=end_snap)
    assert final_dir == live_dir
    assert mgr.current_match_dir is None

    # Verify archived screenshot exists independently
    archived_frame = final_dir / "frames" / "screen_t0740_12345.jpg"
    assert archived_frame.exists()

    # Verify match.json structure and stats
    data = json.loads((final_dir / "match.json").read_text(encoding="utf-8"))
    assert data["status"] == "completed"
    assert data["result"] == "Win"
    assert data["player"]["champion"] == "Ahri"
    assert data["game"]["duration_text"] == "30:20"
    assert len(data["draft"]["pick_recommendations"]) == 1
    assert data["pregame_plan"]["role_identity"] == "中期节奏发动机与侧翼抓单核心"
    assert data["final_summary"]["me"]["champion"] == "Ahri"
    assert data["stats"]["total_analyses"] == 3
    assert data["stats"]["notified_count"] == 1
    assert data["stats"]["manual_count"] == 2
    assert data["stats"]["error_count"] == 1
    assert data["stats"]["archived_frames_count"] == 1
    assert data["analyses"][0]["screenshot"] == "frames/screen_t0740_12345.jpg"

    # Verify report.md content
    md = (final_dir / "report.md").read_text(encoding="utf-8")
    assert "# 对局分析记录：Ahri（中单 · CLASSIC）" in md
    assert "胜利 (Win)" in md
    assert "## 局前 BP 英雄推荐" in md
    assert "## 局前战术简报" in md
    assert "推完中线立刻抢小龙河道视野" in md
    assert "静默未弹窗" in md
    assert "分析失败" in md
    assert "![12:20 游戏画面](frames/screen_t0740_12345.jpg)" in md


def test_match_archive_dodged_pregame_and_midgame_interrupt(tmp_path: Path) -> None:
    archive_cfg = ArchiveConfig(enabled=True, matches_dir=tmp_path / "matches", archive_frames=True)
    agy_cfg = AgyConfig(model="gemini-4-hydrogen-low")
    mgr = MatchArchiveManager(archive_cfg, agy_cfg)

    # Dodged Champ Select closes cleanly and does not merge into next match
    mgr.record_champ_pick(
        _sample_mock_champ_select(finalized=False),
        ChampPickAdvice(draft_summary="测试BP", recommendations=[ChampRecommendation("阿狸", "稳")]),
    )
    dodged_dir = mgr.finish_pregame_only("phase:Lobby")
    assert dodged_dir is not None
    assert mgr.current_match_dir is None
    dodged_data = json.loads((dodged_dir / "match.json").read_text(encoding="utf-8"))
    assert dodged_data["status"] == "ended_in_champ_select"

    # Mid-game launch followed by Ctrl+C interrupt preserves latest snapshot
    snap = parse_all_game_data(_sample_mock_raw_game_data(), TriggerConfig())
    live_dir = mgr.start_live_match(snap)
    assert live_dir is not None and live_dir != dodged_dir
    mgr.update_latest_snapshot(snap)
    closed_dir = mgr.finish_match(end_reason="interrupted")
    assert closed_dir == live_dir
    interrupted_data = json.loads((closed_dir / "match.json").read_text(encoding="utf-8"))
    assert interrupted_data["status"] == "interrupted"
    assert interrupted_data["final_summary"]["me"]["kills"] == 4


def test_archive_query_helpers_and_path_traversal_guard(tmp_path: Path) -> None:
    matches_dir = tmp_path / "matches"
    archive_cfg = ArchiveConfig(enabled=True, matches_dir=matches_dir, archive_frames=True)
    agy_cfg = AgyConfig(model="gemini-4-hydrogen-low")
    mgr = MatchArchiveManager(archive_cfg, agy_cfg)

    # Create a Chinese-named draft archive to verify UTF-8 URL encoding/decoding
    draft = _sample_mock_champ_select(finalized=True)
    plan = PreGamePlan(
        role_identity="中期节奏核",
        skill_tips="留一段R防踢回",
        early_game="抢线控巢虫",
        mid_game="转边线控小龙",
        late_game="大龙区先手",
        teamfight_plan="侧翼盯金克丝",
        compact_memory="中期节奏核",
        duration_sec=1.5,
    )
    match_dir = mgr.record_pregame_plan(plan, source="champ_select", champion="阿狸", draft=draft)
    assert match_dir is not None
    mgr.finish_pregame_only("phase:Lobby")

    listed = list_archived_matches(matches_dir)
    assert len(listed) == 1
    assert listed[0]["match_id"] == match_dir.name
    assert listed[0]["champion"] == "阿狸"
    assert listed[0]["has_pregame_plan"] is True

    detail = load_archived_match(matches_dir, match_dir.name)
    assert detail is not None
    assert detail["pregame_plan"]["role_identity"] == "中期节奏核"
    assert "# 对局分析记录：阿狸" in detail["report_md"]

    # Path traversal attempts must be rejected
    assert load_archived_match(matches_dir, "../matches") is None
    assert resolve_archived_frame(matches_dir, match_dir.name, "../match.json") is None
    assert delete_archived_match(matches_dir, "../matches") is False

    # Valid deletion removes folder
    assert delete_archived_match(matches_dir, match_dir.name) is True
    assert list_archived_matches(matches_dir) == []


def test_web_ui_server_end_to_end_apis(tmp_path: Path) -> None:
    import httpx
    from dataclasses import replace
    from lol_coach.web_ui import CoachWebApp

    base_cfg = load_config()
    cfg = replace(
        base_cfg,
        archive=ArchiveConfig(enabled=True, matches_dir=tmp_path / "matches", archive_frames=True),
    )

    class _FakeController:
        def __init__(self) -> None:
            self.running = False
            self.actions: list[str] = []

        def start(self) -> dict:
            self.running = True
            self.actions.append("start")
            return {"ok": True, "pid": 4242}

        def stop(self) -> dict:
            self.running = False
            self.actions.append("stop")
            return {"ok": True}

        def trigger_analyze(self) -> dict:
            if not self.running:
                return {"ok": False, "error": "not running"}
            self.actions.append("analyze")
            return {"ok": True}

        def toggle_overlay_panel(self) -> dict:
            if not self.running:
                return {"ok": False, "error": "not running"}
            self.actions.append("toggle_panel")
            return {"ok": True}

        def status(self) -> dict:
            return {
                "running": self.running,
                "pid": 4242 if self.running else None,
                "started_at": "2026-12-27T21:00:00+08:00" if self.running else "",
                "last_exit_code": None,
                "logs": [{"time": "21:00:00", "level": "info", "text": "ready"}],
            }

    fake_ctrl = _FakeController()
    app = CoachWebApp(cfg, controller=fake_ctrl)  # type: ignore[arg-type]
    host, port = app.start(host="127.0.0.1", port=0)
    base_url = f"http://{host}:{port}"

    try:
        with httpx.Client(base_url=base_url, trust_env=False, timeout=5.0) as client:
            # 1. Static assets
            r_idx = client.get("/")
            assert r_idx.status_code == 200
            assert "LoL Macro Coach" in r_idx.text
            assert client.get("/assets/styles.css").status_code == 200
            assert client.get("/assets/app.js").status_code == 200

            # 2. Initial status & empty matches
            r_status = client.get("/api/status")
            assert r_status.status_code == 200
            assert r_status.json()["coach"]["running"] is False

            r_empty = client.get("/api/matches")
            assert r_empty.status_code == 200
            assert r_empty.json()["matches"] == []

            # 3. Create demo archive via API
            r_demo = client.post("/api/matches/demo")
            assert r_demo.status_code == 201
            match_id = r_demo.json()["match_id"]
            assert match_id

            # 4. List & detail & frame image & markdown download
            r_list = client.get("/api/matches")
            assert r_list.status_code == 200
            body_list = r_list.json()
            assert body_list["summary"]["total_matches"] == 1
            assert body_list["summary"]["total_frames"] == 3

            r_detail = client.get(f"/api/matches/{match_id}")
            assert r_detail.status_code == 200
            detail = r_detail.json()
            assert detail["player"]["champion"] == "Ahri"
            assert detail["result"] == "Win"
            assert len(detail["analyses"]) == 4
            shot_url = detail["analyses"][0]["screenshot_url"]
            assert shot_url.startswith(f"/api/matches/{match_id}/frames/")

            r_img = client.get(shot_url)
            assert r_img.status_code == 200
            assert r_img.headers["content-type"].startswith("image/")
            assert len(r_img.content) > 1000

            r_md = client.get(f"/api/matches/{match_id}/report.md")
            assert r_md.status_code == 200
            assert "# 对局分析记录：Ahri" in r_md.text

            # 5. Coach start / analyze / toggle / stop controls
            assert client.post("/api/coach/analyze").status_code == 409
            assert client.post("/api/coach/start").status_code == 200
            assert client.post("/api/coach/analyze").status_code == 200
            assert client.post("/api/coach/toggle-panel").status_code == 200
            assert client.post("/api/coach/stop").status_code == 200
            assert fake_ctrl.actions == ["start", "analyze", "toggle_panel", "stop"]

            # 6. Delete match archive
            r_del = client.delete(f"/api/matches/{match_id}")
            assert r_del.status_code == 200
            assert client.get(f"/api/matches/{match_id}").status_code == 404
    finally:
        app.stop()


def test_web_ui_config_get_and_update_persists_toml(tmp_path: Path) -> None:
    import httpx
    from dataclasses import replace
    from lol_coach.web_ui import CoachWebApp

    cfg_file = tmp_path / "config" / "settings.toml"
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(
        "# Preserve this comment\n"
        "[capture]\n"
        "only_when_lol_foreground = true\n\n"
        "[agy]\n"
        "# Model comment\n"
        'model = "gemini-4-hydrogen-low"\n'
        'opening_model = ""\n'
        'http_proxy = "http://127.0.0.1:7890"\n'
        'https_proxy = "http://127.0.0.1:7890"\n\n'
        "[archive]\n"
        "enabled = true\n"
        "archive_frames = true\n",
        encoding="utf-8",
    )
    cfg = replace(
        load_config(cfg_file),
        archive=ArchiveConfig(enabled=True, matches_dir=tmp_path / "matches", archive_frames=True),
    )

    class _FakeCtrl:
        def __init__(self) -> None:
            self.running = True
            self.restarts = 0

        def start(self) -> dict:
            self.running = True
            self.restarts += 1
            return {"ok": True, "pid": 999}

        def stop(self) -> dict:
            self.running = False
            return {"ok": True}

        def status(self) -> dict:
            return {"running": self.running, "pid": 999 if self.running else None, "logs": []}

    ctrl = _FakeCtrl()
    app = CoachWebApp(cfg, controller=ctrl)  # type: ignore[arg-type]
    with patch("lol_coach.web_ui.list_available_agy_models", return_value=[
        {"id": "gemini-4-hydrogen-low", "label": "Gemini Hydrogen (Low)"},
        {"id": "gemini-4-hydrogen-medium", "label": "Gemini Hydrogen (Medium)"},
    ]):
        host, port = app.start(host="127.0.0.1", port=0)
        base_url = f"http://{host}:{port}"
        try:
            with httpx.Client(base_url=base_url, trust_env=False, timeout=5.0) as client:
                r_get = client.get("/api/config")
                assert r_get.status_code == 200
                body = r_get.json()
                assert body["config"]["model"] == "gemini-4-hydrogen-low"
                assert body["coach_running"] is True
                assert len(body["available_models"]) == 2

                # Empty model rejected
                r_bad = client.post("/api/config", json={"model": "   "})
                assert r_bad.status_code == 400

                # Update model, opening_model, proxy, checkboxes + restart_coach
                r_post = client.post(
                    "/api/config",
                    json={
                        "model": "gemini-4-hydrogen-medium",
                        "opening_model": "gemini-4-hydrogen-high",
                        "http_proxy": "",
                        "https_proxy": "",
                        "only_when_lol_foreground": False,
                        "archive_enabled": True,
                        "archive_frames": False,
                        "restart_coach": True,
                    },
                )
                assert r_post.status_code == 200
                updated = r_post.json()
                assert updated["ok"] is True
                assert updated["restarted"] is True
                assert updated["config"]["model"] == "gemini-4-hydrogen-medium"
                assert updated["config"]["opening_model"] == "gemini-4-hydrogen-high"
                assert ctrl.restarts == 1

                # Verify status endpoint reflects updated model immediately
                r_status = client.get("/api/status")
                assert r_status.json()["config"]["model"] == "gemini-4-hydrogen-medium"
                assert r_status.json()["config"]["opening_model"] == "gemini-4-hydrogen-high"
        finally:
            app.stop()

    # Verify TOML file preserved comments and reloads identically
    saved_text = cfg_file.read_text(encoding="utf-8")
    assert "# Preserve this comment" in saved_text
    assert "# Model comment" in saved_text
    reloaded = load_config(cfg_file)
    assert reloaded.agy.model == "gemini-4-hydrogen-medium"
    assert reloaded.agy.opening_model == "gemini-4-hydrogen-high"
    assert reloaded.agy.http_proxy == ""
    assert reloaded.capture.only_when_lol_foreground is False
    assert reloaded.archive.archive_frames is False

    # Direct helper call also works
    save_config_updates(reloaded, {"model": "gemini-4-hydrogen-low"})
    assert load_config(cfg_file).agy.model == "gemini-4-hydrogen-low"

