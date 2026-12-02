"""Per-process admission before body parsing and database checkout."""
import asyncio
from collections import deque
import re
from starlette.responses import JSONResponse


class RequestAdmission:
    def __init__(self, app, capacity: int, max_waiting: int = 100,
                 wait_timeout: float = 0.4):
        self.app = app
        self.capacity = capacity
        self.other_limit = max(1, capacity // 2)
        self.active = 0
        self.other = 0
        self.max_waiting = max_waiting
        self.wait_timeout = wait_timeout
        self.waiters = deque()

    def _available(self, ingestion):
        return self.active < self.capacity and (ingestion or self.other < self.other_limit)

    def _wake_next(self):
        if self.waiters and self._available(False):
            self.waiters[0].set()

    async def _admit(self, ingestion):
        # All state transitions run on the worker event loop without awaiting.
        if self._available(ingestion) and (ingestion or not self.waiters):
            self.active += 1
            self.other += int(not ingestion)
            return True
        if ingestion or len(self.waiters) >= self.max_waiting or self.wait_timeout <= 0:
            return False
        event = asyncio.Event()
        self.waiters.append(event)
        try:
            async with asyncio.timeout(self.wait_timeout):
                while True:
                    if self.waiters[0] is event and self._available(False):
                        self.active += 1
                        self.other += 1
                        return True
                    event.clear()
                    await event.wait()
        except TimeoutError:
            return False
        finally:
            self.waiters.remove(event)
            self._wake_next()

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or scope['path'] in ('/health', '/'):
            await self.app(scope, receive, send)
            return
        ingestion = scope['method'] == 'POST' and re.fullmatch(
            r'/v1/devices/[^/]+/observations:batch/?', scope['path']) is not None
        if not await self._admit(ingestion):
            await JSONResponse({'detail': 'request_capacity_exhausted'},
                               status_code=503, headers={'Retry-After': '1'})(scope, receive, send)
            return
        try:
            await self.app(scope, receive, send)
        finally:
            self.active -= 1
            self.other -= int(not ingestion)
            self._wake_next()
