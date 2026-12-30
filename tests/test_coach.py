from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from lol_coach.agy_bridge import (
    AgyCoachSession,
    AgyPreGameAdvisor,
    AgyVisionSession,
    ChampPickAdvice,
    ChampRecommendation,
    CoachDecision,
    PreGamePlan,
    VisionAnalysis,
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
from lol_coach.collector import ItemPriceCatalog, parse_all_game_data
from lol_coach.config import (
    AgyConfig,
    ArchiveConfig,
    OverlayConfig,
    PreGameConfig,
    TriggerConfig,
    load_config,
    save_config_updates,
)
from lol_coach.lcu_client import (
    ChampionStat,
    LcuClient,
    PlayerProfile,
    PositionStat,
    _discover_from_ux_logs,
    build_player_profile,
    parse_champ_select_session,
    parse_gameflow_lineup,
)
from lol_coach.main import (
    LiveCoachRunner,
    _check_decision_staleness,
    _check_vision_staleness,
    _sample_mock_champ_select,
    _sample_mock_raw_game_data,
)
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
    assert cfg.trigger.objective_lead_sec == 55
    assert cfg.trigger.max_auto_latency_sec == 16.0
    assert cfg.trigger.first_grubs_sec == 480
    assert cfg.trigger.first_herald_sec == 900
    assert cfg.agy.model == "gemini-4-hydrogen-low"
    assert cfg.agy.vision_enabled is True
    assert cfg.agy.vision_timeout_sec == 35.0
    assert cfg.agy.vision_max_stale_sec == 45.0
    assert cfg.agy.vision_max_turns_per_session == 6
    assert cfg.agy.timeout_sec == 25.0
    assert cfg.agy.max_turns_per_session == 8
    assert cfg.agy.http_proxy == "http://127.0.0.1:7890"
    assert cfg.agy.https_proxy == "http://127.0.0.1:7890"
    assert cfg.agy.schema_path.exists()
    assert cfg.agy.vision_schema_path.exists()
    assert cfg.agy.champ_pick_schema_path.exists()
    assert cfg.agy.pregame_plan_schema_path.exists()
    assert cfg.pregame.analyze_teammates is True
    assert cfg.pregame.teammate_recent_matches == 10
    assert cfg.archive.enabled is True
    assert cfg.archive.archive_frames is True
    assert cfg.archive.keep_dodged_drafts is False
    assert cfg.archive.matches_dir.name == "matches"
    assert cfg.logging.logs_dir.name == "logs"
    assert cfg.logging.backup_count == 3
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
        "swap_suggestion": "建议与打野换位：双排打野主玩中单且被补位，你次玩打野",
        "teammate_notes": "打野佛耶戈低熟练且补位；辅助匿名但被标记补位",
        "win_probability": 43,
        "winrate_assessment": "打野低熟练补位且己方缺AP，若不换位前期偏劣",
        "dodge_advice": "可考虑秒退：双排打野补位且敌方中野前期强势",
        "recommendations": [
            {"champion": "阿狸", "reason": "配佛耶戈泰坦抓单极强"},
            {"champion": "岩雀", "reason": "限制盲僧鳄鱼突进"},
        ],
        "unfamiliar_recommendations": [
            {"champion": "加里奥", "reason": "全图支援保双C且补足魔抗前排"},
            {"champion": "丽桑卓", "reason": "稳定点控克制盲僧进场"},
            {"champion": "奥莉安娜", "reason": "配泰坦先手拉大打出团战爆发"},
        ],
    }
    fake_pick_result = {
        "status": "SUCCESS",
        "structured_output": fake_pick_json,
    }
    with (
        patch.object(advisor._pick_proc, "start") as m_start,
        patch.object(advisor._pick_proc, "is_alive", side_effect=[False, True]),
        patch.object(advisor._pick_proc, "send_turn", return_value=fake_pick_result) as m_send,
        patch.object(advisor._pick_proc, "close") as m_close,
    ):
        advice = advisor.recommend_champions(_sample_mock_champ_select(finalized=False))
        assert len(advice.recommendations) == 2
        assert advice.recommendations[0].champion == "阿狸"
        assert len(advice.unfamiliar_recommendations) == 3
        assert advice.unfamiliar_recommendations[0].champion == "加里奥"
        assert "与打野换位" in advice.swap_suggestion
        assert "补位" in advice.teammate_notes
        assert advice.win_probability == 43
        assert "补位" in advice.winrate_assessment
        assert "可考虑秒退" in advice.dodge_advice
        assert "你是英雄联盟高分段 BP 教练" in m_send.call_args_list[0].args[0]
        assert "中路、打野、AD位" in m_send.call_args_list[0].args[0]
        assert "对位胜率" in m_send.call_args_list[0].args[0]
        assert "中野2v2强度" in m_send.call_args_list[0].args[0]

        # Second turn reuses warm session with compact delta prompt
        advice2 = advisor.recommend_champions(_sample_mock_champ_select(finalized=False))
        assert len(advice2.recommendations) == 2
        assert m_start.call_count == 2  # start() is a no-op when is_alive() is True in real proc
        assert "【最新BP更新】" in m_send.call_args_list[1].args[0]
        assert "中路、打野、AD位" in m_send.call_args_list[1].args[0]
        assert "对位胜率关系" in m_send.call_args_list[1].args[0]
        assert "中野2v2强度" in m_send.call_args_list[1].args[0]

        advisor.reset_pick_session()
        m_close.assert_called_once()

    fake_plan_json = {
        "role_identity": "中期节奏发动机与侧翼抓单核心",
        "win_condition": "中野辅抓单滚雪球控小龙，掐断发条+金克丝拉扯团战",
        "win_probability": 52,
        "winrate_assessment": "我方开团抓单链路完整，团战容错高于敌方双C",
        "dodge_advice": "建议正常对局：中辅联动抓单优势明显",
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
    assert plan.win_condition == "中野辅抓单滚雪球控小龙，掐断发条+金克丝拉扯团战"
    assert plan.win_probability == 52
    assert "开团抓单" in plan.winrate_assessment
    assert "建议正常对局" in plan.dodge_advice
    assert "留一段R" in plan.skill_tips
    assert "金克丝" in plan.teamfight_plan

    # Hand off pre-game plan & 10-player profiles into in-game session and preserve across reset_match(keep_pregame_plan=True)
    session = AgyCoachSession(cfg.agy, cwd=tmp_path)
    session.set_pregame_plan(plan)
    session.reset_match(keep_pregame_plan=True)
    session.set_lineup_profiles(
        {
            "allies": ["上单:亚托克斯 — 位置匹配:主玩 | 近10场单双排:7胜3负(70%,KDA 4.1) | 常用:亚托克斯(6场83%)"],
            "enemies": ["打野:李青 — 位置匹配:疑似补位 | 近期主玩:辅助(12场58%)"],
        }
    )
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
    assert "局前制胜条件：中野辅抓单滚雪球控小龙，掐断发条+金克丝拉扯团战" in prompt
    assert "实时制胜条件 (win_condition)" in prompt
    assert "Coach Curtis 战术核心法则" in prompt
    assert "同步回城" in prompt
    assert "技能核心：W加速拉扯接R贴脸保E命中，始终留一段R防盲僧踢回" in prompt
    assert "团战打法：等前排吃发条大招后再R进场盯金克丝，防盲僧踢回" in prompt
    assert "双方近期单双排画像" in prompt
    assert "李青 — 位置匹配:疑似补位" in prompt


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
        swap_suggestion="建议与打野换位：双排打野主玩中单且本局补位",
        teammate_notes="打野佛耶戈低熟练且补位；辅助匿名但标记补位",
        win_probability=44,
        winrate_assessment="打野补位低熟练，若不换位前期偏劣",
        dodge_advice="可考虑秒退：双排补位未换位置风险高",
        recommendations=[
            ChampRecommendation("阿狸", "配佛耶戈泰坦抓单强"),
            ChampRecommendation("岩雀", "限制盲僧突进"),
        ],
        unfamiliar_recommendations=[
            ChampRecommendation("加里奥", "补足开团坦度与全图支援"),
            ChampRecommendation("丽桑卓", "反制突进稳定点控"),
            ChampRecommendation("妮蔻", "强开团控补足AP爆发"),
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
        win_condition="中野辅抓单滚雪球控小龙，掐断发条+金克丝拉扯团战",
        win_probability=52,
        winrate_assessment="开团抓单点多，中期节奏主动权高于敌方",
        dodge_advice="建议正常对局：抓单容错高",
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
    mgr.record_lineup_profiles(
        {
            "allies": ["中单:阿狸(我) — 位置匹配:主玩 | 近期主玩:中单(12场67%)"],
            "enemies": ["打野:李青 — 位置匹配:疑似补位 | 近期主玩:辅助(10场50%)"],
        }
    )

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
            win_condition="控小龙听牌团战先手秒金克丝",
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
    assert data["pregame_plan"]["win_condition"] == "中野辅抓单滚雪球控小龙，掐断发条+金克丝拉扯团战"
    assert data["analyses"][0]["decision"]["win_condition"] == "控小龙听牌团战先手秒金克丝"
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
    assert "胜算评估" in md
    assert "秒退建议" in md
    assert "换位建议" in md
    assert "制胜条件" in md
    assert "控小龙听牌团战先手秒金克丝" in md
    assert "双方近期单双排画像" in md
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


def test_build_player_profile_filters_soloq_only_caps_at_10_and_computes_metrics() -> None:
    champ_map = {103: "阿狸", 64: "李青", 234: "佛耶戈", 134: "辛德拉"}
    match_history = {
        "games": {
            "games": [
                # 3 newest mid wins on Ahri (queueId=420) -> 3-game win streak
                *[
                    {
                        "queueId": 420,
                        "gameCreation": 20000 - i * 100,
                        "gameMode": "CLASSIC",
                        "mapId": 11,
                        "gameDuration": 1600,
                        "participants": [
                            {
                                "championId": 103,
                                "stats": {"win": True, "kills": 8, "deaths": 2, "assists": 6},
                                "timeline": {"lane": "MIDDLE", "role": "SOLO"},
                            }
                        ],
                    }
                    for i in range(3)
                ],
                # 2 older mid losses on Syndra (queueId=420)
                *[
                    {
                        "queueId": 420,
                        "gameCreation": 19000 - i * 100,
                        "gameMode": "CLASSIC",
                        "mapId": 11,
                        "gameDuration": 1700,
                        "participants": [
                            {
                                "championId": 134,
                                "stats": {"win": False, "kills": 3, "deaths": 5, "assists": 4},
                                "timeline": {"lane": "MIDDLE", "role": "SOLO"},
                            }
                        ],
                    }
                    for i in range(2)
                ],
                # 2 support wins on Ahri (queueId=420)
                *[
                    {
                        "queueId": 420,
                        "gameCreation": 18000 - i * 100,
                        "gameMode": "CLASSIC",
                        "mapId": 11,
                        "gameDuration": 1500,
                        "participants": [
                            {
                                "championId": 103,
                                "stats": {"win": True, "kills": 2, "deaths": 2, "assists": 12},
                                "timeline": {"lane": "BOTTOM", "role": "DUO_SUPPORT"},
                            }
                        ],
                    }
                    for i in range(2)
                ],
                # Flex Ranked (queueId=440) -> must be ignored
                {
                    "queueId": 440,
                    "gameCreation": 19950,
                    "gameMode": "CLASSIC",
                    "mapId": 11,
                    "gameDuration": 1800,
                    "participants": [
                        {
                            "championId": 64,
                            "stats": {"win": True, "kills": 15, "deaths": 1, "assists": 10},
                            "timeline": {"lane": "JUNGLE", "role": "NONE"},
                        }
                    ],
                },
                # Normal Draft (queueId=400) -> must be ignored
                {
                    "queueId": 400,
                    "gameCreation": 19940,
                    "gameMode": "CLASSIC",
                    "mapId": 11,
                    "gameDuration": 1800,
                    "participants": [
                        {
                            "championId": 64,
                            "stats": {"win": False, "kills": 0, "deaths": 10, "assists": 0},
                            "timeline": {"lane": "JUNGLE", "role": "NONE"},
                        }
                    ],
                },
                # ARAM (queueId=450) -> must be ignored
                {
                    "queueId": 450,
                    "gameCreation": 19930,
                    "gameMode": "ARAM",
                    "mapId": 12,
                    "gameDuration": 1000,
                    "participants": [
                        {"championId": 64, "stats": {"win": False}, "timeline": {"lane": "JUNGLE", "role": "NONE"}}
                    ],
                },
                # 3-minute SoloQ remake -> must be ignored
                {
                    "queueId": 420,
                    "gameCreation": 19920,
                    "gameMode": "CLASSIC",
                    "mapId": 11,
                    "gameDuration": 180,
                    "participants": [
                        {"championId": 64, "stats": {"win": False}, "timeline": {"lane": "JUNGLE", "role": "NONE"}}
                    ],
                },
                # 5 more older SoloQ games on Lee Sin -> only 3 of these fit within max_games=10
                *[
                    {
                        "queueId": 420,
                        "gameCreation": 17000 - i * 100,
                        "gameMode": "CLASSIC",
                        "mapId": 11,
                        "gameDuration": 1600,
                        "participants": [
                            {
                                "championId": 64,
                                "stats": {"win": i == 0, "kills": 4, "deaths": 4, "assists": 6},
                                "timeline": {"lane": "TOP", "role": "SOLO"},
                            }
                        ],
                    }
                    for i in range(5)
                ],
            ]
        }
    }

    prof = build_player_profile("test-puuid", match_history, champ_map, max_games=10)
    assert prof.recent_games == 10
    assert prof.recent_wins == 6
    assert prof.winrate_pct == 60
    assert prof.streak_type == "win"
    assert prof.streak_count == 3
    assert prof.streak_label == "3连胜"
    assert prof.primary_positions() == ["middle", "top"]
    assert prof.position_fit("middle") == "主玩"
    assert prof.position_fit("top") == "次玩"
    assert prof.position_fit("jungle") == "疑似补位"
    assert prof.recent_champion_pool() == ["阿狸", "李青", "辛德拉"]
    assert "近10场5场100%胜率" in prof.champion_recent_label("阿狸")
    assert "近10场单双排0场(疑似练英雄)" in prof.champion_recent_label("佛耶戈")

    summary = prof.to_compact_summary(assigned_pos="jungle", target_champ="佛耶戈")
    assert "位置匹配:疑似补位" in summary
    assert "近10场单双排:6胜4负(60%" in summary
    assert "3连胜" in summary
    assert "中单(5场60%)" in summary
    assert "常用:阿狸(5场100%)" in summary
    assert "当前佛耶戈:近10场单双排0场(疑似练英雄)" in summary


def test_lcu_client_paginates_match_history_to_collect_10_soloq_games() -> None:
    client = LcuClient(PreGameConfig(teammate_recent_matches=10))
    client._champ_map = {103: "阿狸", 64: "李青"}

    # Page 0: 14 ARAM + 6 SoloQ (total 20 games) -> must fetch page 1
    page0_games = [
        {"queueId": 450, "gameDuration": 900, "participants": [{"championId": 64, "stats": {"win": False}}]}
        for _ in range(14)
    ] + [
        {
            "queueId": 420,
            "gameCreation": 2000 - i,
            "gameDuration": 1500,
            "participants": [
                {
                    "championId": 103,
                    "stats": {"win": True, "kills": 6, "deaths": 2, "assists": 4},
                    "timeline": {"lane": "MIDDLE", "role": "SOLO"},
                }
            ],
        }
        for i in range(6)
    ]
    # Page 1: 6 SoloQ games -> enough to reach 10 SoloQ games, should stop before page 2
    page1_games = [
        {
            "queueId": 420,
            "gameCreation": 1000 - i,
            "gameDuration": 1500,
            "participants": [
                {
                    "championId": 64,
                    "stats": {"win": False, "kills": 2, "deaths": 4, "assists": 6},
                    "timeline": {"lane": "JUNGLE", "role": "NONE"},
                }
            ],
        }
        for i in range(6)
    ]

    calls: list[dict[str, int]] = []

    def fake_get(path: str, *, params=None, timeout=None, disconnect_on_error=True):
        assert "/lol-match-history/v1/products/lol/test-puuid/matches" == path
        calls.append(dict(params or {}))
        if params["begIndex"] == 0:
            return 200, {"games": {"games": page0_games}}
        if params["begIndex"] == 20:
            return 200, {"games": {"games": page1_games}}
        raise AssertionError("Should not request page 2 once 10 SoloQ games are collected")

    with patch.object(client, "_get_json_with_status", side_effect=fake_get):
        prof = client._fetch_player_profile("test-puuid")

    assert prof is not None
    assert len(calls) == 2
    assert calls[0] == {"begIndex": 0, "endIndex": 19}
    assert calls[1] == {"begIndex": 20, "endIndex": 39}
    assert prof.recent_games == 10
    assert prof.recent_wins == 6
    assert prof.recent_champion_pool() == ["阿狸", "李青"]


def test_champ_select_respects_hidden_anonymity_and_planning_swap_context() -> None:
    champ_map = {103: "阿狸", 234: "佛耶戈"}
    raw = {
        "localPlayerCellId": 1,
        "timer": {"phase": "PLANNING"},
        "bans": {"myTeamBans": [], "theirTeamBans": []},
        "myTeam": [
            {
                "cellId": 0,
                "assignedPosition": "top",
                "championId": 0,
                "championPickIntent": 0,
                "nameVisibilityType": "HIDDEN",
                "puuid": "should-never-be-used-when-hidden",
                "obfuscatedPuuid": "opaque-token",
                "isAutofilled": True,
            },
            {
                "cellId": 1,
                "assignedPosition": "jungle",
                "championId": 0,
                "championPickIntent": 0,
                "nameVisibilityType": "VISIBLE",
                "puuid": "me-puuid",
                "isAutofilled": True,
            },
        ],
        "theirTeam": [],
        "actions": [],
    }
    me_prof = PlayerProfile(
        puuid="me-puuid",
        recent_positions=[PositionStat("middle", 10, 7)],
        recent_champions=[ChampionStat("阿狸", 6, 5, kills=40, deaths=12, assists=45)],
        champion_stats={"阿狸": ChampionStat("阿狸", 6, 5, kills=40, deaths=12, assists=45)},
        recent_games=10,
        recent_wins=7,
    )
    snap = parse_champ_select_session(
        raw_session=raw,
        champ_map=champ_map,
        profiles={"me-puuid": me_prof, "should-never-be-used-when-hidden": me_prof},
        local_puuid="me-puuid",
    )
    # Hidden teammate's puuid/profile MUST NOT be populated, while official isAutofilled is preserved
    hidden_slot = snap.ally_slots[0]
    assert hidden_slot.puuid == ""
    assert hidden_slot.profile is None
    assert hidden_slot.is_autofilled is True

    # Even in PLANNING with 0 picks/bans, swap analysis context is ready
    assert snap.has_swap_analysis_context() is True
    assert snap.my_is_autofilled is True
    assert snap.my_preferred_positions == ["middle"]
    assert snap.recent_pool == ["阿狸"]
    compact = snap.to_compact_dict()
    assert compact["my_position_fit"] == "疑似补位"
    assert compact["recent_ranked_pool"] == ["阿狸"]
    assert any("匿名路人,官方标记补位" in line for line in compact["ally_profiles"])


def test_parse_gameflow_lineup_resolves_all_10_players_and_sides() -> None:
    champ_map = {103: "阿狸", 64: "李青", 266: "亚托克斯", 58: "雷克顿"}
    raw_gf = {
        "gameData": {
            "playerChampionSelections": [
                {"puuid": "p-enemy-1", "championId": 58},
                {"puuid": "p-ally-me", "championId": 103},
            ],
            "teamOne": [
                {"puuid": "p-enemy-1", "championId": 0, "selectedPosition": "TOP"},
                {"puuid": "p-enemy-2", "championId": 64, "selectedPosition": "JUNGLE"},
            ],
            "teamTwo": [
                {"puuid": "p-ally-me", "championId": 0, "selectedPosition": "MIDDLE"},
                {"puuid": "p-ally-2", "championId": 266, "selectedPosition": "TOP"},
            ],
        }
    }
    allies, enemies = parse_gameflow_lineup(raw_gf, local_puuid="p-ally-me", champ_map=champ_map)
    assert [m["champion"] for m in allies] == ["阿狸", "亚托克斯"]
    assert [m["champion"] for m in enemies] == ["雷克顿", "李青"]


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
            assert body_list["summary"]["total_frames"] == 5

            r_detail = client.get(f"/api/matches/{match_id}")
            assert r_detail.status_code == 200
            detail = r_detail.json()
            assert detail["player"]["champion"] == "Ahri"
            assert detail["result"] == "Win"
            assert len(detail["analyses"]) == 5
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


def test_live_coach_runner_proactive_pregame_triggers_and_coalescing(tmp_path: Path) -> None:
    import time
    from lol_coach.lcu_client import ChampSelectSnapshot, DraftSlot
    from lol_coach.main import LiveCoachRunner

    cfg = load_config()
    cfg.archive.enabled = False
    overlay = ClickThroughOverlay(OverlayConfig())
    runner = LiveCoachRunner(cfg, overlay)

    dispatched: list[tuple[str, bool]] = []

    def _fake_dispatch(draft: ChampSelectSnapshot, manual_now: bool) -> None:
        runner._record_pick_dispatch(draft, time.monotonic())
        dispatched.append((draft.my_position, draft.my_pick_in_progress))

    def _make_draft(
        *,
        phase: str = "BAN_PICK",
        my_pos: str = "middle",
        my_turn: bool = False,
        enemy_locked: str = "",
        bans: list[str] | None = None,
    ) -> ChampSelectSnapshot:
        return ChampSelectSnapshot(
            timer_phase=phase,
            local_cell_id=1,
            my_position=my_pos,
            my_champion="",
            my_intent="",
            my_pick_completed=False,
            my_pick_in_progress=my_turn,
            ally_slots=[
                DraftSlot(cell_id=1, position=my_pos, champion="", intent="", locked=False, is_local=True),
                DraftSlot(cell_id=2, position="jungle", champion="", intent="", locked=False),
            ],
            enemy_slots=[
                DraftSlot(
                    cell_id=6,
                    position="middle",
                    champion=enemy_locked,
                    intent="",
                    locked=bool(enemy_locked),
                ),
            ],
            ally_bans=bans or [],
            enemy_bans=[],
            preferred_pool=["阿狸"],
            my_preferred_positions=["middle"],
        )

    with (
        patch.object(runner, "_dispatch_pick_recommendation", side_effect=_fake_dispatch),
        patch.object(runner._lcu, "fetch_champ_select") as m_fetch,
    ):
        # 1. PLANNING initial trigger
        m_fetch.return_value = _make_draft(phase="PLANNING", my_pos="middle", my_turn=False)
        runner._handle_pregame(manual_now=False)
        assert dispatched == [("middle", False)]

        # 2. Position swapped -> triggers immediately without waiting for my_turn
        m_fetch.return_value = _make_draft(phase="BAN_PICK", my_pos="utility", my_turn=False)
        runner._handle_pregame(manual_now=False)
        assert dispatched == [("middle", False), ("utility", False)]

        # 3. Pre-pick enemy lock after debounce -> triggers proactively before my_turn
        runner._last_pick_ts = time.monotonic() - 9.0
        m_fetch.return_value = _make_draft(
            phase="BAN_PICK",
            my_pos="utility",
            my_turn=False,
            enemy_locked="劫",
        )
        runner._handle_pregame(manual_now=False)
        assert len(dispatched) == 3

        # 4. It just became my turn with a new ban -> triggers immediately (zero cooldown)
        m_fetch.return_value = _make_draft(
            phase="BAN_PICK",
            my_pos="utility",
            my_turn=True,
            enemy_locked="劫",
            bans=["锤石"],
        )
        runner._handle_pregame(manual_now=False)
        assert len(dispatched) == 4
        assert dispatched[-1] == ("utility", True)


def test_pregame_winrate_and_dodge_schemas_and_profile_summary() -> None:
    from lol_coach.agy_bridge import _parse_win_probability

    assert _parse_win_probability(43) == 43
    assert _parse_win_probability("47.6") == 48
    assert _parse_win_probability(120) == 100
    assert _parse_win_probability(-5) == 0
    assert _parse_win_probability(True) is None
    assert _parse_win_probability("invalid") is None

    profile = PlayerProfile(
        puuid="test-puuid",
        recent_positions=[PositionStat("middle", games=7, wins=5)],
        recent_games=10,
        recent_wins=6,
        recent_kills=65,
        recent_deaths=25,
        recent_assists=70,
    )
    summary = profile.to_compact_summary(assigned_pos="middle")
    assert "近10场单双排:6胜4负(60%,KDA 5.4)" in summary
    assert "近期主玩:中单(7场71%)" in summary

    cfg = load_config()
    pick_schema = json.loads(cfg.agy.champ_pick_schema_path.read_text(encoding="utf-8"))
    plan_schema = json.loads(cfg.agy.pregame_plan_schema_path.read_text(encoding="utf-8"))
    for key in ("win_probability", "winrate_assessment", "dodge_advice"):
        assert key in pick_schema["properties"]
        assert key in pick_schema["required"]
        assert key in plan_schema["properties"]
        assert key in plan_schema["required"]


def test_pregame_does_not_show_analyzing_status() -> None:
    import threading
    from lol_coach.agy_bridge import ChampPickAdvice, ChampRecommendation, PreGamePlan
    from lol_coach.lcu_client import ChampSelectSnapshot, DraftSlot
    from lol_coach.main import LiveCoachRunner

    cfg = load_config()
    cfg.archive.enabled = False
    overlay = ClickThroughOverlay(OverlayConfig())
    runner = LiveCoachRunner(cfg, overlay)

    pick_draft = ChampSelectSnapshot(
        timer_phase="BAN_PICK",
        local_cell_id=1,
        my_position="middle",
        my_champion="",
        my_intent="",
        my_pick_completed=False,
        my_pick_in_progress=True,
        ally_slots=[
            DraftSlot(cell_id=1, position="middle", champion="", intent="", locked=False, is_local=True),
        ],
        enemy_slots=[],
        ally_bans=[],
        enemy_bans=[],
        preferred_pool=["阿狸"],
        my_preferred_positions=["middle"],
    )
    advice = ChampPickAdvice(
        draft_summary="中单推荐",
        recommendations=[ChampRecommendation(champion="阿狸", reason="稳定先手")],
    )
    done_evt = threading.Event()

    def _fake_recommend(_draft: ChampSelectSnapshot) -> ChampPickAdvice:
        done_evt.set()
        return advice

    final_draft = ChampSelectSnapshot(
        timer_phase="FINALIZATION",
        local_cell_id=1,
        my_position="middle",
        my_champion="阿狸",
        my_intent="阿狸",
        my_pick_completed=True,
        my_pick_in_progress=False,
        ally_slots=[
            DraftSlot(cell_id=1, position="middle", champion="阿狸", intent="", locked=True, is_local=True),
        ],
        enemy_slots=[],
        ally_bans=[],
        enemy_bans=[],
        preferred_pool=["阿狸"],
        my_preferred_positions=["middle"],
    )
    plan = PreGamePlan(
        role_identity="游走节奏中单",
        skill_tips="主Q副W",
        early_game="推线游走",
        mid_game="抓边控龙",
        late_game="E先手开团",
        teamfight_plan="侧面找机会",
        compact_memory="阿狸中单游走节奏",
    )

    with (
        patch.object(overlay, "show_status") as m_status,
        patch.object(overlay, "show_champ_picks") as m_picks,
        patch.object(overlay, "show_pregame_plan") as m_plan,
        patch.object(runner._pregame_advisor, "recommend_champions", side_effect=_fake_recommend),
        patch.object(runner._pregame_advisor, "generate_plan_from_draft", return_value=plan),
        patch.object(runner._session, "warm_session"),
        patch.object(runner._lcu, "fetch_champ_select", return_value=pick_draft),
    ):
        runner._handle_pregame(manual_now=False)
        assert done_evt.wait(timeout=2.0)
        # Wait briefly for worker thread to finish delivering show_champ_picks
        for _ in range(20):
            if m_picks.called:
                break
            import time
            time.sleep(0.02)

        assert m_status.call_count == 0
        m_picks.assert_called_once_with(advice)

    with (
        patch.object(overlay, "show_status") as m_status,
        patch.object(overlay, "show_pregame_plan") as m_plan,
        patch.object(runner._pregame_advisor, "generate_plan_from_draft", return_value=plan),
        patch.object(runner._session, "warm_session"),
        patch.object(runner._lcu, "fetch_champ_select", return_value=final_draft),
    ):
        runner._handle_pregame(manual_now=False)
        assert m_status.call_count == 0
        m_plan.assert_called_once_with(plan, champion="阿狸")


def test_pregame_persistent_display_and_hide_on_lobby_exit() -> None:
    from lol_coach.main import LiveCoachRunner

    cfg = load_config()
    assert cfg.overlay.pregame_display_seconds == 0.0
    assert OverlayConfig().pregame_display_seconds == 0.0

    cfg.archive.enabled = False
    overlay = ClickThroughOverlay(cfg.overlay)
    runner = LiveCoachRunner(cfg, overlay)

    with (
        patch.object(overlay, "hide") as m_hide,
        patch.object(runner._lcu, "fetch_champ_select", return_value=None),
        patch.object(runner._lcu, "get_gameflow_phase", return_value="Lobby"),
    ):
        # Not in champ select yet -> do not hide unrelated status messages
        runner._handle_pregame(manual_now=False)
        assert m_hide.call_count == 0

        # Exiting champ select (e.g. dodge) -> hide the persistent pre-game card
        runner._in_champ_select = True
        runner._handle_pregame(manual_now=False)
        assert m_hide.call_count == 1
        assert runner._in_champ_select is False


def test_matchup_stats_provider_and_prompt_injection(tmp_path: Path) -> None:
    from lol_coach.matchup_stats import MatchupStatsProvider

    provider = MatchupStatsProvider(enabled=True, tier="emerald_plus", timeout_sec=2.0, cache_dir=tmp_path)
    provider.register_champ_map(
        {
            103: "阿狸",
            163: "岩雀",
            61: "奥莉安娜",
            234: "佛耶戈",
            64: "李青",
            517: "塞拉斯",
            245: "艾克",
            127: "丽桑卓",
        }
    )
    provider._ddragon_loaded = True

    draft = _sample_mock_champ_select(finalized=False)
    # In mock draft: my_pos=middle, ally_jg=佛耶戈(234), enemy_mid=奥莉安娜(61), enemy_jg=李青(64), ban includes 塞拉斯(517)
    fake_counters = {
        (61, "mid"): [
            # enemy(61) wins 4500/10000 vs 阿狸(103) -> our 阿狸 wr = 55.0%
            {"champion_id": 103, "play": 10000, "win": 4500},
            # enemy(61) wins 4700/10000 vs 岩雀(163) -> our 岩雀 wr = 53.0%
            {"champion_id": 163, "play": 10000, "win": 4700},
            # banned champ 塞拉斯(517) should be filtered out
            {"champion_id": 517, "play": 8000, "win": 3000},
            # top non-pool counter 艾克(245) -> our wr = 56.0%
            {"champion_id": 245, "play": 5000, "win": 2200},
        ],
        (64, "jungle"): [
            # enemy(64) wins 4800/10000 vs 佛耶戈(234) -> our 佛耶戈 wr = 52.0%
            {"champion_id": 234, "play": 10000, "win": 4800},
        ],
    }
    fake_synergies = {
        (234, "jungle"): [
            {"synergy_champion_id": 127, "synergy_position": "MID", "play": 9200, "win_rate": 0.528},
            {"synergy_champion_id": 103, "synergy_position": "MID", "play": 17000, "win_rate": 0.512},
            {"synergy_champion_id": 517, "synergy_position": "MID", "play": 6000, "win_rate": 0.550},  # banned
        ],
        (61, "mid"): [
            {"synergy_champion_id": 64, "synergy_position": "JUNGLE", "play": 8500, "win_rate": 0.504},
        ],
    }

    with (
        patch.object(provider, "_fetch_counters", side_effect=lambda cid, pos: fake_counters.get((cid, pos), [])),
        patch.object(provider, "_fetch_synergies", side_effect=lambda cid, pos: fake_synergies.get((cid, pos), [])),
    ):
        ctx = provider.build_draft_context(draft)

    assert ctx["source"] == "OP.GG(emerald_plus)"
    lane = ctx["lane_matchup"]
    assert lane["enemy_lane_champ"] == "奥莉安娜"
    assert lane["pool_vs_enemy"][0].startswith("阿狸 55.0%")
    assert any(x.startswith("岩雀 53.0%") for x in lane["pool_vs_enemy"])
    assert all("塞拉斯" not in x for x in lane["top_counters"])
    assert lane["top_counters"][0].startswith("艾克 56.0%")

    mj = ctx["mid_jungle_2v2"]
    assert mj["best_mid_with_ally_jg"]["ally_jungle"] == "佛耶戈"
    assert mj["best_mid_with_ally_jg"]["top_synergies"][0].startswith("丽桑卓 52.8%")
    assert all("塞拉斯" not in x for x in mj["best_mid_with_ally_jg"]["top_synergies"])
    assert mj["enemy_pair_synergy"].startswith("奥莉安娜+李青 50.4%")
    assert mj["jungle_matchup"].startswith("佛耶戈 vs 李青 52.0%")

    # Disabled provider returns empty dict
    disabled = MatchupStatsProvider(enabled=False)
    assert disabled.build_draft_context(draft) == {}

    # Verify AgyPreGameAdvisor injects matchup_stats into prompt
    cfg = load_config()
    assert cfg.pregame.matchup_stats_enabled is True
    assert cfg.pregame.matchup_stats_tier == "emerald_plus"
    assert cfg.pregame.matchup_stats_timeout_sec == 3.5
    advisor = AgyPreGameAdvisor(cfg.agy, cwd=tmp_path, matchup_stats=provider)
    fake_pick_result = {
        "status": "SUCCESS",
        "structured_output": {
            "draft_summary": "缺AP先手",
            "swap_suggestion": "无需换位",
            "teammate_notes": "",
            "win_probability": 51,
            "winrate_assessment": "对位奥莉安娜占优，中野2v2不虚",
            "dodge_advice": "建议正常对局：中野节奏占优",
            "recommendations": [
                {"champion": "阿狸", "reason": "对位发条55%胜率且配佛耶戈2v2强"},
                {"champion": "岩雀", "reason": "对位发条53%且限制盲僧进场"},
            ],
            "unfamiliar_recommendations": [
                {"champion": "艾克", "reason": "对位发条56%胜率线权压制"},
                {"champion": "丽桑卓", "reason": "配佛耶戈中野2v2胜率52.8%"},
                {"champion": "加里奥", "reason": "支援快保中野2v2强度"},
            ],
        },
    }
    with (
        patch.object(provider, "_fetch_counters", side_effect=lambda cid, pos: fake_counters.get((cid, pos), [])),
        patch.object(provider, "_fetch_synergies", side_effect=lambda cid, pos: fake_synergies.get((cid, pos), [])),
        patch.object(advisor._pick_proc, "start"),
        patch.object(advisor._pick_proc, "is_alive", return_value=False),
        patch.object(advisor._pick_proc, "send_turn", return_value=fake_pick_result) as m_send,
    ):
        advice = advisor.recommend_champions(draft)
        assert advice.recommendations[0].champion == "阿狸"
        sent_prompt = m_send.call_args.args[0]
        assert "【外部对位胜率与中野2v2数据】" in sent_prompt
        assert "艾克 56.0%" in sent_prompt
        assert "丽桑卓 52.8%" in sent_prompt


def test_ingame_prompt_is_data_only_and_next_step_focused(tmp_path: Path) -> None:
    cfg = AgyConfig(model="gemini-4-hydrogen-low", frames_dir=tmp_path / "frames")
    session = AgyCoachSession(cfg, cwd=tmp_path)
    snap = parse_all_game_data(_sample_mock_raw_game_data(), TriggerConfig())
    screen_file = generate_mock_screen(tmp_path / "frames" / "screen_t0740.jpg")

    prompt = session._build_prompt(
        snapshot=snap,
        trigger_reason="小龙还有约50秒刷新，提前布局兵线、回城与视野",
        screen_path=screen_file,
        is_opening=False,
        is_manual=False,
    )
    assert "未来 20~45 秒" in prompt
    assert "禁止调用任何工具" in prompt
    assert "read_file(medium" not in prompt
    assert str(screen_file.resolve()) not in prompt


def test_trigger_teamfight_conversion_and_55s_objective_lead() -> None:
    cfg = TriggerConfig(min_cooldown_sec=25.0, periodic_fallback_sec=60.0, objective_lead_sec=55)
    trigger = EventTrigger(cfg)
    raw = _sample_mock_raw_game_data()
    raw["gameData"]["gameTime"] = 20.0
    raw["events"]["Events"] = [{"EventID": 1, "EventName": "GameStart", "EventTime": 0.0}]
    trigger.evaluate(parse_all_game_data(raw, cfg))

    # 2 kills within 15s triggers post-fight resource conversion (fast 2-5s response)
    raw["gameData"]["gameTime"] = 60.0
    raw["events"]["Events"].extend(
        [
            {"EventID": 2, "EventName": "ChampionKill", "EventTime": 55.0},
            {"EventID": 3, "EventName": "ChampionKill", "EventTime": 58.0},
        ]
    )
    d_tf = trigger.evaluate(parse_all_game_data(raw, cfg))
    assert d_tf.should_analyze
    assert "团战" in d_tf.reason

    # Dragon at 300s -> 250s (50s remaining) triggers 55s lead warning
    raw["gameData"]["gameTime"] = 250.0
    d_obj = trigger.evaluate(parse_all_game_data(raw, cfg))
    assert d_obj.should_analyze
    assert "小龙" in d_obj.reason


def test_check_decision_staleness_guards_latency_death_and_objective() -> None:
    cfg = TriggerConfig()
    raw_before = _sample_mock_raw_game_data()
    snap_before = parse_all_game_data(raw_before, cfg)

    fast_dec = CoachDecision(
        should_notify=True,
        urgency="medium",
        direction="推完中线回城补装，提前占小龙视野",
        reason="小龙50秒刷新且手里有1150金",
        next_objective="小龙 0:50",
        duration_sec=4.2,
    )
    assert _check_decision_staleness(snap_before, snap_before, fast_dec, "小龙还有约50秒刷新") == ""

    # Slow automatic decision (>12s) suppressed, manual decision allowed
    slow_dec = CoachDecision(
        should_notify=True,
        urgency="medium",
        direction="推完中线回城",
        reason="耗时过长测试",
        next_objective="小龙",
        duration_sec=13.5,
    )
    assert "耗时过长" in _check_decision_staleness(snap_before, snap_before, slow_dec, "定时规划")
    assert _check_decision_staleness(snap_before, snap_before, slow_dec, "手动触发", is_manual=True) == ""

    # Player died during analysis
    raw_dead = _sample_mock_raw_game_data()
    for p in raw_dead["allPlayers"]:
        if p["championName"] == "Ahri":
            p["isDead"] = True
    snap_dead = parse_all_game_data(raw_dead, cfg)
    assert "阵亡" in _check_decision_staleness(snap_before, snap_dead, fast_dec, "定时规划")

    # Dragon killed during dragon-lead analysis
    raw_drake = _sample_mock_raw_game_data()
    killer_name = snap_before.enemies[-1].name
    raw_drake["events"]["Events"].append(
        {"EventID": 99, "EventName": "DragonKill", "EventTime": 745.0, "KillerName": killer_name, "DragonType": "Fire"}
    )
    snap_drake = parse_all_game_data(raw_drake, cfg)
    assert "小龙" in _check_decision_staleness(snap_before, snap_drake, fast_dec, "小龙还有约75秒刷新")


def test_item_catalog_real_total_gold_turret_variants_and_mana_pct() -> None:
    cfg = TriggerConfig()
    catalog = ItemPriceCatalog()
    catalog._index_payload(
        {
            "6657": {"gold": {"total": 2600}, "tags": ["Health", "Mana", "SpellDamage"]},
            "3157": {"gold": {"total": 3250}, "tags": ["Armor", "SpellDamage"]},
            "2003": {"gold": {"total": 50}, "tags": ["Consumable"]},
        }
    )

    raw = _sample_mock_raw_game_data()
    raw["activePlayer"]["championStats"]["resourceType"] = "MANA"
    raw["activePlayer"]["championStats"]["resourceValue"] = 320.0
    raw["activePlayer"]["championStats"]["resourceMax"] = 800.0
    for p in raw["allPlayers"]:
        if p["championName"] == "Ahri":
            # Live API reports combine cost (e.g. 600g), NOT total gold (2600g)!
            p["items"] = [
                {"itemID": 6657, "displayName": "时光之杖", "price": 600, "count": 1},
                {"itemID": 2003, "displayName": "生命药水", "price": 50, "count": 1},
            ]

    # Add Order/Chaos and killer-fallback turret kills
    ally_name = raw["allPlayers"][0]["riotId"]
    raw["events"]["Events"].extend(
        [
            {"EventID": 101, "EventName": "TurretKilled", "EventTime": 700.0, "TurretKilled": "Turret_Chaos_C_05_A", "KillerName": "Minion_T100"},
            {"EventID": 102, "EventName": "TurretKilled", "EventTime": 710.0, "TurretKilled": "Turret_Order_C_05_A", "KillerName": "Minion_T200"},
            {"EventID": 103, "EventName": "TurretKilled", "EventTime": 720.0, "TurretKilled": "UnknownTowerFormat", "KillerName": ally_name},
        ]
    )

    snap = parse_all_game_data(raw, cfg, item_catalog=catalog)
    assert snap.active_major_items == ["时光之杖"]
    assert snap.active_resource_pct == 40
    me = next(p for p in snap.allies if p.champion == "Ahri")
    assert me.item_gold == 2650
    assert snap.objectives.ally_turrets_taken >= 2
    assert snap.objectives.enemy_turrets_taken >= 1

    compact = snap.to_compact_dict()
    assert compact["me"]["mp_pct"] == 40
    assert compact["me"]["items"] == ["时光之杖"]


def test_agy_coach_session_retries_once_on_broken_pipe(tmp_path: Path) -> None:
    schema_file = tmp_path / "schema.json"
    schema_file.write_text(json.dumps({"type": "object"}), encoding="utf-8")
    cfg = AgyConfig(model="gemini-4-hydrogen-low", frames_dir=tmp_path / "frames", schema_path=schema_file)
    session = AgyCoachSession(cfg, cwd=tmp_path)
    snap = parse_all_game_data(_sample_mock_raw_game_data(), TriggerConfig())

    broken = {"status": "ERROR", "error": "写入 agy stdin 失败: [Errno 32] Broken pipe"}
    ok = {
        "status": "SUCCESS",
        "structured_output": {
            "should_notify": True,
            "urgency": "medium",
            "direction": "推完中线占小龙视野",
            "reason": "重连后恢复正常",
            "next_objective": "小龙 0:40",
        },
    }
    with (
        patch.object(session, "start") as m_start,
        patch.object(session, "close") as m_close,
        patch.object(session, "_send_turn", side_effect=[broken, ok]) as m_send,
    ):
        dec = session.analyze(snap, "重大事件: DragonKill", None)

    assert not dec.raw_error
    assert dec.should_notify is True
    assert dec.direction == "推完中线占小龙视野"
    assert m_send.call_count == 2
    assert m_close.call_count == 1
    assert m_start.call_count == 2


def test_archive_finish_match_uses_fallback_result_when_disconnected(tmp_path: Path) -> None:
    mgr = MatchArchiveManager(
        ArchiveConfig(enabled=True, matches_dir=tmp_path / "matches", archive_frames=False),
        AgyConfig(model="gemini-4-hydrogen-low"),
    )
    snap = parse_all_game_data(_sample_mock_raw_game_data(), TriggerConfig())
    mgr.start_live_match(snap)
    out_dir = mgr.finish_match(end_reason="client_disconnected", fallback_result="Lose")
    assert out_dir is not None
    record = load_archived_match(tmp_path / "matches", out_dir.name)
    assert record is not None
    assert record["result"] == "Lose"


def test_setup_logging_creates_rotating_app_and_error_logs(tmp_path: Path) -> None:
    import logging
    from lol_coach.logging_utils import setup_logging

    log_dir = tmp_path / "logs"
    setup_logging(log_dir=log_dir, max_bytes=1200, backup_count=2)
    try:
        test_logger = logging.getLogger("lol_coach.test_rotation")
        test_logger.info("info_only_marker")
        for i in range(40):
            test_logger.warning("warn_marker_%02d %s", i, "x" * 60)
        test_logger.error("error_marker_final")
    finally:
        # Flush and detach test file handlers so tmp_path cleans up cleanly on Windows
        setup_logging(log_dir=None)

    app_log = (log_dir / "app.log").read_text(encoding="utf-8")
    err_log = (log_dir / "error.log").read_text(encoding="utf-8")
    assert "error_marker_final" in app_log
    assert "error_marker_final" in err_log
    assert "info_only_marker" not in err_log
    assert (log_dir / "error.log.1").exists()


def test_lcu_disconnect_clears_local_puuid_and_keeps_hidden_puuid_lineup() -> None:
    client = LcuClient(PreGameConfig())
    client._local_puuid = "old-account-puuid-12345"
    client._disconnect()
    assert client._local_puuid == ""

    raw_session = {
        "gameData": {
            "teamOne": [
                {"puuid": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "championId": 103, "selectedPosition": "MIDDLE"},
            ],
            "teamTwo": [
                {"puuid": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb", "championId": 64, "selectedPosition": "JUNGLE"},
                {"puuid": "", "championId": 76, "selectedPosition": "TOP"},
            ],
        }
    }
    champ_map = {103: "阿狸", 64: "盲僧", 76: "狂野女猎手"}
    allies, enemies = parse_gameflow_lineup(raw_session, "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", champ_map)
    assert len(allies) == 1
    assert len(enemies) == 2
    assert enemies[1]["champion"] == "狂野女猎手"
    assert enemies[1]["puuid"] == ""


def test_archive_heals_unknown_player_records_stale_reason_and_drops_dodged_draft(tmp_path: Path) -> None:
    matches_dir = tmp_path / "matches"

    # 1. Dodged draft removed when keep_dodged_drafts=False
    mgr_drop = MatchArchiveManager(
        ArchiveConfig(enabled=True, matches_dir=matches_dir, archive_frames=False, keep_dodged_drafts=False),
        AgyConfig(model="gemini-4-hydrogen-low"),
    )
    mgr_drop.record_champ_pick(
        _sample_mock_champ_select(finalized=False),
        ChampPickAdvice(draft_summary="秒退局", recommendations=[ChampRecommendation("阿狸", "稳")]),
    )
    assert mgr_drop.current_match_dir is not None and mgr_drop.current_match_dir.exists()
    dropped_dir = mgr_drop.current_match_dir
    assert mgr_drop.finish_pregame_only("phase:Lobby") is None
    assert not dropped_dir.exists()

    # 2. Unknown initial snapshot self-heals on valid snapshot + stale_reason persists
    mgr = MatchArchiveManager(
        ArchiveConfig(enabled=True, matches_dir=matches_dir, archive_frames=False, keep_dodged_drafts=False),
        AgyConfig(model="gemini-4-hydrogen-low"),
    )
    raw_unk = _sample_mock_raw_game_data()
    raw_unk["activePlayer"]["summonerName"] = ""
    raw_unk["allPlayers"] = []
    snap_unk = parse_all_game_data(raw_unk, TriggerConfig())
    assert snap_unk.active_champion == "Unknown"

    unk_dir = mgr.start_live_match(snap_unk)
    assert unk_dir is not None and "Unknown" in unk_dir.name

    snap_ok = parse_all_game_data(_sample_mock_raw_game_data(), TriggerConfig())
    mgr.update_latest_snapshot(snap_ok)
    assert mgr.current_match_dir is not None and "Ahri" in mgr.current_match_dir.name

    stale_dec = CoachDecision(
        should_notify=False,
        urgency="medium",
        next_objective="小龙 0:40",
        direction="先推中线再占河道",
        reason="耗时过长被抑制",
        duration_sec=17.5,
    )
    mgr.record_analysis(
        snapshot=snap_ok,
        trigger_reason="小龙刷新预警",
        decision=stale_dec,
        screen_path=None,
        stale_reason="分析耗时过长(17.5s>16s)",
    )
    out_dir = mgr.finish_match(end_reason="game_end", final_snapshot=snap_ok)
    assert out_dir is not None
    detail = load_archived_match(matches_dir, out_dir.name)
    assert detail is not None
    assert detail["player"]["champion"] == "Ahri"
    assert detail["analyses"][0]["stale_reason"] == "分析耗时过长(17.5s>16s)"
    assert "已拦截(分析耗时过长(17.5s>16s))" in detail["report_md"]


def test_recent_events_translate_actors_and_structures_and_no_wrong_active_fallback() -> None:
    raw = _sample_mock_raw_game_data()
    enemy_mid = raw["allPlayers"][7]["riotId"].split("#", 1)[0]
    raw["gameData"]["gameTime"] = 1150.0
    raw["events"]["Events"].extend(
        [
            {
                "EventID": 90,
                "EventName": "ChampionKill",
                "EventTime": 1120.0,
                "KillerName": "MePlayer",
                "VictimName": enemy_mid,
            },
            {
                "EventID": 91,
                "EventName": "TurretKilled",
                "EventTime": 1130.0,
                "TurretKilled": "Turret_TChaos_L1_P1_2220646803_0_1073742049",
                "KillerName": "MePlayer",
            },
            {
                "EventID": 92,
                "EventName": "InhibKilled",
                "EventTime": 1140.0,
                "InhibKilled": "Inhib_TChaos_L2_P1_2351107073_0_1073741993",
            },
            {
                "EventID": 93,
                "EventName": "TurretKilled",
                "EventTime": 1145.0,
                "TurretKilled": "Turret_TChaos_L1_P5_342097928_0_1073741909",
                "KillerName": "MePlayer",
            },
        ]
    )
    snap = parse_all_game_data(raw, TriggerConfig())
    events = snap.to_compact_dict()["recent_events"]
    assert any("己方Ahri 击杀 敌方" in e for e in events)
    assert any("推塔: 敌方中路高地塔 (by 己方Ahri)" in e for e in events)
    assert any("破水晶: 敌方上路水晶" in e for e in events)
    assert any("推塔: 敌方门牙塔 (by 己方Ahri)" in e for e in events)

    # Empty activePlayer IDs must NOT silently fall back to allPlayers[0]
    raw_empty_active = _sample_mock_raw_game_data()
    raw_empty_active["activePlayer"]["summonerName"] = ""
    raw_empty_active["activePlayer"].pop("riotId", None)
    raw_empty_active["activePlayer"].pop("riotIdGameName", None)
    snap_empty = parse_all_game_data(raw_empty_active, TriggerConfig())
    assert snap_empty.active_champion == "Unknown"


def test_trigger_objective_warning_not_swallowed_during_cooldown() -> None:
    cfg = TriggerConfig(min_cooldown_sec=25.0, periodic_fallback_sec=60.0, objective_lead_sec=55, first_dragon_sec=300)
    trigger = EventTrigger(cfg)

    raw = _sample_mock_raw_game_data()
    raw["events"]["Events"] = []

    # Opening trigger at 0:20
    raw["gameData"]["gameTime"] = 20.0
    assert trigger.evaluate(parse_all_game_data(raw, cfg)).is_opening is True

    # Manual trigger at 235s puts trigger into 25s cooldown until 260s
    raw["gameData"]["gameTime"] = 235.0
    assert trigger.evaluate(parse_all_game_data(raw, cfg), manual_requested=True).is_manual is True

    # At 250s (next_dragon_in=50s <= 55s), still in cooldown: must NOT swallow warning
    raw["gameData"]["gameTime"] = 250.0
    assert trigger.evaluate(parse_all_game_data(raw, cfg)).should_analyze is False

    # At 265s (next_dragon_in=35s, cooldown expired): dragon warning must fire
    raw["gameData"]["gameTime"] = 265.0
    dec = trigger.evaluate(parse_all_game_data(raw, cfg))
    assert dec.should_analyze is True
    assert "小龙" in dec.reason


def test_session_preserves_warm_idle_process_and_defers_last_direction(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    schema_file = tmp_path / "schema.json"
    schema_file.write_text(json.dumps({"type": "object"}), encoding="utf-8")
    cfg = AgyConfig(model="gemini-4-hydrogen-low", frames_dir=tmp_path / "frames", schema_path=schema_file)
    session = AgyCoachSession(cfg, cwd=tmp_path)

    fake_proc = MagicMock()
    fake_proc.poll.return_value = None
    session._proc = fake_proc
    session._turns_in_session = 0

    # Entering match with keep_pregame_plan=True keeps warm 0-turn process alive
    with patch.object(session, "close") as m_close:
        session.reset_match(keep_pregame_plan=True)
        assert m_close.call_count == 0

    # After turns have been consumed, reset_match closes it
    session._turns_in_session = 2
    with patch.object(session, "close") as m_close:
        session.reset_match(keep_pregame_plan=True)
        assert m_close.call_count == 1

    # analyze() must not record _last_direction until mark_notified() is called
    snap = parse_all_game_data(_sample_mock_raw_game_data(), TriggerConfig())
    ok = {
        "status": "SUCCESS",
        "structured_output": {
            "should_notify": True,
            "urgency": "high",
            "direction": "推完中线占小龙视野",
            "reason": "小龙即将刷新",
            "next_objective": "小龙 0:40",
        },
    }
    with patch.object(session, "start"), patch.object(session, "_send_turn", return_value=ok):
        dec = session.analyze(snap, "小龙刷新预警", None)
    assert dec.should_notify is True
    assert session._last_direction == ""
    session.mark_notified(dec.direction)
    assert session._last_direction == "推完中线占小龙视野"


def test_screen_capturer_handles_capture_error_gracefully(tmp_path: Path) -> None:
    from lol_coach.config import CaptureConfig, DisplayConfig
    from lol_coach.vision import ScreenCapturer

    capturer = ScreenCapturer(
        DisplayConfig(),
        CaptureConfig(only_when_lol_foreground=False),
        tmp_path / "frames",
    )
    with patch.object(capturer, "_capture_fullscreen", side_effect=RuntimeError("GDI grab failed")):
        assert capturer.capture_for_analysis(120.0, force=True) is None


def test_vision_session_prompt_and_structured_output(tmp_path: Path) -> None:
    vision_schema = tmp_path / "vision_schema.json"
    vision_schema.write_text(json.dumps({"type": "object"}), encoding="utf-8")
    screen_file = generate_mock_screen(tmp_path / "frames" / "screen_t0740.jpg")

    cfg = AgyConfig(
        model="gemini-4-hydrogen-low",
        vision_enabled=True,
        frames_dir=tmp_path / "frames",
        vision_schema_path=vision_schema,
    )
    vs = AgyVisionSession(cfg, cwd=tmp_path)
    snap = parse_all_game_data(_sample_mock_raw_game_data(), TriggerConfig())

    fake_result = {
        "status": "SUCCESS",
        "structured_output": {
            "should_notify": True,
            "urgency": "high",
            "next_minute_action": "推完下波中线立刻回城补真眼，提前占小龙河道",
            "missing_prediction": "打野李青消失，大概率刷完上半区转中/河道；中单发条可能回城补装",
            "reason": "小地图红方打野中路未露头，小龙40秒后刷新",
            "next_objective": "小龙 0:40",
        },
    }
    with (
        patch.object(vs._proc, "start") as m_start,
        patch.object(vs._proc, "is_alive", return_value=False),
        patch.object(vs._proc, "send_turn", return_value=fake_result) as m_send,
    ):
        res = vs.analyze(snap, "小龙刷新预警", screen_file, is_manual=False)

    assert m_start.call_count == 1
    sent_prompt = m_send.call_args.args[0]
    assert "read_file" in sent_prompt
    assert str(screen_file.resolve()) in sent_prompt
    assert "一分钟后" in sent_prompt
    assert "Coach Curtis 战术核心法则" in sent_prompt
    assert "ep01-recall-timings.md" in sent_prompt
    assert "ep05-jungle-tracking.md" in sent_prompt
    assert "敌方打野=" in sent_prompt
    assert "敌方中路=" in sent_prompt
    assert res.should_notify is True
    assert res.urgency == "high"
    assert "小龙河道" in res.next_minute_action
    assert "李青" in res.missing_prediction
    assert res.next_objective == "小龙 0:40"


def test_vision_staleness_overlay_and_archive_integration(tmp_path: Path) -> None:
    snap = parse_all_game_data(_sample_mock_raw_game_data(), TriggerConfig())
    slow_vision = VisionAnalysis(
        should_notify=True,
        urgency="medium",
        next_minute_action="下波线推进后先控上半区河道视野",
        missing_prediction="打野李青消失，大概率在下半区刷野；中单发条在线",
        reason="小地图未见敌方打野",
        next_objective="视野预判",
        duration_sec=50.0,
    )
    assert "耗时过长" in _check_vision_staleness(snap, slow_vision, is_manual=False, max_stale_sec=45.0)
    assert _check_vision_staleness(snap, slow_vision, is_manual=True, max_stale_sec=45.0) == ""

    raw_ended = _sample_mock_raw_game_data()
    raw_ended["events"]["Events"].append({"EventID": 99, "EventName": "GameEnd", "EventTime": 800.0, "Result": "Win"})
    snap_ended = parse_all_game_data(raw_ended, TriggerConfig())
    assert _check_vision_staleness(snap_ended, slow_vision, is_manual=True, max_stale_sec=45.0) == "对局已结束"

    # Overlay records vision entry with kind="vision" & missing_prediction
    ov = ClickThroughOverlay(OverlayConfig(history_max_items=4), plan_hotkey="f7")
    ov._record_vision(slow_vision, "12:20")
    assert len(ov._decision_history) == 1
    assert ov._decision_history[0].kind == "vision"
    assert "李青" in ov._decision_history[0].missing_prediction

    # Archive records vision analysis and reuses the same frame file without duplicating
    archive_cfg = ArchiveConfig(enabled=True, matches_dir=tmp_path / "matches", archive_frames=True)
    agy_cfg = AgyConfig(model="gemini-4-hydrogen-low", frames_dir=tmp_path / "frames")
    mgr = MatchArchiveManager(archive_cfg, agy_cfg)
    mgr.start_live_match(snap)

    shot = generate_mock_screen(tmp_path / "frames" / "screen_t0740_12345.jpg")
    mgr.record_analysis(
        snap,
        trigger_reason="定时巡检",
        decision=CoachDecision(True, "medium", "推中线回城", "经济够大件", "回城", duration_sec=2.1),
        screen_path=shot,
    )
    match_dir = mgr.record_vision_analysis(
        snap,
        trigger_reason="定时巡检",
        vision=slow_vision,
        screen_path=shot,
    )
    assert match_dir is not None
    frames_in_archive = list((match_dir / "frames").glob("*.jpg"))
    assert len(frames_in_archive) == 1  # Reused frame without duplicating

    detail = load_archived_match(tmp_path / "matches", match_dir.name)
    assert detail is not None
    assert len(detail["analyses"]) == 2
    assert detail["analyses"][1]["kind"] == "vision"
    assert detail["analyses"][1]["decision"]["missing_prediction"] == slow_vision.missing_prediction
    assert "视野预判" in detail["report_md"]
    assert "1分钟后行动" in detail["report_md"]
    assert "敌方消失预测（打野/中路）" in detail["report_md"]


def test_runner_async_vision_coalesces_latest_frame_and_cancels_on_reset(tmp_path: Path) -> None:
    import threading

    cfg = load_config()
    cfg.archive.enabled = False
    cfg.agy.vision_enabled = True
    ov = ClickThroughOverlay(cfg.overlay, plan_hotkey="f7")
    runner = LiveCoachRunner(cfg, ov)
    runner._in_game = True

    snap = parse_all_game_data(_sample_mock_raw_game_data(), TriggerConfig())
    f1 = generate_mock_screen(tmp_path / "screen_1.jpg")
    f2 = generate_mock_screen(tmp_path / "screen_2.jpg")
    f3 = generate_mock_screen(tmp_path / "screen_3.jpg")

    started = threading.Event()
    release = threading.Event()
    analyzed_files: list[str] = []

    def fake_analyze(snapshot, trigger_reason, screen_path, *, minimap_path=None, is_manual=False):
        analyzed_files.append(screen_path.name)
        assert minimap_path is not None and minimap_path.exists()
        if screen_path.name == "screen_1.jpg":
            started.set()
            release.wait(timeout=3.0)
        return VisionAnalysis(
            should_notify=True,
            urgency="medium",
            next_minute_action="推线控视野",
            missing_prediction="打野李青大概率在上半区",
            reason="小地图视野",
            next_objective="视野预判",
            duration_sec=1.5,
        )

    with (
        patch.object(runner._vision_session, "analyze", side_effect=fake_analyze),
        patch.object(runner._collector, "fetch", return_value=snap),
        patch.object(runner._overlay, "show_vision_analysis") as m_show,
    ):
        runner._dispatch_vision_analysis(snapshot=snap, trigger_reason="t1", screen_path=f1, is_manual=False)
        assert started.wait(timeout=2.0)
        # While f1 is in flight, dispatch f2 then f3 -> f2 should be coalesced away, only f3 runs next
        runner._dispatch_vision_analysis(snapshot=snap, trigger_reason="t2", screen_path=f2, is_manual=False)
        runner._dispatch_vision_analysis(snapshot=snap, trigger_reason="t3", screen_path=f3, is_manual=False)
        release.set()

        # Wait for worker to finish
        deadline = 0
        while runner._vision_in_flight and deadline < 100:
            threading.Event().wait(0.02)
            deadline += 1

    assert analyzed_files == ["screen_1.jpg", "screen_3.jpg"]
    assert m_show.call_count == 2


def test_mindset_config_and_learning_goals_toml_roundtrip(tmp_path: Path) -> None:
    cfg = load_config()
    assert cfg.mindset.pre_death_buffer_enabled is True
    assert cfg.mindset.review_rate_target_pct == 50

    tmp_cfg_path = tmp_path / "settings.toml"
    tmp_cfg_path.write_text("[mindset]\nlearning_goals = []\npre_death_buffer_enabled = true\n", encoding="utf-8")
    loaded = load_config(tmp_cfg_path)
    save_config_updates(
        loaded,
        {
            "learning_goals": ["推线前确认敌方打野位置", "落后时不强行1v2送头"],
            "pre_death_buffer_enabled": False,
        },
    )
    reloaded = load_config(tmp_cfg_path)
    assert reloaded.mindset.learning_goals == ["推线前确认敌方打野位置", "落后时不强行1v2送头"]
    assert reloaded.mindset.pre_death_buffer_enabled is False


def test_pre_death_ring_buffer_selects_lookback_frame(tmp_path: Path) -> None:
    from lol_coach.config import CaptureConfig, DisplayConfig, MindsetConfig
    from lol_coach.vision import ScreenCapturer

    capturer = ScreenCapturer(
        DisplayConfig(),
        CaptureConfig(only_when_lol_foreground=False),
        tmp_path / "frames",
        mindset_cfg=MindsetConfig(
            pre_death_buffer_enabled=True,
            pre_death_buffer_interval_sec=1.0,
            pre_death_buffer_size=3,
        ),
    )
    sample_img = Image.new("RGB", (320, 200), (20, 30, 40))
    with patch.object(capturer, "_capture_fullscreen", return_value=sample_img):
        assert capturer.maybe_buffer_frame(500.0, force=True) is True
        assert capturer.maybe_buffer_frame(505.0, force=True) is True
        assert capturer.maybe_buffer_frame(509.0, force=True) is True

    # Death at 510s -> 509s is too close (<3s), should pick 505s!
    out_path, captured_ts = capturer.save_pre_death_frame(510.0, min_lookback_sec=3.0)
    assert out_path is not None and out_path.is_file()
    assert captured_ts == 505.0
    assert out_path.name.startswith("predeath_t0505_")

    capturer.reset()
    none_path, none_ts = capturer.save_pre_death_frame(520.0)
    assert none_path is None and none_ts is None


def test_trigger_sets_is_death_and_curtis_prompts_include_goals_and_behind_anchor(tmp_path: Path) -> None:
    from lol_coach.agy_bridge import _build_behind_mindset_hint

    trig = EventTrigger(TriggerConfig(min_cooldown_sec=10.0))
    raw_alive = _sample_mock_raw_game_data()
    raw_alive["gameData"]["gameTime"] = 600.0
    snap_alive = parse_all_game_data(raw_alive, TriggerConfig())
    t_open = trig.evaluate(snap_alive)
    assert t_open.is_opening is True and t_open.is_death is False

    raw_dead = _sample_mock_raw_game_data()
    raw_dead["gameData"]["gameTime"] = 630.0
    for p in raw_dead["allPlayers"]:
        if p["championName"] == "Ahri":
            p["isDead"] = True
            p["scores"]["deaths"] = 4
        if p["position"] == "JUNGLE" and p["team"] == "ORDER":
            p["scores"]["kills"] = 4
            p["scores"]["deaths"] = 1
            p["scores"]["assists"] = 5
    snap_dead = parse_all_game_data(raw_dead, TriggerConfig())
    t_death = trig.evaluate(snap_dead)
    assert t_death.should_analyze is True
    assert t_death.is_death is True

    hint = _build_behind_mindset_hint(snap_dead, is_death=True)
    assert "阵亡防Tilt窗口" in hint
    assert "逆风不投锚点" in hint
    assert "努力过度" in hint

    session = AgyCoachSession(
        AgyConfig(),
        cwd=tmp_path,
        learning_goals=["推线前确认敌方打野位置"],
    )
    prompt = session._build_prompt(
        snapshot=snap_dead,
        trigger_reason=t_death.reason,
        screen_path=None,
        is_opening=False,
        is_manual=False,
        is_death=True,
    )
    assert "本局学习目标" in prompt
    assert "推线前确认敌方打野位置" in prompt
    assert "Curtis 玩家心态与决策原则" in prompt
    assert "逆风不投锚点" in prompt


def test_death_review_archive_stats_and_web_api(tmp_path: Path) -> None:
    import httpx
    from lol_coach.archive import compute_review_stats, save_match_review
    from lol_coach.web_ui import CoachWebApp

    cfg = load_config()
    cfg.config_path = tmp_path / "settings.toml"
    cfg.config_path.write_text("[mindset]\nlearning_goals = []\n", encoding="utf-8")
    cfg.archive.matches_dir = tmp_path / "matches"
    cfg.agy.frames_dir = tmp_path / "frames"

    mgr = MatchArchiveManager(
        cfg.archive,
        cfg.agy,
        learning_goals=["压线前确认敌方打野位置"],
    )
    raw = _sample_mock_raw_game_data()
    snap = parse_all_game_data(raw, cfg.trigger)
    mgr.start_live_match(snap)

    pre_frame = generate_mock_screen(tmp_path / "predeath_t0732.jpg")
    death_frame = generate_mock_screen(tmp_path / "screen_t0740.jpg")
    mgr.record_analysis(
        snap,
        trigger_reason="己方阵亡，规划复活后转线与补装方向",
        decision=CoachDecision(
            should_notify=True,
            urgency="medium",
            direction="复活后吃安全线，别强开",
            reason="刚阵亡，等打野节奏",
            next_objective="稳住发育",
            duration_sec=1.5,
        ),
        screen_path=death_frame,
        is_death=True,
        pre_death_screen_path=pre_frame,
        pre_death_game_time_sec=732.0,
    )
    match_dir = mgr.finish_match(end_reason="game_end", final_snapshot=snap)
    assert match_dir is not None

    detail = load_archived_match(cfg.archive.matches_dir, match_dir.name)
    assert detail is not None
    assert detail["learning_goals"] == ["压线前确认敌方打野位置"]
    assert detail["analyses"][0]["is_death"] is True
    assert detail["analyses"][0]["pre_death_screenshot_exists"] is True
    assert "predeath_t0732.jpg" in detail["analyses"][0]["pre_death_screenshot_url"]

    # Save review via Web UI API and promote takeaway to next game learning goal
    app = CoachWebApp(cfg)
    host, port = app.start(host="127.0.0.1", port=0)
    try:
        base = f"http://{host}:{port}"
        resp = httpx.post(
            f"{base}/api/matches/{match_dir.name}/review",
            json={
                "goal_rating": "partial",
                "primary_tags": ["没看打野", "努力过度"],
                "death_notes": [
                    {
                        "index": 1,
                        "game_time": "12:20",
                        "tags": ["没看打野"],
                        "note": "推完中线没看盲僧位置被抓",
                    }
                ],
                "next_game_takeaway": "3:15前插河道眼，没看到打野不过河道",
                "set_as_next_goal": True,
            },
            timeout=5.0,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["goals_updated"] is True
        assert "3:15前插河道眼，没看到打野不过河道" in body["learning_goals"]
        assert "局后死亡复盘（Curtis 四步法）" in body["match"]["report_md"]
        assert "没看打野" in body["match"]["report_md"]

        matches_resp = httpx.get(f"{base}/api/matches", timeout=5.0)
        assert matches_resp.status_code == 200
        m_data = matches_resp.json()
        assert m_data["review_stats"]["recent_rate_pct"] == 100
        assert m_data["review_stats"]["meets_target"] is True
        assert m_data["review_stats"]["top_death_tags"][0]["tag"] == "努力过度" or m_data["review_stats"]["top_death_tags"][0]["tag"] == "没看打野"
    finally:
        app.stop()

    # Verify standalone helper too
    stats = compute_review_stats(list_archived_matches(cfg.archive.matches_dir), target_pct=50)
    assert stats["reviewed_total"] == 1
    assert save_match_review(cfg.archive.matches_dir, "nonexistent", {}) is None


def test_overlay_pregame_collapse_and_drag_behavior() -> None:
    from types import SimpleNamespace

    cfg = OverlayConfig(x=500, y=58, width=680, pregame_x=120, pregame_y=90)
    ov = ClickThroughOverlay(cfg, plan_hotkey="f7")
    assert (ov._pregame_x, ov._pregame_y) == (120, 90)
    assert ov._pregame_collapsed is False

    # 1. Dragging works in pre-game views and preserves in-game cfg.x / cfg.y
    ov._is_visible = True
    ov._current_view = "champ_picks"
    ov._on_drag_start(SimpleNamespace(x_root=200, y_root=150))  # type: ignore[arg-type]
    ov._on_drag_motion(SimpleNamespace(x_root=280, y_root=210))  # type: ignore[arg-type]
    ov._on_drag_end(SimpleNamespace(x_root=280, y_root=210))  # type: ignore[arg-type]
    assert (ov._pregame_x, ov._pregame_y) == (200, 150)
    assert (cfg.x, cfg.y) == (500, 58)

    # 2. Dragging is ignored during in-game views
    ov._current_view = "decision"
    ov._on_drag_start(SimpleNamespace(x_root=300, y_root=200))  # type: ignore[arg-type]
    ov._on_drag_motion(SimpleNamespace(x_root=450, y_root=320))  # type: ignore[arg-type]
    ov._on_drag_end(SimpleNamespace(x_root=450, y_root=320))  # type: ignore[arg-type]
    assert (ov._pregame_x, ov._pregame_y) == (200, 150)

    # 3. F7 / toggle_history_panel during champ_picks collapses & expands in-place
    ov._current_view = "champ_picks"
    ov._is_visible = True
    ov._toggle_history_panel()
    assert ov._pregame_collapsed is True
    ov._toggle_history_panel()
    assert ov._pregame_collapsed is False

    # 4. Collapsing pregame_plan updates _is_history_currently_open()
    ov._current_view = "pregame_plan"
    assert ov._is_history_currently_open() is True
    ov._toggle_history_panel()
    assert ov._pregame_collapsed is True
    assert ov._is_history_currently_open() is False
    ov._toggle_history_panel()
    assert ov._pregame_collapsed is False
    assert ov._is_history_currently_open() is True

    # 5. Hiding resets collapsed state for next lobby, but keeps dragged pre-game position
    ov._set_pregame_collapsed(True)
    ov._hide_main_window()
    assert ov._pregame_collapsed is False
    assert (ov._pregame_x, ov._pregame_y) == (200, 150)


def test_overlay_pregame_tk_layout_geometry_and_win32_style() -> None:
    import tkinter as tk

    cfg = OverlayConfig(x=500, y=58, width=680, plan_button_enabled=False)
    ov = ClickThroughOverlay(cfg, plan_hotkey="f7")

    try:
        root = tk.Tk()
    except tk.TclError:
        return  # Skip GUI test on headless displays

    try:
        root.withdraw()
        ov._root = root
        top_row = tk.Frame(root)
        top_row.pack(fill="x")
        ov._top_row = top_row
        ov._badge_lbl = tk.Label(top_row, text="")
        ov._badge_lbl.pack(side="left")
        ov._controls_frame = tk.Frame(top_row)
        ov._drag_lbl = tk.Label(ov._controls_frame, text="⋮⋮ 拖动")
        ov._drag_lbl.pack(side="left")
        ov._collapse_btn = tk.Label(ov._controls_frame, text="收起 ▴")
        ov._collapse_btn.pack(side="left")
        ov._direction_lbl = tk.Label(top_row, text="")
        ov._direction_lbl.pack(side="left", fill="x", expand=True)
        ov._bottom_row = tk.Frame(root)
        ov._bottom_row.pack(fill="x")
        ov._reason_lbl = tk.Label(ov._bottom_row, text="")
        ov._reason_lbl.pack(side="left")
        ov._meta_lbl = tk.Label(ov._bottom_row, text="")
        ov._meta_lbl.pack(side="right")
        ov._detail_frame = tk.Frame(root)

        with (
            patch.object(ov, "_apply_win32_noactivate") as m_noact,
            patch.object(ov, "_apply_win32_click_through") as m_ct,
        ):
            advice = ChampPickAdvice(
                draft_summary="缺稳定AP先手",
                recommendations=[ChampRecommendation("阿狸", "游走抓单强")],
                duration_sec=1.2,
            )
            ov._render_champ_picks(advice, duration_sec=0.0)
            assert m_noact.call_count == 1
            assert m_ct.call_count == 0
            assert ov._controls_frame.winfo_manager() == "pack"
            assert ov._detail_frame.winfo_manager() == "pack"
            assert ov._collapse_btn.cget("text") == "收起 ▴"

            # Drag to a new pre-game position & collapse
            ov._set_pregame_position(64, 140)
            ov._set_pregame_collapsed(True)
            assert ov._pregame_collapsed is True
            assert ov._collapse_btn.cget("text") == "展开 ▾"
            assert ov._detail_frame.winfo_manager() == ""
            assert ov._bottom_row.winfo_manager() == ""
            assert ov._direction_lbl.winfo_manager() == ""

            # Incoming BP update while collapsed stays collapsed at dragged position
            ov._render_champ_picks(advice, duration_sec=0.0)
            assert ov._pregame_collapsed is True
            assert ov._detail_frame.winfo_manager() == ""
            assert (ov._pregame_x, ov._pregame_y) == (64, 140)

            # Expand back restores detail rows
            ov._set_pregame_collapsed(False)
            assert ov._detail_frame.winfo_manager() == "pack"
            assert ov._bottom_row.winfo_manager() == "pack"

            # Transition to in-game decision switches back to click-through & hides pre-game controls
            ov._render_decision(
                CoachDecision(
                    should_notify=True,
                    urgency="medium",
                    direction="推中线控小龙",
                    reason="敌方打野在上路",
                    next_objective="小龙",
                ),
                game_time="08:00",
                duration_sec=0.0,
            )
            assert m_ct.call_count == 1
            assert ov._controls_frame.winfo_manager() == ""
            assert ov._pregame_collapsed is False
    finally:
        root.destroy()


def test_p0_reset_pregame_tracking_preserves_in_game_and_starts_match_once(tmp_path: Path) -> None:
    cfg = load_config()
    cfg.archive.enabled = True
    cfg.archive.matches_dir = tmp_path / "matches"
    cfg.agy.frames_dir = tmp_path / "frames"
    cfg.agy.vision_enabled = False
    cfg.pregame.enabled = False
    cfg.trigger.poll_interval_sec = 0.01

    ov = ClickThroughOverlay(cfg.overlay, plan_hotkey="f7")
    runner = LiveCoachRunner(cfg, ov)

    # Direct state-machine assertion: _reset_pregame_tracking must never reset _in_game
    runner._in_game = True
    runner._reset_pregame_tracking()
    assert runner._in_game is True

    # End-to-end loop assertion: 3 consecutive live polls must start_live_match exactly once
    runner._in_game = False
    snap = parse_all_game_data(_sample_mock_raw_game_data(), TriggerConfig())
    polls = 0

    def fake_fetch():
        nonlocal polls
        polls += 1
        if polls >= 4:
            runner._stop_event.set()
        return snap

    with (
        patch.object(runner._collector, "fetch", side_effect=fake_fetch),
        patch.object(runner._archive, "start_live_match", wraps=runner._archive.start_live_match) as m_start,
        patch.object(runner._session, "warm_session"),
        patch.object(runner, "_dispatch_macro_analysis"),
    ):
        runner._run_loop_inner()

    assert runner._in_game is True
    assert m_start.call_count == 1


def test_trigger_just_died_bypasses_regular_cooldown_and_preserves_is_death() -> None:
    trig = EventTrigger(TriggerConfig(min_cooldown_sec=25.0))
    raw_alive = _sample_mock_raw_game_data()
    raw_alive["gameData"]["gameTime"] = 600.0
    snap_alive = parse_all_game_data(raw_alive, TriggerConfig())
    t0 = trig.evaluate(snap_alive)
    assert t0.should_analyze is True and t0.is_opening is True

    # 5 seconds later (well inside 25s regular cooldown), player dies -> must bypass cooldown!
    raw_dead = _sample_mock_raw_game_data()
    raw_dead["gameData"]["gameTime"] = 605.0
    for p in raw_dead["allPlayers"]:
        if p["championName"] == "Ahri":
            p["isDead"] = True
            p["respawnTimer"] = 20.0
            p["scores"]["deaths"] = 2
    snap_dead = parse_all_game_data(raw_dead, TriggerConfig())
    t_death = trig.evaluate(snap_dead)
    assert t_death.should_analyze is True
    assert t_death.is_death is True

    # Simultaneous objective event + death on same tick -> still carries is_death=True
    trig2 = EventTrigger(TriggerConfig(min_cooldown_sec=25.0))
    trig2.evaluate(snap_alive)
    raw_both = _sample_mock_raw_game_data()
    raw_both["gameData"]["gameTime"] = 635.0
    for p in raw_both["allPlayers"]:
        if p["championName"] == "Ahri":
            p["isDead"] = True
            p["scores"]["deaths"] = 2
    raw_both["events"]["Events"].append(
        {"EventID": 50, "EventName": "BaronKill", "EventTime": 634.0, "KillerName": "JgEnemy"}
    )
    snap_both = parse_all_game_data(raw_both, TriggerConfig())
    t_both = trig2.evaluate(snap_both)
    assert t_both.should_analyze is True
    assert t_both.is_death is True


def test_vision_frame_pinning_and_hd_minimap_crop(tmp_path: Path) -> None:
    from lol_coach.config import CaptureConfig, DisplayConfig
    from lol_coach.vision import ScreenCapturer

    frames_dir = tmp_path / "frames"
    capturer = ScreenCapturer(
        DisplayConfig(),
        CaptureConfig(only_when_lol_foreground=False, max_saved_frames=2),
        frames_dir,
    )
    f1 = generate_mock_screen(frames_dir / "screen_t0100_00001.jpg", width=1680, height=1050)
    capturer.pin_frame(f1)

    # Create 3 newer frames so f1 falls outside max_saved_frames=2
    f2 = generate_mock_screen(frames_dir / "screen_t0200_00002.jpg", width=1680, height=1050)
    f3 = generate_mock_screen(frames_dir / "screen_t0300_00003.jpg", width=1680, height=1050)
    f4 = generate_mock_screen(frames_dir / "screen_t0400_00004.jpg", width=1680, height=1050)
    capturer._prune_old_frames()
    assert f1.exists()  # Pinned frame is protected!
    assert f4.exists()

    # HD minimap crop
    minimap = capturer.save_minimap_crop(f1)
    assert minimap is not None and minimap.exists()
    assert minimap.name.startswith("minimap_screen_t0100_00001")
    with Image.open(minimap) as m_img:
        assert m_img.size[0] == m_img.size[1]
        assert m_img.size[0] >= 250

    # Vision prompt includes HD minimap crop path
    snap = parse_all_game_data(_sample_mock_raw_game_data(), TriggerConfig())
    vs = AgyVisionSession(AgyConfig(), cwd=tmp_path)
    prompt = vs._build_prompt(
        snapshot=snap,
        trigger_reason="test",
        screen_path=f1,
        minimap_path=minimap,
        is_manual=False,
    )
    assert "高清小地图局部裁切路径" in prompt
    assert str(minimap.resolve()) in prompt

    # After unpinning, pruning removes f1
    capturer.unpin_frame(f1)
    capturer._prune_old_frames()
    assert not f1.exists()
    assert f2 is not None and f3 is not None


def test_runner_async_macro_and_pregame_plan_workers(tmp_path: Path) -> None:
    import threading
    from lol_coach.trigger import TriggerDecision

    cfg = load_config()
    cfg.archive.enabled = False
    cfg.agy.vision_enabled = False
    ov = ClickThroughOverlay(cfg.overlay, plan_hotkey="f7")
    runner = LiveCoachRunner(cfg, ov)
    runner._in_game = True

    snap = parse_all_game_data(_sample_mock_raw_game_data(), TriggerConfig())
    runner._set_latest_snap(snap)

    # 1. Async macro worker uses _latest_snap cache (never calls _collector.fetch) & coalesces latest
    started = threading.Event()
    release = threading.Event()
    seen_reasons: list[str] = []

    def fake_analyze(snapshot, trigger_reason, screen_path, is_opening=False, is_manual=False, is_death=False):
        seen_reasons.append(trigger_reason)
        if trigger_reason == "m1":
            started.set()
            release.wait(timeout=3.0)
        return CoachDecision(
            should_notify=True,
            urgency="medium",
            direction="推中线控河道",
            reason="节奏窗口",
            next_objective="小龙",
            duration_sec=1.0,
        )

    with (
        patch.object(runner._session, "analyze", side_effect=fake_analyze),
        patch.object(runner._collector, "fetch", side_effect=AssertionError("worker must not call fetch")),
        patch.object(runner._overlay, "show_decision") as m_show,
    ):
        runner._dispatch_macro_analysis(
            snapshot=snap,
            trigger=TriggerDecision(True, "m1"),
            screen_path=None,
            pre_death_path=None,
            pre_death_ts=None,
        )
        assert started.wait(timeout=2.0)
        runner._dispatch_macro_analysis(
            snapshot=snap,
            trigger=TriggerDecision(True, "m2"),
            screen_path=None,
            pre_death_path=None,
            pre_death_ts=None,
        )
        runner._dispatch_macro_analysis(
            snapshot=snap,
            trigger=TriggerDecision(True, "m3"),
            screen_path=None,
            pre_death_path=None,
            pre_death_ts=None,
        )
        release.set()
        for _ in range(100):
            if not runner._macro_in_flight:
                break
            threading.Event().wait(0.02)

    assert seen_reasons == ["m1", "m3"]
    assert m_show.call_count == 2

    # 2. Async BP Stage 2 plan worker attaches plan to session & vision session
    draft = _sample_mock_champ_select(finalized=True)
    fake_plan = PreGamePlan(
        role_identity="节奏中单",
        early_game="抢线控巢虫",
        mid_game="边线推线转中",
        late_game="大龙区抓单",
        teamfight_plan="侧翼秒C",
        compact_memory="抢线控龙",
        duration_sec=1.2,
    )
    with (
        patch.object(runner._pregame_advisor, "generate_plan_from_draft", return_value=fake_plan),
        patch.object(runner._session, "warm_session"),
        patch.object(runner._overlay, "show_pregame_plan") as m_plan_show,
    ):
        runner._dispatch_pregame_plan(draft, manual_now=False)
        for _ in range(100):
            if not runner._plan_in_flight:
                break
            threading.Event().wait(0.02)

    assert runner._session.has_pregame_plan() is True
    assert m_plan_show.call_count == 1


def test_overlay_high_macro_defers_vision_and_persists_drag_position(tmp_path: Path) -> None:
    from types import SimpleNamespace
    import time as _time

    saved_positions: list[tuple[int, int]] = []
    cfg = OverlayConfig(x=500, y=58, width=680, pregame_x=100, pregame_y=80)
    ov = ClickThroughOverlay(
        cfg,
        plan_hotkey="f7",
        on_pregame_position_change=lambda x, y: saved_positions.append((x, y)),
    )

    # 1. Drag end invokes persistence callback and TOML roundtrip preserves pregame_x/pregame_y
    ov._is_visible = True
    ov._current_view = "champ_picks"
    ov._on_drag_start(SimpleNamespace(x_root=100, y_root=80))  # type: ignore[arg-type]
    ov._on_drag_motion(SimpleNamespace(x_root=240, y_root=160))  # type: ignore[arg-type]
    ov._on_drag_end(SimpleNamespace(x_root=240, y_root=160))  # type: ignore[arg-type]
    assert saved_positions == [(240, 160)]

    tmp_cfg_path = tmp_path / "settings.toml"
    tmp_cfg_path.write_text("[overlay]\nx = 500\ny = 58\n", encoding="utf-8")
    loaded = load_config(tmp_cfg_path)
    save_config_updates(loaded, {"pregame_x": 240, "pregame_y": 160})
    reloaded = load_config(tmp_cfg_path)
    assert (reloaded.overlay.pregame_x, reloaded.overlay.pregame_y) == (240, 160)

    # 2. Non-high vision is deferred when a high-urgency macro decision was just shown
    scheduled: list[tuple[int, Any]] = []

    class FakeRoot:
        def after(self, ms: int, fn: Any) -> str:
            scheduled.append((ms, fn))
            return "after-1"

        def after_cancel(self, _aid: str) -> None:
            pass

    ov._root = FakeRoot()  # type: ignore[assignment]
    ov._is_visible = True
    ov._current_view = "decision"
    ov._last_high_macro_ts = _time.monotonic()
    vision = VisionAnalysis(
        should_notify=True,
        urgency="medium",
        next_minute_action="1分钟后控小龙",
        missing_prediction="打野可能在下半区",
        reason="小地图信息",
        next_objective="小龙",
    )
    with patch.object(ov, "_render_vision") as m_render:
        ov._schedule_or_render_vision(vision, "10:00", 8.0)
        assert m_render.call_count == 0
        assert len(scheduled) == 1
        assert scheduled[0][0] >= 200
        # Executing the deferred callback renders the vision bar
        scheduled[0][1]()
        assert m_render.call_count == 1


def test_recent_mistake_tags_and_web_ui_vision_and_goals_hot_reload(tmp_path: Path) -> None:
    import httpx
    from lol_coach.web_ui import CoachWebApp

    cfg = load_config()
    cfg.config_path = tmp_path / "settings.toml"
    cfg.config_path.write_text(
        '[agy]\nmodel = "gemini-4-hydrogen-low"\nvision_enabled = true\nvision_model = ""\n'
        '[mindset]\nlearning_goals = []\n',
        encoding="utf-8",
    )
    cfg.archive.matches_dir = tmp_path / "matches"
    cfg.agy.frames_dir = tmp_path / "frames"

    # 1. Recent mistake tags injected into pre-game & in-game prompts
    snap = parse_all_game_data(_sample_mock_raw_game_data(), cfg.trigger)
    session = AgyCoachSession(
        cfg.agy,
        cwd=tmp_path,
        recent_mistake_tags=["没看打野(3次)", "努力过度(2次)"],
    )
    prompt = session._build_prompt(
        snapshot=snap,
        trigger_reason="test",
        screen_path=None,
        is_opening=False,
        is_manual=False,
    )
    assert "近期高频可控失误提醒" in prompt
    assert "没看打野(3次)" in prompt

    # 2. Web UI exposes vision_enabled / vision_model and hot-reloads learning_goals
    app = CoachWebApp(cfg)
    host, port = app.start(host="127.0.0.1", port=0)
    try:
        base = f"http://{host}:{port}"
        r_cfg = httpx.get(f"{base}/api/config", timeout=5.0)
        assert r_cfg.status_code == 200
        assert r_cfg.json()["config"]["vision_enabled"] is True

        r_post = httpx.post(
            f"{base}/api/config",
            json={"vision_enabled": False, "vision_model": "gemini-4-hydrogen-medium"},
            timeout=5.0,
        )
        assert r_post.status_code == 200
        assert r_post.json()["config"]["vision_enabled"] is False
        assert r_post.json()["config"]["vision_model"] == "gemini-4-hydrogen-medium"

        # Simulate running coach controller to verify hot-reload path
        with (
            patch.object(app.controller, "status", return_value={"running": True, "pid": 999, "logs": []}),
            patch.object(app.controller, "reload_learning_goals", return_value=True) as m_reload,
        ):
            r_goals = httpx.post(
                f"{base}/api/mindset/goals",
                json={"learning_goals": ["推线前先看小地图"]},
                timeout=5.0,
            )
            assert r_goals.status_code == 200
            body = r_goals.json()
            assert body["hot_reloaded"] is True
            assert body["restart_required"] is False
            assert m_reload.call_count == 1
    finally:
        app.stop()
















