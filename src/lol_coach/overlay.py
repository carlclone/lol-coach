from __future__ import annotations

import ctypes
from dataclasses import dataclass
import logging
import queue
import sys
import tkinter as tk
from typing import Literal

from lol_coach.agy_bridge import ChampPickAdvice, CoachDecision, PreGamePlan
from lol_coach.config import OverlayConfig

logger = logging.getLogger(__name__)

# Win32 constants for click-through, non-activating topmost overlay
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
HWND_TOPMOST = -1
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020

URGENCY_COLORS = {
    "high": ("#FF5A36", "#3B1510", "#FFD4C9"),
    "medium": ("#0AC8B9", "#0D2B30", "#CCFBF1"),
    "low": ("#64748B", "#1E293B", "#CBD5E1"),
}


@dataclass(slots=True)
class _OverlayCommand:
    kind: Literal["decision", "status", "champ_picks", "pregame_plan", "hide", "stop"]
    decision: CoachDecision | None = None
    champ_picks: ChampPickAdvice | None = None
    pregame_plan: PreGamePlan | None = None
    champion: str = ""
    game_time: str = ""
    status_text: str = ""
    duration_sec: float = 0.0


class ClickThroughOverlay:
    """Borderless, always-on-top, click-through floating overlay for pre-game cards & in-game macro bar."""

    def __init__(self, cfg: OverlayConfig) -> None:
        self._cfg = cfg
        self._cmd_q: queue.Queue[_OverlayCommand] = queue.Queue()
        self._root: tk.Tk | None = None
        self._hide_after_id: str | None = None
        self._accent_bar: tk.Frame | None = None
        self._badge_lbl: tk.Label | None = None
        self._direction_lbl: tk.Label | None = None
        self._reason_lbl: tk.Label | None = None
        self._meta_lbl: tk.Label | None = None
        self._detail_frame: tk.Frame | None = None

    def show_decision(self, decision: CoachDecision, game_time: str) -> None:
        self._cmd_q.put(
            _OverlayCommand(
                kind="decision",
                decision=decision,
                game_time=game_time,
                duration_sec=self._cfg.display_seconds,
            )
        )

    def show_champ_picks(self, advice: ChampPickAdvice, duration_sec: float | None = None) -> None:
        self._cmd_q.put(
            _OverlayCommand(
                kind="champ_picks",
                champ_picks=advice,
                duration_sec=duration_sec if duration_sec is not None else self._cfg.pregame_display_seconds,
            )
        )

    def show_pregame_plan(
        self,
        plan: PreGamePlan,
        champion: str = "",
        duration_sec: float | None = None,
    ) -> None:
        self._cmd_q.put(
            _OverlayCommand(
                kind="pregame_plan",
                pregame_plan=plan,
                champion=champion,
                duration_sec=duration_sec if duration_sec is not None else self._cfg.pregame_display_seconds,
            )
        )

    def show_status(self, text: str, duration_sec: float = 4.0) -> None:
        self._cmd_q.put(
            _OverlayCommand(
                kind="status",
                status_text=text,
                duration_sec=duration_sec,
            )
        )

    def hide(self) -> None:
        self._cmd_q.put(_OverlayCommand(kind="hide"))

    def stop(self) -> None:
        self._cmd_q.put(_OverlayCommand(kind="stop"))

    def run_mainloop(self) -> None:
        """Must be called on the main thread on Windows."""
        root = tk.Tk()
        self._root = root
        root.title("LoL Macro Coach Overlay")
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.attributes("-alpha", self._cfg.alpha)
        root.configure(bg="#1E2D45")

        outer = tk.Frame(root, bg="#0B1220", padx=0, pady=0)
        outer.pack(fill="both", expand=True, padx=1, pady=1)

        accent = tk.Frame(outer, bg="#0AC8B9", width=5)
        accent.pack(side="left", fill="y")
        self._accent_bar = accent

        content = tk.Frame(outer, bg="#0B1220", padx=12, pady=7)
        content.pack(side="left", fill="both", expand=True)

        # Row 1: Badge + Main Title / Direction
        top_row = tk.Frame(content, bg="#0B1220")
        top_row.pack(fill="x", anchor="w")

        badge = tk.Label(
            top_row,
            text="",
            bg="#0D2B30",
            fg="#CCFBF1",
            font=(self._cfg.font_family, 9, "bold"),
            padx=6,
            pady=1,
        )
        badge.pack(side="left", padx=(0, 8))
        self._badge_lbl = badge

        direction = tk.Label(
            top_row,
            text="",
            bg="#0B1220",
            fg="#F8FAFC",
            font=(self._cfg.font_family, 11, "bold"),
            anchor="w",
            justify="left",
            wraplength=max(260, self._cfg.width - 170),
        )
        direction.pack(side="left", fill="x", expand=True)
        self._direction_lbl = direction

        # Row 2: Reason + Meta (for slim in-game mode)
        bottom_row = tk.Frame(content, bg="#0B1220")
        bottom_row.pack(fill="x", anchor="w", pady=(3, 0))

        reason = tk.Label(
            bottom_row,
            text="",
            bg="#0B1220",
            fg="#94A3B8",
            font=(self._cfg.font_family, 9),
            anchor="w",
            justify="left",
            wraplength=max(260, self._cfg.width - 140),
        )
        reason.pack(side="left", fill="x", expand=True)
        self._reason_lbl = reason

        meta = tk.Label(
            bottom_row,
            text="",
            bg="#0B1220",
            fg="#64748B",
            font=(self._cfg.font_family, 8),
            anchor="e",
        )
        meta.pack(side="right", padx=(8, 0))
        self._meta_lbl = meta

        # Expandable detail rows (used only in pre-game pick / tactical briefing mode)
        detail = tk.Frame(content, bg="#0B1220")
        self._detail_frame = detail

        root.geometry(f"{self._cfg.width}x66+{self._cfg.x}+{self._cfg.y}")
        root.update_idletasks()
        self._apply_win32_click_through(root)

        root.withdraw()
        root.after(80, self._poll_commands)
        try:
            root.mainloop()
        except KeyboardInterrupt:
            pass
        finally:
            try:
                root.destroy()
            except tk.TclError:
                pass

    def _apply_win32_click_through(self, root: tk.Tk) -> None:
        if sys.platform != "win32":
            return
        try:
            user32 = ctypes.windll.user32
            hwnd = user32.GetParent(root.winfo_id()) or root.winfo_id()
            ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            new_style = (
                ex_style
                | WS_EX_LAYERED
                | WS_EX_TRANSPARENT
                | WS_EX_TOOLWINDOW
                | WS_EX_NOACTIVATE
            )
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, new_style)
            user32.SetWindowPos(
                hwnd,
                HWND_TOPMOST,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED,
            )
        except Exception as exc:
            logger.warning("Failed to enable Win32 click-through style: %s", exc)

    def _poll_commands(self) -> None:
        root = self._root
        if root is None:
            return
        try:
            while True:
                cmd = self._cmd_q.get_nowait()
                if cmd.kind == "stop":
                    root.quit()
                    return
                if cmd.kind == "hide":
                    self._cancel_hide_timer()
                    root.withdraw()
                elif cmd.kind == "status":
                    self._render_status(cmd.status_text, cmd.duration_sec)
                elif cmd.kind == "decision" and cmd.decision is not None:
                    self._render_decision(cmd.decision, cmd.game_time, cmd.duration_sec)
                elif cmd.kind == "champ_picks" and cmd.champ_picks is not None:
                    self._render_champ_picks(cmd.champ_picks, cmd.duration_sec)
                elif cmd.kind == "pregame_plan" and cmd.pregame_plan is not None:
                    self._render_pregame_plan(cmd.pregame_plan, cmd.champion, cmd.duration_sec)
        except queue.Empty:
            pass

        root.after(80, self._poll_commands)

    def _clear_details(self) -> None:
        if self._detail_frame is None:
            return
        for child in self._detail_frame.winfo_children():
            child.destroy()
        self._detail_frame.pack_forget()

    def _set_detail_rows(self, rows: list[tuple[str, str, str]]) -> None:
        """Render structured key-value rows: (tag_text, tag_color, body_text)."""
        if self._detail_frame is None:
            return
        self._clear_details()
        wrap = max(280, self._cfg.width - 135)
        for tag, tag_fg, body in rows:
            if not body:
                continue
            row = tk.Frame(self._detail_frame, bg="#0B1220")
            row.pack(fill="x", anchor="w", pady=(2, 0))
            tk.Label(
                row,
                text=tag,
                bg="#132036",
                fg=tag_fg,
                font=(self._cfg.font_family, 8, "bold"),
                padx=5,
                pady=1,
                width=10,
                anchor="center",
            ).pack(side="left", padx=(0, 8), anchor="n")
            tk.Label(
                row,
                text=body,
                bg="#0B1220",
                fg="#E2E8F0",
                font=(self._cfg.font_family, 9),
                anchor="w",
                justify="left",
                wraplength=wrap,
            ).pack(side="left", fill="x", expand=True)
        self._detail_frame.pack(fill="x", anchor="w", pady=(5, 2))

    def _render_decision(self, decision: CoachDecision, game_time: str, duration_sec: float) -> None:
        self._clear_details()
        accent_hex, badge_bg, badge_fg = URGENCY_COLORS.get(
            decision.urgency, URGENCY_COLORS["medium"]
        )
        if self._accent_bar:
            self._accent_bar.configure(bg=accent_hex)
        if self._badge_lbl:
            tag = decision.next_objective or ("紧急" if decision.urgency == "high" else "宏观")
            self._badge_lbl.configure(text=tag, bg=badge_bg, fg=badge_fg)
        if self._direction_lbl:
            self._direction_lbl.configure(text=decision.direction, fg="#F8FAFC")
        if self._reason_lbl:
            self._reason_lbl.configure(text=decision.reason)
        if self._meta_lbl:
            meta_parts = [
                p
                for p in [game_time, f"{decision.duration_sec:.1f}s" if decision.duration_sec > 0 else ""]
                if p
            ]
            self._meta_lbl.configure(text=" · ".join(meta_parts))

        self._show_and_schedule_hide(duration_sec)

    def _render_champ_picks(self, advice: ChampPickAdvice, duration_sec: float) -> None:
        if self._accent_bar:
            self._accent_bar.configure(bg="#F59E0B")
        if self._badge_lbl:
            self._badge_lbl.configure(text="BP 推荐", bg="#3D2607", fg="#FDE68A")
        if self._direction_lbl:
            self._direction_lbl.configure(
                text=advice.draft_summary or "结合当前 BP 阵容，推荐以下英雄：",
                fg="#FEF3C7",
            )
        if self._reason_lbl:
            self._reason_lbl.configure(text="按 F8 可根据最新 BP 重新刷新推荐")
        if self._meta_lbl:
            self._meta_lbl.configure(text=f"{advice.duration_sec:.1f}s" if advice.duration_sec > 0 else "")

        rows = [
            (f"推荐 {idx + 1}", "#FBBF24", f"{rec.champion} — {rec.reason}")
            for idx, rec in enumerate(advice.recommendations)
        ]
        self._set_detail_rows(rows)
        self._show_and_schedule_hide(duration_sec)

    def _render_pregame_plan(self, plan: PreGamePlan, champion: str, duration_sec: float) -> None:
        if self._accent_bar:
            self._accent_bar.configure(bg="#A855F7")
        if self._badge_lbl:
            badge_txt = f"局前战术 · {champion}" if champion else "局前战术"
            self._badge_lbl.configure(text=badge_txt, bg="#2E1065", fg="#E9D5FF")
        if self._direction_lbl:
            self._direction_lbl.configure(
                text=f"身份定位：{plan.role_identity}",
                fg="#F8FAFC",
            )
        if self._reason_lbl:
            self._reason_lbl.configure(text="已同步至局中实时教练记忆 · 进入对局后自动切换为极简文字条")
        if self._meta_lbl:
            self._meta_lbl.configure(text=f"{plan.duration_sec:.1f}s" if plan.duration_sec > 0 else "")

        self._set_detail_rows(
            [
                ("前期 0-14m", "#38BDF8", plan.early_game),
                ("中期 14-25m", "#34D399", plan.mid_game),
                ("后期 25m+", "#FBBF24", plan.late_game),
                ("团战打法", "#FB7185", plan.teamfight_plan),
            ]
        )
        self._show_and_schedule_hide(duration_sec)

    def _render_status(self, text: str, duration_sec: float) -> None:
        self._clear_details()
        if self._accent_bar:
            self._accent_bar.configure(bg="#38BDF8")
        if self._badge_lbl:
            self._badge_lbl.configure(text="COACH", bg="#0F2942", fg="#BAE6FD")
        if self._direction_lbl:
            self._direction_lbl.configure(text=text, fg="#E2E8F0")
        if self._reason_lbl:
            self._reason_lbl.configure(text="按 F8 可随时主动请求分析 · 鼠标穿透已开启")
        if self._meta_lbl:
            self._meta_lbl.configure(text="")

        self._show_and_schedule_hide(duration_sec)

    def _show_and_schedule_hide(self, duration_sec: float) -> None:
        root = self._root
        if root is None:
            return
        root.update_idletasks()
        req_h = max(62, root.winfo_reqheight())
        root.geometry(f"{self._cfg.width}x{req_h}+{self._cfg.x}+{self._cfg.y}")
        root.deiconify()
        root.attributes("-topmost", True)
        self._apply_win32_click_through(root)

        self._cancel_hide_timer()
        if duration_sec > 0:
            self._hide_after_id = root.after(int(duration_sec * 1000), root.withdraw)

    def _cancel_hide_timer(self) -> None:
        if self._root is not None and self._hide_after_id is not None:
            try:
                self._root.after_cancel(self._hide_after_id)
            except tk.TclError:
                pass
            self._hide_after_id = None
