from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path


_MANAGED_ATTR = "_lol_coach_managed"


def setup_logging(
    log_dir: Path | None = None,
    *,
    verbose: bool = False,
    app_filename: str = "app.log",
    error_filename: str = "error.log",
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 3,
) -> Path | None:
    """Configure console + rotating file logging (INFO+ app log and WARNING+ error log)."""
    level = logging.DEBUG if verbose else logging.INFO
    root = logging.getLogger()
    root.setLevel(level)

    # Remove previously attached managed handlers so repeated calls don't duplicate logs
    for handler in list(root.handlers):
        if getattr(handler, _MANAGED_ATTR, False):
            root.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass

    console_handler = logging.StreamHandler()
    console_handler.setLevel(level)
    console_handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
    )
    setattr(console_handler, _MANAGED_ATTR, True)
    root.addHandler(console_handler)

    resolved_dir: Path | None = None
    if log_dir is not None:
        resolved_dir = Path(log_dir)
        resolved_dir.mkdir(parents=True, exist_ok=True)
        file_fmt = logging.Formatter(
            "%(asctime)s [%(levelname)s] [%(name)s] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )

        app_handler = RotatingFileHandler(
            resolved_dir / app_filename,
            maxBytes=max(1024, int(max_bytes)),
            backupCount=max(1, int(backup_count)),
            encoding="utf-8",
        )
        app_handler.setLevel(level)
        app_handler.setFormatter(file_fmt)
        setattr(app_handler, _MANAGED_ATTR, True)
        root.addHandler(app_handler)

        error_handler = RotatingFileHandler(
            resolved_dir / error_filename,
            maxBytes=max(1024, int(max_bytes)),
            backupCount=max(1, int(backup_count)),
            encoding="utf-8",
        )
        error_handler.setLevel(logging.WARNING)
        error_handler.setFormatter(file_fmt)
        setattr(error_handler, _MANAGED_ATTR, True)
        root.addHandler(error_handler)

    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    return resolved_dir
