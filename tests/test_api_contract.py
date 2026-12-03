import base64
import json
import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from app.main import app
from app.config import settings
from app.schemas.observation import BatchInput, MAX_BATCH_SIZE
from app.routers.fhir import _encode_cursor, _decode_cursor


def test_ingestion_openapi_contract():
    spec = app.openapi()
    schemas = spec['components']['schemas']
    items = schemas['BatchInput']['properties']['observations']
    assert items['maxItems'] == MAX_BATCH_SIZE
    assert len(items['items']['oneOf']) == 6
    for ref in items['items']['oneOf']:
        assert ref['$ref'].split('/')[-1] in schemas
    response = spec['paths']['/v1/devices/{device_id}/observations:batch']['post']['responses']['200']
    assert response['content']['application/json']['schema']['$ref'].endswith('/BatchOutput')


@pytest.mark.parametrize('size', [0, MAX_BATCH_SIZE + 1])
def test_batch_size_rejected(size):
    with pytest.raises(ValidationError):
        BatchInput(batch_id='b', sent_at_device='2026-11-19T10:00:00Z', observations=[None]*size)


def test_partial_validation_preserved():
    batch = BatchInput(batch_id='b', sent_at_device='2026-11-19T10:00:00Z', observations=[None]*MAX_BATCH_SIZE)
    assert len(batch.observations) == MAX_BATCH_SIZE


@pytest.mark.parametrize('change', ['payload', 'tag', 'unsigned', 'wrong_key'])
def test_cursor_tampering_rejected(monkeypatch, change):
    monkeypatch.setattr(settings, 'fhir_cursor_secret', 'a'*64)
    cursor = _encode_cursor({'v': 1, 'snapshot': 'original'})
    assert _decode_cursor(cursor)['snapshot'] == 'original'
    encoded, tag = cursor.split('.')
    if change == 'payload':
        encoded = base64.urlsafe_b64encode(json.dumps({'v': 1, 'snapshot': 'changed'}).encode()).decode().rstrip('=')
    elif change == 'tag':
        tag = ('0' if tag[0] != '0' else '1') + tag[1:]
    elif change == 'wrong_key':
        monkeypatch.setattr(settings, 'fhir_cursor_secret', 'b'*64)
    with pytest.raises(HTTPException) as exc:
        _decode_cursor(encoded if change == 'unsigned' else encoded + '.' + tag)
    assert exc.value.status_code == 422
