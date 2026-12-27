from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from lol_coach.agy_bridge import (
    AgyCoachSession,
    AgyPreGameAdvisor,
    CoachDecision,
    PreGamePlan,
    _parse_json_fallback,
    build_agy_env,
)
from lol_coach.collector import parse_all_game_data
from lol_coach.config import AgyConfig, OverlayConfig, TriggerConfig, load_config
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
    assert cfg.agy.model == "gemini-4-hydrogen-medium"
    assert cfg.agy.http_proxy == "http://127.0.0.1:7890"
    assert cfg.agy.https_proxy == "http://127.0.0.1:7890"
    assert cfg.agy.schema_path.exists()
    assert cfg.agy.champ_pick_schema_path.exists()
    assert cfg.agy.pregame_plan_schema_path.exists()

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
        model="gemini-4-hydrogen-medium",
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
