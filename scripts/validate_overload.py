"""Local synthetic HTTP overload, retry and persisted uniqueness validation."""
import argparse
import asyncio
import json
import random
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import httpx


async def run(a, devices):
    jobs = []
    for device in devices:
        key = str(uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat()
        ids = [f'{key}-{i}' for i in range(50)]
        body = dict(batch_id=key, sent_at_device=now, observations=[
            dict(client_obs_id=i, effective_at=now, type='heart_rate', value=75, unit='/min') for i in ids])
        jobs.append((device, key, body, ids))
    counts = Counter()
    rejected = set()
    async with httpx.AsyncClient(timeout=30, limits=httpx.Limits(max_connections=a.requests)) as client:
        async def send(job):
            d, key, body, ids = job
            r = await client.post(f'{a.url}/v1/devices/{d["device_id"]}/observations:batch', json=body,
                                  headers={'Authorization': f'Bearer {d["token"]}', 'Idempotency-Key': key})
            counts[r.status_code] += 1
            if r.status_code == 503:
                assert r.headers.get('Retry-After') == '1', 'Missing retry header'
                detail = r.json().get('detail')
                assert detail in ('request_capacity_exhausted', 'database_busy'), 'Unexpected overload response'
                counts[detail] += 1
                rejected.add(key)
                return None
            assert r.status_code == 200, f'Unexpected HTTP {r.status_code}'
            result = r.json()
            assert len(result['results']) == len(ids)
            assert all(x['status'] == 'accepted' for x in result['results']), 'Unexpected item status'
            return result

        gate = asyncio.Event()
        async def burst(job):
            await gate.wait()
            return await send(job)
        tasks = [asyncio.create_task(burst(j)) for j in jobs]
        gate.set()
        health = await client.get(a.url + '/health')
        results = await asyncio.gather(*tasks, return_exceptions=True)
        assert health.status_code == 200, 'Health check failed'
        print('Initial burst:', dict(counts), flush=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        assert counts['request_capacity_exhausted'] > 0, 'Admission overload not observed; increase --requests'
        # Retry sequentially to verify recovery, keeping exact body and key.
        await asyncio.sleep(1.2)
        for i, job in enumerate(jobs):
            if results[i] is None:
                for attempt in range(5):
                    if attempt:
                        await asyncio.sleep(min(8, 2**attempt) + random.random() * 0.2)
                    results[i] = await send(job)
                    if results[i] is not None:
                        break
                assert results[i] is not None, 'Retry budget exhausted'
        for job, original in zip(jobs, results):
            assert await send(job) == original, 'Idempotent replay differs'
        print('HTTP totals including replays:', dict(counts))
        print('Recovered rejected batches:', len(rejected))
    return jobs


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--devices', default='steady-devices.json')
    p.add_argument('--url', default='http://127.0.0.1:8000')
    p.add_argument('--requests', type=int, default=100)
    a = p.parse_args()
    a.url = a.url.rstrip('/')
    if urlparse(a.url).hostname not in ('localhost', '127.0.0.1', '::1') or not 41 <= a.requests <= 500:
        p.error('Local API only; requests must be 41–500')
    from app.config import settings
    from sqlalchemy.engine import make_url
    from sqlalchemy import text
    from app.database import SessionLocal
    url = make_url(settings.database_url)
    if url.database != 'patient_monitoring' or url.host not in ('localhost', '127.0.0.1', '::1'):
        p.error('Local patient_monitoring database required')
    devices = json.loads(Path(a.devices).read_text(encoding='utf-8'))[:a.requests]
    if len(devices) != a.requests or len({uuid.UUID(d['device_id']) for d in devices}) != a.requests:
        p.error('Insufficient unique devices')
    jobs = asyncio.run(run(a, devices))
    with SessionLocal() as db:
        for device, key, body, ids in jobs:
            n = db.execute(text('SELECT count(*) FROM observations WHERE device_id = :device AND client_obs_id = ANY(:ids)'), {'device': uuid.UUID(device['device_id']), 'ids': ids}).scalar_one()
            assert n == len(ids), 'Persisted observation count mismatch'
            n = db.execute(text('SELECT count(*) FROM ingestion_requests WHERE device_id = :device AND idempotency_key = :key'), {'device': uuid.UUID(device['device_id']), 'key': key}).scalar_one()
            assert n == 1, 'Idempotency record count mismatch'
    print(f'Persisted observations verified: {len(jobs)*50}; idempotency records: {len(jobs)}')
    print('RESULT: PASS')


if __name__ == '__main__':
    main()
