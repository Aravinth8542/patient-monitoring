"""Local synthetic combined live/reconnect benchmark, bounded workers."""
import argparse
import asyncio
import json
import random
import shutil
import time
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import httpx
from sqlalchemy import text
from sqlalchemy.engine import make_url
from app.config import settings
from app.database import SessionLocal
from scripts.load_test import percentile


async def run(a):
    url = make_url(settings.database_url)
    local = ('localhost', '127.0.0.1', '::1')
    if url.database != 'patient_monitoring' or url.host not in local or urlparse(a.url).hostname not in local:
        raise SystemExit('Local development only')
    devices = json.loads(Path(a.devices).read_text(encoding='utf-8'))
    if len(devices) != 20000 or len({uuid.UUID(d['device_id']) for d in devices}) != 20000 or any(not d['token'] for d in devices):
        raise SystemExit('Expected 20000 unique synthetic devices')
    random.Random(42).shuffle(devices)
    devices = devices[:a.device_count]
    expected = {"live": int(a.duration*len(devices)/300)*50, "backlog": a.reconnecting*3600}
    run_id = uuid.uuid4().hex
    print('Run ID:', run_id, flush=True)
    stop = asyncio.Event()
    stats = {k: Counter() for k in ('live', 'backlog')}
    lat = {k: [] for k in stats}
    queues = {k: asyncio.Queue(maxsize=4*n) for k,n in [('live', a.live_workers), ('backlog', a.backlog_workers)]}
    start = time.monotonic()
    epoch = datetime.now(timezone.utc)
    deadline = start + a.duration
    async def worker(kind, client):
        q = queues[kind]
        s = stats[kind]
        while True:
            job = await q.get()
            try:
                if job is None:
                    return
                device, index, due, end = job
                if stop.is_set() or time.monotonic() >= deadline:
                    s['unsent'] += 1
                    continue
                s['started'] += 1
                key = f'storm-{run_id}-{kind}-{index}'
                now = datetime.now(timezone.utc)
                obs = [dict(client_obs_id=f'{key}-{i}', effective_at=(end-timedelta(seconds=(49-i)*6)).isoformat(), type='heart_rate' if i%2 else 'spo2', value=75+i%5 if i%2 else 97, unit='/min' if i%2 else '%') for i in range(50)]
                payload = dict(batch_id=key, sent_at_device=now.isoformat(), observations=obs)
                for attempt in range(a.max_retries+1):
                    if stop.is_set() or time.monotonic() >= deadline:
                        s['failed'] += 1
                        break
                    delay = 1.0
                    try:
                        r = await client.post(f'/v1/devices/{device["device_id"]}/observations:batch', json=payload, headers={'Authorization':f'Bearer {device["token"]}', 'Idempotency-Key':key}, timeout=min(30,max(.1,deadline-time.monotonic())))
                        s[f'HTTP_{r.status_code}'] += 1
                        if r.status_code == 200:
                            results = r.json()['results']
                            if (len(results)==50 and {x.get('client_obs_id') for x in results} == {o['client_obs_id'] for o in obs} and all(x.get('status')=='accepted' for x in results)):
                                s['accepted'] += 50
                                s['completed'] += 1
                                lat[kind].append((time.monotonic()-due)*1000)
                                break
                            s['failed'] += 1
                            break
                        if r.status_code != 503:
                            s['failed'] += 1
                            break
                        try:
                            delay = max(1,float(r.headers.get('Retry-After','1')))
                        except ValueError:
                            pass
                    except httpx.RequestError:
                        s['transport_errors'] += 1
                    except (ValueError, KeyError, TypeError, AttributeError):
                        s['failed'] += 1
                        break
                    if attempt == a.max_retries or time.monotonic()+delay >= deadline:
                        s['failed'] += 1
                        break
                    await asyncio.sleep(delay+random.random()*.25)
                else:
                    s['failed'] += 1
            finally:
                q.task_done()
    async def live():
        for i in range(int(a.duration*len(devices)/300)):
            due = start+i*300/len(devices)
            await asyncio.sleep(max(0,due-time.monotonic()))
            if stop.is_set() or time.monotonic()>=deadline: break
            try:
                queues['live'].put_nowait((devices[i%len(devices)],i,due,epoch+timedelta(seconds=due-start)))
                stats['live']['enqueued'] += 1
            except asyncio.QueueFull:
                stats['live']['dropped'] += 1
    async def backlog():
        # Each reconnect releases all 72 batches. One cursor per device,
        # with round-robin dispatch among eligible devices and a bounded queue.
        from collections import deque
        ready = deque()
        next_device = 0
        while not stop.is_set() and time.monotonic() < deadline:
            now = time.monotonic()
            while next_device < a.reconnecting:
                due = start + next_device*a.reconnect_window/a.reconnecting
                if due > now:
                    break
                ready.append((next_device, 0, due))
                next_device += 1
            if not ready:
                if next_device == a.reconnecting:
                    break
                await asyncio.sleep(.01)
                continue
            d, batch, due = ready[0]
            try:
                queues['backlog'].put_nowait((devices[d], d*72+batch, due,
                    epoch-timedelta(seconds=300*(72-batch))))
            except asyncio.QueueFull:
                await asyncio.sleep(.01)
                continue
            stats['backlog']['enqueued'] += 1
            ready.popleft()
            if batch < 71:
                ready.append((d, batch+1, due))
        await queues['backlog'].join()
        print(f'Backlog producer/drain ended at {time.monotonic()-start:.2f}s',flush=True)
    async def monitor():
        while True:
            free = shutil.disk_usage(a.disk).free/1024**3
            print(f'{time.monotonic()-start:.1f}s free={free:.2f}GiB live={dict(stats["live"])} backlog={dict(stats["backlog"])}',flush=True)
            if free < a.min_free:
                stop.set()
                print('Disk safety stop',flush=True)
                return
            await asyncio.sleep(5)
    async with httpx.AsyncClient(base_url=a.url, limits=httpx.Limits(max_connections=a.live_workers+a.backlog_workers),trust_env=False) as client:
        workers = [asyncio.create_task(worker(k,client)) for k,n in [('live',a.live_workers),('backlog',a.backlog_workers)] for _ in range(n)]
        m = asyncio.create_task(monitor())
        try:
            await asyncio.gather(live(),backlog())
            for q in queues.values(): await q.join()
        finally:
            m.cancel()
            await asyncio.gather(m,return_exceptions=True)
            for k,n in [('live',a.live_workers),('backlog',a.backlog_workers)]:
                for _ in range(n): await queues[k].put(None)
            await asyncio.gather(*workers)
    passed = not stop.is_set()
    for k, counters in stats.items():
        counters['never_enqueued'] = expected[k]//50 - counters['enqueued'] - counters['dropped']
        assert counters['enqueued'] == counters['started'] + counters['unsent']
        assert counters['started'] == counters['completed'] + counters['failed']
        assert counters['never_enqueued'] >= 0
    print('Elapsed seconds:', round(time.monotonic()-start, 2), flush=True)
    with SessionLocal() as db:
        for k in stats:
            persisted = db.execute(text('SELECT count(*) FROM observations WHERE client_obs_id LIKE :prefix'),{'prefix':f'storm-{run_id}-{k}-%'}).scalar_one()
            print(k,dict(stats[k]),'expected=',expected[k],'persisted=',persisted,'scheduled completion P95=',percentile(lat[k],95),flush=True)
            passed &= persisted==expected[k] and stats[k]['accepted']==expected[k]
    print('Correctness:', 'PASS' if passed else 'FAIL')
    return passed


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--devices',default='steady-devices.json')
    p.add_argument('--url',default='http://127.0.0.1:8000')
    p.add_argument('--device-count',type=int,default=20000)
    p.add_argument('--reconnecting',type=int,default=2000)
    p.add_argument('--reconnect-window',type=int,default=600)
    p.add_argument('--duration',type=int,default=1800)
    p.add_argument('--live-workers',type=int,default=40)
    p.add_argument('--backlog-workers',type=int,default=20)
    p.add_argument('--max-retries',type=int,default=5)
    p.add_argument('--disk',default='C:/')
    p.add_argument('--min-free',type=float,default=25)
    p.add_argument('--confirm-local-synthetic',action='store_true',required=True)
    a=p.parse_args()
    if not 1<=a.reconnecting<=a.device_count<=20000 or not 0<a.reconnect_window<a.duration or min(a.live_workers,a.backlog_workers,a.min_free)<=0 or a.max_retries<0: p.error('Invalid workload')
    if shutil.disk_usage(a.disk).free/1024**3<a.min_free: p.error('Insufficient free disk')
    raise SystemExit(0 if asyncio.run(run(a)) else 1)

if __name__=='__main__': main()
