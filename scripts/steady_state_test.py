"""Paced open-loop ingestion benchmark; one batch per device per interval."""
import argparse
import asyncio
import json
import math
from email.utils import parsedate_to_datetime
import random
import time
import uuid
from collections import Counter
from datetime import datetime, timezone, timedelta
from pathlib import Path
import httpx
from scripts.load_test import percentile


def retry_delay(value):
    try:
        delay = float(value)
    except (TypeError, ValueError):
        try:
            delay = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            delay = 1.0
    return max(1.0, delay) if math.isfinite(delay) else 1.0


async def run(a):
    devices = json.loads(Path(a.devices).read_text(encoding='utf-8'))
    if not isinstance(devices, list) or not devices or len({uuid.UUID(d['device_id']) for d in devices}) != len(devices) or any(not d['token'] for d in devices):
        raise ValueError('Unique devices with tokens required')
    random.Random(42).shuffle(devices)
    abnormal = set(random.Random(73).sample([d['device_id'] for d in devices], round(len(devices)*a.abnormal_percent/100)))
    total = len(devices) * a.cycles
    print(f"Abnormal devices: {len(abnormal)}; normal devices: {len(devices)-len(abnormal)}", flush=True)
    interval = a.interval / len(devices)
    queue = asyncio.Queue(maxsize=a.concurrency * 4)
    counts, items, errors = Counter(), Counter(), Counter()
    latency, end_to_end, initial_latency, attempt_latency = [], [], [], []
    initial_counts, outcomes = Counter(), Counter()
    dropped = 0
    peak_queue = 0
    async with httpx.AsyncClient(timeout=30, limits=httpx.Limits(max_connections=a.concurrency, max_keepalive_connections=a.concurrency)) as client:
        start = time.perf_counter()
        print(f"Starting: {len(devices)} devices, {total} batches, {1/interval:.2f} requests/s, concurrency={a.concurrency}", flush=True)
        def progress():
            elapsed = max(time.perf_counter()-start, 0.001)
            print(f"[{elapsed:.1f}s] completed={len(latency)}/{total} accepted={items['accepted']} rate={items['accepted']/elapsed:.1f} obs/s P95={percentile(end_to_end,95):.1f}ms queue={queue.qsize()} dropped={dropped} HTTP={dict(counts)} errors={dict(errors)}", flush=True)
        async def report():
            while True:
                await asyncio.sleep(5)
                progress()
        async def worker():
            while True:
                job = await queue.get()
                try:
                    if job is None:
                        return
                    device, due = job
                    now = datetime.now(timezone.utc)
                    key = str(uuid.uuid4())
                    observations = []
                    for i in range(50):
                        at = (now - timedelta(seconds=(49-i)*6)).isoformat()
                        obs = dict(client_obs_id=f'{key}-{i}', effective_at=at)
                        if i % 2:
                            obs.update(type='heart_rate', value=(115 if device['device_id'] in abnormal and i >= 25 else 75+i%5), unit='/min')
                        else:
                            obs.update(type='spo2', value=97+i%2, unit='%')
                        observations.append(obs)
                    payload = dict(batch_id=key, sent_at_device=now.isoformat(), observations=observations)
                    headers = {'Authorization': f"Bearer {device['token']}", 'Idempotency-Key': key}
                    url = f"{a.url.rstrip('/')}/v1/devices/{device['device_id']}/observations:batch"
                    before = time.perf_counter()
                    try:
                        for attempt in range(a.max_retries + 1):
                            attempt_start = time.perf_counter()
                            try:
                                r = await client.post(url, json=payload, headers=headers)
                            finally:
                                elapsed = (time.perf_counter()-attempt_start)*1000
                                attempt_latency.append(elapsed)
                                if attempt == 0:
                                    initial_latency.append(elapsed)
                            counts[r.status_code] += 1
                            if attempt == 0:
                                initial_counts[r.status_code] += 1
                            if r.status_code == 200:
                                results = r.json()['results']
                                expected = {o['client_obs_id'] for o in observations}
                                if len(results) != 50 or {x['client_obs_id'] for x in results} != expected:
                                    raise ValueError('Unexpected observation results')
                                items.update(x.get('status', 'unknown') for x in results)
                                if all(x.get('status') == 'accepted' for x in results):
                                    outcomes['accepted'] += 1
                                    if attempt:
                                        outcomes['recovered'] += 1
                                else:
                                    outcomes['failed'] += 1
                                break
                            if r.status_code != 503 or attempt == a.max_retries:
                                outcomes['failed'] += 1
                                break
                            delay = retry_delay(r.headers.get('Retry-After'))
                            if delay > 30:
                                outcomes['failed'] += 1
                                break
                            await asyncio.sleep(delay + random.random()*0.25)
                    except (httpx.RequestError, ValueError, KeyError, TypeError, AttributeError) as e:
                        errors[type(e).__name__] += 1
                        outcomes['failed'] += 1
                    finally:
                        end = time.perf_counter()
                        latency.append((end-before)*1000)
                        end_to_end.append((end-due)*1000)
                finally:
                    queue.task_done()
        workers = [asyncio.create_task(worker()) for _ in range(a.concurrency)]
        reporter = asyncio.create_task(report())
        interrupted = False
        try:
            for i in range(total):
                due = start + i * interval
                await asyncio.sleep(max(0, due-time.perf_counter()))
                try:
                    queue.put_nowait((devices[i % len(devices)], due))
                    peak_queue = max(peak_queue, queue.qsize())
                except asyncio.QueueFull:
                    dropped += 1
            await queue.join()
        except asyncio.CancelledError:
            interrupted = True
            print('Interrupted: stopping new uploads and draining queued requests.', flush=True)
            await queue.join()
        finally:
            reporter.cancel()
            await asyncio.gather(reporter, return_exceptions=True)
            for _ in workers:
                await queue.put(None)
            await asyncio.gather(*workers)
        duration = time.perf_counter()-start
        progress()
    accepted = items['accepted']
    offered_duration = a.interval * a.cycles
    print(f'Devices: {len(devices)}; scheduled batches: {total}; offered rate: {1/interval:.2f}/s')
    print(f'Elapsed: {duration:.2f}s; accepted readings/s: {accepted/(duration if interrupted else max(duration, offered_duration)):.2f}')
    print(f'HTTP: {dict(counts)}; items: {dict(items)}; errors: {dict(errors)}')
    print(f'Unsent batches (client queue full): {dropped}; peak client queue: {peak_queue}')
    print(f'Initial HTTP: {dict(initial_counts)}; batch outcomes: {dict(outcomes)}')
    for name, values in [('Initial HTTP', initial_latency), ('All HTTP attempts', attempt_latency), ('Batch completion', latency), ('Scheduled-to-completion', end_to_end)]:
        print(f'{name} latency: P50={percentile(values,50):.2f}ms P95={percentile(values,95):.2f}ms P99={percentile(values,99):.2f}ms')
    correct = not interrupted and not dropped and not errors and outcomes['accepted'] == total and not outcomes['failed'] and accepted == total*50
    latency_ok = bool(end_to_end) and percentile(end_to_end,95)<300
    throughput_ok = not interrupted and accepted/max(duration, offered_duration) >= total*50/(offered_duration+0.3)
    print(f"Correctness: {'PASS' if correct else 'FAIL'}; completion P95: {'PASS' if latency_ok else 'FAIL'}; throughput: {'PASS' if throughput_ok else 'FAIL'}")
    passed = correct and latency_ok and throughput_ok
    print('RESULT: INTERRUPTED (partial results)' if interrupted else ('RESULT: PASS' if passed else 'RESULT: FAIL'))
    return passed


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--devices', default='steady-devices.json')
    p.add_argument('--url', default='http://127.0.0.1:8000')
    p.add_argument('--interval', type=float, default=300)
    p.add_argument('--abnormal-percent', type=float, default=0)
    p.add_argument('--cycles', type=int, default=1)
    p.add_argument('--concurrency', type=int, default=40)
    p.add_argument('--max-retries', type=int, default=5)
    a = p.parse_args()
    if not 0 <= a.max_retries <= 10:
        p.error('Max retries must be between 0 and 10')
    if not 0 <= a.abnormal_percent <= 100:
        p.error('Abnormal percent must be between 0 and 100')
    if min(a.interval, a.cycles, a.concurrency) <= 0:
        p.error('Positive interval, cycles and concurrency required')
    raise SystemExit(0 if asyncio.run(run(a)) else 1)


if __name__ == '__main__':
    main()
