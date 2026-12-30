from __future__ import annotations

from collections import deque
import ctypes
import io
import logging
from pathlib import Path
import threading
import time

import mss
from PIL import Image, ImageDraw

from lol_coach.config import CaptureConfig, DisplayConfig, MindsetConfig

logger = logging.getLogger(__name__)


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


class ScreenCapturer:
    """Captures the full LoL game screen passively via DXGI/GDI (mss)."""

    def __init__(
        self,
        display_cfg: DisplayConfig,
        capture_cfg: CaptureConfig,
        frames_dir: Path,
        mindset_cfg: MindsetConfig | None = None,
    ) -> None:
        self._display_cfg = display_cfg
        self._cfg = capture_cfg
        self._frames_dir = frames_dir
        self._frames_dir.mkdir(parents=True, exist_ok=True)
        self._mindset = mindset_cfg or MindsetConfig()
        buf_size = max(1, int(self._mindset.pre_death_buffer_size))
        self._ring_buffer: deque[tuple[float, bytes]] = deque(maxlen=buf_size)
        self._last_buffer_mono: float = 0.0
        self._pin_lock = threading.Lock()
        self._pinned_frames: set[Path] = set()

    def pin_frame(self, path: Path | None) -> None:
        """Prevent an in-flight frame from being pruned while an async worker reads it."""
        if path is None:
            return
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        with self._pin_lock:
            self._pinned_frames.add(resolved)

    def unpin_frame(self, path: Path | None) -> None:
        """Release a previously pinned frame so normal pruning can reclaim it."""
        if path is None:
            return
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        with self._pin_lock:
            self._pinned_frames.discard(resolved)

    def save_minimap_crop(self, screen_path: Path) -> Path | None:
        """Crop the bottom-right minimap region at high JPEG quality for sharper vision tracking."""
        if not screen_path.is_file():
            return None
        try:
            with Image.open(screen_path) as img:
                w, h = img.size
                if w < 320 or h < 240:
                    return None
                # Standard LoL minimap occupies ~25-27% of screen height in the bottom-right corner
                side = max(128, min(w, h, int(round(h * 0.27))))
                crop_box = (w - side, h - side, w, h)
                minimap = img.crop(crop_box)
                out_path = self._frames_dir / f"minimap_{screen_path.stem}.jpg"
                minimap.save(
                    out_path,
                    format="JPEG",
                    quality=max(int(self._cfg.jpeg_quality), 92),
                    optimize=True,
                )
            self._prune_old_frames()
            return out_path
        except Exception as exc:
            logger.debug("Minimap crop skipped for %s: %s", screen_path, exc)
            return None

    def _capture_fullscreen(self) -> Image.Image:
        with mss.mss() as sct:
            monitors = sct.monitors
            mon_idx = self._display_cfg.monitor_index
            if mon_idx >= len(monitors):
                mon_idx = 1 if len(monitors) > 1 else 0
            mon = monitors[mon_idx]
            shot = sct.grab(mon)
            return Image.frombytes("RGB", shot.size, shot.rgb)

    def capture_for_analysis(self, game_time_sec: float, force: bool = False) -> Path | None:
        """Capture full game screen (main view + HUD + minimap) and return saved JPEG path."""
        if not force and self._cfg.only_when_lol_foreground and not is_lol_foreground():
            return None

        try:
            img = self._capture_fullscreen()
            ts_label = f"t{int(max(0, game_time_sec)):04d}_{int(time.time() * 1000) % 100000}"
            out_path = self._frames_dir / f"screen_{ts_label}.jpg"
            img.save(out_path, format="JPEG", quality=self._cfg.jpeg_quality, optimize=True)
            self._prune_old_frames()
            return out_path
        except Exception as exc:
            logger.warning("Screen capture failed; continuing without frame: %s", exc)
            return None

    def maybe_buffer_frame(self, game_time_sec: float, *, force: bool = False) -> bool:
        """Silently cache a recent full-screen JPEG in RAM so death reviews have pre-death context."""
        if not self._mindset.pre_death_buffer_enabled:
            return False
        now = time.monotonic()
        interval = max(1.0, float(self._mindset.pre_death_buffer_interval_sec))
        if not force and self._last_buffer_mono > 0.0 and (now - self._last_buffer_mono) < interval:
            return False
        if not force and self._cfg.only_when_lol_foreground and not is_lol_foreground():
            return False

        try:
            img = self._capture_fullscreen()
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=self._cfg.jpeg_quality, optimize=True)
            self._ring_buffer.append((float(game_time_sec), buf.getvalue()))
            self._last_buffer_mono = now
            return True
        except Exception as exc:
            logger.debug("Pre-death ring buffer capture skipped: %s", exc)
            return False

    def save_pre_death_frame(
        self,
        death_game_time_sec: float,
        *,
        min_lookback_sec: float = 3.0,
        max_lookback_sec: float = 20.0,
    ) -> tuple[Path | None, float | None]:
        """Persist the best buffered frame from 3-20s before death for post-game death review."""
        if not self._ring_buffer:
            return None, None

        candidates = list(self._ring_buffer)
        chosen: tuple[float, bytes] | None = None
        # Prefer the most recent frame that is at least min_lookback_sec before death
        for ts, raw_bytes in reversed(candidates):
            delta = death_game_time_sec - ts
            if min_lookback_sec <= delta <= max_lookback_sec:
                chosen = (ts, raw_bytes)
                break

        if chosen is None:
            # Fallback to the oldest buffered frame if within max_lookback_sec
            for ts, raw_bytes in candidates:
                delta = death_game_time_sec - ts
                if 0.5 <= delta <= max_lookback_sec:
                    chosen = (ts, raw_bytes)
                    break

        if chosen is None:
            return None, None

        captured_ts, jpeg_bytes = chosen
        try:
            ts_label = f"t{int(max(0, captured_ts)):04d}_{int(time.time() * 1000) % 100000}"
            out_path = self._frames_dir / f"predeath_{ts_label}.jpg"
            out_path.write_bytes(jpeg_bytes)
            self._prune_old_frames()
            return out_path, captured_ts
        except OSError as exc:
            logger.warning("Failed to persist pre-death buffered frame: %s", exc)
            return None, None

    def reset(self) -> None:
        self._ring_buffer.clear()
        self._last_buffer_mono = 0.0

    def _prune_old_frames(self) -> None:
        with self._pin_lock:
            pinned = set(self._pinned_frames)
        candidates = (
            list(self._frames_dir.glob("screen_*.jpg"))
            + list(self._frames_dir.glob("predeath_*.jpg"))
            + list(self._frames_dir.glob("minimap_*.jpg"))
            + list(self._frames_dir.glob("minimap_*.png"))
        )
        sortable: list[tuple[float, Path]] = []
        for p in candidates:
            try:
                sortable.append((p.stat().st_mtime, p))
            except OSError:
                continue
        sortable.sort(key=lambda item: item[0], reverse=True)
        for _, stale in sortable[self._cfg.max_saved_frames :]:
            try:
                resolved = stale.resolve()
            except OSError:
                resolved = stale
            if resolved in pinned:
                continue
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                pass


def capture_screen_preview(
    display_cfg: DisplayConfig,
    capture_cfg: CaptureConfig,
    output_dir: Path,
) -> tuple[Path, tuple[int, int]]:
    """Save a full-screen preview image to verify monitor index and resolution."""
    output_dir.mkdir(parents=True, exist_ok=True)
    with mss.mss() as sct:
        monitors = sct.monitors
        mon_idx = display_cfg.monitor_index
        if mon_idx >= len(monitors):
            mon_idx = 1 if len(monitors) > 1 else 0
        mon = monitors[mon_idx]
        full_shot = sct.grab(mon)
        full_img = Image.frombytes("RGB", full_shot.size, full_shot.rgb)

    preview_path = output_dir / "screen_preview.jpg"
    full_img.save(preview_path, format="JPEG", quality=capture_cfg.jpeg_quality, optimize=True)
    return preview_path, full_img.size


def generate_mock_screen(output_path: Path, width: int = 1680, height: int = 1050) -> Path:
    """Create a synthetic 1680x1050 LoL-like full screen (mid lane + HUD + minimap) for offline testing."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (width, height), (20, 32, 28))
    d = ImageDraw.Draw(img)

    # Mid lane diagonal & wave collision
    d.line([(200, height - 120), (width - 200, 120)], fill=(54, 66, 56), width=160)
    # Ally Ahri + minions pushing mid wave past river
    d.ellipse([860, 480, 910, 530], fill=(56, 189, 248), outline=(255, 255, 255), width=3)
    d.rectangle([850, 464, 920, 474], fill=(34, 197, 94))  # HP bar ~85%
    for mx, my in [(940, 440), (965, 425), (985, 455)]:
        d.ellipse([mx - 10, my - 10, mx + 10, my + 10], fill=(59, 130, 246))
    for ex, ey in [(1035, 395), (1060, 380)]:
        d.ellipse([ex - 10, ey - 10, ex + 10, ey + 10], fill=(239, 68, 68))

    # Top-center scoreboard bar
    d.rectangle([width // 2 - 220, 0, width // 2 + 220, 44], fill=(12, 18, 30), outline=(51, 65, 85))
    d.text((width // 2 - 110, 14), "BLUE 11  |  12:20  |  RED 7", fill=(241, 245, 249))

    # Bottom-center HUD bar (HP/Mana/Items)
    d.rectangle([width // 2 - 260, height - 125, width // 2 + 260, height], fill=(12, 18, 30), outline=(51, 65, 85))
    d.rectangle([width // 2 - 180, height - 48, width // 2 + 120, height - 30], fill=(34, 197, 94))
    d.rectangle([width // 2 - 180, height - 26, width // 2 + 95, height - 12], fill=(59, 130, 246))
    d.text((width // 2 - 175, height - 108), "Ahri Lv10 | R Ready | Gold: 1150", fill=(226, 232, 240))

    # Bottom-right minimap (265x265)
    mx0, my0, mw, mh = width - 275, height - 275, 265, 265
    d.rectangle([mx0, my0, mx0 + mw, my0 + mh], fill=(18, 34, 38), outline=(148, 163, 184), width=2)
    # River & lanes inside minimap
    d.line([(mx0 + 20, my0 + 20), (mx0 + 245, my0 + 245)], fill=(24, 68, 92), width=16)
    d.line([(mx0 + 25, my0 + 240), (mx0 + 25, my0 + 25), (mx0 + 240, my0 + 25)], fill=(45, 62, 55), width=8)
    d.line([(mx0 + 25, my0 + 240), (mx0 + 240, my0 + 25)], fill=(45, 62, 55), width=8)
    d.line([(mx0 + 25, my0 + 240), (mx0 + 240, my0 + 240), (mx0 + 240, my0 + 25)], fill=(45, 62, 55), width=8)
    # Dragon pit (bottom-right river) & Baron pit (top-left river)
    d.ellipse([mx0 + 170, my0 + 175, mx0 + 192, my0 + 197], fill=(245, 158, 11))
    d.ellipse([mx0 + 72, my0 + 68, mx0 + 94, my0 + 90], fill=(168, 85, 247))
    # Ally dots (cyan)
    for x, y in [(40, 80), (145, 170), (142, 148), (195, 220), (180, 205)]:
        d.ellipse([mx0 + x - 6, my0 + y - 6, mx0 + x + 6, my0 + y + 6], fill=(56, 189, 248), outline=(255, 255, 255))
    # Enemy dots (red) - enemy top + jungler showing top!
    for x, y in [(52, 50), (46, 38), (135, 115), (215, 200)]:
        d.ellipse([mx0 + x - 6, my0 + y - 6, mx0 + x + 6, my0 + y + 6], fill=(239, 68, 68), outline=(255, 255, 255))

    img.save(output_path, format="JPEG", quality=88, optimize=True)
    return output_path
