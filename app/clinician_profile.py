"""Opt-in timing only; never log request identifiers or SQL parameters."""
import os
import logging
from contextvars import ContextVar
from time import perf_counter
from contextlib import contextmanager
import json

_profile = ContextVar("clinician_profile", default=None)

@contextmanager
def stage(name):
    data = _profile.get()
    if data is None:
        yield
        return
    start = perf_counter()
    try:
        yield
    finally:
        data[name] = round(data.get(name, 0) + (perf_counter()-start)*1000, 3)

class ClinicianProfile:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if os.getenv("CLINICIAN_PROFILE") != "1" or scope.get("method") != "GET" or not path.startswith("/v1/patients/") or not path.endswith(("/rollups", "/alerts", "/aggregates/hourly", "/aggregates/daily")):
            await self.app(scope, receive, send)
            return
        data = {}
        token = _profile.set(data)
        start = perf_counter()
        status = None
        async def timed_send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                data["response_start_ms"] = round((perf_counter()-start)*1000, 3)
            await send(message)
        try:
            await self.app(scope, receive, timed_send)
        finally:
            data["total_ms"] = round((perf_counter()-start)*1000, 3)
            data["status"] = status
            data["endpoint"] = path.rsplit("/", 1)[-1]
            if data["endpoint"] == "rollups":
                from urllib.parse import parse_qs
                gran = parse_qs(scope.get("query_string", b"").decode(errors="replace")).get("granularity", [""])[0]
                data["endpoint"] = gran if gran in ("hour", "day") else "rollups"
            logging.getLogger("uvicorn.error").info("clinician_profile %s", json.dumps(data))
            _profile.reset(token)
