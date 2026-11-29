import logging

import pytest

from insights.config import Settings
from insights.web.security import (
    MINIMUM_KEY_LENGTH,
    SecurityConfigurationError,
    check_security_settings,
    keys_match,
)

VALID_KEY = "k" * MINIMUM_KEY_LENGTH


def make_settings(**values):
    return Settings(_env_file=None, **values)


def test_a_key_of_the_minimum_length_is_accepted():
    check_security_settings(make_settings(api_key=VALID_KEY))


def test_a_missing_key_is_refused_by_default():
    with pytest.raises(SecurityConfigurationError, match="INSIGHTS_API_KEY is not set"):
        check_security_settings(make_settings())


def test_a_missing_key_is_allowed_for_a_demo_with_a_warning(caplog):
    with caplog.at_level(logging.WARNING):
        check_security_settings(make_settings(allow_no_auth=True))

    assert "authentication is off" in caplog.text


def test_a_short_key_is_refused_even_when_no_auth_is_allowed():
    settings = make_settings(api_key="k" * (MINIMUM_KEY_LENGTH - 1), allow_no_auth=True)

    with pytest.raises(SecurityConfigurationError, match="at least 32 characters"):
        check_security_settings(settings)


def test_the_error_message_never_contains_the_key():
    short_key = "secret-value"

    with pytest.raises(SecurityConfigurationError) as raised:
        check_security_settings(make_settings(api_key=short_key))

    assert short_key not in str(raised.value)


def test_keys_match_only_for_the_same_key():
    assert keys_match(VALID_KEY, VALID_KEY)
    assert not keys_match(VALID_KEY[:-1] + "x", VALID_KEY)
    assert not keys_match(VALID_KEY[:-1], VALID_KEY)
    assert not keys_match("", VALID_KEY)


def test_keys_match_handles_characters_outside_ascii():
    assert not keys_match("ключ" * 8, VALID_KEY)
    assert keys_match("ключ" * 8, "ключ" * 8)
