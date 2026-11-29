import json
from types import SimpleNamespace

import httpx
import pytest

from arr2wetrakr.wetrakr import WeTrakr, WeTrakrError


@pytest.fixture(autouse=True)
def no_pacing(monkeypatch):
    monkeypatch.setattr("arr2wetrakr.wetrakr.time.sleep", lambda _: None)


@pytest.fixture
def settings():
    return SimpleNamespace(wetrakr_client_id="client")


def tokens():
    return {"access_token": "access", "refresh_token": "refresh", "expires_in": 604800}


def test_device_login_and_private_durable_store(settings, tmp_path):
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path == "/oauth/device/code":
            return httpx.Response(200, json={"device_code": "device", "user_code": "ABC123", "verification_url": "https://wetrakr.com/activate", "interval": 1, "expires_in": 600})
        if len(requests) == 2:
            return httpx.Response(400, json={"error": "authorization_pending"})
        return httpx.Response(200, json=tokens())

    path = tmp_path / "private" / "tokens.json"
    notices = []
    with WeTrakr(settings, path, transport=httpx.MockTransport(handle)) as api:
        api.login(lambda url, code: notices.append((url, code)))
    assert notices == [("https://wetrakr.com/activate", "ABC123")]
    assert json.loads(requests[1].content) == {"code": "device", "client_id": "client"}
    assert path.stat().st_mode & 0o777 == 0o600
    assert json.loads(path.read_text())["refresh_token"] == "refresh"
    with WeTrakr(settings, path, transport=httpx.MockTransport(handle)) as api:
        assert api.token["access_token"] == "access"


def test_refresh_rotation_and_pages(settings, tmp_path):
    path = tmp_path / "tokens"
    path.write_text(json.dumps({"access_token": "old", "refresh_token": "old-refresh", "expires_at": 0}))
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path == "/oauth/token/refresh":
            assert json.loads(request.content) == {"refresh_token": "old-refresh"}
            return httpx.Response(200, json={**tokens(), "refresh_token": "rotated"})
        assert request.headers["authorization"] == "Bearer access"
        page = int(request.url.params.get("page", "1"))
        return httpx.Response(200, json=[{"id": page}], headers={"X-Pagination-Page": str(page), "X-Pagination-Page-Count": "2"})

    with WeTrakr(settings, path, transport=httpx.MockTransport(handle)) as api:
        assert list(api.pages("/sync/library/movies")) == [{"id": 1}, {"id": 2}]
    assert json.loads(path.read_text())["refresh_token"] == "rotated"
    assert len(requests) == 3


def test_compact_cursor(settings, tmp_path):
    path = tmp_path / "tokens"
    path.write_text(json.dumps({**tokens(), "expires_at": 9999999999}))
    def handle(request):
        after = request.url.params.get("after")
        return httpx.Response(200, json=[{"id": 2 if after else 1}], headers={} if after else {"X-Pagination-Next": "cursor"})
    with WeTrakr(settings, path, transport=httpx.MockTransport(handle)) as api:
        assert list(api.pages("/sync/tracking/all/movies", {"compact": True})) == [{"id": 1}, {"id": 2}]


def test_no_write_retry_or_redirect_and_sanitized_error(settings, tmp_path):
    path = tmp_path / "tokens"
    path.write_text(json.dumps({**tokens(), "expires_at": 9999999999}))
    calls = []
    def handle(request):
        calls.append(request)
        return httpx.Response(302, headers={"Location": "https://evil.example"}, text="secret")
    with WeTrakr(settings, path, transport=httpx.MockTransport(handle)) as api:
        with pytest.raises(WeTrakrError) as error:
            api.post("/sync/library", {"x": "secret"})
        assert error.value.status == 302
        assert "secret" not in str(error.value)
        with pytest.raises(WeTrakrError):
            api.get("//evil.example")
    assert len(calls) == 1


def test_no_token_and_quota_is_not_retried(settings, tmp_path):
    path = tmp_path / "tokens"
    calls = []
    def handle(request):
        calls.append(request)
        return httpx.Response(429, json={"error": "QUOTA_EXCEEDED"})
    with (WeTrakr(settings, path, transport=httpx.MockTransport(handle)) as api,
          pytest.raises(WeTrakrError, match="login required")):
        api.get("/sync/library/movies")
    path.write_text(json.dumps({**tokens(), "expires_at": 9999999999}))
    with WeTrakr(settings, path, transport=httpx.MockTransport(handle)) as api:
        with pytest.raises(WeTrakrError) as error:
            api.get("/sync/library/movies")
        assert error.value.status == 429
    assert len(calls) == 1


@pytest.mark.parametrize("error", ["APP_QUOTA_EXCEEDED", {"code": "APP_QUOTA_EXCEEDED"}])
def test_app_quota_429_formats_retry_after(error):
    response = httpx.Response(429, json={"error": error}, headers={"Retry-After": "7500"})
    with pytest.raises(WeTrakrError) as raised:
        WeTrakr._check(response)
    assert raised.value.status == 429
    assert str(raised.value) == (
        "WeTrakr daily app quota exceeded (HTTP 429); resets in ~2h 5m (midnight UTC). "
        "Request a production key on WeTrakr Discord for higher limits."
    )


@pytest.mark.parametrize("code", ["APP_USER_QUOTA_EXCEEDED", "QUOTA_EXCEEDED"])
def test_daily_429_formats_reset_header(code):
    response = httpx.Response(429, json={"error": code}, headers={"RateLimit-Reset": "3900"})
    with pytest.raises(WeTrakrError, match=r"^WeTrakr daily quota exceeded \(HTTP 429\); resets in ~1h 5m\.$"):
        WeTrakr._check(response)


@pytest.mark.parametrize("content", [
    b"untrusted private response",
    b'{"error": {"code": "untrusted private response"}}',
    b'{"error": {"code": ["untrusted private response"]}}',
])
def test_generic_429_does_not_echo_response(settings, tmp_path, content):
    path = tmp_path / "tokens"
    path.write_text(json.dumps({**tokens(), "expires_at": 9999999999}))
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(429, content=content, headers={
            "Retry-After": "untrusted private header",
            "RateLimit-Reset": "65",
        })

    with (WeTrakr(settings, path, transport=httpx.MockTransport(handle)) as api,
          pytest.raises(WeTrakrError) as raised):
        api.get("/account/settings")
    assert raised.value.status == 429
    assert str(raised.value) == "WeTrakr rate limit reached (HTTP 429); retry in ~1m 5s."
    assert len(calls) == 1
