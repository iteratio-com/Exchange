#!/usr/bin/env python3
"""Checkmk Linux Agent Plugin: WordPress Security & Vulnerability Monitoring.

Discovers local WordPress installations, inspects core, plugins, and themes
via WP-CLI as the site owner, matches
installed components against the cached Wordfence Intelligence Production
Vulnerability Feed, and outputs one JSON payload per site under:

    <<<wp_security:sep(0)>>>

Configuration is optionally read from /etc/check_mk/wp_security.cfg (JSON)
or the path specified in the WP_SECURITY_CONFIG environment variable.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import pwd
import re
import stat
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_PATH = "/etc/check_mk/wp_security.cfg"
DEFAULT_SEARCH_PATHS = [
    "/var/www/vhosts/*/httpdocs",
    "/var/www/html",
]
DEFAULT_WP_CLI_PATH = "/usr/local/bin/wp"
DEFAULT_FEED_URL = (
    "https://www.wordfence.com/api/intelligence/v3/vulnerabilities/production"
)
DEFAULT_FEED_CACHE_FILE = "/var/cache/check_mk/wp_security_wordfence.json"
DEFAULT_FEED_SOURCE = "auto"
DEFAULT_WPVULN_BASE_URL = "https://www.wpvulnerability.net"
DEFAULT_WPVULN_CACHE_FILE = "/var/cache/check_mk/wp_security_wpvulnerability.json"
DEFAULT_FEED_CACHE_TTL = 6 * 3600  # 6 hours
DEFAULT_FEED_TIMEOUT = 30
DEFAULT_WP_CLI_TIMEOUT = 30
USER_AGENT = "Checkmk-WP-Security-Agent/1.1"

# ---------------------------------------------------------------------------
# Embedded PHP/WordPress version comparison logic (self-contained for hosts)
# ---------------------------------------------------------------------------

_QUALIFIER_RANK: dict[str, int] = {
    "dev": 0,
    "alpha": 1,
    "a": 1,
    "beta": 2,
    "b": 2,
    "rc": 3,
    "pl": 5,
    "p": 5,
}
_STABLE_RANK = 4
_TOKEN_RE = re.compile(r"(\d+|[a-zA-Z]+)")


def _split_version(version: str) -> tuple[list[int], list[tuple[int, int | str]]]:
    cleaned = version.strip()
    if cleaned.startswith(("v", "V")) and len(cleaned) > 1 and cleaned[1].isdigit():
        cleaned = cleaned[1:]

    raw_tokens = _TOKEN_RE.findall(cleaned)
    numeric_parts: list[int] = []
    tail_tokens: list[str] = []

    in_tail = False
    for tok in raw_tokens:
        if not in_tail and tok.isdigit():
            numeric_parts.append(int(tok))
        else:
            in_tail = True
            tail_tokens.append(tok)

    while len(numeric_parts) > 1 and numeric_parts[-1] == 0:
        numeric_parts.pop()

    if not numeric_parts:
        numeric_parts = [0]

    qualifiers: list[tuple[int, int | str]] = []
    for tok in tail_tokens:
        if tok.isdigit():
            qualifiers.append((1, int(tok)))
        else:
            low = tok.lower()
            if low in _QUALIFIER_RANK:
                qualifiers.append((0, _QUALIFIER_RANK[low]))
            else:
                qualifiers.append((-1, low))

    return numeric_parts, qualifiers


def compare_versions(ver_a: str, ver_b: str) -> int:
    """Compare two WordPress/PHP version strings (-1, 0, or 1)."""
    num_a, qual_a = _split_version(ver_a)
    num_b, qual_b = _split_version(ver_b)

    max_num_len = max(len(num_a), len(num_b))
    for idx in range(max_num_len):
        a_val = num_a[idx] if idx < len(num_a) else 0
        b_val = num_b[idx] if idx < len(num_b) else 0
        if a_val < b_val:
            return -1
        if a_val > b_val:
            return 1

    if not qual_a and not qual_b:
        return 0

    if not qual_a:
        first_kind, first_val = qual_b[0]
        if first_kind == 0 and isinstance(first_val, int):
            if _STABLE_RANK < first_val:
                return -1
            if _STABLE_RANK > first_val:
                return 1
            return 0
        return 1 if first_kind < 0 else -1

    if not qual_b:
        first_kind, first_val = qual_a[0]
        if first_kind == 0 and isinstance(first_val, int):
            if first_val < _STABLE_RANK:
                return -1
            if first_val > _STABLE_RANK:
                return 1
            return 0
        return -1 if first_kind < 0 else 1

    max_q_len = max(len(qual_a), len(qual_b))
    for idx in range(max_q_len):
        if idx >= len(qual_a):
            return -1
        if idx >= len(qual_b):
            return 1
        kind_a, val_a = qual_a[idx]
        kind_b, val_b = qual_b[idx]
        if kind_a != kind_b:
            return -1 if kind_a < kind_b else 1
        if val_a != val_b:
            return -1 if val_a < val_b else 1  # type: ignore[operator]

    return 0


def is_version_in_range(
    version: str,
    from_version: str | None,
    from_inclusive: bool,
    to_version: str | None,
    to_inclusive: bool,
) -> bool:
    """Return True if version falls within the given range bounds."""
    if not version or not version.strip():
        return False

    if from_version and from_version.strip() != "*":
        cmp_from = compare_versions(version, from_version)
        if from_inclusive:
            if cmp_from < 0:
                return False
        elif cmp_from <= 0:
            return False

    if to_version and to_version.strip() != "*":
        cmp_to = compare_versions(version, to_version)
        if to_inclusive:
            if cmp_to > 0:
                return False
        elif cmp_to >= 0:
            return False

    return True


def is_version_affected(
    version: str,
    affected_versions: dict[str, Any] | None,
) -> bool:
    """Return True if version matches any range in affected_versions."""
    if not version or not affected_versions:
        return False

    for range_spec in affected_versions.values():
        if not isinstance(range_spec, dict):
            continue
        if is_version_in_range(
            version=version,
            from_version=range_spec.get("from_version", "*"),
            from_inclusive=bool(range_spec.get("from_inclusive", True)),
            to_version=range_spec.get("to_version", "*"),
            to_inclusive=bool(range_spec.get("to_inclusive", True)),
        ):
            return True

    return False


# ---------------------------------------------------------------------------
# Configuration loading
# ---------------------------------------------------------------------------


def load_config(config_path: str | None = None) -> dict[str, Any]:
    """Load optional JSON configuration file with sensible defaults."""
    cfg: dict[str, Any] = {
        "search_paths": list(DEFAULT_SEARCH_PATHS),
        "wp_cli_path": DEFAULT_WP_CLI_PATH,
        "php_binary": None,
        "proxy_url": None,
        "feed_source": DEFAULT_FEED_SOURCE,
        "wordfence_api_key": None,
        "feed_url": DEFAULT_FEED_URL,
        "feed_cache_file": DEFAULT_FEED_CACHE_FILE,
        "wpvulnerability_base_url": DEFAULT_WPVULN_BASE_URL,
        "wpvulnerability_cache_file": DEFAULT_WPVULN_CACHE_FILE,
        "feed_cache_ttl": DEFAULT_FEED_CACHE_TTL,
        "feed_timeout": DEFAULT_FEED_TIMEOUT,
        "wp_cli_timeout": DEFAULT_WP_CLI_TIMEOUT,
        "self_cache_file": None,
        "self_cache_ttl": 0,
    }

    path = config_path or os.environ.get("WP_SECURITY_CONFIG") or DEFAULT_CONFIG_PATH
    if path and os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as fh:
                user_cfg = json.load(fh)
            if isinstance(user_cfg, dict):
                for key in cfg:
                    if key in user_cfg and user_cfg[key] is not None:
                        cfg[key] = user_cfg[key]
        except (OSError, ValueError):
            pass

    return cfg


# ---------------------------------------------------------------------------
# WordPress installation discovery & safe inspection via wp-cli
# ---------------------------------------------------------------------------


def _has_wp_config(wp_dir: Path) -> bool:
    """Check for wp-config.php in wp_dir or its parent directory."""
    if (wp_dir / "wp-config.php").is_file():
        return True
    parent_cfg = wp_dir.parent / "wp-config.php"
    if parent_cfg.is_file() and not (wp_dir.parent / "wp-settings.php").is_file():
        return True
    return False


def discover_wp_installations(search_paths: list[str]) -> list[Path]:
    """Find unique WordPress root directories matching search_paths globs."""
    found: list[Path] = []
    seen_real: set[str] = set()

    for pattern in search_paths:
        if not pattern:
            continue
        for candidate in sorted(glob.glob(pattern)):
            wp_dir = Path(candidate)
            if not wp_dir.is_dir():
                continue
            if not (wp_dir / "wp-includes" / "version.php").is_file():
                continue
            if not _has_wp_config(wp_dir):
                continue
            real = os.path.realpath(str(wp_dir))
            if real not in seen_real:
                seen_real.add(real)
                found.append(wp_dir)

    return found


def _resolve_wp_cli(configured_path: str) -> str | None:
    """Resolve the wp-cli binary path."""
    if configured_path and os.path.isfile(configured_path) and os.access(configured_path, os.X_OK):
        return configured_path
    return shutil.which("wp")


def _php_has_mysqli(php_bin: str) -> bool:
    """Return True if the given PHP binary has the mysqli extension enabled."""
    try:
        proc = subprocess.run(
            [php_bin, "-m"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            return False
        return any(line.strip().lower() == "mysqli" for line in proc.stdout.splitlines())
    except (OSError, subprocess.TimeoutExpired):
        return False


def _php_version_sort_key(path: str) -> tuple[int, ...]:
    """Extract numeric version segments from a PHP binary path for descending sort."""
    nums = [int(part) for part in re.findall(r"\d+", path)]
    return tuple(nums) if nums else (0,)


def _resolve_php_binary(
    configured_php: str | None = None,
    plesk_php_glob: str = "/opt/plesk/php/*/bin/php",
) -> str | None:
    """Resolve a PHP binary with mysqli support (handles Plesk multi-PHP hosts)."""
    if configured_php:
        cfg_php = configured_php.strip()
        if cfg_php and os.path.isfile(cfg_php) and os.access(cfg_php, os.X_OK):
            return cfg_php

    plesk_candidates = sorted(
        {
            p
            for p in glob.glob(plesk_php_glob)
            if os.path.isfile(p) and os.access(p, os.X_OK)
        },
        key=_php_version_sort_key,
        reverse=True,
    )
    for candidate in plesk_candidates:
        if _php_has_mysqli(candidate):
            return candidate

    default_php = shutil.which("php")
    if default_php and _php_has_mysqli(default_php):
        return None

    if plesk_candidates:
        return plesk_candidates[0]

    sys_candidates: list[str] = []
    for pattern in ("/usr/bin/php8.*", "/usr/bin/php7.*"):
        sys_candidates.extend(glob.glob(pattern))

    sys_candidates = sorted(set(sys_candidates), key=_php_version_sort_key, reverse=True)
    for candidate in sys_candidates:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            if _php_has_mysqli(candidate):
                return candidate

    return None


def _is_php_script(wp_bin: str) -> bool:
    """Return True if wp_bin is a PHP script or PHAR archive."""
    if wp_bin.endswith(".phar"):
        return True
    try:
        with open(wp_bin, "rb") as fh:
            head = fh.read(128)
        if head.startswith(b"<?php"):
            return True
        if head.startswith(b"#!"):
            first_line = head.splitlines()[0].decode("utf-8", errors="ignore").lower()
            if "php" in first_line:
                return True
    except OSError:
        pass
    return False


def _site_owner(wp_dir: Path) -> pwd.struct_passwd:
    """Only trust a directory owner below a protected root-owned prefix."""
    if not wp_dir.is_absolute() or ".." in wp_dir.parts:
        raise ValueError("Expected an absolute WordPress path without '..'")
    uid = 0
    for directory in (*reversed(wp_dir.parents), wp_dir):
        entry = directory.lstat()
        if not stat.S_ISDIR(entry.st_mode):
            raise ValueError(f"Unsafe directory or symlink: {directory}")
        if uid and entry.st_uid != uid:
            raise ValueError(f"Conflicting owners at {directory}")
        uid = entry.st_uid
        if not uid and entry.st_mode & 0o022:
            raise ValueError(f"Writable parent directory: {directory}")
    if not uid:
        raise ValueError("WordPress directory is owned by root")
    owner = pwd.getpwuid(uid)
    if owner.pw_uid != uid or owner.pw_gid == 0:
        raise ValueError("Unsafe site account")
    if os.geteuid() and (os.geteuid() != uid or os.getuid() != uid
                         or os.getegid() != owner.pw_gid or 0 in os.getgroups()):
        raise ValueError("Agent account does not match the site owner")
    return owner


def _run_wp_cli(
    wp_bin: str,
    wp_dir: Path,
    owner: pwd.struct_passwd,
    args: list[str],
    timeout: int = DEFAULT_WP_CLI_TIMEOUT,
    php_bin: str | None = None,
) -> tuple[int, str, str]:
    """Execute wp-cli with mandatory non-invasive flags and isolated cache."""
    wp_args = [
        wp_bin,
        *args,
        f"--path={wp_dir}",
        "--skip-plugins",
        "--skip-themes",
    ]
    if php_bin and _is_php_script(wp_bin):
        cmd = [php_bin, *wp_args]
    else:
        cmd = wp_args

    if not owner.pw_uid or not owner.pw_gid:
        return 1, "", "Refusing privileged WP-CLI execution"
    credentials: dict[str, Any] = {}
    if os.geteuid() == 0:
        if sys.version_info < (3, 9):
            return 1, "", "Python 3.9+ required to drop privileges"
        credentials.update(user=owner.pw_uid, group=owner.pw_gid, extra_groups=[])
    env = {
        "HOME": owner.pw_dir,
        "USER": owner.pw_name,
        "LOGNAME": owner.pw_name,
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "WP_CLI_DISABLE_AUTO_CHECK_UPDATE": "1",
    }
    if php_bin:
        env["WP_CLI_PHP"] = php_bin
        php_dir = os.path.dirname(php_bin)
        if php_dir:
            env["PATH"] = f"{php_dir}{os.pathsep}{env.get('PATH', '')}"
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            cwd="/",
            stdin=subprocess.DEVNULL,
            errors="replace",
            **credentials,
            check=False,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)


def _extract_domain_from_url(url: str) -> str | None:
    """Extract host (and optional subpath) from a siteurl string."""
    url = url.strip()
    if not url:
        return None
    if "://" not in url:
        url = f"https://{url}"
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return None
    host = (parsed.hostname or "").strip()
    if not host:
        return None
    subpath = parsed.path.strip("/")
    return f"{host}/{subpath}" if subpath else host


def _parse_json_list(raw: str, command: str, errors: list[str]) -> list[dict[str, Any]]:
    """Keep usable rows and report incomplete inventories."""
    try:
        data = json.loads(raw)
    except ValueError:
        errors.append(f"{command}: invalid or empty JSON output")
        return []
    if not isinstance(data, list):
        errors.append(f"{command}: expected a JSON array")
        return []
    field = "version" if command == "core check-update" else "name"
    rows = [row for row in data if isinstance(row, dict)
            and isinstance(row.get(field), str) and row[field].strip()]
    if len(rows) != len(data):
        errors.append(f"{command}: skipped {len(data) - len(rows)} invalid entries")
    if field == "name" and any(
        str(row.get("status")).lower() != "dropin"
        and not str(row.get("version") or "").strip() for row in rows
    ):
        errors.append(f"{command}: missing component version")
    return rows


def inspect_wp_site(
    wp_dir: Path,
    wp_bin: str | None,
    timeout: int = DEFAULT_WP_CLI_TIMEOUT,
    php_bin: str | None = None,
    debug: bool = False,
) -> dict[str, Any]:
    """Inspect a single WordPress installation and return raw component data."""
    errors: list[str] = []
    site_id: str | None = None
    core_version = ""
    core_update_version: str | None = None
    plugins: list[dict[str, Any]] = []
    themes: list[dict[str, Any]] = []

    try:
        owner = _site_owner(wp_dir)
    except (OSError, KeyError, ValueError) as exc:
        errors.append(f"WP-CLI skipped for {wp_dir}: {exc}")
    else:
        if not wp_bin:
            errors.append("wp-cli binary not found")

    if debug and errors:
        print(f"[debug] path={str(wp_dir)!r} skipped={errors[0]!r}", file=sys.stderr)

    if wp_bin and not errors:
        # 1. Primary site URL
        rc, out, _ = _run_wp_cli(
            wp_bin, wp_dir, owner, ["option", "get", "siteurl"], timeout, php_bin=php_bin
        )
        if rc == 0 and out:
            site_id = _extract_domain_from_url(out.splitlines()[0])

        if debug:
            print(
                f"[debug] site={site_id or wp_dir} path={str(wp_dir)!r} "
                f"user={owner.pw_name} uid={owner.pw_uid} gid={owner.pw_gid}",
                file=sys.stderr,
            )

        # 2. Core version
        rc, out, err = _run_wp_cli(
            wp_bin, wp_dir, owner, ["core", "version"], timeout, php_bin=php_bin
        )
        if rc == 0 and out:
            core_version = out.splitlines()[0].strip()
        else:
            errors.append(f"core version failed: {err or rc}")

        # 3. Core updates
        rc, out, err = _run_wp_cli(
            wp_bin,
            wp_dir,
            owner,
            ["core", "check-update", "--format=json"],
            timeout,
            php_bin=php_bin,
        )
        if rc == 0:
            for update in _parse_json_list(out, "core check-update", errors):
                version = update["version"].strip()
                if not core_update_version or compare_versions(version, core_update_version) > 0:
                    core_update_version = version
        else:
            errors.append(f"core check-update failed: {err or rc}")

        # 4. Installed plugins
        rc, out, err = _run_wp_cli(
            wp_bin,
            wp_dir,
            owner,
            ["plugin", "list", "--format=json"],
            timeout,
            php_bin=php_bin,
        )
        if rc == 0:
            for item in _parse_json_list(out, "plugin list", errors):
                plugins.append(
                    {
                        "name": str(item.get("name", "")).strip(),
                        "status": str(item.get("status", "unknown")).strip().lower(),
                        "version": str(item.get("version", "")).strip(),
                        "update": str(item.get("update", "none")).strip().lower(),
                        "update_version": str(item.get("update_version", "") or "").strip(),
                    }
                )
        else:
            errors.append(f"plugin list failed: {err or rc}")

        # 5. Installed themes
        rc, out, err = _run_wp_cli(
            wp_bin,
            wp_dir,
            owner,
            ["theme", "list", "--format=json"],
            timeout,
            php_bin=php_bin,
        )
        if rc == 0:
            for item in _parse_json_list(out, "theme list", errors):
                themes.append(
                    {
                        "name": str(item.get("name", "")).strip(),
                        "status": str(item.get("status", "unknown")).strip().lower(),
                        "version": str(item.get("version", "")).strip(),
                        "update": str(item.get("update", "none")).strip().lower(),
                        "update_version": str(item.get("update_version", "") or "").strip(),
                    }
                )
        else:
            errors.append(f"theme list failed: {err or rc}")
    if not site_id:
        site_id = str(wp_dir)
        if not errors:
            errors.append("Could not determine WordPress site URL")
    if not core_version and not errors:
        errors.append("Could not determine WordPress core version")

    return {
        "site": site_id,
        "path": str(wp_dir),
        "core": {
            "version": core_version,
            "update_available": bool(core_update_version),
            "update_version": core_update_version or "",
        },
        "plugins": plugins,
        "themes": themes,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# Wordfence Intelligence Production Feed caching & memory-efficient indexing
# ---------------------------------------------------------------------------


def _build_compact_index(
    raw_feed: dict[str, Any],
    allowed_keys: set[tuple[str, str]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Convert raw Wordfence feed into a compact index keyed by '<type>:<slug>'.

    If ``allowed_keys`` is provided, only entries matching installed components
    are retained in memory, drastically reducing RAM usage on constrained hosts.
    """
    # Already compact index format?
    if raw_feed.get("_format") == "wp_security_compact_v1" and isinstance(
        raw_feed.get("index"), dict
    ):
        existing_index: dict[str, list[dict[str, Any]]] = raw_feed["index"]
        if allowed_keys is None:
            return existing_index
        wanted = {f"{ctype}:{slug}" for ctype, slug in allowed_keys}
        return {k: v for k, v in existing_index.items() if k in wanted}

    index: dict[str, list[dict[str, Any]]] = {}
    wanted_keys = (
        {f"{ctype}:{slug}" for ctype, slug in allowed_keys}
        if allowed_keys is not None
        else None
    )

    for vuln_id, entry in raw_feed.items():
        if not isinstance(entry, dict):
            continue
        software_list = entry.get("software")
        if not isinstance(software_list, list):
            continue

        cve_val = entry.get("cve")
        cve_id = str(cve_val).strip() if cve_val else f"WF-{entry.get('id', vuln_id)}"
        title = str(entry.get("title", "Unknown vulnerability")).strip()

        cvss = entry.get("cvss")
        cvss_score = 0.0
        cvss_rating = "Unknown"
        if isinstance(cvss, dict):
            try:
                cvss_score = float(cvss.get("score") or 0.0)
            except (TypeError, ValueError):
                cvss_score = 0.0
            cvss_rating = str(cvss.get("rating") or "Unknown").strip()

        for sw in software_list:
            if not isinstance(sw, dict):
                continue
            sw_type = str(sw.get("type", "")).strip().lower()
            if sw_type == "wordpress":
                sw_type = "core"
            sw_slug = str(sw.get("slug", "")).strip().lower()
            if not sw_type or not sw_slug:
                continue

            key = f"{sw_type}:{sw_slug}"
            if wanted_keys is not None and key not in wanted_keys:
                continue

            patched_versions_raw = sw.get("patched_versions")
            patched_versions = (
                [str(v) for v in patched_versions_raw]
                if isinstance(patched_versions_raw, list)
                else []
            )

            compact_record = {
                "cve": cve_id,
                "title": title,
                "cvss_score": cvss_score,
                "cvss_rating": cvss_rating,
                "patched": bool(sw.get("patched", False)),
                "patched_versions": patched_versions,
                "remediation": str(sw.get("remediation") or "").strip(),
                "affected_versions": sw.get("affected_versions") or {},
            }
            index.setdefault(key, []).append(compact_record)

    return index


def _atomic_write_json(target_path: Path, payload: dict[str, Any]) -> None:
    """Atomically write JSON payload to target_path via a temp file + os.replace."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".wp_security_",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_fh:
            json.dump(payload, tmp_fh, separators=(",", ":"))
        os.replace(tmp_name, str(target_path))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _http_get_json(
    url: str,
    timeout: int,
    proxy_url: str | None = None,
    api_key: str | None = None,
) -> dict[str, Any]:
    """Perform an HTTP GET request and parse the JSON object response."""
    handlers: list[urllib.request.BaseHandler] = []
    if proxy_url:
        handlers.append(
            urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
        )
    opener = urllib.request.build_opener(*handlers)
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    if api_key and api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    req = urllib.request.Request(url, headers=headers)
    with opener.open(req, timeout=timeout) as resp:
        raw_bytes = resp.read()
    data = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Unexpected JSON feed root type (expected JSON object)")
    return data


def _download_wordfence_feed(
    feed_url: str,
    timeout: int,
    proxy_url: str | None = None,
    api_key: str | None = None,
) -> dict[str, Any]:
    """Download the Wordfence Intelligence v3 Production JSON feed."""
    return _http_get_json(
        url=feed_url,
        timeout=timeout,
        proxy_url=proxy_url,
        api_key=api_key,
    )


def load_wordfence_feed(
    cache_file: str,
    feed_url: str,
    ttl: int,
    timeout: int,
    proxy_url: str | None,
    allowed_keys: set[tuple[str, str]] | None = None,
    api_key: str | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], bool, str | None]:
    """Load Wordfence vulnerability index with caching and stale-cache fallback.

    Returns:
        ``(index, is_stale, warning_message)``
    """
    cache_path = Path(cache_file)
    now = time.time()

    # 1. Fresh cache hit
    if cache_path.is_file():
        try:
            age = now - cache_path.stat().st_mtime
            if age <= ttl:
                with open(cache_path, encoding="utf-8") as fh:
                    cached_data = json.load(fh)
                if isinstance(cached_data, dict):
                    index = _build_compact_index(cached_data, allowed_keys=allowed_keys)
                    return index, False, None
        except (OSError, ValueError):
            pass

    # 2. Download fresh feed
    download_error: str | None = None
    if not (api_key and api_key.strip()) and "/api/intelligence/v3/" in feed_url:
        download_error = "Wordfence Intelligence API v3 requires an API key"
    else:
        try:
            raw_feed = _download_wordfence_feed(
                feed_url=feed_url,
                timeout=timeout,
                proxy_url=proxy_url,
                api_key=api_key,
            )
            # Compact full feed for disk cache (drops descriptions/references to save RAM & disk)
            full_compact = _build_compact_index(raw_feed, allowed_keys=None)
            del raw_feed
            try:
                _atomic_write_json(
                    cache_path,
                    {
                        "_format": "wp_security_compact_v1",
                        "fetched_at": int(now),
                        "index": full_compact,
                    },
                )
            except OSError:
                pass

            if allowed_keys is not None:
                wanted = {f"{ctype}:{slug}" for ctype, slug in allowed_keys}
                filtered = {k: v for k, v in full_compact.items() if k in wanted}
                return filtered, False, None
            return full_compact, False, None

        except (urllib.error.URLError, OSError, ValueError, TimeoutError) as exc:
            download_error = str(exc)

    # 3. Fallback to stale cache
    if cache_path.is_file():
        try:
            with open(cache_path, encoding="utf-8") as fh:
                stale_data = json.load(fh)
            if isinstance(stale_data, dict):
                index = _build_compact_index(stale_data, allowed_keys=allowed_keys)
                return (
                    index,
                    True,
                    f"Wordfence feed download failed ({download_error}); using stale cache",
                )
        except (OSError, ValueError):
            pass

    return (
        {},
        True,
        f"Wordfence feed unavailable and no cache present ({download_error})",
    )


# ---------------------------------------------------------------------------
# WPVulnerability API client (free, no API key required)
# ---------------------------------------------------------------------------

_WPVULN_SEV_MAP: dict[str, str] = {
    "l": "Low",
    "low": "Low",
    "m": "Medium",
    "medium": "Medium",
    "h": "High",
    "high": "High",
    "c": "Critical",
    "critical": "Critical",
}


def _parse_wpvuln_operator(
    op_obj: dict[str, Any],
) -> tuple[dict[str, Any], bool, list[str]]:
    """Convert WPVulnerability operator object to Wordfence-compatible range."""
    min_ver = str(op_obj.get("min_version") or "").strip() or None
    min_op = str(op_obj.get("min_operator") or "").strip().lower()
    max_ver = str(op_obj.get("max_version") or "").strip() or None
    max_op = str(op_obj.get("max_operator") or "").strip().lower()

    unfixed_raw = str(op_obj.get("unfixed", "0")).strip().lower()
    patched = unfixed_raw not in ("1", "true", "yes")

    from_version = "*"
    from_inclusive = True
    to_version = "*"
    to_inclusive = True

    if min_ver:
        if min_op == "eq":
            from_version = min_ver
            from_inclusive = True
            to_version = min_ver
            to_inclusive = True
        else:
            from_version = min_ver
            from_inclusive = min_op != "gt"

    if max_ver:
        if max_op == "eq":
            from_version = max_ver
            from_inclusive = True
            to_version = max_ver
            to_inclusive = True
        else:
            to_version = max_ver
            to_inclusive = max_op != "lt"

    patched_versions: list[str] = []
    if patched and max_ver and max_op == "lt":
        patched_versions = [max_ver]

    affected_versions = {
        "wpv": {
            "from_version": from_version,
            "from_inclusive": from_inclusive,
            "to_version": to_version,
            "to_inclusive": to_inclusive,
        }
    }
    return affected_versions, patched, patched_versions


def _parse_wpvuln_entries(
    slug: str,
    payload: dict[str, Any],
) -> list[dict[str, Any]]:
    """Normalize a WPVulnerability API JSON payload into compact records."""
    data = payload.get("data")
    if not isinstance(data, dict):
        return []

    raw_list = data.get("vulnerability")
    if raw_list is None:
        raw_list = data.get("vulnerabilities")
    if not isinstance(raw_list, list):
        return []

    records: list[dict[str, Any]] = []
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue

        cve_id = ""
        sources = entry.get("source")
        if isinstance(sources, list):
            for src in sources:
                if not isinstance(src, dict):
                    continue
                src_id = str(src.get("id") or "").strip()
                src_name = str(src.get("name") or "").strip().lower()
                if src_id.upper().startswith("CVE-") or (src_name == "cve" and src_id):
                    cve_id = src_id
                    break
        if not cve_id:
            fallback_id = entry.get("uuid") or entry.get("id") or "unknown"
            cve_id = f"WPV-{fallback_id}"

        title = str(
            entry.get("name") or entry.get("title") or f"{slug} vulnerability"
        ).strip()

        impact = entry.get("impact")
        cvss: dict[str, Any] = {}
        if isinstance(impact, dict) and isinstance(impact.get("cvss"), dict):
            cvss = impact["cvss"]
        elif isinstance(entry.get("cvss"), dict):
            cvss = entry["cvss"]

        cvss_score = 0.0
        try:
            cvss_score = float(cvss.get("score") or 0.0)
        except (TypeError, ValueError):
            cvss_score = 0.0

        sev_raw = str(
            cvss.get("severity") or cvss.get("sev") or cvss.get("rating") or ""
        ).strip()
        cvss_rating = _WPVULN_SEV_MAP.get(
            sev_raw.lower(), sev_raw.capitalize() if sev_raw else "Unknown"
        )

        op_obj = entry.get("operator")
        affected_versions, patched, patched_versions = _parse_wpvuln_operator(
            op_obj if isinstance(op_obj, dict) else {}
        )
        remediation = (
            f"Update to {', '.join(patched_versions)} or later."
            if patched_versions
            else ""
        )

        records.append(
            {
                "cve": cve_id,
                "title": title,
                "cvss_score": cvss_score,
                "cvss_rating": cvss_rating,
                "patched": patched,
                "patched_versions": patched_versions,
                "remediation": remediation,
                "affected_versions": affected_versions,
            }
        )

    return records


def load_wpvulnerability_feed(
    cache_file: str,
    base_url: str,
    ttl: int,
    timeout: int,
    proxy_url: str | None,
    components: set[tuple[str, str, str]],
) -> tuple[dict[str, list[dict[str, Any]]], bool, str | None]:
    """Query WPVulnerability API per installed component with disk caching."""
    cache_path = Path(cache_file)
    now = time.time()
    cached_entries: dict[str, dict[str, Any]] = {}

    if cache_path.is_file():
        try:
            with open(cache_path, encoding="utf-8") as fh:
                raw_cache = json.load(fh)
            if (
                isinstance(raw_cache, dict)
                and raw_cache.get("_format") == "wp_security_wpvuln_v1"
                and isinstance(raw_cache.get("entries"), dict)
            ):
                cached_entries = raw_cache["entries"]
        except (OSError, ValueError):
            cached_entries = {}

    clean_base = base_url.rstrip("/")
    index: dict[str, list[dict[str, Any]]] = {}
    any_stale = False
    errors: list[str] = []
    cache_dirty = False

    def _append_unique(index_key: str, records: list[dict[str, Any]]) -> None:
        bucket = index.setdefault(index_key, [])
        seen = {(r.get("cve"), r.get("title")) for r in bucket}
        for rec in records:
            sig = (rec.get("cve"), rec.get("title"))
            if sig not in seen:
                seen.add(sig)
                bucket.append(rec)

    for comp_type, slug, ver in sorted(components):
        if comp_type == "core":
            if not ver:
                continue
            cache_key = f"core:{ver}"
            index_key = "core:wordpress"
            url = f"{clean_base}/core/{urllib.parse.quote(ver, safe='')}/"
        elif comp_type in ("plugin", "theme"):
            cache_key = f"{comp_type}:{slug}"
            index_key = cache_key
            url = f"{clean_base}/{comp_type}/{urllib.parse.quote(slug, safe='')}/"
        else:
            continue

        cached_item = cached_entries.get(cache_key)
        if isinstance(cached_item, dict):
            fetched_at = float(cached_item.get("fetched_at") or 0)
            if (now - fetched_at) <= ttl and isinstance(cached_item.get("records"), list):
                if cached_item["records"]:
                    _append_unique(index_key, cached_item["records"])
                continue

        try:
            payload = _http_get_json(url=url, timeout=timeout, proxy_url=proxy_url)
            api_err = payload.get("error")
            if api_err not in (0, None, "0"):
                raise ValueError(str(payload.get("message") or f"API error {api_err}"))
            records = _parse_wpvuln_entries(slug=slug, payload=payload)
            cached_entries[cache_key] = {
                "fetched_at": int(now),
                "records": records,
            }
            cache_dirty = True
            if records:
                _append_unique(index_key, records)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                cached_entries[cache_key] = {"fetched_at": int(now), "records": []}
                cache_dirty = True
            else:
                any_stale = True
                errors.append(f"{cache_key}: HTTP {exc.code}")
                if isinstance(cached_item, dict) and isinstance(
                    cached_item.get("records"), list
                ):
                    _append_unique(index_key, cached_item["records"])
        except (urllib.error.URLError, OSError, ValueError, TimeoutError) as exc:
            any_stale = True
            errors.append(f"{cache_key}: {exc}")
            if isinstance(cached_item, dict) and isinstance(
                cached_item.get("records"), list
            ):
                _append_unique(index_key, cached_item["records"])

    if cache_dirty:
        try:
            _atomic_write_json(
                cache_path,
                {
                    "_format": "wp_security_wpvuln_v1",
                    "entries": cached_entries,
                },
            )
        except OSError:
            pass

    warning_msg: str | None = None
    if errors:
        preview = "; ".join(errors[:3])
        if len(errors) > 3:
            preview += f" (+{len(errors) - 3} more)"
        warning_msg = f"WPVulnerability API partial/failed ({preview})"

    return index, any_stale, warning_msg


# ---------------------------------------------------------------------------
# Vulnerability matching
# ---------------------------------------------------------------------------


def match_vulnerabilities(
    site_data: dict[str, Any],
    vuln_index: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Match a site's core, plugins, and themes against the vulnerability index."""
    matches: list[dict[str, Any]] = []
    components: list[tuple[str, str, str, str]] = []

    core_ver = str(site_data.get("core", {}).get("version", "")).strip()
    if core_ver:
        components.append(("core", "wordpress", core_ver, "active"))

    for plugin in site_data.get("plugins", []):
        slug = str(plugin.get("name", "")).strip().lower()
        ver = str(plugin.get("version", "")).strip()
        status = str(plugin.get("status", "inactive")).strip().lower()
        if slug and ver:
            components.append(("plugin", slug, ver, status))

    for theme in site_data.get("themes", []):
        slug = str(theme.get("name", "")).strip().lower()
        ver = str(theme.get("version", "")).strip()
        status = str(theme.get("status", "inactive")).strip().lower()
        if slug and ver:
            components.append(("theme", slug, ver, status))

    for comp_type, slug, installed_ver, status in components:
        entries = vuln_index.get(f"{comp_type}:{slug}", [])
        for entry in entries:
            if is_version_affected(installed_ver, entry.get("affected_versions")):
                matches.append(
                    {
                        "component_type": comp_type,
                        "slug": slug,
                        "installed_version": installed_ver,
                        "status": status,
                        "cve": entry["cve"],
                        "title": entry["title"],
                        "cvss_score": entry["cvss_score"],
                        "cvss_rating": entry["cvss_rating"],
                        "patched": entry["patched"],
                        "patched_versions": entry["patched_versions"],
                        "remediation": entry["remediation"],
                    }
                )

    return matches


def _has_fresh_cache(cache_file: str, ttl: int) -> bool:
    """Return True if cache_file exists and is within ttl seconds."""
    path = Path(cache_file)
    if not path.is_file():
        return False
    try:
        return (time.time() - path.stat().st_mtime) <= ttl
    except OSError:
        return False


def collect_all_sites(
    config: dict[str, Any],
    debug: bool = False,
) -> list[dict[str, Any]]:
    """Discover all WordPress sites, inspect them, and match vulnerabilities."""
    wp_dirs = discover_wp_installations(config["search_paths"])
    if debug:
        print(f"[debug] discovered sites: {len(wp_dirs)}", file=sys.stderr)
    if not wp_dirs:
        return []

    wp_bin = _resolve_wp_cli(str(config.get("wp_cli_path", DEFAULT_WP_CLI_PATH)))
    php_bin = _resolve_php_binary(config.get("php_binary"))
    wp_timeout = int(config.get("wp_cli_timeout", DEFAULT_WP_CLI_TIMEOUT))
    if debug:
        print(
            f"[debug] wp_cli={wp_bin!r}, php_binary={php_bin!r}",
            file=sys.stderr,
        )

    sites: list[dict[str, Any]] = []
    installed_keys: set[tuple[str, str]] = set()
    installed_components: set[tuple[str, str, str]] = set()

    for wp_dir in wp_dirs:
        site_data = inspect_wp_site(
            wp_dir,
            wp_bin=wp_bin,
            timeout=wp_timeout,
            debug=debug,
            php_bin=php_bin,
        )
        sites.append(site_data)
        core_ver = str(site_data["core"].get("version") or "").strip()
        if core_ver:
            installed_keys.add(("core", "wordpress"))
            installed_components.add(("core", "wordpress", core_ver))
        for plugin in site_data["plugins"]:
            slug = str(plugin.get("name") or "").strip().lower()
            ver = str(plugin.get("version") or "").strip()
            status = str(plugin.get("status") or "").strip().lower()
            if slug and ver and status != "dropin":
                installed_keys.add(("plugin", slug))
                installed_components.add(("plugin", slug, ""))
        for theme in site_data["themes"]:
            slug = str(theme.get("name") or "").strip().lower()
            ver = str(theme.get("version") or "").strip()
            status = str(theme.get("status") or "").strip().lower()
            if slug and ver and status != "dropin":
                installed_keys.add(("theme", slug))
                installed_components.add(("theme", slug, ""))

    feed_source = str(config.get("feed_source") or DEFAULT_FEED_SOURCE).strip().lower()
    api_key = str(config.get("wordfence_api_key") or "").strip() or None
    wf_cache_file = str(config["feed_cache_file"])
    wf_ttl = int(config["feed_cache_ttl"])
    wf_timeout = int(config["feed_timeout"])
    proxy_url = config.get("proxy_url")

    active_source = "wordfence_v3"
    if feed_source == "wpvulnerability":
        active_source = "wpvulnerability"
        vuln_index, feed_stale, feed_warning = load_wpvulnerability_feed(
            cache_file=str(config["wpvulnerability_cache_file"]),
            base_url=str(config["wpvulnerability_base_url"]),
            ttl=wf_ttl,
            timeout=wf_timeout,
            proxy_url=proxy_url,
            components=installed_components,
        )
    elif feed_source == "wordfence":
        vuln_index, feed_stale, feed_warning = load_wordfence_feed(
            cache_file=wf_cache_file,
            feed_url=str(config["feed_url"]),
            ttl=wf_ttl,
            timeout=wf_timeout,
            proxy_url=proxy_url,
            allowed_keys=installed_keys,
            api_key=api_key,
        )
    else:
        # auto: prefer Wordfence v3 when API key or fresh cache exists; else WPVulnerability
        if api_key or _has_fresh_cache(wf_cache_file, wf_ttl):
            vuln_index, feed_stale, feed_warning = load_wordfence_feed(
                cache_file=wf_cache_file,
                feed_url=str(config["feed_url"]),
                ttl=wf_ttl,
                timeout=wf_timeout,
                proxy_url=proxy_url,
                allowed_keys=installed_keys,
                api_key=api_key,
            )
            if feed_stale and not vuln_index:
                wf_err = feed_warning
                active_source = "wpvulnerability"
                vuln_index, feed_stale, wpv_warning = load_wpvulnerability_feed(
                    cache_file=str(config["wpvulnerability_cache_file"]),
                    base_url=str(config["wpvulnerability_base_url"]),
                    ttl=wf_ttl,
                    timeout=wf_timeout,
                    proxy_url=proxy_url,
                    components=installed_components,
                )
                if wpv_warning and wf_err:
                    feed_warning = f"{wf_err}; {wpv_warning}"
                else:
                    feed_warning = wpv_warning
        else:
            active_source = "wpvulnerability"
            vuln_index, feed_stale, feed_warning = load_wpvulnerability_feed(
                cache_file=str(config["wpvulnerability_cache_file"]),
                base_url=str(config["wpvulnerability_base_url"]),
                ttl=wf_ttl,
                timeout=wf_timeout,
                proxy_url=proxy_url,
                components=installed_components,
            )

    if debug:
        print(
            f"[debug] feed_source={active_source}, stale={feed_stale}, warning={feed_warning!r}",
            file=sys.stderr,
        )

    now_ts = int(time.time())
    for site_data in sites:
        site_data["vulnerabilities"] = match_vulnerabilities(site_data, vuln_index)
        site_data["feed_source"] = active_source
        site_data["feed_stale"] = feed_stale
        site_data["feed_warning"] = feed_warning
        site_data["timestamp"] = now_ts

    return sites


def _maybe_read_self_cache(cache_file: str | None, ttl: int) -> str | None:
    """Return cached agent section output if self-caching is enabled and fresh."""
    if not cache_file or ttl <= 0:
        return None
    path = Path(cache_file)
    if not path.is_file():
        return None
    try:
        if (time.time() - path.stat().st_mtime) <= ttl:
            return path.read_text(encoding="utf-8")
    except OSError:
        pass
    return None


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line options for standalone testing and troubleshooting."""
    parser = argparse.ArgumentParser(
        description="Checkmk agent plugin for WordPress security and vulnerability monitoring.",
    )
    parser.add_argument(
        "-c",
        "--config",
        default=None,
        help=f"Path to JSON config file (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Print PHP/WP-CLI paths, site accounts and feed source to stderr",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Agent plugin entry point."""
    args = parse_args(argv)
    config = load_config(args.config)
    self_cache_file = config.get("self_cache_file")
    self_cache_ttl = int(config.get("self_cache_ttl") or 0)

    cached_output = _maybe_read_self_cache(self_cache_file, self_cache_ttl)
    if cached_output is not None:
        sys.stdout.write(cached_output)
        return 0

    sites = collect_all_sites(config, debug=args.debug)
    if not sites:
        return 0

    lines = ["<<<wp_security:sep(0)>>>"]
    for site in sites:
        lines.append(json.dumps(site, separators=(",", ":")))
    output = "\n".join(lines) + "\n"

    if self_cache_file and self_cache_ttl > 0:
        try:
            cache_path = Path(self_cache_file)
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".wp_security_out_",
                suffix=".tmp",
                dir=str(cache_path.parent),
            )
            with os.fdopen(fd, "w", encoding="utf-8") as tmp_fh:
                tmp_fh.write(output)
            os.replace(tmp_name, str(cache_path))
        except OSError:
            pass

    sys.stdout.write(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
