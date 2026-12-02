"""Authenticated synthetic clinician burst benchmark; no credentials in output."""
import argparse
import asyncio
from collections import Counter, defaultdict
from contextlib import AsyncExitStack
from datetime import datetime, timedelta
import json
import math
from pathlib import Path
import time
from urllib.parse import urlparse
import httpx


def percentile(values, p):
    return sorted(values)[max(0, math.ceil(len(values)*p)-1)] if values else float('nan')


def report(label, values):
    print(f'{label}: n={len(values)} P50={percentile(values,.5):.2f} P95={percentile(values,.95):.2f} P99={percentile(values,.99):.2f} ms')


async def run(a):
    m = json.loads(Path(a.staff).read_text(encoding='utf-8'))
    people = m['clinicians']
    assert len(people) == len({c['staff_id'] for c in people}) == len({c['patient_id'] for c in people}) == 200
    assert sorted(Counter(c['tenant_id'] for c in people).values()) == [100,100]
    # Alternate tenants so smaller bursts retain balanced tenant coverage.
    tenants = sorted({c['tenant_id'] for c in people})
    groups = [[c for c in people if c['tenant_id'] == tenant] for tenant in tenants]
    if a.concurrency != 200:
        people = [c for pair in zip(*groups) for c in pair][:a.concurrency]
    start,end = (datetime.fromisoformat(m[k]) for k in ('history_start','history_end'))
    assert end-start == timedelta(days=7) and start.utcoffset() == end.utcoffset() == timedelta(0)
    # Daily endpoint selects bucket starts, so include the partial first UTC day.
    day_start = start.replace(hour=0,minute=0,second=0,microsecond=0)
    day_count = math.ceil((end-day_start)/timedelta(days=1))
    all_ok = True
    async with AsyncExitStack() as stack:
        async def make_client(limit):
            return await stack.enter_async_context(httpx.AsyncClient(
                base_url=a.url, timeout=30,
                limits=httpx.Limits(max_connections=limit, max_keepalive_connections=limit),
                trust_env=False))
        if a.client_mode == 'shared':
            shared = await make_client(200)
            clients = {c['staff_id']: shared for c in people}
        else:
            clients = {c['staff_id']: await make_client(1) for c in people}
        print(f'Client mode: {a.client_mode}; clients={len(set(clients.values()))}', flush=True)
        for kind in ('hour','day','alerts'):
            statuses=Counter(); initial=Counter(); errors=Counter(); timings=defaultdict(list)
            async def request(c, gate):
                client = clients[c['staff_id']]
                path=f"/v1/patients/{c['patient_id']}"
                params={} if kind=='alerts' else dict(granularity=kind,start=(start if kind=='hour' else day_start).isoformat(),end=end.isoformat(),limit=500)
                await gate.wait()
                begun=time.perf_counter()
                for attempt in range(a.retries+1):
                    events = {}
                    async def trace(name, info):
                        # Never retain trace info: it can contain request headers.
                        events.setdefault(name, []).append(time.perf_counter())
                    t=time.perf_counter()
                    try:
                        r=await client.get(path+('/alerts' if kind=='alerts' else '/rollups'),params=params,headers={'Authorization':'Bearer '+c['token']},extensions={'trace':trace})
                    except httpx.HTTPError as exc:
                        errors[type(exc).__name__]+=1; return
                    elapsed=(time.perf_counter()-t)*1000
                    group = 'ok' if r.status_code == 200 else str(r.status_code)
                    cycle_status[r.status_code] += 1
                    def duration(prefix):
                        starts = events.get(prefix+'.started', [])
                        ends = events.get(prefix+'.complete', [])
                        if starts and len(starts) == len(ends):
                            return sum(e-b for b,e in zip(starts,ends))*1000
                    connected = bool(events.get('connection.connect_tcp.started'))
                    connection_counts[(group, 'tcp_open' if connected else 'no_tcp_open')] += 1
                    measured = 0
                    for label, prefix in (
                        ('tcp', 'connection.connect_tcp'),
                        ('send_headers', 'http11.send_request_headers'),
                        ('send_body', 'http11.send_request_body'),
                        ('wait_headers', 'http11.receive_response_headers'),
                        ('receive_body', 'http11.receive_response_body'),
                        ('response_close', 'http11.response_closed'),
                    ):
                        ms = duration(prefix)
                        if ms is not None:
                            diagnostics[group+' '+label].append(ms)
                            measured += ms
                    diagnostics[group+' http_total'].append(elapsed)
                    diagnostics[group+' untraced'].append(max(0,elapsed-measured))
                    statuses[r.status_code]+=1
                    if attempt==0:
                        initial[r.status_code]+=1; timings['initial'].append(elapsed)
                    if r.status_code==503 and attempt<a.retries:
                        try: delay=max(1,float(r.headers['Retry-After']))
                        except (KeyError,ValueError): errors['invalid_retry_after']+=1; return
                        await asyncio.sleep(delay+(int(c['staff_id'][-4:],16)%1000)/1000)
                        continue
                    if r.status_code!=200:
                        errors[f'HTTP_{r.status_code}']+=1; return
                    timings['successful_http'].append(elapsed)
                    parse_start=time.perf_counter()
                    try:
                        data=r.json()
                        if kind=='alerts':
                            assert isinstance(data['alerts'],list)
                            assert len({x['id'] for x in data['alerts']})==len(data['alerts'])
                        else:
                            assert data['patient_id']==c['patient_id'] and data['granularity']==kind
                            rows=data['aggregates']; keys={(x['type'],datetime.fromisoformat(x['bucket_start'])) for x in rows}
                            base=start if kind=='hour' else day_start
                            step=timedelta(hours=1) if kind=='hour' else timedelta(days=1)
                            expected={(metric,base+i*step) for metric in ('heart_rate','spo2') for i in range(168 if kind=='hour' else day_count)}
                            assert len(keys)==len(rows) and expected<=keys
                            assert all(x['count']>0 for x in rows)
                    except (ValueError,KeyError,TypeError,AssertionError):
                        errors['invalid_response']+=1; return
                    finished=time.perf_counter()
                    diagnostics['ok json_and_validation'].append((finished-parse_start)*1000)
                    timings['completion'].append((finished-begun)*1000); return
            diagnostics=defaultdict(list)
            connection_counts=Counter()
            for cycle in range(a.cycles):
                cycle_status=Counter()
                offset=len(timings['completion'])
                before=connection_counts.copy()
                gate=asyncio.Event(); tasks=[asyncio.create_task(request(c,gate)) for c in people]
                await asyncio.sleep(0); gate.set(); await asyncio.gather(*tasks)
                print(f'{kind} cycle {cycle+1}: statuses={dict(cycle_status)} connections={dict(connection_counts-before)}',flush=True)
                report('cycle completion',timings['completion'][offset:])
            print(f'\n{kind}: initial={dict(initial)} all_attempts={dict(statuses)} errors={dict(errors)}',flush=True)
            for label in ('initial','successful_http','completion'): report(label,timings[label])
            print('Trace timings by HTTP status (milliseconds):',flush=True)
            for label, values in sorted(diagnostics.items()): report(label,values)
            correct=len(timings['completion'])==len(people)*a.cycles and not errors
            target=correct and percentile(timings['completion'],.95)<500
            print(f'Correctness: {"PASS" if correct else "FAIL"}; completion P95 target: {"PASS" if target else "FAIL"}',flush=True)
            all_ok &= target
    return all_ok


def main():
    p=argparse.ArgumentParser(); p.add_argument('--staff',default='steady-staff.json'); p.add_argument('--url',default='http://127.0.0.1:8000'); p.add_argument('--concurrency',type=int,default=200,choices=range(1,201),metavar='1-200'); p.add_argument('--cycles',type=int,default=1); p.add_argument('--retries',type=int,default=10); p.add_argument('--client-mode',choices=('shared','independent'),default='shared'); a=p.parse_args()
    if urlparse(a.url).hostname not in ('127.0.0.1','localhost','::1') or a.cycles<1 or a.retries<0: p.error('Local API and valid cycle/retry counts required')
    print(f'{a.concurrency} concurrent clinicians per endpoint; retries included in completion latency',flush=True)
    raise SystemExit(0 if asyncio.run(run(a)) else 1)


if __name__=='__main__': main()
