from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.money import format_cents, to_cents, to_micro_dollar_down, to_spend
from app.security import (
    LoginRateLimiter,
    generate_api_token,
    hash_password,
    hash_token,
    validate_password_policy,
    verify_password,
)


def test_to_micro_dollar_down_truncates():
    assert to_micro_dollar_down(Decimal("1.23456789")) == Decimal("1.234567")
    assert to_micro_dollar_down(Decimal("0.0147009")) == Decimal("0.014700")
    assert to_micro_dollar_down(0.0060999999999999995) == Decimal("0.006099")


def test_to_cents_and_spend():
    assert to_cents(Decimal("12.345")) == Decimal("12.35")
    assert format_cents(Decimal("5")) == "5.00"
    assert to_spend(Decimal("0.0061")) == Decimal("0.00610000")


def test_password_hashing_and_policy():
    pw = "SuperSecretPassphrase99"
    hashed = hash_password(pw)
    assert hashed != pw
    assert verify_password(hashed, pw) is True
    assert verify_password(hashed, "wrong-password") is False

    with pytest.raises(ValueError):
        validate_password_policy("short")
    with pytest.raises(ValueError):
        validate_password_policy("password123")


def test_api_token_format():
    plaintext, token_hash, prefix = generate_api_token()
    assert plaintext.startswith("aim_")
    assert hash_token(plaintext) == token_hash
    assert prefix == plaintext[:12]


def test_login_rate_limiter_exponential_backoff():
    limiter = LoginRateLimiter(base_seconds=2, max_seconds=60, free_attempts=2)
    t0 = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)

    assert limiter.check_allowed("1.2.3.4", "a@b.com", t0) == 0
    assert limiter.record_failure("1.2.3.4", "a@b.com", t0) == 0
    assert limiter.record_failure("1.2.3.4", "a@b.com", t0) == 0
    assert limiter.record_failure("1.2.3.4", "a@b.com", t0) == 2
    assert limiter.check_allowed("1.2.3.4", "a@b.com", t0 + timedelta(seconds=1)) >= 1
    assert limiter.check_allowed("9.9.9.9", "a@b.com", t0) == 0  # different IP not locked
    assert limiter.check_allowed("1.2.3.4", "a@b.com", t0 + timedelta(seconds=3)) == 0
    assert limiter.record_failure("1.2.3.4", "a@b.com", t0 + timedelta(seconds=3)) == 4
    limiter.reset("1.2.3.4", "a@b.com")
    assert limiter.check_allowed("1.2.3.4", "a@b.com", t0 + timedelta(seconds=3)) == 0
