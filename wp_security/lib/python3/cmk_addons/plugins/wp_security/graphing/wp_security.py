#!/usr/bin/env python3
"""Graphing definitions (metrics, graphs, Perf-O-Meter) for wp_security.

Strictly compatible with Checkmk 2.3.0 and Checkmk 2.5.0 using cmk.graphing.v1.
"""

from __future__ import annotations

from cmk.graphing.v1 import Title, graphs, metrics, perfometers

UNIT_COUNT = metrics.Unit(metrics.DecimalNotation(""), metrics.StrictPrecision(0))
UNIT_CVSS = metrics.Unit(metrics.DecimalNotation(""), metrics.StrictPrecision(1))

metric_vulnerabilities_total = metrics.Metric(
    name="vulnerabilities_total",
    title=Title("Total vulnerabilities"),
    unit=UNIT_COUNT,
    color=metrics.Color.ORANGE,
)

metric_vulnerabilities_unpatched = metrics.Metric(
    name="vulnerabilities_unpatched",
    title=Title("Unpatched vulnerabilities"),
    unit=UNIT_COUNT,
    color=metrics.Color.RED,
)

metric_highest_cvss = metrics.Metric(
    name="highest_cvss",
    title=Title("Highest CVSS score"),
    unit=UNIT_CVSS,
    color=metrics.Color.PURPLE,
)

graph_wp_security_vulnerabilities = graphs.Graph(
    name="wp_security_vulnerabilities",
    title=Title("WordPress vulnerabilities"),
    minimal_range=graphs.MinimalRange(0, 5),
    simple_lines=[
        "vulnerabilities_total",
        "vulnerabilities_unpatched",
    ],
)

graph_wp_security_cvss = graphs.Graph(
    name="wp_security_cvss",
    title=Title("WordPress highest CVSS score"),
    minimal_range=graphs.MinimalRange(0, 10),
    simple_lines=[
        "highest_cvss",
        metrics.WarningOf("highest_cvss"),
        metrics.CriticalOf("highest_cvss"),
    ],
)

perfometer_wp_security_highest_cvss = perfometers.Perfometer(
    name="wp_security_highest_cvss",
    focus_range=perfometers.FocusRange(
        perfometers.Closed(0),
        perfometers.Closed(10),
    ),
    segments=["highest_cvss"],
)
