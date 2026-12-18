#!/usr/bin/env python3
"""Checkmk GUI rulesets for WordPress Security & Vulnerability Monitoring.

Strictly compatible with Checkmk 2.3.0 and Checkmk 2.5.0 using cmk.rulesets.v1.
"""

from __future__ import annotations

from cmk.rulesets.v1 import Help, Label, Title
from cmk.rulesets.v1.form_specs import (
    BooleanChoice,
    DefaultValue,
    DictElement,
    Dictionary,
    Float,
    List,
    Password,
    SingleChoice,
    SingleChoiceElement,
    String,
    TimeMagnitude,
    TimeSpan,
    validators,
)
from cmk.rulesets.v1.rule_specs import (
    AgentConfig,
    CheckParameters,
    HostAndItemCondition,
    Topic,
)


def _state_choice(title: Title, help_text: Help, default: str) -> SingleChoice:
    return SingleChoice(
        title=title,
        help_text=help_text,
        elements=[
            SingleChoiceElement(name="ok", title=Title("OK")),
            SingleChoiceElement(name="warn", title=Title("WARN")),
            SingleChoiceElement(name="crit", title=Title("CRIT")),
        ],
        prefill=DefaultValue(default),
    )


def _parameter_form_wp_security() -> Dictionary:
    return Dictionary(
        title=Title("WordPress Security & Vulnerability Parameters"),
        help_text=Help(
            "Configure CVSS thresholds, unpatched vulnerability escalation, "
            "inactive component handling, pending update states, and ignore lists."
        ),
        elements={
            "cvss_warn": DictElement(
                parameter_form=Float(
                    title=Title("CVSS score threshold for WARN"),
                    help_text=Help(
                        "Vulnerabilities with a CVSS score greater than or equal to "
                        "this value trigger a WARN state."
                    ),
                    prefill=DefaultValue(4.0),
                    custom_validate=(
                        validators.NumberInRange(min_value=0.0, max_value=10.0),
                    ),
                ),
                required=False,
            ),
            "cvss_crit": DictElement(
                parameter_form=Float(
                    title=Title("CVSS score threshold for CRIT"),
                    help_text=Help(
                        "Vulnerabilities with a CVSS score greater than or equal to "
                        "this value trigger a CRIT state."
                    ),
                    prefill=DefaultValue(7.5),
                    custom_validate=(
                        validators.NumberInRange(min_value=0.0, max_value=10.0),
                    ),
                ),
                required=False,
            ),
            "unpatched_state": DictElement(
                parameter_form=_state_choice(
                    title=Title("State for unpatched vulnerabilities"),
                    help_text=Help(
                        "Minimum monitoring state for vulnerabilities that have no "
                        "official patch available yet (zero-day or abandoned plugins)."
                    ),
                    default="crit",
                ),
                required=False,
            ),
            "inactive_handling": DictElement(
                parameter_form=SingleChoice(
                    title=Title("Handling of inactive plugins and themes"),
                    help_text=Help(
                        "Choose how vulnerabilities in inactive plugins or themes "
                        "are evaluated."
                    ),
                    elements=[
                        SingleChoiceElement(
                            name="ignore",
                            title=Title("Ignore vulnerabilities in inactive components"),
                        ),
                        SingleChoiceElement(
                            name="warn_only",
                            title=Title("Report as WARN at most (cap CRIT to WARN)"),
                        ),
                        SingleChoiceElement(
                            name="treat_as_active",
                            title=Title("Treat the same as active components"),
                        ),
                    ],
                    prefill=DefaultValue("warn_only"),
                ),
                required=False,
            ),
            "pending_updates_state": DictElement(
                parameter_form=_state_choice(
                    title=Title("State when non-CVE updates are pending"),
                    help_text=Help(
                        "Monitoring state when WordPress core, plugin, or theme "
                        "updates are available without a known CVE."
                    ),
                    default="warn",
                ),
                required=False,
            ),
            "ignored_cves": DictElement(
                parameter_form=List(
                    title=Title("Ignored CVE / Advisory IDs"),
                    help_text=Help(
                        "List of CVE or Wordfence advisory IDs (e.g. CVE-2024-12345) "
                        "to exclude from alerting, for example when mitigated by a WAF."
                    ),
                    element_template=String(
                        title=Title("CVE / Advisory ID"),
                        custom_validate=(validators.LengthInRange(min_value=1),),
                    ),
                ),
                required=False,
            ),
            "ignored_slugs": DictElement(
                parameter_form=List(
                    title=Title("Ignored component slugs"),
                    help_text=Help(
                        "List of WordPress plugin or theme slugs (or 'wordpress' for "
                        "core) to exclude from vulnerability and update checks."
                    ),
                    element_template=String(
                        title=Title("Component slug"),
                        custom_validate=(validators.LengthInRange(min_value=1),),
                    ),
                ),
                required=False,
            ),
            "show_all_vulnerabilities": DictElement(
                parameter_form=BooleanChoice(
                    title=Title("Detail output"),
                    label=Label("Show all individual vulnerabilities (CVEs)"),
                    help_text=Help(
                        "By default, multiple vulnerabilities affecting the same "
                        "component are consolidated into one line showing the "
                        "highest CVSS score and the latest required fix version. "
                        "Enable this option to list every individual CVE in the "
                        "service details."
                    ),
                    prefill=DefaultValue(False),
                ),
                required=False,
            ),
        },
    )


rule_spec_wp_security = CheckParameters(
    name="wp_security",
    title=Title("WordPress Security & Vulnerabilities"),
    topic=Topic.APPLICATIONS,
    parameter_form=_parameter_form_wp_security,
    condition=HostAndItemCondition(item_title=Title("WordPress site")),
)


def _parameter_form_wp_security_bakery() -> Dictionary:
    return Dictionary(
        title=Title("WordPress Security & Vulnerability Monitoring (Linux)"),
        help_text=Help(
            "Deploy the wp_security.py Linux agent plugin and generate "
            "/etc/check_mk/wp_security.cfg on monitored hosts."
        ),
        elements={
            "deployment": DictElement(
                parameter_form=SingleChoice(
                    title=Title("Plugin deployment"),
                    help_text=Help(
                        "Select whether to deploy the WordPress security agent plugin."
                    ),
                    elements=[
                        SingleChoiceElement(
                            name="deploy",
                            title=Title("Deploy the wp_security agent plugin"),
                        ),
                        SingleChoiceElement(
                            name="do_not_deploy",
                            title=Title("Do not deploy the wp_security agent plugin"),
                        ),
                    ],
                    prefill=DefaultValue("deploy"),
                ),
                required=True,
            ),
            "search_paths": DictElement(
                parameter_form=List(
                    title=Title("WordPress search paths"),
                    help_text=Help(
                        "Glob patterns used to locate WordPress root directories. "
                        "Defaults to ['/var/www/vhosts/*/httpdocs'] when left empty."
                    ),
                    element_template=String(
                        title=Title("Search path glob"),
                        custom_validate=(validators.LengthInRange(min_value=1),),
                    ),
                ),
                required=False,
            ),
            "cache_interval": DictElement(
                parameter_form=TimeSpan(
                    title=Title("Asynchronous cache interval"),
                    help_text=Help(
                        "Interval for asynchronous execution of the agent plugin "
                        "(default: 3600 seconds / 1 hour)."
                    ),
                    displayed_magnitudes=[
                        TimeMagnitude.HOUR,
                        TimeMagnitude.MINUTE,
                        TimeMagnitude.SECOND,
                    ],
                    prefill=DefaultValue(3600.0),
                    custom_validate=(validators.NumberInRange(min_value=60.0),),
                ),
                required=False,
            ),
            "wp_cli_path": DictElement(
                parameter_form=String(
                    title=Title("Custom wp-cli binary path"),
                    help_text=Help(
                        "Full path to the wp-cli executable on the monitored host."
                    ),
                    prefill=DefaultValue("/usr/local/bin/wp"),
                    custom_validate=(validators.LengthInRange(min_value=1),),
                ),
                required=False,
            ),
            "php_binary": DictElement(
                parameter_form=String(
                    title=Title("Custom PHP binary path"),
                    help_text=Help(
                        "Optional PHP CLI binary with the mysqli extension enabled "
                        "(e.g. /opt/plesk/php/8.3/bin/php). Leave empty for "
                        "automatic detection across Plesk and system PHP versions."
                    ),
                    custom_validate=(validators.LengthInRange(min_value=1),),
                ),
                required=False,
            ),
            "feed_source": DictElement(
                parameter_form=SingleChoice(
                    title=Title("Vulnerability feed source"),
                    help_text=Help(
                        "Select the vulnerability intelligence data source. In Auto "
                        "mode, Wordfence API v3 is used when an API key is configured, "
                        "otherwise the free keyless WPVulnerability API is used."
                    ),
                    elements=[
                        SingleChoiceElement(
                            name="auto",
                            title=Title(
                                "Auto (Wordfence v3 with API key, else WPVulnerability API)"
                            ),
                        ),
                        SingleChoiceElement(
                            name="wordfence",
                            title=Title(
                                "Wordfence Intelligence API v3 (API key required)"
                            ),
                        ),
                        SingleChoiceElement(
                            name="wpvulnerability",
                            title=Title(
                                "WPVulnerability API (free, no API key required)"
                            ),
                        ),
                    ],
                    prefill=DefaultValue("auto"),
                ),
                required=False,
            ),
            "wordfence_api_key": DictElement(
                parameter_form=Password(
                    title=Title("Wordfence Intelligence v3 API key"),
                    help_text=Help(
                        "Optional free Bearer API key generated under Integrations "
                        "in your Wordfence.com account. When omitted in Auto mode, "
                        "the WPVulnerability API is queried automatically."
                    ),
                ),
                required=False,
            ),
            "proxy_url": DictElement(
                parameter_form=String(
                    title=Title("Optional HTTP/HTTPS proxy URL"),
                    help_text=Help(
                        "Proxy URL used when downloading vulnerability feeds "
                        "(e.g. http://proxy.example.com:3128)."
                    ),
                    custom_validate=(validators.LengthInRange(min_value=1),),
                ),
                required=False,
            ),
        },
    )


rule_spec_wp_security_bakery = AgentConfig(
    name="wp_security",
    title=Title("WordPress Security & Vulnerability (Linux)"),
    topic=Topic.APPLICATIONS,
    parameter_form=_parameter_form_wp_security_bakery,
)
