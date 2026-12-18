import os
import pwd
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "share/check_mk/agents/plugins"))
import wp_security as agent


class PrivilegeTests(unittest.TestCase):
    @patch("wp_security.subprocess.run")
    @patch("wp_security.os.geteuid", return_value=0)
    @patch("wp_security.pwd.getpwuid")
    def test_root_agent(self, lookup, euid, run):
        lookup.return_value = SimpleNamespace(pw_uid=1234, pw_gid=1235,
                                              pw_dir="/home/site", pw_name="site")
        run.return_value = SimpleNamespace(returncode=0, stdout="[]", stderr="")
        site = Path("/vhosts/site/httpdocs")

        def inspect(owners):
            entries = [SimpleNamespace(st_mode=0o40755, st_uid=u) for u in owners]
            with patch.object(Path, "lstat", side_effect=entries):
                return agent.inspect_wp_site(site, "/usr/bin/wp")

        for owners in ([0, 0, 0, 0], [0, 0, 1234, 1236]):
            self.assertTrue(inspect(owners)["errors"])
            run.assert_not_called()
        inspect([0, 0, 1234, 1234])
        self.assertEqual(run.call_count, 5)
        for call in run.call_args_list:
            self.assertNotIn("--allow-root", call.args[0])
            self.assertEqual(call.kwargs["user"], 1234)
            self.assertEqual(call.kwargs["group"], 1235)
            self.assertEqual(call.kwargs["extra_groups"], [])
            self.assertEqual(call.kwargs["env"]["HOME"], "/home/site")
        run.reset_mock()
        run.side_effect = PermissionError("cannot switch user")
        self.assertTrue(inspect([0, 0, 1234, 1234])["errors"])
        self.assertTrue(all(c.kwargs["user"] == 1234 for c in run.call_args_list))

    def test_child_identity(self):
        owner = pwd.getpwnam("nobody") if os.geteuid() == 0 else pwd.getpwuid(os.getuid())
        with tempfile.TemporaryDirectory() as folder:
            wp = Path(folder) / "wp"
            wp.write_text('#!/bin/sh\nid -u; id -g; id -G\n')
            wp.chmod(0o755)
            Path(folder).chmod(0o755)
            rc, out, err = agent._run_wp_cli(str(wp), Path(folder), owner, ["core", "version"])
            self.assertEqual(rc, 0, err)
            uid, gid, groups = out.splitlines()
            self.assertEqual(int(uid), owner.pw_uid)
            self.assertEqual(int(gid), owner.pw_gid)
            if os.geteuid() == 0:
                self.assertEqual(groups, gid)


class InspectionTests(unittest.TestCase):
    def test_inventory_and_debug(self):
        import io

        owner = SimpleNamespace(pw_name="site", pw_uid=1234, pw_gid=1235)
        outputs = ["https://example.org", "6.8", '[{"version":"6.9"},{"version":"6.10"}]',
                   "invalid", '[null, {"name":"demo","version":"1"}]']
        with patch.object(agent, "_site_owner", return_value=owner), \
             patch.object(agent, "_run_wp_cli", side_effect=[(0, v, "") for v in outputs]), \
             patch("sys.stderr", new_callable=io.StringIO) as debug:
            result = agent.inspect_wp_site(Path("/site"), "wp", debug=True)
        self.assertIn("user=site uid=1234 gid=1235", debug.getvalue())
        self.assertEqual(result["core"]["update_version"], "6.10")
        self.assertEqual(result["themes"][0]["name"], "demo")
        self.assertEqual(len(result["errors"]), 2)

    def test_json(self):
        for raw in ("", "{}", "null", "[1]", "[]"):
            errors = []
            self.assertEqual(agent._parse_json_list(raw, "plugin list", errors), [])
            self.assertEqual(bool(errors), raw != "[]")

    def test_duplicate_sites(self):
        import json
        import runpy
        from unittest.mock import MagicMock

        check = Path(__file__).resolve().parents[1] / "lib/python3/cmk_addons/plugins/wp_security/agent_based/wp_security.py"
        with patch.dict(sys.modules, {"cmk.agent_based.v2": MagicMock(),
                                     "cmk_addons.plugins.wp_security.lib.version_compare": agent}):
            parse = runpy.run_path(str(check))["parse_wp_security"]
        rows = [{"site": "same", "path": "/a"}, {"site": "same", "path": "/b"}, {"site": "unique"}]
        parsed = parse([[json.dumps(row)] for row in rows])
        self.assertEqual(set(parsed), {"same [/a]", "same [/b]", "unique"})
        self.assertEqual(parsed, parse([[json.dumps(rows[::-1])]]))
