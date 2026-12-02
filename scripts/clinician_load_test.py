"""Authenticated synthetic clinician burst benchmark; no credentials in output."""
import argparse
import asyncio
from collections import Counter, defaultdict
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
    async with httpx.AsyncClient(base_url=a.url, timeout=30, limits=httpx.Limits(max_connections=200,max_keepalive_connections=200),trust_env=False) as client:
        for kind in ('hour','day','alerts'):
            statuses=Counter(); initial=Counter(); errors=Counter(); timings=defaultdict(list)
            async def request(c, gate):
                path=f"/v1/patients/{c['patient_id']}"
                params={} if kind=='alerts' else dict(granularity=kind,start=(start if kind=='hour' else day_start).isoformat(),end=end.isoformat(),limit=500)
                await gate.wait()
                begun=time.perf_counter()
                for attempt in range(a.retries+1):
                    t=time.perf_counter()
                    try:
                        r=await client.get(path+('/alerts' if kind=='alerts' else '/rollups'),params=params,headers={'Authorization':'Bearer '+c['token']})
                    except httpx.HTTPError as exc:
                        errors[type(exc).__name__]+=1; return
                    elapsed=(time.perf_counter()-t)*1000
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
                    timings['completion'].append((time.perf_counter()-begun)*1000); return
            for cycle in range(a.cycles):
                gate=asyncio.Event(); tasks=[asyncio.create_task(request(c,gate)) for c in people]
                await asyncio.sleep(0); gate.set(); await asyncio.gather(*tasks)
            print(f'\n{kind}: initial={dict(initial)} all_attempts={dict(statuses)} errors={dict(errors)}',flush=True)
            for label in ('initial','successful_http','completion'): report(label,timings[label])
            correct=len(timings['completion'])==len(people)*a.cycles and not errors
            target=correct and percentile(timings['completion'],.95)<500
            print(f'Correctness: {"PASS" if correct else "FAIL"}; completion P95 target: {"PASS" if target else "FAIL"}',flush=True)
            all_ok &= target
    return all_ok


def main():
    p=argparse.ArgumentParser(); p.add_argument('--staff',default='steady-staff.json'); p.add_argument('--url',default='http://127.0.0.1:8000'); p.add_argument('--concurrency',type=int,default=200,choices=range(1,201),metavar='1-200'); p.add_argument('--cycles',type=int,default=1); p.add_argument('--retries',type=int,default=10); a=p.parse_args()
    if urlparse(a.url).hostname not in ('127.0.0.1','localhost','::1') or a.cycles<1 or a.retries<0: p.error('Local API and valid cycle/retry counts required')
    print(f'{a.concurrency} concurrent clinicians per endpoint; retries included in completion latency',flush=True)
    raise SystemExit(0 if asyncio.run(run(a)) else 1)


if __name__=='__main__': main()
