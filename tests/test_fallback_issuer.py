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
async def test_last_real_failure_is_reported_when_every_issuer_fails():
    chain = FallbackIssuer([issuer(error=SessionError("SDK_TIMEOUT")), issuer(error=SessionError("SDK_COOKIE"))])
    with pytest.raises(SessionError) as raised:
        await chain.issue("seed")
    assert raised.value.code == "SDK_COOKIE"


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable", sorted(FallbackIssuer.UNAVAILABLE_CODES))
async def test_a_missing_fallback_browser_never_hides_the_real_failure(unavailable):
    # In-app timed out (retryable); Chrome is simply not installed. Report the timeout.
    chain = FallbackIssuer([issuer(error=SessionError("SDK_TIMEOUT")), issuer(error=SessionError(unavailable))])
    with pytest.raises(SessionError) as raised:
        await chain.issue("seed")
    assert raised.value.code == "SDK_TIMEOUT"


@pytest.mark.asyncio
async def test_rejected_proof_moves_that_issuer_back_but_keeps_it():
    first, second = issuer("seed-a"), issuer("seed-b")
    chain = FallbackIssuer([first, second])
    await chain.issue("seed")
    chain.proof_rejected()  # Twitch refused the in-app proof: start with Chrome next.
    assert await chain.issue("seed") == "seed-b"
    first.issue.assert_awaited_once()
    chain.proof_rejected()  # Chrome refused too: back to in-app first.
    assert await chain.issue("seed") == "seed-a"


@pytest.mark.asyncio
async def test_rejected_in_app_issuer_still_works_when_chrome_is_missing():
    in_app, chrome = issuer("seed-a"), issuer(error=SessionError("BROWSER_START"))
    chain = FallbackIssuer([in_app, chrome])
    await chain.issue("seed")
    chain.proof_rejected()
    for _ in range(3):  # Never stuck on the browser that is not installed.
        assert await chain.issue("seed") == "seed-a"
    assert chain.order == [0, 1]  # The missing browser moved back behind the working one.


@pytest.mark.asyncio
async def test_failing_issuer_is_tried_after_the_working_one_next_time():
    first, second = issuer(error=SessionError("SDK_TIMEOUT")), issuer("seed-b")
    chain = FallbackIssuer([first, second])
    assert await chain.issue("seed") == "seed-b"
    assert await chain.issue("seed") == "seed-b"
    first.issue.assert_awaited_once()  # The slow path is not paid on every renewal.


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
