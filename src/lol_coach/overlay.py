from __future__ import annotations

import ctypes
from dataclasses import dataclass
import logging
import queue
import sys
import time
import tkinter as tk
from typing import Any, Callable, Literal

from lol_coach.agy_bridge import ChampPickAdvice, CoachDecision, PreGamePlan, VisionAnalysis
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

VISION_URGENCY_COLORS = {
    "high": ("#FF5A36", "#3B1510", "#FFD4C9"),
    "medium": ("#A855F7", "#2E1065", "#E9D5FF"),
    "low": ("#64748B", "#1E293B", "#CBD5E1"),
}

PREGAME_VIEWS = frozenset({"champ_picks", "pregame_plan"})


@dataclass(slots=True)
class _HistoryEntry:
    game_time: str
    urgency: str
    next_objective: str
    direction: str
    reason: str
    kind: str = "macro"  # "macro" | "vision"
    missing_prediction: str = ""
    win_condition: str = ""


@dataclass(slots=True)
class _OverlayCommand:
    kind: Literal[
        "decision",
        "vision",
        "status",
        "champ_picks",
        "pregame_plan",
        "toggle_history",
        "clear_history",
        "set_goals",
        "hide",
        "stop",
    ]
    decision: CoachDecision | None = None
    vision: VisionAnalysis | None = None
    champ_picks: ChampPickAdvice | None = None
    pregame_plan: PreGamePlan | None = None
    learning_goals: list[str] | None = None
    champion: str = ""
    game_time: str = ""
    status_text: str = ""
    duration_sec: float = 0.0


def _format_winrate_row(win_prob: int | None, assessment: str) -> str:
    if win_prob is not None and assessment:
        return f"预估 {win_prob}% · {assessment}"
    if win_prob is not None:
        return f"预估胜率 {win_prob}%"
    return assessment


def _winrate_color(win_prob: int | None) -> str:
    if win_prob is None:
        return "#38BDF8"
    if win_prob < 40:
        return "#FB7185"
    if win_prob < 45:
        return "#FBBF24"
    if win_prob >= 53:
        return "#34D399"
    return "#38BDF8"


def _dodge_color(dodge_advice: str, win_prob: int | None) -> str:
    if "强烈建议秒退" in dodge_advice or (win_prob is not None and win_prob < 40):
        return "#FB7185"
    if "可考虑秒退" in dodge_advice or (win_prob is not None and win_prob < 45):
        return "#FBBF24"
    return "#34D399"


class ClickThroughOverlay:
    """Borderless, always-on-top, click-through floating overlay for pre-game cards & in-game macro bar."""

    def __init__(
        self,
        cfg: OverlayConfig,
        plan_hotkey: str = "f7",
        learning_goals: list[str] | None = None,
        on_pregame_position_change: Callable[[int, int], None] | None = None,
    ) -> None:
        self._cfg = cfg
        self._plan_hotkey = plan_hotkey.strip().upper()
        self._learning_goals: list[str] = [g.strip() for g in (learning_goals or []) if g.strip()]
        self._on_pregame_position_change = on_pregame_position_change
        self._cmd_q: queue.Queue[_OverlayCommand] = queue.Queue()
        self._root: tk.Tk | None = None
        self._hide_after_id: str | None = None
        self._deferred_vision_after_id: str | None = None
        self._last_high_macro_ts: float = 0.0
        self._accent_bar: tk.Frame | None = None
        self._top_row: tk.Frame | None = None
        self._bottom_row: tk.Frame | None = None
        self._controls_frame: tk.Frame | None = None
        self._drag_lbl: tk.Label | None = None
        self._collapse_btn: tk.Label | None = None
        self._badge_lbl: tk.Label | None = None
        self._direction_lbl: tk.Label | None = None
        self._reason_lbl: tk.Label | None = None
        self._meta_lbl: tk.Label | None = None
        self._detail_frame: tk.Frame | None = None
        self._plan_btn_win: tk.Toplevel | None = None
        self._plan_btn_frame: tk.Frame | None = None
        self._plan_btn_lbl: tk.Label | None = None
        self._saved_plan: PreGamePlan | None = None
        self._saved_plan_champion: str = ""
        self._decision_history: list[_HistoryEntry] = []
        self._current_view: Literal[
            "none", "decision", "vision", "status", "champ_picks", "pregame_plan", "history_panel"
        ] = "none"
        self._is_visible: bool = False
        self._pregame_x: int = cfg.x if cfg.pregame_x is None else cfg.pregame_x
        self._pregame_y: int = cfg.y if cfg.pregame_y is None else cfg.pregame_y
        self._pregame_collapsed: bool = False
        self._drag_origin_pointer: tuple[int, int] | None = None
        self._drag_origin_win: tuple[int, int] | None = None
        self._drag_moved: bool = False

    def show_decision(self, decision: CoachDecision, game_time: str) -> None:
        self._cmd_q.put(
            _OverlayCommand(
                kind="decision",
                decision=decision,
                game_time=game_time,
                duration_sec=self._cfg.display_seconds,
            )
        )

    def show_vision_analysis(self, vision: VisionAnalysis, game_time: str) -> None:
        self._cmd_q.put(
            _OverlayCommand(
                kind="vision",
                vision=vision,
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

    def toggle_history_panel(self) -> None:
        """Toggle visibility of the match tactical briefing + historical analyses list."""
        self._cmd_q.put(_OverlayCommand(kind="toggle_history"))

    def toggle_pregame_plan(self) -> None:
        """Alias for toggle_history_panel()."""
        self.toggle_history_panel()

    def clear_match_history(self) -> None:
        """Clear cached tactical briefing & in-game history and hide the corner toggle pill."""
        self._cmd_q.put(_OverlayCommand(kind="clear_history"))

    def clear_pregame_plan(self) -> None:
        """Alias for clear_match_history()."""
        self.clear_match_history()

    def set_learning_goals(self, goals: list[str]) -> None:
        """Hot-reload active learning goals without restarting the overlay."""
        self._cmd_q.put(
            _OverlayCommand(
                kind="set_goals",
                learning_goals=[g.strip() for g in goals if g.strip()],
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

        # Row 1: Badge + Main Title / Direction + Pre-game Controls (drag + collapse)
        top_row = tk.Frame(content, bg="#0B1220")
        top_row.pack(fill="x", anchor="w")
        self._top_row = top_row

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

        controls = tk.Frame(top_row, bg="#0B1220")
        self._controls_frame = controls

        drag_lbl = tk.Label(
            controls,
            text="⋮⋮ 拖动",
            bg="#132036",
            fg="#94A3B8",
            font=(self._cfg.font_family, 8),
            padx=6,
            pady=1,
            cursor="fleur",
        )
        drag_lbl.pack(side="left", padx=(0, 4))
        self._drag_lbl = drag_lbl

        collapse_btn = tk.Label(
            controls,
            text="收起 ▴",
            bg="#1E293B",
            fg="#E2E8F0",
            font=(self._cfg.font_family, 8, "bold"),
            padx=7,
            pady=1,
            cursor="hand2",
        )
        collapse_btn.pack(side="left")
        self._collapse_btn = collapse_btn

        def _on_collapse_click(_event: tk.Event[Any]) -> str:
            self._toggle_pregame_collapsed()
            return "break"

        def _on_collapse_enter(_event: tk.Event[Any]) -> None:
            collapse_btn.configure(bg="#334155", fg="#FFFFFF")

        def _on_collapse_leave(_event: tk.Event[Any]) -> None:
            collapse_btn.configure(bg="#1E293B", fg="#E2E8F0")

        collapse_btn.bind("<Button-1>", _on_collapse_click)
        collapse_btn.bind("<Enter>", _on_collapse_enter)
        collapse_btn.bind("<Leave>", _on_collapse_leave)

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
        self._bottom_row = bottom_row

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

        for widget in (outer, accent, content, bottom_row, reason, meta, detail, controls):
            self._bind_drag_events(widget)
        for header_widget in (top_row, badge, direction, drag_lbl):
            self._bind_drag_events(header_widget, allow_double_click_toggle=True)

        root.geometry(f"{self._cfg.width}x66+{self._cfg.x}+{self._cfg.y}")
        root.update_idletasks()
        self._apply_win32_click_through(root)

        if self._cfg.plan_button_enabled:
            self._create_plan_button(root)

        root.withdraw()
        self._is_visible = False
        root.after(80, self._poll_commands)
        try:
            root.mainloop()
        except KeyboardInterrupt:
            pass
        finally:
            if self._plan_btn_win is not None:
                try:
                    self._plan_btn_win.destroy()
                except tk.TclError:
                    pass
                self._plan_btn_win = None
            try:
                root.destroy()
            except tk.TclError:
                pass

    def _create_plan_button(self, root: tk.Tk) -> None:
        """Create a tiny clickable non-activating pill to toggle the tactical briefing in-game."""
        btn_win = tk.Toplevel(root)
        btn_win.title("LoL Coach Plan Button")
        btn_win.overrideredirect(True)
        btn_win.attributes("-topmost", True)
        btn_win.attributes("-alpha", self._cfg.plan_button_alpha)
        btn_win.configure(bg="#A855F7")

        inner = tk.Frame(btn_win, bg="#1E1038", padx=8, pady=3, cursor="hand2")
        inner.pack(fill="both", expand=True, padx=1, pady=1)

        lbl = tk.Label(
            inner,
            text=self._plan_button_text(expanded=False),
            bg="#1E1038",
            fg="#E9D5FF",
            font=(self._cfg.font_family, 8, "bold"),
            cursor="hand2",
        )
        lbl.pack()

        def _on_click(_event: tk.Event[Any]) -> str:
            self._toggle_history_panel()
            return "break"

        def _on_enter(_event: tk.Event[Any]) -> None:
            is_open = self._is_history_currently_open()
            hover_bg = "#4C1D95" if is_open else "#2E1065"
            inner.configure(bg=hover_bg)
            lbl.configure(bg=hover_bg, fg="#FFFFFF")

        def _on_leave(_event: tk.Event[Any]) -> None:
            self._refresh_plan_button_style()

        for widget in (btn_win, inner, lbl):
            widget.bind("<Button-1>", _on_click)
            widget.bind("<Enter>", _on_enter)
            widget.bind("<Leave>", _on_leave)

        btn_win.update_idletasks()
        btn_win.geometry(f"+{self._cfg.plan_button_x}+{self._cfg.plan_button_y}")
        self._apply_win32_noactivate(btn_win)
        btn_win.withdraw()

        self._plan_btn_win = btn_win
        self._plan_btn_frame = inner
        self._plan_btn_lbl = lbl

    def _has_history_content(self) -> bool:
        return self._saved_plan is not None or bool(self._decision_history)

    def _plan_button_text(self, expanded: bool) -> str:
        if expanded:
            prefix = "收起战报"
        else:
            count = len(self._decision_history)
            prefix = f"战报({count})" if count > 0 else "战报"
        if self._plan_hotkey:
            return f"{prefix} {self._plan_hotkey}"
        return prefix

    def _is_pregame_view(self, view: str | None = None) -> bool:
        target = self._current_view if view is None else view
        return target in PREGAME_VIEWS

    def _bind_drag_events(
        self,
        widget: tk.Misc,
        *,
        allow_double_click_toggle: bool = False,
    ) -> None:
        widget.bind("<ButtonPress-1>", self._on_drag_start)
        widget.bind("<B1-Motion>", self._on_drag_motion)
        widget.bind("<ButtonRelease-1>", self._on_drag_end)
        if allow_double_click_toggle:
            widget.bind("<Double-Button-1>", self._on_header_double_click)

    def _on_drag_start(self, event: tk.Event[Any]) -> None:
        if not self._is_pregame_view():
            return
        self._drag_origin_pointer = (int(event.x_root), int(event.y_root))
        self._drag_origin_win = (self._pregame_x, self._pregame_y)
        self._drag_moved = False

    def _on_drag_motion(self, event: tk.Event[Any]) -> None:
        if (
            not self._is_pregame_view()
            or self._drag_origin_pointer is None
            or self._drag_origin_win is None
        ):
            return
        dx = int(event.x_root) - self._drag_origin_pointer[0]
        dy = int(event.y_root) - self._drag_origin_pointer[1]
        if abs(dx) >= 2 or abs(dy) >= 2:
            self._drag_moved = True
        self._set_pregame_position(
            self._drag_origin_win[0] + dx,
            self._drag_origin_win[1] + dy,
        )

    def _on_drag_end(self, _event: tk.Event[Any]) -> None:
        moved = self._drag_moved
        self._drag_origin_pointer = None
        self._drag_origin_win = None
        self._drag_moved = False
        if moved and self._on_pregame_position_change is not None:
            try:
                self._on_pregame_position_change(self._pregame_x, self._pregame_y)
            except Exception as exc:
                logger.debug("Failed to persist pregame overlay position: %s", exc)

    def _on_header_double_click(self, _event: tk.Event[Any]) -> str | None:
        if not self._is_pregame_view():
            return None
        self._toggle_pregame_collapsed()
        return "break"

    def _set_pregame_position(self, x: int, y: int) -> None:
        self._pregame_x = int(x)
        self._pregame_y = int(y)
        if self._root is not None and self._is_visible and self._is_pregame_view():
            self._root.geometry(f"+{self._pregame_x}+{self._pregame_y}")

    def _set_pregame_collapsed(self, collapsed: bool) -> None:
        self._pregame_collapsed = bool(collapsed)
        if self._root is not None and self._is_visible and self._is_pregame_view():
            self._apply_pregame_layout_state()
            self._update_window_geometry_and_style()
            self._refresh_plan_button_style()

    def _toggle_pregame_collapsed(self) -> None:
        self._set_pregame_collapsed(not self._pregame_collapsed)

    def _apply_pregame_layout_state(self) -> None:
        is_pregame = self._is_pregame_view()
        if not is_pregame:
            self._pregame_collapsed = False

        if self._controls_frame is not None:
            self._controls_frame.pack_forget()
        if self._direction_lbl is not None:
            self._direction_lbl.pack_forget()
        if self._bottom_row is not None:
            self._bottom_row.pack_forget()
        if self._detail_frame is not None:
            self._detail_frame.pack_forget()

        if is_pregame:
            if self._collapse_btn is not None:
                self._collapse_btn.configure(
                    text="展开 ▾" if self._pregame_collapsed else "收起 ▴"
                )
            if self._controls_frame is not None:
                self._controls_frame.pack(side="right", padx=(8, 0))
            if not self._pregame_collapsed:
                if self._direction_lbl is not None:
                    self._direction_lbl.configure(
                        wraplength=max(220, self._cfg.width - 280)
                    )
                    self._direction_lbl.pack(side="left", fill="x", expand=True)
                if self._bottom_row is not None:
                    self._bottom_row.pack(fill="x", anchor="w", pady=(3, 0))
                if self._detail_frame is not None and self._detail_frame.winfo_children():
                    self._detail_frame.pack(fill="x", anchor="w", pady=(5, 2))
        else:
            if self._direction_lbl is not None:
                self._direction_lbl.configure(
                    wraplength=max(260, self._cfg.width - 170)
                )
                self._direction_lbl.pack(side="left", fill="x", expand=True)
            if self._bottom_row is not None:
                self._bottom_row.pack(fill="x", anchor="w", pady=(3, 0))
            if self._detail_frame is not None and self._detail_frame.winfo_children():
                self._detail_frame.pack(fill="x", anchor="w", pady=(5, 2))

    def _update_window_geometry_and_style(self) -> None:
        root = self._root
        if root is None:
            return
        root.update_idletasks()
        if self._is_pregame_view():
            pos_x, pos_y = self._pregame_x, self._pregame_y
            if self._pregame_collapsed:
                win_w = min(self._cfg.width, max(200, root.winfo_reqwidth() + 8))
                win_h = max(32, root.winfo_reqheight())
            else:
                screen_h = root.winfo_screenheight()
                max_h = max(140, screen_h - max(0, pos_y) - 24)
                win_w = self._cfg.width
                win_h = min(max(62, root.winfo_reqheight()), max_h)
            root.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")
            root.deiconify()
            self._is_visible = True
            root.attributes("-topmost", True)
            self._apply_win32_noactivate(root)
        else:
            screen_h = root.winfo_screenheight()
            max_h = max(140, screen_h - self._cfg.y - 24)
            req_h = min(max(62, root.winfo_reqheight()), max_h)
            root.geometry(f"{self._cfg.width}x{req_h}+{self._cfg.x}+{self._cfg.y}")
            root.deiconify()
            self._is_visible = True
            root.attributes("-topmost", True)
            self._apply_win32_click_through(root)

    def _is_history_currently_open(self) -> bool:
        if not self._is_visible:
            return False
        if self._current_view == "history_panel":
            return True
        if self._current_view == "pregame_plan":
            return not self._pregame_collapsed
        return False

    def _refresh_plan_button_style(self) -> None:
        if self._plan_btn_win is None or self._plan_btn_frame is None or self._plan_btn_lbl is None:
            return
        if not self._has_history_content():
            self._plan_btn_win.withdraw()
            return

        expanded = self._is_history_currently_open()
        border_col = "#C084FC" if expanded else "#7E22CE"
        bg_col = "#3B1764" if expanded else "#1E1038"
        fg_col = "#F5F3FF" if expanded else "#DDD6FE"

        self._plan_btn_win.configure(bg=border_col)
        self._plan_btn_frame.configure(bg=bg_col)
        self._plan_btn_lbl.configure(
            text=self._plan_button_text(expanded=expanded),
            bg=bg_col,
            fg=fg_col,
        )
        self._plan_btn_win.update_idletasks()
        btn_w = max(1, self._plan_btn_win.winfo_reqwidth())
        screen_w = self._plan_btn_win.winfo_screenwidth()
        x_pos = min(self._cfg.plan_button_x, max(0, screen_w - btn_w - 8))
        self._plan_btn_win.geometry(f"+{x_pos}+{self._cfg.plan_button_y}")
        self._plan_btn_win.deiconify()
        self._plan_btn_win.attributes("-topmost", True)
        self._apply_win32_noactivate(self._plan_btn_win)

    def _apply_win32_noactivate(self, win: tk.Misc) -> None:
        if sys.platform != "win32":
            return
        try:
            user32 = ctypes.windll.user32
            hwnd = user32.GetParent(win.winfo_id()) or win.winfo_id()
            ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            new_style = (
                ex_style | WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
            ) & ~WS_EX_TRANSPARENT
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
            logger.warning("Failed to enable Win32 no-activate style on plan button: %s", exc)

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

    def _hide_main_window(self) -> None:
        self._cancel_hide_timer()
        self._cancel_deferred_vision()
        self._is_visible = False
        self._current_view = "none"
        self._pregame_collapsed = False
        self._drag_origin_pointer = None
        self._drag_origin_win = None
        if self._root is not None:
            self._root.withdraw()
        self._refresh_plan_button_style()

    def _record_decision(self, decision: CoachDecision, game_time: str) -> None:
        if not decision.direction:
            return
        entry = _HistoryEntry(
            game_time=game_time or "--:--",
            urgency=decision.urgency,
            next_objective=decision.next_objective,
            direction=decision.direction,
            reason=decision.reason,
            kind="macro",
            win_condition=decision.win_condition,
        )
        self._decision_history.insert(0, entry)
        max_items = max(1, int(self._cfg.history_max_items))
        if len(self._decision_history) > max_items:
            del self._decision_history[max_items:]

    def _record_vision(self, vision: VisionAnalysis, game_time: str) -> None:
        if not vision.next_minute_action and not vision.missing_prediction:
            return
        entry = _HistoryEntry(
            game_time=game_time or "--:--",
            urgency=vision.urgency,
            next_objective=vision.next_objective or "视野预判",
            direction=vision.next_minute_action or vision.missing_prediction,
            reason=vision.reason,
            kind="vision",
            missing_prediction=vision.missing_prediction,
        )
        self._decision_history.insert(0, entry)
        max_items = max(1, int(self._cfg.history_max_items))
        if len(self._decision_history) > max_items:
            del self._decision_history[max_items:]

    def _toggle_history_panel(self) -> None:
        if self._is_visible and self._is_pregame_view():
            self._toggle_pregame_collapsed()
            return
        if not self._has_history_content():
            self._render_status(
                "当前暂无本局战术或历史分析（进入选人/对局后自动收录）",
                duration_sec=3.5,
            )
            return
        if self._is_history_currently_open():
            self._hide_main_window()
            return
        self._render_history_panel(duration_sec=self._cfg.plan_toggle_display_seconds)

    def _poll_commands(self) -> None:
        root = self._root
        if root is None:
            return
        try:
            while True:
                cmd = self._cmd_q.get_nowait()
                if cmd.kind == "stop":
                    self._cancel_deferred_vision()
                    root.quit()
                    return
                if cmd.kind == "hide":
                    self._hide_main_window()
                elif cmd.kind == "clear_history":
                    self._cancel_deferred_vision()
                    self._last_high_macro_ts = 0.0
                    self._saved_plan = None
                    self._saved_plan_champion = ""
                    self._decision_history.clear()
                    if self._current_view in {"pregame_plan", "history_panel"}:
                        self._hide_main_window()
                    else:
                        self._refresh_plan_button_style()
                elif cmd.kind == "set_goals":
                    self._learning_goals = list(cmd.learning_goals or [])
                    if self._is_visible and self._current_view == "history_panel":
                        self._render_history_panel(duration_sec=self._cfg.plan_toggle_display_seconds)
                elif cmd.kind == "toggle_history":
                    self._cancel_deferred_vision()
                    self._toggle_history_panel()
                elif cmd.kind == "status":
                    self._cancel_deferred_vision()
                    self._render_status(cmd.status_text, cmd.duration_sec)
                elif cmd.kind == "decision" and cmd.decision is not None:
                    self._cancel_deferred_vision()
                    if cmd.decision.urgency == "high":
                        self._last_high_macro_ts = time.monotonic()
                    self._record_decision(cmd.decision, cmd.game_time)
                    self._render_decision(cmd.decision, cmd.game_time, cmd.duration_sec)
                elif cmd.kind == "vision" and cmd.vision is not None:
                    self._record_vision(cmd.vision, cmd.game_time)
                    self._schedule_or_render_vision(cmd.vision, cmd.game_time, cmd.duration_sec)
                elif cmd.kind == "champ_picks" and cmd.champ_picks is not None:
                    self._cancel_deferred_vision()
                    self._render_champ_picks(cmd.champ_picks, cmd.duration_sec)
                elif cmd.kind == "pregame_plan" and cmd.pregame_plan is not None:
                    self._cancel_deferred_vision()
                    self._saved_plan = cmd.pregame_plan
                    self._saved_plan_champion = cmd.champion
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
            tag_lbl = tk.Label(
                row,
                text=tag,
                bg="#132036",
                fg=tag_fg,
                font=(self._cfg.font_family, 8, "bold"),
                padx=5,
                pady=1,
                width=10,
                anchor="center",
            )
            tag_lbl.pack(side="left", padx=(0, 8), anchor="n")
            body_lbl = tk.Label(
                row,
                text=body,
                bg="#0B1220",
                fg="#E2E8F0",
                font=(self._cfg.font_family, 9),
                anchor="w",
                justify="left",
                wraplength=wrap,
            )
            body_lbl.pack(side="left", fill="x", expand=True)
            for drag_w in (row, tag_lbl, body_lbl):
                self._bind_drag_events(drag_w)
        self._detail_frame.pack(fill="x", anchor="w", pady=(5, 2))

    def _render_decision(self, decision: CoachDecision, game_time: str, duration_sec: float) -> None:
        if decision.win_condition:
            self._set_detail_rows([("制胜条件", "#2DD4BF", decision.win_condition)])
        else:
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

        self._current_view = "decision"
        self._show_and_schedule_hide(duration_sec)

    def _render_vision(self, vision: VisionAnalysis, game_time: str, duration_sec: float) -> None:
        accent_hex, badge_bg, badge_fg = VISION_URGENCY_COLORS.get(
            vision.urgency, VISION_URGENCY_COLORS["medium"]
        )
        if self._accent_bar:
            self._accent_bar.configure(bg=accent_hex)
        if self._badge_lbl:
            obj = vision.next_objective.strip()
            if obj and obj != "视野预判":
                tag = f"视野预判 · {obj}"
            else:
                tag = "视野预判"
            self._badge_lbl.configure(text=tag, bg=badge_bg, fg=badge_fg)
        if self._direction_lbl:
            headline = (
                f"1分钟后：{vision.next_minute_action}"
                if vision.next_minute_action
                else vision.missing_prediction
            )
            self._direction_lbl.configure(text=headline, fg="#F8FAFC")
        if self._reason_lbl:
            self._reason_lbl.configure(text=vision.reason or "异步画面与小地图推演")
        if self._meta_lbl:
            meta_parts = [
                p
                for p in [game_time, f"{vision.duration_sec:.1f}s" if vision.duration_sec > 0 else ""]
                if p
            ]
            self._meta_lbl.configure(text=" · ".join(meta_parts))

        if vision.missing_prediction and vision.next_minute_action:
            pred_color = "#FB7185" if vision.urgency == "high" else "#FBBF24"
            self._set_detail_rows([("敌方去向", pred_color, vision.missing_prediction)])
        else:
            self._clear_details()

        self._current_view = "vision"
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
            hotkey_hint = f"或按 {self._plan_hotkey}" if self._plan_hotkey else ""
            self._reason_lbl.configure(
                text=f"可拖动移动 · 点[收起]{hotkey_hint}避免挡住客户端 · 按 F8 刷新推荐"
            )
        if self._meta_lbl:
            self._meta_lbl.configure(text=f"{advice.duration_sec:.1f}s" if advice.duration_sec > 0 else "")

        rows: list[tuple[str, str, str]] = []
        wr_text = _format_winrate_row(advice.win_probability, advice.winrate_assessment)
        if wr_text:
            rows.append(("胜算评估", _winrate_color(advice.win_probability), wr_text))
        if advice.dodge_advice:
            rows.append(("秒退建议", _dodge_color(advice.dodge_advice, advice.win_probability), advice.dodge_advice))
        if advice.swap_suggestion:
            swap_color = (
                "#34D399"
                if any(k in advice.swap_suggestion for k in ("建议", "可以", "可与", "换位给"))
                and "无需" not in advice.swap_suggestion
                else "#38BDF8"
            )
            rows.append(("换位建议", swap_color, advice.swap_suggestion))
        if advice.teammate_notes:
            rows.append(("队友画像", "#C084FC", advice.teammate_notes))
        rows.extend(
            (f"常用 {idx + 1}", "#FBBF24", f"{rec.champion} — {rec.reason}")
            for idx, rec in enumerate(advice.recommendations)
        )
        rows.extend(
            (f"阵容 {idx + 1}", "#38BDF8", f"{rec.champion} — {rec.reason}")
            for idx, rec in enumerate(advice.unfamiliar_recommendations)
        )
        self._set_detail_rows(rows)
        self._current_view = "champ_picks"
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
            hint_parts: list[str] = []
            if self._plan_hotkey:
                hint_parts.append(f"按 {self._plan_hotkey}")
            if self._cfg.plan_button_enabled:
                hint_parts.append("点右上角 [战报]")
            toggle_hint = "或".join(hint_parts)
            if toggle_hint:
                sub_text = f"可拖动移动或点[收起] · 局中随时{toggle_hint}呼出战报 · 已同步至教练记忆"
            else:
                sub_text = "可拖动移动或点[收起] · 进入对局后自动切换为极简鼠标穿透条"
            self._reason_lbl.configure(text=sub_text)
        if self._meta_lbl:
            self._meta_lbl.configure(text=f"{plan.duration_sec:.1f}s" if plan.duration_sec > 0 else "")

        plan_rows: list[tuple[str, str, str]] = []
        if self._learning_goals:
            plan_rows.append(("学习目标", "#2DD4BF", " · ".join(self._learning_goals)))
        wr_text = _format_winrate_row(plan.win_probability, plan.winrate_assessment)
        if wr_text:
            plan_rows.append(("胜算评估", _winrate_color(plan.win_probability), wr_text))
        if plan.dodge_advice:
            plan_rows.append(("秒退建议", _dodge_color(plan.dodge_advice, plan.win_probability), plan.dodge_advice))
        plan_rows.extend(
            [
                ("制胜条件", "#2DD4BF", plan.win_condition),
                ("技能核心", "#C084FC", plan.skill_tips),
                ("前期 0-14m", "#38BDF8", plan.early_game),
                ("中期 14-25m", "#34D399", plan.mid_game),
                ("后期 25m+", "#FBBF24", plan.late_game),
                ("团战打法", "#FB7185", plan.teamfight_plan),
            ]
        )
        self._set_detail_rows(plan_rows)
        self._current_view = "pregame_plan"
        self._show_and_schedule_hide(duration_sec)

    def _render_history_panel(self, duration_sec: float) -> None:
        """Render combined pinned pre-game tactical briefing + newest-first in-game analysis list."""
        plan = self._saved_plan
        champion = self._saved_plan_champion
        history = self._decision_history

        if self._accent_bar:
            self._accent_bar.configure(bg="#A855F7")
        if self._badge_lbl:
            badge_txt = f"本局战报 · {champion}" if champion else "本局战报"
            self._badge_lbl.configure(text=badge_txt, bg="#2E1065", fg="#E9D5FF")
        if self._direction_lbl:
            if plan and plan.role_identity:
                self._direction_lbl.configure(
                    text=f"身份定位：{plan.role_identity}",
                    fg="#F8FAFC",
                )
            else:
                self._direction_lbl.configure(
                    text=f"局中历史分析（共 {len(history)} 条，最新在前）",
                    fg="#F8FAFC",
                )
        if self._reason_lbl:
            hint_parts: list[str] = []
            if self._plan_hotkey:
                hint_parts.append(f"再按 {self._plan_hotkey}")
            if self._cfg.plan_button_enabled:
                hint_parts.append("点右上角 [收起战报]")
            close_hint = "或".join(hint_parts) or "稍后"
            auto_hint = f"{int(duration_sec)}s 后自动收起" if duration_sec > 0 else "手动收起"
            self._reason_lbl.configure(text=f"{close_hint}立即收起 · {auto_hint} · 鼠标穿透不挡操作")
        if self._meta_lbl:
            self._meta_lbl.configure(text=f"历史 {len(history)} 条")

        if self._detail_frame is not None:
            self._clear_details()
            wrap = max(280, self._cfg.width - 135)

            # Section 0: Active Learning Goals (Curtis process anchor)
            if self._learning_goals:
                row = tk.Frame(self._detail_frame, bg="#0B1220")
                row.pack(fill="x", anchor="w", pady=(2, 2))
                tk.Label(
                    row,
                    text="学习目标",
                    bg="#0D2B30",
                    fg="#2DD4BF",
                    font=(self._cfg.font_family, 8, "bold"),
                    padx=5,
                    pady=1,
                    width=10,
                    anchor="center",
                ).pack(side="left", padx=(0, 8), anchor="n")
                tk.Label(
                    row,
                    text=" · ".join(self._learning_goals),
                    bg="#0B1220",
                    fg="#CCFBF1",
                    font=(self._cfg.font_family, 9, "bold"),
                    anchor="w",
                    justify="left",
                    wraplength=wrap,
                ).pack(side="left", fill="x", expand=True)

            # Section 1: Pinned Pre-game Tactical Plan (if available)
            if plan is not None:
                wr_text = _format_winrate_row(plan.win_probability, plan.winrate_assessment)
                for tag, tag_fg, body in (
                    ("胜算评估", _winrate_color(plan.win_probability), wr_text),
                    ("制胜条件", "#2DD4BF", plan.win_condition),
                    ("技能核心", "#C084FC", plan.skill_tips),
                    ("前期 0-14m", "#38BDF8", plan.early_game),
                    ("中期 14-25m", "#34D399", plan.mid_game),
                    ("后期 25m+", "#FBBF24", plan.late_game),
                    ("团战打法", "#FB7185", plan.teamfight_plan),
                ):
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

            # Divider + Section 2: Historical In-game Macro Analyses (newest first)
            divider = tk.Frame(self._detail_frame, bg="#1E2D45", height=1)
            divider.pack(fill="x", pady=(6, 4))

            sec_hdr = tk.Label(
                self._detail_frame,
                text=f"局中历史分析（最新在前 · 最近 {len(history)} 条）",
                bg="#0B1220",
                fg="#94A3B8",
                font=(self._cfg.font_family, 8, "bold"),
                anchor="w",
            )
            sec_hdr.pack(fill="x", anchor="w", pady=(0, 3))

            if not history:
                tk.Label(
                    self._detail_frame,
                    text="暂无局中分析记录，对局中触发决策或按 F8 后会自动收录于此",
                    bg="#0B1220",
                    fg="#64748B",
                    font=(self._cfg.font_family, 8),
                    anchor="w",
                ).pack(fill="x", anchor="w", pady=(1, 2))
            else:
                hist_wrap = max(260, self._cfg.width - 145)
                for idx, item in enumerate(history):
                    palette = VISION_URGENCY_COLORS if item.kind == "vision" else URGENCY_COLORS
                    accent_hex, badge_bg, badge_fg = palette.get(
                        item.urgency, palette["medium"]
                    )
                    item_bg = "#101B2E" if idx == 0 else "#0D1626"
                    card = tk.Frame(self._detail_frame, bg=item_bg, padx=6, pady=4)
                    card.pack(fill="x", anchor="w", pady=(0, 3))

                    tk.Frame(card, bg=accent_hex, width=3).pack(side="left", fill="y", padx=(0, 7))

                    left_col = tk.Frame(card, bg=item_bg)
                    left_col.pack(side="left", anchor="n", padx=(0, 8))
                    time_badge = f"视野 {item.game_time}" if item.kind == "vision" else item.game_time
                    tk.Label(
                        left_col,
                        text=time_badge,
                        bg=badge_bg,
                        fg=badge_fg,
                        font=(self._cfg.font_family, 8, "bold"),
                        padx=5,
                        pady=1,
                        width=8 if item.kind == "vision" else 6,
                        anchor="center",
                    ).pack(anchor="w")
                    if item.next_objective:
                        tk.Label(
                            left_col,
                            text=item.next_objective,
                            bg=item_bg,
                            fg="#94A3B8",
                            font=(self._cfg.font_family, 7),
                            anchor="w",
                        ).pack(anchor="w", pady=(2, 0))

                    body_col = tk.Frame(card, bg=item_bg)
                    body_col.pack(side="left", fill="x", expand=True)
                    dir_text = (
                        f"1分钟后：{item.direction}" if item.kind == "vision" else item.direction
                    )
                    tk.Label(
                        body_col,
                        text=dir_text,
                        bg=item_bg,
                        fg="#F8FAFC" if idx == 0 else "#E2E8F0",
                        font=(self._cfg.font_family, 9, "bold"),
                        anchor="w",
                        justify="left",
                        wraplength=hist_wrap,
                    ).pack(fill="x", anchor="w")
                    if item.missing_prediction:
                        tk.Label(
                            body_col,
                            text=f"敌方去向：{item.missing_prediction}",
                            bg=item_bg,
                            fg="#FBBF24" if item.urgency != "high" else "#FB7185",
                            font=(self._cfg.font_family, 8, "bold"),
                            anchor="w",
                            justify="left",
                            wraplength=hist_wrap,
                        ).pack(fill="x", anchor="w", pady=(1, 0))
                    if item.win_condition:
                        tk.Label(
                            body_col,
                            text=f"制胜：{item.win_condition}",
                            bg=item_bg,
                            fg="#2DD4BF",
                            font=(self._cfg.font_family, 8, "bold"),
                            anchor="w",
                            justify="left",
                            wraplength=hist_wrap,
                        ).pack(fill="x", anchor="w", pady=(1, 0))
                    if item.reason:
                        tk.Label(
                            body_col,
                            text=item.reason,
                            bg=item_bg,
                            fg="#94A3B8",
                            font=(self._cfg.font_family, 8),
                            anchor="w",
                            justify="left",
                            wraplength=hist_wrap,
                        ).pack(fill="x", anchor="w", pady=(1, 0))

            self._detail_frame.pack(fill="x", anchor="w", pady=(5, 2))

        self._current_view = "history_panel"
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

        self._current_view = "status"
        self._show_and_schedule_hide(duration_sec)

    def _show_and_schedule_hide(self, duration_sec: float) -> None:
        root = self._root
        if root is None:
            return
        self._apply_pregame_layout_state()
        self._update_window_geometry_and_style()
        self._refresh_plan_button_style()

        self._cancel_hide_timer()
        if duration_sec > 0:
            self._hide_after_id = root.after(int(duration_sec * 1000), self._hide_main_window)

    def _schedule_or_render_vision(
        self,
        vision: VisionAnalysis,
        game_time: str,
        duration_sec: float,
    ) -> None:
        """Avoid clobbering a freshly shown high-urgency macro decision with non-high vision."""
        self._cancel_deferred_vision()
        protect_window = 7.0
        elapsed = time.monotonic() - self._last_high_macro_ts
        if (
            self._root is not None
            and self._is_visible
            and self._current_view == "decision"
            and vision.urgency != "high"
            and elapsed < protect_window
        ):
            self._refresh_plan_button_style()
            delay_ms = max(200, int((protect_window - elapsed) * 1000) + 100)

            def _run_deferred() -> None:
                self._deferred_vision_after_id = None
                self._render_vision(vision, game_time, duration_sec)

            self._deferred_vision_after_id = self._root.after(delay_ms, _run_deferred)
            return
        self._render_vision(vision, game_time, duration_sec)

    def _cancel_deferred_vision(self) -> None:
        if self._root is not None and self._deferred_vision_after_id is not None:
            try:
                self._root.after_cancel(self._deferred_vision_after_id)
            except tk.TclError:
                pass
            self._deferred_vision_after_id = None

    def _cancel_hide_timer(self) -> None:
        if self._root is not None and self._hide_after_id is not None:
            try:
                self._root.after_cancel(self._hide_after_id)
            except tk.TclError:
                pass
            self._hide_after_id = None
