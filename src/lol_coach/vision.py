from __future__ import annotations

from collections import deque
import ctypes
from pathlib import Path
import time

import mss
from PIL import Image, ImageDraw

from lol_coach.config import DisplayConfig, MinimapConfig


def get_foreground_window_title() -> str:
    """Return active Windows foreground window title without external dependencies."""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ""
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value
    except Exception:
        return ""


def is_lol_foreground() -> bool:
    title = get_foreground_window_title()
    return "league of legends" in title.lower()


class MinimapCapturer:
    """Captures the bottom-right LoL minimap passively via DXGI/GDI (mss)."""

    def __init__(
        self,
        display_cfg: DisplayConfig,
        minimap_cfg: MinimapConfig,
        frames_dir: Path,
    ) -> None:
        self._display_cfg = display_cfg
        self._cfg = minimap_cfg
        self._frames_dir = frames_dir
        self._frames_dir.mkdir(parents=True, exist_ok=True)
        self._history: deque[tuple[float, Image.Image]] = deque(maxlen=15)

    def _capture_raw_crop(self) -> Image.Image:
        with mss.mss() as sct:
            monitors = sct.monitors
            mon_idx = self._display_cfg.monitor_index
            if mon_idx >= len(monitors):
                mon_idx = 1 if len(monitors) > 1 else 0
            mon = monitors[mon_idx]
            region = {
                "left": mon["left"] + self._cfg.left,
                "top": mon["top"] + self._cfg.top,
                "width": self._cfg.width,
                "height": self._cfg.height,
            }
            shot = sct.grab(region)
            return Image.frombytes("RGB", shot.size, shot.rgb)

    def sample_background_frame(self) -> None:
        """Record a lightweight rolling minimap frame so we can build a prev-vs-now pair."""
        if self._cfg.only_when_lol_foreground and not is_lol_foreground():
            return
        now = time.monotonic()
        if self._history and (now - self._history[-1][0]) < 2.0:
            return
        try:
            img = self._capture_raw_crop()
            self._history.append((now, img))
        except Exception:
            pass

    def capture_for_analysis(self, game_time_sec: float, force: bool = False) -> Path | None:
        """Capture current minimap (optionally stitched with ~8s earlier frame) and return file path."""
        if not force and self._cfg.only_when_lol_foreground and not is_lol_foreground():
            return None

        now = time.monotonic()
        curr_img = self._capture_raw_crop()
        prev_img: Image.Image | None = None
        prev_delta_s = 0.0

        if self._cfg.combine_prev_frame and self._history:
            target = self._cfg.prev_frame_interval_sec
            best_item = min(
                self._history,
                key=lambda item: abs((now - item[0]) - target),
            )
            delta = now - best_item[0]
            if 3.0 <= delta <= 25.0:
                prev_img = best_item[1]
                prev_delta_s = delta

        self._history.append((now, curr_img))

        out_img = _stitch_pair(prev_img, curr_img, prev_delta_s) if prev_img is not None else curr_img
        ts_label = f"t{int(max(0, game_time_sec)):04d}_{int(time.time() * 1000) % 100000}"
        out_path = self._frames_dir / f"minimap_{ts_label}.png"
        out_img.save(out_path, format="PNG", optimize=True)
        self._prune_old_frames()
        return out_path

    def reset(self) -> None:
        self._history.clear()

    def _prune_old_frames(self) -> None:
        files = sorted(
            self._frames_dir.glob("minimap_*.png"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for stale in files[self._cfg.max_saved_frames :]:
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                pass


def _stitch_pair(prev_img: Image.Image, curr_img: Image.Image, delta_sec: float) -> Image.Image:
    """Stitch previous (left) and current (right) minimap with a slim header strip."""
    w, h = curr_img.size
    header_h = 20
    gap = 4
    canvas = Image.new("RGB", (w * 2 + gap, h + header_h), color=(15, 23, 42))
    canvas.paste(prev_img.resize((w, h)), (0, header_h))
    canvas.paste(curr_img, (w + gap, header_h))

    draw = ImageDraw.Draw(canvas)
    draw.rectangle([w, 0, w + gap - 1, h + header_h], fill=(56, 189, 248))
    draw.text((8, 4), f"PREV (-{int(round(delta_sec))}s)", fill=(203, 213, 225))
    draw.text((w + gap + 8, 4), "NOW", fill=(56, 189, 248))
    return canvas


def capture_calibration_preview(
    display_cfg: DisplayConfig,
    minimap_cfg: MinimapConfig,
    output_dir: Path,
) -> tuple[Path, Path]:
    """Save full screen with red minimap box + cropped minimap for quick alignment check."""
    output_dir.mkdir(parents=True, exist_ok=True)
    with mss.mss() as sct:
        monitors = sct.monitors
        mon_idx = display_cfg.monitor_index
        if mon_idx >= len(monitors):
            mon_idx = 1 if len(monitors) > 1 else 0
        mon = monitors[mon_idx]
        full_shot = sct.grab(mon)
        full_img = Image.frombytes("RGB", full_shot.size, full_shot.rgb)

    box = (
        minimap_cfg.left,
        minimap_cfg.top,
        minimap_cfg.left + minimap_cfg.width,
        minimap_cfg.top + minimap_cfg.height,
    )
    crop_img = full_img.crop(box)

    annotated = full_img.copy()
    draw = ImageDraw.Draw(annotated)
    for offset in range(3):
        draw.rectangle(
            [box[0] - offset, box[1] - offset, box[2] + offset, box[3] + offset],
            outline=(255, 64, 64),
        )
    draw.text(
        (max(4, box[0] - 20), max(4, box[1] - 18)),
        f"MINIMAP ({minimap_cfg.left},{minimap_cfg.top} {minimap_cfg.width}x{minimap_cfg.height})",
        fill=(255, 80, 80),
    )

    preview_path = output_dir / "calibration_preview.png"
    crop_path = output_dir / "calibration_crop.png"
    annotated.save(preview_path, format="PNG")
    crop_img.save(crop_path, format="PNG")
    return preview_path, crop_path


def generate_mock_minimap(output_path: Path) -> Path:
    """Create a synthetic LoL-like minimap pair image for offline mock testing."""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    def _draw_map(enemy_jg_pos: tuple[int, int], ally_mid_pos: tuple[int, int]) -> Image.Image:
        img = Image.new("RGB", (265, 265), (18, 34, 38))
        d = ImageDraw.Draw(img)
        # River diagonal
        d.line([(20, 20), (245, 245)], fill=(24, 68, 92), width=18)
        # Lanes
        d.line([(25, 240), (25, 25), (240, 25)], fill=(45, 62, 55), width=10)
        d.line([(25, 240), (240, 25)], fill=(45, 62, 55), width=10)
        d.line([(25, 240), (240, 240), (240, 25)], fill=(45, 62, 55), width=10)
        # Dragon pit (bottom-right river) & Baron pit (top-left river)
        d.ellipse([170, 175, 192, 197], fill=(245, 158, 11))
        d.ellipse([72, 68, 94, 90], fill=(168, 85, 247))
        # Ally dots (cyan/blue)
        for x, y in [(40, 80), (145, 170), ally_mid_pos, (195, 220), (180, 205)]:
            d.ellipse([x - 6, y - 6, x + 6, y + 6], fill=(56, 189, 248), outline=(255, 255, 255))
        # Enemy dots (red) - enemy jungler showing top!
        for x, y in [(52, 50), enemy_jg_pos, (135, 115), (215, 200)]:
            d.ellipse([x - 6, y - 6, x + 6, y + 6], fill=(239, 68, 68), outline=(255, 255, 255))
        return img

    prev = _draw_map(enemy_jg_pos=(70, 62), ally_mid_pos=(125, 138))
    curr = _draw_map(enemy_jg_pos=(46, 38), ally_mid_pos=(142, 148))
    stitched = _stitch_pair(prev, curr, delta_sec=8.0)
    stitched.save(output_path, format="PNG")
    return output_path
