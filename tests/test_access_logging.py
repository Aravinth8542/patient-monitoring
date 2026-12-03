import logging

from app.access_logging import StripQueryFilter


def test_access_log_query_sanitization():
    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1234", "GET", "/fhir/Observation?code=PRIVATE_MARKER", "1.1", 422), None)
    assert StripQueryFilter().filter(record)
    assert record.getMessage() == '127.0.0.1:1234 - "GET /fhir/Observation HTTP/1.1" 422'
    assert "PRIVATE_MARKER" not in record.getMessage()
    assert StripQueryFilter().filter(record)
    assert record.args[2] == "/fhir/Observation"


def test_access_log_unexpected_record_is_suppressed():
    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, "PRIVATE_MARKER", (), None)
    assert not StripQueryFilter().filter(record)
