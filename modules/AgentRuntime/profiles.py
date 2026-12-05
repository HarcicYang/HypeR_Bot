"""Agent profile loading and persistence."""

import contextlib
import dataclasses
import json
import os
import threading
import time
from typing import Any

from hyperot import configurator

config = configurator.BotConfig.get("hyper-bot")
PROFILES_PATH = "./profiles.json"
PROFILE_SWITCH_PATH = "./temps/agent_profile_switch.json"
_PROFILE_CHECK_TTL = 2.0
_PROFILE_CACHE_LOCK = threading.Lock()
_PROFILE_CACHE: tuple[str, tuple[int, int] | None, str, dict[str, "AgentProfile"]] | None = None
_PROFILE_LAST_CHECK = 0.0
_SWITCH_CACHE: dict[str, Any] | None = None
_SWITCH_CACHE_LOADED = False


@dataclasses.dataclass(frozen=True)
class AgentProfile:
    prompt: str
    inject_master: bool = True


def profile_from_value(value: object) -> AgentProfile | None:
    if isinstance(value, str):
        prompt = value.strip()
        return AgentProfile(prompt) if prompt else None
    if isinstance(value, dict):
        prompt = value.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return None
        enabled = value.get("inject_master", True)
        return AgentProfile(prompt.strip(), enabled if isinstance(enabled, bool) else True)
    return None


def profile_to_value(profile: AgentProfile) -> dict[str, str | bool]:
    return {"prompt": profile.prompt, "inject_master": profile.inject_master}


def save_profiles(profiles: dict[str, AgentProfile]) -> None:
    global _PROFILE_CACHE, _PROFILE_LAST_CHECK
    tmp = PROFILES_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({name: profile_to_value(p) for name, p in profiles.items()}, f, indent=2, ensure_ascii=False)
    os.replace(tmp, PROFILES_PATH)
    with _PROFILE_CACHE_LOCK:
        _PROFILE_CACHE = None
        _PROFILE_LAST_CHECK = 0.0


def _profile_signature() -> tuple[int, int] | None:
    try:
        stat_result = os.stat(PROFILES_PATH)
    except OSError:
        return None
    return stat_result.st_mtime_ns, stat_result.st_size


def load_profiles(default_prompt: str) -> dict[str, AgentProfile]:
    global _PROFILE_CACHE, _PROFILE_LAST_CHECK
    path = os.path.abspath(PROFILES_PATH)
    now = time.monotonic()
    with _PROFILE_CACHE_LOCK:
        cached = _PROFILE_CACHE
        if (
            cached is not None
            and cached[0] == path
            and cached[2] == default_prompt
            and now - _PROFILE_LAST_CHECK < _PROFILE_CHECK_TTL
        ):
            return dict(cached[3])
        signature = _profile_signature()
        if cached is not None and cached[0] == path and cached[1] == signature and cached[2] == default_prompt:
            _PROFILE_LAST_CHECK = now
            return dict(cached[3])
    try:
        with open(PROFILES_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            profiles = {
                str(name): profile for name, value in data.items() if (profile := profile_from_value(value)) is not None
            }
            if profiles:
                with _PROFILE_CACHE_LOCK:
                    _PROFILE_CACHE = (path, signature, default_prompt, profiles)
                    _PROFILE_LAST_CHECK = now
                return dict(profiles)
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    fallback = {"cat": AgentProfile(default_prompt)}
    with contextlib.suppress(OSError):
        save_profiles(fallback)
    signature = _profile_signature()
    with _PROFILE_CACHE_LOCK:
        _PROFILE_CACHE = (path, signature, default_prompt, fallback)
        _PROFILE_LAST_CHECK = now
    return dict(fallback)


def current_profile_name() -> str:
    return str(config.others.get("agent_profile") or "cat")


def mark_profile_switch(name: str) -> dict[str, Any]:
    """Persist the last global profile switch timestamp."""
    global _SWITCH_CACHE, _SWITCH_CACHE_LOADED
    data = {"profile": name, "switched_at": time.time()}
    directory = os.path.dirname(PROFILE_SWITCH_PATH)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = PROFILE_SWITCH_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)
    os.replace(tmp, PROFILE_SWITCH_PATH)
    with _PROFILE_CACHE_LOCK:
        _SWITCH_CACHE = data
        _SWITCH_CACHE_LOADED = True
    return data


def load_profile_switch() -> dict[str, Any] | None:
    global _SWITCH_CACHE, _SWITCH_CACHE_LOADED
    with _PROFILE_CACHE_LOCK:
        if _SWITCH_CACHE_LOADED:
            return dict(_SWITCH_CACHE) if _SWITCH_CACHE is not None else None
    try:
        with open(PROFILE_SWITCH_PATH, encoding="utf-8") as file:
            data = json.load(file)
    except (FileNotFoundError, json.JSONDecodeError):
        with _PROFILE_CACHE_LOCK:
            _SWITCH_CACHE = None
            _SWITCH_CACHE_LOADED = True
        return None
    result = data if isinstance(data, dict) else None
    with _PROFILE_CACHE_LOCK:
        _SWITCH_CACHE = dict(result) if result is not None else None
        _SWITCH_CACHE_LOADED = True
    return dict(result) if result is not None else None


def history_needs_profile_summary(history_path: str) -> bool:
    """Return whether a Main history predates the last global profile switch."""
    state = load_profile_switch()
    if state is None or not os.path.isfile(history_path):
        return False
    try:
        switched_at = float(state.get("switched_at") or 0)
        return os.path.getmtime(history_path) < switched_at
    except OSError:
        return False
