"""Per-process admission before body parsing and database checkout."""
import re
from threading import Lock
from starlette.responses import JSONResponse


class RequestAdmission:
    def __init__(self, app, capacity: int):
        self.app = app
        self.capacity = capacity
        # Reserve half the runtime capacity for device uploads (at least one).
        self.other_limit = max(1, capacity // 2)
        self.active = 0
        self.other = 0
        self.lock = Lock()

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or scope['path'] in ('/health', '/'):
            await self.app(scope, receive, send)
            return
        ingestion = scope['method'] == 'POST' and re.fullmatch(
            r'/v1/devices/[^/]+/observations:batch/?', scope['path']) is not None
        with self.lock:
            admitted = self.active < self.capacity and (
                ingestion or self.other < self.other_limit)
            if admitted:
                self.active += 1
                if not ingestion:
                    self.other += 1
        if not admitted:
            await JSONResponse({'detail': 'request_capacity_exhausted'},
                               status_code=503, headers={'Retry-After': '1'})(scope, receive, send)
            return
        try:
            await self.app(scope, receive, send)
        finally:
            with self.lock:
                self.active -= 1
                if not ingestion:
                    self.other -= 1
