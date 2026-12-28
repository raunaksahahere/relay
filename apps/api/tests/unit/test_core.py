from decimal import Decimal

import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError

from app.core.config import Settings
from app.core.errors import RelayError
from app.core.money import Price, micro_to_usd, usd_to_micro
from app.core.tokens import estimate_text
from app.providers.base import ErrorClass, ProviderError
from app.resilience.retry import Backoff, breaker_outcome, can_fall_back, can_retry_same
from app.schemas.chat import parse_chat_request
from app.security.crypto import Secrets
from app.security.outbound import validate_base_url
from app.security.redaction import redact, redact_text

BASE = {
    "internal_key": "i" * 32,
    "database_url": "postgresql+asyncpg://x/y", "redis_url": "redis://x",
    "secret_key": "s" * 32, "encryption_keys": Fernet.generate_key().decode(),
}  # fmt: skip


def settings(**kw) -> Settings:
    return Settings(_env_file=None, **{**BASE, **kw})


def test_cost_is_integer_and_rounds_up():
    price = Price(1, 100_000, 500_000)  # $0.10 / $0.50 per million
    assert price.cost(1_000_000, 1_000_000) == 600_000
    assert price.cost(1, 0) == 1  # a tenth of a microdollar still counts
    assert price.cost(0, 0) == 0


def test_long_context_tier_applies_above_the_threshold():
    price = Price(1, 100, 200, 100_000, 500, 1000)
    assert price.cost(100_000, 10_000) == -(-(100_000 * 100 + 10_000 * 200) // 1_000_000)
    assert price.cost(100_001, 10_000) == -(-(100_001 * 500 + 10_000 * 1000) // 1_000_000)


def test_usd_conversion_is_exact():
    assert micro_to_usd(1_234_567) == "1.234567"
    assert usd_to_micro(Decimal("0.1")) == 100_000 and usd_to_micro("10000000") == 10**13


def test_token_estimate_does_not_undercount_unicode():
    assert estimate_text("日本語のテキスト") >= len("日本語のテキスト")


def error(kind, executed=False, retry_after=None):
    return ProviderError(kind, "x", may_have_executed=executed, retry_after=retry_after)


def test_retry_rules():
    assert can_retry_same(error(ErrorClass.INTERNAL))
    assert can_retry_same(error(ErrorClass.RATE_LIMITED))
    assert not can_retry_same(error(ErrorClass.TIMEOUT, executed=True))
    assert not can_retry_same(error(ErrorClass.INVALID_CREDENTIALS))
    assert can_fall_back(error(ErrorClass.INVALID_CREDENTIALS), False)
    assert can_fall_back(error(ErrorClass.TIMEOUT, executed=True), True)
    assert not can_fall_back(error(ErrorClass.TIMEOUT, executed=True), False)
    assert not can_fall_back(error(ErrorClass.CONTENT_POLICY), True)
    assert breaker_outcome(error(ErrorClass.RATE_LIMITED)) == "neutral"
    assert breaker_outcome(error(ErrorClass.TIMEOUT)) == "failure"


def test_backoff():
    b = Backoff(100, 400, 2000)
    for i, cap in enumerate((100, 200, 400, 400)):
        assert all(0 <= b.delay_ms(i, error(ErrorClass.INTERNAL)) <= cap for _ in range(100))
    assert b.delay_ms(0, error(ErrorClass.RATE_LIMITED, retry_after=1)) >= 1000
    assert b.delay_ms(0, error(ErrorClass.RATE_LIMITED, retry_after=5)) is None


def test_redaction():
    text = redact_text("key sk-abc123def456 Bearer abc.def relay_sk_0a_b postgres://u:pw@h/db")
    for secret in ("abc123", "abc.def", "0a_b", "pw@"):
        assert secret not in text
    assert redact({"Authorization": "x", "messages": ["hi"], "ok": 1}) == {
        "Authorization": "[redacted]", "messages": "[redacted]", "ok": 1}  # fmt: skip


@pytest.mark.parametrize(
    "url",
    ["https://evil.example", "http://api.openai.com", "https://u:p@api.openai.com",
     "https://api.openai.com@evil.example", "https://api.openai.com?x=1", "file:///etc/passwd",
     "https://169.254.169.254", "http://[::1]"],
)  # fmt: skip
def test_ssrf_guard(url):
    with pytest.raises(RelayError):
        validate_base_url(url, "openai", settings())


def test_ssrf_guard_accepts_the_vendor():
    assert (
        validate_base_url("https://api.openai.com/", "openai", settings())
        == "https://api.openai.com"
    )


def test_production_refuses_demo_sign_in():
    safe = {"environment": "production", "cookie_secure": True, "metrics_token": "m" * 32}
    assert settings(**safe)
    with pytest.raises(ValueError, match="RELAY_DEMO_MODE"):
        settings(**safe, demo_mode=True)


def test_production_refuses_unsafe_settings():
    with pytest.raises(ValidationError):
        settings(environment="production", cookie_secure=False)
    with pytest.raises(ValidationError):
        settings(secret_key="short")


def test_encryption_key_rotation():
    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    cipher = Secrets(settings(encryption_keys=old)).encrypt("credential")
    assert "credential" not in cipher
    assert Secrets(settings(encryption_keys=f"{new},{old}")).decrypt(cipher) == "credential"


@pytest.mark.parametrize(
    "body",
    [
        [], "x", {}, {"model": "m"}, {"model": "m", "messages": "hi"},
        {"model": "m", "messages": [{"role": "tool", "content": "x"}]},
        {"model": "m", "messages": [{"role": "user", "content": None}]},
        {"model": "m", "messages": [{"role": "user", "content": [{"type": "input_audio"}]}]},
        {"model": "m", "messages": [{"role": "user", "content": "x"}], "stop": ["a"] * 9},
        {"model": "m", "messages": [{"role": "user", "content": "x"}], "temperature": "NaN"},
    ],
)  # fmt: skip
def test_malformed_requests_are_client_errors(body):
    with pytest.raises(RelayError) as e:
        parse_chat_request(body)
    assert e.value.status == 400


def test_keys_must_be_present_and_separate():
    with pytest.raises(ValueError, match="RELAY_INTERNAL_KEY"):
        settings(internal_key="")
    assert settings(internal_key="", gateway_engine="python")
    shared = BASE["secret_key"]
    for name in ("internal_key", "session_secret"):
        with pytest.raises(ValueError, match="must differ"):
            settings(**{name: shared})


def test_giving_sessions_their_own_key_signs_nobody_out():
    keys = {"encryption_keys": Fernet.generate_key().decode()}
    before, after = Secrets(settings(**keys)), Secrets(settings(**keys, session_secret="t" * 32))
    for purpose in ("session", "invitation", "csrf"):
        assert before.digest(purpose, "t") in after.accepted(purpose, "t")
        assert before.digest(purpose, "t") != after.digest(purpose, "t")
        assert after.verify(purpose, "t", before.digest(purpose, "t"))
    # API keys keep the key that the gateway shares.
    assert before.digest("api_key", "k") == after.digest("api_key", "k")
