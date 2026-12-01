"""Locked, atomic updates for the directly managed config.json file."""

import contextlib
import json
import os
import stat
from collections.abc import Callable
from typing import Any

from modules.AgentRuntime.models import CONFIG_WRITE_LOCK

CONFIG_PATH = "config.json"


def update_config_json(mutator: Callable[[dict[str, Any]], None]) -> None:
    with CONFIG_WRITE_LOCK:
        with open(CONFIG_PATH, encoding="utf-8") as file:
            config = json.load(file)
        mutator(config)
        mode = stat.S_IMODE(os.stat(CONFIG_PATH).st_mode) if os.path.exists(CONFIG_PATH) else None
        tmp = f"{CONFIG_PATH}.{os.getpid()}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as file:
                json.dump(config, file, indent=2, ensure_ascii=False)
            if mode is not None and os.name != "nt":
                os.chmod(tmp, mode)
            os.replace(tmp, CONFIG_PATH)
        finally:
            with contextlib.suppress(OSError):
                os.remove(tmp)


def set_config_other(key: str, value: Any) -> None:
    def mutate(config: dict[str, Any]) -> None:
        config.setdefault("others", {})[key] = value

    update_config_json(mutate)
