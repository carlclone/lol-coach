from __future__ import annotations

import ctypes
from dataclasses import dataclass
import logging
import queue
import sys
import tkinter as tk
from typing import Literal

from lol_coach.agy_bridge import CoachDecision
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
    kind: Literal["decision", "status", "hide", "stop"]
    decision: CoachDecision | None = None
    game_time: str = ""
    status_text: str = ""
    duration_sec: float = 0.0


class ClickThroughOverlay:
    """Borderless, always-on-top, click-through floating macro bar for Windows."""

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

    def show_decision(self, decision: CoachDecision, game_time: str) -> None:
        self._cmd_q.put(
            _OverlayCommand(
                kind="decision",
                decision=decision,
                game_time=game_time,
                duration_sec=self._cfg.display_seconds,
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

        # Outer 1px border frame
        outer = tk.Frame(root, bg="#0B1220", padx=0, pady=0)
        outer.pack(fill="both", expand=True, padx=1, pady=1)

        # Left urgency color bar
        accent = tk.Frame(outer, bg="#0AC8B9", width=5)
        accent.pack(side="left", fill="y")
        self._accent_bar = accent

        content = tk.Frame(outer, bg="#0B1220", padx=12, pady=7)
        content.pack(side="left", fill="both", expand=True)

        # Row 1: Objective badge + Main macro direction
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
            font=(self._cfg.font_family, 12, "bold"),
            anchor="w",
            justify="left",
            wraplength=max(260, self._cfg.width - 170),
        )
        direction.pack(side="left", fill="x", expand=True)
        self._direction_lbl = direction

        # Row 2: Reason + game time / latency meta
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

        root.geometry(f"{self._cfg.width}x66+{self._cfg.x}+{self._cfg.y}")
        root.update_idletasks()
        self._apply_win32_click_through(root)

        # Start hidden until first message arrives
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
        except queue.Empty:
            pass

        root.after(80, self._poll_commands)

    def _render_decision(self, decision: CoachDecision, game_time: str, duration_sec: float) -> None:
        root = self._root
        if root is None:
            return
        accent_hex, badge_bg, badge_fg = URGENCY_COLORS.get(
            decision.urgency, URGENCY_COLORS["medium"]
        )
        if self._accent_bar:
            self._accent_bar.configure(bg=accent_hex)
        if self._badge_lbl:
            tag = decision.next_objective or ("紧急" if decision.urgency == "high" else "宏观")
            self._badge_lbl.configure(text=tag, bg=badge_bg, fg=badge_fg)
            if not self._badge_lbl.winfo_ismapped():
                self._badge_lbl.pack(side="left", padx=(0, 8))
        if self._direction_lbl:
            self._direction_lbl.configure(text=decision.direction, fg="#F8FAFC")
        if self._reason_lbl:
            self._reason_lbl.configure(text=decision.reason)
        if self._meta_lbl:
            meta_parts = [p for p in [game_time, f"{decision.duration_sec:.1f}s" if decision.duration_sec > 0 else ""] if p]
            self._meta_lbl.configure(text=" · ".join(meta_parts))

        self._show_and_schedule_hide(duration_sec)

    def _render_status(self, text: str, duration_sec: float) -> None:
        root = self._root
        if root is None:
            return
        if self._accent_bar:
            self._accent_bar.configure(bg="#38BDF8")
        if self._badge_lbl:
            self._badge_lbl.configure(text="COACH", bg="#0F2942", fg="#BAE6FD")
        if self._direction_lbl:
            self._direction_lbl.configure(text=text, fg="#E2E8F0")
        if self._reason_lbl:
            self._reason_lbl.configure(text="按 F8 可随时主动请求当前局势大方向 · 鼠标穿透已开启")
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
