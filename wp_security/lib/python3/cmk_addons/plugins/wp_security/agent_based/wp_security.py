#!/usr/bin/env python3
"""Checkmk agent-based plugin for WordPress Security & Vulnerability Monitoring.

Strictly compatible with Checkmk 2.3.0 and Checkmk 2.5.0 using cmk.agent_based.v2.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, NamedTuple

from cmk.agent_based.v2 import (
    AgentSection,
    CheckPlugin,
    CheckResult,
    DiscoveryResult,
    Metric,
    Result,
    Service,
    State,
    StringTable,
)

from cmk_addons.plugins.wp_security.lib.version_compare import compare_versions

Section = dict[str, dict[str, Any]]

DEFAULT_CHECK_PARAMETERS: dict[str, Any] = {
    "cvss_warn": 4.0,
    "cvss_crit": 7.5,
    "unpatched_state": "crit",
    "inactive_handling": "warn_only",
    "pending_updates_state": "warn",
    "ignored_cves": [],
    "ignored_slugs": [],
    "show_all_vulnerabilities": False,
}

_STATE_MAP: dict[str, State] = {
    "ok": State.OK,
    "warn": State.WARN,
    "crit": State.CRIT,
}

_STATE_LABEL: dict[State, str] = {
    State.OK: "OK",
    State.WARN: "WARN",
    State.CRIT: "CRIT",
    State.UNKNOWN: "UNKNOWN",
}

_STATE_SORT_PRIORITY: dict[State, int] = {
    State.CRIT: 3,
    State.WARN: 2,
    State.UNKNOWN: 1,
    State.OK: 0,
}


def _parse_site_entry(entry: object, groups: dict[str, list[dict[str, Any]]]) -> None:
    if not isinstance(entry, dict):
        return
    site = str(entry.get("site") or "").strip()
    if not site:
        return
    groups.setdefault(site, []).append(entry)


def parse_wp_security(string_table: StringTable) -> Section:
    """Parse JSON lines from <<<wp_security:sep(0)>>> into a site-keyed dict."""
    groups: dict[str, list[dict[str, Any]]] = {}
    if not string_table:
        return {}

    # Primary format: one JSON object per line
    all_lines: list[str] = []
    for row in string_table:
        if not row:
            continue
        line = row[0].strip()
        if not line:
            continue
        all_lines.append(line)
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, list):
            for item in obj:
                _parse_site_entry(item, groups)
        else:
            _parse_site_entry(obj, groups)

    # Fallback: single multi-line JSON payload
    if not groups and all_lines:
        try:
            combined = json.loads("\n".join(all_lines))
        except ValueError:
            return {}
        if isinstance(combined, list):
            for item in combined:
                _parse_site_entry(item, groups)
        else:
            _parse_site_entry(combined, groups)

    # Keep unique service names stable. Qualify every duplicate by path.
    parsed = {site: rows[0] for site, rows in groups.items() if len(rows) == 1}
    for site, rows in groups.items():
        if len(rows) == 1:
            continue
        for row in rows:
            base = f"{site} [{row.get('path') or 'unknown path'}]"
            item = base
            index = 1
            while item in parsed:
                index += 1
                item = f"{base} #{index}"
            parsed[item] = row
    return parsed


def discover_wp_security(section: Section) -> DiscoveryResult:
    """Discover one WP Security service per WordPress installation."""
    for site in sorted(section):
        yield Service(item=site)


def _evaluate_vulnerability_state(
    cvss_score: float,
    patched: bool,
    status: str,
    cvss_warn: float,
    cvss_crit: float,
    unpatched_state: State,
    inactive_handling: str,
) -> State | None:
    """Determine the Checkmk State for a single matched vulnerability.

    Returns ``None`` if the vulnerability should be ignored (e.g., inactive component
    with ``inactive_handling == "ignore"``).
    """
    is_inactive = status == "inactive"
    if is_inactive and inactive_handling == "ignore":
        return None

    if cvss_score >= cvss_crit:
        state = State.CRIT
    elif cvss_score >= cvss_warn:
        state = State.WARN
    else:
        state = State.OK

    if not patched:
        state = State.worst(state, unpatched_state)

    if is_inactive and inactive_handling == "warn_only" and state == State.CRIT:
        state = State.WARN

    return state


class _EvaluatedVuln(NamedTuple):
    state: State
    cvss_score: float
    slug: str
    installed_ver: str
    status: str
    cve: str
    patched: bool
    patched_versions: list[str]
    detail_line: str


def _highest_version(versions: list[str]) -> str | None:
    """Return the highest version string using WordPress/PHP ordering."""
    best: str | None = None
    for ver in versions:
        cleaned = ver.strip()
        if not cleaned:
            continue
        if best is None or compare_versions(cleaned, best) > 0:
            best = cleaned
    return best


def _format_component_summary_line(entries: list[_EvaluatedVuln]) -> str:
    """Format one consolidated detail line for a component, highlighting the latest fix."""
    if len(entries) == 1:
        return entries[0].detail_line

    first = entries[0]
    worst_state = State.worst(*(e.state for e in entries))
    max_cvss = max(e.cvss_score for e in entries)
    unpatched_cnt = sum(1 for e in entries if not e.patched)
    all_fix_versions = [
        ver
        for e in entries
        if e.patched
        for ver in e.patched_versions
    ]
    latest_fix = _highest_version(all_fix_versions)

    if unpatched_cnt == 0 and latest_fix:
        fix_str = f"Fix available: {latest_fix}"
    elif unpatched_cnt == 0:
        fix_str = "Fix available: Yes"
    elif latest_fix:
        fix_str = (
            f"No fix available ({unpatched_cnt} without fix; "
            f"latest partial fix: {latest_fix})"
        )
    else:
        fix_str = f"No fix available ({unpatched_cnt} without fix)"

    inactive_note = " (inactive)" if first.status == "inactive" else ""
    return (
        f"[{_STATE_LABEL[worst_state]}] {first.slug} {first.installed_ver}{inactive_note} - "
        f"{len(entries)} vulnerabilities (highest CVSS {max_cvss:.1f}, "
        f"e.g. {first.cve}; {fix_str})"
    )


def check_wp_security(
    item: str,
    params: Mapping[str, Any],
    section: Section,
) -> CheckResult:
    """Evaluate vulnerabilities and pending updates for a WordPress site."""
    site_data = section.get(item)
    if site_data is None:
        return

    cvss_warn = float(params.get("cvss_warn", DEFAULT_CHECK_PARAMETERS["cvss_warn"]))
    cvss_crit = float(params.get("cvss_crit", DEFAULT_CHECK_PARAMETERS["cvss_crit"]))
    unpatched_state = _STATE_MAP.get(
        str(params.get("unpatched_state", "crit")).lower(),
        State.CRIT,
    )
    inactive_handling = str(params.get("inactive_handling", "warn_only")).lower()
    pending_updates_state = _STATE_MAP.get(
        str(params.get("pending_updates_state", "warn")).lower(),
        State.WARN,
    )
    ignored_cves = {
        str(c).strip().upper()
        for c in params.get("ignored_cves", [])
        if str(c).strip()
    }
    ignored_slugs = {
        str(s).strip().lower()
        for s in params.get("ignored_slugs", [])
        if str(s).strip()
    }

    raw_vulns = site_data.get("vulnerabilities") or []
    show_all = bool(params.get("show_all_vulnerabilities", False))
    evaluated_vulns: list[_EvaluatedVuln] = []
    affected_slugs: list[str] = []
    affected_slug_set: set[str] = set()
    ignored_count = 0

    for vuln in raw_vulns:
        if not isinstance(vuln, dict):
            continue

        cve = str(vuln.get("cve") or "UNKNOWN").strip()
        slug = str(vuln.get("slug") or "unknown").strip().lower()
        installed_ver = str(vuln.get("installed_version") or "?").strip()
        status = str(vuln.get("status") or "active").strip().lower()
        title = str(vuln.get("title") or "Unknown vulnerability").strip()
        patched = bool(vuln.get("patched", False))
        patched_versions = [
            str(v).strip()
            for v in (vuln.get("patched_versions") or [])
            if str(v).strip()
        ]
        try:
            cvss_score = float(vuln.get("cvss_score") or 0.0)
        except (TypeError, ValueError):
            cvss_score = 0.0

        if cve.upper() in ignored_cves or slug in ignored_slugs:
            ignored_count += 1
            continue

        vuln_state = _evaluate_vulnerability_state(
            cvss_score=cvss_score,
            patched=patched,
            status=status,
            cvss_warn=cvss_warn,
            cvss_crit=cvss_crit,
            unpatched_state=unpatched_state,
            inactive_handling=inactive_handling,
        )
        if vuln_state is None:
            ignored_count += 1
            continue

        if patched and patched_versions:
            fix_str = f"Fix available: {', '.join(patched_versions)}"
        elif patched:
            fix_str = "Fix available: Yes"
        else:
            fix_str = "No fix available"
        inactive_note = " (inactive)" if status == "inactive" else ""
        detail_line = (
            f"[{_STATE_LABEL[vuln_state]}] {slug} {installed_ver}{inactive_note} - "
            f"{cve} (CVSS {cvss_score:.1f}, {fix_str}) - {title}"
        )
        evaluated_vulns.append(
            _EvaluatedVuln(
                state=vuln_state,
                cvss_score=cvss_score,
                slug=slug,
                installed_ver=installed_ver,
                status=status,
                cve=cve,
                patched=patched,
                patched_versions=patched_versions,
                detail_line=detail_line,
            )
        )
        if slug not in affected_slug_set:
            affected_slug_set.add(slug)
            affected_slugs.append(slug)

    # Sort vulnerabilities by severity descending, then CVSS descending, then slug
    evaluated_vulns.sort(
        key=lambda row: (-_STATE_SORT_PRIORITY[row.state], -row.cvss_score, row.slug, row.cve)
    )

    total_vulns = len(evaluated_vulns)
    unpatched_vulns = sum(1 for row in evaluated_vulns if not row.patched)
    highest_cvss = max((row.cvss_score for row in evaluated_vulns), default=0.0)
    worst_vuln_state = (
        State.worst(*(row.state for row in evaluated_vulns))
        if evaluated_vulns
        else State.OK
    )

    core = site_data.get("core") or {}
    core_version = str(core.get("version") or "unknown")
    plugins = site_data.get("plugins") or []
    themes = site_data.get("themes") or []

    # Build primary vulnerability summary & details
    if show_all:
        detail_lines = [row.detail_line for row in evaluated_vulns]
    else:
        grouped: dict[tuple[str, str, str], list[_EvaluatedVuln]] = {}
        for row in evaluated_vulns:
            grouped.setdefault((row.slug, row.installed_ver, row.status), []).append(row)
        detail_lines = [_format_component_summary_line(group) for group in grouped.values()]
        if any(len(group) > 1 for group in grouped.values()):
            detail_lines.append(
                "Showing latest fix per component "
                "(enable 'Show all individual vulnerabilities' in rule parameters for full CVE list)."
            )
    if ignored_count:
        detail_lines.append(f"Ignored vulnerabilities (rules/inactive): {ignored_count}")

    if total_vulns > 0:
        slug_preview = ", ".join(affected_slugs[:5])
        if len(affected_slugs) > 5:
            slug_preview += f" (+{len(affected_slugs) - 5} more)"
        summary = (
            f"{total_vulns} {'vulnerability' if total_vulns == 1 else 'vulnerabilities'} "
            f"({unpatched_vulns} without fix, highest CVSS {highest_cvss:.1f}, "
            f"affected: {slug_preview})"
        )
        yield Result(
            state=worst_vuln_state,
            summary=summary,
            details="\n".join(detail_lines),
        )
    else:
        summary = (
            f"No known vulnerabilities "
            f"(WordPress {core_version}, {len(plugins)} plugins, {len(themes)} themes)"
        )
        yield Result(
            state=State.OK,
            summary=summary,
            details="\n".join(detail_lines) if detail_lines else summary,
        )

    # Check pending non-CVE updates
    pending_updates: list[str] = []
    if (
        core.get("update_available")
        and "wordpress" not in ignored_slugs
        and "wordpress" not in affected_slug_set
    ):
        upd_ver = str(core.get("update_version") or "newer")
        pending_updates.append(f"core: wordpress {core_version} -> {upd_ver}")

    for comp_label, comp_list in (("plugin", plugins), ("theme", themes)):
        for comp in comp_list:
            if not isinstance(comp, dict):
                continue
            slug = str(comp.get("name") or "").strip().lower()
            if not slug or slug in ignored_slugs or slug in affected_slug_set:
                continue
            status = str(comp.get("status") or "active").strip().lower()
            if status == "inactive" and inactive_handling == "ignore":
                continue
            if str(comp.get("update") or "none").strip().lower() == "available":
                cur_ver = str(comp.get("version") or "?")
                upd_ver = str(comp.get("update_version") or "newer")
                pending_updates.append(f"{comp_label}: {slug} {cur_ver} -> {upd_ver}")

    if pending_updates:
        upd_summary = (
            f"{len(pending_updates)} pending non-CVE "
            f"{'update' if len(pending_updates) == 1 else 'updates'}"
        )
        yield Result(
            state=pending_updates_state,
            summary=upd_summary,
            details="Pending updates without known CVE:\n" + "\n".join(pending_updates),
        )

    # Report stale or unavailable vulnerability feed
    if site_data.get("feed_stale") or site_data.get("feed_warning"):
        warning_msg = str(
            site_data.get("feed_warning") or "Vulnerability feed is stale"
        ).strip()
        warning_summary = " ".join(warning_msg.splitlines()).strip()
        if len(warning_summary) > 160:
            warning_summary = warning_summary[:157] + "..."
        yield Result(
            state=State.WARN,
            summary=warning_summary,
            details=warning_msg,
        )

    # Report non-fatal inspection errors (e.g. wp-cli command error)
    errors = [str(e).strip() for e in (site_data.get("errors") or []) if str(e).strip()]
    if errors:
        first_line = " ".join(errors[0].splitlines()[0].split())
        if len(first_line) > 120:
            first_line = first_line[:117] + "..."
        err_label = "inspection error" if len(errors) == 1 else "inspection errors"
        yield Result(
            state=State.WARN,
            summary=f"{len(errors)} {err_label}: {first_line}",
            details="Inspection errors:\n" + "\n".join(errors),
        )

    # Performance metrics
    yield Metric("vulnerabilities_total", total_vulns)
    yield Metric("vulnerabilities_unpatched", unpatched_vulns)
    yield Metric("highest_cvss", highest_cvss, levels=(cvss_warn, cvss_crit))


agent_section_wp_security = AgentSection(
    name="wp_security",
    parse_function=parse_wp_security,
)

check_plugin_wp_security = CheckPlugin(
    name="wp_security",
    service_name="WP Security %s",
    discovery_function=discover_wp_security,
    check_function=check_wp_security,
    check_ruleset_name="wp_security",
    check_default_parameters=DEFAULT_CHECK_PARAMETERS,
)
