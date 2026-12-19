#!/usr/bin/env python3
"""Generate and verify declarative delta update manifests & sliding-window patches via pengj-updater."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
import posixpath
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import tomllib
import urllib.error
import urllib.parse
import urllib.request

from resolve_release import decode_public_release_repo, resolve_delta_config

LZ_MAGIC = b"PJLZ1"
LZ_HEADER_LEN = 13
DEFAULT_MAX_DECOMPRESS_BYTES = 512 * 1024 * 1024
DELTA_DOWNLOAD_WORKERS = 4

_NATIVE_DECOMPRESS_LOCK = threading.Lock()
_NATIVE_DECOMPRESS_CACHE: dict[str, bool] = {}


class NoAuthRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Strip Authorization and GitHub API Accept headers on cross-origin redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None
        old_host = urllib.parse.urlparse(req.full_url).netloc.lower()
        new_host = urllib.parse.urlparse(newurl).netloc.lower()
        if old_host != new_host:
            for header_name in list(new_req.headers.keys()):
                if header_name.lower() in ("authorization", "accept"):
                    del new_req.headers[header_name]
            for header_name in list(new_req.unredirected_hdrs.keys()):
                if header_name.lower() in ("authorization", "accept"):
                    del new_req.unredirected_hdrs[header_name]
        return new_req


def _build_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(NoAuthRedirectHandler())



ENV_RELEASE_ED25519_PRIVATE_KEY_HEX = "RELEASE_ED25519_PRIVATE_KEY_HEX"
ENV_RELEASE_ED25519_PUBLIC_KEY_HEX = "UNBOUND_RELEASE_ED25519_PUBLIC_KEY_HEX"

_ED25519_P = (1 << 255) - 19
_ED25519_L = (1 << 252) + 27742317777372353535851937790883648493
_ED25519_D = (-121665 * pow(121666, _ED25519_P - 2, _ED25519_P)) % _ED25519_P
_ED25519_I = pow(2, (_ED25519_P - 1) // 4, _ED25519_P)


def _ed25519_xrecover(y: int) -> int:
    xx = (y * y - 1) * pow(_ED25519_D * y * y + 1, _ED25519_P - 2, _ED25519_P) % _ED25519_P
    x = pow(xx, (_ED25519_P + 3) // 8, _ED25519_P)
    if (x * x - xx) % _ED25519_P != 0:
        x = (x * _ED25519_I) % _ED25519_P
    if x % 2 != 0:
        x = _ED25519_P - x
    return x


_ED25519_BY = (4 * pow(5, _ED25519_P - 2, _ED25519_P)) % _ED25519_P
_ED25519_BX = _ed25519_xrecover(_ED25519_BY)
_ED25519_B = (_ED25519_BX, _ED25519_BY, 1, (_ED25519_BX * _ED25519_BY) % _ED25519_P)
_ED25519_ZERO = (0, 1, 1, 0)


def _ed25519_point_add(p1: tuple[int, int, int, int], p2: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    p = _ED25519_P
    a = ((y1 - x1) * (y2 - x2)) % p
    b = ((y1 + x1) * (y2 + x2)) % p
    c = (2 * _ED25519_D * t1 * t2) % p
    d = (2 * z1 * z2) % p
    e = (b - a) % p
    f = (d - c) % p
    g = (d + c) % p
    h = (b + a) % p
    return ((e * f) % p, (g * h) % p, (f * g) % p, (e * h) % p)


def _ed25519_scalarmult(pt: tuple[int, int, int, int], scalar: int) -> tuple[int, int, int, int]:
    acc = _ED25519_ZERO
    addend = pt
    k = scalar
    while k > 0:
        if k & 1:
            acc = _ed25519_point_add(acc, addend)
        addend = _ed25519_point_add(addend, addend)
        k >>= 1
    return acc


def _ed25519_encodepoint(pt: tuple[int, int, int, int]) -> bytes:
    x, y, z, _ = pt
    zinv = pow(z, _ED25519_P - 2, _ED25519_P)
    rx = (x * zinv) % _ED25519_P
    ry = (y * zinv) % _ED25519_P
    out = bytearray(ry.to_bytes(32, "little"))
    if rx & 1:
        out[31] |= 0x80
    return bytes(out)


def _ed25519_decodepoint(data: bytes) -> tuple[int, int, int, int] | None:
    if len(data) != 32:
        return None
    y = int.from_bytes(data, "little") & ((1 << 255) - 1)
    if y >= _ED25519_P:
        return None
    x_sign = (data[31] >> 7) & 1
    x = _ed25519_xrecover(y)
    if (x * x * (_ED25519_D * y * y + 1) - (y * y - 1)) % _ED25519_P != 0:
        return None
    if x == 0 and x_sign == 1:
        return None
    if (x & 1) != x_sign:
        x = _ED25519_P - x
    return (x, y, 1, (x * y) % _ED25519_P)


def parse_ed25519_private_key_hex(raw_hex: str) -> bytes:
    """Validate and decode a 64-char hex Ed25519 private seed (rejecting all-zero test seeds)."""
    cleaned = str(raw_hex or "").strip()
    if len(cleaned) != 64:
        raise ValueError("RELEASE_ED25519_PRIVATE_KEY_HEX must be a 64-character hex string (32 bytes)")
    try:
        seed = bytes.fromhex(cleaned)
    except ValueError as exc:
        raise ValueError("RELEASE_ED25519_PRIVATE_KEY_HEX contains invalid hex characters") from exc
    if len(seed) != 32:
        raise ValueError("RELEASE_ED25519_PRIVATE_KEY_HEX must decode to exactly 32 bytes")
    if seed == b"\x00" * 32:
        raise ValueError("RELEASE_ED25519_PRIVATE_KEY_HEX must not be the RFC 8032 all-zero test seed")
    return seed


def _ed25519_clamp_scalar(digest_prefix: bytes) -> int:
    a = int.from_bytes(digest_prefix, "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a


def ed25519_public_key_from_seed(seed: bytes) -> bytes:
    """Derive the 32-byte RFC 8032 Ed25519 public key from a 32-byte seed."""
    if len(seed) != 32:
        raise ValueError("Ed25519 seed must be 32 bytes")
    h = hashlib.sha512(seed).digest()
    a = _ed25519_clamp_scalar(h[:32])
    return _ed25519_encodepoint(_ed25519_scalarmult(_ED25519_B, a))


def ed25519_sign(seed: bytes, message: bytes) -> bytes:
    """Produce a deterministic 64-byte RFC 8032 Ed25519 signature."""
    if len(seed) != 32:
        raise ValueError("Ed25519 seed must be 32 bytes")
    h = hashlib.sha512(seed).digest()
    a = _ed25519_clamp_scalar(h[:32])
    prefix = h[32:]
    pub = _ed25519_encodepoint(_ed25519_scalarmult(_ED25519_B, a))
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _ED25519_L
    r_bytes = _ed25519_encodepoint(_ed25519_scalarmult(_ED25519_B, r))
    k = int.from_bytes(hashlib.sha512(r_bytes + pub + message).digest(), "little") % _ED25519_L
    s = (r + k * a) % _ED25519_L
    return r_bytes + s.to_bytes(32, "little")


def ed25519_verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """Verify a 64-byte RFC 8032 Ed25519 signature against a 32-byte public key."""
    if len(public_key) != 32 or len(signature) != 64:
        return False
    a_pt = _ed25519_decodepoint(public_key)
    r_pt = _ed25519_decodepoint(signature[:32])
    if a_pt is None or r_pt is None:
        return False
    s = int.from_bytes(signature[32:], "little")
    if s >= _ED25519_L:
        return False
    k = int.from_bytes(hashlib.sha512(signature[:32] + public_key + message).digest(), "little") % _ED25519_L
    lhs = _ed25519_scalarmult(_ED25519_B, s)
    rhs = _ed25519_point_add(r_pt, _ed25519_scalarmult(a_pt, k))
    return _ed25519_encodepoint(lhs) == _ed25519_encodepoint(rhs)


def derive_ed25519_public_key_hex(private_key_hex: str) -> str:
    """Validate private key hex and return its 64-character lowercase hex public key."""
    seed = parse_ed25519_private_key_hex(private_key_hex)
    return ed25519_public_key_from_seed(seed).hex()


def canonical_manifest_signing_bytes(doc: dict) -> bytes:
    """Build deterministic compact JSON bytes matching `pengj_updater::UpdateManifest::canonical_signing_bytes`."""
    ordered: dict = {
        "schema_version": int(doc["schema_version"]),
        "version": str(doc["version"]),
        "channel": str(doc["channel"]),
        "platform": str(doc["platform"]),
        "published_at": str(doc["published_at"]),
    }
    full_pkg = doc.get("full_package")
    if full_pkg is not None:
        ordered["full_package"] = {
            "url": str(full_pkg["url"]),
            "sha256": str(full_pkg["sha256"]).lower(),
            "size": int(full_pkg["size"]),
            "compression": str(full_pkg["compression"]),
        }
    components = doc.get("components") or []
    if components:
        ordered["components"] = [
            {"id": str(c["id"]), "immutable": bool(c["immutable"])}
            for c in components
        ]
    ordered["files"] = [
        {
            "path": str(f["path"]),
            "sha256": str(f["sha256"]).lower(),
            "size": int(f["size"]),
            "executable": bool(f["executable"]),
            "component": str(f["component"]),
            "archive_url": str(f["archive_url"]),
            "archive_sha256": str(f["archive_sha256"]).lower(),
            "archive_size": int(f["archive_size"]),
            "compression": str(f["compression"]),
        }
        for f in (doc.get("files") or [])
    ]
    ordered["deltas"] = [
        {
            "target_path": str(d["target_path"]),
            "from_version": str(d["from_version"]),
            "from_sha256": str(d["from_sha256"]).lower(),
            "target_sha256": str(d["target_sha256"]).lower(),
            "algorithm": str(d["algorithm"]),
            "patch_url": str(d["patch_url"]),
            "patch_sha256": str(d["patch_sha256"]).lower(),
            "patch_size": int(d["patch_size"]),
        }
        for d in (doc.get("deltas") or [])
    ]
    ordered["removed_files"] = [str(p) for p in (doc.get("removed_files") or [])]
    return json.dumps(ordered, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sign_manifest_file(manifest_path: str, private_key_hex: str) -> tuple[str, str]:
    """Sign `manifest_path` in place with Ed25519 and return `(signature_hex, public_key_hex)`."""
    seed = parse_ed25519_private_key_hex(private_key_hex)
    pub_bytes = ed25519_public_key_from_seed(seed)
    with open(manifest_path, "r", encoding="utf-8") as f:
        doc = json.load(f)
    doc.pop("signature_ed25519_hex", None)
    payload = canonical_manifest_signing_bytes(doc)
    sig_bytes = ed25519_sign(seed, payload)
    if not ed25519_verify(pub_bytes, payload, sig_bytes):
        raise RuntimeError("Ed25519 manifest signature self-verification failed")
    sig_hex = sig_bytes.hex()
    doc["signature_ed25519_hex"] = sig_hex
    with open(manifest_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
    return sig_hex, pub_bytes.hex()


def compute_sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def decompress_pjlz1(data: bytes, max_output_bytes: int = DEFAULT_MAX_DECOMPRESS_BYTES) -> bytes:
    """Decode `PJLZ1` compressed bytes emitted by `pengj-updater`."""
    if len(data) < LZ_HEADER_LEN or data[:5] != LZ_MAGIC:
        raise ValueError("Invalid PJLZ1 compressed payload magic header")
    (expected_len,) = struct.unpack("<Q", data[5:13])
    if expected_len > max_output_bytes:
        raise ValueError(f"Compressed payload declared size {expected_len} exceeds safety limit {max_output_bytes}")

    out = bytearray()
    cursor = LZ_HEADER_LEN
    total = len(data)

    while cursor < total:
        tag = data[cursor]
        cursor += 1
        if tag < 0x80:
            length = tag + 1
            end = cursor + length
            if end > total:
                raise ValueError("Truncated literal run in PJLZ1 stream")
            if len(out) + length > expected_len:
                raise ValueError("Decompressed PJLZ1 stream exceeds declared length")
            out.extend(data[cursor:end])
            cursor = end
        elif tag < 0xC0:
            length = (tag - 0x80) + 4
            if cursor >= total:
                raise ValueError("Truncated RLE byte in PJLZ1 stream")
            val = data[cursor]
            cursor += 1
            if len(out) + length > expected_len:
                raise ValueError("Decompressed PJLZ1 stream exceeds declared length")
            out.extend(bytes([val]) * length)
        else:
            length = (tag - 0xC0) + 4
            if cursor + 2 > total:
                raise ValueError("Truncated LZ distance in PJLZ1 stream")
            dist = (data[cursor] | (data[cursor + 1] << 8)) + 1
            cursor += 2
            if dist > len(out):
                raise ValueError("Invalid LZ backreference distance in PJLZ1 stream")
            if len(out) + length > expected_len:
                raise ValueError("Decompressed PJLZ1 stream exceeds declared length")
            start = len(out) - dist
            for idx in range(length):
                out.append(out[start + idx])

    if len(out) != expected_len:
        raise ValueError(f"Decompressed size {len(out)} does not match PJLZ1 header size {expected_len}")
    return bytes(out)


def clear_native_decompress_cache() -> None:
    """Clear cached `pengj-updater decompress` capability probe results (primarily for tests)."""
    with _NATIVE_DECOMPRESS_LOCK:
        _NATIVE_DECOMPRESS_CACHE.clear()


def probe_native_decompress(updater_bin: str) -> bool:
    """Probe whether `updater_bin` supports `pengj-updater decompress <in> <out>` (cached)."""
    key = str(updater_bin or "").strip()
    if not key:
        return False
    with _NATIVE_DECOMPRESS_LOCK:
        if key in _NATIVE_DECOMPRESS_CACHE:
            return _NATIVE_DECOMPRESS_CACHE[key]

    supported = False
    try:
        res = subprocess.run(
            [key, "decompress", "--help"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if res.returncode == 0:
            supported = True
        else:
            top = subprocess.run(
                [key, "--help"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            help_text = f"{top.stdout}\n{top.stderr}"
            if top.returncode == 0 and re.search(r"\bdecompress\b", help_text):
                supported = True
    except (OSError, subprocess.SubprocessError):
        supported = False

    with _NATIVE_DECOMPRESS_LOCK:
        _NATIVE_DECOMPRESS_CACHE[key] = supported
    return supported


def decompress_pjlz1_to_file(
    archive_bytes: bytes,
    dest_path: str,
    *,
    updater_bin: str = "pengj-updater",
    use_native: bool | None = None,
) -> str:
    """Decompress a PJLZ1 payload to `dest_path`, preferring native `pengj-updater decompress`.

    Gracefully falls back to pure-Python `decompress_pjlz1` when the installed
    `pengj-updater` does not support `decompress` or native invocation fails.
    Returns `"native"` or `"python"`.
    """
    parent = os.path.dirname(dest_path)
    if parent:
        os.makedirs(parent, exist_ok=True)

    native = probe_native_decompress(updater_bin) if use_native is None else bool(use_native)
    if native:
        tmp_in = ""
        try:
            with tempfile.NamedTemporaryFile(
                dir=parent or None,
                prefix=".pjlz-in-",
                suffix=".pjlz",
                delete=False,
            ) as tf:
                tmp_in = tf.name
                tf.write(archive_bytes)
            res = subprocess.run(
                [updater_bin, "decompress", tmp_in, dest_path],
                capture_output=True,
                text=True,
            )
            if res.returncode == 0 and os.path.isfile(dest_path):
                return "native"
            err_detail = (res.stderr or res.stdout or "").strip()[:200]
            print(
                f"Warn: native '{updater_bin} decompress' exited {res.returncode} ({err_detail}); "
                "falling back to pure-Python PJLZ1 decoder.",
                file=sys.stderr,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            print(
                f"Warn: native '{updater_bin} decompress' failed ({exc}); "
                "falling back to pure-Python PJLZ1 decoder.",
                file=sys.stderr,
            )
        finally:
            if tmp_in and os.path.exists(tmp_in):
                try:
                    os.remove(tmp_in)
                except OSError:
                    pass

    raw_bytes = decompress_pjlz1(archive_bytes)
    with open(dest_path, "wb") as f:
        f.write(raw_bytes)
    return "python"


def normalize_safe_relpath(raw: str) -> str:
    """Validate and normalize a manifest relative path, rejecting absolute or traversal paths."""
    cleaned = str(raw or "").replace("\\", "/").strip()
    if not cleaned:
        raise ValueError("Empty relative path")
    if cleaned.startswith("/") or (len(cleaned) >= 2 and cleaned[1] == ":" and cleaned[0].isalpha()):
        raise ValueError(f"Absolute path not allowed: '{raw}'")
    norm = posixpath.normpath(cleaned)
    if norm in (".", "..") or norm.startswith("../") or "/../" in norm:
        raise ValueError(f"Path traversal not allowed: '{raw}'")
    return norm


def infer_component(rel_path: str) -> str:
    """Match pengj-updater's component inference: top-level directory or 'app'."""
    norm = normalize_safe_relpath(rel_path)
    if "/" in norm:
        top = norm.split("/", 1)[0]
        if top:
            return top
    return "app"


def is_delta_eligible(
    rel_path: str,
    component: str,
    immutable_components: list[str],
    delta_targets: list[str],
) -> bool:
    """Match pengj-updater's eligibility rules for generating binary delta patches."""
    if delta_targets:
        return rel_path in delta_targets or component in delta_targets
    return rel_path not in immutable_components and component not in immutable_components


def scan_directory_hashes(root_dir: str) -> dict[str, str]:
    """Scan root_dir recursively and return {safe_rel_path: sha256_hex}."""
    result: dict[str, str] = {}
    root_abs = os.path.abspath(root_dir)
    for dirpath, dirnames, filenames in os.walk(root_abs):
        dirnames.sort()
        for fname in sorted(filenames):
            full = os.path.join(dirpath, fname)
            if not os.path.isfile(full):
                continue
            rel = os.path.relpath(full, root_abs).replace(os.sep, "/")
            safe_rel = normalize_safe_relpath(rel)
            result[safe_rel] = compute_sha256_file(full)
    return result


def select_historical_releases(
    releases: list[dict],
    *,
    manifest_filename: str,
    current_tag: str,
    window: int,
) -> list[tuple[dict, dict]]:
    """Select up to `window` published releases (excluding current_tag) that contain `manifest_filename`."""
    if window <= 0 or not releases:
        return []
    selected: list[tuple[dict, dict]] = []
    for rel in releases:
        if not isinstance(rel, dict):
            continue
        if rel.get("draft", False):
            continue
        if str(rel.get("tag_name") or "").strip() == current_tag:
            continue
        assets = rel.get("assets") or []
        matched_asset = None
        for asset in assets:
            if isinstance(asset, dict) and str(asset.get("name") or "").strip() == manifest_filename:
                matched_asset = asset
                break
        if matched_asset is not None:
            selected.append((rel, matched_asset))
            if len(selected) >= window:
                break
    return selected


def detect_full_package(out_dir: str, asset_base_url: str, explicit_name: str = "") -> dict | None:
    """Detect primary full package archive in out_dir for manifest full_package metadata."""
    if not out_dir or not os.path.isdir(out_dir):
        return None
    files = sorted(
        name for name in os.listdir(out_dir) if os.path.isfile(os.path.join(out_dir, name))
    )
    chosen: str | None = None
    if explicit_name:
        if explicit_name in files:
            chosen = explicit_name
    else:
        for name in files:
            lower = name.lower()
            if lower.endswith((".zip", ".tar.gz", ".tgz")):
                chosen = name
                break
    if not chosen:
        return None
    full_path = os.path.join(out_dir, chosen)
    lower = chosen.lower()
    compression = "zip" if lower.endswith(".zip") else "tar.gz"
    base = asset_base_url.rstrip("/")
    return {
        "url": f"{base}/{urllib.parse.quote(chosen)}",
        "sha256": compute_sha256_file(full_path),
        "size": os.path.getsize(full_path),
        "compression": compression,
    }


def fetch_releases_list(repo: str, token: str | None, per_page: int = 30) -> list[dict]:
    """List recent GitHub Releases for `repo`, returning [] gracefully on 404."""
    url = f"https://api.github.com/repos/{repo}/releases?per_page={per_page}"
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "ci-worker-delta-release",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, method="GET", headers=headers)
    opener = _build_opener()
    try:
        with opener.open(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            parsed = json.loads(raw) if raw.strip() else []
            return parsed if isinstance(parsed, list) else []
    except urllib.error.HTTPError as e:
        if e.code == 404:
            print(f"Info: no releases accessible at {repo} (HTTP 404); treating as first baseline release.")
            return []
        raise


def download_bytes(url: str, token: str | None = None, *, github_api_asset: bool = False) -> bytes:
    """Download bytes with safe cross-origin redirect header stripping."""
    headers = {"User-Agent": "ci-worker-delta-release"}
    if github_api_asset:
        headers["Accept"] = "application/octet-stream"
        headers["X-GitHub-Api-Version"] = "2022-11-28"
    if token:
        host = urllib.parse.urlparse(url).netloc.lower()
        if host in ("api.github.com", "github.com"):
            headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, method="GET", headers=headers)
    opener = _build_opener()
    with opener.open(req, timeout=120) as resp:
        return resp.read()


def _download_historical_asset(
    release_obj: dict,
    asset_name: str,
    fallback_url: str,
    token: str | None,
) -> bytes:
    """Download a historical release asset via GitHub API asset endpoint when present, else direct URL."""
    for asset in release_obj.get("assets") or []:
        if isinstance(asset, dict) and str(asset.get("name") or "").strip() == asset_name:
            api_url = str(asset.get("url") or "").strip()
            if api_url:
                return download_bytes(api_url, token, github_api_asset=True)
    return download_bytes(fallback_url, token, github_api_asset=False)


def build_pack_manifest_cmd(
    *,
    updater_bin: str,
    root_dir: str,
    version: str,
    channel: str,
    platform: str,
    asset_base_url: str,
    out_dir: str,
    out_manifest: str,
    delta_cfg: dict,
    prev_manifests: list[str],
    prev_dirs: list[str],
    full_package: dict | None = None,
) -> list[str]:
    """Construct the exact `pengj-updater pack-manifest` argument vector."""
    cmd = [
        updater_bin,
        "pack-manifest",
        "--root",
        root_dir,
        "--version",
        version,
        "--channel",
        channel,
        "--platform",
        platform,
        "--asset-base-url",
        asset_base_url,
        "--out-dir",
        out_dir,
        "--out-manifest",
        out_manifest,
        "--patch-threshold",
        f"{delta_cfg['patch_threshold']:.4f}",
        "--compression",
        delta_cfg["compression"],
    ]
    if delta_cfg.get("immutable_components"):
        cmd.extend(["--immutable-components", ",".join(delta_cfg["immutable_components"])])
    if delta_cfg.get("delta_targets"):
        cmd.extend(["--delta-targets", ",".join(delta_cfg["delta_targets"])])
    for pm in prev_manifests:
        cmd.extend(["--prev-manifest", pm])
    for pd in prev_dirs:
        cmd.extend(["--prev-dir", pd])
    if full_package:
        cmd.extend([
            "--full-package-url",
            str(full_package["url"]),
            "--full-package-sha256",
            str(full_package["sha256"]),
            "--full-package-size",
            str(full_package["size"]),
            "--full-package-compression",
            str(full_package["compression"]),
        ])
    return cmd


def build_verify_manifest_cmd(*, updater_bin: str, manifest_path: str, assets_dir: str) -> list[str]:
    """Construct the exact `pengj-updater verify-manifest` argument vector."""
    return [
        updater_bin,
        "verify-manifest",
        "--manifest",
        manifest_path,
        "--assets-dir",
        assets_dir,
    ]


def ensure_updater_cli(updater_repo: str, updater_rev: str, install_root: str) -> str:
    """Ensure `unbound-updater` (or legacy `pengj-updater`) CLI binary is installed in `install_root/bin`."""
    exe_names = ("unbound-updater.exe", "pengj-updater.exe") if os.name == "nt" else ("unbound-updater", "pengj-updater")
    bin_dir = os.path.join(install_root, "bin")

    for exe_name in exe_names:
        candidate = os.path.join(bin_dir, exe_name)
        if os.path.isfile(candidate):
            check = subprocess.run([candidate, "--version"], capture_output=True, text=True)
            if check.returncode == 0:
                print(f"==> Using cached {check.stdout.strip()} ({candidate})", flush=True)
                return candidate

    os.makedirs(install_root, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="unbound-updater-src-") as src_dir:
        print(f"==> Installing unbound-updater CLI from {updater_repo}@{updater_rev}...", flush=True)
        subprocess.run(["git", "init", "-q", src_dir], check=True)
        subprocess.run(["git", "-C", src_dir, "remote", "add", "origin", updater_repo], check=True)
        subprocess.run(
            ["git", "-C", src_dir, "fetch", "-q", "--depth", "1", "origin", updater_rev],
            check=True,
        )
        subprocess.run(["git", "-C", src_dir, "checkout", "-q", "FETCH_HEAD"], check=True)
        cli_crate_dir = os.path.join(src_dir, "crates", "unbound-updater-cli")
        install_path = cli_crate_dir if os.path.isdir(cli_crate_dir) else src_dir
        expected_exe = exe_names[0] if os.path.isdir(cli_crate_dir) else exe_names[1]
        subprocess.run(
            [
                "cargo",
                "install",
                "--quiet",
                "--path",
                install_path,
                "--locked",
                "--force",
                "--root",
                install_root,
            ],
            check=True,
        )

    bin_path = os.path.join(bin_dir, expected_exe)
    if not os.path.isfile(bin_path):
        raise FileNotFoundError(f"Expected updater CLI binary not found after install: {bin_path}")

    check = subprocess.run([bin_path, "--version"], capture_output=True, text=True, check=True)
    print(f"==> Installed {check.stdout.strip()} ({bin_path})", flush=True)
    return bin_path



def _link_or_copy_file(src: str, dst: str) -> None:
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    try:
        if os.path.exists(dst):
            os.remove(dst)
        os.link(src, dst)
        return
    except OSError:
        pass
    shutil.copy2(src, dst)


def _load_prefetch_state(
    prefetch_dir: str | None,
    *,
    release_repo: str,
    manifest_filename: str,
    tag: str,
    window: int,
) -> dict | None:
    if not prefetch_dir or not os.path.isdir(prefetch_dir):
        return None
    meta_path = os.path.join(prefetch_dir, "prefetch_meta.json")
    if not os.path.isfile(meta_path):
        return None
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
    except Exception:
        return None
    if not isinstance(meta, dict):
        return None
    if (
        meta.get("release_repo") != release_repo
        or meta.get("manifest_filename") != manifest_filename
        or meta.get("tag") != tag
        or int(meta.get("window", -1)) != int(window)
    ):
        return None
    return meta


def prefetch_historical_baselines(
    *,
    target_id: str,
    tag: str,
    delta_cfg: dict,
    target_repo: str,
    public_release_repo: str,
    token: str | None,
    prefetch_dir: str,
    updater_bin: str = "pengj-updater",
    releases_fetcher=fetch_releases_list,
    asset_downloader=_download_historical_asset,
) -> dict:
    """Concurrently prefetch historical manifests and delta-eligible baselines during cargo build."""
    release_repo = (public_release_repo or "").strip() or target_repo.strip()
    manifest_filename = f"{delta_cfg['manifest_prefix']}-{target_id}.json"
    window = int(delta_cfg.get("window", 0))
    if not release_repo or window <= 0:
        return {"manifests": 0, "baselines": 0}

    manifests_dir = os.path.join(prefetch_dir, "manifests")
    baselines_dir = os.path.join(prefetch_dir, "baselines")
    os.makedirs(manifests_dir, exist_ok=True)
    os.makedirs(baselines_dir, exist_ok=True)

    releases = releases_fetcher(release_repo, token)
    selected = select_historical_releases(
        releases,
        manifest_filename=manifest_filename,
        current_tag=tag,
        window=window,
    )
    if not selected:
        meta = {
            "release_repo": release_repo,
            "manifest_filename": manifest_filename,
            "tag": tag,
            "window": window,
            "entries": [],
        }
        tmp_meta = os.path.join(prefetch_dir, "prefetch_meta.json.tmp")
        with open(tmp_meta, "w", encoding="utf-8") as f:
            json.dump(meta, f)
        os.replace(tmp_meta, os.path.join(prefetch_dir, "prefetch_meta.json"))
        return {"manifests": 0, "baselines": 0}

    use_native_decompress = probe_native_decompress(updater_bin)

    def _fetch_manifest(item: tuple[int, dict, dict]):
        idx, rel_obj, manifest_asset = item
        rel_tag = str(rel_obj.get("tag_name") or f"prev-{idx}")
        fallback_manifest_url = str(manifest_asset.get("browser_download_url") or "")
        try:
            m_bytes = asset_downloader(rel_obj, manifest_filename, fallback_manifest_url, token)
            doc = json.loads(m_bytes.decode("utf-8"))
            return idx, rel_tag, rel_obj, m_bytes, doc, None
        except Exception as exc:
            return idx, rel_tag, rel_obj, None, None, exc

    manifest_results: dict[int, tuple] = {}
    with ThreadPoolExecutor(max_workers=min(DELTA_DOWNLOAD_WORKERS, len(selected))) as pool:
        futures = [
            pool.submit(_fetch_manifest, (idx, rel_obj, manifest_asset))
            for idx, (rel_obj, manifest_asset) in enumerate(selected)
        ]
        for fut in as_completed(futures):
            idx, rel_tag, rel_obj, m_bytes, doc, exc = fut.result()
            manifest_results[idx] = (rel_tag, rel_obj, m_bytes, doc, exc)

    entries: list[dict] = []
    seen_shas: set[str] = set()
    baseline_tasks: list[dict] = []

    for idx in range(len(selected)):
        rel_tag, rel_obj, manifest_bytes, hist_doc, exc = manifest_results[idx]
        if exc is not None or manifest_bytes is None or hist_doc is None:
            continue
        m_file = f"prev_{idx}.json"
        m_path = os.path.join(manifests_dir, m_file)
        with open(m_path, "wb") as f:
            f.write(manifest_bytes)
        entries.append({"idx": idx, "tag": rel_tag, "manifest_file": m_file, "release": rel_obj})

        for hist_file in hist_doc.get("files") or []:
            if not isinstance(hist_file, dict):
                continue
            try:
                rel_path = normalize_safe_relpath(str(hist_file.get("path") or ""))
            except ValueError:
                continue
            from_sha = str(hist_file.get("sha256") or "").strip().lower()
            if not from_sha or from_sha in seen_shas:
                continue
            component = str(hist_file.get("component") or "").strip() or infer_component(rel_path)
            if not is_delta_eligible(
                rel_path,
                component,
                delta_cfg["immutable_components"],
                delta_cfg["delta_targets"],
            ):
                continue
            archive_url = str(hist_file.get("archive_url") or "").strip()
            if not archive_url:
                continue
            archive_sha = str(hist_file.get("archive_sha256") or "").strip().lower()
            compression = str(hist_file.get("compression") or "none").strip().lower()
            asset_name = urllib.parse.unquote(os.path.basename(urllib.parse.urlparse(archive_url).path))
            seen_shas.add(from_sha)
            baseline_tasks.append({
                "rel_tag": rel_tag,
                "rel_obj": rel_obj,
                "rel_path": rel_path,
                "from_sha": from_sha,
                "asset_name": asset_name,
                "archive_url": archive_url,
                "archive_sha": archive_sha,
                "compression": compression,
                "dest_path": os.path.join(baselines_dir, from_sha),
            })

    def _fetch_baseline(task: dict) -> bool:
        dest_path = task["dest_path"]
        tmp_path = f"{dest_path}.tmp"
        try:
            archive_bytes = asset_downloader(
                task["rel_obj"],
                task["asset_name"],
                task["archive_url"],
                token,
            )
            archive_sha = task["archive_sha"]
            if archive_sha and compute_sha256_bytes(archive_bytes) != archive_sha:
                raise ValueError(f"archive sha256 mismatch for {task['asset_name']}")
            compression = task["compression"]
            if compression == "lz":
                decompress_pjlz1_to_file(
                    archive_bytes,
                    tmp_path,
                    updater_bin=updater_bin,
                    use_native=use_native_decompress,
                )
            elif compression == "none":
                with open(tmp_path, "wb") as f:
                    f.write(archive_bytes)
            else:
                raise ValueError(f"unsupported historical compression '{compression}'")
            if compute_sha256_file(tmp_path) != task["from_sha"]:
                raise ValueError(f"decompressed sha256 mismatch for {task['rel_path']}")
            os.replace(tmp_path, dest_path)
            return True
        except Exception as exc:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            print(
                f"Warn: prefetch baseline '{task['rel_path']}' from {task['rel_tag']} failed ({exc}).",
                file=sys.stderr,
            )
            return False

    prefetched_count = 0
    if baseline_tasks:
        with ThreadPoolExecutor(max_workers=min(DELTA_DOWNLOAD_WORKERS, len(baseline_tasks))) as pool:
            futures = [pool.submit(_fetch_baseline, t) for t in baseline_tasks]
            for fut in as_completed(futures):
                if fut.result():
                    prefetched_count += 1

    meta = {
        "release_repo": release_repo,
        "manifest_filename": manifest_filename,
        "tag": tag,
        "window": window,
        "entries": entries,
    }
    tmp_meta = os.path.join(prefetch_dir, "prefetch_meta.json.tmp")
    with open(tmp_meta, "w", encoding="utf-8") as f:
        json.dump(meta, f)
    os.replace(tmp_meta, os.path.join(prefetch_dir, "prefetch_meta.json"))
    print(
        f"==> Prefetched {len(entries)} historical manifest(s) and {prefetched_count} baseline(s) "
        f"into {prefetch_dir}",
        flush=True,
    )
    return {"manifests": len(entries), "baselines": prefetched_count}


def run_delta_pack(
    *,
    target_id: str,
    delta_root: str,
    delta_platform: str,
    version: str,
    tag: str,
    is_prerelease: bool,
    delta_cfg: dict,
    out_dir: str,
    target_repo: str,
    public_release_repo: str = "",
    token: str | None = None,
    updater_bin: str = "pengj-updater",
    explicit_full_package: str = "",
    private_key_hex: str = "",
    releases_fetcher=fetch_releases_list,
    asset_downloader=_download_historical_asset,
    command_runner=None,
    prefetch_dir: str | None = None,
) -> dict:
    """Execute historical fetch, `pack-manifest`, `verify-manifest`, and copy outputs into `out_dir`."""
    if not os.path.isdir(delta_root):
        raise FileNotFoundError(f"Target '{target_id}' delta_root directory does not exist: '{delta_root}'")

    os.makedirs(out_dir, exist_ok=True)
    release_repo = (public_release_repo or "").strip() or target_repo.strip()
    if not release_repo:
        raise ValueError("Cannot determine release repository (both public_release_repo and target_repo are empty)")

    asset_base_url = f"https://github.com/{release_repo}/releases/download/{tag}"
    manifest_filename = f"{delta_cfg['manifest_prefix']}-{target_id}.json"
    channel = (delta_cfg.get("channel") or "").strip() or ("prerelease" if is_prerelease else "stable")

    full_package = detect_full_package(out_dir, asset_base_url, explicit_name=explicit_full_package)
    current_hashes = scan_directory_hashes(delta_root)
    print(
        f"==> Delta packing target={target_id} platform={delta_platform} channel={channel} "
        f"files={len(current_hashes)} history_repo={release_repo} window={delta_cfg['window']}",
        flush=True,
    )

    with tempfile.TemporaryDirectory(prefix=f"delta-work-{target_id}-") as work_dir:
        prev_manifests_dir = os.path.join(work_dir, "prev_manifests")
        prev_dirs_root = os.path.join(work_dir, "prev_dirs")
        staging_out = os.path.join(work_dir, "delta_out")
        os.makedirs(prev_manifests_dir, exist_ok=True)
        os.makedirs(prev_dirs_root, exist_ok=True)
        os.makedirs(staging_out, exist_ok=True)

        prev_manifest_paths: list[str] = []
        prev_dir_paths: list[str] = []
        downloaded_baselines: set[tuple[str, str]] = set()

        if delta_cfg["window"] > 0:
            prefetch_meta = _load_prefetch_state(
                prefetch_dir,
                release_repo=release_repo,
                manifest_filename=manifest_filename,
                tag=tag,
                window=delta_cfg["window"],
            )
            manifest_results: dict[int, tuple[str, dict, bytes | None, dict | None, Exception | None]] = {}
            selected_count = 0
            if prefetch_meta is not None:
                entries = prefetch_meta.get("entries") or []
                selected_count = len(entries)
                print(
                    f"==> Reusing {selected_count} prefetched historical manifest(s) from {prefetch_dir}",
                    flush=True,
                )
                for idx, entry in enumerate(entries):
                    rel_tag = str(entry.get("tag") or f"prev-{idx}")
                    rel_obj = entry.get("release") or {}
                    m_path = os.path.join(prefetch_dir, "manifests", str(entry.get("manifest_file") or ""))
                    try:
                        with open(m_path, "rb") as f:
                            m_bytes = f.read()
                        doc = json.loads(m_bytes.decode("utf-8"))
                        manifest_results[idx] = (rel_tag, rel_obj, m_bytes, doc, None)
                    except Exception as exc:
                        manifest_results[idx] = (rel_tag, rel_obj, None, None, exc)
            else:
                try:
                    releases = releases_fetcher(release_repo, token)
                except Exception as exc:
                    print(
                        f"Warn: failed to query historical releases from {release_repo} ({exc}); "
                        "continuing with baseline manifest only.",
                        file=sys.stderr,
                    )
                    releases = []

                selected = select_historical_releases(
                    releases,
                    manifest_filename=manifest_filename,
                    current_tag=tag,
                    window=delta_cfg["window"],
                )
                selected_count = len(selected)
                print(
                    f"==> Found {selected_count} historical release(s) with '{manifest_filename}' "
                    f"(window={delta_cfg['window']})",
                    flush=True,
                )

                if selected:
                    def _fetch_manifest(item: tuple[int, dict, dict]) -> tuple[int, str, dict, bytes | None, dict | None, Exception | None]:
                        idx, rel_obj, manifest_asset = item
                        rel_tag = str(rel_obj.get("tag_name") or f"prev-{idx}")
                        fallback_manifest_url = str(manifest_asset.get("browser_download_url") or "")
                        try:
                            m_bytes = asset_downloader(rel_obj, manifest_filename, fallback_manifest_url, token)
                            doc = json.loads(m_bytes.decode("utf-8"))
                            return idx, rel_tag, rel_obj, m_bytes, doc, None
                        except Exception as exc:
                            return idx, rel_tag, rel_obj, None, None, exc

                    with ThreadPoolExecutor(max_workers=min(DELTA_DOWNLOAD_WORKERS, len(selected))) as pool:
                        futures = [pool.submit(_fetch_manifest, (idx, rel_obj, manifest_asset)) for idx, (rel_obj, manifest_asset) in enumerate(selected)]
                        for fut in as_completed(futures):
                            idx, rel_tag, rel_obj, m_bytes, doc, exc = fut.result()
                            manifest_results[idx] = (rel_tag, rel_obj, m_bytes, doc, exc)

            if selected_count > 0:
                use_native_decompress = probe_native_decompress(updater_bin)
                print(
                    f"==> Historical PJLZ1 decoder: {'native pengj-updater decompress' if use_native_decompress else 'pure-Python fallback'} "
                    f"(download_workers={DELTA_DOWNLOAD_WORKERS})",
                    flush=True,
                )

                planned_keys: set[tuple[str, str]] = set()
                prev_dirs_by_idx: dict[int, str] = {}
                baseline_tasks: list[dict] = []

                for idx in range(selected_count):
                    rel_tag, rel_obj, manifest_bytes, hist_doc, exc = manifest_results[idx]
                    if exc is not None or manifest_bytes is None or hist_doc is None:
                        print(
                            f"Warn: failed to fetch/parse historical manifest from {rel_tag} ({exc}); skipping.",
                            file=sys.stderr,
                        )
                        continue

                    pm_path = os.path.join(prev_manifests_dir, f"prev_{idx}.json")
                    with open(pm_path, "wb") as f:
                        f.write(manifest_bytes)
                    prev_manifest_paths.append(pm_path)

                    prev_dir = os.path.join(prev_dirs_root, f"prev_{idx}")
                    os.makedirs(prev_dir, exist_ok=True)
                    prev_dirs_by_idx[idx] = prev_dir

                    for hist_file in hist_doc.get("files") or []:
                        if not isinstance(hist_file, dict):
                            continue
                        try:
                            rel_path = normalize_safe_relpath(str(hist_file.get("path") or ""))
                        except ValueError as path_exc:
                            print(f"Warn: skipping unsafe path in {rel_tag} manifest ({path_exc})", file=sys.stderr)
                            continue

                        current_sha = current_hashes.get(rel_path)
                        from_sha = str(hist_file.get("sha256") or "").strip().lower()
                        if not current_sha or not from_sha or current_sha == from_sha:
                            continue

                        component = str(hist_file.get("component") or "").strip() or infer_component(rel_path)
                        if not is_delta_eligible(
                            rel_path,
                            component,
                            delta_cfg["immutable_components"],
                            delta_cfg["delta_targets"],
                        ):
                            continue

                        key = (rel_path, from_sha)
                        if key in planned_keys:
                            continue

                        archive_url = str(hist_file.get("archive_url") or "").strip()
                        archive_sha = str(hist_file.get("archive_sha256") or "").strip().lower()
                        compression = str(hist_file.get("compression") or "none").strip().lower()
                        if not archive_url:
                            continue

                        asset_name = urllib.parse.unquote(
                            os.path.basename(urllib.parse.urlparse(archive_url).path)
                        )
                        dest_path = os.path.join(prev_dir, *rel_path.split("/"))
                        planned_keys.add(key)
                        baseline_tasks.append(
                            {
                                "idx": idx,
                                "rel_tag": rel_tag,
                                "rel_obj": rel_obj,
                                "rel_path": rel_path,
                                "from_sha": from_sha,
                                "asset_name": asset_name,
                                "archive_url": archive_url,
                                "archive_sha": archive_sha,
                                "compression": compression,
                                "dest_path": dest_path,
                            }
                        )

                def _fetch_and_restore_baseline(task: dict) -> tuple[int, tuple[str, str], bool]:
                    idx = task["idx"]
                    rel_tag = task["rel_tag"]
                    rel_path = task["rel_path"]
                    from_sha = task["from_sha"]
                    dest_path = task["dest_path"]
                    compression = task["compression"]
                    if prefetch_dir:
                        cached_baseline = os.path.join(prefetch_dir, "baselines", from_sha)
                        if os.path.isfile(cached_baseline):
                            try:
                                _link_or_copy_file(cached_baseline, dest_path)
                                return idx, (rel_path, from_sha), True
                            except Exception as link_exc:
                                print(
                                    f"Warn: failed to reuse prefetched baseline '{rel_path}' ({link_exc}); downloading.",
                                    file=sys.stderr,
                                )
                    archive_bytes: bytes | None = None
                    try:
                        archive_bytes = asset_downloader(
                            task["rel_obj"],
                            task["asset_name"],
                            task["archive_url"],
                            token,
                        )
                        archive_sha = task["archive_sha"]
                        if archive_sha and compute_sha256_bytes(archive_bytes) != archive_sha:
                            raise ValueError(f"archive sha256 mismatch for {task['asset_name']}")
                        if compression == "lz":
                            decompress_pjlz1_to_file(
                                archive_bytes,
                                dest_path,
                                updater_bin=updater_bin,
                                use_native=use_native_decompress,
                            )
                        elif compression == "none":
                            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
                            with open(dest_path, "wb") as f:
                                f.write(archive_bytes)
                        else:
                            raise ValueError(f"unsupported historical compression '{compression}'")
                        archive_bytes = None
                        if compute_sha256_file(dest_path) != from_sha:
                            try:
                                os.remove(dest_path)
                            except OSError:
                                pass
                            raise ValueError(f"decompressed sha256 mismatch for {rel_path}")
                        return idx, (rel_path, from_sha), True
                    except Exception as exc:
                        print(
                            f"Warn: failed to fetch/restore baseline '{rel_path}' from {rel_tag} ({exc}); skipping delta.",
                            file=sys.stderr,
                        )
                        return idx, (rel_path, from_sha), False
                    finally:
                        archive_bytes = None

                succeeded_idxs: set[int] = set()
                if baseline_tasks:
                    with ThreadPoolExecutor(max_workers=min(DELTA_DOWNLOAD_WORKERS, len(baseline_tasks))) as pool:
                        futures = [pool.submit(_fetch_and_restore_baseline, t) for t in baseline_tasks]
                        for fut in as_completed(futures):
                            idx, key, ok = fut.result()
                            if ok:
                                downloaded_baselines.add(key)
                                succeeded_idxs.add(idx)

                for idx in sorted(succeeded_idxs):
                    prev_dir_paths.append(prev_dirs_by_idx[idx])

        out_manifest_staged = os.path.join(staging_out, manifest_filename)
        pack_cmd = build_pack_manifest_cmd(
            updater_bin=updater_bin,
            root_dir=delta_root,
            version=version,
            channel=channel,
            platform=delta_platform,
            asset_base_url=asset_base_url,
            out_dir=staging_out,
            out_manifest=out_manifest_staged,
            delta_cfg=delta_cfg,
            prev_manifests=prev_manifest_paths,
            prev_dirs=prev_dir_paths,
            full_package=full_package,
        )
        runner = command_runner or (lambda cmd: subprocess.run(cmd, check=True))
        print(f"==> Running: {' '.join(pack_cmd)}", flush=True)
        runner(pack_cmd)

        signed_public_key_hex = ""
        if str(private_key_hex or "").strip():
            _, signed_public_key_hex = sign_manifest_file(out_manifest_staged, private_key_hex)
            print(
                f"==> Signed {manifest_filename} with Ed25519 (public_key={signed_public_key_hex})",
                flush=True,
            )
        else:
            print(
                f"==> Info: {ENV_RELEASE_ED25519_PRIVATE_KEY_HEX} not configured; emitting unsigned {manifest_filename}.",
                flush=True,
            )

        verify_cmd = build_verify_manifest_cmd(
            updater_bin=updater_bin,
            manifest_path=out_manifest_staged,
            assets_dir=staging_out,
        )
        print(f"==> Running: {' '.join(verify_cmd)}", flush=True)
        runner(verify_cmd)

        emitted: list[str] = []
        for fname in sorted(os.listdir(staging_out)):
            src = os.path.join(staging_out, fname)
            if not os.path.isfile(src):
                continue
            dst = os.path.join(out_dir, fname)
            if os.path.exists(dst):
                raise ValueError(
                    f"Delta asset filename collision in release output directory: '{fname}'"
                )
            shutil.copy2(src, dst)
            emitted.append(fname)

    print(
        f"==> Staged {len(emitted)} delta release file(s) (manifest={manifest_filename}) into {out_dir}",
        flush=True,
    )
    return {
        "manifest_filename": manifest_filename,
        "emitted_files": emitted,
        "prev_manifests_count": len(prev_manifest_paths),
        "prev_baselines_count": len(downloaded_baselines),
        "signed": bool(signed_public_key_hex),
        "public_key_hex": signed_public_key_hex,
    }


def main():
    if len(sys.argv) >= 2 and sys.argv[1] == "--derive-public-key-env":
        raw_priv = os.environ.get(ENV_RELEASE_ED25519_PRIVATE_KEY_HEX, "").strip()
        if not raw_priv:
            print(
                f"Info: {ENV_RELEASE_ED25519_PRIVATE_KEY_HEX} not configured; skipping {ENV_RELEASE_ED25519_PUBLIC_KEY_HEX} injection.",
                flush=True,
            )
            return
        pub_hex = derive_ed25519_public_key_hex(raw_priv)
        gh_env = os.environ.get("GITHUB_ENV", "").strip()
        if gh_env:
            with open(gh_env, "a", encoding="utf-8") as f:
                f.write(f"{ENV_RELEASE_ED25519_PUBLIC_KEY_HEX}={pub_hex}\n")
        print(f"Injected {ENV_RELEASE_ED25519_PUBLIC_KEY_HEX}={pub_hex}", flush=True)
        return

    if len(sys.argv) >= 2 and sys.argv[1] == "--install-only":
        updater_repo = os.environ["DELTA_UPDATER_REPO"].strip()
        updater_rev = os.environ["DELTA_UPDATER_REV"].strip()
        install_root = os.environ["DELTA_UPDATER_INSTALL_ROOT"].strip()
        bin_path = ensure_updater_cli(updater_repo, updater_rev, install_root)
        bin_dir = os.path.dirname(bin_path)
        gh_path = os.environ.get("GITHUB_PATH", "").strip()
        if gh_path:
            with open(gh_path, "a", encoding="utf-8") as f:
                f.write(bin_dir + "\n")
        return

    prefetch_mode = False
    prefetch_dir_arg = ""
    positional: list[str] = []
    i = 1
    while i < len(sys.argv):
        arg = sys.argv[i]
        if arg == "--prefetch":
            prefetch_mode = True
        elif arg == "--prefetch-dir" and i + 1 < len(sys.argv):
            prefetch_dir_arg = sys.argv[i + 1].strip()
            i += 1
        elif arg.startswith("--prefetch-dir="):
            prefetch_dir_arg = arg.split("=", 1)[1].strip()
        else:
            positional.append(arg)
        i += 1

    if not positional:
        print(
            "Usage: delta_release.py [--prefetch] [--prefetch-dir <dir>] <target_id> | --install-only",
            file=sys.stderr,
        )
        sys.exit(2)

    target_id = positional[0].strip()
    prefetch_dir = prefetch_dir_arg or os.environ.get("DELTA_PREFETCH_DIR", "").strip()
    cwd = os.getcwd()
    manifest_path = os.path.join(cwd, ".pengj-templates", "ci-worker.toml")
    if not os.path.isfile(manifest_path):
        print(f"Missing worker manifest: {manifest_path}", file=sys.stderr)
        sys.exit(1)

    with open(manifest_path, "rb") as f:
        cfg = tomllib.load(f)

    release_cfg = cfg.get("release") or {}
    delta_cfg_env = os.environ.get("DELTA_CONFIG_JSON", "").strip()
    delta_cfg = (
        resolve_delta_config(json.loads(delta_cfg_env))
        if delta_cfg_env
        else resolve_delta_config(release_cfg.get("delta"))
    )
    if not delta_cfg["enabled"]:
        print("Delta release is disabled; skipping.")
        return

    target = None
    for t in release_cfg.get("target") or []:
        if str(t.get("id") or "").strip() == target_id:
            target = t
            break
    if target is None:
        print(f"Release target '{target_id}' not found in {manifest_path}", file=sys.stderr)
        sys.exit(1)

    raw_delta_root = str(target.get("delta_root") or "").strip()
    if not raw_delta_root:
        print(f"Release target '{target_id}' does not declare delta_root; skipping delta packing.")
        return

    delta_root = raw_delta_root if os.path.isabs(raw_delta_root) else os.path.join(cwd, raw_delta_root)
    delta_platform = str(target.get("delta_platform") or target_id).strip() or target_id
    explicit_full_pkg = str(target.get("full_package_asset") or "").strip()

    version = os.environ["RELEASE_VERSION"].strip()
    tag = os.environ["RELEASE_TAG"].strip()
    is_prerelease = os.environ.get("IS_PRERELEASE", "false").strip().lower() == "true"
    out_dir = os.environ.get("RELEASE_OUT_DIR", "").strip() or os.path.join(cwd, "..", "release-out", target_id)
    target_repo = os.environ.get("TARGET_REPO", "").strip()
    public_release_repo = (
        decode_public_release_repo(
            os.environ.get("PUBLIC_RELEASE_REPO", ""),
            os.environ.get("PUBLIC_RELEASE_REPO_B64", ""),
        )
        or str(release_cfg.get("public_release_repo") or "").strip()
    )
    token = os.environ.get("TARGET_TOKEN", "").strip() or None
    updater_bin = os.environ.get("UNBOUND_UPDATER_BIN", "").strip() or os.environ.get("PENGJ_UPDATER_BIN", "").strip() or shutil.which("unbound-updater") or shutil.which("pengj-updater") or "unbound-updater"

    if prefetch_mode:
        if not prefetch_dir:
            print("Warn: --prefetch requested without --prefetch-dir or DELTA_PREFETCH_DIR; skipping.", file=sys.stderr)
            return
        try:
            prefetch_historical_baselines(
                target_id=target_id,
                tag=tag,
                delta_cfg=delta_cfg,
                target_repo=target_repo,
                public_release_repo=public_release_repo,
                token=token,
                prefetch_dir=prefetch_dir,
                updater_bin=updater_bin,
            )
        except Exception as exc:
            print(f"Warn: background delta prefetch failed ({exc}); pack step will fall back.", file=sys.stderr)
        return

    run_delta_pack(
        target_id=target_id,
        delta_root=delta_root,
        delta_platform=delta_platform,
        version=version,
        tag=tag,
        is_prerelease=is_prerelease,
        delta_cfg=delta_cfg,
        out_dir=out_dir,
        target_repo=target_repo,
        public_release_repo=public_release_repo,
        token=token,
        updater_bin=updater_bin,
        explicit_full_package=explicit_full_pkg,
        private_key_hex=os.environ.get(ENV_RELEASE_ED25519_PRIVATE_KEY_HEX, "").strip(),
        prefetch_dir=prefetch_dir or None,
    )


if __name__ == "__main__":
    main()
