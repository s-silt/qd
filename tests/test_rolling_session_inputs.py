"""Wire-format and failure contracts for rolling sessions."""

import pytest

from libs.rolling_session import SingleflightAuthCoordinator, merge_rfc6265_cookies, verify_signed_session_token


def test_each_set_cookie_uses_its_own_response_origin():
    headers = [("sid=one; Path=/", "https://one.example.invalid/a"),
               ["sid=two; Path=/", "https://two.example.invalid/b"]]
    jar = merge_rfc6265_cookies([], headers, request_url="https://fallback.example.invalid/", now=2000)
    assert sorted((c["domain"], c["value"]) for c in jar) == [
        ("one.example.invalid", "one"), ("two.example.invalid", "two"),
    ]


@pytest.mark.parametrize("value", [None, 42, b"invalid", "missing-separator"])
def test_invalid_token_types_return_no_claims(value):
    assert verify_signed_session_token(value, expected_purpose="recover", secret="unit-test") is None


async def test_unconsumed_token_without_a_refresh_flow_reports_missing_configuration():
    coordinator = SingleflightAuthCoordinator()
    with pytest.raises(RuntimeError, match="no refresh_flow or relogin_flow"):
        await coordinator.refresh_or_relogin(
            "test-account", {"variables": {"refresh_token": "unused"}}, force=True, now=2000,
        )
    assert not coordinator.is_retired("test-account", "unused")
