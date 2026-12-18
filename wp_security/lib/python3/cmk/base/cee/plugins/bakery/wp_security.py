#!/usr/bin/env python3
"""Agent Bakery plugin for WordPress Security & Vulnerability Monitoring.

Compatible with Checkmk 2.3.0 and Checkmk 2.5.0 commercial editions, with
graceful fallback if imported on Checkmk Raw Edition.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

try:
    from cmk.base.cee.plugins.bakery.bakery_api.v1 import (
        FileGenerator,
        OS,
        Plugin,
        PluginConfig,
        password_store,
        register,
    )

    _BAKERY_AVAILABLE = True
except ImportError:
    _BAKERY_AVAILABLE = False
    password_store = None  # type: ignore[assignment]


DEFAULT_BAKERY_SEARCH_PATHS = ["/var/www/vhosts/*/httpdocs"]
DEFAULT_CACHE_INTERVAL = 3600
DEFAULT_WP_CLI_PATH = "/usr/local/bin/wp"


def _extract_password(raw_pw: Any) -> str | None:
    """Extract a password string from Checkmk 2.3/2.5 Password FormSpec values."""
    if not raw_pw:
        return None
    if isinstance(raw_pw, str):
        return raw_pw.strip() or None
    if isinstance(raw_pw, tuple):
        if len(raw_pw) == 3 and raw_pw[0] == "cmk_postprocessed":
            kind, value = raw_pw[1], raw_pw[2]
            if kind == "explicit_password" and isinstance(value, tuple) and len(value) >= 2:
                return str(value[1]).strip() or None
            if kind == "stored_password" and isinstance(value, tuple) and value and password_store is not None:
                return str(password_store.extract(("store", str(value[0])))).strip() or None
        if len(raw_pw) == 2:
            if raw_pw[0] == "password":
                return str(raw_pw[1]).strip() or None
            if raw_pw[0] == "store" and password_store is not None:
                return str(password_store.extract(raw_pw)).strip() or None
    return None


def get_wp_security_files(conf: Mapping[str, Any]) -> FileGenerator:
    """Yield the Linux agent plugin and JSON configuration file for Agent Bakery."""
    if not conf or conf.get("deployment") == "do_not_deploy":
        return

    cache_interval = int(conf.get("cache_interval", DEFAULT_CACHE_INTERVAL))
    search_paths = [
        str(p).strip()
        for p in (conf.get("search_paths") or DEFAULT_BAKERY_SEARCH_PATHS)
        if str(p).strip()
    ]
    if not search_paths:
        search_paths = list(DEFAULT_BAKERY_SEARCH_PATHS)

    wp_cli_path = str(conf.get("wp_cli_path") or DEFAULT_WP_CLI_PATH).strip()
    php_binary = str(conf.get("php_binary") or "").strip() or None
    feed_source = str(conf.get("feed_source") or "auto").strip().lower()
    wordfence_api_key = _extract_password(conf.get("wordfence_api_key"))
    proxy_url = str(conf.get("proxy_url") or "").strip() or None

    config_payload: dict[str, Any] = {
        "search_paths": search_paths,
        "wp_cli_path": wp_cli_path,
        "feed_source": feed_source,
    }
    if php_binary:
        config_payload["php_binary"] = php_binary
    if wordfence_api_key:
        config_payload["wordfence_api_key"] = wordfence_api_key
    if proxy_url:
        config_payload["proxy_url"] = proxy_url

    yield Plugin(
        base_os=OS.LINUX,
        source=Path("wp_security.py"),
        interval=cache_interval,
    )
    yield PluginConfig(
        base_os=OS.LINUX,
        lines=json.dumps(config_payload, indent=2).splitlines(),
        target=Path("wp_security.cfg"),
        include_header=False,
    )


if _BAKERY_AVAILABLE:
    register.bakery_plugin(
        name="wp_security",
        files_function=get_wp_security_files,
    )
