"""WeTrakr OAuth and authenticated API client."""

import json
import math
import os
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

_DAILY_QUOTA_CODES = {"APP_QUOTA_EXCEEDED", "APP_USER_QUOTA_EXCEEDED", "QUOTA_EXCEEDED"}


class WeTrakrError(RuntimeError):
    """An API, authentication, or local token storage error."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class WeTrakr:
    """Client restricted to WeTrakr's HTTPS API origin."""

    def __init__(self, settings, token_path, *, transport=None):
        self.client_id = settings.wetrakr_client_id
        self.token_path = Path(token_path)
        self.client = httpx.Client(
            base_url="https://api.wetrakr.com", transport=transport, timeout=30,
            follow_redirects=False, headers={
                "wetrakr-api-key": self.client_id, "wetrakr-api-version": "1",
                "User-Agent": "arr2wetrakr/0.1.0",
            },
        )
        self.token = None
        self._last_get = 0.0
        self._last_write = 0.0
        try:
            if self.token_path.exists():
                self.token = json.loads(self.token_path.read_text(encoding="utf-8"))
                self._validate_token(self.token)
        except (OSError, ValueError, TypeError):
            self.client.close()
            raise WeTrakrError("Cannot read WeTrakr token store") from None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.client.close()

    @staticmethod
    def _validate_token(token):
        if not isinstance(token, dict) or not all(
            isinstance(token.get(key), str) and token[key]
            for key in ("access_token", "refresh_token")
        ):
            raise ValueError("Invalid token")
        if "expires_at" in token and (
            not isinstance(token["expires_at"], (int, float))
            or not math.isfinite(token["expires_at"])
        ):
            raise ValueError("Invalid expiry")

    def _save_token(self, value):
        try:
            self._validate_token(value)
            expires_in = value.get("expires_in")
            if not isinstance(expires_in, (int, float)) or not math.isfinite(expires_in) or expires_in <= 0:
                raise ValueError("Invalid expiry")
            token = {"access_token": value["access_token"], "refresh_token": value["refresh_token"],
                     "expires_at": time.time() + expires_in}
            self.token_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd, name = tempfile.mkstemp(prefix=".wetrakr-", dir=self.token_path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as out:
                    json.dump(token, out)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(name, self.token_path)
                directory = os.open(self.token_path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                if os.path.exists(name):
                    os.unlink(name)
            self.token = token
        except (OSError, ValueError, TypeError):
            raise WeTrakrError("Cannot save WeTrakr tokens") from None

    def _request(self, method, path, *, params=None, payload=None, authenticated=False):
        parsed = urlsplit(path)
        if not path.startswith("/") or path.startswith("//") or parsed.scheme or parsed.netloc or parsed.query or parsed.fragment or "\\" in path:
            raise WeTrakrError("Invalid WeTrakr API path")
        headers = {}
        if authenticated:
            if not self.token:
                raise WeTrakrError("WeTrakr login required")
            if self.token.get("expires_at", 0) <= time.time() + 60:
                self._refresh()
            headers["Authorization"] = "Bearer " + self.token["access_token"]
        # Stay below the free-tier GET (200/min) and write/OAuth (60/min) limits.
        is_get = method.upper() == "GET"
        interval = 0.35 if is_get else 1.05
        last = self._last_get if is_get else self._last_write
        delay = interval - (time.monotonic() - last)
        if delay > 0:
            time.sleep(delay)
        now = time.monotonic()
        if is_get:
            self._last_get = now
        else:
            self._last_write = now
        try:
            return self.client.request(method, path, params=params, json=payload, headers=headers)
        except httpx.HTTPError:
            raise WeTrakrError("WeTrakr request failed") from None

    @staticmethod
    def _body(response):
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            raise WeTrakrError("Invalid WeTrakr response", response.status_code) from None

    @staticmethod
    def _rate_limit_code(response):
        try:
            body = response.json()
        except ValueError:
            return None
        error = body.get("error") if isinstance(body, dict) else None
        if isinstance(error, dict):
            error = error.get("code")
        return error if isinstance(error, str) else None

    @staticmethod
    def _rate_limit_delay(response, *, daily=False):
        headers = ("Retry-After", "X-Quota-Reset", "RateLimit-Reset") if daily else (
            "Retry-After", "RateLimit-Reset",
        )
        for name in headers:
            try:
                delay = float(response.headers.get(name, ""))
            except ValueError:
                continue
            if math.isfinite(delay) and delay >= 0:
                return delay
        return None

    @staticmethod
    def _check(response):
        if response.status_code == 429:
            code = WeTrakr._rate_limit_code(response)
            daily = code in _DAILY_QUOTA_CODES
            delay = WeTrakr._rate_limit_delay(response, daily=daily)
            if daily:
                if delay is None:
                    delay = 86400 - time.time() % 86400
                hours, minutes = divmod(math.ceil(delay / 60), 60)
                if code == "APP_QUOTA_EXCEEDED":
                    message = (
                        f"WeTrakr daily app quota exceeded (HTTP 429); resets in ~{hours}h {minutes}m "
                        "(midnight UTC). Request a production key on WeTrakr Discord for higher limits."
                    )
                else:
                    message = f"WeTrakr daily quota exceeded (HTTP 429); resets in ~{hours}h {minutes}m."
            elif delay is not None:
                minutes, seconds = divmod(math.ceil(delay), 60)
                message = f"WeTrakr rate limit reached (HTTP 429); retry in ~{minutes}m {seconds}s."
            else:
                message = "WeTrakr rate limit reached (HTTP 429); retry later."
            raise WeTrakrError(message, status=429)
        if not 200 <= response.status_code < 300:
            raise WeTrakrError(f"WeTrakr request failed (HTTP {response.status_code})", response.status_code)

    def _refresh(self):
        response = self._request("POST", "/oauth/token/refresh", payload={"refresh_token": self.token["refresh_token"]})
        self._check(response)
        self._save_token(self._body(response))

    def logout(self):
        """Revoke the current refresh token if possible and remove the local token file."""
        if self.token and self.token.get("refresh_token"):
            try:
                self._api("POST", "/oauth/logout", payload={"refresh_token": self.token["refresh_token"]})
            except WeTrakrError:
                pass
        try:
            self.token_path.unlink(missing_ok=True)
        except OSError:
            raise WeTrakrError("Cannot remove WeTrakr token store") from None
        self.token = None

    def login(self, notify):
        response = self._request("POST", "/oauth/device/code", payload={"client_id": self.client_id})
        self._check(response)
        data = self._body(response)
        try:
            code, user_code, url = (data[k] for k in ("device_code", "user_code", "verification_url"))
            interval, expires = float(data["interval"]), float(data["expires_in"])
            if not all(isinstance(v, str) and v for v in (code, user_code, url)) or url != "https://wetrakr.com/activate" or not all(math.isfinite(v) and v > 0 for v in (interval, expires)):
                raise ValueError
        except (KeyError, TypeError, ValueError, OverflowError):
            raise WeTrakrError("Invalid WeTrakr device response") from None
        deadline = time.monotonic() + expires
        notify(url, user_code)
        while True:
            remaining = deadline - time.monotonic()
            if interval >= remaining:
                raise WeTrakrError("WeTrakr device code expired")
            time.sleep(interval)
            response = self._request("POST", "/oauth/device/token", payload={"code": code, "client_id": self.client_id})
            if response.status_code == 200:
                self._save_token(self._body(response))
                return
            if response.status_code == 429:
                if self._rate_limit_code(response) == "slow_down":
                    interval += 5
                    continue
                self._check(response)
            body = self._body(response)
            error = body.get("error") if isinstance(body, dict) else None
            if response.status_code == 400 and error == "authorization_pending":
                continue
            self._check(response)

    def _api(self, method, path, *, params=None, payload=None):
        # Only reads can be retried after a rate limit or a rejected access token.
        for attempt in range(3):
            response = self._request(method, path, params=params, payload=payload, authenticated=True)
            if method == "GET" and response.status_code == 401 and attempt == 0:
                self._refresh()
                continue
            if method == "GET" and response.status_code == 429 and attempt < 2:
                if self._rate_limit_code(response) in _DAILY_QUOTA_CODES:
                    self._check(response)
                delay = self._rate_limit_delay(response)
                if delay is not None and delay > 30:
                    self._check(response)
                time.sleep(1 if delay is None else delay)
                continue
            self._check(response)
            return response
        raise WeTrakrError("WeTrakr request retry limit reached")

    def get(self, path, params=None):
        return self._body(self._api("GET", path, params=params))

    def post(self, path, payload):
        return self._body(self._api("POST", path, payload=payload))

    def put(self, path, payload):
        return self._body(self._api("PUT", path, payload=payload))

    def delete(self, path):
        return self._body(self._api("DELETE", path))

    def pages(self, path, params=None):
        query = dict(params or {})
        compact = str(query.get("compact", "")).lower() in {"true", "1", "yes"}
        seen = set()
        while True:
            response = self._api("GET", path, params=query)
            rows = self._body(response)
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise WeTrakrError("Invalid WeTrakr page response")
            yield from rows
            if compact:
                next_value = response.headers.get("X-Pagination-Next")
                if not next_value:
                    return
                if next_value in seen:
                    raise WeTrakrError("Repeated WeTrakr page cursor")
                seen.add(next_value)
                query["after"] = next_value
            else:
                try:
                    page = int(response.headers.get("X-Pagination-Page", query.get("page", 1)))
                    count = int(response.headers.get("X-Pagination-Page-Count", 1))
                    if page < 1 or count < 0 or (count and page > count):
                        raise ValueError
                except (TypeError, ValueError):
                    raise WeTrakrError("Invalid WeTrakr pagination headers") from None
                if page >= count:
                    return
                if page in seen:
                    raise WeTrakrError("Repeated WeTrakr page")
                seen.add(page)
                query["page"] = page + 1
