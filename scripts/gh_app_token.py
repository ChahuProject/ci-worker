#!/usr/bin/env python3
"""Zero-dependency GitHub App Installation Access Token minter & auto-refresher.

Uses `openssl dgst -sha256 -sign` to sign RS256 JWTs without third-party Python
packages. Intended for long-running ci-worker sessions (up to 330 minutes) where
a single GitHub App installation token would otherwise expire after 60 minutes.

Falls back cleanly to a static TARGET_TOKEN when TARGET_APP_ID or
TARGET_APP_PRIVATE_KEY is unset.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
TOKEN_REFRESH_INTERVAL_SEC = 45 * 60  # Refresh 15 minutes before the 60-minute expiry.


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _find_openssl() -> str | None:
    found = shutil.which("openssl")
    if found:
        return found
    for candidate in (
        r"C:\Program Files\Git\usr\bin\openssl.exe",
        r"C:\Program Files\Git\mingw64\bin\openssl.exe",
        "/usr/bin/openssl",
        "/usr/local/bin/openssl",
    ):
        if os.path.isfile(candidate):
            return candidate
    return None


def mint_app_jwt(app_id: str, private_key_pem: str, *, now: int | None = None) -> str:
    """Create a short-lived (9 min) RS256 JWT for GitHub App authentication."""
    openssl = _find_openssl()
    if not openssl:
        raise RuntimeError("openssl binary not found; cannot sign GitHub App JWT.")

    ts = int(time.time()) if now is None else int(now)
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    payload = _b64url(
        json.dumps(
            {"iat": ts - 60, "exp": ts + 9 * 60, "iss": str(app_id).strip()},
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signing_input = f"{header}.{payload}".encode("ascii")

    fd, pem_path = tempfile.mkstemp(prefix="gh_app_", suffix=".pem")
    try:
        try:
            os.chmod(pem_path, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(private_key_pem.strip() + "\n")
        proc = subprocess.run(
            [openssl, "dgst", "-sha256", "-sign", pem_path],
            input=signing_input,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"openssl JWT signing failed: {err or proc.returncode}")
        signature = _b64url(proc.stdout)
        return f"{header}.{payload}.{signature}"
    finally:
        try:
            os.unlink(pem_path)
        except OSError:
            pass


def _gh_app_request(method: str, url: str, jwt_token: str, *, body: bytes | None = None) -> dict | list:
    headers = {
        "Authorization": f"Bearer {jwt_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": UA,
    }
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read()
        return json.loads(raw.decode("utf-8")) if raw else {}


def mint_installation_token(
    app_id: str,
    private_key_pem: str,
    target_repo: str,
    *,
    api_base: str = "https://api.github.com",
) -> str:
    """Exchange a GitHub App JWT for an installation token scoped to target_repo's owner."""
    owner = target_repo.split("/", 1)[0].strip()
    if not owner:
        raise ValueError(f"Invalid target_repo: {target_repo!r}")

    jwt_token = mint_app_jwt(app_id, private_key_pem)
    base = api_base.rstrip("/")
    install_id: int | None = None

    # First try the direct repo installation endpoint (1 request).
    try:
        inst = _gh_app_request("GET", f"{base}/repos/{target_repo}/installation", jwt_token)
        if isinstance(inst, dict) and inst.get("id"):
            install_id = int(inst["id"])
    except urllib.error.HTTPError:
        install_id = None

    if install_id is None:
        installations = _gh_app_request("GET", f"{base}/app/installations?per_page=100", jwt_token)
        if isinstance(installations, list):
            for item in installations:
                acct = (item.get("account") or {}).get("login") or ""
                if str(acct).lower() == owner.lower():
                    install_id = int(item["id"])
                    break

    if install_id is None:
        raise RuntimeError(f"GitHub App {app_id} is not installed on {target_repo} (owner={owner}).")

    token_resp = _gh_app_request(
        "POST",
        f"{base}/app/installations/{install_id}/access_tokens",
        jwt_token,
        body=b"{}",
    )
    if not isinstance(token_resp, dict) or not token_resp.get("token"):
        raise RuntimeError("GitHub App access_tokens response did not include a token.")
    return str(token_resp["token"])


class TokenProvider:
    """Thread-safe token provider that auto-refreshes GitHub App installation tokens."""

    def __init__(
        self,
        *,
        static_token: str = "",
        app_id: str = "",
        private_key_pem: str = "",
        target_repo: str = "",
        refresh_interval_sec: int = TOKEN_REFRESH_INTERVAL_SEC,
    ) -> None:
        self._static_token = static_token.strip()
        self._app_id = app_id.strip()
        self._private_key_pem = private_key_pem.strip()
        self._target_repo = target_repo.strip()
        self._refresh_interval_sec = max(int(refresh_interval_sec), 60)
        self._lock = threading.Lock()
        self._cached_token = self._static_token
        # If an initial static token was already minted by actions/create-github-app-token,
        # treat it as minted now so we refresh before its 60-minute expiry.
        self._minted_at = time.monotonic() if self._static_token else 0.0

    @property
    def can_refresh(self) -> bool:
        return bool(self._app_id and self._private_key_pem and self._target_repo)

    def get_token(self, *, force_refresh: bool = False) -> str:
        with self._lock:
            now = time.monotonic()
            needs_refresh = (
                force_refresh
                or not self._cached_token
                or (self.can_refresh and (now - self._minted_at) >= self._refresh_interval_sec)
            )
            if needs_refresh and self.can_refresh:
                try:
                    self._cached_token = mint_installation_token(
                        self._app_id,
                        self._private_key_pem,
                        self._target_repo,
                    )
                    self._minted_at = now
                except Exception:
                    if not self._cached_token:
                        raise
            return self._cached_token

    def known_secrets(self) -> list[str]:
        """Return currently held secret values for log redaction."""
        with self._lock:
            vals = [v for v in (self._static_token, self._cached_token) if v]
            return list(dict.fromkeys(vals))
