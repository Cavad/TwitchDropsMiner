"""FallbackIssuer: in-app integrity first, Chrome second, and remember rejections."""

from unittest.mock import AsyncMock

import pytest

from src.auth.server_renewal import FallbackIssuer, SDKAcquisition
from src.auth.session_bundle import SessionError


def issuer(result=None, error=None, headless=False):
    mock = AsyncMock()
    mock.issue = AsyncMock(return_value=result, side_effect=error)
    mock.bootstrap = AsyncMock(return_value=result, side_effect=error)
    mock.headless_fallback = headless
    return mock


@pytest.mark.asyncio
async def test_first_working_issuer_wins_and_later_ones_are_not_started():
    first, second = issuer("seed-a"), issuer("seed-b")
    chain = FallbackIssuer([first, second])
    assert await chain.issue("seed", initial=True) == "seed-a"
    first.issue.assert_awaited_once_with("seed", initial=True)
    second.issue.assert_not_awaited()
    assert await chain.bootstrap("token") == "seed-a"


@pytest.mark.asyncio
@pytest.mark.parametrize("code", sorted(FallbackIssuer.FALLBACK_CODES))
async def test_browser_failures_fall_back_to_the_next_issuer(code):
    first, second = issuer(error=SessionError(code)), issuer("seed-b", headless=True)
    chain = FallbackIssuer([first, second])
    assert await chain.bootstrap("token") == "seed-b"
    assert chain.headless_fallback  # Reports the issuer that produced the proof.


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["AUTH", "IDENTITY", "ACCOUNT_MISMATCH", "STALE", "REPLAY"])
async def test_account_or_state_errors_do_not_try_another_browser(code):
    first, second = issuer(error=SessionError(code)), issuer("seed-b")
    with pytest.raises(SessionError) as raised:
        await FallbackIssuer([first, second]).issue("seed")
    assert raised.value.code == code
    second.issue.assert_not_awaited()


@pytest.mark.asyncio
async def test_last_failure_is_reported_when_every_issuer_fails():
    chain = FallbackIssuer([issuer(error=SessionError("SDK_TIMEOUT")), issuer(error=SessionError("BROWSER_START"))])
    with pytest.raises(SessionError) as raised:
        await chain.issue("seed")
    assert raised.value.code == "BROWSER_START"


@pytest.mark.asyncio
async def test_rejected_proof_disables_that_issuer_but_never_the_last_one():
    first, second = issuer("seed-a"), issuer("seed-b")
    chain = FallbackIssuer([first, second])
    await chain.issue("seed")
    chain.proof_rejected()  # Twitch refused the in-app proof.
    assert await chain.issue("seed") == "seed-b"
    chain.proof_rejected()  # The final remaining issuer stays available.
    assert await chain.issue("seed") == "seed-b"


def test_requires_an_issuer():
    with pytest.raises(ValueError):
        FallbackIssuer([])


def test_shared_proof_check_refuses_failed_or_malformed_responses():
    assert SDKAcquisition.proof({"status": 200, "data": {"token": "t", "expiration": 5}}) == {"token": "t", "expiration": 5}
    for bad in (None, {"failure": "sdk_timeout"}, {"status": 403, "data": {}},
                {"status": 200, "data": {"token": "t"}}, {"status": 200, "data": "x"}):
        with pytest.raises(SessionError) as raised:
            SDKAcquisition.proof(bad)
        assert raised.value.code == "SDK_ISSUANCE"
