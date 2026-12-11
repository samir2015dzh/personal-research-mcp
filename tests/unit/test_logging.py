import logging

from app.utils.logging import RedactingFilter, redact


def test_redact_patterns():
    assert "abc123" not in redact("Authorization: Bearer abc123")
    assert "prm_[REDACTED]" in redact("token=prm_AAAAbbbbCCCCdddd")
    assert "xyz" not in redact('{"authorization": "xyz"}')
    assert redact("nothing secret here") == "nothing secret here"


def test_filter_rewrites_record():
    record = logging.LogRecord("t", logging.INFO, __file__, 1, "got %s", ("Bearer prm_secretsecret",), None)
    RedactingFilter().filter(record)
    assert "secretsecret" not in record.getMessage()
