"""Service-account OAuth (JWT bearer grant) without the heavy google-auth dependency."""
from __future__ import annotations

import base64
import json
import threading
import time

import httpx
import jwt

GSC_SCOPE = "https://www.googleapis.com/auth/webmasters.readonly"


class ServiceAccount:
    def __init__(self, info: dict, scope: str = GSC_SCOPE, http: httpx.Client | None = None):
        self.info = info
        self.scope = scope
        self.http = http or httpx.Client(timeout=30)
        self._token: str | None = None
        self._exp = 0.0
        self._lock = threading.Lock()

    @classmethod
    def from_b64(cls, b64: str, **kw) -> "ServiceAccount":
        if not b64:
            raise RuntimeError("GSC_SERVICE_ACCOUNT_JSON_B64 is not set")
        return cls(json.loads(base64.b64decode(b64)), **kw)

    @property
    def email(self) -> str:
        return self.info.get("client_email", "")

    def token(self) -> str:
        with self._lock:
            if self._token and time.time() < self._exp - 120:
                return self._token
            now = int(time.time())
            token_uri = self.info.get("token_uri", "https://oauth2.googleapis.com/token")
            assertion = jwt.encode(
                {"iss": self.email, "scope": self.scope, "aud": token_uri, "iat": now, "exp": now + 3600},
                self.info["private_key"],
                algorithm="RS256",
                headers={"kid": self.info.get("private_key_id", "")},
            )
            r = self.http.post(token_uri, data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion})
            if r.status_code != 200:
                raise RuntimeError(f"token request failed: HTTP {r.status_code}")
            data = r.json()
            self._token = data["access_token"]
            self._exp = now + int(data.get("expires_in", 3600))
            return self._token
