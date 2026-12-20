#!/usr/bin/env python3
"""Zero-dependency CLI client for driving ci-worker Warm DevBox Pool & live-desktop sessions.

Supports both single-repository pools and federated multi-organization pools:
- Discovers ephemeral session handshakes from one or more private draft releases
  (`ci-live-sessions`) using GH_TOKEN / ~/.config/gh_token.
- Ranks idle workers across organizations by affinity (active repo > warm repo > cross-org borrow).
- Dispatches new warm workers to the least-loaded organization's `ci-worker` repository.
- Drives Linux & Windows workers via cloudflared HTTPS tunnel (primary) or ETag-backed github-relay.
"""
from __future__ import annotations

import argparse
import base64
from datetime import datetime
import gzip
import io
import json
import os
import posixpath
import re
import secrets
import shlex
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request

SESSION_RELEASE_TAG = "ci-live-sessions"
DEFAULT_PER_ORG_SOFT_LIMIT = 18
DEFAULT_FEDERATED_WORKER_REPOS = (
    "DuntingProject/ci-worker",
    "ChahuProject/ci-worker",
    "pengjiaxusz/ci-worker",
)
DEFAULT_AUTO_DISPATCH_WAIT_TIMEOUT_SEC = 360
DEFAULT_AUTO_DISPATCH_POLL_INTERVAL_SEC = 10.0
DEFAULT_AUTO_DISPATCH_IDLE_TIMEOUT_MINUTES = 20
MIN_AUTO_DISPATCH_IDLE_TIMEOUT_MINUTES = 15
DEFAULT_WORKER_MAX_DURATION_SEC = 19800  # 5.5h (330m soft/hard worker lifetime limit)
DEFAULT_MIN_LIFETIME_SEC = 900  # 15m minimum remaining lifetime to acquire a worker
ACQUIRE_PROBE_TIMEOUT_SEC = 15
ZOMBIE_PROBE_COOLDOWN_SEC = 60.0
BLACKHOLE_RECENT_RUN_COUNT = 2
BLACKHOLE_FAST_FAIL_SEC = 60.0
HANDSHAKE_CACHE_TTL_SEC = 3600
RELEASE_NODE_CACHE_TTL_SEC = 43200
MAX_LOCAL_DELTA_RAW_BYTES = 8 * 1024 * 1024
RELAY_CLIENT_POLL_SCHEDULE = (0.6, 1.0, 1.5, 2.0, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0)
UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"

_REST_RATE_LIMIT: dict[str, int | None] = {"remaining": None, "reset": None}
_GRAPHQL_RATE_LIMIT: dict[str, int | None] = {"remaining": None, "reset": None}
_REST_ETAG_CACHE: dict[str, tuple[str, object]] = {}


class _NoAuthRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return urllib.request.Request(newurl, headers={"User-Agent": UA})


_CLIENT_TOKEN_PROVIDER: object | None = None


def load_gh_token() -> str:
    tok = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if tok.strip():
        return tok.strip()
    path = os.path.expanduser("~/.config/gh_token")
    if os.path.exists(path):
        return open(path, encoding="utf-8").read().strip()
    raise RuntimeError("No GitHub token found in GH_TOKEN, GITHUB_TOKEN, or ~/.config/gh_token")


def _load_gh_token_optional() -> str:
    try:
        return load_gh_token()
    except RuntimeError:
        return ""


def _decode_private_key_value(raw: str) -> str:
    val = (raw or "").strip()
    if not val:
        return ""
    if "BEGIN " in val and "PRIVATE KEY" in val:
        return val.replace("\\n", "\n")
    expanded = os.path.expanduser(val)
    if os.path.isfile(expanded):
        try:
            content = open(expanded, encoding="utf-8").read().strip()
            if "BEGIN " in content and "PRIVATE KEY" in content:
                return content
        except OSError:
            pass
    try:
        decoded = base64.b64decode(val).decode("utf-8", errors="strict").strip()
        if "BEGIN " in decoded and "PRIVATE KEY" in decoded:
            return decoded
    except Exception:
        pass
    return ""


def _load_client_app_credentials() -> tuple[str, str]:
    """Load optional client-side GitHub App credentials (App ID + PEM private key)."""
    if os.environ.get("PENGJ_DEVBOX_DISABLE_APP_TOKEN", "").strip().lower() in ("1", "true", "yes"):
        return "", ""

    app_id = ""
    for env_key in ("PENGJ_GH_APP_ID", "DEVBOX_GH_APP_ID", "TARGET_APP_ID"):
        v = os.environ.get(env_key, "").strip()
        if v:
            app_id = v
            break
    if not app_id:
        id_path = os.path.expanduser("~/.config/gh_app_id")
        if os.path.isfile(id_path):
            try:
                app_id = open(id_path, encoding="utf-8").read().strip()
            except OSError:
                app_id = ""

    pem = ""
    for env_key in ("PENGJ_GH_APP_PRIVATE_KEY", "DEVBOX_GH_APP_PRIVATE_KEY", "TARGET_APP_PRIVATE_KEY"):
        v = os.environ.get(env_key, "").strip()
        if v:
            pem = _decode_private_key_value(v)
            if pem:
                break
    if not pem:
        key_candidates = [
            os.environ.get("PENGJ_GH_APP_PRIVATE_KEY_FILE", "").strip(),
            os.environ.get("DEVBOX_GH_APP_PRIVATE_KEY_FILE", "").strip(),
            "~/.config/gh_app_private_key.pem",
        ]
        for candidate in key_candidates:
            if not candidate:
                continue
            p = os.path.expanduser(candidate)
            if os.path.isfile(p):
                try:
                    pem = _decode_private_key_value(open(p, encoding="utf-8").read())
                    if pem:
                        break
                except OSError:
                    pass

    if app_id and pem:
        return app_id, pem
    return "", ""


def _init_client_token_provider(static_token: str = "") -> object | None:
    """Initialize module-level cross-org GitHub App TokenProvider with 0600 disk caching."""
    global _CLIENT_TOKEN_PROVIDER
    app_id, pem = _load_client_app_credentials()
    if not (app_id and pem):
        _CLIENT_TOKEN_PROVIDER = None
        return None
    script_dir = os.path.dirname(os.path.abspath(__file__))
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    from gh_app_token import TokenProvider

    cache_path = os.path.join(_handshake_cache_dir(), "gh-app-tokens.json")
    _CLIENT_TOKEN_PROVIDER = TokenProvider(
        static_token=static_token,
        app_id=app_id,
        private_key_pem=pem,
        cache_path=cache_path,
    )
    return _CLIENT_TOKEN_PROVIDER


def _client_uses_app_tokens() -> bool:
    return bool(_CLIENT_TOKEN_PROVIDER is not None and getattr(_CLIENT_TOKEN_PROVIDER, "has_app_credentials", False))


def _token_for_repo(repo: str, fallback_token: str = "", *, force_refresh: bool = False) -> str:
    """Resolve an isolated per-org GitHub App installation token when configured, else fallback_token."""
    if _client_uses_app_tokens() and repo and "/" in repo:
        try:
            tok = _CLIENT_TOKEN_PROVIDER.get_token_for_repo(repo, force_refresh=force_refresh)  # type: ignore[union-attr]
            if tok:
                return tok
        except Exception as exc:
            if fallback_token:
                print(
                    f"Warn: GitHub App token unavailable for {repo} ({exc}); falling back to PAT.",
                    file=sys.stderr,
                )
                return fallback_token
            raise
    return fallback_token


def _classify_token_kind(token: str) -> str:
    if not token:
        return "none"
    if token.startswith("ghs_"):
        return "github_app_installation"
    if token.startswith("ghp_") or token.startswith("github_pat_"):
        return "personal_access_token"
    if token.startswith("gho_"):
        return "oauth"
    if token.startswith("ghu_"):
        return "github_app_user"
    return "unknown"


def _strip_yaml_scalar(val: str) -> str:
    s = val.split("#", 1)[0].strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1].strip()
    return s


def load_federation_config(config_path: str = "") -> dict:
    """Zero-dependency loader for `federation_pool` and `ci_workers` from pengj-cloud-agent's repos.yaml."""
    candidates = []
    if config_path:
        candidates.append(os.path.expanduser(config_path))
    env_path = os.environ.get("PENGJ_REPOS_YAML", "").strip()
    if env_path:
        candidates.append(os.path.expanduser(env_path))
    candidates.append(os.path.expanduser("~/workspace/pengj-cloud-agent/config/repos.yaml"))

    chosen = next((p for p in candidates if p and os.path.isfile(p)), "")
    result: dict = {
        "config_path": chosen,
        "registry_repos": [],
        "worker_repos": [],
        "per_org_soft_limit": DEFAULT_PER_ORG_SOFT_LIMIT,
    }
    if not chosen:
        return result

    with open(chosen, encoding="utf-8") as fh:
        lines = fh.readlines()

    section = ""
    subkey = ""
    ci_workers: list[str] = []
    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            subkey = ""
            if stripped.endswith(":"):
                section = stripped[:-1].strip()
            else:
                section = ""
            continue
        if section == "ci_workers" and indent == 2 and ":" in stripped and not stripped.startswith("- "):
            _, v = stripped.split(":", 1)
            val = _strip_yaml_scalar(v)
            if "/" in val:
                ci_workers.append(val)
        elif section == "federation_pool":
            if indent == 2 and ":" in stripped and not stripped.startswith("- "):
                k, v = stripped.split(":", 1)
                key = k.strip()
                val = _strip_yaml_scalar(v)
                if key == "per_org_soft_limit" and val.isdigit():
                    result["per_org_soft_limit"] = int(val)
                    subkey = ""
                elif key in ("registry_repos", "worker_repos"):
                    subkey = key
                    if val.startswith("[") and val.endswith("]"):
                        items = [_strip_yaml_scalar(x) for x in val[1:-1].split(",")]
                        result[key].extend([x for x in items if "/" in x])
                        subkey = ""
                else:
                    subkey = ""
            elif indent >= 4 and stripped.startswith("- ") and subkey in ("registry_repos", "worker_repos"):
                item = _strip_yaml_scalar(stripped[2:])
                if "/" in item:
                    result[subkey].append(item)

    if not result["worker_repos"] and ci_workers:
        result["worker_repos"] = ci_workers
    result["registry_repos"] = list(dict.fromkeys(result["registry_repos"]))
    result["worker_repos"] = list(dict.fromkeys(result["worker_repos"]))
    return result


def _decode_resp_bytes(resp) -> bytes:
    raw = resp.read()
    headers = getattr(resp, "headers", None)
    encoding = ""
    if headers is not None:
        encoding = str(headers.get("Content-Encoding") or "").strip().lower()
    if encoding == "gzip" and raw:
        return gzip.decompress(raw)
    return raw


def _update_rate_limit_from_headers(headers, bucket: dict[str, int | None]) -> None:
    if headers is None:
        return
    for hdr, key in (("X-RateLimit-Remaining", "remaining"), ("X-RateLimit-Reset", "reset")):
        raw = headers.get(hdr)
        if raw is not None:
            try:
                bucket[key] = int(str(raw).strip())
            except ValueError:
                pass


def _update_graphql_rate_limit_from_body(resp: dict | list | None) -> None:
    if not isinstance(resp, dict):
        return
    rl = ((resp.get("data") or {}).get("rateLimit")) if isinstance(resp.get("data"), dict) else None
    if isinstance(rl, dict):
        if rl.get("remaining") is not None:
            try:
                _GRAPHQL_RATE_LIMIT["remaining"] = int(rl["remaining"])
            except (TypeError, ValueError):
                pass
        reset_at = rl.get("resetAt")
        if reset_at:
            ts = _parse_github_iso_ts(str(reset_at))
            if ts is not None:
                _GRAPHQL_RATE_LIMIT["reset"] = int(ts)
    errors = resp.get("errors")
    if isinstance(errors, list):
        for err in errors:
            if isinstance(err, dict) and (
                str(err.get("type") or "").upper() == "RATE_LIMITED"
                or "rate limit" in str(err.get("message") or "").lower()
            ):
                _GRAPHQL_RATE_LIMIT["remaining"] = 0
                if not _GRAPHQL_RATE_LIMIT.get("reset") or _GRAPHQL_RATE_LIMIT["reset"] <= int(time.time()):
                    _GRAPHQL_RATE_LIMIT["reset"] = int(time.time()) + 120


def _is_graphql_rate_limited() -> bool:
    rem = _GRAPHQL_RATE_LIMIT.get("remaining")
    reset = _GRAPHQL_RATE_LIMIT.get("reset")
    if rem is not None and rem <= 0:
        if reset is None or time.time() < float(reset):
            return True
        _GRAPHQL_RATE_LIMIT["remaining"] = None
    return False


def _compute_relay_client_sleep(poll_idx: int, rem_relay: float, *, using_rest: bool = False) -> float:
    base = RELAY_CLIENT_POLL_SCHEDULE[min(poll_idx, len(RELAY_CLIENT_POLL_SCHEDULE) - 1)]
    if using_rest:
        rest_rem = _REST_RATE_LIMIT.get("remaining")
        if rest_rem is not None and rest_rem < 300:
            base = max(base, 10.0)
        elif rest_rem is not None and rest_rem < 1000:
            base = max(base, 6.0)
        else:
            base = max(base, 3.0)
    else:
        gql_rem = _GRAPHQL_RATE_LIMIT.get("remaining")
        if gql_rem is not None and gql_rem < 300:
            base = max(base, 8.0)
        elif gql_rem is not None and gql_rem < 1000:
            base = max(base, 4.0)
    return min(base, max(0.0, rem_relay))


def _release_node_cache_path() -> str:
    return os.path.join(_handshake_cache_dir(), "registry-releases.json")


def _load_cached_release_nodes(repo: str, *, ttl_sec: int = RELEASE_NODE_CACHE_TTL_SEC) -> list[dict]:
    path = _release_node_cache_path()
    if not os.path.isfile(path):
        return []
    try:
        with open(path, encoding="utf-8") as fh:
            store = json.load(fh)
        if not isinstance(store, dict):
            return []
        entry = store.get(repo.strip().lower())
        if not isinstance(entry, dict):
            return []
        if (time.time() - float(entry.get("_cached_at") or 0)) > ttl_sec:
            return []
        nodes = entry.get("nodes")
        if isinstance(nodes, list):
            return [n for n in nodes if isinstance(n, dict) and n.get("node_id")]
    except Exception:
        return []
    return []


def _save_cached_release_nodes(repo: str, nodes: list[dict]) -> None:
    cleaned = [
        {"node_id": str(n["node_id"]), "id": n.get("id")}
        for n in nodes
        if isinstance(n, dict) and n.get("node_id")
    ]
    if not cleaned:
        return
    try:
        cdir = _handshake_cache_dir()
        os.makedirs(cdir, mode=0o700, exist_ok=True)
        path = _release_node_cache_path()
        store: dict = {}
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    store = loaded
            except Exception:
                store = {}
        store[repo.strip().lower()] = {"_cached_at": time.time(), "nodes": cleaned}
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(store, fh, ensure_ascii=False)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    except Exception:
        pass


def _invalidate_cached_release_nodes(repo: str) -> None:
    try:
        path = _release_node_cache_path()
        if not os.path.isfile(path):
            return
        with open(path, encoding="utf-8") as fh:
            store = json.load(fh)
        if isinstance(store, dict) and repo.strip().lower() in store:
            store.pop(repo.strip().lower(), None)
            tmp = f"{path}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(store, fh, ensure_ascii=False)
            os.replace(tmp, path)
    except Exception:
        pass


def _asset_cache_path(repo: str, asset_name: str) -> str:
    safe_repo = re.sub(r"[^A-Za-z0-9._-]", "_", repo.strip().lower())
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", asset_name.strip())
    return os.path.join(_handshake_cache_dir(), "assets", f"{safe_repo}__{safe_name}")


def _load_cached_asset_json(repo: str, asset_name: str, asset_id: str, updated_at: str) -> dict | None:
    if not updated_at:
        return None
    path = _asset_cache_path(repo, asset_name)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            obj = json.load(fh)
        if not isinstance(obj, dict):
            return None
        if str(obj.get("updated_at") or "") == str(updated_at) and (
            not asset_id or str(obj.get("asset_id") or "") == str(asset_id)
        ):
            data = obj.get("data")
            if isinstance(data, dict):
                return dict(data)
    except Exception:
        return None
    return None


def _save_cached_asset_json(repo: str, asset_name: str, asset_id: str, updated_at: str, data: dict) -> None:
    if not updated_at or not isinstance(data, dict):
        return
    try:
        path = _asset_cache_path(repo, asset_name)
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"asset_id": str(asset_id or ""), "updated_at": str(updated_at), "data": data}, fh, ensure_ascii=False)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    except Exception:
        pass


def _gh_json_conditional(
    method: str,
    url: str,
    token: str,
    *,
    etag: str | None = None,
    body: bytes | None = None,
    content_type: str = "application/json",
) -> tuple[int, dict | list | None, str | None]:
    """GitHub REST API call supporting If-None-Match (304 costs 0 primary rate limit)."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Accept-Encoding": "gzip",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": UA,
    }
    if etag and method.upper() == "GET":
        headers["If-None-Match"] = etag
    if body is not None:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            _update_rate_limit_from_headers(resp.headers, _REST_RATE_LIMIT)
            raw = _decode_resp_bytes(resp)
            new_etag = resp.headers.get("ETag") or etag
            data = json.loads(raw.decode("utf-8")) if raw else None
            return resp.status, data, new_etag
    except urllib.error.HTTPError as err:
        _update_rate_limit_from_headers(err.headers, _REST_RATE_LIMIT)
        if err.code == 304:
            new_etag = (err.headers.get("ETag") if err.headers else None) or etag
            return 304, None, new_etag
        raise


def _gh_json(
    method: str,
    url: str,
    token: str,
    *,
    body: bytes | None = None,
    content_type: str = "application/json",
) -> dict | list | None:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Accept-Encoding": "gzip",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": UA,
    }
    if body is not None:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    is_gql = url.rstrip("/").endswith("/graphql")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            _update_rate_limit_from_headers(resp.headers, _GRAPHQL_RATE_LIMIT if is_gql else _REST_RATE_LIMIT)
            raw = _decode_resp_bytes(resp)
            parsed = json.loads(raw.decode("utf-8")) if raw else None
            if is_gql:
                _update_graphql_rate_limit_from_body(parsed)
            return parsed
    except urllib.error.HTTPError as err:
        _update_rate_limit_from_headers(err.headers, _GRAPHQL_RATE_LIMIT if is_gql else _REST_RATE_LIMIT)
        raise


def _download_asset_json(asset_url: str, token: str) -> dict:
    parsed = urllib.parse.urlparse(asset_url)
    headers = {
        "Accept": "application/octet-stream",
        "Accept-Encoding": "gzip",
        "User-Agent": UA,
    }
    if parsed.netloc == "api.github.com":
        headers["Authorization"] = f"Bearer {token}"
    dl_req = urllib.request.Request(asset_url, headers=headers)
    opener = urllib.request.build_opener(_NoAuthRedirect())
    with opener.open(dl_req, timeout=20) as dl_resp:
        return json.loads(_decode_resp_bytes(dl_resp).decode("utf-8"))


def _convert_graphql_release_node(repo: str, node: dict) -> dict | None:
    if not isinstance(node, dict):
        return None
    rel_id = node.get("databaseId")
    if not rel_id:
        return None
    assets_nodes = ((node.get("releaseAssets") or {}).get("nodes")) or []
    return {
        "id": rel_id,
        "node_id": node.get("id") or "",
        "draft": bool(node.get("isDraft")),
        "tag_name": node.get("tagName"),
        "upload_url": f"https://uploads.github.com/repos/{repo}/releases/{rel_id}/assets{{?name,label}}",
        "assets": [
            {
                "id": a.get("id"),
                "databaseId": a.get("databaseId"),
                "name": a.get("name"),
                "url": a.get("url"),
                "updatedAt": a.get("updatedAt") or "",
            }
            for a in assets_nodes
            if isinstance(a, dict) and a.get("name") and a.get("url")
        ],
    }


def _fetch_session_releases(repo: str, token: str, *, asset_name: str | None = None) -> list[dict]:
    """Discover ci-live-sessions draft releases via 1-point GraphQL (0 REST cost), falling back to REST.

    GitHub GraphQL bills statically by `ceil(sum_of_connection_limits / 100)`:
    - Cached node(id) + releaseAssets(last: 50) -> 1 point.
    - Uncached releases(first: 3) * releaseAssets(last: 30) = 93 nodes -> 1 point.
    - Asset-filtered releases(first: 10) * releaseAssets(first: 1, name: ...) = 20 nodes -> 1 point.
    """
    token = _token_for_repo(repo, token)
    if "/" in repo and not _is_graphql_rate_limited():
        owner, name = repo.split("/", 1)
        cached_nodes = _load_cached_release_nodes(repo)
        if cached_nodes:
            node_ids = [n["node_id"] for n in cached_nodes[:3]]
            asset_sel = (
                f"(first: 1, name: {json.dumps(asset_name)})"
                if asset_name
                else f"(last: {max(10, min(50, 95 // max(len(node_ids), 1)))})"
            )
            gql_nodes = (
                "query($ids: [ID!]!) {"
                "  rateLimit { remaining resetAt }"
                "  nodes(ids: $ids) {"
                "    ... on Release {"
                "      id"
                "      databaseId"
                "      isDraft"
                "      tagName"
                f"      releaseAssets{asset_sel} {{"
                "        nodes { id name url updatedAt }"
                "      }"
                "    }"
                "  }"
                "}"
            )
            payload_nodes = json.dumps({"query": gql_nodes, "variables": {"ids": node_ids}}).encode("utf-8")
            try:
                resp = _gh_json("POST", "https://api.github.com/graphql", token, body=payload_nodes)
                _update_graphql_rate_limit_from_body(resp)
                if isinstance(resp, list):
                    return resp
                if isinstance(resp, dict) and not resp.get("errors"):
                    raw_nodes = (resp.get("data") or {}).get("nodes")
                    if isinstance(raw_nodes, list):
                        converted = [
                            c for c in (_convert_graphql_release_node(repo, n) for n in raw_nodes)
                            if c is not None
                        ]
                        if converted:
                            return converted
                        _invalidate_cached_release_nodes(repo)
            except Exception:
                pass

        if asset_name:
            rel_limit = 10
            asset_filter = f"(first: 1, name: {json.dumps(asset_name)})"
        else:
            rel_limit = 3
            asset_filter = "(last: 30)"

        gql = (
            "query($owner: String!, $name: String!) {"
            "  rateLimit { remaining resetAt }"
            "  repository(owner: $owner, name: $name) {"
            f"    releases(first: {rel_limit}, orderBy: {{field: CREATED_AT, direction: DESC}}) {{"
            "      nodes {"
            "        id"
            "        databaseId"
            "        isDraft"
            "        tagName"
            f"        releaseAssets{asset_filter} {{"
            "          nodes { id name url updatedAt }"
            "        }"
            "      }"
            "    }"
            "  }"
            "}"
        )
        payload = json.dumps({"query": gql, "variables": {"owner": owner, "name": name}}).encode("utf-8")
        try:
            resp = _gh_json("POST", "https://api.github.com/graphql", token, body=payload)
            _update_graphql_rate_limit_from_body(resp)
            if isinstance(resp, list):
                return resp
            if isinstance(resp, dict) and not resp.get("errors"):
                nodes = (((resp.get("data") or {}).get("repository") or {}).get("releases") or {}).get("nodes")
                if isinstance(nodes, list):
                    converted = [
                        c for c in (_convert_graphql_release_node(repo, n) for n in nodes)
                        if c is not None
                    ]
                    matched_drafts = _iter_session_draft_releases(converted)
                    if matched_drafts:
                        _save_cached_release_nodes(
                            repo,
                            [{"node_id": r["node_id"], "id": r["id"]} for r in matched_drafts if r.get("node_id")],
                        )
                        return converted
                    # If the repo has >3 newer published releases pushing ci-live-sessions down,
                    # do a 1-point header-only scan (20 nodes, no nested assets) to locate it.
                    if not asset_name and len(nodes) >= rel_limit:
                        scan_gql = (
                            "query($owner: String!, $name: String!) {"
                            "  rateLimit { remaining resetAt }"
                            "  repository(owner: $owner, name: $name) {"
                            "    releases(first: 100, orderBy: {field: CREATED_AT, direction: DESC}) {"
                            "      nodes { id databaseId isDraft tagName }"
                            "    }"
                            "  }"
                            "}"
                        )
                        scan_payload = json.dumps(
                            {"query": scan_gql, "variables": {"owner": owner, "name": name}}
                        ).encode("utf-8")
                        scan_resp = _gh_json("POST", "https://api.github.com/graphql", token, body=scan_payload)
                        _update_graphql_rate_limit_from_body(scan_resp)
                        scan_nodes = (
                            (((scan_resp or {}).get("data") or {}).get("repository") or {}).get("releases") or {}
                        ).get("nodes") if isinstance(scan_resp, dict) else None
                        if isinstance(scan_nodes, list):
                            found_ids = [
                                {"node_id": str(n["id"]), "id": n.get("databaseId")}
                                for n in scan_nodes
                                if isinstance(n, dict)
                                and n.get("isDraft")
                                and n.get("tagName") == SESSION_RELEASE_TAG
                                and n.get("id")
                            ]
                            if found_ids:
                                _save_cached_release_nodes(repo, found_ids)
                                return _fetch_session_releases(repo, token, asset_name=asset_name)
                    return converted
        except Exception:
            pass
    return _gh_json("GET", f"https://api.github.com/repos/{repo}/releases?per_page=100", token) or []


def _fetch_relay_assets_graphql(
    repo: str,
    token: str,
    *,
    release_id: int | str | None = None,
    release_node_id: str | None = None,
) -> list[dict] | None:
    """Poll draft release assets via 1-point GraphQL (0 REST cost). Returns None on fallback."""
    token = _token_for_repo(repo, token)
    if "/" not in repo or _is_graphql_rate_limited():
        return None
    node_id = (release_node_id or "").strip()
    if not node_id:
        cached = _load_cached_release_nodes(repo)
        if release_id is not None:
            for item in cached:
                if str(item.get("id") or "") == str(release_id):
                    node_id = str(item.get("node_id") or "")
                    break
        if not node_id and cached:
            node_id = str(cached[0].get("node_id") or "")

    # Fast 1-point path: direct node(id) lookup (50 assets = 1 GraphQL point).
    if node_id:
        gql_node = (
            "query($id: ID!) {"
            "  rateLimit { remaining resetAt }"
            "  node(id: $id) {"
            "    ... on Release {"
            "      id"
            "      databaseId"
            "      isDraft"
            "      tagName"
            "      releaseAssets(last: 50) {"
            "        nodes { id name url updatedAt }"
            "      }"
            "    }"
            "  }"
            "}"
        )
        payload = json.dumps({"query": gql_node, "variables": {"id": node_id}}).encode("utf-8")
        try:
            resp = _gh_json("POST", "https://api.github.com/graphql", token, body=payload)
            _update_graphql_rate_limit_from_body(resp)
        except Exception:
            return None
        if isinstance(resp, dict) and not resp.get("errors") and isinstance(resp.get("data"), dict):
            node = resp["data"].get("node")
            if isinstance(node, dict) and node.get("databaseId"):
                assets_nodes = ((node.get("releaseAssets") or {}).get("nodes")) or []
                return [
                    {"id": a.get("id"), "databaseId": a.get("databaseId"), "name": a.get("name"), "url": a.get("url")}
                    for a in assets_nodes
                    if isinstance(a, dict) and a.get("name") and a.get("url")
                ]
            if node is None:
                _invalidate_cached_release_nodes(repo)
        elif isinstance(resp, dict) and resp.get("errors"):
            return None

    # Fallback 1-point path: releases(first: 3) * releaseAssets(last: 30) = 93 nodes = 1 GraphQL point.
    owner, name = repo.split("/", 1)
    gql = (
        "query($owner: String!, $name: String!) {"
        "  rateLimit { remaining resetAt }"
        "  repository(owner: $owner, name: $name) {"
        "    releases(first: 3, orderBy: {field: CREATED_AT, direction: DESC}) {"
        "      nodes {"
        "        id"
        "        databaseId"
        "        isDraft"
        "        tagName"
        "        releaseAssets(last: 30) {"
        "          nodes { id name url updatedAt }"
        "        }"
        "      }"
        "    }"
        "  }"
        "}"
    )
    payload = json.dumps({"query": gql, "variables": {"owner": owner, "name": name}}).encode("utf-8")
    try:
        resp = _gh_json("POST", "https://api.github.com/graphql", token, body=payload)
        _update_graphql_rate_limit_from_body(resp)
    except Exception:
        return None
    if not isinstance(resp, dict) or resp.get("errors") or not isinstance(resp.get("data"), dict):
        return None
    nodes = ((resp["data"].get("repository") or {}).get("releases") or {}).get("nodes")
    if not isinstance(nodes, list):
        return None
    matched_assets: list[dict] = []
    fallback_assets: list[dict] = []
    discovered_nodes: list[dict] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        if not (node.get("isDraft") and node.get("tagName") == SESSION_RELEASE_TAG):
            continue
        if node.get("id"):
            discovered_nodes.append({"node_id": str(node["id"]), "id": node.get("databaseId")})
        assets_nodes = ((node.get("releaseAssets") or {}).get("nodes")) or []
        parsed_assets = [
            {"id": a.get("id"), "databaseId": a.get("databaseId"), "name": a.get("name"), "url": a.get("url")}
            for a in assets_nodes
            if isinstance(a, dict) and a.get("name") and a.get("url")
        ]
        if release_id is not None and str(node.get("databaseId") or "") == str(release_id):
            matched_assets.extend(parsed_assets)
        else:
            fallback_assets.extend(parsed_assets)
    if discovered_nodes:
        _save_cached_release_nodes(repo, discovered_nodes)
    return matched_assets if matched_assets else fallback_assets


def _iter_session_draft_releases(releases: list[dict] | None) -> list[dict]:
    matched = [
        r for r in (releases or [])
        if r.get("tag_name") == SESSION_RELEASE_TAG and r.get("draft")
    ]
    matched.sort(key=lambda r: int(r.get("id") or 0))
    return matched


def _extract_sessions_from_releases(repo: str, releases: list[dict], token: str) -> list[dict]:
    token = _token_for_repo(repo, token)
    matched_rels = _iter_session_draft_releases(releases)
    if not matched_rels:
        return []
    by_run_id: dict[str, dict] = {}
    for rel in matched_rels:
        rel_node_id = str(rel.get("node_id") or "")
        for asset in rel.get("assets") or []:
            name = str(asset.get("name") or "")
            if name.startswith("session-") and name.endswith(".json"):
                asset_id = str(asset.get("id") or "")
                updated_at = str(asset.get("updatedAt") or asset.get("updated_at") or "")
                hs = _load_cached_asset_json(repo, name, asset_id, updated_at)
                if hs is None:
                    try:
                        hs = _download_asset_json(asset["url"], token)
                    except Exception:
                        continue
                    if isinstance(hs, dict) and updated_at:
                        _save_cached_asset_json(repo, name, asset_id, updated_at, hs)
                if not isinstance(hs, dict):
                    continue
                hs.setdefault("registry_repo", repo)
                if rel_node_id and not hs.get("release_node_id"):
                    hs["release_node_id"] = rel_node_id
                rid = str(hs.get("run_id") or name[len("session-"):-len(".json")])
                prev = by_run_id.get(rid)
                if prev is None or int(hs.get("updated_at") or hs.get("created_at") or 0) >= int(
                    prev.get("updated_at") or prev.get("created_at") or 0
                ):
                    by_run_id[rid] = hs
    sessions = list(by_run_id.values())
    sessions.sort(key=lambda s: int(s.get("created_at") or 0), reverse=True)
    return sessions


def list_pool_sessions(repo: str, token: str) -> list[dict]:
    """List all active session-*.json handshakes across all ci-live-sessions draft releases."""
    releases = _fetch_session_releases(repo, token)
    return _extract_sessions_from_releases(repo, releases, token)


def list_federated_pool_sessions(registry_repos: list[str], token: str) -> list[dict]:
    """Aggregate active warm workers across multiple organization registry repositories.

    When all registry repos have cached release node IDs, batches them into a single
    1-point GraphQL `nodes(ids: [...])` request instead of N separate queries.
    """
    unique_repos = list(dict.fromkeys([r.strip() for r in registry_repos if r and r.strip()]))
    by_key: dict[tuple[str, str], dict] = {}

    # Fast 1-point batch path across all federated registry repos (when sharing a single PAT token).
    # When per-org GitHub App installation tokens are active, each org has its own isolated 5,000/h bucket
    # and cannot read other orgs' private repos in a single GraphQL call, so we query each org separately.
    if len(unique_repos) > 1 and not _client_uses_app_tokens() and not _is_graphql_rate_limited():
        id_to_repo: dict[str, str] = {}
        ordered_ids: list[str] = []
        all_cached = True
        for reg_repo in unique_repos:
            cached = _load_cached_release_nodes(reg_repo)
            if not cached:
                all_cached = False
                break
            for item in cached[:2]:
                nid = str(item["node_id"])
                if nid not in id_to_repo:
                    id_to_repo[nid] = reg_repo
                    ordered_ids.append(nid)
        if all_cached and ordered_ids and len(ordered_ids) <= 6:
            per_rel = max(10, min(30, 95 // len(ordered_ids)))
            gql = (
                "query($ids: [ID!]!) {"
                "  rateLimit { remaining resetAt }"
                "  nodes(ids: $ids) {"
                "    ... on Release {"
                "      id"
                "      databaseId"
                "      isDraft"
                "      tagName"
                f"      releaseAssets(last: {per_rel}) {{"
                "        nodes { id name url updatedAt }"
                "      }"
                "    }"
                "  }"
                "}"
            )
            payload = json.dumps({"query": gql, "variables": {"ids": ordered_ids}}).encode("utf-8")
            try:
                resp = _gh_json("POST", "https://api.github.com/graphql", token, body=payload)
                _update_graphql_rate_limit_from_body(resp)
                raw_nodes = (resp.get("data") or {}).get("nodes") if isinstance(resp, dict) and not resp.get("errors") else None
                if isinstance(raw_nodes, list) and len(raw_nodes) == len(ordered_ids) and all(isinstance(n, dict) and n.get("databaseId") for n in raw_nodes):
                    by_repo_rels: dict[str, list[dict]] = {r: [] for r in unique_repos}
                    for nid, node in zip(ordered_ids, raw_nodes):
                        reg_repo = id_to_repo[nid]
                        conv = _convert_graphql_release_node(reg_repo, node)
                        if conv is not None:
                            by_repo_rels[reg_repo].append(conv)
                    for reg_repo, rels in by_repo_rels.items():
                        for hs in _extract_sessions_from_releases(reg_repo, rels, token):
                            hs_copy = dict(hs)
                            hs_copy["registry_repo"] = str(hs_copy.get("registry_repo") or reg_repo)
                            caps = hs_copy.get("capabilities") or {}
                            worker_repo = str(caps.get("worker_repo") or reg_repo)
                            rid = str(hs_copy.get("run_id") or "")
                            key = (worker_repo.lower(), rid)
                            prev = by_key.get(key)
                            if prev is None or int(hs_copy.get("updated_at") or hs_copy.get("created_at") or 0) >= int(
                                prev.get("updated_at") or prev.get("created_at") or 0
                            ):
                                by_key[key] = hs_copy
                    sessions = list(by_key.values())
                    sessions.sort(key=lambda s: int(s.get("created_at") or 0), reverse=True)
                    return sessions
                elif isinstance(raw_nodes, list):
                    for nid, node in zip(ordered_ids, raw_nodes):
                        if node is None:
                            _invalidate_cached_release_nodes(id_to_repo[nid])
            except Exception:
                pass

    for reg_repo in unique_repos:
        try:
            items = list_pool_sessions(reg_repo, token)
        except Exception as exc:
            print(f"Warn: failed to list pool sessions from {reg_repo}: {exc}", file=sys.stderr)
            continue
        for hs in items:
            hs_copy = dict(hs)
            hs_copy["registry_repo"] = str(hs_copy.get("registry_repo") or reg_repo)
            caps = hs_copy.get("capabilities") or {}
            worker_repo = str(caps.get("worker_repo") or reg_repo)
            rid = str(hs_copy.get("run_id") or "")
            key = (worker_repo.lower(), rid)
            prev = by_key.get(key)
            if prev is None or int(hs_copy.get("updated_at") or hs_copy.get("created_at") or 0) >= int(
                prev.get("updated_at") or prev.get("created_at") or 0
            ):
                by_key[key] = hs_copy
    sessions = list(by_key.values())
    sessions.sort(key=lambda s: int(s.get("created_at") or 0), reverse=True)
    return sessions


def _default_min_lifetime_sec() -> int:
    for env_name in ("DEVBOX_MIN_LIFETIME_SEC", "LIVE_DESKTOP_MIN_LIFETIME_SEC"):
        raw = os.environ.get(env_name, "").strip()
        if raw:
            try:
                val = int(raw)
                if val >= 0:
                    return val
            except ValueError:
                pass
    return DEFAULT_MIN_LIFETIME_SEC


def compute_remaining_lifetime_sec(session: dict | None, *, now: float | None = None) -> int | None:
    """Compute remaining worker lifetime in seconds from start time and max_duration_sec (default 5.5h / 19800s)."""
    if not isinstance(session, dict):
        return None
    if session.get("max_duration_reached"):
        return 0
    if "remaining_lifetime_sec" in session and session.get("remaining_lifetime_sec") is not None:
        try:
            return max(0, int(session["remaining_lifetime_sec"]))
        except (TypeError, ValueError):
            pass
    if "total_remaining_sec" in session and session.get("total_remaining_sec") is not None:
        try:
            return max(0, int(float(session["total_remaining_sec"])))
        except (TypeError, ValueError):
            pass

    start_raw = session.get("started_at")
    if start_raw is None or start_raw == "" or start_raw == 0:
        start_raw = session.get("created_at")
    start_ts: float | None = None
    if isinstance(start_raw, (int, float)) and not isinstance(start_raw, bool):
        if start_raw > 0:
            start_ts = float(start_raw)
    elif isinstance(start_raw, str) and start_raw.strip():
        txt = start_raw.strip()
        try:
            val = float(txt)
            if val > 0:
                start_ts = val
        except ValueError:
            start_ts = _parse_github_iso_ts(txt)
    if start_ts is None:
        return None

    max_dur_raw = session.get("max_duration_sec")
    try:
        max_dur = (
            int(max_dur_raw)
            if max_dur_raw is not None and int(max_dur_raw) > 0
            else DEFAULT_WORKER_MAX_DURATION_SEC
        )
    except (TypeError, ValueError):
        max_dur = DEFAULT_WORKER_MAX_DURATION_SEC

    now_ts = time.time() if now is None else float(now)
    return max(0, int(max_dur - (now_ts - start_ts)))


def rank_acquire_candidates(
    sessions: list[dict],
    *,
    target_repo: str = "",
    os_mode: str = "",
    desktop: str = "",
    strict_repo: bool = False,
    min_lifetime_sec: int = DEFAULT_MIN_LIFETIME_SEC,
    now: float | None = None,
) -> list[tuple[int, str, dict]]:
    """Rank idle workers by repository affinity: active_hit (0) > warm_hit (1) > cross_org_borrow (2)."""
    want_repo = (target_repo or "").strip().lower()
    want_desktop = desktop == "true" if desktop != "" else None
    ranked: list[tuple[int, int, str, dict]] = []
    for s in sessions:
        if s.get("pool_state", "idle") != "idle" or s.get("max_duration_reached"):
            continue
        if min_lifetime_sec > 0:
            rem_life = compute_remaining_lifetime_sec(s, now=now)
            if rem_life is not None and rem_life < min_lifetime_sec:
                continue
        caps = s.get("capabilities") or {}
        if os_mode and caps.get("os") != os_mode:
            continue
        if want_desktop is not None and bool(caps.get("desktop")) != want_desktop:
            continue

        active_repo = str(caps.get("repo") or "").strip().lower()
        home_repo = str(caps.get("home_repo") or "").strip().lower()
        warm_repos = [str(r).strip().lower() for r in (caps.get("warm_repos") or []) if r]

        if not want_repo or active_repo == want_repo:
            tier = 0
            tier_name = "active_hit"
        elif want_repo in warm_repos or (home_repo and home_repo == want_repo):
            tier = 1
            tier_name = "warm_hit"
        else:
            if strict_repo:
                continue
            tier = 2
            tier_name = "cross_org_borrow"

        created = int(s.get("created_at") or 0)
        ranked.append((tier, -created, tier_name, s))

    ranked.sort(key=lambda item: (item[0], item[1]))
    return [(tier, tier_name, s) for tier, _, tier_name, s in ranked]


def _parse_github_iso_ts(raw: str | None) -> float | None:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def _is_fast_failure_run(run: dict, threshold_sec: float = BLACKHOLE_FAST_FAIL_SEC) -> bool:
    if not isinstance(run, dict):
        return False
    if str(run.get("conclusion") or "").strip().lower() != "failure":
        return False
    created = _parse_github_iso_ts(run.get("created_at"))
    updated = _parse_github_iso_ts(run.get("updated_at"))
    if created is None or updated is None:
        return False
    return (updated - created) < threshold_sec


def query_worker_loads(worker_repos: list[str], token: str) -> list[dict]:
    """Query active (in_progress + queued) live-desktop.yml run counts and recent blackhole failures in 1 REST call per repo."""
    loads: list[dict] = []
    for w_repo in list(dict.fromkeys([w.strip() for w in worker_repos if w and w.strip()])):
        try:
            w_token = _token_for_repo(w_repo, token)
            data = _gh_json(
                "GET",
                f"https://api.github.com/repos/{w_repo}/actions/workflows/live-desktop.yml/runs?per_page=30",
                w_token,
            ) or {}
            runs = [r for r in (data.get("workflow_runs") or []) if isinstance(r, dict)]
            ip_count = sum(1 for r in runs if str(r.get("status") or "").strip().lower() == "in_progress")
            q_count = sum(1 for r in runs if str(r.get("status") or "").strip().lower() == "queued")
            completed_runs = [r for r in runs if str(r.get("status") or "").strip().lower() == "completed"]
            blackhole_suspected = (
                len(completed_runs) >= BLACKHOLE_RECENT_RUN_COUNT
                and all(_is_fast_failure_run(r) for r in completed_runs[:BLACKHOLE_RECENT_RUN_COUNT])
            )
            loads.append(
                {
                    "worker_repo": w_repo,
                    "in_progress": ip_count,
                    "queued": q_count,
                    "active_total": ip_count + q_count,
                    "blackhole_suspected": blackhole_suspected,
                    "ok": True,
                }
            )
        except Exception as exc:
            loads.append(
                {
                    "worker_repo": w_repo,
                    "in_progress": 0,
                    "queued": 0,
                    "active_total": 0,
                    "blackhole_suspected": False,
                    "ok": False,
                    "error": str(exc),
                }
            )
    return loads


def select_dispatch_worker(
    loads: list[dict],
    *,
    target_repo: str = "",
    soft_limit: int = DEFAULT_PER_ORG_SOFT_LIMIT,
    excluded_workers: set[str] | list[str] | None = None,
) -> dict:
    """Choose the least-loaded healthy ci-worker org, demoting suspected blackhole repos and preferring target_repo's org on ties."""
    excluded = {str(w).strip().lower() for w in (excluded_workers or []) if w and str(w).strip()}
    healthy = [
        item
        for item in loads
        if item.get("ok") and str(item.get("worker_repo") or "").strip().lower() not in excluded
    ]
    if not healthy:
        raise RuntimeError("No healthy ci-worker repositories available for dispatch.")
    under_limit = [item for item in healthy if int(item.get("active_total") or 0) < soft_limit]
    pool = under_limit or healthy
    non_blackhole = [item for item in pool if not item.get("blackhole_suspected")]
    effective_pool = non_blackhole or pool
    target_owner = target_repo.split("/", 1)[0].strip().lower() if "/" in (target_repo or "") else ""

    def _sort_key(item: dict) -> tuple[int, int]:
        w_repo = str(item.get("worker_repo") or "")
        w_owner = w_repo.split("/", 1)[0].strip().lower() if "/" in w_repo else ""
        org_tie = 0 if (target_owner and w_owner == target_owner) else 1
        return (int(item.get("active_total") or 0), org_tie)

    return min(effective_pool, key=_sort_key)


def dispatch_live_desktop(
    worker_repo: str,
    token: str,
    *,
    os_mode: str = "linux",
    enable_desktop: str = "",
    ref: str = "",
    sha: str = "",
    idle_timeout_minutes: int | None = None,
    max_duration_minutes: int | None = None,
    transport: str = "auto",
) -> dict:
    """Trigger live-desktop.yml workflow_dispatch on the chosen ci-worker repository."""
    inputs: dict[str, str] = {
        "os_mode": os_mode,
        "transport": transport,
    }
    if enable_desktop != "":
        inputs["enable_desktop"] = enable_desktop
    if ref:
        inputs["ref"] = ref
    if sha:
        inputs["sha"] = sha
    if idle_timeout_minutes is not None:
        inputs["idle_timeout_minutes"] = str(idle_timeout_minutes)
    if max_duration_minutes is not None:
        inputs["max_duration_minutes"] = str(max_duration_minutes)

    w_token = _token_for_repo(worker_repo, token)
    body = json.dumps({"ref": "main", "inputs": inputs}, ensure_ascii=False).encode("utf-8")
    _gh_json(
        "POST",
        f"https://api.github.com/repos/{worker_repo}/actions/workflows/live-desktop.yml/dispatches",
        w_token,
        body=body,
        content_type="application/json",
    )
    return {"worker_repo": worker_repo, "inputs": inputs}


def check_dispatched_run_status(
    worker_repo: str,
    token: str,
    *,
    dispatched_after_epoch: float,
    skew_sec: float = 10.0,
) -> dict | None:
    """Inspect the latest workflow_dispatch live-desktop.yml run using ETag conditional GET (304 = 0 REST cost)."""
    token = _token_for_repo(worker_repo, token)
    url = f"https://api.github.com/repos/{worker_repo}/actions/workflows/live-desktop.yml/runs?event=workflow_dispatch&per_page=5"
    cached = _REST_ETAG_CACHE.get(url)
    etag_in = cached[0] if cached else None
    try:
        status, resp_data, etag_out = _gh_json_conditional("GET", url, token, etag=etag_in)
        if status == 304 and cached is not None:
            data = cached[1] if isinstance(cached[1], dict) else {}
        else:
            data = resp_data if isinstance(resp_data, dict) else {}
            if etag_out:
                _REST_ETAG_CACHE[url] = (etag_out, data)
    except Exception:
        return None
    runs = data.get("workflow_runs") or []
    cutoff = dispatched_after_epoch - skew_sec
    for run in runs:
        if not isinstance(run, dict):
            continue
        created_ts = _parse_github_iso_ts(run.get("created_at"))
        if created_ts is None or created_ts < cutoff:
            continue
        return {
            "id": run.get("id"),
            "status": str(run.get("status") or "").strip().lower(),
            "conclusion": str(run.get("conclusion") or "").strip().lower(),
            "html_url": str(run.get("html_url") or ""),
            "created_at": run.get("created_at"),
            "updated_at": run.get("updated_at"),
        }
    return None


def _discover_pool_sessions(registry_repos: list[str], token: str) -> list[dict]:
    if len(registry_repos) == 1:
        return list_pool_sessions(registry_repos[0], token)
    return list_federated_pool_sessions(registry_repos, token)


def _try_acquire_candidates(
    ranked: list[tuple[int, str, dict]],
    *,
    registry_repos: list[str],
    payload: dict,
    target_repo: str,
    gh_token: str,
    no_cache: bool = False,
    deadline: float | None = None,
    probe_timeout_sec: int = ACQUIRE_PROBE_TIMEOUT_SEC,
    zombie_skip_until: dict[str, float] | None = None,
) -> dict | None:
    """Attempt atomic POST /pool/acquire across ranked idle workers with short probe timeouts and deadline enforcement."""
    for _tier, tier_name, hs in ranked:
        now = time.monotonic()
        if deadline is not None:
            remaining = deadline - now
            if remaining <= 0:
                break
            req_timeout = max(1, min(int(probe_timeout_sec), int(remaining) if remaining >= 1 else 1))
        else:
            req_timeout = max(1, int(probe_timeout_sec))

        run_id = str(hs.get("run_id") or "")
        if zombie_skip_until is not None and run_id and zombie_skip_until.get(run_id, 0.0) > now:
            continue

        reg_repo = str(hs.get("registry_repo") or registry_repos[0])
        try:
            raw, _ = call_bridge(
                hs,
                "POST",
                "/pool/acquire",
                repo=reg_repo,
                gh_token=gh_token,
                payload=payload,
                timeout=req_timeout,
            )
            res = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            print(
                f"Warn: acquire probe failed for run {hs.get('run_id')} on {reg_repo}: {exc}",
                file=sys.stderr,
            )
            if zombie_skip_until is not None and run_id:
                zombie_skip_until[run_id] = time.monotonic() + ZOMBIE_PROBE_COOLDOWN_SEC
            continue
        if isinstance(res, dict) and res.get("ok"):
            caps = hs.get("capabilities") or {}
            res["run_id"] = hs.get("run_id")
            res["registry_repo"] = reg_repo
            res["worker_repo"] = caps.get("worker_repo", "")
            res["affinity_tier"] = tier_name
            active = str(caps.get("repo") or "").strip().lower()
            res["needs_repo_switch"] = bool(target_repo and active and active != target_repo.lower())
            if res.get("remaining_lifetime_sec") is None:
                res["remaining_lifetime_sec"] = compute_remaining_lifetime_sec(hs)
            if hs.get("run_id") and not no_cache:
                save_cached_handshake(str(hs["run_id"]), hs)
            return res
    return None


def auto_dispatch_and_acquire(
    *,
    registry_repos: list[str],
    worker_repos: list[str],
    gh_token: str,
    payload: dict,
    target_repo: str = "",
    os_mode: str = "",
    desktop: str = "",
    strict_repo: bool = False,
    min_lifetime_sec: int = DEFAULT_MIN_LIFETIME_SEC,
    soft_limit: int = DEFAULT_PER_ORG_SOFT_LIMIT,
    wait_timeout_sec: int = DEFAULT_AUTO_DISPATCH_WAIT_TIMEOUT_SEC,
    poll_interval_sec: float = DEFAULT_AUTO_DISPATCH_POLL_INTERVAL_SEC,
    idle_timeout_minutes: int = DEFAULT_AUTO_DISPATCH_IDLE_TIMEOUT_MINUTES,
    transport: str = "auto",
    no_cache: bool = False,
    probe_timeout_sec: int = ACQUIRE_PROBE_TIMEOUT_SEC,
    zombie_skip_until: dict[str, float] | None = None,
) -> tuple[int, dict]:
    """Select least-loaded org under soft_limit, dispatch live-desktop.yml with fast-fail cross-org fallback, and poll until deadline."""
    wait_timeout = max(0, int(wait_timeout_sec))
    poll_interval = max(1.0, float(poll_interval_sec))
    idle_minutes = max(MIN_AUTO_DISPATCH_IDLE_TIMEOUT_MINUTES, int(idle_timeout_minutes))
    dispatch_os = os_mode or "linux"

    deadline = time.monotonic() + wait_timeout
    loads = query_worker_loads(worker_repos, gh_token)
    excluded_workers: set[str] = set()
    fallback_attempts: list[dict] = []
    skip_map = zombie_skip_until if zombie_skip_until is not None else {}

    def _dispatch_next_worker() -> tuple[str | None, float, dict | None]:
        while True:
            try:
                chosen = select_dispatch_worker(
                    loads,
                    target_repo=target_repo,
                    soft_limit=soft_limit,
                    excluded_workers=excluded_workers,
                )
            except RuntimeError as exc:
                return None, 0.0, {
                    "ok": False,
                    "error": str(exc),
                    "reason": "all_workers_failed" if fallback_attempts else "no_healthy_workers",
                    "auto_dispatched": bool(fallback_attempts),
                    "soft_limit": soft_limit,
                    "wait_timeout": wait_timeout,
                    "loads": loads,
                    "fallback_attempts": fallback_attempts,
                }

            if int(chosen.get("active_total") or 0) >= soft_limit:
                return None, 0.0, {
                    "ok": False,
                    "error": (
                        f"All healthy ci-worker organizations reached per-org soft limit ({soft_limit}); "
                        "refusing auto-dispatch."
                    ),
                    "reason": "soft_limit_reached",
                    "auto_dispatched": bool(fallback_attempts),
                    "soft_limit": soft_limit,
                    "wait_timeout": wait_timeout,
                    "loads": loads,
                    "fallback_attempts": fallback_attempts,
                }

            candidate = str(chosen["worker_repo"])
            dispatched_at = time.time()
            try:
                dispatch_live_desktop(
                    candidate,
                    gh_token,
                    os_mode=dispatch_os,
                    enable_desktop=desktop,
                    idle_timeout_minutes=idle_minutes,
                    transport=transport,
                )
            except Exception as exc:
                print(
                    f"Warn: failed to auto-dispatch live-desktop.yml on {candidate}: {exc}; trying next org...",
                    file=sys.stderr,
                )
                excluded_workers.add(candidate.lower())
                fallback_attempts.append(
                    {
                        "worker_repo": candidate,
                        "reason": "dispatch_failed",
                        "error": str(exc),
                    }
                )
                continue

            print(
                f"Info: no matching idle worker; auto-dispatched {candidate} "
                f"(os={dispatch_os}, desktop={desktop or 'auto'}, idle={idle_minutes}m). "
                f"Polling up to {max(0, int(deadline - time.monotonic()))}s...",
                file=sys.stderr,
            )
            return candidate, dispatched_at, None

    dispatched_worker, dispatched_at_epoch, init_err = _dispatch_next_worker()
    if init_err is not None or not dispatched_worker:
        return 1, init_err or {
            "ok": False,
            "error": "Unable to auto-dispatch any worker.",
            "reason": "dispatch_failed",
            "auto_dispatched": False,
            "soft_limit": soft_limit,
            "wait_timeout": wait_timeout,
            "loads": loads,
            "fallback_attempts": fallback_attempts,
        }

    auto_poll_iter = 0
    auto_started_mono = time.monotonic()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        elapsed_auto = time.monotonic() - auto_started_mono
        cur_interval = poll_interval
        if elapsed_auto >= 90.0:
            cur_interval = max(poll_interval, 15.0)
        elif elapsed_auto >= 30.0:
            cur_interval = max(poll_interval, 12.0)
        time.sleep(min(cur_interval, remaining))
        auto_poll_iter += 1
        sessions = _discover_pool_sessions(registry_repos, gh_token)
        ranked = rank_acquire_candidates(
            sessions,
            target_repo=target_repo,
            os_mode=os_mode,
            desktop=desktop,
            strict_repo=strict_repo,
            min_lifetime_sec=min_lifetime_sec,
        )
        res = _try_acquire_candidates(
            ranked,
            registry_repos=registry_repos,
            payload=payload,
            target_repo=target_repo,
            gh_token=gh_token,
            no_cache=no_cache,
            deadline=deadline,
            probe_timeout_sec=probe_timeout_sec,
            zombie_skip_until=skip_map,
        )
        if res is not None:
            res["auto_dispatched"] = True
            res["dispatched_worker_repo"] = dispatched_worker
            if fallback_attempts:
                res["fallback_attempts"] = fallback_attempts
            return 0, res

        if deadline - time.monotonic() <= 0:
            break


        run_info = check_dispatched_run_status(
            dispatched_worker,
            gh_token,
            dispatched_after_epoch=dispatched_at_epoch,
        )
        if run_info and run_info.get("status") == "completed" and run_info.get("conclusion") != "success":
            conclusion = run_info.get("conclusion") or "unknown"
            print(
                f"Warn: auto-dispatched live-desktop.yml on {dispatched_worker} ended with "
                f"conclusion={conclusion!r} (run {run_info.get('id')}); failing over to next healthy org...",
                file=sys.stderr,
            )
            excluded_workers.add(dispatched_worker.lower())
            fallback_attempts.append(
                {
                    "worker_repo": dispatched_worker,
                    "reason": "run_failed",
                    "run_id": run_info.get("id"),
                    "conclusion": conclusion,
                    "html_url": run_info.get("html_url", ""),
                }
            )
            next_worker, next_ts, fb_err = _dispatch_next_worker()
            if fb_err is not None or not next_worker:
                out_err = fb_err or {
                    "ok": False,
                    "error": "All candidate ci-worker organizations failed during auto-dispatch fallback.",
                    "reason": "all_workers_failed",
                    "auto_dispatched": True,
                    "soft_limit": soft_limit,
                    "wait_timeout": wait_timeout,
                    "loads": loads,
                    "fallback_attempts": fallback_attempts,
                }
                out_err.setdefault("dispatched_worker_repo", dispatched_worker)
                return 1, out_err
            dispatched_worker = next_worker
            dispatched_at_epoch = next_ts

    return 1, {
        "ok": False,
        "error": (
            f"Timed out after {wait_timeout}s waiting for a matching idle worker "
            f"after auto-dispatching {dispatched_worker}."
        ),
        "reason": "wait_timeout",
        "auto_dispatched": True,
        "dispatched_worker_repo": dispatched_worker,
        "soft_limit": soft_limit,
        "wait_timeout": wait_timeout,
        "loads": loads,
        "fallback_attempts": fallback_attempts,
    }


def fetch_handshake(repo: str, run_id: str, token: str) -> dict | None:
    token = _token_for_repo(repo, token)
    target_name = f"session-{run_id}.json"
    releases = _fetch_session_releases(repo, token, asset_name=target_name)
    best: dict | None = None
    for rel in _iter_session_draft_releases(releases):
        for asset in rel.get("assets") or []:
            if asset.get("name") == target_name:
                try:
                    hs = _download_asset_json(asset["url"], token)
                except Exception:
                    continue
                if isinstance(hs, dict):
                    hs.setdefault("registry_repo", repo)
                    if best is None or int(hs.get("updated_at") or 0) >= int(best.get("updated_at") or 0):
                        best = hs
    return best


def fetch_handshake_federated(registry_repos: list[str], run_id: str, token: str) -> dict | None:
    for reg_repo in list(dict.fromkeys([r.strip() for r in registry_repos if r and r.strip()])):
        try:
            hs = fetch_handshake(reg_repo, run_id, token)
            if hs:
                return hs
        except Exception:
            continue
    return None


def wait_for_handshake(repo: str, run_id: str, token: str, timeout_sec: int = 180) -> dict:
    token = _token_for_repo(repo, token)
    deadline = time.time() + timeout_sec
    target_name = f"session-{run_id}.json"
    while time.time() < deadline:
        releases = _fetch_session_releases(repo, token, asset_name=target_name)
        for rel in _iter_session_draft_releases(releases):
            for asset in rel.get("assets") or []:
                if asset.get("name") == target_name:
                    hs = _download_asset_json(asset["url"], token)
                    if isinstance(hs, dict):
                        hs.setdefault("registry_repo", repo)
                    return hs
        _wfh_idx = locals().get("_wfh_idx", 0)
        _wfh_sched = (5.0, 6.0, 8.0, 10.0, 12.0)
        time.sleep(_wfh_sched[min(_wfh_idx, len(_wfh_sched) - 1)])
        _wfh_idx += 1
    raise TimeoutError(f"Timed out waiting for session-{run_id}.json on {repo}")


def _handshake_cache_dir() -> str:
    return os.path.expanduser(
        os.environ.get("PENGJ_DEVBOX_CACHE_DIR", "").strip() or "~/.cache/pengj-live-devbox"
    )


def _handshake_cache_path(run_id: str) -> str:
    safe_id = re.sub(r"[^A-Za-z0-9._-]", "_", str(run_id))
    return os.path.join(_handshake_cache_dir(), f"session-{safe_id}.json")


def load_cached_handshake(run_id: str, *, ttl_sec: int = HANDSHAKE_CACHE_TTL_SEC) -> dict | None:
    if not run_id:
        return None
    path = _handshake_cache_path(run_id)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            obj = json.load(fh)
        if not isinstance(obj, dict):
            return None
        cached_at = float(obj.get("_cached_at") or 0)
        if (time.time() - cached_at) > ttl_sec:
            return None
        hs = obj.get("handshake")
        if isinstance(hs, dict) and str(hs.get("run_id") or "") == str(run_id):
            return hs
    except Exception:
        return None
    return None


def save_cached_handshake(run_id: str, hs: dict) -> None:
    if not run_id or not isinstance(hs, dict):
        return
    try:
        cdir = _handshake_cache_dir()
        os.makedirs(cdir, mode=0o700, exist_ok=True)
        path = _handshake_cache_path(run_id)
        tmp = f"{path}.{os.getpid()}.tmp"
        payload = {"_cached_at": time.time(), "handshake": hs}
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    except Exception:
        pass


def invalidate_cached_handshake(run_id: str) -> None:
    if not run_id:
        return
    try:
        path = _handshake_cache_path(run_id)
        if os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


def _detect_repo_slug_from_workdir(workdir: str) -> str:
    try:
        url = subprocess.check_output(
            ["git", "remote", "get-url", "origin"],
            cwd=workdir,
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=10,
        ).strip()
    except Exception:
        return ""
    m = re.search(r"github\.com[:/]([A-Za-z0-9._-]+/[A-Za-z0-9._-]+?)(?:\.git)?$", url)
    return m.group(1) if m else ""


def _resolve_local_base_sha(workdir: str, base_ref: str = "") -> str:
    if base_ref:
        return subprocess.check_output(
            ["git", "rev-parse", base_ref], cwd=workdir, text=True, timeout=15
        ).strip()
    for argv in (
        ["git", "rev-parse", "@{u}"],
        ["git", "merge-base", "HEAD", "origin/main"],
        ["git", "merge-base", "HEAD", "origin/master"],
        ["git", "rev-parse", "HEAD"],
    ):
        proc = subprocess.run(
            argv, cwd=workdir, capture_output=True, text=True, timeout=15
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    raise RuntimeError(f"Could not determine git base SHA in {workdir!r}")



_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def _normalize_submodule_relpath(raw_path: str) -> str:
    norm = (raw_path or "").strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.rstrip("/")
    if not norm or norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        return ""
    parts = [p for p in norm.split("/") if p]
    if any(p in (".", "..") for p in parts):
        return ""
    return "/".join(parts)


def _is_valid_non_zero_sha(sha: str) -> bool:
    s = (sha or "").strip()
    return bool(_HEX_SHA_RE.fullmatch(s)) and set(s) != {"0"}


def _resolve_submodule_target_sha(workdir: str, submod_path: str, dst_sha: str) -> str:
    if _is_valid_non_zero_sha(dst_sha):
        return dst_sha.strip()
    sub_abs = os.path.join(workdir, *submod_path.split("/"))
    if os.path.exists(os.path.join(sub_abs, ".git")):
        proc = subprocess.run(
            ["git", "-C", sub_abs, "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode == 0 and _is_valid_non_zero_sha(proc.stdout):
            return proc.stdout.strip()
    stage_proc = subprocess.run(
        ["git", "ls-files", "--stage", "--", submod_path],
        cwd=workdir,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if stage_proc.returncode == 0:
        for line in stage_proc.stdout.splitlines():
            # Format: "<mode> <sha> <stage>\t<path>"
            parts = line.split()
            if len(parts) >= 2 and parts[0] == "160000" and _is_valid_non_zero_sha(parts[1]):
                return parts[1].strip()
    head_proc = subprocess.run(
        ["git", "rev-parse", f"HEAD:{submod_path}"],
        cwd=workdir,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if head_proc.returncode == 0 and _is_valid_non_zero_sha(head_proc.stdout):
        return head_proc.stdout.strip()
    return ""


def detect_changed_submodules(workdir: str, base_sha: str) -> list[tuple[str, str]]:
    """Detect changed gitlink (mode 160000) entries relative to base_sha in workdir.

    Returns deduplicated (submodule_path, target_sha) pairs for added or modified
    submodules whose target commit differs from base_sha.
    """
    wd = os.path.abspath(os.path.expanduser(workdir or "."))
    proc = subprocess.run(
        ["git", "diff", "--raw", "--no-abbrev", "--no-renames", "-z", base_sha],
        cwd=wd,
        capture_output=True,
        timeout=30,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git diff --raw {base_sha} failed: {err}")

    tokens = proc.stdout.split(b"\x00")
    results: list[tuple[str, str]] = []
    seen: set[str] = set()
    i = 0
    while i + 1 < len(tokens):
        meta_raw = tokens[i]
        path_raw = tokens[i + 1]
        i += 2
        if not meta_raw or not path_raw:
            continue
        meta = meta_raw.decode("utf-8", errors="replace").strip()
        if not meta.startswith(":"):
            continue
        parts = meta[1:].split()
        if len(parts) < 5:
            continue
        src_mode, dst_mode, src_sha, dst_sha, status = parts[:5]
        if dst_mode != "160000" or status.startswith("D"):
            continue
        sub_path = _normalize_submodule_relpath(path_raw.decode("utf-8", errors="surrogateescape"))
        if not sub_path or sub_path in seen:
            continue
        target_sha = _resolve_submodule_target_sha(wd, sub_path, dst_sha)
        if not _is_valid_non_zero_sha(target_sha):
            continue
        if (
            src_mode == "160000"
            and _is_valid_non_zero_sha(src_sha)
            and target_sha.lower() == src_sha.strip().lower()
        ):
            continue
        seen.add(sub_path)
        results.append((sub_path, target_sha))
    return results


def _handshake_os_mode(hs: dict | None) -> str:
    if not isinstance(hs, dict):
        return "linux"
    caps = hs.get("capabilities") if isinstance(hs.get("capabilities"), dict) else {}
    raw = str(caps.get("os") or hs.get("os") or "linux").strip().lower()
    return "windows" if raw == "windows" else "linux"


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def build_submodule_sync_command(
    submodules: list[tuple[str, str]],
    *,
    os_mode: str = "linux",
    cwd: str = "",
) -> str:
    """Build a shell command prelude to sync remote submodule checkouts to target SHAs.

    Skips cleanly when a submodule is already at target_sha; otherwise fetches and
    checks out target_sha (falling back to `git submodule update --init` if
    uninitialized or if the commit is not yet fetched).
    """
    if not submodules:
        return ""
    norm_cwd = _normalize_submodule_relpath(cwd) if (cwd or "").strip() else ""
    is_win = (os_mode or "").strip().lower() == "windows"
    steps: list[str] = []
    for raw_path, raw_sha in submodules:
        sub_path = _normalize_submodule_relpath(raw_path)
        if not sub_path:
            raise ValueError(f"Unsafe submodule path: {raw_path!r}")
        sha = (raw_sha or "").strip()
        if not _is_valid_non_zero_sha(sha):
            raise ValueError(f"Unsafe submodule SHA: {raw_sha!r}")
        sub_from_cwd = posixpath.relpath(sub_path, norm_cwd) if norm_cwd else sub_path
        root_from_cwd = posixpath.relpath(".", norm_cwd) if norm_cwd else ""
        if is_win:
            q_sub = _ps_quote(sub_from_cwd)
            q_sub_root = _ps_quote(sub_path)
            q_sha = _ps_quote(sha)
            init_cmd = (
                f"git -C {_ps_quote(root_from_cwd)} submodule update --init -- {q_sub_root}"
                if root_from_cwd
                else f"git submodule update --init -- {q_sub_root}"
            )
            step = (
                f"if ((git -C {q_sub} rev-parse HEAD 2>$null) -ne {q_sha}) {{ "
                f"git -C {q_sub} fetch origin {q_sha}; "
                f"if ($LASTEXITCODE -eq 0) {{ git -C {q_sub} checkout --detach {q_sha} }}; "
                f"if ($LASTEXITCODE -ne 0) {{ "
                f"{init_cmd}; "
                f"git -C {q_sub} checkout --detach {q_sha}; "
                f"if ($LASTEXITCODE -ne 0) {{ git -C {q_sub} fetch origin {q_sha}; "
                f"if ($LASTEXITCODE -ne 0) {{ git -C {q_sub} fetch origin }}; "
                f"if ($LASTEXITCODE -eq 0) {{ git -C {q_sub} checkout --detach {q_sha} }} }} }}; "
                f"if ($LASTEXITCODE -ne 0) {{ exit $LASTEXITCODE }} }}"
            )
        else:
            q_sub = shlex.quote(sub_from_cwd)
            q_sub_root = shlex.quote(sub_path)
            q_sha = shlex.quote(sha)
            init_cmd = (
                f"git -C {shlex.quote(root_from_cwd)} submodule update --init -- {q_sub_root}"
                if root_from_cwd
                else f"git submodule update --init -- {q_sub_root}"
            )
            step = (
                f'if [ "$(git -C {q_sub} rev-parse HEAD 2>/dev/null)" != {q_sha} ]; then '
                f"(git -C {q_sub} fetch origin {q_sha} && git -C {q_sub} checkout --detach {q_sha}) "
                f"|| ({init_cmd} && (git -C {q_sub} checkout --detach {q_sha} "
                f"|| ((git -C {q_sub} fetch origin {q_sha} || git -C {q_sub} fetch origin) "
                f"&& git -C {q_sub} checkout --detach {q_sha}))); fi"
            )
        steps.append(step)
    return "; ".join(steps) if is_win else " && ".join(steps)


def wrap_command_with_submodule_sync(
    command: str,
    submodules: list[tuple[str, str]],
    *,
    os_mode: str = "linux",
    cwd: str = "",
) -> str:
    prelude = build_submodule_sync_command(submodules, os_mode=os_mode, cwd=cwd)
    if not prelude:
        return command
    if (os_mode or "").strip().lower() == "windows":
        return f"{prelude}; {command}"
    return f"{prelude} && {command}"


def pack_workspace_delta(
    workdir: str,
    *,
    base_ref: str = "",
    target_repo: str = "",
    clean_first: bool = True,
) -> dict:
    """Pack local tracked changes (including unpushed commits + staged/unstaged) and untracked files
    into a compact gzipped delta payload for 1-round-trip remote sync."""
    wd = os.path.abspath(os.path.expanduser(workdir or "."))
    base_sha = _resolve_local_base_sha(wd, base_ref=base_ref)

    diff_proc = subprocess.run(
        ["git", "diff", "--binary", base_sha],
        cwd=wd,
        capture_output=True,
        timeout=60,
    )
    if diff_proc.returncode != 0:
        err = diff_proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git diff --binary {base_sha} failed: {err}")
    patch_raw = diff_proc.stdout
    if len(patch_raw) > MAX_LOCAL_DELTA_RAW_BYTES:
        raise ValueError(
            f"Local diff exceeds {MAX_LOCAL_DELTA_RAW_BYTES} bytes ({len(patch_raw)} bytes); "
            "push branch and use 'sync git_ref' for large binary diffs."
        )

    ls_proc = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        cwd=wd,
        capture_output=True,
        timeout=30,
    )
    if ls_proc.returncode != 0:
        err = ls_proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git ls-files --others failed: {err}")

    untracked_paths = [
        p.decode("utf-8", errors="surrogateescape")
        for p in ls_proc.stdout.split(b"\x00")
        if p
    ]
    untracked_tar_gz_b64 = ""
    untracked_count = 0
    total_untracked_raw = 0
    if untracked_paths:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=6) as tf:
            for rel in untracked_paths:
                norm = rel.replace("\\", "/").lstrip("./")
                top = norm.split("/", 1)[0]
                if not norm or top in (".git", "target"):
                    continue
                full = os.path.join(wd, rel)
                if not os.path.isfile(full) or os.path.islink(full):
                    continue
                size = os.path.getsize(full)
                total_untracked_raw += size
                if total_untracked_raw > MAX_LOCAL_DELTA_RAW_BYTES:
                    raise ValueError(
                        f"Untracked files exceed {MAX_LOCAL_DELTA_RAW_BYTES} bytes limit; "
                        "clean build artifacts or commit & push via 'sync git_ref'."
                    )
                tf.add(full, arcname=norm, recursive=False)
                untracked_count += 1
        if untracked_count > 0:
            untracked_tar_gz_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    payload: dict = {
        "action": "workspace_delta",
        "base_sha": base_sha,
        "clean_first": bool(clean_first),
    }
    resolved_repo = (target_repo or "").strip() or _detect_repo_slug_from_workdir(wd)
    if resolved_repo:
        payload["repo"] = resolved_repo
    if patch_raw:
        payload["patch_gz_b64"] = base64.b64encode(gzip.compress(patch_raw, compresslevel=6)).decode("ascii")
    if untracked_tar_gz_b64:
        payload["untracked_tar_gz_b64"] = untracked_tar_gz_b64
    submodule_updates = detect_changed_submodules(wd, base_sha)
    if submodule_updates:
        payload["submodule_updates"] = [
            {"path": sub_path, "sha": target_sha}
            for sub_path, target_sha in submodule_updates
        ]
    return payload


def call_bridge(
    handshake: dict,
    method: str,
    path: str,
    *,
    repo: str = "",
    gh_token: str = "",
    payload: dict | None = None,
    timeout: int = 120,
) -> tuple[bytes, str]:
    relay_repo = str(handshake.get("registry_repo") or repo).strip()
    gh_token = _token_for_repo(relay_repo, gh_token) if relay_repo else gh_token
    transport = (handshake.get("transport") or ("cloudflared" if handshake.get("url") else "github-relay")).lower()
    grace_sec = 30 if timeout > 20 else 0
    overall_deadline = time.monotonic() + max(1, int(timeout)) + grace_sec
    if handshake.get("cloudflared_blocked") and handshake.get("relay_fallback", True) and relay_repo and gh_token:
        transport = "github-relay"
    if transport == "cloudflared":
        url = handshake["url"].rstrip("/") + path
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {
            "Authorization": f"Bearer {handshake['token']}",
            "User-Agent": UA,
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_resp = resp.read()
                ct_resp = resp.headers.get("Content-Type", "")
                ct_low = ct_resp.lower()
                if ct_low.startswith(("image/", "video/", "application/octet-stream")):
                    return raw_resp, ct_resp
                is_valid_json = False
                if raw_resp:
                    try:
                        parsed = json.loads(raw_resp.decode("utf-8", errors="replace"))
                        is_valid_json = isinstance(parsed, dict) and "ok" in parsed
                    except Exception:
                        is_valid_json = False
                if is_valid_json:
                    return raw_resp, ct_resp
                if handshake.get("relay_fallback", True) and relay_repo and gh_token:
                    print(
                        "Warn: cloudflared returned empty/non-JSON response; falling back to github-relay.",
                        file=sys.stderr,
                    )
                    if handshake.get("run_id"):
                        save_cached_handshake(str(handshake["run_id"]), {**handshake, "cloudflared_blocked": True})
                else:
                    return raw_resp, ct_resp
        except urllib.error.HTTPError as err:
            body = err.read()
            is_bridge_json = False
            try:
                parsed = json.loads(body.decode("utf-8", errors="replace"))
                is_bridge_json = isinstance(parsed, dict) and "ok" in parsed
            except Exception:
                is_bridge_json = False
            if is_bridge_json:
                return body, "application/json"
            if handshake.get("relay_fallback", True) and relay_repo and gh_token:
                print(
                    f"Warn: cloudflared blocked/unavailable (HTTP {err.code}); falling back to github-relay.",
                    file=sys.stderr,
                )
                if handshake.get("run_id"):
                    save_cached_handshake(str(handshake["run_id"]), {**handshake, "cloudflared_blocked": True})
            else:
                return body, "application/json"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if handshake.get("relay_fallback", True) and relay_repo and gh_token:
                print(
                    f"Warn: cloudflared unreachable ({exc}); falling back to github-relay.",
                    file=sys.stderr,
                )
                if handshake.get("run_id"):
                    save_cached_handshake(str(handshake["run_id"]), {**handshake, "cloudflared_blocked": True})
            else:
                raise

    run_id = str(handshake["run_id"])
    req_id = f"{int(time.time() * 1000)}-{secrets.token_hex(3)}"
    rel_id = handshake.get("release_id")
    rel_node_id = str(handshake.get("release_node_id") or "").strip()
    upload_base = str(handshake.get("upload_base") or "").strip()

    def _resolve_relay_release() -> tuple[int, str, str]:
        releases = _fetch_session_releases(relay_repo, gh_token, asset_name=f"session-{run_id}.json")
        matched = _iter_session_draft_releases(releases)
        for rel in matched:
            for asset in rel.get("assets") or []:
                if asset.get("name") == f"session-{run_id}.json":
                    return rel["id"], str(rel["upload_url"]).split("{", 1)[0], str(rel.get("node_id") or "")
        if matched:
            return matched[0]["id"], str(matched[0]["upload_url"]).split("{", 1)[0], str(matched[0].get("node_id") or "")
        raise RuntimeError(f"Draft release '{SESSION_RELEASE_TAG}' not found on {relay_repo}")

    if not rel_id or not upload_base:
        rel_id, upload_base, rel_node_id = _resolve_relay_release()
    cmd_asset_name = f"cmd-{run_id}-{req_id}.json"
    cmd_body = json.dumps(
        {"method": method, "path": path, "payload": payload, "timeout": timeout},
        ensure_ascii=False,
    ).encode("utf-8")
    try:
        _gh_json(
            "POST",
            f"{upload_base}?name={urllib.parse.quote(cmd_asset_name)}",
            gh_token,
            body=cmd_body,
            content_type="application/json",
        )
    except urllib.error.HTTPError as post_err:
        if post_err.code == 404:
            _invalidate_cached_release_nodes(relay_repo)
            rel_id, upload_base, rel_node_id = _resolve_relay_release()
            _gh_json(
                "POST",
                f"{upload_base}?name={urllib.parse.quote(cmd_asset_name)}",
                gh_token,
                body=cmd_body,
                content_type="application/json",
            )
        else:
            raise

    resp_prefix = f"resp-{run_id}-{req_id}."
    assets_url = f"https://api.github.com/repos/{relay_repo}/releases/{rel_id}/assets?per_page=100"
    etag: str | None = None
    poll_idx = 0
    using_rest_fallback = _is_graphql_rate_limited()
    while time.monotonic() < overall_deadline:
        rem_relay = overall_deadline - time.monotonic()
        if rem_relay <= 0:
            break
        sleep_s = _compute_relay_client_sleep(poll_idx, rem_relay, using_rest=using_rest_fallback)
        poll_idx += 1
        time.sleep(sleep_s)
        assets = _fetch_relay_assets_graphql(
            relay_repo, gh_token, release_id=rel_id, release_node_id=rel_node_id
        )
        if assets is None:
            using_rest_fallback = True
            try:
                status, data, etag = _gh_json_conditional("GET", assets_url, gh_token, etag=etag)
            except urllib.error.HTTPError as poll_err:
                if poll_err.code in (404, 502, 503):
                    etag = None
                    continue
                raise
            if status == 304:
                continue
            assets = data or []
        hit = next((a for a in assets if str(a.get("name") or "").startswith(resp_prefix)), None)
        if hit:
            dl_headers = {
                "Accept": "application/octet-stream",
                "Accept-Encoding": "gzip",
                "User-Agent": UA,
            }
            if urllib.parse.urlparse(hit["url"]).netloc == "api.github.com":
                dl_headers["Authorization"] = f"Bearer {gh_token}"
            dl_req = urllib.request.Request(hit["url"], headers=dl_headers)
            opener = urllib.request.build_opener(_NoAuthRedirect())
            raw = b""
            try:
                for _attempt in range(4):
                    try:
                        with opener.open(dl_req, timeout=60) as dl_resp:
                            raw = _decode_resp_bytes(dl_resp)
                        break
                    except urllib.error.HTTPError as dl_err:
                        if dl_err.code in (404, 502, 503) and _attempt < 3:
                            time.sleep(0.6 * (_attempt + 1))
                            continue
                        raise
            finally:
                asset_id = hit.get("id")
                if asset_id is not None and str(asset_id).isdigit():
                    try:
                        _gh_json("DELETE", f"https://api.github.com/repos/{relay_repo}/releases/assets/{asset_id}", gh_token)
                    except Exception:
                        pass
            hname = str(hit["name"]).lower()
            if hname.endswith(".mp4"):
                ct = "video/mp4"
            elif hname.endswith(".webp"):
                ct = "image/webp"
            elif hname.endswith(".gif"):
                ct = "image/gif"
            elif hname.endswith(".png"):
                ct = "image/png"
            else:
                ct = "application/json"
            return raw, ct
    raise TimeoutError(f"Timed out waiting for relay response {resp_prefix}* on {relay_repo}")


_TTL_PART_RE = re.compile(r"(\d+)\s*([hms])", re.IGNORECASE)


def parse_ttl_seconds(raw: str | int) -> int:
    """Parse a TTL duration given as integer seconds or human units (e.g. '10m', '300s', '1h30m')."""
    if isinstance(raw, bool):
        raise ValueError(f"Invalid TTL duration: {raw!r}")
    if isinstance(raw, int):
        if raw <= 0:
            raise ValueError(f"TTL must be positive, got {raw}")
        return raw
    text = str(raw or "").strip()
    if not text:
        raise ValueError("TTL duration cannot be empty.")
    if text.isdigit():
        sec = int(text)
        if sec <= 0:
            raise ValueError(f"TTL must be positive, got {sec}")
        return sec
    pos = 0
    total = 0
    units = {"h": 3600, "m": 60, "s": 1}
    for m in _TTL_PART_RE.finditer(text):
        if text[pos:m.start()].strip():
            raise ValueError(f"Invalid TTL duration: {raw!r} (expected seconds like 600 or duration like 10m, 1h30m)")
        total += int(m.group(1)) * units[m.group(2).lower()]
        pos = m.end()
    if pos == 0 or text[pos:].strip() or total <= 0:
        raise ValueError(f"Invalid TTL duration: {raw!r} (expected seconds like 600 or duration like 10m, 1h30m)")
    return total


def _extract_lease_fields(data: dict | None, *, now: float | None = None) -> tuple[str | None, int | None]:
    """Extract (lease_owner, lease_remaining_sec) from a bridge response or status dict."""
    if not isinstance(data, dict):
        return None, None
    has_owner = "lease_owner" in data
    has_rem = "lease_remaining_sec" in data and data.get("lease_remaining_sec") is not None
    has_exp = "lease_expires_at" in data and data.get("lease_expires_at") is not None
    if not (has_owner or has_rem or has_exp):
        return None, None

    owner = str(data.get("lease_owner") or "") if has_owner else None
    remaining: int | None = None
    if has_rem:
        try:
            remaining = max(0, int(data["lease_remaining_sec"]))
        except (TypeError, ValueError):
            remaining = None
    elif has_exp:
        try:
            exp = int(data["lease_expires_at"])
            now_ts = time.time() if now is None else float(now)
            remaining = max(0, int(exp - now_ts)) if exp > 0 else 0
        except (TypeError, ValueError):
            remaining = None
    return owner, remaining


def _can_query_direct_bridge_status(hs: dict | None) -> bool:
    """True only when /status can be queried over direct HTTP without any GitHub REST API calls."""
    if not isinstance(hs, dict):
        return False
    if hs.get("cloudflared_blocked"):
        return False
    url = str(hs.get("url") or "").strip()
    if not url:
        return False
    transport = str(hs.get("transport") or "cloudflared").strip().lower()
    return transport == "cloudflared"


def _apply_cargo_lock_diff_gz_b64(workdir: str, diff_gz_b64: str) -> tuple[bool, str]:
    """Decode a gzipped base64 unified diff for Cargo.lock and apply it to local workdir."""
    try:
        diff_bytes = gzip.decompress(base64.b64decode(diff_gz_b64.encode("ascii")))
    except Exception as exc:
        return False, f"invalid cargo_lock_diff_gz_b64 payload: {exc}"
    if not diff_bytes.strip():
        return False, "empty Cargo.lock diff"
    proc = subprocess.run(
        ["git", "-C", workdir, "apply", "--whitespace=nowarn", "-"],
        input=diff_bytes,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        proc = subprocess.run(
            ["git", "-C", workdir, "apply", "--ignore-space-change", "--ignore-whitespace", "--whitespace=nowarn", "-"],
            input=diff_bytes,
            capture_output=True,
            check=False,
        )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or b"").decode("utf-8", errors="replace").strip()
        return False, err or f"git apply exited with {proc.returncode}"
    return True, ""


def _resolve_sync_exec_lease_info(
    parsed: dict | None,
    hs: dict | None,
    *,
    repo: str = "",
    gh_token: str = "",
    now: float | None = None,
) -> tuple[str | None, int | None]:
    """Resolve (lease_owner, lease_remaining_sec) from sync-exec payload, lightweight direct /status, or handshake."""
    owner, remaining = _extract_lease_fields(parsed, now=now)
    if owner is not None or remaining is not None:
        return owner, remaining

    if _can_query_direct_bridge_status(hs):
        try:
            direct_hs = {**hs, "relay_fallback": False}
            status_raw, _ = call_bridge(
                direct_hs,
                "GET",
                "/status",
                repo=repo,
                gh_token=gh_token,
                timeout=5,
            )
            status_obj = json.loads(status_raw.decode("utf-8"))
            owner, remaining = _extract_lease_fields(status_obj, now=now)
            if owner is not None or remaining is not None:
                return owner, remaining
        except Exception:
            pass

    return _extract_lease_fields(hs, now=now)


def _format_devbox_lease_echo(
    run_id: str,
    lease_owner: str | None,
    lease_remaining_sec: int | None,
) -> str:
    """Format compact structured stderr line echoing current devbox lease owner and remaining TTL."""
    rid = str(run_id or "unknown").strip() or "unknown"
    if lease_owner is None:
        owner_disp = "unknown"
    elif lease_owner == "":
        owner_disp = "none"
    else:
        owner_disp = lease_owner
    ttl_disp = f"{max(0, int(lease_remaining_sec))}s" if lease_remaining_sec is not None else "unknown"
    return f"[devbox] run_id={rid} lease_owner={owner_disp} remaining_ttl={ttl_disp}"


def _validate_target_repo_arg(repo: str) -> str | None:
    repo_name = repo.split("/", 1)[-1].strip().lower()
    if repo_name == "ci-worker" or repo_name.startswith("ci-worker-"):
        return (
            f"Error: --repo must be the target repository (e.g. DuntingProject/dunting), "
            f"not the ci-worker proxy repository ({repo})."
        )
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Control ci-worker Warm DevBox Pool & live-desktop sessions.")
    parser.add_argument("--repo", default="", help="Target repo (owner/repo); optional when --pools/--federated/dispatch is used")
    parser.add_argument("--pools", default="", help="Comma-separated registry repos for federated multi-org pool scanning")
    parser.add_argument("--registry-repo", default="", help="Explicit registry repo hosting the borrowed worker's handshake")
    parser.add_argument("--federated", action="store_true", help="Auto-load multi-org pools & workers from repos.yaml")
    parser.add_argument("--config", default="", help="Optional path to repos.yaml for --federated")
    parser.add_argument("--run-id", default="", help="GitHub Actions run ID (optional for pool-list / auto acquire / dispatch)")
    parser.add_argument("--no-cache", action="store_true", help="Bypass local handshake/transport cache")
    sub = parser.add_subparsers(dest="cmd", required=True)

    # Pool management commands
    p_plist = sub.add_parser("pool-list", help="List all alive workers in the Warm DevBox Pool (single or federated)")
    p_plist.add_argument("--os", dest="os_mode", default="", choices=["", "linux", "windows"])
    p_plist.add_argument("--desktop", default="", choices=["", "true", "false"])
    p_plist.add_argument("--state", default="", choices=["", "idle", "leased", "draining"])
    p_plist.add_argument("--target-repo", default="", help="Filter workers matching target repo (active, home, or warm repo)")

    p_acq = sub.add_parser("acquire", help="Atomically acquire a lease on an idle worker (with cross-org affinity ranking & auto-dispatch)")
    p_acq.add_argument("--owner", required=True, help="Lease owner identifier (e.g. agent/task ID)")
    p_acq.add_argument("--ttl", type=parse_ttl_seconds, default=1800, help="Lease TTL in seconds or duration like 30m (default 1800)")
    p_acq.add_argument("--os", dest="os_mode", default="", choices=["", "linux", "windows"])
    p_acq.add_argument("--desktop", default="", choices=["", "true", "false"])
    p_acq.add_argument("--target-repo", default="", help="Preferred target repo for affinity ranking (defaults to --repo)")
    p_acq.add_argument("--strict-repo", action="store_true", help="Disallow cross-org borrowing; only acquire workers warm on target-repo")
    p_acq.add_argument(
        "--min-lifetime-sec",
        type=int,
        default=None,
        help="Skip workers with fewer than N seconds of remaining lifetime (default 900 or DEVBOX_MIN_LIFETIME_SEC; 0 disables)",
    )
    p_acq.add_argument(
        "--auto-dispatch",
        dest="auto_dispatch",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Auto-dispatch a new warm worker on the least-loaded org when no idle worker matches (default: enabled; use --no-auto-dispatch to disable)",
    )
    p_acq.add_argument(
        "--wait-timeout",
        type=int,
        default=DEFAULT_AUTO_DISPATCH_WAIT_TIMEOUT_SEC,
        help="Max seconds to wait for an idle worker after auto-dispatch (default 360)",
    )
    p_acq.add_argument(
        "--poll-interval",
        type=float,
        default=DEFAULT_AUTO_DISPATCH_POLL_INTERVAL_SEC,
        help="Polling interval in seconds while waiting after auto-dispatch (default 6)",
    )
    p_acq.add_argument(
        "--workers",
        default="",
        help="Comma-separated candidate ci-worker repos for auto-dispatch (defaults to --federated config)",
    )
    p_acq.add_argument(
        "--soft-limit",
        type=int,
        default=0,
        help="Per-org active run soft limit for auto-dispatch (default 18 or repos.yaml)",
    )
    p_acq.add_argument(
        "--idle-timeout",
        type=int,
        default=DEFAULT_AUTO_DISPATCH_IDLE_TIMEOUT_MINUTES,
        help="Idle timeout minutes for auto-dispatched worker (>=15, default 20)",
    )
    p_acq.add_argument(
        "--transport",
        default="auto",
        choices=["auto", "cloudflared", "github-relay"],
        help="Control transport for auto-dispatched worker",
    )

    p_disp = sub.add_parser("dispatch", help="Dispatch a new warm worker on the least-loaded ci-worker organization")
    p_disp.add_argument("--workers", default="", help="Comma-separated candidate ci-worker repos (defaults to --federated config)")
    p_disp.add_argument("--os", dest="os_mode", default="linux", choices=["linux", "windows"])
    p_disp.add_argument("--desktop", default="", choices=["", "true", "false"])
    p_disp.add_argument("--target-repo", default="", help="Target repo for same-org tie-breaking (defaults to --repo)")
    p_disp.add_argument("--ref", default="")
    p_disp.add_argument("--sha", default="")
    p_disp.add_argument("--idle-timeout", type=int, default=None)
    p_disp.add_argument("--max-duration", type=int, default=None)
    p_disp.add_argument("--transport", default="auto", choices=["auto", "cloudflared", "github-relay"])
    p_disp.add_argument("--soft-limit", type=int, default=0, help="Per-org active run soft limit (default 18 or repos.yaml)")
    p_disp.add_argument("--dry-run", action="store_true", help="Print selected worker and org loads without dispatching")

    p_renew = sub.add_parser(
        "renew",
        aliases=["heartbeat"],
        help="Renew/extend an active lease TTL on a leased worker (e.g. --ttl 10m)",
    )
    p_renew.add_argument(
        "--run-id",
        dest="sub_run_id",
        default="",
        help="GitHub Actions run ID (also accepted before the subcommand)",
    )
    p_renew.add_argument(
        "--ttl",
        type=parse_ttl_seconds,
        default=600,
        help="New lease TTL from now in seconds or duration (e.g. 10m, 300s, 1h; default 600)",
    )
    p_renew.add_argument(
        "--owner",
        default="",
        help="Optional lease owner assertion (must match current lease_owner if set)",
    )

    p_rel = sub.add_parser("release", help="Release worker lease, clean source preserving target/, return to idle")
    p_rel.add_argument("--owner", default="")
    p_rel.add_argument("--force", action="store_true")
    p_rel.add_argument("--no-clean", action="store_true")

    p_idle = sub.add_parser("set-idle-timeout", help="Adjust worker idle auto-shutdown timeout")
    p_idle.add_argument("--minutes", type=int, required=True)

    # Session & status
    p_wait = sub.add_parser("wait", help="Wait until a session handshake is ready")
    p_wait.add_argument("--timeout", type=int, default=180)

    sub.add_parser("status", help="Query session status, pool state, screens, and running apps")

    # Exec primitives
    p_exec = sub.add_parser("exec", help="Execute a command inside the hot runner workspace")
    p_exec.add_argument("command", help="Command to run (bash on Linux, PowerShell on Windows)")
    p_exec.add_argument("--timeout", type=int, default=180)
    p_exec.add_argument("--cwd", default="")
    p_exec.add_argument("--max-bytes", type=int, default=32768)
    p_exec.add_argument("--offset", type=int, default=None)

    p_ekill = sub.add_parser("exec-kill", help="Kill an active running exec process")
    p_ekill.add_argument("--exec-id", default="")

    p_epage = sub.add_parser("exec-page", help="Paginate stored output of a completed exec")
    p_epage.add_argument("--exec-id", required=True)
    p_epage.add_argument("--stream", default="stdout", choices=["stdout", "stderr"])
    p_epage.add_argument("--offset", type=int, default=0)
    p_epage.add_argument("--limit", type=int, default=32768)

    # Sync primitives
    p_sync = sub.add_parser("sync", help="Workspace git sync (git_ref | apply_patch | merge_main | status | workspace)")
    p_sync.add_argument("action", choices=["git_ref", "apply_patch", "merge_main", "status", "workspace"])
    p_sync.add_argument("--target-repo", default="", help="Optional repo slug to switch workspace to before syncing")
    p_sync.add_argument("--ref", default="")
    p_sync.add_argument("--base-ref", default="")
    p_sync.add_argument("--patch-file", default="")
    p_sync.add_argument("--workdir", default=".", help="Local git repo path for 'sync workspace'")
    p_sync.add_argument("--no-clean-first", action="store_true", help="Do not clean remote dirty files before applying delta")
    p_sync.add_argument("--check-only", action="store_true")

    p_se = sub.add_parser(
        "sync-exec",
        help="1-round-trip: pack local git delta (tracked+untracked, gzipped) -> sync remote -> exec command",
    )
    p_se.add_argument("command", help="Command to execute on the warm worker after syncing local edits")
    p_se.add_argument("--workdir", default=".", help="Local git repository directory (default: .)")
    p_se.add_argument("--target-repo", default="", help="Target repo slug (auto-detected from origin URL if omitted)")
    p_se.add_argument("--base-ref", default="", help="Optional local git base ref (defaults to upstream/merge-base/HEAD)")
    p_se.add_argument("--timeout", type=int, default=180)
    p_se.add_argument("--cwd", default="")
    p_se.add_argument("--max-bytes", type=int, default=32768)
    p_se.add_argument("--offset", type=int, default=None)
    p_se.add_argument("--no-clean-first", action="store_true")
    p_se.add_argument("--no-auto-lock-sync", action="store_true", help="Do not automatically apply remote Cargo.lock updates back to local workdir")
    p_se.add_argument(
        "--tail",
        type=int,
        default=0,
        help="Keep only the last N lines of stdout/stderr in output JSON (0 = full; e.g. --tail 80)",
    )

    p_gsync = sub.add_parser("git-sync", help="Legacy alias: fetch and checkout a new ref/SHA")
    p_gsync.add_argument("--target-repo", default="", help="Optional repo slug to switch workspace to before syncing")
    p_gsync.add_argument("--ref", required=True)

    p_switch = sub.add_parser("switch-repo", help="Switch borrowed worker active workspace to another repository")
    p_switch.add_argument("--target-repo", required=True, help="Target repository slug (owner/repo)")
    p_switch.add_argument("--ref", default="", help="Optional branch/SHA to checkout after switching")

    # FS primitives
    p_fs = sub.add_parser("fs", help="Workspace-confined file operations (read | write | list | delete | artifact)")
    p_fs.add_argument("action", choices=["read", "write", "list", "delete", "artifact"])
    p_fs.add_argument("--path", default="")
    p_fs.add_argument("--file", dest="local_file", default="", help="Local file path for write input or artifact output")
    p_fs.add_argument("--content", default="")

    # Desktop primitives (cross-platform Linux + Windows)
    p_shot = sub.add_parser("screenshot", help="Capture a live desktop/display/window PNG screenshot")
    p_shot.add_argument("-o", "--out", required=True, help="Output PNG path")
    p_shot.add_argument("--mode", default="desktop", help="desktop | display1 | display2 | window")
    p_shot.add_argument("--hwnd", default=None)
    p_shot.add_argument("--overlay", action="store_true", help="Overlay recent /input click & drag trajectories")

    p_rec = sub.add_parser("record", help="Record desktop video (H.264 MP4/WebP/GIF) and stream download up to 16 MiB")
    p_rec.add_argument("action", choices=["start", "stop", "download"])
    p_rec.add_argument("--rec-id", default="", help="Recording ID (for stop/download)")
    p_rec.add_argument("--mode", default="", help="desktop | display1 | display2 | region")
    p_rec.add_argument("--fps", type=int, default=15, help="Recording framerate (5..30, default 15)")
    p_rec.add_argument("--max-sec", type=int, default=20, help="Max recording seconds (1..30, default 20)")
    p_rec.add_argument("--scale", type=int, default=None, help="Optional target output width (e.g. 1280)")
    p_rec.add_argument("--format", dest="rec_format", default="mp4", choices=["mp4", "webp", "gif"])
    p_rec.add_argument("--replace", action="store_true", help="Stop any in-progress recording before starting")
    p_rec.add_argument("--no-clear-history", action="store_true", help="Keep prior /input history instead of clearing on start")
    p_rec.add_argument("-o", "--out", default="", help="Local output file path (for download or stop+download)")

    p_ws = sub.add_parser("wait-stable", help="Wait for Lavapipe/UI frames to converge below MAE threshold")
    p_ws.add_argument("--mode", default="desktop", help="desktop | display1 | display2 | window")
    p_ws.add_argument("--hwnd", default=None)
    p_ws.add_argument("--poll-ms", type=int, default=200)
    p_ws.add_argument("--stable-ms", type=int, default=500)
    p_ws.add_argument("--max-wait-ms", type=int, default=8000)
    p_ws.add_argument("--mae-threshold", type=float, default=0.5)
    p_ws.add_argument("-o", "--out", default="", help="Optional path to save converged PNG frame")

    p_cmp = sub.add_parser("compare", help="Generate Pillow Before/After comparison collage (side_by_side | tri_diff)")
    p_cmp.add_argument("--before", required=True, help="Local path to Before PNG")
    p_cmp.add_argument("--after", default="", help="Local path to After PNG (omitted = capture live desktop)")
    p_cmp.add_argument("-o", "--out", required=True, help="Output collage PNG path")
    p_cmp.add_argument("--mode", default="side_by_side", choices=["side_by_side", "tri_diff"])
    p_cmp.add_argument("--title", default="")
    p_cmp.add_argument("--before-label", default="Before")
    p_cmp.add_argument("--after-label", default="After")
    p_cmp.add_argument("--overlay", action="store_true", help="Overlay recent /input trajectories on After panel")

    p_vnc = sub.add_parser("vnc", help="Start or stop on-demand Web VNC (noVNC over cloudflared with OTK->Cookie gate)")
    p_vnc.add_argument("action", choices=["start", "stop"])
    p_vnc.add_argument("--owner", default="", help="Lease owner identifier (e.g. human:pengjiaxusz)")
    p_vnc.add_argument("--ttl", type=int, default=1200, help="Lease TTL in seconds (default 1200 = 20m)")
    p_vnc.add_argument("--idle-timeout", type=int, default=600, help="VNC idle reclaim timeout in seconds (default 600 = 10m)")
    p_vnc.add_argument("--otk-ttl", type=int, default=300, help="One-time login key TTL in seconds (default 300)")
    p_vnc.add_argument("--display", default="", help="Display target (e.g. display2 on Windows)")
    p_vnc.add_argument("--release", action="store_true", help="Also release pool lease when stopping VNC")
    p_vnc.add_argument("--no-clean", action="store_true", help="Skip workspace clean when releasing lease")

    p_uia = sub.add_parser("uia", help="Dump Windows UI Automation control tree for a window")
    p_uia.add_argument("--hwnd", type=int, default=None)
    p_uia.add_argument("--max-depth", type=int, default=5)
    p_uia.add_argument("--max-nodes", type=int, default=200)

    p_burst = sub.add_parser("burst-shot", help="Capture a rapid sequence of PNG frames into a directory")
    p_burst.add_argument("-o", "--out-dir", required=True, help="Directory to write frame_XX.png files")
    p_burst.add_argument("--mode", default="desktop", help="desktop | display1 | display2 | window")
    p_burst.add_argument("--hwnd", default=None)
    p_burst.add_argument("--count", type=int, default=5)
    p_burst.add_argument("--interval-ms", type=int, default=250)

    p_win = sub.add_parser("window", help="Inspect or manipulate desktop windows (Linux & Windows)")
    p_win.add_argument("action", choices=["list", "focus", "maximize", "restore", "minimize", "move", "close"])
    p_win.add_argument("--hwnd", default="0")
    p_win.add_argument("--x", type=int, default=0)
    p_win.add_argument("--y", type=int, default=0)
    p_win.add_argument("--width", type=int, default=0)
    p_win.add_argument("--height", type=int, default=0)

    p_in = sub.add_parser("input", help="Send mouse or keyboard input (Linux & Windows)")
    p_in.add_argument("action", choices=["move", "click", "double_click", "right_click", "drag", "wheel", "keys"])
    p_in.add_argument("--x", type=int, default=0)
    p_in.add_argument("--y", type=int, default=0)
    p_in.add_argument("--to-x", type=int, default=None)
    p_in.add_argument("--to-y", type=int, default=None)
    p_in.add_argument("--delta", type=int, default=0)
    p_in.add_argument("--keys", default="")
    p_in.add_argument("--key-combo", default="")

    p_app = sub.add_parser("app", help="Start, inspect logs, or stop a managed GUI app")
    p_app.add_argument("action", choices=["start", "logs", "stop"])
    p_app.add_argument("--app-id", default="")
    p_app.add_argument("--cmd", dest="app_cmd", default="")
    p_app.add_argument("--cwd", default="")

    sub.add_parser("shutdown", help="Cleanly terminate the live-devbox session")
    sub.add_parser("auth-status", help="Inspect GitHub App Token isolation mode and per-org API rate limits")

    args = parser.parse_args(argv)
    if args.repo:
        err_msg = _validate_target_repo_arg(args.repo)
        if err_msg:
            print(err_msg, file=sys.stderr)
            return 2

    fed_cfg = load_federation_config(args.config) if (args.federated or args.config) else None

    registry_repos: list[str] = []
    if args.registry_repo:
        registry_repos.append(args.registry_repo.strip())
    if args.pools:
        registry_repos.extend([x.strip() for x in args.pools.split(",") if x.strip()])
    if fed_cfg:
        registry_repos.extend(fed_cfg.get("registry_repos") or [])
    if args.repo:
        registry_repos.append(args.repo.strip())
    if not registry_repos and args.cmd == "pool-list" and getattr(args, "target_repo", ""):
        registry_repos.append(args.target_repo.strip())
    registry_repos = list(dict.fromkeys(registry_repos))

    gh_token = _load_gh_token_optional()
    token_provider = _init_client_token_provider(gh_token)
    if not gh_token and not token_provider:
        gh_token = load_gh_token()

    if args.cmd == "auth-status":
        target_repos = registry_repos or list(DEFAULT_FEDERATED_WORKER_REPOS)
        seen_owners: dict[str, str] = {}
        for r in target_repos:
            if "/" in r:
                owner = r.split("/", 1)[0].strip()
                seen_owners.setdefault(owner.lower(), r)
        orgs_report: list[dict] = []
        for owner_lc, sample_repo in seen_owners.items():
            owner_name = sample_repo.split("/", 1)[0].strip()
            entry: dict[str, object] = {"owner": owner_name, "sample_repo": sample_repo}
            try:
                tok = _token_for_repo(sample_repo, gh_token)
                entry["token_kind"] = _classify_token_kind(tok)
                rl = _gh_json("GET", "https://api.github.com/rate_limit", tok) or {}
                res = rl.get("resources") if isinstance(rl, dict) else {}
                core = (res or {}).get("core") or {}
                gql = (res or {}).get("graphql") or {}
                entry["rest_core"] = {"remaining": core.get("remaining"), "limit": core.get("limit"), "reset": core.get("reset")}
                entry["graphql"] = {"remaining": gql.get("remaining"), "limit": gql.get("limit"), "reset": gql.get("reset")}
                entry["ok"] = True
            except Exception as exc:
                entry["ok"] = False
                entry["error"] = str(exc)
            orgs_report.append(entry)
        print(
            json.dumps(
                {
                    "ok": True,
                    "app_token_enabled": _client_uses_app_tokens(),
                    "app_id": getattr(token_provider, "app_id", "") if token_provider else "",
                    "cache_path": os.path.join(_handshake_cache_dir(), "gh-app-tokens.json") if token_provider else "",
                    "pat_configured": bool(gh_token),
                    "orgs": orgs_report,
                },
                ensure_ascii=False,
            )
        )
        return 0

    if args.cmd == "dispatch":
        workers: list[str] = []
        if args.workers:
            workers = [x.strip() for x in args.workers.split(",") if x.strip()]
        else:
            fed_cfg = fed_cfg or load_federation_config(args.config)
            workers = list(fed_cfg.get("worker_repos") or [])
        if not workers:
            raise ValueError("No candidate ci-worker repositories specified (pass --workers or --federated).")
        soft_limit = args.soft_limit or int((fed_cfg or {}).get("per_org_soft_limit") or DEFAULT_PER_ORG_SOFT_LIMIT)
        loads = query_worker_loads(workers, gh_token)
        target_repo = args.target_repo or args.repo
        chosen = select_dispatch_worker(loads, target_repo=target_repo, soft_limit=soft_limit)
        out = {
            "ok": True,
            "selected_worker": chosen["worker_repo"],
            "selected_active_total": chosen["active_total"],
            "soft_limit": soft_limit,
            "loads": loads,
            "dispatched": False,
        }
        if not args.dry_run:
            disp_res = dispatch_live_desktop(
                chosen["worker_repo"],
                gh_token,
                os_mode=args.os_mode,
                enable_desktop=args.desktop,
                ref=args.ref,
                sha=args.sha,
                idle_timeout_minutes=args.idle_timeout,
                max_duration_minutes=args.max_duration,
                transport=args.transport,
            )
            out["dispatched"] = True
            out["inputs"] = disp_res["inputs"]
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if not registry_repos:
        raise ValueError("--repo, --pools, --registry-repo, or --federated is required.")

    if args.cmd == "pool-list":
        if len(registry_repos) == 1:
            sessions = list_pool_sessions(registry_repos[0], gh_token)
        else:
            sessions = list_federated_pool_sessions(registry_repos, gh_token)
        want_target_repo = (getattr(args, "target_repo", "") or "").strip().lower()
        filtered = []
        for s in sessions:
            caps = s.get("capabilities") or {}
            if args.os_mode and caps.get("os") != args.os_mode:
                continue
            if args.desktop != "":
                want_desktop = args.desktop == "true"
                if bool(caps.get("desktop")) != want_desktop:
                    continue
            if args.state and s.get("pool_state") != args.state:
                continue
            if want_target_repo:
                active_repo = str(caps.get("repo") or "").strip().lower()
                home_repo = str(caps.get("home_repo") or "").strip().lower()
                warm_repos_lc = [str(r).strip().lower() for r in (caps.get("warm_repos") or []) if r]
                if want_target_repo != active_repo and want_target_repo != home_repo and want_target_repo not in warm_repos_lc:
                    continue
            filtered.append(
                {
                    "run_id": s.get("run_id"),
                    "session_id": s.get("session_id"),
                    "registry_repo": s.get("registry_repo") or caps.get("registry_repo") or registry_repos[0],
                    "worker_repo": caps.get("worker_repo", ""),
                    "home_repo": caps.get("home_repo", caps.get("repo", "")),
                    "warm_repos": caps.get("warm_repos", [caps["repo"]] if caps.get("repo") else []),
                    "pool_state": s.get("pool_state", "idle"),
                    "capabilities": caps,
                    "lease_owner": s.get("lease_owner", ""),
                    "lease_expires_at": s.get("lease_expires_at", 0),
                    "max_duration_reached": bool(s.get("max_duration_reached", False)),
                    "remaining_lifetime_sec": compute_remaining_lifetime_sec(s),
                    "created_at": s.get("created_at"),
                }
            )
        print(
            json.dumps(
                {"ok": True, "pools": registry_repos, "count": len(filtered), "workers": filtered},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.cmd == "acquire":
        target_repo = (args.target_repo or args.repo).strip()
        min_lifetime_sec = (
            max(0, int(args.min_lifetime_sec))
            if args.min_lifetime_sec is not None
            else _default_min_lifetime_sec()
        )
        req_caps: dict = {}
        if args.os_mode:
            req_caps["os"] = args.os_mode
        if args.desktop != "":
            req_caps["desktop"] = args.desktop == "true"
        if target_repo and args.strict_repo:
            req_caps["repo"] = target_repo
        payload = {
            "owner": args.owner,
            "lease_ttl_sec": args.ttl,
            "capabilities": req_caps,
            "strict_repo": bool(args.strict_repo),
        }
        ranked: list[tuple[int, str, dict]] = []
        if args.run_id:
            hs = (
                fetch_handshake(registry_repos[0], args.run_id, gh_token)
                if len(registry_repos) == 1
                else fetch_handshake_federated(registry_repos, args.run_id, gh_token)
            )
            if hs:
                ranked.append((0, "explicit_run_id", hs))
        else:
            sessions = _discover_pool_sessions(registry_repos, gh_token)
            ranked = rank_acquire_candidates(
                sessions,
                target_repo=target_repo,
                os_mode=args.os_mode,
                desktop=args.desktop,
                strict_repo=args.strict_repo,
                min_lifetime_sec=min_lifetime_sec,
            )
        zombie_skip_until: dict[str, float] = {}
        res = _try_acquire_candidates(
            ranked,
            registry_repos=registry_repos,
            payload=payload,
            target_repo=target_repo,
            gh_token=gh_token,
            no_cache=args.no_cache,
            zombie_skip_until=zombie_skip_until,
        )
        if res is not None:
            res["auto_dispatched"] = False
            print(json.dumps(res, ensure_ascii=False))
            return 0
        if args.run_id or not args.auto_dispatch:
            print(json.dumps({"ok": False, "error": "No matching idle worker available to acquire."}))
            return 1

        workers: list[str] = []
        if args.workers:
            workers = [x.strip() for x in args.workers.split(",") if x.strip()]
        else:
            fed_cfg = fed_cfg or load_federation_config(args.config)
            workers = list(fed_cfg.get("worker_repos") or [])
        if not workers:
            workers = list(DEFAULT_FEDERATED_WORKER_REPOS)
        soft_limit = args.soft_limit or int((fed_cfg or {}).get("per_org_soft_limit") or DEFAULT_PER_ORG_SOFT_LIMIT)
        poll_registry_repos = list(registry_repos)
        if fed_cfg and not args.pools and not args.registry_repo:
            poll_registry_repos = list(dict.fromkeys(poll_registry_repos + list(fed_cfg.get("registry_repos") or [])))

        rc, auto_res = auto_dispatch_and_acquire(
            registry_repos=poll_registry_repos,
            worker_repos=workers,
            gh_token=gh_token,
            payload=payload,
            target_repo=target_repo,
            os_mode=args.os_mode,
            desktop=args.desktop,
            strict_repo=args.strict_repo,
            min_lifetime_sec=min_lifetime_sec,
            soft_limit=soft_limit,
            wait_timeout_sec=args.wait_timeout,
            poll_interval_sec=args.poll_interval,
            idle_timeout_minutes=args.idle_timeout,
            transport=args.transport,
            no_cache=args.no_cache,
            zombie_skip_until=zombie_skip_until,
        )
        print(json.dumps(auto_res, ensure_ascii=False))
        return rc

    if not args.run_id and getattr(args, "sub_run_id", ""):
        args.run_id = args.sub_run_id
    if not args.run_id:
        raise ValueError("--run-id is required for this subcommand.")

    primary_registry = registry_repos[0]
    if args.cmd == "wait":
        hs = wait_for_handshake(primary_registry, args.run_id, gh_token, timeout_sec=args.timeout)
        print(
            json.dumps(
                {
                    "ok": True,
                    "session_id": hs["session_id"],
                    "run_id": hs["run_id"],
                    "registry_repo": hs.get("registry_repo", primary_registry),
                    "sha": hs.get("sha"),
                    "pool_state": hs.get("pool_state", "idle"),
                    "capabilities": hs.get("capabilities", {}),
                }
            )
        )
        return 0

    hs = None if args.no_cache else load_cached_handshake(args.run_id)
    if not hs:
        hs = (
            fetch_handshake(primary_registry, args.run_id, gh_token)
            if len(registry_repos) == 1
            else fetch_handshake_federated(registry_repos, args.run_id, gh_token)
        )
        if hs and not args.no_cache:
            save_cached_handshake(args.run_id, hs)
    if not hs:
        raise RuntimeError(f"Session handshake session-{args.run_id}.json not found on {', '.join(registry_repos)}")
    bridge_repo = str(hs.get("registry_repo") or primary_registry)

    if args.cmd == "status":
        raw, _ = call_bridge(hs, "GET", "/status", repo=bridge_repo, gh_token=gh_token)
        print(raw.decode("utf-8"))
        return 0

    if args.cmd in ("renew", "heartbeat"):
        payload: dict = {"lease_ttl_sec": args.ttl}
        if args.owner:
            payload["owner"] = args.owner
        raw, _ = call_bridge(
            hs,
            "POST",
            "/pool/heartbeat",
            repo=bridge_repo,
            gh_token=gh_token,
            payload=payload,
        )
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "release":
        raw, _ = call_bridge(
            hs,
            "POST",
            "/pool/release",
            repo=bridge_repo,
            gh_token=gh_token,
            payload={"owner": args.owner, "force": args.force, "clean": not args.no_clean},
        )
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "set-idle-timeout":
        raw, _ = call_bridge(
            hs,
            "POST",
            "/pool/set-idle-timeout",
            repo=bridge_repo,
            gh_token=gh_token,
            payload={"idle_timeout_minutes": args.minutes},
        )
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "exec":
        payload = {
            "cmd": args.command,
            "timeout_sec": args.timeout,
            "cwd": args.cwd,
            "max_bytes": args.max_bytes,
        }
        if args.offset is not None:
            payload["offset"] = args.offset
        raw, _ = call_bridge(
            hs,
            "POST",
            "/exec",
            repo=bridge_repo,
            gh_token=gh_token,
            payload=payload,
            timeout=args.timeout + 30,
        )
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "exec-kill":
        raw, _ = call_bridge(
            hs, "POST", "/exec/kill", repo=bridge_repo, gh_token=gh_token, payload={"exec_id": args.exec_id}
        )
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "exec-page":
        params = urllib.parse.urlencode(
            {"exec_id": args.exec_id, "stream": args.stream, "offset": args.offset, "limit": args.limit}
        )
        raw, _ = call_bridge(hs, "GET", f"/exec/output?{params}", repo=bridge_repo, gh_token=gh_token)
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "sync":
        if args.action == "workspace":
            payload = pack_workspace_delta(
                args.workdir,
                base_ref=args.base_ref,
                target_repo=args.target_repo or args.repo,
                clean_first=not args.no_clean_first,
            )
        else:
            payload = {
                "action": args.action,
                "ref": args.ref,
                "base_ref": args.base_ref or "main",
                "check_only": args.check_only,
            }
            if args.target_repo:
                payload["repo"] = args.target_repo
            if args.patch_file:
                with open(args.patch_file, "rb") as fh:
                    payload["patch_gz_b64"] = base64.b64encode(
                        gzip.compress(fh.read(), compresslevel=6)
                    ).decode("ascii")
        raw, _ = call_bridge(hs, "POST", "/sync", repo=bridge_repo, gh_token=gh_token, payload=payload)
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "sync-exec":
        delta_payload = pack_workspace_delta(
            args.workdir,
            base_ref=args.base_ref,
            target_repo=args.target_repo or args.repo,
            clean_first=not args.no_clean_first,
        )
        raw_sub_updates = delta_payload.get("submodule_updates") or []
        sub_pairs = [
            (str(item["path"]), str(item["sha"]))
            for item in raw_sub_updates
            if isinstance(item, dict) and item.get("path") and item.get("sha")
        ]
        effective_cmd = wrap_command_with_submodule_sync(
            args.command,
            sub_pairs,
            os_mode=_handshake_os_mode(hs),
            cwd=args.cwd,
        )
        exec_payload: dict = {
            "cmd": effective_cmd,
            "timeout_sec": args.timeout,
            "cwd": args.cwd,
            "max_bytes": args.max_bytes,
        }
        if args.offset is not None:
            exec_payload["offset"] = args.offset
        raw, _ = call_bridge(
            hs,
            "POST",
            "/sync-exec",
            repo=bridge_repo,
            gh_token=gh_token,
            payload={"sync": delta_payload, "exec": exec_payload},
            timeout=args.timeout + 60,
        )
        tail_n = int(getattr(args, "tail", 0) or 0)
        raw_text = raw.decode("utf-8")
        run_id_str = str(hs.get("run_id") or args.run_id or "")
        parsed: dict | None = None
        try:
            obj = json.loads(raw_text)
            if isinstance(obj, dict):
                parsed = obj
        except Exception:
            parsed = None

        lease_owner, lease_remaining_sec = _resolve_sync_exec_lease_info(
            parsed,
            hs,
            repo=bridge_repo,
            gh_token=gh_token,
        )

        auto_lock_sync = (
            not getattr(args, "no_auto_lock_sync", False)
            and os.environ.get("DEVBOX_AUTO_LOCK_SYNC", "1").strip() != "0"
        )
        lock_sync_note = ""
        lock_sync_warn = ""
        if parsed is not None:
            diff_gz_b64 = parsed.pop("cargo_lock_diff_gz_b64", None)
            if parsed.get("cargo_lock_drifted"):
                local_lock = os.path.join(args.workdir, "Cargo.lock")
                if auto_lock_sync and isinstance(diff_gz_b64, str) and diff_gz_b64 and os.path.isfile(local_lock):
                    applied, apply_err = _apply_cargo_lock_diff_gz_b64(args.workdir, diff_gz_b64)
                    parsed["cargo_lock_auto_synced"] = applied
                    if applied:
                        lock_sync_note = (
                            "[devbox] AUTO-SYNCED Cargo.lock back to local workspace "
                            "(remote command updated Cargo.lock; pass --no-auto-lock-sync to disable)."
                        )
                    else:
                        lock_sync_warn = (
                            f"[devbox] WARNING: remote command mutated Cargo.lock and auto-sync failed ({apply_err}); "
                            "local Cargo.lock is out of sync and will fail --locked builds. "
                            f"Run: devbox --run-id {run_id_str} lock-sync --workdir {args.workdir}"
                        )
                else:
                    lock_sync_warn = (
                        "[devbox] WARNING: remote command mutated Cargo.lock; local Cargo.lock is out of sync and will fail --locked builds. "
                        f"Run: devbox --run-id {run_id_str} lock-sync --workdir {args.workdir}"
                    )

            if lease_owner is not None and "lease_owner" not in parsed:
                parsed["lease_owner"] = lease_owner
            if lease_remaining_sec is not None and "lease_remaining_sec" not in parsed:
                parsed["lease_remaining_sec"] = lease_remaining_sec
            if tail_n > 0:
                for key in ("stdout", "stderr"):
                    val = parsed.get(key)
                    if isinstance(val, str) and val:
                        lines = val.splitlines(keepends=True)
                        if len(lines) > tail_n:
                            dropped = len(lines) - tail_n
                            parsed[key] = (
                                f"[... truncated {dropped} earlier line(s); showing last {tail_n} ...]\n"
                                + "".join(lines[-tail_n:])
                            )
            print(json.dumps(parsed, ensure_ascii=False))
        else:
            print(raw_text)

        print(
            _format_devbox_lease_echo(run_id_str, lease_owner, lease_remaining_sec),
            file=sys.stderr,
        )
        if lock_sync_note:
            print(lock_sync_note, file=sys.stderr)
        elif lock_sync_warn:
            print(lock_sync_warn, file=sys.stderr)
        return 0

    if args.cmd == "git-sync":
        payload = {"ref": args.ref}
        if args.target_repo:
            payload["repo"] = args.target_repo
        raw, _ = call_bridge(hs, "POST", "/git-sync", repo=bridge_repo, gh_token=gh_token, payload=payload)
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "switch-repo":
        payload = {"repo": args.target_repo, "ref": args.ref}
        raw, _ = call_bridge(hs, "POST", "/repo/switch", repo=bridge_repo, gh_token=gh_token, payload=payload, timeout=240)
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "fs":
        payload = {"action": args.action, "path": args.path}
        if args.action == "write":
            if args.local_file:
                with open(args.local_file, "rb") as fh:
                    payload["content_b64"] = base64.b64encode(fh.read()).decode("ascii")
            else:
                payload["content"] = args.content
        raw, _ = call_bridge(hs, "POST", "/fs", repo=bridge_repo, gh_token=gh_token, payload=payload)
        if args.action == "artifact" and args.local_file:
            res = json.loads(raw.decode("utf-8"))
            if res.get("ok") and res.get("content_b64"):
                with open(args.local_file, "wb") as fh:
                    fh.write(base64.b64decode(res["content_b64"]))
                res.pop("content_b64", None)
                res["saved_to"] = args.local_file
            print(json.dumps(res, ensure_ascii=False))
            return 0
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "screenshot":
        params = {"mode": args.mode}
        if args.hwnd is not None:
            params["hwnd"] = str(args.hwnd)
        if args.overlay:
            params["overlay"] = "1"
        raw, _ = call_bridge(
            hs, "GET", f"/screenshot?{urllib.parse.urlencode(params)}", repo=bridge_repo, gh_token=gh_token
        )
        with open(args.out, "wb") as fh:
            fh.write(raw)
        print(json.dumps({"ok": True, "out": args.out, "bytes": len(raw), "overlay": bool(args.overlay)}))
        return 0

    if args.cmd == "record":
        if args.action == "start":
            payload: dict = {
                "fps": args.fps,
                "max_sec": args.max_sec,
                "replace": bool(args.replace),
                "clear_input_history": not args.no_clear_history,
            }
            if args.mode:
                payload["mode"] = args.mode
            if args.scale is not None:
                payload["scale"] = args.scale
            raw, _ = call_bridge(hs, "POST", "/record/start", repo=bridge_repo, gh_token=gh_token, payload=payload)
            print(raw.decode("utf-8"))
            return 0
        if args.action == "stop":
            payload = {"rec_id": args.rec_id, "format": args.rec_format}
            if args.scale is not None:
                payload["scale"] = args.scale
            raw, _ = call_bridge(
                hs, "POST", "/record/stop", repo=bridge_repo, gh_token=gh_token, payload=payload, timeout=180
            )
            res = json.loads(raw.decode("utf-8"))
            if res.get("ok") and args.out and res.get("rec_id"):
                dl_raw, dl_ct = call_bridge(
                    hs,
                    "GET",
                    f"/record/download?{urllib.parse.urlencode({'rec_id': res['rec_id']})}",
                    repo=bridge_repo,
                    gh_token=gh_token,
                    timeout=180,
                )
                if dl_ct.lower().startswith("application/json"):
                    print(dl_raw.decode("utf-8"))
                    return 1
                with open(args.out, "wb") as fh:
                    fh.write(dl_raw)
                res["saved_to"] = args.out
                res["downloaded_bytes"] = len(dl_raw)
            print(json.dumps(res, ensure_ascii=False))
            return 0 if res.get("ok") else 1
        if args.action == "download":
            if not args.rec_id:
                raise ValueError("--rec-id is required for 'record download'.")
            if not args.out:
                raise ValueError("-o/--out is required for 'record download'.")
            raw, ct = call_bridge(
                hs,
                "GET",
                f"/record/download?{urllib.parse.urlencode({'rec_id': args.rec_id})}",
                repo=bridge_repo,
                gh_token=gh_token,
                timeout=180,
            )
            if ct.lower().startswith("application/json"):
                print(raw.decode("utf-8"))
                return 1
            with open(args.out, "wb") as fh:
                fh.write(raw)
            print(json.dumps({"ok": True, "rec_id": args.rec_id, "out": args.out, "bytes": len(raw), "content_type": ct}))
            return 0

    if args.cmd == "wait-stable":
        payload = {
            "action": "wait_stable",
            "mode": args.mode,
            "poll_ms": args.poll_ms,
            "stable_ms": args.stable_ms,
            "max_wait_ms": args.max_wait_ms,
            "mae_threshold": args.mae_threshold,
            "include_png": bool(args.out),
        }
        if args.hwnd is not None:
            payload["hwnd"] = args.hwnd
        raw, _ = call_bridge(
            hs,
            "POST",
            "/desktop",
            repo=bridge_repo,
            gh_token=gh_token,
            payload=payload,
            timeout=max(30, int(args.max_wait_ms / 1000) + 30),
        )
        res = json.loads(raw.decode("utf-8"))
        if args.out and res.get("png_b64"):
            with open(args.out, "wb") as fh:
                fh.write(base64.b64decode(res.pop("png_b64")))
            res["saved_to"] = args.out
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if args.cmd == "compare":
        with open(args.before, "rb") as fh:
            before_b64 = base64.b64encode(fh.read()).decode("ascii")
        payload = {
            "action": "compare_collage",
            "mode": args.mode,
            "before_b64": before_b64,
            "title": args.title,
            "before_label": args.before_label,
            "after_label": args.after_label,
            "overlay": bool(args.overlay),
        }
        if args.after:
            with open(args.after, "rb") as fh:
                payload["after_b64"] = base64.b64encode(fh.read()).decode("ascii")
        raw, _ = call_bridge(hs, "POST", "/desktop", repo=bridge_repo, gh_token=gh_token, payload=payload, timeout=120)
        res = json.loads(raw.decode("utf-8"))
        if res.get("ok") and res.get("png_b64"):
            with open(args.out, "wb") as fh:
                fh.write(base64.b64decode(res.pop("png_b64")))
            res["saved_to"] = args.out
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if args.cmd == "vnc":
        if args.action == "start":
            if hs.get("cloudflared_blocked"):
                err_obj = {
                    "ok": False,
                    "error": (
                        "Web VNC is unavailable because this network cannot reach trycloudflare.com "
                        "(session fell back to github-relay, which cannot proxy interactive WebSockets). "
                        "Use 'screenshot' or 'record' instead."
                    ),
                    "transport": "github-relay",
                    "fallback_hint": "screenshot | record",
                }
                print(json.dumps(err_obj, ensure_ascii=False))
                return 1
            payload = {
                "owner": args.owner,
                "lease_ttl_sec": args.ttl,
                "vnc_idle_timeout_sec": args.idle_timeout,
                "otk_ttl_sec": args.otk_ttl,
            }
            if args.display:
                payload["display"] = args.display
            raw, _ = call_bridge(hs, "POST", "/vnc/start", repo=bridge_repo, gh_token=gh_token, payload=payload, timeout=90)
            res = json.loads(raw.decode("utf-8"))
            print(json.dumps(res, ensure_ascii=False))
            return 0 if res.get("ok") else 1
        if args.action == "stop":
            raw, _ = call_bridge(hs, "POST", "/vnc/stop", repo=bridge_repo, gh_token=gh_token, payload={})
            res = json.loads(raw.decode("utf-8"))
            if args.release:
                rel_raw, _ = call_bridge(
                    hs,
                    "POST",
                    "/pool/release",
                    repo=bridge_repo,
                    gh_token=gh_token,
                    payload={"owner": args.owner, "clean": not args.no_clean},
                )
                res["release"] = json.loads(rel_raw.decode("utf-8"))
            print(json.dumps(res, ensure_ascii=False))
            return 0 if res.get("ok") else 1

    if args.cmd == "uia":
        params = {"max_depth": str(args.max_depth), "max_nodes": str(args.max_nodes)}
        if args.hwnd is not None:
            params["hwnd"] = str(args.hwnd)
        raw, _ = call_bridge(hs, "GET", f"/uia?{urllib.parse.urlencode(params)}", repo=bridge_repo, gh_token=gh_token)
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "burst-shot":
        raw, _ = call_bridge(
            hs,
            "POST",
            "/burst-shot",
            repo=bridge_repo,
            gh_token=gh_token,
            payload={
                "mode": args.mode,
                "hwnd": args.hwnd,
                "count": args.count,
                "interval_ms": args.interval_ms,
            },
            timeout=180,
        )
        res = json.loads(raw.decode("utf-8"))
        os.makedirs(args.out_dir, exist_ok=True)
        summary = []
        for f in res.get("frames") or []:
            idx = f["index"]
            out_path = os.path.join(args.out_dir, f"frame_{idx:02d}.png")
            with open(out_path, "wb") as fh:
                fh.write(base64.b64decode(f["png_b64"]))
            summary.append(
                {"index": idx, "path": out_path, "bytes": f["bytes"], "changed_from_prev": f["changed_from_prev"]}
            )
        print(json.dumps({"ok": True, "count": len(summary), "frames": summary}, ensure_ascii=False))
        return 0

    if args.cmd == "window":
        raw, _ = call_bridge(
            hs,
            "POST",
            "/window",
            repo=bridge_repo,
            gh_token=gh_token,
            payload={
                "action": args.action,
                "hwnd": args.hwnd,
                "x": args.x,
                "y": args.y,
                "width": args.width,
                "height": args.height,
            },
        )
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "input":
        payload = {
            "action": args.action,
            "x": args.x,
            "y": args.y,
            "delta": args.delta,
            "keys": args.keys,
            "key_combo": args.key_combo,
        }
        if args.to_x is not None:
            payload["to_x"] = args.to_x
        if args.to_y is not None:
            payload["to_y"] = args.to_y
        raw, _ = call_bridge(hs, "POST", "/input", repo=bridge_repo, gh_token=gh_token, payload=payload)
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "app":
        raw, _ = call_bridge(
            hs,
            "POST",
            "/app",
            repo=bridge_repo,
            gh_token=gh_token,
            payload={
                "action": args.action,
                "app_id": args.app_id,
                "cmd": args.app_cmd,
                "cwd": args.cwd,
            },
        )
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "shutdown":
        raw, _ = call_bridge(hs, "POST", "/shutdown", repo=bridge_repo, gh_token=gh_token, payload={})
        invalidate_cached_handshake(args.run_id)
        print(raw.decode("utf-8"))
        return 0

    return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)
