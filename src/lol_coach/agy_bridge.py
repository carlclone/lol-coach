from __future__ import annotations

from dataclasses import dataclass
import json
import logging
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

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class CoachDecision:
    should_notify: bool
    urgency: str  # "low" | "medium" | "high"
    direction: str
    reason: str
    next_objective: str
    duration_sec: float = 0.0
    raw_error: str = ""


class AgyAuthError(RuntimeError):
    """Raised when local agy CLI is not logged in."""


class AgyCoachSession:
    """Persistent stream-json session backed by local `agy` CLI (1 process per LoL match)."""

    def __init__(self, cfg: AgyConfig, cwd: Path) -> None:
        self._cfg = cfg
        self._cwd = cwd
        self._proc: subprocess.Popen[str] | None = None
        self._events_q: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._stderr_tail: list[str] = []
        self._turns_in_session = 0
        self._opening_plan = ""
        self._last_direction = ""
        self._lock = threading.Lock()

    def start(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return

        exe = shutil.which(self._cfg.executable)
        if not exe:
            raise FileNotFoundError(
                f"找不到 `{self._cfg.executable}` 可执行文件，请确认已安装 Antigravity CLI 并在 PATH 中。"
            )

        self._cfg.frames_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            exe,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--model",
            self._cfg.model,
            "--add-dir",
            str(self._cfg.frames_dir.resolve()),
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

        creationflags = 0
        if hasattr(subprocess, "CREATE_NO_WINDOW"):
            creationflags = subprocess.CREATE_NO_WINDOW

        self._proc = subprocess.Popen(
            cmd,
            cwd=str(self._cwd),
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

    def reset_match(self) -> None:
        with self._lock:
            self._opening_plan = ""
            self._last_direction = ""
            self.close()

    def analyze(
        self,
        snapshot: GameSnapshot,
        trigger_reason: str,
        minimap_path: Path | None,
        is_opening: bool = False,
        is_manual: bool = False,
    ) -> CoachDecision:
        with self._lock:
            if self._turns_in_session >= self._cfg.max_turns_per_session:
                logger.info("Rotating agy session after %d turns to keep context compact.", self._turns_in_session)
                self.close()

            self.start()
            prompt = self._build_prompt(
                snapshot=snapshot,
                trigger_reason=trigger_reason,
                minimap_path=minimap_path,
                is_opening=is_opening,
                is_manual=is_manual,
            )

            t0 = time.monotonic()
            result_payload = self._send_turn(prompt, timeout=self._cfg.timeout_sec)
            elapsed = time.monotonic() - t0
            self._turns_in_session += 1

            status = str(result_payload.get("status", "ERROR"))
            if status != "SUCCESS":
                err = str(result_payload.get("error") or "\n".join(self._stderr_tail[-5:]))
                if "auth" in err.lower() or "sign in" in err.lower():
                    raise AgyAuthError("agy CLI 未登录，请先在终端运行 `agy` 完成登录。")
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
                duration_sec=elapsed,
            )

            if is_opening and decision.direction:
                self._opening_plan = f"{decision.direction}（{decision.reason}）"
            if decision.should_notify and decision.direction:
                self._last_direction = decision.direction

            return decision

    def _build_prompt(
        self,
        *,
        snapshot: GameSnapshot,
        trigger_reason: str,
        minimap_path: Path | None,
        is_opening: bool,
        is_manual: bool,
    ) -> str:
        compact_json = json.dumps(snapshot.to_compact_dict(), ensure_ascii=False)
        lines: list[str] = []

        if self._turns_in_session == 0:
            lines.append(
                "你是一位王者段位英雄联盟实时宏观教练，只看全局大方向，不教微操。"
                "你的每条建议都会直接显示在玩家游戏屏幕顶部的极简文字条上，因此必须极短、可执行、有因果。"
            )
            lines.append(
                "严格遵守：\n"
                "1. 若本轮提供了小地图图片路径，务必先用 read_file 查看该图片（优先使用 medium 分辨率），"
                "注意图片若是左右拼接图，左侧是约8秒前、右侧是当前，用于判断敌我动向与兵线推进方向。\n"
                "2. direction 必须 <= 24 个中文字符，直接给明确动作（例如：推完中线抢小龙河道视野，别去上路）。\n"
                "3. reason 必须 <= 30 个中文字符，点明核心依据（敌方位置/人数差/龙时间/装备差）。\n"
                "4. 若当前局势平稳、与上条建议大方向一致且非玩家手动询问，设置 should_notify=false。\n"
                "5. 严禁编造小地图和战况数据里没有的信息。"
            )
            if self._opening_plan:
                lines.append(f"【本局前期既定思路】{self._opening_plan}")
            if self._last_direction:
                lines.append(f"【上一条已提示方向】{self._last_direction}")

        if is_opening:
            lines.append("【阶段】开局阵容分析：请总结我方当前最核心的赢游戏大方向（发力期、核心资源或分推/打团倾向），设为 should_notify=true。")
        elif is_manual:
            lines.append("【阶段】玩家手动热键询问：必须给出当前最该立刻执行的大方向，设为 should_notify=true。")

        lines.append(f"【触发原因】{trigger_reason}")
        if minimap_path is not None and minimap_path.exists():
            lines.append(f"【小地图截图路径】{minimap_path.resolve()} （请先调用 read_file 查看再决策）")
        else:
            lines.append("【小地图截图】本轮未截取小地图，请仅基于实时战况数据做宏观推演。")
        lines.append(f"【实时战况JSON】{compact_json}")
        return "\n".join(lines)

    def _send_turn(self, prompt: str, timeout: float) -> dict[str, Any]:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise RuntimeError("agy 进程未启动或已退出。")

        # Drain any stale events left over from a previous timed-out turn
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
    }
