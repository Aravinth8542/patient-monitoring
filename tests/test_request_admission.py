import asyncio
import pytest
from app.admission import RequestAdmission


DEVICE = '/v1/devices/device/observations:batch'
STAFF = '/v1/patients/patient/alerts'


def test_admission_reserves_ingestion_capacity():
    async def scenario():
        release = asyncio.Event()
        entered = asyncio.Queue()
        async def downstream(scope, receive, send):
            await entered.put(scope['path'])
            await release.wait()
            await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        gate = RequestAdmission(downstream, capacity=4)
        async def request(path, method):
            messages = []
            async def send(message):
                messages.append(message)
            async def receive():
                raise AssertionError('unexpected receive')
            await gate({'type': 'http', 'path': path, 'method': method}, receive, send)
            return messages[0]
        tasks = []
        for path, method in [(STAFF, 'GET')]*2 + [(DEVICE, 'POST')]*2:
            tasks.append(asyncio.create_task(request(path, method)))
            await asyncio.wait_for(entered.get(), 1)
            if len(tasks) == 2:
                rejected = await request(STAFF, 'GET')
                assert rejected['status'] == 503
                assert (b'retry-after', b'1') in rejected['headers']
        assert (await request(DEVICE, 'POST'))['status'] == 503
        release.set()
        assert all(r['status'] == 200 for r in await asyncio.gather(*tasks))
        assert (await request(STAFF, 'GET'))['status'] == 200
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
