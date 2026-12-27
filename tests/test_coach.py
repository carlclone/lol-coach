from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from lol_coach.agy_bridge import AgyCoachSession, _parse_json_fallback
from lol_coach.collector import parse_all_game_data
from lol_coach.config import AgyConfig, TriggerConfig, load_config
from lol_coach.main import _sample_mock_raw_game_data
from lol_coach.trigger import EventTrigger
from lol_coach.vision import _stitch_pair, generate_mock_minimap


def test_load_default_config_for_1680x1050() -> None:
    cfg = load_config()
    assert cfg.display.width == 1680
    assert cfg.display.height == 1050
    assert cfg.overlay.x == 500
    assert cfg.overlay.width == 680
    assert cfg.agy.schema_path.exists()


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
    # Dragon was killed at 480s, respawn 300s -> 780s; current time 740s -> 40s left
    assert snap.objectives.ally_dragons == 1
    assert snap.objectives.next_dragon_in == 40
    assert not snap.objectives.dragon_is_elder

    compact = snap.to_compact_dict()
    assert compact["time"] == "12:20"
    assert compact["objectives"]["timers"]["小龙"] == "40s后"
    assert len(compact["recent_events"]) >= 1


def test_trigger_opening_objective_cooldown_and_manual() -> None:
    cfg = TriggerConfig(min_cooldown_sec=25.0, periodic_fallback_sec=60.0, objective_lead_sec=50)
    trigger = EventTrigger(cfg)

    raw = _sample_mock_raw_game_data()
    raw["gameData"]["gameTime"] = 16.0
    raw["events"]["Events"] = [{"EventID": 1, "EventName": "GameStart", "EventTime": 0.0}]
    snap_open = parse_all_game_data(raw, cfg)

    d1 = trigger.evaluate(snap_open)
    assert d1.should_analyze and d1.is_opening

    # 10s later -> in cooldown, should not trigger automatically
    raw["gameData"]["gameTime"] = 26.0
    d2 = trigger.evaluate(parse_all_game_data(raw, cfg))
    assert not d2.should_analyze

    # Manual hotkey bypasses cooldown
    d3 = trigger.evaluate(parse_all_game_data(raw, cfg), manual_requested=True)
    assert d3.should_analyze and d3.is_manual

    # At 260s -> first dragon spawns at 300s (40s left <= 50s lead) -> triggers warning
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
    trigger.evaluate(parse_all_game_data(raw, cfg))  # opening

    # Player dies at t=50s
    raw["gameData"]["gameTime"] = 50.0
    for p in raw["allPlayers"]:
        if p["championName"] == "Ahri":
            p["isDead"] = True
            p["respawnTimer"] = 22.0
    d_death = trigger.evaluate(parse_all_game_data(raw, cfg))
    assert d_death.should_analyze
    assert "阵亡" in d_death.reason

    # Player buys a new legendary item at t=80s
    raw["gameData"]["gameTime"] = 80.0
    for p in raw["allPlayers"]:
        if p["championName"] == "Ahri":
            p["isDead"] = False
            p["items"].append({"displayName": "Zhonya's Hourglass", "price": 3250, "count": 1})
    d_item = trigger.evaluate(parse_all_game_data(raw, cfg))
    assert d_item.should_analyze
    assert "Zhonya's Hourglass" in d_item.reason


def test_stitch_pair_and_mock_minimap(tmp_path: Path) -> None:
    p1 = Image.new("RGB", (265, 265), (10, 20, 30))
    p2 = Image.new("RGB", (265, 265), (30, 40, 50))
    stitched = _stitch_pair(p1, p2, delta_sec=8.0)
    assert stitched.size == (265 * 2 + 4, 265 + 20)

    out = generate_mock_minimap(tmp_path / "mock.png")
    assert out.exists()
    with Image.open(out) as im:
        assert im.size == (265 * 2 + 4, 265 + 20)


def test_parse_json_fallback_strips_code_fence() -> None:
    raw = '```json\n{"should_notify": true, "urgency": "high", "direction": "控小龙", "reason": "人数优势", "next_objective": "小龙 0:30"}\n```'
    parsed = _parse_json_fallback(raw)
    assert parsed["should_notify"] is True
    assert parsed["direction"] == "控小龙"


def test_agy_bridge_handles_stream_json_turn(tmp_path: Path) -> None:
    schema_file = tmp_path / "schema.json"
    schema_file.write_text(json.dumps({"type": "object"}), encoding="utf-8")
    minimap_file = generate_mock_minimap(tmp_path / "frames" / "minimap_t0740.png")

    cfg = AgyConfig(
        executable="agy",
        model="gemini-helium-low",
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
        dec = session.analyze(snap, "小龙40秒刷新", minimap_file, is_manual=True)

    assert dec.should_notify is True
    assert dec.urgency == "high"
    assert dec.direction == "推中线后立刻抢小龙视野"
    assert dec.next_objective == "小龙 0:40"
