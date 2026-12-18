# WordPress Security & Vulnerability

## Download

Current version: **[WordPress Security 0.1.3](wp_security-0.1.3.mkp)**.

SHA-256: `0edd17fb9751dc2067a2a5bf026e8a6ee0aa56b148d8a47a92cf7aea1e2bb8e4`

## Function

The Linux agent plugin uses WP-CLI to inventory WordPress core, plugins and themes. Checkmk discovers a **WP Security** service per installation. The service reports known vulnerabilities, available fixes and pending updates. By default, it groups findings by component. You can enable individual advisory details in the check rule.

## Installation

The package targets Checkmk 2.3 and 2.5. The monitored host needs Python 3.9 or later, WP-CLI, PHP with mysqli and outbound HTTPS access to the selected vulnerability feed. The plugin can detect Plesk PHP installations.

> **Execution privileges**  
> **Replace version 0.1.2 on monitored hosts immediately.** It can execute site-controlled PHP as root. After upgrading the MKP, rebuild and deploy the agent or replace the manual plugin. Disable the old plugin until deployment is complete.
>
> Version 0.1.3 runs WP-CLI as the WordPress directory owner. When started as root, the agent switches to the owner's UID and primary GID and clears supplementary groups before executing WP-CLI. Keep the configured PHP and WP-CLI binaries and the agent configuration under administrator control.
>
> Use absolute paths without symlinks. Root-owned parent directories must have no group or world write access. From the first non-root directory down to the WordPress directory, ownership must be consistent. The agent skips root-owned sites, accounts with primary group 0 and ambiguous paths. It reports inspection errors under the directory path if the site URL is unavailable. Run service discovery again to see these entries.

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

Run the plugin on the monitored host to see PHP and WP-CLI paths, the selected WP-CLI username, UID and GID per installation, and feed diagnostics on standard error.

```sh
python3 /usr/lib/check_mk_agent/plugins/wp_security.py --debug
```

If installations share the same hostname and URL path, each service name includes the installation directory. Repeat service discovery after upgrading if you have duplicate site identifiers.

## Version history

* **0.1.3** – Run WP-CLI as the site owner, skip unsafe paths and remove direct PHP file reads from the agent. Show the selected account in debug mode, warn on invalid WP-CLI output, distinguish duplicate site identifiers and select the highest available core update.
* **0.1.2** – Consolidated fix information per component, optional full CVE details, Plesk PHP priority and improved multiline error handling.
* **0.1.1** – Wordfence API v3, WPVulnerability fallback, Plesk PHP detection, CLI options, drop-in filtering, graphs and perfometer.
* **0.1.0** – Initial release.
