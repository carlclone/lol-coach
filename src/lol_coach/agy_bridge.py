from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import threading
import time
from typing import Any

from lol_coach.collector import GameSnapshot
from lol_coach.config import AgyConfig
from lol_coach.lcu_client import ChampSelectSnapshot
from lol_coach.matchup_stats import MatchupStatsProvider

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class CoachDecision:
    should_notify: bool
    urgency: str  # "low" | "medium" | "high"
    direction: str
    reason: str
    next_objective: str
    win_condition: str = ""
    duration_sec: float = 0.0
    raw_error: str = ""


@dataclass(slots=True)
class VisionAnalysis:
    should_notify: bool
    urgency: str  # "low" | "medium" | "high"
    next_minute_action: str
    missing_prediction: str
    reason: str
    next_objective: str
    duration_sec: float = 0.0
    raw_error: str = ""


@dataclass(slots=True)
class ChampRecommendation:
    champion: str
    reason: str


@dataclass(slots=True)
class ChampPickAdvice:
    draft_summary: str
    recommendations: list[ChampRecommendation] = field(default_factory=list)
    unfamiliar_recommendations: list[ChampRecommendation] = field(default_factory=list)
    swap_suggestion: str = ""
    teammate_notes: str = ""
    win_probability: int | None = None
    winrate_assessment: str = ""
    dodge_advice: str = ""
    duration_sec: float = 0.0
    raw_error: str = ""


@dataclass(slots=True)
class PreGamePlan:
    role_identity: str
    early_game: str
    mid_game: str
    late_game: str
    teamfight_plan: str
    compact_memory: str
    win_condition: str = ""
    skill_tips: str = ""
    win_probability: int | None = None
    winrate_assessment: str = ""
    dodge_advice: str = ""
    duration_sec: float = 0.0
    raw_error: str = ""


class AgyAuthError(RuntimeError):
    """Raised when local agy CLI is not logged in."""


def build_agy_env(cfg: AgyConfig) -> dict[str, str]:
    """Construct subprocess environment with configured HTTP/HTTPS proxy."""
    env = os.environ.copy()
    if cfg.http_proxy:
        env["HTTP_PROXY"] = cfg.http_proxy
        env["http_proxy"] = cfg.http_proxy
    if cfg.https_proxy:
        env["HTTPS_PROXY"] = cfg.https_proxy
        env["https_proxy"] = cfg.https_proxy
    return env


def _resolve_agy_exe(cfg: AgyConfig) -> str:
    exe = shutil.which(cfg.executable)
    if not exe:
        raise FileNotFoundError(
            f"找不到 `{cfg.executable}` 可执行文件，请确认已安装 Antigravity CLI 并在 PATH 中。"
        )
    return exe


def _is_retryable_pipe_error(err: str) -> bool:
    low = err.lower()
    return (
        "broken pipe" in low
        or "写入 agy stdin 失败" in err
        or "意外退出" in err
        or "stdout 关闭" in err
        or "进程未启动或已退出" in err
    )


def _run_oneshot_json(
    cfg: AgyConfig,
    cwd: Path,
    prompt: str,
    schema_path: Path,
    timeout_sec: float,
) -> tuple[dict[str, Any], float, str]:
    """Run one-shot `agy -p --output-format json --json-schema ...` with proxy env."""
    exe = _resolve_agy_exe(cfg)
    model = cfg.opening_model.strip() or cfg.model
    cmd = [
        exe,
        "-p",
        prompt,
        "--output-format",
        "json",
        "--model",
        model,
        "--json-schema",
        str(schema_path.resolve()),
        "--disable-slash-commands",
    ]
    if cfg.dangerously_skip_permissions:
        cmd.append("--dangerously-skip-permissions")

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            env=build_agy_env(cfg),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            creationflags=creationflags,
        )
    except subprocess.TimeoutExpired:
        return {}, time.monotonic() - t0, f"agy 局前分析超时({timeout_sec:.0f}s)"

    elapsed = time.monotonic() - t0
    stdout = proc.stdout.strip()
    stderr = proc.stderr.strip()

    envelope: dict[str, Any] = {}
    if stdout:
        try:
            envelope = json.loads(stdout)
        except json.JSONDecodeError:
            envelope = _parse_json_fallback(stdout)

    status = str(envelope.get("status", "SUCCESS" if proc.returncode == 0 else "ERROR"))
    if status != "SUCCESS" or proc.returncode != 0:
        err = str(envelope.get("error") or stderr or stdout or f"exit={proc.returncode}")
        if "auth" in err.lower() or "sign in" in err.lower():
            raise AgyAuthError("agy CLI 未登录，请先配置代理并在终端运行 `agy` 完成登录。")
        return {}, elapsed, err

    structured = envelope.get("structured_output")
    if isinstance(structured, dict):
        return structured, elapsed, ""
    return _parse_json_fallback(str(envelope.get("response", ""))), elapsed, ""


class _StreamJsonProcess:
    """Reusable persistent `agy --input-format stream-json --output-format stream-json` process."""

    def __init__(self, cfg: AgyConfig, cwd: Path) -> None:
        self._cfg = cfg
        self._cwd = cwd
        self._proc: subprocess.Popen[str] | None = None
        self._events_q: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._stderr_tail: list[str] = []

    @property
    def stderr_tail(self) -> list[str]:
        return self._stderr_tail

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self, *, model: str, schema_path: Path, add_dir: Path | None = None) -> None:
        if self.is_alive():
            return

        exe = _resolve_agy_exe(self._cfg)
        cmd = [
            exe,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--model",
            model,
        ]
        if add_dir is not None:
            add_dir.mkdir(parents=True, exist_ok=True)
            cmd.extend(["--add-dir", str(add_dir.resolve())])
        cmd.extend(
            [
                "--json-schema",
                str(schema_path.resolve()),
                "--disable-slash-commands",
            ]
        )
        if self._cfg.dangerously_skip_permissions:
            cmd.append("--dangerously-skip-permissions")

        logger.info("Starting persistent agy session: %s", " ".join(cmd))
        self._events_q = queue.Queue()
        self._stderr_tail.clear()

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._proc = subprocess.Popen(
            cmd,
            cwd=str(self._cwd),
            env=build_agy_env(self._cfg),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=creationflags,
        )

        threading.Thread(target=self._read_stdout, daemon=True, name="agy-stdout").start()
        threading.Thread(target=self._read_stderr, daemon=True, name="agy-stderr").start()

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            proc.kill()

    def send_turn(self, prompt: str, timeout: float) -> dict[str, Any]:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise RuntimeError("agy 进程未启动或已退出。")

        while not self._events_q.empty():
            try:
                self._events_q.get_nowait()
            except queue.Empty:
                break

        payload = {"event": "user", "message": {"content": prompt}}
        try:
            proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            proc.stdin.flush()
        except OSError as exc:
            self.close()
            return {"status": "ERROR", "error": f"写入 agy stdin 失败: {exc}"}

        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                stderr_tail = " | ".join(self._stderr_tail[-5:])
                if stderr_tail:
                    logger.warning(
                        "agy turn timed out after %.1fs; restarting session. stderr: %s",
                        timeout,
                        stderr_tail[:500],
                    )
                else:
                    logger.warning("agy turn timed out after %.1fs; restarting session.", timeout)
                self.close()
                return {"status": "ERROR", "error": f"agy 响应超时({timeout:.0f}s)"}
            try:
                ev = self._events_q.get(timeout=min(0.5, remaining))
            except queue.Empty:
                if proc.poll() is not None:
                    stderr_msg = "\n".join(self._stderr_tail[-8:])
                    self.close()
                    return {"status": "ERROR", "error": f"agy 进程意外退出: {stderr_msg}"}
                continue

            if ev is None:
                stderr_msg = "\n".join(self._stderr_tail[-8:])
                self.close()
                return {"status": "ERROR", "error": f"agy stdout 关闭: {stderr_msg}"}

            if ev.get("event") == "result":
                result = ev.get("result")
                if isinstance(result, dict):
                    return result
                return {"status": "ERROR", "error": f"非预期 result 结构: {ev}"}

    def _read_stdout(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    self._events_q.put(json.loads(line))
                except json.JSONDecodeError:
                    logger.debug("Non-JSON stdout from agy: %s", line[:200])
        finally:
            self._events_q.put(None)

    def _read_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        for line in proc.stderr:
            text = line.rstrip()
            if text:
                self._stderr_tail.append(text)
                if len(self._stderr_tail) > 50:
                    self._stderr_tail.pop(0)
                logger.debug("agy stderr: %s", text)


class AgyPreGameAdvisor:
    """Runs pre-game hero recommendations (persistent warm session) and tactical briefings."""

    def __init__(
        self,
        cfg: AgyConfig,
        cwd: Path,
        *,
        matchup_stats: MatchupStatsProvider | None = None,
        learning_goals: list[str] | None = None,
    ) -> None:
        self._cfg = cfg
        self._cwd = cwd
        self._matchup_stats = matchup_stats
        self._learning_goals: list[str] = [g.strip() for g in (learning_goals or []) if g.strip()]
        self._pick_proc = _StreamJsonProcess(cfg, cwd)
        self._pick_turns = 0
        self._pick_lock = threading.Lock()

    def set_learning_goals(self, goals: list[str]) -> None:
        self._learning_goals = [g.strip() for g in goals if g.strip()]

    def warm_pick_session(self) -> None:
        """Pre-start the persistent BP pick session and warm matchup stats index in the background."""
        if self._matchup_stats is not None:
            threading.Thread(
                target=self._matchup_stats.warm,
                daemon=True,
                name="opgg-warm",
            ).start()
        with self._pick_lock:
            if self._pick_proc.is_alive():
                return
            model = self._cfg.opening_model.strip() or self._cfg.model
            try:
                self._pick_proc.start(
                    model=model,
                    schema_path=self._cfg.champ_pick_schema_path,
                )
            except Exception as exc:
                logger.debug("Pre-warm BP agy session skipped: %s", exc)

    def reset_pick_session(self) -> None:
        """Close the persistent BP pick session once Champ Select finishes or resets."""
        with self._pick_lock:
            self._pick_turns = 0
            self._pick_proc.close()

    def close(self) -> None:
        self.reset_pick_session()
        if self._matchup_stats is not None:
            self._matchup_stats.close()

    def _fetch_matchup_context(self, draft: ChampSelectSnapshot) -> dict[str, Any]:
        if self._matchup_stats is None or not self._matchup_stats.enabled:
            return {}
        try:
            return self._matchup_stats.build_draft_context(draft)
        except Exception as exc:
            logger.debug("Matchup stats lookup skipped: %s", exc)
            return {}

    def _build_pick_prompt(
        self,
        draft: ChampSelectSnapshot,
        *,
        is_first_turn: bool,
        matchup_stats: dict[str, Any] | None = None,
    ) -> str:
        draft_json = json.dumps(draft.to_compact_dict(), ensure_ascii=False)
        stats_line = (
            f"\n【外部对位胜率与中野2v2数据】{json.dumps(matchup_stats, ensure_ascii=False)}"
            if matchup_stats
            else ""
        )
        if not is_first_turn:
            return (
                "【最新BP更新】【限时5秒内极速返回】玩家正在 BP 倒计时，务必立刻直出简短 JSON，不要反复推敲，否则选人结束后才返回毫无意义。\n"
                "请结合最新已选/预选/禁用/分路、队友画像变化，以及【对位胜率关系】和【中野2v2强度】（优先参考外部 OP.GG 数据），更新："
                "换位建议、队友画像、实时胜算（win_probability 0-100，权重向【中路、打野、AD位】倾斜，上辅权重低；winrate_assessment 简短胜率情况）、"
                "秒退建议（dodge_advice：<40%强烈建议秒退，40-44%可考虑秒退，>=45%建议正常对局），"
                "以及 recommendations（2~3个近期常用英雄）和 unfamiliar_recommendations（3个近期常用池外但切合阵容/对位克制/中野2v2强势的英雄），理由中简明体现对位胜率或中野2v2强度。"
                "严禁推荐已禁用/已选英雄，两组勿重复，全部简短中文。\n"
                f"【当前选人JSON】{draft_json}{stats_line}"
            )
        return (
            "你是英雄联盟高分段 BP 教练。\n"
            "【限时极速响应要求】玩家正在 BP 选人倒计时中（仅剩十余秒就会锁定），请务必在 5 秒内直接输出 JSON！"
            "不要长篇思考或反复推敲，所有字段用极简中文短语，确保在选人结束前返回。\n"
            "请根据双方已选/预选/禁用、玩家分路与英雄池、ally_profiles 队友画像，以及外部 OP.GG 对位胜率与中野2v2数据（如有），输出：\n"
            "1. swap_suggestion：结合分路匹配与 ally_profiles 主玩/补位标记判断是否换位；无换位机会或路人匿名简写“无需换位”。\n"
            "2. teammate_notes：提炼队友近10场单双排胜率/KDA/连胜败、补位预警或当前英雄0场练英雄提示；全匿名无信号可留空字符串。\n"
            "3. 严禁对“匿名路人”编造战绩，只依据 JSON 真实字段；外部对位/协同胜率仅引用提供的真实数据，无数据时结合版本常识判断且不编造精确百分比。\n"
            "4. win_probability（0-100整数）、winrate_assessment（<=44字）与 dodge_advice（<=40字）：\n"
            "   - 权重重点向【中路、打野、AD位】倾斜，充分纳入【对位胜率关系】、【中野2v2强度】（抢线权/河道巢虫2v2作战力/中野组合协同）与可见玩家近10场单双排状态（胜率/KDA/连胜败/是否补位/当前英雄近期场次）；上辅权重较低，非极端情况不因上辅单一劣势建议秒退。\n"
            "   - dodge_advice：<40输出“强烈建议秒退：<原因>”；40~44输出“可考虑秒退：<原因>”；>=45输出“建议正常对局：<原因>”。\n"
            "5. recommendations（2~3个）：优先从 preferred_pool/recent_ranked_pool 选兼顾【对位胜率优势】、【中野2v2强度】与阵容契合的英雄；池空或全被ban/选再给版本万金油。reason 需简明体现对位胜率/克制或中野2v2强度（有外部数据时可简带胜率）。\n"
            "6. unfamiliar_recommendations（固定3个）：从 preferred_pool 和 recent_ranked_pool 之外选3个最切合当前阵容、对位胜率克制明显或中野2v2强度极高的英雄，勿与 recommendations 重复，reason 同样简明体现对位胜率或中野2v2优势。\n"
            "7. 两组均严禁推荐已禁用（bans）或已选走的英雄。\n"
            f"【当前选人JSON】{draft_json}{stats_line}"
        )

    def recommend_champions(self, draft: ChampSelectSnapshot) -> ChampPickAdvice:
        matchup_stats = self._fetch_matchup_context(draft)
        with self._pick_lock:
            if self._pick_turns >= 12 or not self._pick_proc.is_alive():
                if self._pick_turns > 0:
                    self._pick_proc.close()
                    self._pick_turns = 0

            model = self._cfg.opening_model.strip() or self._cfg.model
            self._pick_proc.start(
                model=model,
                schema_path=self._cfg.champ_pick_schema_path,
            )
            is_first = self._pick_turns == 0
            prompt = self._build_pick_prompt(
                draft,
                is_first_turn=is_first,
                matchup_stats=matchup_stats,
            )

            t0 = time.monotonic()
            result_payload = self._pick_proc.send_turn(prompt, timeout=self._cfg.pregame_timeout_sec)
            status = str(result_payload.get("status", "ERROR"))
            if status != "SUCCESS" and _is_retryable_pipe_error(str(result_payload.get("error", ""))):
                logger.warning("BP agy pipe dropped; restarting session and retrying once.")
                self._pick_proc.close()
                self._pick_turns = 0
                self._pick_proc.start(
                    model=model,
                    schema_path=self._cfg.champ_pick_schema_path,
                )
                prompt = self._build_pick_prompt(
                    draft,
                    is_first_turn=True,
                    matchup_stats=matchup_stats,
                )
                result_payload = self._pick_proc.send_turn(prompt, timeout=self._cfg.pregame_timeout_sec)
                status = str(result_payload.get("status", "ERROR"))
            elapsed = time.monotonic() - t0

            if status != "SUCCESS":
                err = str(result_payload.get("error") or "\n".join(self._pick_proc.stderr_tail[-5:]))
                self._pick_proc.close()
                self._pick_turns = 0
                if "auth" in err.lower() or "sign in" in err.lower():
                    raise AgyAuthError("agy CLI 未登录，请先配置代理并在终端运行 `agy` 完成登录。")
                return ChampPickAdvice(draft_summary="", recommendations=[], duration_sec=elapsed, raw_error=err)

            self._pick_turns += 1
            data = result_payload.get("structured_output")
            if not isinstance(data, dict):
                data = _parse_json_fallback(str(result_payload.get("response", "")))

            recs = [
                ChampRecommendation(
                    champion=str(item.get("champion", "")).strip(),
                    reason=str(item.get("reason", "")).strip(),
                )
                for item in data.get("recommendations", [])
                if isinstance(item, dict) and item.get("champion")
            ]
            unfamiliar_recs = [
                ChampRecommendation(
                    champion=str(item.get("champion", "")).strip(),
                    reason=str(item.get("reason", "")).strip(),
                )
                for item in data.get("unfamiliar_recommendations", [])
                if isinstance(item, dict) and item.get("champion")
            ]
            return ChampPickAdvice(
                draft_summary=str(data.get("draft_summary", "")).strip(),
                recommendations=recs[:3],
                unfamiliar_recommendations=unfamiliar_recs[:3],
                swap_suggestion=str(data.get("swap_suggestion", "")).strip(),
                teammate_notes=str(data.get("teammate_notes", "")).strip(),
                win_probability=_parse_win_probability(data.get("win_probability")),
                winrate_assessment=str(data.get("winrate_assessment", "")).strip(),
                dodge_advice=str(data.get("dodge_advice", "")).strip(),
                duration_sec=elapsed,
            )

    def generate_plan_from_draft(self, draft: ChampSelectSnapshot) -> PreGamePlan:
        compact = draft.to_compact_dict()
        matchup_stats = self._fetch_matchup_context(draft)
        if matchup_stats:
            compact["matchup_stats"] = matchup_stats
        draft_json = json.dumps(compact, ensure_ascii=False)
        return self._generate_plan_from_payload(draft_json, source_label="选人定阵阶段")

    def generate_plan_from_live(
        self,
        snapshot: GameSnapshot,
        lineup_profiles: dict[str, list[str]] | None = None,
    ) -> PreGamePlan:
        payload_dict: dict[str, Any] = {
            "side": "蓝方(左下)" if snapshot.active_team == "ORDER" else "红方(右上)",
            "my_position": snapshot.active_position or "未知",
            "my_champion": snapshot.active_champion,
            "allies": [f"{p.position or '?'}:{p.champion}" for p in snapshot.allies],
            "enemies": [f"{p.position or '?'}:{p.champion}" for p in snapshot.enemies],
        }
        if lineup_profiles:
            payload_dict["player_profiles"] = lineup_profiles
        payload = json.dumps(payload_dict, ensure_ascii=False)
        return self._generate_plan_from_payload(payload, source_label="开局阵容阶段")

    def _generate_plan_from_payload(self, lineup_json: str, source_label: str) -> PreGamePlan:
        dodge_rule = (
            "本阶段处于选人定阵最后秒退窗口，请按均衡标准给出 dodge_advice：win_probability < 40 输出“强烈建议秒退：<原因>”；"
            "40~44 输出“可考虑秒退：<原因>”；>= 45 输出“建议正常对局：<原因>”。"
            if source_label == "选人定阵阶段"
            else "本阶段已进入正式对局（无法秒退），dodge_advice 请输出“已开局正常对局：<核心翻盘/扩大优势点>”。"
        )
        urgency_note = (
            "【限时极速响应要求】选人已定阵、即将进入加载倒计时，请务必在数秒内直接输出精炼 JSON，不要长篇思考，确保秒退窗口结束前返回。\n"
            if source_label == "选人定阵阶段"
            else ""
        )
        goals_block = (
            f"\n【本局学习目标（Curtis 成长锚点）】{'；'.join(self._learning_goals)}\n"
            "请将这些学习目标自然融入 early_game 与 compact_memory，提醒玩家只聚焦自身可控因素，把本局当成刻意练习。"
            if self._learning_goals
            else ""
        )
        prompt = (
            f"你是王者段位英雄联盟战术教练。现在处于【{source_label}】，"
            f"{urgency_note}"
            "请基于双方 10 人完整阵容"
            "（若 JSON 中附带了 ally_profiles 或 player_profiles 双方近10场单双排胜率/KDA/常用英雄/位置补位画像，请一并结合），"
            "为玩家生成胜算评估与一份结构化、可直接照做的本局战术简报：\n"
            "1. win_probability（0-100 整数）：综合 10 人阵容克制、对位胜率关系、中野 2v2 强度、团战协同与可见玩家近10场单双排胜率/KDA/连胜败/补位标记，客观估算己方本局胜率；"
            "评估权重重点向【中路、打野、AD位】倾斜（三核心C位与节奏位的对位胜率、中野2v2强度、近10场排位状态与补位影响最大），上单与辅助权重较低。\n"
            "2. winrate_assessment（<=44字）：简明总结本局胜算与胜率情况（优先点明中野AD核心位的对位胜率、中野2v2强弱、近10场排位状态或风险点）。\n"
            f"3. dodge_advice（<=40字）：{dodge_rule}\n"
            "4. role_identity：明确玩家在这套 10 人阵容里的核心身份定位（如主C/副C/开团先手/边线单带/保排反手）。\n"
            "5. win_condition（<=44字）：深入思考并提炼本局双方 5v5 的核心制胜条件（我方靠什么体系/发力期/资源或团战赢下比赛，以及必须掐断敌方的什么赢法）。\n"
            "6. skill_tips：本英雄最核心的技能用法提示（Q/W/E/R/被动核心连招、机制细节，以及针对敌方阵容必须捏住的关键技能）。\n"
            "7. early_game（0-14分钟）：对线权、兵线处理、敌方打野开野/露头节奏提防、巢虫/第一条小龙联动思路（只强调自身可控决策，不依赖队友发挥）。\n"
            "8. mid_game（14-25分钟）：转线归属（中路/边路）、控视野与二三条小龙/先锋节奏，落后时如何稳住不“努力过度”。\n"
            "9. late_game（25分钟后）：大龙/远古龙博弈与最终赢游戏条件。\n"
            "10. teamfight_plan：团战站位、进场时机、优先集火或保护对象、最需防备的敌方关键技能。\n"
            "11. compact_memory：压缩成 1~2 句话（含核心制胜条件）供局中实时 AI 继承记忆。\n"
            f"所有内容必须紧扣具体英雄互动，极度精炼、不说套话；绝不编造匿名或缺失玩家的数据。{goals_block}\n"
            f"【双方阵容JSON】{lineup_json}"
        )
        data, elapsed, err = _run_oneshot_json(
            cfg=self._cfg,
            cwd=self._cwd,
            prompt=prompt,
            schema_path=self._cfg.pregame_plan_schema_path,
            timeout_sec=self._cfg.pregame_timeout_sec,
        )
        if err:
            return PreGamePlan(
                role_identity="",
                early_game="",
                mid_game="",
                late_game="",
                teamfight_plan="",
                compact_memory="",
                duration_sec=elapsed,
                raw_error=err,
            )

        return PreGamePlan(
            role_identity=str(data.get("role_identity", "")).strip(),
            win_condition=str(data.get("win_condition", "")).strip(),
            skill_tips=str(data.get("skill_tips", "")).strip(),
            win_probability=_parse_win_probability(data.get("win_probability")),
            winrate_assessment=str(data.get("winrate_assessment", "")).strip(),
            dodge_advice=str(data.get("dodge_advice", "")).strip(),
            early_game=str(data.get("early_game", "")).strip(),
            mid_game=str(data.get("mid_game", "")).strip(),
            late_game=str(data.get("late_game", "")).strip(),
            teamfight_plan=str(data.get("teamfight_plan", "")).strip(),
            compact_memory=str(data.get("compact_memory", "")).strip(),
            duration_sec=elapsed,
        )


class AgyCoachSession:
    """Persistent stream-json session backed by local `agy` CLI (1 process per LoL match)."""

    def __init__(
        self,
        cfg: AgyConfig,
        cwd: Path,
        *,
        learning_goals: list[str] | None = None,
    ) -> None:
        self._cfg = cfg
        self._cwd = cwd
        self._proc: subprocess.Popen[str] | None = None
        self._events_q: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._stderr_tail: list[str] = []
        self._turns_in_session = 0
        self._opening_plan = ""
        self._pregame_plan: PreGamePlan | None = None
        self._lineup_profiles: dict[str, list[str]] | None = None
        self._learning_goals: list[str] = [g.strip() for g in (learning_goals or []) if g.strip()]
        self._last_direction = ""
        self._lock = threading.Lock()

    def set_learning_goals(self, goals: list[str]) -> None:
        with self._lock:
            self._learning_goals = [g.strip() for g in goals if g.strip()]

    def set_pregame_plan(self, plan: PreGamePlan) -> None:
        """Attach pre-game tactical briefing so the in-game coach inherits it automatically."""
        with self._lock:
            self._pregame_plan = plan
            if plan.compact_memory:
                self._opening_plan = plan.compact_memory
            elif plan.role_identity:
                self._opening_plan = f"定位:{plan.role_identity} | 团战:{plan.teamfight_plan}"

    def set_lineup_profiles(self, profiles: dict[str, list[str]] | None) -> None:
        """Attach 10-player recent Ranked Solo/Duo scouting profiles fetched once match enters InProgress."""
        with self._lock:
            self._lineup_profiles = profiles

    def has_pregame_plan(self) -> bool:
        with self._lock:
            return self._pregame_plan is not None and bool(self._pregame_plan.role_identity)

    def warm_session(self) -> None:
        """Pre-start the persistent in-game agy session in the background."""
        with self._lock:
            try:
                self.start()
            except Exception as exc:
                logger.debug("Pre-warm in-game agy session skipped: %s", exc)

    def start(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return

        exe = _resolve_agy_exe(self._cfg)

        cmd = [
            exe,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--model",
            self._cfg.model,
            "--json-schema",
            str(self._cfg.schema_path.resolve()),
            "--disable-slash-commands",
        ]
        if self._cfg.dangerously_skip_permissions:
            cmd.append("--dangerously-skip-permissions")

        logger.info("Starting persistent agy session: %s", " ".join(cmd))
        self._events_q = queue.Queue()
        self._stderr_tail.clear()
        self._turns_in_session = 0

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        self._proc = subprocess.Popen(
            cmd,
            cwd=str(self._cwd),
            env=build_agy_env(self._cfg),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=creationflags,
        )

        threading.Thread(target=self._read_stdout, daemon=True, name="agy-stdout").start()
        threading.Thread(target=self._read_stderr, daemon=True, name="agy-stderr").start()

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            proc.kill()

    def reset_match(self, keep_pregame_plan: bool = False) -> None:
        with self._lock:
            if not keep_pregame_plan:
                self._opening_plan = ""
                self._pregame_plan = None
                self._lineup_profiles = None
            self._last_direction = ""
            # Keep an already pre-warmed idle (0-turn) session alive when entering a match
            if (
                keep_pregame_plan
                and self._proc is not None
                and self._proc.poll() is None
                and self._turns_in_session == 0
            ):
                return
            self.close()

    def mark_notified(self, direction: str) -> None:
        """Record the last direction actually displayed to the player (not suppressed as stale)."""
        clean = direction.strip()
        if not clean:
            return
        with self._lock:
            self._last_direction = clean

    def analyze(
        self,
        snapshot: GameSnapshot,
        trigger_reason: str,
        screen_path: Path | None,
        is_opening: bool = False,
        is_manual: bool = False,
        is_death: bool = False,
    ) -> CoachDecision:
        with self._lock:
            if self._turns_in_session >= self._cfg.max_turns_per_session:
                logger.info("Rotating agy session after %d turns to keep context compact.", self._turns_in_session)
                self.close()

            self.start()
            prompt = self._build_prompt(
                snapshot=snapshot,
                trigger_reason=trigger_reason,
                screen_path=screen_path,
                is_opening=is_opening,
                is_manual=is_manual,
                is_death=is_death,
            )

            t0 = time.monotonic()
            result_payload = self._send_turn(prompt, timeout=self._cfg.timeout_sec)
            status = str(result_payload.get("status", "ERROR"))
            if status != "SUCCESS" and _is_retryable_pipe_error(str(result_payload.get("error", ""))):
                logger.warning("In-game agy pipe dropped; restarting session and retrying once.")
                self.close()
                self.start()
                prompt = self._build_prompt(
                    snapshot=snapshot,
                    trigger_reason=trigger_reason,
                    screen_path=screen_path,
                    is_opening=is_opening,
                    is_manual=is_manual,
                    is_death=is_death,
                )
                result_payload = self._send_turn(prompt, timeout=self._cfg.timeout_sec)
                status = str(result_payload.get("status", "ERROR"))
            elapsed = time.monotonic() - t0
            self._turns_in_session += 1

            if status != "SUCCESS":
                err = str(result_payload.get("error") or "\n".join(self._stderr_tail[-5:]))
                if "auth" in err.lower() or "sign in" in err.lower():
                    raise AgyAuthError("agy CLI 未登录，请先配置代理并在终端运行 `agy` 完成登录。")
                return CoachDecision(
                    should_notify=False,
                    urgency="low",
                    direction="",
                    reason="",
                    next_objective="",
                    duration_sec=elapsed,
                    raw_error=err,
                )

            data = result_payload.get("structured_output")
            if not isinstance(data, dict):
                data = _parse_json_fallback(str(result_payload.get("response", "")))

            decision = CoachDecision(
                should_notify=bool(data.get("should_notify", False)),
                urgency=_normalize_urgency(str(data.get("urgency", "medium"))),
                direction=str(data.get("direction", "")).strip(),
                reason=str(data.get("reason", "")).strip(),
                next_objective=str(data.get("next_objective", "")).strip(),
                win_condition=str(data.get("win_condition", "")).strip(),
                duration_sec=elapsed,
            )

            if is_opening and decision.direction and not self._opening_plan:
                self._opening_plan = f"{decision.direction}（{decision.reason}）"

            return decision

    def _build_prompt(
        self,
        *,
        snapshot: GameSnapshot,
        trigger_reason: str,
        screen_path: Path | None,
        is_opening: bool,
        is_manual: bool,
        is_death: bool = False,
    ) -> str:
        compact_json = json.dumps(snapshot.to_compact_dict(), ensure_ascii=False)
        lines: list[str] = []

        if self._turns_in_session == 0:
            lines.append(
                "你是一位王者段位英雄联盟实时宏观教练，聚焦【当下起未来 20~45 秒的下一步行动】，不教瞬时微操。"
                "【限时极速响应要求】玩家正在实时对局，必须禁止调用任何工具（包括 read_file），仅依据下方实时战况 JSON 直接输出精炼 JSON，确保 2~4 秒内返回！"
                "你的建议会显示在游戏顶部极简文字条上，必须极短、可执行、有因果。"
            )
            lines.append(
                "严格遵守：\n"
                "1. 【时间尺度】不教 2~3 秒级微操（如交闪/躲技能），聚焦【接下来 20~45 秒】最该立刻推进的宏观行动（推线回城补装、抢小龙/巢虫河道视野、打完团转塔或转龙、转边线吃线或避战）。\n"
                "2. 【纯数据极速直出】严禁调用任何工具，仅基于实时战况 JSON（时间/双方等级与成装/血蓝/金币/复活倒计时/资源刷新倒计时/近期击杀与推塔事件）与既定战术做判断。\n"
                "3. direction <= 28 个中文字符，直接给出清晰可执行动作（例如：推完中线立刻回城补装，提前占小龙河道视野）。\n"
                "4. reason <= 30 个中文字符，点明核心依据（资源倒计时/装备差/等级差/金币与血蓝/阵亡人数差）。\n"
                "5. 【实时制胜条件 (win_condition)】每次决策先思考当前局势下双方真正的赢法（谁肥谁能C、该打正面5v5/抓单/控龙魂/41分推，还是避战保大核翻盘），并在 win_condition 输出（<= 26 个中文字符），让 direction 严格服务于当前制胜条件。\n"
                "6. 若局势平稳、大方向与上条一致且非手动询问，设 should_notify=false。\n"
                "7. 严禁编造战况数据里没有的信息（不要臆测未提供的小地图站位，聚焦数据可见的节奏与资源时间窗）。\n"
                "8. 【Curtis 玩家心态与决策原则】始终聚焦自身可控因素；强调利用敌方打野露头时机做激进决策、未露头时稳健控线做视野；"
                "当个人阵亡较多或团队落后时，严禁“努力过度”（强行 1vN 或高风险开团），优先减少失误、吃安全线让发育好的队友（尤其是会玩的打野）带动比赛，不轻言投降。"
            )
            if self._learning_goals:
                lines.append(
                    f"【本局学习目标（刻意练习焦点）】{'；'.join(self._learning_goals)}"
                )
            if self._pregame_plan is not None and self._pregame_plan.role_identity:
                p = self._pregame_plan
                plan_lines = [
                    "【本局局前既定战术】",
                    f"- 身份定位：{p.role_identity}",
                ]
                if p.win_condition:
                    plan_lines.append(f"- 局前制胜条件：{p.win_condition}")
                if p.skill_tips:
                    plan_lines.append(f"- 技能核心：{p.skill_tips}")
                plan_lines.extend(
                    [
                        f"- 前期(0-14m)：{p.early_game}",
                        f"- 中期(14-25m)：{p.mid_game}",
                        f"- 后期(25m+)：{p.late_game}",
                        f"- 团战打法：{p.teamfight_plan}",
                    ]
                )
                lines.append("\n".join(plan_lines))
            elif self._opening_plan:
                lines.append(f"【本局前期既定思路】{self._opening_plan}")
            if self._lineup_profiles:
                allies_p = self._lineup_profiles.get("allies") or []
                enemies_p = self._lineup_profiles.get("enemies") or []
                prof_lines = ["【本局双方近期单双排画像（近10场官方开局公开数据）】"]
                if allies_p:
                    prof_lines.append("己方：" + "；".join(allies_p))
                if enemies_p:
                    prof_lines.append("敌方：" + "；".join(enemies_p))
                lines.append("\n".join(prof_lines))
            if self._last_direction:
                lines.append(f"【上一条已提示方向】{self._last_direction}")

        if is_opening:
            lines.append("【阶段】开局初始化：结合局前定位与阵容发力期，给出前 3 分钟第一波最关键的对线/防敌方打野/3分钟河蟹与首波回城节奏，设为 should_notify=true。")
        elif is_manual:
            lines.append("【阶段】玩家手动热键询问：必须给出接下来 20~45 秒最该立刻执行的宏观行动方向，设为 should_notify=true。")

        mindset_hint = _build_behind_mindset_hint(snapshot, is_death=is_death)
        if mindset_hint:
            lines.append(mindset_hint)

        lines.append(f"【触发原因】{trigger_reason}")
        lines.append(f"【实时战况JSON】{compact_json}")
        return "\n".join(lines)

    def _send_turn(self, prompt: str, timeout: float) -> dict[str, Any]:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise RuntimeError("agy 进程未启动或已退出。")

        while not self._events_q.empty():
            try:
                self._events_q.get_nowait()
            except queue.Empty:
                break

        payload = {"event": "user", "message": {"content": prompt}}
        try:
            proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            proc.stdin.flush()
        except OSError as exc:
            self.close()
            return {"status": "ERROR", "error": f"写入 agy stdin 失败: {exc}"}

        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                stderr_tail = " | ".join(self._stderr_tail[-5:])
                if stderr_tail:
                    logger.warning(
                        "agy turn timed out after %.1fs; restarting session. stderr: %s",
                        timeout,
                        stderr_tail[:500],
                    )
                else:
                    logger.warning("agy turn timed out after %.1fs; restarting session.", timeout)
                self.close()
                return {"status": "ERROR", "error": f"agy 响应超时({timeout:.0f}s)"}
            try:
                ev = self._events_q.get(timeout=min(0.5, remaining))
            except queue.Empty:
                if proc.poll() is not None:
                    stderr_msg = "\n".join(self._stderr_tail[-8:])
                    self.close()
                    return {"status": "ERROR", "error": f"agy 进程意外退出: {stderr_msg}"}
                continue

            if ev is None:
                stderr_msg = "\n".join(self._stderr_tail[-8:])
                self.close()
                return {"status": "ERROR", "error": f"agy stdout 关闭: {stderr_msg}"}

            if ev.get("event") == "result":
                result = ev.get("result")
                if isinstance(result, dict):
                    return result
                return {"status": "ERROR", "error": f"非预期 result 结构: {ev}"}

    def _read_stdout(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    self._events_q.put(json.loads(line))
                except json.JSONDecodeError:
                    logger.debug("Non-JSON stdout from agy: %s", line[:200])
        finally:
            self._events_q.put(None)

    def _read_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        for line in proc.stderr:
            text = line.rstrip()
            if text:
                self._stderr_tail.append(text)
                if len(self._stderr_tail) > 50:
                    self._stderr_tail.pop(0)
                logger.debug("agy stderr: %s", text)


class AgyVisionSession:
    """Async persistent stream-json vision session that inspects screenshots via read_file."""

    def __init__(self, cfg: AgyConfig, cwd: Path) -> None:
        self._cfg = cfg
        self._cwd = cwd
        self._proc = _StreamJsonProcess(cfg, cwd)
        self._turns_in_session = 0
        self._pregame_plan: PreGamePlan | None = None
        self._lineup_profiles: dict[str, list[str]] | None = None
        self._last_summary = ""
        self._lock = threading.Lock()

    def set_pregame_plan(self, plan: PreGamePlan) -> None:
        with self._lock:
            self._pregame_plan = plan

    def set_lineup_profiles(self, profiles: dict[str, list[str]] | None) -> None:
        with self._lock:
            self._lineup_profiles = profiles

    def warm_session(self) -> None:
        """Pre-start the persistent vision agy session in the background."""
        if not self._cfg.vision_enabled:
            return
        with self._lock:
            if self._proc.is_alive():
                return
            try:
                self._start_locked()
            except Exception as exc:
                logger.debug("Pre-warm vision agy session skipped: %s", exc)

    def _start_locked(self) -> None:
        if self._proc.is_alive():
            return
        model = self._cfg.vision_model.strip() or self._cfg.model
        self._proc.start(
            model=model,
            schema_path=self._cfg.vision_schema_path,
            add_dir=self._cfg.frames_dir,
        )
        self._turns_in_session = 0

    def close(self) -> None:
        with self._lock:
            self._turns_in_session = 0
            self._proc.close()

    def reset_match(self, keep_pregame_plan: bool = False) -> None:
        with self._lock:
            if not keep_pregame_plan:
                self._pregame_plan = None
                self._lineup_profiles = None
            self._last_summary = ""
            if keep_pregame_plan and self._proc.is_alive() and self._turns_in_session == 0:
                return
            self._turns_in_session = 0
            self._proc.close()

    def mark_notified(self, action: str, missing_prediction: str) -> None:
        parts = [p.strip() for p in (action, missing_prediction) if p and p.strip()]
        if not parts:
            return
        with self._lock:
            self._last_summary = " | ".join(parts)

    def analyze(
        self,
        snapshot: GameSnapshot,
        trigger_reason: str,
        screen_path: Path,
        *,
        is_manual: bool = False,
    ) -> VisionAnalysis:
        with self._lock:
            if self._turns_in_session >= self._cfg.vision_max_turns_per_session:
                logger.info(
                    "Rotating vision agy session after %d turns to keep image context compact.",
                    self._turns_in_session,
                )
                self._proc.close()
                self._turns_in_session = 0

            self._start_locked()
            prompt = self._build_prompt(
                snapshot=snapshot,
                trigger_reason=trigger_reason,
                screen_path=screen_path,
                is_manual=is_manual,
            )

            t0 = time.monotonic()
            result_payload = self._proc.send_turn(prompt, timeout=self._cfg.vision_timeout_sec)
            status = str(result_payload.get("status", "ERROR"))
            if status != "SUCCESS" and _is_retryable_pipe_error(str(result_payload.get("error", ""))):
                logger.warning("Vision agy pipe dropped; restarting session and retrying once.")
                self._proc.close()
                self._turns_in_session = 0
                self._start_locked()
                prompt = self._build_prompt(
                    snapshot=snapshot,
                    trigger_reason=trigger_reason,
                    screen_path=screen_path,
                    is_manual=is_manual,
                )
                result_payload = self._proc.send_turn(prompt, timeout=self._cfg.vision_timeout_sec)
                status = str(result_payload.get("status", "ERROR"))
            elapsed = time.monotonic() - t0
            self._turns_in_session += 1

            if status != "SUCCESS":
                err = str(result_payload.get("error") or "\n".join(self._proc.stderr_tail[-5:]))
                if "auth" in err.lower() or "sign in" in err.lower():
                    raise AgyAuthError("agy CLI 未登录，请先配置代理并在终端运行 `agy` 完成登录。")
                return VisionAnalysis(
                    should_notify=False,
                    urgency="low",
                    next_minute_action="",
                    missing_prediction="",
                    reason="",
                    next_objective="",
                    duration_sec=elapsed,
                    raw_error=err,
                )

            data = result_payload.get("structured_output")
            if not isinstance(data, dict):
                data = _parse_vision_json_fallback(str(result_payload.get("response", "")))

            return VisionAnalysis(
                should_notify=bool(data.get("should_notify", False)),
                urgency=_normalize_urgency(str(data.get("urgency", "medium"))),
                next_minute_action=str(data.get("next_minute_action", "")).strip(),
                missing_prediction=str(data.get("missing_prediction", "")).strip(),
                reason=str(data.get("reason", "")).strip(),
                next_objective=str(data.get("next_objective", "")).strip(),
                duration_sec=elapsed,
            )

    @staticmethod
    def _format_enemy_key_targets(snapshot: GameSnapshot) -> str:
        """Highlight enemy Jungler and Mid (champion name, level, alive/dead status) for tracking."""
        jg_parts: list[str] = []
        mid_parts: list[str] = []
        other_parts: list[str] = []
        for p in snapshot.enemies:
            pos = (p.position or "").upper()
            status = f"阵亡(复活{int(round(p.respawn_timer))}s)" if p.is_dead else "存活"
            desc = f"{p.champion}(Lv{p.level},{status})"
            if pos == "JUNGLE":
                jg_parts.append(desc)
            elif pos == "MIDDLE":
                mid_parts.append(desc)
            else:
                other_parts.append(f"{pos or '?'}:{desc}")
        segs: list[str] = []
        if jg_parts:
            segs.append("敌方打野=" + "/".join(jg_parts))
        if mid_parts:
            segs.append("敌方中路=" + "/".join(mid_parts))
        if other_parts:
            segs.append("其余敌方=" + "、".join(other_parts))
        return " | ".join(segs)

    def _build_prompt(
        self,
        *,
        snapshot: GameSnapshot,
        trigger_reason: str,
        screen_path: Path,
        is_manual: bool,
    ) -> str:
        compact_json = json.dumps(snapshot.to_compact_dict(), ensure_ascii=False)
        lines: list[str] = []

        if self._turns_in_session == 0:
            lines.append(
                "你是一位王者段位英雄联盟异步视觉战术分析师。你会收到游戏全屏截图（包含主画面兵线/血蓝/眼位与右下角小地图）和同步的实时战况 JSON。\n"
                "你的两项核心任务：\n"
                "1. 【一分钟后的行动指导 (next_minute_action)】：看图存在数秒延迟，严禁给 10 秒内就过期的微操。必须给出【从现在起约 1 分钟后（未来 45~90 秒）】最该提前布局与执行的宏观行动（如提前控/推下波线回城补装、提前占小龙/巢虫/先锋河道视野、避开敌方强势时间窗转边线吃线、防绕后站位）。\n"
                "2. 【敌方消失人员位置预测 (missing_prediction)】：重点预测**敌方打野与敌方中路**的位置与动向！\n"
                "   - 先核对实时战况 JSON：已阵亡的英雄直接标明“复活中”，绝不猜测其在野区/河道。\n"
                "   - 仔细观察右下角小地图：哪些敌方头像当前露头、哪些在战争迷雾中消失？结合当前游戏时间、野区刷新/资源倒计时、各路兵线推压深度、蓝红方地形与英雄游走特性，推断消失的敌方打野和中路最可能的位置与未来 1 分钟动向（若二者在小地图可见，说明其露头位置与下一步动向；若辅助等其他关键位也消失游走，可简短顺带）。\n"
                "   - 推理使用“大概率/可能/疑似”等克制措辞，严禁把未看到的点位说成确定看见。\n"
                "3. 【工具调用规则】先调用一次 read_file 读取下方提供的游戏截图路径（使用 medium 分辨率即可兼顾速度与小地图清晰度），看图后立刻输出精炼 JSON，不要多余推理。\n"
                "4. 【字数控制】next_minute_action <= 34字；missing_prediction <= 46字（主次分明：打野、中路优先）；reason <= 36字；next_objective <= 10字。\n"
                "5. 若敌方打野/中路动向与上次无明显变化且1分钟后节奏平稳（非手动触发），可设 should_notify=false；若存在 Gank/抓边/蹲草风险或关键资源提前布局窗口，设 should_notify=true 且 urgency='high'。"
            )
            lines.append(
                _build_vision_docs_guidance(
                    self._cwd,
                    timeout_sec=self._cfg.vision_timeout_sec,
                )
            )
            if self._pregame_plan is not None and self._pregame_plan.role_identity:
                p = self._pregame_plan
                win_part = f" | 制胜:{p.win_condition}" if p.win_condition else ""
                lines.append(
                    f"【本局既定战术摘要】定位:{p.role_identity}{win_part} | 记忆:{p.compact_memory or p.teamfight_plan}"
                )
            if self._last_summary:
                lines.append(f"【上一轮视野预判】{self._last_summary}")

        if is_manual:
            lines.append("【阶段】玩家手动热键询问：必须结合截图给出 1 分钟后的行动指导和敌方打野/中路位置预测，设 should_notify=true。")

        enemy_targets = self._format_enemy_key_targets(snapshot)
        if enemy_targets:
            lines.append(f"【重点追踪目标】{enemy_targets}")
        lines.append(f"【触发原因】{trigger_reason}")
        lines.append(
            f"【全屏游戏截图路径】{screen_path.resolve()} "
            "（请先用 read_file(medium分辨率) 查看主画面兵线/状态与右下角小地图，再立刻输出 JSON）"
        )
        lines.append(f"【实时战况JSON】{compact_json}")
        return "\n".join(lines)


def _build_vision_docs_guidance(cwd: Path, *, timeout_sec: float) -> str:
    """Build distilled Coach Curtis docs principles + on-demand file index for async vision."""
    docs_dir = cwd / "docs"
    docs_root = str(docs_dir.resolve()) if docs_dir.is_dir() else "docs"
    return (
        "【Coach Curtis 战术知识库（docs 核心决策法则 + 按需深读索引）】\n"
        "分析未来 1 分钟宏观行动与打野/中路动向时，优先遵循以下核心法则：\n"
        "- 回城与 Tempo：小龙/资源刷新前 40~50 秒提前清线并全队同步回城（宁买散件准时到场，不贪大件或无意义边线塔）；"
        "注意下波是否为炮车波，炮车出门前硬推前一波回城可白赚 Tempo；回城位置宁远勿近，残血被卡线可叫打野帮推。\n"
        "- 兵线与防 Gank：慢推囤大波兵进塔是长手/劣势回城安全窗口，但出塔前必先做一侧河道眼防抓；"
        "反弹线回推时先插眼再控线/长换血；饰品眼不空转2层，真眼插在优势侧或下一波资源侧，20分钟后法师换蓝眼。\n"
        "- 打野追踪与游走：结合时间节点（2:30~3:00首轮河道、4:00~5:00第二轮复刷F6/石甲虫）与露头Buff/移动方向/补刀（1组野=4CS）预判敌方打野；"
        "己方打野残血/回城时不打重度换血；优先围绕己方打野和优势路游走，对手亏线强游时立刻预警并速推塔刀/拿镀层或同步回城。\n"
        "- 中期分带与抱团：中期抢中线权（先推中线者先占河道视野）；有TP去远端边线并提前TP参团；"
        "逆风/缺视野/敌方强开多时少带深线、抱团守中一塔，体面输线（保健康血量、不送人头和塔、不与AD抢中线经验、转刷安全野区）；"
        "按阵容发力期决定放慢（保血量、让前两龙稳发育）或加速（重度换血破回城节奏、夺先锋撞中一塔）。\n"
        f"- 文档目录（{docs_root}）：\n"
        "  mid-lane-fundamentals/：ep01-trading.md(换血五层级), ep02-warding.md(插眼17条实战), "
        "ep03-wave-management.md(慢推/控线/反弹线), ep04-roaming.md(游走8要素与时间差), "
        "ep05-jungle-tracking.md(打野路线/3:15河蟹/4CS公式), ep06-tempo.md(Tempo与白丢节奏5误区), "
        "ep07-game-plans-and-win-conditions.md(动态胜利条件与体面输线)\n"
        "  solo-queue-concepts/：ep01-recall-timings.md(回城时机与Tempo Base), "
        "ep02-skirmishing-and-team-fighting.md(小规模团与团战4大失误), "
        "ep03-mid-game-farming-and-side-laning.md(中期发育/带线vs抱团6因素), "
        "ep04-game-pace.md(放慢与加速对局节奏)\n"
        f"  如需针对当前特定场景核对更细案例，可用 read_file 按需读取最相关的 1 篇（注意总耗时须控制在 {timeout_sec:.0f}s 超时以内）。"
    )


def _build_behind_mindset_hint(snapshot: GameSnapshot, *, is_death: bool = False) -> str:
    """Build a concise Coach Curtis mindset/anti-overtrying cue from live match state."""
    ally_gold = sum(p.item_gold for p in snapshot.allies)
    enemy_gold = sum(p.item_gold for p in snapshot.enemies)
    gold_diff = ally_gold - enemy_gold

    me = next(
        (
            p
            for p in snapshot.allies
            if (snapshot.active_name and p.name == snapshot.active_name)
            or p.champion == snapshot.active_champion
        ),
        None,
    )
    my_deaths = me.deaths if me is not None else 0
    is_behind = my_deaths >= 3 or gold_diff <= -2500

    parts: list[str] = []
    if is_death or snapshot.active_is_dead:
        parts.append(
            "【阵亡防Tilt窗口】玩家刚阵亡，保持冷静玩家心态，聚焦复活后最稳健的可控发育/转线动作，避免急躁上头或努力过度。"
        )

    if is_behind:
        ally_jg = next(
            (
                p
                for p in snapshot.allies
                if p is not me and p.position.strip().lower() in {"jungle", "jg", "打野"}
            ),
            None,
        )
        jg_solid = (
            ally_jg is not None
            and (ally_jg.kills + ally_jg.assists) >= max(2, ally_jg.deaths * 2)
            and ally_jg.deaths <= 3
        )
        if jg_solid and ally_jg is not None:
            parts.append(
                f"【逆风不投锚点】当前个人/团队暂落后(成装差{gold_diff})，但己方打野 {ally_jg.champion}({ally_jg.kills}/{ally_jg.deaths}/{ally_jg.assists}) 发育节奏良好；"
                "建议优先稳住减少失误、吃安全线、围绕打野打反手，严禁努力过度或轻言投降。"
            )
        else:
            parts.append(
                f"【逆风止损原则】当前个人阵亡{my_deaths}次/团队成装差{gold_diff}，严禁努力过度(强行1vN或冒险先手)，"
                "优先减少失误、吃安全兵线补发育，让队友能带动比赛。"
            )

    return "\n".join(parts)


def _parse_win_probability(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(round(float(raw)))
    except (TypeError, ValueError):
        return None
    return max(0, min(100, val))


def _normalize_urgency(raw: str) -> str:
    val = raw.strip().lower()
    return val if val in {"low", "medium", "high"} else "medium"


def _parse_json_fallback(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.DOTALL)
    if fence:
        cleaned = fence.group(1)
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    return {
        "should_notify": bool(cleaned),
        "urgency": "medium",
        "direction": cleaned[:24],
        "reason": "",
        "next_objective": "",
        "win_condition": "",
    }


def _parse_vision_json_fallback(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.DOTALL)
    if fence:
        cleaned = fence.group(1)
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    return {
        "should_notify": bool(cleaned),
        "urgency": "medium",
        "next_minute_action": cleaned[:34],
        "missing_prediction": "",
        "reason": "",
        "next_objective": "视野预判",
    }
