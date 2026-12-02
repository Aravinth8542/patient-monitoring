import asyncio
import pytest
from app.admission import RequestAdmission

DEVICE = '/v1/devices/device/observations:batch'
STAFF = '/v1/patients/patient/alerts'


async def request(gate, path=STAFF, method='GET'):
    messages = []
    async def send(message):
        messages.append(message)
    async def receive():
        raise AssertionError('unexpected receive')
    await gate({'type': 'http', 'path': path, 'method': method}, receive, send)
    return messages[0]


async def ok(send):
    await send({'type': 'http.response.start', 'status': 200, 'headers': []})


def test_admission_reserves_ingestion_capacity():
    async def scenario():
        release = asyncio.Event()
        entered = asyncio.Queue()
        async def downstream(scope, receive, send):
            await entered.put(scope['path'])
            await release.wait()
            await ok(send)
        gate = RequestAdmission(downstream, capacity=4, wait_timeout=0)
        tasks = []
        for path, method in [(STAFF, 'GET')]*2 + [(DEVICE, 'POST')]*2:
            tasks.append(asyncio.create_task(request(gate, path, method)))
            await asyncio.wait_for(entered.get(), 1)
            if len(tasks) == 2:
                rejected = await request(gate)
                assert rejected['status'] == 503
                assert (b'retry-after', b'1') in rejected['headers']
        assert (await request(gate, DEVICE, 'POST'))['status'] == 503
        release.set()
        assert all(r['status'] == 200 for r in await asyncio.gather(*tasks))
        assert (await request(gate))['status'] == 200
        assert gate.active == gate.other == 0
    asyncio.run(scenario())


@pytest.mark.parametrize('error', [RuntimeError, asyncio.CancelledError])
def test_admission_releases_slot_on_failure(error):
    async def scenario():
        async def downstream(scope, receive, send):
            raise error()
        gate = RequestAdmission(downstream, capacity=2)
        with pytest.raises(error):
            await gate({'type': 'http', 'path': STAFF, 'method': 'GET'}, None, None)
        assert gate.active == gate.other == 0
    asyncio.run(scenario())


def test_waiting_fifo_limit_and_ingestion_reservation():
    async def scenario():
        entered = asyncio.Queue()
        releases = {p: asyncio.Event() for p in (STAFF, STAFF+'1', STAFF+'2', DEVICE)}
        async def downstream(scope, receive, send):
            p = scope['path']
            await entered.put(p)
            await releases[p].wait()
            await ok(send)
        gate = RequestAdmission(downstream, 2, max_waiting=2, wait_timeout=2)
        first = asyncio.create_task(request(gate))
        assert await asyncio.wait_for(entered.get(), 1) == STAFF
        second = asyncio.create_task(request(gate, STAFF+'1'))
        third = asyncio.create_task(request(gate, STAFF+'2'))
        await asyncio.sleep(0)
        assert len(gate.waiters) == 2 and gate.active == 1
        assert (await request(gate, STAFF+'3'))['status'] == 503
        device = asyncio.create_task(request(gate, DEVICE, 'POST'))
        assert await asyncio.wait_for(entered.get(), 1) == DEVICE
        assert (await request(gate, DEVICE, 'POST'))['status'] == 503
        releases[STAFF].set()
        assert await asyncio.wait_for(entered.get(), 1) == STAFF+'1'
        releases[STAFF+'1'].set()
        assert await asyncio.wait_for(entered.get(), 1) == STAFF+'2'
        releases[STAFF+'2'].set()
        releases[DEVICE].set()
        assert all(r['status'] == 200 for r in await asyncio.gather(first, second, third, device))
        assert not gate.waiters and gate.active == gate.other == 0
    asyncio.run(scenario())


def test_wait_timeout_and_cancellation():
    async def scenario():
        release = asyncio.Event()
        async def downstream(scope, receive, send):
            await release.wait()
            await ok(send)
        gate = RequestAdmission(downstream, 2, max_waiting=2, wait_timeout=.05)
        first = asyncio.create_task(request(gate))
        await asyncio.sleep(0)
        cancelled = asyncio.create_task(request(gate))
        await asyncio.sleep(0)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert not gate.waiters and gate.active == 1
        rejected = await request(gate)
        assert rejected['status'] == 503
        assert (b'retry-after', b'1') in rejected['headers']
        assert not gate.waiters and gate.active == 1
        release.set()
        assert (await first)['status'] == 200
        assert (await request(gate))['status'] == 200
        assert gate.active == gate.other == 0
    asyncio.run(scenario())
