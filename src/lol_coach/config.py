from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import tomllib


@dataclass(slots=True)
class DisplayConfig:
    width: int = 1680
    height: int = 1050
    monitor_index: int = 1


@dataclass(slots=True)
class MinimapConfig:
    left: int = 1405
    top: int = 775
    width: int = 265
    height: int = 265
    combine_prev_frame: bool = True
    prev_frame_interval_sec: float = 8.0
    only_when_lol_foreground: bool = True
    max_saved_frames: int = 12


@dataclass(slots=True)
class OverlayConfig:
    x: int = 500
    y: int = 58
    width: int = 680
    alpha: float = 0.88
    display_seconds: float = 25.0
    pregame_display_seconds: float = 75.0
    font_family: str = "Microsoft YaHei UI"
    show_manual_thinking: bool = True


@dataclass(slots=True)
class AgyConfig:
    executable: str = "agy"
    http_proxy: str = "http://127.0.0.1:7890"
    https_proxy: str = "http://127.0.0.1:7890"
    model: str = "gemini-helium-low"
    opening_model: str = ""
    timeout_sec: float = 30.0
    pregame_timeout_sec: float = 45.0
    max_turns_per_session: int = 18
    frames_dir: Path = Path("runtime/frames")
    schema_path: Path = Path("config/decision_schema.json")
    champ_pick_schema_path: Path = Path("config/champ_pick_schema.json")
    pregame_plan_schema_path: Path = Path("config/pregame_plan_schema.json")
    dangerously_skip_permissions: bool = False


@dataclass(slots=True)
class PreGameConfig:
    enabled: bool = True
    poll_interval_sec: float = 2.0
    lockfile_path: str = ""
    preferred_champions: list[str] = field(default_factory=list)
    fallback_briefing_in_game: bool = True


@dataclass(slots=True)
class TriggerConfig:
    poll_interval_sec: float = 1.0
    min_cooldown_sec: float = 25.0
    periodic_fallback_sec: float = 60.0
    objective_lead_sec: int = 50
    hotkey: str = "f8"
    first_dragon_sec: int = 300
    first_grubs_sec: int = 360
    first_herald_sec: int = 840
    first_baron_sec: int = 1200
    dragon_respawn_sec: int = 300
    elder_respawn_sec: int = 360
    baron_respawn_sec: int = 360


@dataclass(slots=True)
class LiveApiConfig:
    url: str = "https://127.0.0.1:2999/liveclientdata/allgamedata"
    request_timeout_sec: float = 1.5


@dataclass(slots=True)
class AppConfig:
    root_dir: Path
    display: DisplayConfig
    minimap: MinimapConfig
    overlay: OverlayConfig
    agy: AgyConfig
    pregame: PreGameConfig
    trigger: TriggerConfig
    live_api: LiveApiConfig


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
    minimap = MinimapConfig(**raw.get("minimap", {}))
    overlay = OverlayConfig(**raw.get("overlay", {}))

    agy_raw = dict(raw.get("agy", {}))
    frames_dir = _resolve_path(root_dir, agy_raw.pop("frames_dir", "runtime/frames"))
    schema_path = _resolve_path(root_dir, agy_raw.pop("schema_path", "config/decision_schema.json"))
    champ_pick_schema_path = _resolve_path(
        root_dir, agy_raw.pop("champ_pick_schema_path", "config/champ_pick_schema.json")
    )
    pregame_plan_schema_path = _resolve_path(
        root_dir, agy_raw.pop("pregame_plan_schema_path", "config/pregame_plan_schema.json")
    )
    agy = AgyConfig(
        frames_dir=frames_dir,
        schema_path=schema_path,
        champ_pick_schema_path=champ_pick_schema_path,
        pregame_plan_schema_path=pregame_plan_schema_path,
        **agy_raw,
    )

    pregame = PreGameConfig(**raw.get("pregame", {}))
    trigger = TriggerConfig(**raw.get("trigger", {}))
    live_api = LiveApiConfig(**raw.get("live_api", {}))

    return AppConfig(
        root_dir=root_dir,
        display=display,
        minimap=minimap,
        overlay=overlay,
        agy=agy,
        pregame=pregame,
        trigger=trigger,
        live_api=live_api,
    )
