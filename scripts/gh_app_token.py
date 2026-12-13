#!/usr/bin/env python3
"""Zero-dependency GitHub App Installation Access Token minter & auto-refresher.

Uses `openssl dgst -sha256 -sign` to sign RS256 JWTs without third-party Python
packages. Intended for long-running ci-worker sessions (up to 330 minutes) and
short-lived devbox CLI invocations where a single GitHub App installation token
would otherwise expire after 60 minutes or require repeated JWT exchanges.

Supports multi-organization federation via per-owner installation token caching
(`TokenProvider.get_token_for_repo`), with optional 0600 disk caching across
processes, falling back cleanly to a static TARGET_TOKEN / PAT when App
credentials are unset or when the App is not installed on a target organization.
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


def _discover_installation_id(base: str, target_repo: str, owner: str, jwt_token: str, app_id: str) -> int:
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
    return install_id


def mint_installation_token_with_meta(
    app_id: str,
    private_key_pem: str,
    target_repo: str,
    *,
    api_base: str = "https://api.github.com",
    installation_id: int | None = None,
) -> tuple[str, int]:
    """Exchange a GitHub App JWT for an installation token and return (token, installation_id)."""
    owner = target_repo.split("/", 1)[0].strip()
    if not owner:
        raise ValueError(f"Invalid target_repo: {target_repo!r}")

    jwt_token = mint_app_jwt(app_id, private_key_pem)
    base = api_base.rstrip("/")
    install_id = int(installation_id) if installation_id else None

    if install_id is not None:
        try:
            token_resp = _gh_app_request(
                "POST",
                f"{base}/app/installations/{install_id}/access_tokens",
                jwt_token,
                body=b"{}",
            )
            if isinstance(token_resp, dict) and token_resp.get("token"):
                return str(token_resp["token"]), install_id
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            install_id = None

    if install_id is None:
        install_id = _discover_installation_id(base, target_repo, owner, jwt_token, app_id)

    token_resp = _gh_app_request(
        "POST",
        f"{base}/app/installations/{install_id}/access_tokens",
        jwt_token,
        body=b"{}",
    )
    if not isinstance(token_resp, dict) or not token_resp.get("token"):
        raise RuntimeError("GitHub App access_tokens response did not include a token.")
    return str(token_resp["token"]), install_id


def mint_installation_token(
    app_id: str,
    private_key_pem: str,
    target_repo: str,
    *,
    api_base: str = "https://api.github.com",
) -> str:
    """Exchange a GitHub App JWT for an installation token scoped to target_repo's owner."""
    token, _ = mint_installation_token_with_meta(
        app_id,
        private_key_pem,
        target_repo,
        api_base=api_base,
    )
    return token


class TokenProvider:
    """Thread-safe token provider that auto-refreshes GitHub App installation tokens across organizations."""

    def __init__(
        self,
        *,
        static_token: str = "",
        app_id: str = "",
        private_key_pem: str = "",
        target_repo: str = "",
        refresh_interval_sec: int = TOKEN_REFRESH_INTERVAL_SEC,
        cache_path: str = "",
    ) -> None:
        self._static_token = static_token.strip()
        self._app_id = app_id.strip()
        self._private_key_pem = private_key_pem.strip()
        self._target_repo = target_repo.strip()
        self._refresh_interval_sec = max(int(refresh_interval_sec), 60)
        self._cache_path = os.path.expanduser(cache_path.strip()) if cache_path else ""
        self._lock = threading.Lock()
        self._cached_token = self._static_token
        # If an initial static token was already minted by actions/create-github-app-token,
        # treat it as minted now so we refresh before its 60-minute expiry.
        self._minted_at = time.monotonic() if self._static_token else 0.0
        # Per-owner cache for cross-org federated repos: owner_lower -> (token, minted_at_monotonic)
        self._owner_tokens: dict[str, tuple[str, float]] = {}
        self._owner_install_ids: dict[str, int] = {}

    @property
    def app_id(self) -> str:
        return self._app_id

    @property
    def can_refresh(self) -> bool:
        return bool(self._app_id and self._private_key_pem and self._target_repo)

    @property
    def has_app_credentials(self) -> bool:
        return bool(self._app_id and self._private_key_pem)

    def _read_disk_cache(self) -> dict:
        if not self._cache_path or not os.path.isfile(self._cache_path):
            return {}
        try:
            with open(self._cache_path, encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                return {}
            if str(data.get("app_id") or "").strip() != self._app_id:
                return {}
            owners = data.get("owners")
            return owners if isinstance(owners, dict) else {}
        except Exception:
            return {}

    def _write_disk_cache_entry(
        self,
        owner: str,
        token: str,
        *,
        minted_wall: float,
        installation_id: int | None = None,
    ) -> None:
        if not self._cache_path or not self._app_id:
            return
        try:
            parent = os.path.dirname(self._cache_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            owners = self._read_disk_cache()
            entry: dict[str, object] = {
                "token": token,
                "minted_at": float(minted_wall),
            }
            if installation_id is not None:
                entry["installation_id"] = int(installation_id)
            elif owner in self._owner_install_ids:
                entry["installation_id"] = int(self._owner_install_ids[owner])
            owners[owner] = entry
            payload = json.dumps(
                {"version": 1, "app_id": self._app_id, "owners": owners},
                ensure_ascii=False,
            )
            fd, tmp_path = tempfile.mkstemp(prefix=".gh_app_cache_", suffix=".tmp", dir=parent or None)
            try:
                try:
                    os.chmod(tmp_path, 0o600)
                except OSError:
                    pass
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(payload)
                os.replace(tmp_path, self._cache_path)
                try:
                    os.chmod(self._cache_path, 0o600)
                except OSError:
                    pass
            finally:
                if os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
        except Exception:
            pass

    def _load_fresh_disk_token(self, owner: str) -> str | None:
        if not self._cache_path:
            return None
        owners = self._read_disk_cache()
        entry = owners.get(owner)
        if not isinstance(entry, dict):
            return None
        inst_id = entry.get("installation_id")
        if isinstance(inst_id, int) and inst_id > 0:
            self._owner_install_ids[owner] = inst_id
        tok = str(entry.get("token") or "").strip()
        try:
            minted_wall = float(entry.get("minted_at") or 0.0)
        except (TypeError, ValueError):
            minted_wall = 0.0
        age = time.time() - minted_wall
        if tok and 0.0 <= age < self._refresh_interval_sec:
            return tok
        return None

    def _mint_for_slug(self, slug: str, owner: str) -> str:
        if self._cache_path:
            cached_inst_id = self._owner_install_ids.get(owner)
            tok, inst_id = mint_installation_token_with_meta(
                self._app_id,
                self._private_key_pem,
                slug,
                installation_id=cached_inst_id,
            )
            self._owner_install_ids[owner] = inst_id
            self._write_disk_cache_entry(
                owner,
                tok,
                minted_wall=time.time(),
                installation_id=inst_id,
            )
            return tok
        return mint_installation_token(self._app_id, self._private_key_pem, slug)

    def get_token(self, *, force_refresh: bool = False) -> str:
        with self._lock:
            now = time.monotonic()
            needs_refresh = (
                force_refresh
                or not self._cached_token
                or (self.can_refresh and (now - self._minted_at) >= self._refresh_interval_sec)
            )
            if needs_refresh and self.can_refresh:
                home_owner = self._target_repo.split("/", 1)[0].strip().lower() if "/" in self._target_repo else ""
                if not force_refresh and home_owner:
                    disk_tok = self._load_fresh_disk_token(home_owner)
                    if disk_tok:
                        self._cached_token = disk_tok
                        self._minted_at = now
                        return self._cached_token
                try:
                    self._cached_token = self._mint_for_slug(self._target_repo, home_owner)
                    self._minted_at = now
                except Exception:
                    if not self._cached_token:
                        raise
            return self._cached_token

    def get_token_for_repo(self, repo: str, *, force_refresh: bool = False) -> str:
        """Return an installation token for any org/repo, falling back to static_token when unavailable."""
        slug = (repo or "").strip()
        if not slug or "/" not in slug:
            return self.get_token(force_refresh=force_refresh)
        owner = slug.split("/", 1)[0].strip().lower()
        home_owner = self._target_repo.split("/", 1)[0].strip().lower() if "/" in self._target_repo else ""
        if home_owner and owner == home_owner:
            return self.get_token(force_refresh=force_refresh)

        if not self.has_app_credentials:
            return self._static_token

        with self._lock:
            now = time.monotonic()
            cached = self._owner_tokens.get(owner)
            if not force_refresh and cached and cached[0] and (now - cached[1]) < self._refresh_interval_sec:
                return cached[0]
            if not force_refresh:
                disk_tok = self._load_fresh_disk_token(owner)
                if disk_tok:
                    self._owner_tokens[owner] = (disk_tok, now)
                    return disk_tok
            try:
                tok = self._mint_for_slug(slug, owner)
                self._owner_tokens[owner] = (tok, now)
                return tok
            except Exception:
                if cached and cached[0]:
                    return cached[0]
                if self._static_token:
                    return self._static_token
                raise

    def known_secrets(self) -> list[str]:
        """Return currently held secret values for log redaction."""
        with self._lock:
            vals = [v for v in (self._static_token, self._cached_token) if v]
            for tok, _ in self._owner_tokens.values():
                if tok:
                    vals.append(tok)
            return list(dict.fromkeys(vals))
