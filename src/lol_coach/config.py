from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
import shutil
import subprocess
import tomllib
from typing import Any


@dataclass(slots=True)
class DisplayConfig:
    width: int = 1680
    height: int = 1050
    monitor_index: int = 1


@dataclass(slots=True)
class CaptureConfig:
    mode: str = "fullscreen"  # "fullscreen"
    jpeg_quality: int = 88
    only_when_lol_foreground: bool = True
    max_saved_frames: int = 12


@dataclass(slots=True)
class OverlayConfig:
    x: int = 500
    y: int = 58
    pregame_x: int | None = None
    pregame_y: int | None = None
    width: int = 680
    alpha: float = 0.88
    display_seconds: float = 25.0
    pregame_display_seconds: float = 0.0
    plan_toggle_display_seconds: float = 20.0
    history_max_items: int = 8
    plan_button_enabled: bool = True
    plan_button_x: int = 1588
    plan_button_y: int = 36
    plan_button_alpha: float = 0.82
    font_family: str = "Microsoft YaHei UI"
    show_manual_thinking: bool = True


@dataclass(slots=True)
class AgyConfig:
    executable: str = "agy"
    http_proxy: str = "http://127.0.0.1:7890"
    https_proxy: str = "http://127.0.0.1:7890"
    model: str = "gemini-4-hydrogen-low"
    opening_model: str = ""
    vision_enabled: bool = True
    vision_model: str = ""
    timeout_sec: float = 25.0
    pregame_timeout_sec: float = 45.0
    vision_timeout_sec: float = 35.0
    vision_max_stale_sec: float = 45.0
    max_turns_per_session: int = 8
    vision_max_turns_per_session: int = 6
    frames_dir: Path = Path("runtime/frames")
    schema_path: Path = Path("config/decision_schema.json")
    vision_schema_path: Path = Path("config/vision_schema.json")
    champ_pick_schema_path: Path = Path("config/champ_pick_schema.json")
    pregame_plan_schema_path: Path = Path("config/pregame_plan_schema.json")
    dangerously_skip_permissions: bool = False


@dataclass(slots=True)
class PreGameConfig:
    enabled: bool = True
    poll_interval_sec: float = 2.0
    lockfile_path: str = ""
    preferred_champions: list[str] = field(default_factory=list)
    preferred_positions: list[str] = field(default_factory=list)
    analyze_teammates: bool = True
    teammate_recent_matches: int = 10
    fallback_briefing_in_game: bool = True
    matchup_stats_enabled: bool = True
    matchup_stats_tier: str = "emerald_plus"
    matchup_stats_timeout_sec: float = 3.5


@dataclass(slots=True)
class TriggerConfig:
    poll_interval_sec: float = 1.0
    min_cooldown_sec: float = 25.0
    periodic_fallback_sec: float = 60.0
    objective_lead_sec: int = 55
    max_auto_latency_sec: float = 16.0
    hotkey: str = "f8"
    plan_hotkey: str = "f7"
    first_dragon_sec: int = 300
    first_grubs_sec: int = 480
    first_herald_sec: int = 900
    first_baron_sec: int = 1200
    dragon_respawn_sec: int = 300
    elder_respawn_sec: int = 360
    baron_respawn_sec: int = 360


@dataclass(slots=True)
class LiveApiConfig:
    url: str = "https://127.0.0.1:2999/liveclientdata/allgamedata"
    request_timeout_sec: float = 1.5


@dataclass(slots=True)
class ArchiveConfig:
    enabled: bool = True
    matches_dir: Path = Path("runtime/matches")
    archive_frames: bool = True
    keep_dodged_drafts: bool = True


@dataclass(slots=True)
class LoggingConfig:
    logs_dir: Path = Path("runtime/logs")
    max_bytes: int = 5 * 1024 * 1024
    backup_count: int = 3


@dataclass(slots=True)
class UiConfig:
    host: str = "127.0.0.1"
    port: int = 8765
    auto_open_browser: bool = True


@dataclass(slots=True)
class MindsetConfig:
    learning_goals: list[str] = field(default_factory=list)
    pre_death_buffer_enabled: bool = True
    pre_death_buffer_interval_sec: float = 5.0
    pre_death_buffer_size: int = 3
    review_rate_target_pct: int = 50


@dataclass(slots=True)
class AppConfig:
    root_dir: Path
    display: DisplayConfig
    capture: CaptureConfig
    overlay: OverlayConfig
    agy: AgyConfig
    pregame: PreGameConfig
    trigger: TriggerConfig
    live_api: LiveApiConfig
    archive: ArchiveConfig
    ui: UiConfig = field(default_factory=UiConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    mindset: MindsetConfig = field(default_factory=MindsetConfig)
    config_path: Path | None = None


def _resolve_path(root_dir: Path, raw_path: str | Path) -> Path:
    p = Path(raw_path)
    return p if p.is_absolute() else (root_dir / p).resolve()


def load_config(config_path: str | Path | None = None) -> AppConfig:
    """Load TOML configuration and resolve relative paths against project root."""
    if config_path is None:
        root_dir = Path(__file__).resolve().parents[2]
        cfg_file = root_dir / "config" / "settings.toml"
    else:
        cfg_file = Path(config_path).resolve()
        root_dir = cfg_file.parent.parent if cfg_file.parent.name == "config" else cfg_file.parent

    raw: dict = {}
    if cfg_file.exists():
        with cfg_file.open("rb") as f:
            raw = tomllib.load(f)

    display = DisplayConfig(**raw.get("display", {}))
    capture_raw = raw.get("capture", {})
    if not capture_raw and "minimap" in raw:
        # Graceful migration if an older config file still has [minimap]
        old = raw["minimap"]
        capture_raw = {
            "only_when_lol_foreground": old.get("only_when_lol_foreground", True),
            "max_saved_frames": old.get("max_saved_frames", 12),
        }
    capture = CaptureConfig(**capture_raw)
    overlay = OverlayConfig(**raw.get("overlay", {}))

    agy_raw = dict(raw.get("agy", {}))
    frames_dir = _resolve_path(root_dir, agy_raw.pop("frames_dir", "runtime/frames"))
    schema_path = _resolve_path(root_dir, agy_raw.pop("schema_path", "config/decision_schema.json"))
    vision_schema_path = _resolve_path(
        root_dir, agy_raw.pop("vision_schema_path", "config/vision_schema.json")
    )
    champ_pick_schema_path = _resolve_path(
        root_dir, agy_raw.pop("champ_pick_schema_path", "config/champ_pick_schema.json")
    )
    pregame_plan_schema_path = _resolve_path(
        root_dir, agy_raw.pop("pregame_plan_schema_path", "config/pregame_plan_schema.json")
    )
    agy = AgyConfig(
        frames_dir=frames_dir,
        schema_path=schema_path,
        vision_schema_path=vision_schema_path,
        champ_pick_schema_path=champ_pick_schema_path,
        pregame_plan_schema_path=pregame_plan_schema_path,
        **agy_raw,
    )

    pregame = PreGameConfig(**raw.get("pregame", {}))
    trigger = TriggerConfig(**raw.get("trigger", {}))
    live_api = LiveApiConfig(**raw.get("live_api", {}))

    archive_raw = dict(raw.get("archive", {}))
    matches_dir = _resolve_path(root_dir, archive_raw.pop("matches_dir", "runtime/matches"))
    archive = ArchiveConfig(matches_dir=matches_dir, **archive_raw)
    ui = UiConfig(**raw.get("ui", {}))
    logging_raw = dict(raw.get("logging", {}))
    logs_dir = _resolve_path(root_dir, logging_raw.pop("logs_dir", "runtime/logs"))
    logging_cfg = LoggingConfig(logs_dir=logs_dir, **logging_raw)
    mindset_raw = dict(raw.get("mindset", {}))
    if "learning_goals" in mindset_raw and isinstance(mindset_raw["learning_goals"], list):
        mindset_raw["learning_goals"] = [
            str(g).strip() for g in mindset_raw["learning_goals"] if str(g).strip()
        ][:3]
    mindset = MindsetConfig(**mindset_raw)

    return AppConfig(
        root_dir=root_dir,
        display=display,
        capture=capture,
        overlay=overlay,
        agy=agy,
        pregame=pregame,
        trigger=trigger,
        live_api=live_api,
        archive=archive,
        ui=ui,
        logging=logging_cfg,
        mindset=mindset,
        config_path=cfg_file if cfg_file.exists() else None,
    )


DEFAULT_AGY_MODELS: list[tuple[str, str]] = [
    ("gemini-4-hydrogen-low", "Gemini Hydrogen (Low)"),
    ("gemini-4-hydrogen-medium", "Gemini Hydrogen (Medium)"),
    ("gemini-4-hydrogen-high", "Gemini Hydrogen (High)"),
    ("gemini-4-hydrogen-xhigh", "Gemini Hydrogen (XHigh)"),
    ("gemini-helium-low", "Gemini Helium (Low)"),
    ("gemini-helium-medium", "Gemini Helium (Medium)"),
    ("gemini-helium-high", "Gemini Helium (High)"),
    ("gemini-4-carbon-low", "Gemini Carbon (Low)"),
    ("gemini-4-carbon-medium", "Gemini Carbon (Medium)"),
    ("gemini-4-carbon-high", "Gemini Carbon (High)"),
    ("gemini-4-neon-low", "Gemini Neon (Low)"),
    ("gemini-4-neon-medium", "Gemini Neon (Medium)"),
    ("gemini-4-neon-high", "Gemini Neon (High)"),
    ("claude-sonnet-5-5-low", "Claude Sonnet 5.5 (Low)"),
    ("claude-sonnet-5-5-medium", "Claude Sonnet 5.5 (Medium)"),
    ("claude-sonnet-5-5-high", "Claude Sonnet 5.5 (High)"),
    ("claude-opus-5-5-low", "Claude Opus 5.5 (Low)"),
    ("claude-opus-5-5-medium", "Claude Opus 5.5 (Medium)"),
    ("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
]


def list_available_agy_models(executable: str = "agy", timeout_sec: float = 4.0) -> list[dict[str, str]]:
    """Query `agy models` for available models, falling back to DEFAULT_AGY_MODELS."""
    exe = shutil.which(executable)
    if exe:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                [exe, "models"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
                creationflags=creationflags,
            )
            if proc.returncode == 0 and proc.stdout:
                parsed: list[dict[str, str]] = []
                for line in proc.stdout.splitlines():
                    stripped = line.strip()
                    if not stripped or stripped.lower().startswith("fetching"):
                        continue
                    if "\t" in stripped:
                        model_id, label = stripped.split("\t", 1)
                    else:
                        parts = stripped.split(None, 1)
                        model_id = parts[0]
                        label = parts[1] if len(parts) > 1 else parts[0]
                    model_id = model_id.strip()
                    label = label.strip() or model_id
                    if model_id:
                        parsed.append({"id": model_id, "label": label})
                if parsed:
                    return parsed
        except (OSError, subprocess.TimeoutExpired):
            pass

    return [{"id": mid, "label": label} for mid, label in DEFAULT_AGY_MODELS]


def _format_toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, list):
        inner = ", ".join(_format_toml_value(item) for item in value)
        return f"[{inner}]"
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _upsert_toml_keys(raw_text: str, section_updates: dict[str, dict[str, Any]]) -> str:
    """Update or insert keys in TOML text while preserving comments and layout."""
    lines = raw_text.splitlines()
    pending: dict[str, dict[str, Any]] = {
        sec: dict(keys) for sec, keys in section_updates.items() if keys
    }
    section_re = re.compile(r"^\s*\[([A-Za-z0-9_.-]+)\]\s*(?:#.*)?$")

    out: list[str] = []
    current_section: str | None = None

    def _flush_missing(sec: str | None) -> None:
        if sec and sec in pending and pending[sec]:
            for k, v in pending[sec].items():
                out.append(f"{k} = {_format_toml_value(v)}")
            pending[sec].clear()

    for line in lines:
        sec_match = section_re.match(line)
        if sec_match:
            _flush_missing(current_section)
            current_section = sec_match.group(1)
            out.append(line)
            continue

        if current_section and current_section in pending and pending[current_section]:
            stripped = line.lstrip()
            if not stripped.startswith("#"):
                replaced = False
                for key in list(pending[current_section].keys()):
                    key_match = re.match(rf"^(\s*{re.escape(key)}\s*=\s*).*$", line)
                    if key_match:
                        val = pending[current_section].pop(key)
                        out.append(f"{key_match.group(1)}{_format_toml_value(val)}")
                        replaced = True
                        break
                if replaced:
                    continue

        out.append(line)

    _flush_missing(current_section)

    for sec, keys in pending.items():
        if not keys:
            continue
        if out and out[-1].strip():
            out.append("")
        out.append(f"[{sec}]")
        for k, v in keys.items():
            out.append(f"{k} = {_format_toml_value(v)}")

    return "\n".join(out) + "\n"


def save_config_updates(cfg: AppConfig, updates: dict[str, Any]) -> AppConfig:
    """Validate, persist to settings.toml, and apply config updates in-memory."""
    agy_updates: dict[str, Any] = {}
    capture_updates: dict[str, Any] = {}
    archive_updates: dict[str, Any] = {}
    mindset_updates: dict[str, Any] = {}
    overlay_updates: dict[str, Any] = {}

    if "model" in updates:
        model = str(updates["model"]).strip()
        if not model:
            raise ValueError("模型名称不能为空")
        agy_updates["model"] = model

    if "opening_model" in updates:
        agy_updates["opening_model"] = str(updates["opening_model"]).strip()

    if "vision_enabled" in updates:
        agy_updates["vision_enabled"] = bool(updates["vision_enabled"])

    if "vision_model" in updates:
        agy_updates["vision_model"] = str(updates["vision_model"]).strip()

    if "http_proxy" in updates:
        agy_updates["http_proxy"] = str(updates["http_proxy"]).strip()

    if "https_proxy" in updates:
        agy_updates["https_proxy"] = str(updates["https_proxy"]).strip()

    if "only_when_lol_foreground" in updates:
        capture_updates["only_when_lol_foreground"] = bool(updates["only_when_lol_foreground"])

    if "archive_enabled" in updates:
        archive_updates["enabled"] = bool(updates["archive_enabled"])

    if "archive_frames" in updates:
        archive_updates["archive_frames"] = bool(updates["archive_frames"])

    if "learning_goals" in updates:
        raw_goals = updates["learning_goals"]
        if isinstance(raw_goals, str):
            goals = [line.strip() for line in raw_goals.splitlines() if line.strip()]
        elif isinstance(raw_goals, list):
            goals = [str(g).strip() for g in raw_goals if str(g).strip()]
        else:
            goals = []
        mindset_updates["learning_goals"] = goals[:3]

    if "pre_death_buffer_enabled" in updates:
        mindset_updates["pre_death_buffer_enabled"] = bool(updates["pre_death_buffer_enabled"])

    if "pregame_x" in updates and updates["pregame_x"] is not None:
        overlay_updates["pregame_x"] = int(updates["pregame_x"])

    if "pregame_y" in updates and updates["pregame_y"] is not None:
        overlay_updates["pregame_y"] = int(updates["pregame_y"])

    section_updates: dict[str, dict[str, Any]] = {}
    if agy_updates:
        section_updates["agy"] = agy_updates
    if capture_updates:
        section_updates["capture"] = capture_updates
    if archive_updates:
        section_updates["archive"] = archive_updates
    if mindset_updates:
        section_updates["mindset"] = mindset_updates
    if overlay_updates:
        section_updates["overlay"] = overlay_updates

    target_path = cfg.config_path or (cfg.root_dir / "config" / "settings.toml")
    target_path.parent.mkdir(parents=True, exist_ok=True)
    existing_text = target_path.read_text(encoding="utf-8") if target_path.exists() else ""
    new_text = _upsert_toml_keys(existing_text, section_updates)
    tomllib.loads(new_text)
    target_path.write_text(new_text, encoding="utf-8")
    cfg.config_path = target_path

    # Apply to in-memory config immediately
    for k, v in agy_updates.items():
        setattr(cfg.agy, k, v)
    for k, v in capture_updates.items():
        setattr(cfg.capture, k, v)
    for k, v in archive_updates.items():
        setattr(cfg.archive, k, v)
    for k, v in mindset_updates.items():
        setattr(cfg.mindset, k, v)
    for k, v in overlay_updates.items():
        setattr(cfg.overlay, k, v)

    return cfg
