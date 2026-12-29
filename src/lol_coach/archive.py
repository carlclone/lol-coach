from __future__ import annotations

from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import shutil
import threading
from typing import Any
from urllib.parse import quote

from lol_coach.agy_bridge import ChampPickAdvice, CoachDecision, PreGamePlan, VisionAnalysis
from lol_coach.collector import GameSnapshot, PlayerSummary, format_game_time
from lol_coach.config import AgyConfig, ArchiveConfig
from lol_coach.lcu_client import ChampSelectSnapshot, _normalize_pos

logger = logging.getLogger(__name__)

_URGENCY_LABELS = {
    "high": "高紧急",
    "medium": "常规",
    "low": "低优先",
}

_RESULT_LABELS = {
    "win": "胜利 (Win)",
    "lose": "失败 (Lose)",
}

_STATUS_LABELS = {
    "pregame": "选人阶段",
    "in_game": "对局进行中",
    "completed": "已完成",
    "ended_in_champ_select": "选人阶段结束/退队列",
    "interrupted": "中途退出保存",
}

DEATH_CAUSE_TAGS: tuple[str, ...] = (
    "没看打野",
    "努力过度",
    "技能CD误判",
    "贪线贪镀层",
    "团战站位",
    "情绪上头",
)

_GOAL_RATING_LABELS = {
    "done": "已做到",
    "partial": "部分做到",
    "missed": "未做到",
}


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _sanitize_slug(text: str, fallback: str = "Unknown") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\s\'.]+', "_", text.strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_-")
    return cleaned[:32] if cleaned else fallback


def _md_escape(text: str) -> str:
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def _serialize_player(p: PlayerSummary) -> dict[str, Any]:
    return {
        "name": p.name,
        "champion": p.champion,
        "team": p.team,
        "position": p.position,
        "position_label": _normalize_pos(p.position) if p.position else "未知",
        "level": p.level,
        "kills": p.kills,
        "deaths": p.deaths,
        "assists": p.assists,
        "cs": p.cs,
        "ward_score": round(p.ward_score, 1),
        "is_dead": p.is_dead,
        "respawn_timer": round(p.respawn_timer, 1),
        "major_items": list(p.major_items),
        "item_gold": p.item_gold,
        "spells": list(p.spells),
    }


def _extract_game_result(snapshot: GameSnapshot | None) -> str:
    if snapshot is None:
        return ""
    for ev in reversed(snapshot.events):
        if ev.get("EventName") == "GameEnd":
            raw = str(ev.get("Result", "")).strip()
            if raw:
                return raw
    return ""


def _build_snapshot_summary(snapshot: GameSnapshot) -> dict[str, Any]:
    ally_kills = sum(p.kills for p in snapshot.allies)
    enemy_kills = sum(p.kills for p in snapshot.enemies)
    ally_item_gold = sum(p.item_gold for p in snapshot.allies)
    enemy_item_gold = sum(p.item_gold for p in snapshot.enemies)

    me_player = next(
        (
            p
            for p in snapshot.allies
            if (snapshot.active_name and p.name == snapshot.active_name)
            or p.champion == snapshot.active_champion
        ),
        None,
    )
    me_dict = (
        _serialize_player(me_player)
        if me_player is not None
        else {
            "name": snapshot.active_name,
            "champion": snapshot.active_champion,
            "team": snapshot.active_team,
            "position": snapshot.active_position,
            "position_label": _normalize_pos(snapshot.active_position) if snapshot.active_position else "未知",
            "level": snapshot.active_level,
            "kills": 0,
            "deaths": 0,
            "assists": 0,
            "cs": 0,
            "ward_score": 0.0,
            "is_dead": snapshot.active_is_dead,
            "respawn_timer": round(snapshot.active_respawn, 1),
            "major_items": list(snapshot.active_major_items),
            "item_gold": 0,
            "spells": [],
        }
    )

    obj = snapshot.objectives
    return {
        "game_time_sec": round(snapshot.game_time, 1),
        "game_time": format_game_time(snapshot.game_time),
        "score": f"己方 {ally_kills} : {enemy_kills} 敌方",
        "ally_kills": ally_kills,
        "enemy_kills": enemy_kills,
        "item_gold_diff": ally_item_gold - enemy_item_gold,
        "objectives": {
            "ally_dragons": obj.ally_dragons,
            "enemy_dragons": obj.enemy_dragons,
            "ally_turrets": obj.ally_turrets_taken,
            "enemy_turrets": obj.enemy_turrets_taken,
            "ally_barons": obj.ally_barons,
            "enemy_barons": obj.enemy_barons,
        },
        "me": me_dict,
        "allies": [_serialize_player(p) for p in snapshot.allies],
        "enemies": [_serialize_player(p) for p in snapshot.enemies],
    }


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, path)


def render_match_markdown(record: dict[str, Any]) -> str:
    """Render a structured match archive record into a readable Markdown report."""
    player = record.get("player", {})
    game = record.get("game", {})
    stats = record.get("stats", {})
    champ = player.get("champion") or "待选英雄"
    pos = player.get("position_label") or player.get("position") or "未知分路"
    mode = game.get("mode") or "DRAFT"
    status_raw = str(record.get("status", ""))
    status_label = _STATUS_LABELS.get(status_raw, status_raw or "未知")
    result_raw = str(record.get("result", "")).strip()
    result_label = _RESULT_LABELS.get(result_raw.lower(), result_raw) if result_raw else "未记录"

    lines: list[str] = []
    lines.append(f"# 对局分析记录：{champ}（{pos} · {mode}）")
    lines.append("")

    # Overview section
    lines.append("## 对局概览")
    lines.append("")
    lines.append(f"- **归档 ID**：`{record.get('match_id', '')}`")
    lines.append(f"- **状态**：{status_label}（{record.get('end_reason') or '进行中'}）")
    if result_raw:
        lines.append(f"- **对局结果**：{result_label}")
    lines.append(f"- **创建时间**：{record.get('created_at', '')}")
    if record.get("live_started_at"):
        lines.append(f"- **进入对局**：{record['live_started_at']}")
    if record.get("ended_at"):
        lines.append(f"- **结束时间**：{record['ended_at']}")
    if game.get("duration_text"):
        lines.append(f"- **对局时长**：{game['duration_text']}")
    if player.get("side"):
        lines.append(f"- **阵营**：{player['side']}")
    learning_goals = [str(g).strip() for g in (record.get("learning_goals") or []) if str(g).strip()]
    if learning_goals:
        lines.append(f"- **本局学习目标**：{'；'.join(learning_goals)}")
    lines.append(f"- **分析模型**：`{record.get('model', '')}`")
    lines.append(
        "- **分析统计**："
        f"局中共 {stats.get('total_analyses', 0)} 次"
        f"（弹窗提示 {stats.get('notified_count', 0)} 次 / "
        f"手动触发 {stats.get('manual_count', 0)} 次 / "
        f"失败 {stats.get('error_count', 0)} 次），"
        f"归档截图 {stats.get('archived_frames_count', 0)} 张，"
        f"平均耗时 {stats.get('avg_latency_sec', 0.0):.2f}s"
    )

    final_summary = record.get("final_summary") or record.get("opening_lineup")
    if isinstance(final_summary, dict) and final_summary.get("me"):
        me = final_summary["me"]
        items_txt = "、".join(me.get("major_items") or []) or "无成装"
        lines.append(
            f"- **我的数据**：Lv{me.get('level', 1)} · "
            f"{me.get('kills', 0)}/{me.get('deaths', 0)}/{me.get('assists', 0)} · "
            f"CS {me.get('cs', 0)} · 视野 {me.get('ward_score', 0)} · 成装：{items_txt}"
        )
    if isinstance(final_summary, dict) and final_summary.get("score"):
        obj = final_summary.get("objectives", {})
        diff = int(final_summary.get("item_gold_diff", 0))
        diff_txt = f"+{diff}" if diff > 0 else str(diff)
        lines.append(
            f"- **团队数据**：{final_summary['score']} · 成装经济差 {diff_txt} · "
            f"小龙 {obj.get('ally_dragons', 0)}:{obj.get('enemy_dragons', 0)} · "
            f"推塔 {obj.get('ally_turrets', 0)}:{obj.get('enemy_turrets', 0)} · "
            f"大龙 {obj.get('ally_barons', 0)}:{obj.get('enemy_barons', 0)}"
        )
    lines.append("")

    # Lineup / Scoreboard section
    if isinstance(final_summary, dict) and (final_summary.get("allies") or final_summary.get("enemies")):
        sec_title = "## 最终阵容与战绩" if record.get("final_summary") else "## 开局双方阵容"
        lines.append(sec_title)
        lines.append("")
        for side_title, team_key in (("己方阵容", "allies"), ("敌方阵容", "enemies")):
            players = final_summary.get(team_key) or []
            if not players:
                continue
            lines.append(f"### {side_title}")
            lines.append("")
            lines.append("| 位置 | 英雄 | 等级 | K/D/A | CS | 视野 | 核心成装 |")
            lines.append("| :--- | :--- | :---: | :---: | :---: | :---: | :--- |")
            for p in players:
                pos_lbl = _md_escape(str(p.get("position_label") or p.get("position") or "?"))
                hero = _md_escape(str(p.get("champion") or "?"))
                if team_key == "allies" and p.get("champion") == player.get("champion"):
                    hero = f"**{hero} (我)**"
                kda = f"{p.get('kills', 0)}/{p.get('deaths', 0)}/{p.get('assists', 0)}"
                items = _md_escape("、".join(p.get("major_items") or []) or "-")
                lines.append(
                    f"| {pos_lbl} | {hero} | {p.get('level', 1)} | {kda} | "
                    f"{p.get('cs', 0)} | {p.get('ward_score', 0)} | {items} |"
                )
            lines.append("")

    # Pre-game BP picks
    draft_data = record.get("draft", {})
    pick_recs = draft_data.get("pick_recommendations") or []
    if pick_recs:
        lines.append("## 局前 BP 英雄推荐")
        lines.append("")
        for idx, rec in enumerate(pick_recs, 1):
            lines.append(
                f"### 推荐 #{idx}（{rec.get('recorded_at', '')} · 耗时 {rec.get('duration_sec', 0.0):.1f}s）"
            )
            lines.append("")
            if rec.get("draft_summary"):
                lines.append(f"- **阵容判断**：{rec['draft_summary']}")
            win_prob = rec.get("win_probability")
            win_assess = rec.get("winrate_assessment", "")
            if win_prob is not None or win_assess:
                prob_prefix = f"{win_prob}% · " if win_prob is not None else ""
                lines.append(f"- **胜算评估**：{prob_prefix}{win_assess}")
            if rec.get("dodge_advice"):
                lines.append(f"- **秒退建议**：{rec['dodge_advice']}")
            if rec.get("swap_suggestion"):
                lines.append(f"- **换位建议**：{rec['swap_suggestion']}")
            if rec.get("teammate_notes"):
                lines.append(f"- **队友画像**：{rec['teammate_notes']}")
            for r_idx, item in enumerate(rec.get("recommendations") or [], 1):
                lines.append(f"{r_idx}. **【常用】{item.get('champion', '')}** — {item.get('reason', '')}")
            unfamiliar = rec.get("unfamiliar_recommendations") or []
            if unfamiliar:
                lines.append("")
                lines.append("**非熟练但切合阵容推荐：**")
                for u_idx, item in enumerate(unfamiliar, 1):
                    lines.append(f"{u_idx}. **【阵容】{item.get('champion', '')}** — {item.get('reason', '')}")
            lines.append("")

    lineup_profiles = record.get("lineup_profiles")
    if isinstance(lineup_profiles, dict) and (lineup_profiles.get("allies") or lineup_profiles.get("enemies")):
        lines.append("## 双方近期单双排画像（近10场官方公开数据）")
        lines.append("")
        for side_title, side_key in (("己方画像", "allies"), ("敌方画像", "enemies")):
            entries = lineup_profiles.get(side_key) or []
            if not entries:
                continue
            lines.append(f"### {side_title}")
            lines.append("")
            for entry in entries:
                lines.append(f"- {entry}")
            lines.append("")

    # Pre-game Tactical Plan
    plan = record.get("pregame_plan")
    if isinstance(plan, dict) and plan.get("role_identity"):
        plan_src = "选人定阵" if plan.get("source") == "champ_select" else "开局兜底"
        lines.append(
            f"## 局前战术简报（{plan.get('champion') or champ} · {plan_src} · {plan.get('duration_sec', 0.0):.1f}s）"
        )
        lines.append("")
        lines.append(f"- **身份定位**：{plan.get('role_identity', '')}")
        if plan.get("win_condition"):
            lines.append(f"- **制胜条件**：{plan['win_condition']}")
        plan_prob = plan.get("win_probability")
        plan_assess = plan.get("winrate_assessment", "")
        if plan_prob is not None or plan_assess:
            prob_prefix = f"{plan_prob}% · " if plan_prob is not None else ""
            lines.append(f"- **胜算评估**：{prob_prefix}{plan_assess}")
        if plan.get("dodge_advice"):
            lines.append(f"- **秒退建议**：{plan['dodge_advice']}")
        if plan.get("skill_tips"):
            lines.append(f"- **技能核心**：{plan['skill_tips']}")
        if plan.get("early_game"):
            lines.append(f"- **前期 (0-14m)**：{plan['early_game']}")
        if plan.get("mid_game"):
            lines.append(f"- **中期 (14-25m)**：{plan['mid_game']}")
        if plan.get("late_game"):
            lines.append(f"- **后期 (25m+)**：{plan['late_game']}")
        if plan.get("teamfight_plan"):
            lines.append(f"- **团战打法**：{plan['teamfight_plan']}")
        if plan.get("compact_memory"):
            lines.append(f"- **教练记忆摘要**：{plan['compact_memory']}")
        lines.append("")

    # In-game analyses timeline
    analyses = record.get("analyses") or []
    lines.append(f"## 局中宏观分析时间线（共 {len(analyses)} 条）")
    lines.append("")
    if not analyses:
        lines.append("_本局暂无局中分析记录。_")
        lines.append("")
    else:
        for item in analyses:
            idx = item.get("index", 0)
            g_time = item.get("game_time", "--:--")
            kind = str(item.get("kind", "macro"))
            is_vision = kind == "vision"
            dec = item.get("decision", {})
            snap = item.get("snapshot", {})
            err = str(dec.get("raw_error", "")).strip()

            if err:
                badge = "视野预判 · 分析失败" if is_vision else "分析失败"
                title = err[:60]
            else:
                urg = _URGENCY_LABELS.get(str(dec.get("urgency", "medium")), "常规")
                stale_reason = str(item.get("stale_reason", "")).strip()
                if stale_reason:
                    notify_tag = f"已拦截({stale_reason})"
                else:
                    notify_tag = "已提示" if dec.get("should_notify") else "静默未弹窗"
                prefix = "视野预判 · " if is_vision else ""
                badge = f"{prefix}{urg} · {notify_tag}"
                title = dec.get("direction") or dec.get("missing_prediction") or "无新方向提示"

            lines.append(f"### #{idx} [{g_time}] [{badge}] {title}")
            lines.append("")

            meta_parts: list[str] = [f"触发：{item.get('trigger_reason', '')}"]
            if item.get("is_manual"):
                meta_parts.append("手动热键")
            if item.get("is_opening"):
                meta_parts.append("开局初始化")
            if dec.get("next_objective"):
                meta_parts.append(f"目标：{dec['next_objective']}")
            meta_parts.append(f"耗时：{dec.get('duration_sec', 0.0):.1f}s")
            if snap.get("score"):
                diff = snap.get("item_gold_diff", 0)
                diff_str = f"+{diff}" if isinstance(diff, int) and diff > 0 else str(diff)
                meta_parts.append(f"战况：{snap['score']}（成装差 {diff_str}）")
            lines.append(f"- {' | '.join(meta_parts)}")

            if err:
                lines.append(f"- **错误信息**：`{err}`")
            else:
                if item.get("stale_reason"):
                    lines.append(f"- **拦截原因**：{item['stale_reason']}")
                if is_vision:
                    if dec.get("direction"):
                        lines.append(f"- **1分钟后行动**：{dec['direction']}")
                    if dec.get("missing_prediction"):
                        lines.append(f"- **敌方消失预测（打野/中路）**：{dec['missing_prediction']}")
                    if dec.get("reason"):
                        lines.append(f"- **画面依据**：{dec['reason']}")
                else:
                    if dec.get("direction"):
                        lines.append(f"- **建议方向**：{dec['direction']}")
                    if dec.get("win_condition"):
                        lines.append(f"- **制胜条件**：{dec['win_condition']}")
                    if dec.get("reason"):
                        lines.append(f"- **判断依据**：{dec['reason']}")

            pre_shot_rel = item.get("pre_death_screenshot")
            if pre_shot_rel:
                pre_t = item.get("pre_death_game_time") or "阵亡前"
                lines.append(f"- **死前关键画面 ({pre_t})**：`{pre_shot_rel}`")
                lines.append("")
                lines.append(f"![{pre_t} 死前关键画面]({pre_shot_rel})")

            shot_rel = item.get("screenshot")
            if shot_rel:
                lines.append(f"- **画面归档**：`{shot_rel}`")
                lines.append("")
                lines.append(f"![{g_time} 游戏画面]({shot_rel})")
            lines.append("")

    review = record.get("review")
    if isinstance(review, dict) and review.get("reviewed"):
        lines.append("## 局后死亡复盘（Curtis 四步法）")
        lines.append("")
        if review.get("reviewed_at"):
            lines.append(f"- **复盘时间**：{review['reviewed_at']}")
        rating = str(review.get("goal_rating", "")).strip()
        if rating:
            lines.append(f"- **学习目标完成度**：{_GOAL_RATING_LABELS.get(rating, rating)}")
        primary_tags = [str(t).strip() for t in (review.get("primary_tags") or []) if str(t).strip()]
        if primary_tags:
            lines.append(f"- **主要可控失误标签**：{'、'.join(primary_tags)}")
        takeaway = str(review.get("next_game_takeaway", "")).strip()
        if takeaway:
            lines.append(f"- **下局改进动作**：{takeaway}")
        death_notes = review.get("death_notes") or []
        if death_notes:
            lines.append("")
            lines.append("### 阵亡逐条复盘")
            lines.append("")
            for dn in death_notes:
                if not isinstance(dn, dict):
                    continue
                t_str = str(dn.get("game_time") or "--:--")
                d_tags = [str(t).strip() for t in (dn.get("tags") or []) if str(t).strip()]
                note = str(dn.get("note") or "").strip()
                if not d_tags and not note:
                    continue
                tag_prefix = f"[{' / '.join(d_tags)}] " if d_tags else ""
                lines.append(f"- **{t_str}** {tag_prefix}{note}".strip())
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


class MatchArchiveManager:
    """Persists per-match analysis history to `runtime/matches/<match_id>/{match.json, report.md, frames/}`."""

    def __init__(
        self,
        archive_cfg: ArchiveConfig,
        agy_cfg: AgyConfig,
        *,
        learning_goals: list[str] | None = None,
    ) -> None:
        self._cfg = archive_cfg
        self._agy_cfg = agy_cfg
        self._learning_goals: list[str] = [g.strip() for g in (learning_goals or []) if g.strip()]
        self._lock = threading.Lock()
        self._match_dir: Path | None = None
        self._created_stamp: str = ""
        self._record: dict[str, Any] | None = None
        self._latest_snapshot: GameSnapshot | None = None
        self._has_live_started: bool = False

    def set_learning_goals(self, goals: list[str]) -> None:
        with self._lock:
            self._learning_goals = [g.strip() for g in goals if g.strip()]

    @property
    def enabled(self) -> bool:
        return self._cfg.enabled

    @property
    def current_match_dir(self) -> Path | None:
        with self._lock:
            return self._match_dir

    def _allocate_dir(self, base_name: str) -> Path:
        self._cfg.matches_dir.mkdir(parents=True, exist_ok=True)
        cand = self._cfg.matches_dir / base_name
        if not cand.exists():
            cand.mkdir(parents=True, exist_ok=True)
            return cand
        suffix = 2
        while True:
            alt = self._cfg.matches_dir / f"{base_name}_{suffix}"
            if not alt.exists():
                alt.mkdir(parents=True, exist_ok=True)
                return alt
            suffix += 1

    def _ensure_session_locked(self, *, champion: str = "", mode: str = "DRAFT") -> None:
        if self._record is not None and self._match_dir is not None:
            return
        now = datetime.now().astimezone()
        self._created_stamp = now.strftime("%Y%m%d_%H%M%S")
        champ_slug = _sanitize_slug(champion, fallback="Draft") if champion else "Draft"
        mode_slug = _sanitize_slug(mode, fallback="DRAFT")
        base_name = (
            f"{self._created_stamp}_{champ_slug}_{mode_slug}"
            if champion
            else f"{self._created_stamp}_{mode_slug}"
        )
        self._match_dir = self._allocate_dir(base_name)
        self._has_live_started = False
        self._latest_snapshot = None
        self._record = {
            "schema_version": 1,
            "match_id": self._match_dir.name,
            "status": "pregame",
            "end_reason": "",
            "result": "",
            "created_at": now.isoformat(timespec="seconds"),
            "live_started_at": "",
            "ended_at": "",
            "model": self._agy_cfg.model,
            "opening_model": self._agy_cfg.opening_model,
            "player": {
                "name": "",
                "champion": champion,
                "position": "",
                "position_label": "",
                "team": "",
                "side": "",
            },
            "game": {
                "mode": mode if mode != "DRAFT" else "",
                "map_name": "",
                "duration_sec": 0.0,
                "duration_text": "",
            },
            "draft": {
                "initial_snapshot": None,
                "final_snapshot": None,
                "pick_recommendations": [],
            },
            "learning_goals": list(self._learning_goals),
            "review": {},
            "pregame_plan": None,
            "lineup_profiles": None,
            "opening_lineup": None,
            "final_summary": None,
            "analyses": [],
            "stats": {
                "total_analyses": 0,
                "notified_count": 0,
                "manual_count": 0,
                "error_count": 0,
                "archived_frames_count": 0,
                "avg_latency_sec": 0.0,
            },
        }
        logger.info("Created match archive directory: %s", self._match_dir)

    def _try_rename_dir_locked(self, champion: str, mode: str) -> None:
        if self._match_dir is None or self._record is None:
            return
        champ_slug = _sanitize_slug(champion, fallback="Unknown")
        mode_slug = _sanitize_slug(mode, fallback="CLASSIC")
        desired_name = f"{self._created_stamp}_{champ_slug}_{mode_slug}"
        if self._match_dir.name == desired_name:
            return

        target = self._cfg.matches_dir / desired_name
        if target.exists():
            suffix = 2
            while (self._cfg.matches_dir / f"{desired_name}_{suffix}").exists():
                suffix += 1
            target = self._cfg.matches_dir / f"{desired_name}_{suffix}"

        try:
            self._match_dir.rename(target)
            self._match_dir = target
            self._record["match_id"] = target.name
            logger.info("Renamed match archive directory to: %s", target)
        except OSError as exc:
            logger.warning("Could not rename match archive directory to %s: %s", target, exc)

    def _recompute_stats_locked(self) -> None:
        if self._record is None:
            return
        analyses = self._record.get("analyses") or []
        total = len(analyses)
        notified = sum(
            1
            for a in analyses
            if not a.get("decision", {}).get("raw_error") and a.get("decision", {}).get("should_notify")
        )
        manual = sum(1 for a in analyses if a.get("is_manual"))
        errors = sum(1 for a in analyses if a.get("decision", {}).get("raw_error"))
        frame_set: set[str] = set()
        for a in analyses:
            if a.get("screenshot"):
                frame_set.add(str(a["screenshot"]))
            if a.get("pre_death_screenshot"):
                frame_set.add(str(a["pre_death_screenshot"]))
        frames_count = len(frame_set)
        vision_count = sum(1 for a in analyses if a.get("kind") == "vision")
        death_analyses_count = sum(
            1
            for a in analyses
            if a.get("kind") != "vision"
            and (a.get("is_death") or "己方阵亡" in str(a.get("trigger_reason", "")))
        )
        latencies = [
            float(a.get("decision", {}).get("duration_sec", 0.0))
            for a in analyses
            if float(a.get("decision", {}).get("duration_sec", 0.0)) > 0
        ]
        avg_latency = round(sum(latencies) / len(latencies), 2) if latencies else 0.0
        self._record["stats"] = {
            "total_analyses": total,
            "notified_count": notified,
            "manual_count": manual,
            "error_count": errors,
            "vision_count": vision_count,
            "death_analyses_count": death_analyses_count,
            "archived_frames_count": frames_count,
            "avg_latency_sec": avg_latency,
        }

    def _flush_locked(self) -> Path | None:
        if self._match_dir is None or self._record is None:
            return None
        self._recompute_stats_locked()
        json_path = self._match_dir / "match.json"
        md_path = self._match_dir / "report.md"
        try:
            _atomic_write_text(
                json_path,
                json.dumps(self._record, ensure_ascii=False, indent=2) + "\n",
            )
            _atomic_write_text(md_path, render_match_markdown(self._record))
        except OSError as exc:
            logger.warning("Failed to flush match archive to %s: %s", self._match_dir, exc)
        return self._match_dir

    def _copy_frame_locked(self, screen_path: Path | None, index: int, *, reuse_existing: bool = False) -> str:
        if not self._cfg.archive_frames or self._match_dir is None:
            return ""
        if screen_path is None:
            return ""
        frames_dir = self._match_dir / "frames"
        frames_dir.mkdir(parents=True, exist_ok=True)
        dest = frames_dir / screen_path.name
        if reuse_existing and dest.exists():
            return f"frames/{dest.name}"
        if not screen_path.exists():
            return ""
        if dest.exists():
            dest = frames_dir / f"{screen_path.stem}_{index:03d}{screen_path.suffix}"
        try:
            shutil.copy2(screen_path, dest)
            return f"frames/{dest.name}"
        except OSError as exc:
            logger.warning("Failed to archive screenshot %s: %s", screen_path, exc)
            return ""

    def record_champ_pick(
        self,
        draft: ChampSelectSnapshot,
        advice: ChampPickAdvice,
    ) -> Path | None:
        if not self._cfg.enabled:
            return None
        with self._lock:
            self._ensure_session_locked(champion=draft.my_champion, mode="DRAFT")
            assert self._record is not None
            compact_draft = draft.to_compact_dict()
            if self._record["draft"]["initial_snapshot"] is None:
                self._record["draft"]["initial_snapshot"] = compact_draft
            if draft.my_position and not self._record["player"]["position"]:
                self._record["player"]["position"] = draft.my_position
                self._record["player"]["position_label"] = _normalize_pos(draft.my_position)
            if draft.my_champion:
                self._record["player"]["champion"] = draft.my_champion

            self._record["draft"]["pick_recommendations"].append(
                {
                    "recorded_at": _now_iso(),
                    "draft": compact_draft,
                    "draft_summary": advice.draft_summary,
                    "swap_suggestion": advice.swap_suggestion,
                    "teammate_notes": advice.teammate_notes,
                    "win_probability": advice.win_probability,
                    "winrate_assessment": advice.winrate_assessment,
                    "dodge_advice": advice.dodge_advice,
                    "recommendations": [
                        {"champion": r.champion, "reason": r.reason}
                        for r in advice.recommendations
                    ],
                    "unfamiliar_recommendations": [
                        {"champion": r.champion, "reason": r.reason}
                        for r in advice.unfamiliar_recommendations
                    ],
                    "duration_sec": round(advice.duration_sec, 2),
                    "raw_error": advice.raw_error,
                }
            )
            return self._flush_locked()

    def record_lineup_profiles(self, profiles: dict[str, list[str]] | None) -> Path | None:
        if not self._cfg.enabled or not profiles:
            return None
        with self._lock:
            if self._record is None:
                return None
            self._record["lineup_profiles"] = {
                "recorded_at": _now_iso(),
                "allies": list(profiles.get("allies") or []),
                "enemies": list(profiles.get("enemies") or []),
            }
            return self._flush_locked()

    def record_pregame_plan(
        self,
        plan: PreGamePlan,
        *,
        source: str,
        champion: str = "",
        draft: ChampSelectSnapshot | None = None,
        snapshot: GameSnapshot | None = None,
    ) -> Path | None:
        if not self._cfg.enabled:
            return None
        with self._lock:
            resolved_champ = (
                champion
                or (draft.my_champion if draft else "")
                or (snapshot.active_champion if snapshot else "")
            )
            mode = snapshot.game_mode if snapshot else "DRAFT"
            self._ensure_session_locked(champion=resolved_champ, mode=mode)
            assert self._record is not None

            if draft is not None:
                self._record["draft"]["final_snapshot"] = draft.to_compact_dict()
                if draft.my_position:
                    self._record["player"]["position"] = draft.my_position
                    self._record["player"]["position_label"] = _normalize_pos(draft.my_position)
            if resolved_champ:
                self._record["player"]["champion"] = resolved_champ
                if not self._has_live_started:
                    self._try_rename_dir_locked(resolved_champ, "DRAFT")

            self._record["pregame_plan"] = {
                "recorded_at": _now_iso(),
                "source": source,
                "champion": resolved_champ,
                "role_identity": plan.role_identity,
                "win_condition": plan.win_condition,
                "win_probability": plan.win_probability,
                "winrate_assessment": plan.winrate_assessment,
                "dodge_advice": plan.dodge_advice,
                "skill_tips": plan.skill_tips,
                "early_game": plan.early_game,
                "mid_game": plan.mid_game,
                "late_game": plan.late_game,
                "teamfight_plan": plan.teamfight_plan,
                "compact_memory": plan.compact_memory,
                "duration_sec": round(plan.duration_sec, 2),
                "raw_error": plan.raw_error,
            }
            return self._flush_locked()

    def start_live_match(self, snapshot: GameSnapshot) -> Path | None:
        if not self._cfg.enabled:
            return None
        with self._lock:
            if self._record is not None and self._has_live_started:
                self._finish_locked(end_reason="superseded_by_new_match", final_snapshot=self._latest_snapshot)

            self._ensure_session_locked(champion=snapshot.active_champion, mode=snapshot.game_mode)
            assert self._record is not None

            self._has_live_started = True
            self._latest_snapshot = snapshot
            self._record["status"] = "in_game"
            self._record["live_started_at"] = _now_iso()
            self._record["player"] = {
                "name": snapshot.active_name,
                "champion": snapshot.active_champion,
                "position": snapshot.active_position,
                "position_label": _normalize_pos(snapshot.active_position)
                if snapshot.active_position
                else self._record["player"].get("position_label", ""),
                "team": snapshot.active_team,
                "side": "蓝方(左下)" if snapshot.active_team == "ORDER" else "红方(右上)",
            }
            self._record["game"] = {
                "mode": snapshot.game_mode,
                "map_name": snapshot.map_name,
                "duration_sec": round(snapshot.game_time, 1),
                "duration_text": format_game_time(snapshot.game_time),
            }
            self._record["opening_lineup"] = _build_snapshot_summary(snapshot)
            self._try_rename_dir_locked(snapshot.active_champion, snapshot.game_mode)
            return self._flush_locked()

    def _maybe_heal_player_locked(self, snapshot: GameSnapshot) -> bool:
        """Backfill player metadata and rename archive dir if initial snapshot had Unknown champion."""
        if self._record is None:
            return False
        if not snapshot.active_champion or snapshot.active_champion == "Unknown":
            return False
        player = self._record.get("player") or {}
        cur_champ = str(player.get("champion") or "").strip()
        if cur_champ and cur_champ != "Unknown":
            return False

        self._record["player"] = {
            "name": snapshot.active_name,
            "champion": snapshot.active_champion,
            "position": snapshot.active_position,
            "position_label": _normalize_pos(snapshot.active_position)
            if snapshot.active_position
            else player.get("position_label", ""),
            "team": snapshot.active_team,
            "side": "蓝方(左下)" if snapshot.active_team == "ORDER" else "红方(右上)",
        }
        opening = self._record.get("opening_lineup")
        if isinstance(opening, dict):
            opening_me = opening.get("me") or {}
            if not opening_me.get("champion") or opening_me.get("champion") == "Unknown":
                self._record["opening_lineup"] = _build_snapshot_summary(snapshot)
        self._try_rename_dir_locked(snapshot.active_champion, snapshot.game_mode)
        return True

    def update_latest_snapshot(self, snapshot: GameSnapshot) -> None:
        if not self._cfg.enabled:
            return
        with self._lock:
            if self._record is not None and self._has_live_started:
                self._latest_snapshot = snapshot
                if self._maybe_heal_player_locked(snapshot):
                    self._flush_locked()

    def record_analysis(
        self,
        snapshot: GameSnapshot,
        *,
        trigger_reason: str,
        decision: CoachDecision,
        screen_path: Path | None,
        is_opening: bool = False,
        is_manual: bool = False,
        is_death: bool = False,
        pre_death_screen_path: Path | None = None,
        pre_death_game_time_sec: float | None = None,
        stale_reason: str = "",
    ) -> Path | None:
        if not self._cfg.enabled:
            return None
        with self._lock:
            if self._record is None:
                self._ensure_session_locked(champion=snapshot.active_champion, mode=snapshot.game_mode)
                self._has_live_started = True
                assert self._record is not None
                self._record["status"] = "in_game"
                self._record["live_started_at"] = _now_iso()
                self._record["opening_lineup"] = _build_snapshot_summary(snapshot)

            assert self._record is not None
            self._latest_snapshot = snapshot
            self._maybe_heal_player_locked(snapshot)
            self._record["game"]["duration_sec"] = round(snapshot.game_time, 1)
            self._record["game"]["duration_text"] = format_game_time(snapshot.game_time)

            analyses = self._record["analyses"]
            idx = len(analyses) + 1
            archived_frame = self._copy_frame_locked(screen_path, idx)
            archived_pre_death = self._copy_frame_locked(pre_death_screen_path, idx)
            pre_death_time_str = (
                format_game_time(pre_death_game_time_sec)
                if pre_death_game_time_sec is not None
                else ""
            )

            analyses.append(
                {
                    "index": idx,
                    "kind": "macro",
                    "recorded_at": _now_iso(),
                    "game_time_sec": round(snapshot.game_time, 1),
                    "game_time": format_game_time(snapshot.game_time),
                    "trigger_reason": trigger_reason,
                    "is_opening": is_opening,
                    "is_manual": is_manual,
                    "is_death": bool(is_death or "己方阵亡" in trigger_reason),
                    "stale_reason": stale_reason,
                    "screenshot": archived_frame,
                    "pre_death_screenshot": archived_pre_death,
                    "pre_death_game_time": pre_death_time_str,
                    "decision": {
                        "should_notify": decision.should_notify,
                        "urgency": decision.urgency,
                        "next_objective": decision.next_objective,
                        "direction": decision.direction,
                        "win_condition": decision.win_condition,
                        "reason": decision.reason,
                        "duration_sec": round(decision.duration_sec, 2),
                        "raw_error": decision.raw_error,
                    },
                    "snapshot": snapshot.to_compact_dict(),
                }
            )
            return self._flush_locked()

    def record_vision_analysis(
        self,
        snapshot: GameSnapshot,
        *,
        trigger_reason: str,
        vision: VisionAnalysis,
        screen_path: Path | None,
        is_manual: bool = False,
        stale_reason: str = "",
    ) -> Path | None:
        if not self._cfg.enabled:
            return None
        with self._lock:
            if self._record is None:
                return None

            self._maybe_heal_player_locked(snapshot)
            analyses = self._record["analyses"]
            idx = len(analyses) + 1
            archived_frame = self._copy_frame_locked(screen_path, idx, reuse_existing=True)

            analyses.append(
                {
                    "index": idx,
                    "kind": "vision",
                    "recorded_at": _now_iso(),
                    "game_time_sec": round(snapshot.game_time, 1),
                    "game_time": format_game_time(snapshot.game_time),
                    "trigger_reason": f"异步视野预判 · {trigger_reason}",
                    "is_opening": False,
                    "is_manual": is_manual,
                    "stale_reason": stale_reason,
                    "screenshot": archived_frame,
                    "decision": {
                        "should_notify": vision.should_notify,
                        "urgency": vision.urgency,
                        "next_objective": vision.next_objective or "视野预判",
                        "direction": vision.next_minute_action,
                        "missing_prediction": vision.missing_prediction,
                        "reason": vision.reason,
                        "duration_sec": round(vision.duration_sec, 2),
                        "raw_error": vision.raw_error,
                    },
                    "snapshot": snapshot.to_compact_dict(),
                }
            )
            return self._flush_locked()

    def finish_pregame_only(self, end_reason: str = "left_champ_select") -> Path | None:
        if not self._cfg.enabled:
            return None
        with self._lock:
            if self._record is None or self._has_live_started:
                return None
            if not self._cfg.keep_dodged_drafts:
                draft_dir = self._match_dir
                if draft_dir is not None and draft_dir.exists():
                    shutil.rmtree(draft_dir, ignore_errors=True)
                    logger.info("Removed dodged draft-only archive (%s): %s", end_reason, draft_dir)
                self._clear_locked()
                return None
            self._record["status"] = "ended_in_champ_select"
            self._record["end_reason"] = end_reason
            self._record["ended_at"] = _now_iso()
            out_dir = self._flush_locked()
            self._clear_locked()
            return out_dir

    def finish_match(
        self,
        *,
        end_reason: str = "completed",
        final_snapshot: GameSnapshot | None = None,
        fallback_result: str = "",
    ) -> Path | None:
        if not self._cfg.enabled:
            return None
        with self._lock:
            return self._finish_locked(
                end_reason=end_reason,
                final_snapshot=final_snapshot,
                fallback_result=fallback_result,
            )

    def _finish_locked(
        self,
        *,
        end_reason: str,
        final_snapshot: GameSnapshot | None,
        fallback_result: str = "",
    ) -> Path | None:
        if self._record is None:
            return None
        snap = final_snapshot or self._latest_snapshot
        if snap is not None:
            self._record["game"]["duration_sec"] = round(snap.game_time, 1)
            self._record["game"]["duration_text"] = format_game_time(snap.game_time)
            self._record["final_summary"] = _build_snapshot_summary(snap)
            res = _extract_game_result(snap)
            if res:
                self._record["result"] = res
        if not self._record.get("result") and fallback_result:
            self._record["result"] = fallback_result

        if not self._has_live_started:
            self._record["status"] = "ended_in_champ_select"
        elif end_reason == "interrupted":
            self._record["status"] = "interrupted"
        else:
            self._record["status"] = "completed"

        self._record["end_reason"] = end_reason
        self._record["ended_at"] = _now_iso()
        out_dir = self._flush_locked()
        logger.info("Finalized match archive (%s): %s", end_reason, out_dir)
        self._clear_locked()
        return out_dir

    def _clear_locked(self) -> None:
        self._match_dir = None
        self._created_stamp = ""
        self._record = None
        self._latest_snapshot = None
        self._has_live_started = False


def _is_safe_segment(value: str) -> bool:
    if not value or value in {".", ".."}:
        return False
    if "/" in value or "\\" in value or "\x00" in value:
        return False
    return Path(value).name == value


def resolve_match_dir(matches_dir: Path, match_id: str) -> Path | None:
    """Resolve a match archive directory safely without allowing path traversal."""
    if not _is_safe_segment(match_id):
        return None
    root = matches_dir.resolve()
    cand = (root / match_id).resolve()
    if cand.parent != root or not cand.is_dir():
        return None
    return cand


def resolve_archived_frame(matches_dir: Path, match_id: str, filename: str) -> Path | None:
    """Resolve an archived screenshot file inside `<matches_dir>/<match_id>/frames/`."""
    if not _is_safe_segment(filename):
        return None
    match_dir = resolve_match_dir(matches_dir, match_id)
    if match_dir is None:
        return None
    frames_root = (match_dir / "frames").resolve()
    target = (frames_root / filename).resolve()
    if target.parent != frames_root or not target.is_file():
        return None
    return target


def _summarize_match_record(match_dir: Path, record: dict[str, Any]) -> dict[str, Any]:
    player = record.get("player") or {}
    game = record.get("game") or {}
    stats = record.get("stats") or {}
    analyses = record.get("analyses") or []
    summary = record.get("final_summary") or record.get("opening_lineup") or {}
    me = summary.get("me") if isinstance(summary, dict) else None

    status_raw = str(record.get("status", "")).strip()
    result_raw = str(record.get("result", "")).strip()

    latest_direction = ""
    latest_game_time = ""
    for item in reversed(analyses):
        dec = item.get("decision") or {}
        direction = str(dec.get("direction", "")).strip()
        if direction:
            latest_direction = direction
            latest_game_time = str(item.get("game_time", "")).strip()
            break

    kda_text = ""
    kills = deaths = assists = cs = level = 0
    if isinstance(me, dict) and me:
        kills = int(me.get("kills", 0) or 0)
        deaths = int(me.get("deaths", 0) or 0)
        assists = int(me.get("assists", 0) or 0)
        cs = int(me.get("cs", 0) or 0)
        level = int(me.get("level", 1) or 1)
        kda_text = f"{kills}/{deaths}/{assists}"

    plan = record.get("pregame_plan")
    draft = record.get("draft") or {}
    review = record.get("review") if isinstance(record.get("review"), dict) else {}
    reviewed = bool(review.get("reviewed"))
    review_tags: list[str] = []
    if reviewed:
        seen_tags: set[str] = set()
        for t in review.get("primary_tags") or []:
            ts = str(t).strip()
            if ts and ts not in seen_tags:
                seen_tags.add(ts)
                review_tags.append(ts)
        for dn in review.get("death_notes") or []:
            if isinstance(dn, dict):
                for t in dn.get("tags") or []:
                    ts = str(t).strip()
                    if ts and ts not in seen_tags:
                        seen_tags.add(ts)
                        review_tags.append(ts)

    return {
        "match_id": str(record.get("match_id") or match_dir.name),
        "dir_path": str(match_dir),
        "status": status_raw,
        "status_label": _STATUS_LABELS.get(status_raw, status_raw or "未知"),
        "end_reason": str(record.get("end_reason", "")),
        "result": result_raw,
        "result_label": _RESULT_LABELS.get(result_raw.lower(), result_raw) if result_raw else "",
        "created_at": str(record.get("created_at", "")),
        "live_started_at": str(record.get("live_started_at", "")),
        "ended_at": str(record.get("ended_at", "")),
        "model": str(record.get("model", "")),
        "champion": str(player.get("champion") or "待选英雄"),
        "position": str(player.get("position", "")),
        "position_label": str(player.get("position_label") or player.get("position") or "未知分路"),
        "side": str(player.get("side", "")),
        "mode": str(game.get("mode") or "DRAFT"),
        "duration_sec": float(game.get("duration_sec", 0.0) or 0.0),
        "duration_text": str(game.get("duration_text", "")),
        "kda": kda_text,
        "kills": kills,
        "deaths": deaths,
        "assists": assists,
        "cs": cs,
        "level": level,
        "score": str(summary.get("score", "")) if isinstance(summary, dict) else "",
        "item_gold_diff": int(summary.get("item_gold_diff", 0) or 0) if isinstance(summary, dict) else 0,
        "has_pregame_plan": bool(isinstance(plan, dict) and plan.get("role_identity")),
        "has_draft_picks": bool(draft.get("pick_recommendations")),
        "has_report_md": (match_dir / "report.md").is_file(),
        "latest_direction": latest_direction,
        "latest_game_time": latest_game_time,
        "learning_goals": [str(g).strip() for g in (record.get("learning_goals") or []) if str(g).strip()],
        "reviewed": reviewed,
        "goal_rating": str(review.get("goal_rating", "")).strip() if reviewed else "",
        "review_tags": review_tags,
        "next_game_takeaway": str(review.get("next_game_takeaway", "")).strip() if reviewed else "",
        "stats": {
            "total_analyses": int(stats.get("total_analyses", len(analyses)) or 0),
            "notified_count": int(stats.get("notified_count", 0) or 0),
            "manual_count": int(stats.get("manual_count", 0) or 0),
            "error_count": int(stats.get("error_count", 0) or 0),
            "death_analyses_count": int(stats.get("death_analyses_count", 0) or 0),
            "archived_frames_count": int(stats.get("archived_frames_count", 0) or 0),
            "avg_latency_sec": float(stats.get("avg_latency_sec", 0.0) or 0.0),
        },
    }


def list_archived_matches(matches_dir: Path) -> list[dict[str, Any]]:
    """Scan `matches_dir` and return newest-first summaries for all valid match archives."""
    if not matches_dir.exists() or not matches_dir.is_dir():
        return []

    items: list[dict[str, Any]] = []
    for entry in matches_dir.iterdir():
        if not entry.is_dir():
            continue
        json_path = entry / "match.json"
        if not json_path.is_file():
            continue
        try:
            record = json.loads(json_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Skipping unreadable match archive %s: %s", json_path, exc)
            continue
        if not isinstance(record, dict):
            continue
        items.append(_summarize_match_record(entry, record))

    items.sort(key=lambda m: (m.get("created_at", ""), m.get("match_id", "")), reverse=True)
    return items


def load_archived_match(matches_dir: Path, match_id: str) -> dict[str, Any] | None:
    """Load full detail payload for a single archived match, enriched with frame URLs and Markdown."""
    match_dir = resolve_match_dir(matches_dir, match_id)
    if match_dir is None:
        return None
    json_path = match_dir / "match.json"
    if not json_path.is_file():
        return None
    try:
        record = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed to read match archive %s: %s", json_path, exc)
        return None
    if not isinstance(record, dict):
        return None

    md_path = match_dir / "report.md"
    if md_path.is_file():
        try:
            report_md = md_path.read_text(encoding="utf-8")
        except OSError:
            report_md = render_match_markdown(record)
    else:
        report_md = render_match_markdown(record)

    enriched = dict(record)
    enriched["match_id"] = match_dir.name
    enriched["dir_path"] = str(match_dir)
    status_raw = str(enriched.get("status", "")).strip()
    result_raw = str(enriched.get("result", "")).strip()
    enriched["status_label"] = _STATUS_LABELS.get(status_raw, status_raw or "未知")
    enriched["result_label"] = _RESULT_LABELS.get(result_raw.lower(), result_raw) if result_raw else ""
    enriched["report_md"] = report_md

    enriched_analyses: list[dict[str, Any]] = []
    for raw_item in enriched.get("analyses") or []:
        if not isinstance(raw_item, dict):
            continue
        item = dict(raw_item)
        shot_rel = str(item.get("screenshot") or "").strip()
        shot_name = Path(shot_rel).name if shot_rel else ""
        frame_file = resolve_archived_frame(matches_dir, match_dir.name, shot_name) if shot_name else None
        item["screenshot_filename"] = shot_name if frame_file is not None else ""
        item["screenshot_exists"] = frame_file is not None
        item["screenshot_url"] = (
            f"/api/matches/{quote(match_dir.name, safe='')}/frames/{quote(shot_name, safe='')}"
            if frame_file is not None
            else ""
        )
        pre_rel = str(item.get("pre_death_screenshot") or "").strip()
        pre_name = Path(pre_rel).name if pre_rel else ""
        pre_file = resolve_archived_frame(matches_dir, match_dir.name, pre_name) if pre_name else None
        item["pre_death_screenshot_filename"] = pre_name if pre_file is not None else ""
        item["pre_death_screenshot_exists"] = pre_file is not None
        item["pre_death_screenshot_url"] = (
            f"/api/matches/{quote(match_dir.name, safe='')}/frames/{quote(pre_name, safe='')}"
            if pre_file is not None
            else ""
        )
        item["is_death"] = bool(
            item.get("kind") != "vision"
            and (item.get("is_death") or "己方阵亡" in str(item.get("trigger_reason", "")))
        )
        enriched_analyses.append(item)

    enriched["analyses"] = enriched_analyses
    enriched["learning_goals"] = [
        str(g).strip() for g in (enriched.get("learning_goals") or []) if str(g).strip()
    ]
    enriched["review"] = enriched.get("review") if isinstance(enriched.get("review"), dict) else {}
    enriched["death_cause_tags"] = list(DEATH_CAUSE_TAGS)
    return enriched


def save_match_review(
    matches_dir: Path,
    match_id: str,
    review_payload: dict[str, Any],
) -> dict[str, Any] | None:
    """Persist Coach Curtis 4-step post-game death review into match.json and re-render report.md."""
    match_dir = resolve_match_dir(matches_dir, match_id)
    if match_dir is None:
        return None
    json_path = match_dir / "match.json"
    if not json_path.is_file():
        return None
    try:
        record = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed to read match archive for review %s: %s", json_path, exc)
        return None
    if not isinstance(record, dict):
        return None

    rating = str(review_payload.get("goal_rating", "")).strip().lower()
    if rating not in {"done", "partial", "missed", ""}:
        rating = ""

    raw_primary = review_payload.get("primary_tags") or []
    primary_tags: list[str] = []
    if isinstance(raw_primary, list):
        for t in raw_primary:
            ts = str(t).strip()
            if ts and ts not in primary_tags:
                primary_tags.append(ts)

    raw_notes = review_payload.get("death_notes") or []
    death_notes: list[dict[str, Any]] = []
    if isinstance(raw_notes, list):
        for entry in raw_notes:
            if not isinstance(entry, dict):
                continue
            tags = [str(t).strip() for t in (entry.get("tags") or []) if str(t).strip()]
            note = str(entry.get("note") or "").strip()
            if not tags and not note:
                continue
            death_notes.append(
                {
                    "index": int(entry.get("index", 0) or 0),
                    "game_time": str(entry.get("game_time") or "").strip(),
                    "tags": tags,
                    "note": note,
                }
            )

    takeaway = str(review_payload.get("next_game_takeaway") or "").strip()

    record["review"] = {
        "reviewed": True,
        "reviewed_at": _now_iso(),
        "goal_rating": rating,
        "primary_tags": primary_tags,
        "death_notes": death_notes,
        "next_game_takeaway": takeaway,
    }

    _atomic_write_text(
        json_path,
        json.dumps(record, ensure_ascii=False, indent=2) + "\n",
    )
    _atomic_write_text(match_dir / "report.md", render_match_markdown(record))
    return load_archived_match(matches_dir, match_dir.name)


def compute_review_stats(
    matches: list[dict[str, Any]],
    *,
    recent_window: int = 10,
    target_pct: int = 50,
) -> dict[str, Any]:
    """Compute post-game review rate (Curtis >50% benchmark) and top controllable death tags."""
    eligible = [m for m in matches if m.get("status") in {"completed", "interrupted"}]
    recent = eligible[: max(1, recent_window)]
    recent_reviewed = sum(1 for m in recent if m.get("reviewed"))
    total_reviewed = sum(1 for m in eligible if m.get("reviewed"))

    recent_rate = int(round(recent_reviewed / len(recent) * 100)) if recent else 0
    overall_rate = int(round(total_reviewed / len(eligible) * 100)) if eligible else 0

    tag_counts: dict[str, int] = {}
    for m in recent:
        for t in m.get("review_tags") or []:
            ts = str(t).strip()
            if ts:
                tag_counts[ts] = tag_counts.get(ts, 0) + 1
    top_tags = [
        {"tag": k, "count": v}
        for k, v in sorted(tag_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:3]
    ]

    return {
        "recent_window": len(recent),
        "recent_reviewed": recent_reviewed,
        "recent_rate_pct": recent_rate,
        "eligible_total": len(eligible),
        "reviewed_total": total_reviewed,
        "overall_rate_pct": overall_rate,
        "target_pct": target_pct,
        "meets_target": recent_rate >= target_pct if recent else False,
        "top_death_tags": top_tags,
    }


def delete_archived_match(matches_dir: Path, match_id: str) -> bool:
    """Safely delete an archived match directory."""
    match_dir = resolve_match_dir(matches_dir, match_id)
    if match_dir is None:
        return False
    shutil.rmtree(match_dir)
    logger.info("Deleted match archive: %s", match_dir)
    return True

