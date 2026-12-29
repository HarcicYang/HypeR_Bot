"""Small process-wide cache for Google GenAI clients."""

import asyncio
import contextlib
import threading
from collections import OrderedDict
from typing import Any

_CLIENTS: OrderedDict[tuple[str, bool], Any] = OrderedDict()
_LOCK = threading.Lock()
_MAX_CLIENTS = 4


def get_genai_client(api_key: str, *, decisions: bool = False) -> Any:
    cache_key = (api_key, decisions)
    with _LOCK:
        client = _CLIENTS.get(cache_key)
        if client is not None:
            _CLIENTS.move_to_end(cache_key)
            return client
        from google import genai

        if decisions:
            client = genai.Client(
                api_key=api_key,
                http_options={"api_version": "v1beta", "timeout": 5000, "retry_options": {"attempts": 1}},
            )
        else:
            client = genai.Client(api_key=api_key)
        _CLIENTS[cache_key] = client
        while len(_CLIENTS) > _MAX_CLIENTS:
            _, evicted = _CLIENTS.popitem(last=False)
            close = getattr(evicted, "close", None)
            if callable(close):
                with contextlib.suppress(Exception):
                    close()
        return client


async def aclose_genai_clients() -> None:
    with _LOCK:
        clients = list(_CLIENTS.values())
        _CLIENTS.clear()
    for client in clients:
        close = getattr(client, "close", None)
        if callable(close):
            await asyncio.to_thread(close)
