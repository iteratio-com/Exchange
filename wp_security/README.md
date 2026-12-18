# WordPress Security & Vulnerability

## Download

Current version: **[WordPress Security 0.1.2](wp_security-0.1.2.mkp)**.

SHA-256: `0e481805213547e2d7f9538f8edc1cdaae535c8396e0a0f276f067997d432aa3`

## Function

The Linux agent plugin uses WP-CLI to inventory WordPress core, plugins and themes. Checkmk discovers a **WP Security** service for each distinct site identifier (hostname and optional path). The service reports known vulnerabilities, available fixes and pending updates. By default, it groups findings by component. You can enable individual advisory details in the check rule.

## Installation

The package targets Checkmk 2.3 and 2.5. The monitored host needs Python 3, WP-CLI, PHP with mysqli and outbound HTTPS access to the selected vulnerability feed. The plugin can detect Plesk PHP installations.

> **Execution privileges**  
> The plugin passes `--allow-root` to WP-CLI. If the agent runs as root, WordPress configuration and must-use plugins can run with root privileges even with `--skip-plugins` and `--skip-themes`. Only include installations whose code you trust at that privilege level.

1. Install and enable the MKP on the Checkmk site.
2. In the Agent Bakery, configure **WordPress Security & Vulnerability Monitoring (Linux)**, bake the agent and deploy it to the WordPress host. For manual deployment, copy [wp_security.py](share/check_mk/agents/plugins/wp_security.py) to `/usr/lib/check_mk_agent/plugins/` and make it executable.
3. Run service discovery on the host, accept the discovered services and activate changes.

## Configuration

For manual deployment, the optional file `/etc/check_mk/wp_security.cfg` uses JSON. The following example shows the default search paths and feed settings.

```json
{
  "search_paths": ["/var/www/vhosts/*/httpdocs", "/var/www/html"],
  "wp_cli_path": "/usr/local/bin/wp",
  "feed_source": "auto",
  "feed_cache_ttl": 21600
}
```

In automatic mode the agent prefers the Wordfence Intelligence v3 production feed when a `wordfence_api_key` or fresh Wordfence cache is available. Otherwise it queries WPVulnerability by component. The default feed cache lifetime is six hours. Restrict access to configuration files containing credentials.

Use **WordPress Security & Vulnerabilities** to adjust the CVSS thresholds (WARN at 4.0, CRIT at 7.5), handling of inactive components, unpatched findings and pending updates. You can also exclude advisory IDs and component slugs.

## Troubleshooting

Run the plugin on the monitored host to see PHP and WP-CLI paths and feed diagnostics on standard error.

```sh
python3 /usr/lib/check_mk_agent/plugins/wp_security.py --debug
```

If installations share the same hostname and URL path, they map to the same service. Compare the agent output with the expected sites before relying on discovery.

## Version history

* **0.1.2** – Consolidated fix information per component, optional full CVE details, Plesk PHP priority and improved multiline error handling.
* **0.1.1** – Wordfence API v3, WPVulnerability fallback, Plesk PHP detection, CLI options, drop-in filtering, graphs and perfometer.
* **0.1.0** – Initial release.
