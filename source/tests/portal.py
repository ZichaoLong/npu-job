"""Portal navigation, feed projection and bounded hardware time series."""

import contextlib
import io
import json
import socket
import stat
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import fixture  # noqa: F401
import status_data
import telemetry as t
from web import resources
from web.pages import Fragment, Pages
from web.resources import project


class Navigation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.web = self.root / "web.d"
        self.web.mkdir()
        (self.web / "page.json").write_text(
            json.dumps(dict(path="/more/", directory=tmp.name, title="More", position=3))
        )
        (self.root / "index.html").write_text("<p>Extra</p>")

    def options(self, **config):
        (self.root / "portal.json").write_text(json.dumps(config))
        return Pages(self.web, Path.read_text)

    def test_minimal_portal_and_image_switch(self):
        pages = Pages(self.web, Path.read_text)
        self.assertEqual(list(dict(pages.tabs())), ["/index.html", "/guide.html", "/more/", "/rules.html"])
        self.assertIsNone(pages.metrics)
        self.assertIsNone(pages.display_name_label)
        (self.root / "containers.json").write_text("{}")
        pages = Pages(self.web, Path.read_text)
        self.assertIn("/images.html", dict(pages.tabs()))
        self.assertNotIn("/images.html", dict(self.options(images=False).tabs()))

    def test_configurable_first_panel_and_node_name(self):
        template = (Path(__file__).resolve().parents[1]/"web"/"index.html").read_text()
        for first in (True, False):
            opts = self.options(resources="/run/example.sock", accounts_first=first, show_node=first)
            html = opts.page("/index.html",template)
            self.assertEqual(html.count('href="#accounts"'), 1)
            self.assertEqual(html.index('href="#accounts"') < html.index('href="#jobs-view"'), first)
            self.assertEqual('id="node" hidden' in html, not first)
        self.assertFalse(self.options(accounts_first=True).accounts_first)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(self.options(resources="/run/example.sock", accounts_first=1).metrics)

    def test_optional_volume_detail_is_boolean(self):
        root = dict(name="root", free=1, total=2)
        data = dict(at=50, version=1, accounts=[], volumes=[dict(root, detail=t) for t in (True, 1, None)])
        self.assertEqual(project(data)["volumes"],[dict(root, detail=True),root,root])

    def test_display_names_require_site_opt_in(self):
        opts = dict(resources="/run/example.sock")
        self.assertIsNone(self.options(**opts).display_name_label)
        self.assertIsNone(self.options(display_name_label="Team").display_name_label)
        label = self.options(**opts, display_name_label="  Team  ").display_name_label
        self.assertEqual(label, "Team")
        for invalid in ("", " ", "team\n", "x" * 25, True, 1, []):
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertIsNone(self.options(**opts, display_name_label=invalid).display_name_label)

    def test_escaped_title_and_placement(self):
        p = self.options(images=True, title="A < B", resources="/run/example.sock")
        self.assertEqual(p.metrics, "/run/example.sock")
        self.assertEqual(
            list(dict(p.tabs())), ["/index.html", "/guide.html", "/images.html", "/more/", "/rules.html"]
        )
        html = p.page("/more/")
        self.assertEqual(html.count('aria-current="page"'), 1)
        self.assertIn('href="/more/" aria-current=', html)
        self.assertIn("A &lt; B", html)
        self.assertNotIn("monitor.js", html)
        self.assertNotIn('href="#guide"', html)

    def test_invalid_settings_are_isolated(self):
        for config in [
            dict(resources="../run/a.sock"),
            dict(title=""),
            dict(images=1),
            dict(links=["*.example.org"]),
            dict(extra=1),
        ]:
            with contextlib.redirect_stderr(io.StringIO()):
                p = self.options(**config)
            self.assertIsNone(p.metrics)
            self.assertFalse(p.images)
            self.assertIn("/more/", dict(p.tabs()))

    def test_declared_columns_are_bounded_and_isolated(self):
        base = dict(key="quota", slot="storage", label="Space")
        opts = dict(resources="/run/example.sock")
        self.assertEqual(self.options(**opts,resource_columns=[base]).columns[0]["precision"],0)
        for items in ([base,base], [dict(base,key="../file")], [dict(base,unit="<b>")],
                      [dict(base,precision=5)], [dict(base,source="raw")], [dict(base,warn=True)],
                      [dict(base,scale=-1)], [dict(base,html="bad")], [dict(base,pool=1)],
                      [dict(base,slot="cpu"),dict(base,slot="cpu",key="other")]):
            with contextlib.redirect_stderr(io.StringIO()):
                p = self.options(**opts,resource_columns=items)
            self.assertEqual(p.columns,[])
            self.assertEqual(p.metrics,opts["resources"])

    def test_external_links_are_opt_in(self):
        link = '<a href="https://docs.example.org/download/v1.0">docs</a>'
        (self.root / "index.html").write_text(link)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertNotIn("/more/", self.options().entries)
        p = self.options(links=["docs.example.org"])
        self.assertIn('rel="noreferrer noopener"', p.page("/more/"))
        for url in (
            "http://docs.example.org/",
            "https://docs.example.org.example.com/",
            "https://docs.example.org@elsewhere.org/",
            "https://docs.example.org:9/",
            "//example.org",
        ):
            with self.assertRaises(ValueError):
                Fragment(p.hosts).render(f'<a href="{url}">no</a>')


class ResourceFeed(unittest.TestCase):
    def test_only_publish_selected_text_and_ignore_invalid_names(self):
        row = dict(name="alice", display_name="  研究组  ", identity="private", uid=1000, cpu=2)
        data = dict(at=50, version=1, accounts=[row], display_name_label="untrusted")
        private = project(data)
        self.assertNotIn("display_name_label", private)
        self.assertNotIn("display_name", private["accounts"][0])
        visible = project(data, "团队")
        self.assertEqual(visible["display_name_label"], "团队")
        self.assertEqual(visible["accounts"][0]["display_name"], "研究组")
        self.assertNotIn("identity", visible["accounts"][0])
        self.assertNotIn("uid", visible["accounts"][0])
        missing = project(dict(data, accounts=[{"name": "alice"}]), "Team")
        self.assertNotIn("display_name", missing["accounts"][0])
        for bad in (None, False, 8, [], {}, "  ", "x" * 65, "a\tb", "a\u202eb"):
            result = project(dict(data, accounts=[dict(row, display_name=bad)]), "Team")
            self.assertEqual(result["accounts"], private["accounts"])

    def test_metrics_and_source_loss_are_independent(self):
        from web.pages import resource_columns
        cols = resource_columns([dict(key="jobs",slot="cpu",label="Work",source="threads",pool=True),
                                 dict(key="disk",slot="storage",label="Disk",warn=.8,scale=1024)])
        entry = dict(name="user",uid=1000,protected_gib=8,extras=dict(jobs=[0,5],disk=[.5,2],raw=[1,2]))
        pool = dict(mode="enforce",pressure="normal",used=20,hard=200,extras=dict(jobs=[1,50],disk=[8,90]))
        sources = dict(guard=None,threads=dict(at=91,partial=True,identity="private"),diagnostics="private")
        data = dict(at=100,version=1,accounts=[entry],extra_sources=sources,pool=pool)
        self.assertNotIn("extras",project(data)["accounts"][0])
        visible = project(data,columns=cols)
        self.assertEqual(visible["pool"],dict(extras=dict(jobs=[1,50])))
        self.assertNotIn("protected_gib",visible["accounts"][0])
        self.assertEqual(visible["accounts"][0]["extras"],dict(jobs=[0,5],disk=[.5,2]))
        self.assertNotIn("private",json.dumps(visible))
        sources.update(guard=dict(at=99),threads=dict(at=89))
        visible = project(data,columns=cols)
        self.assertEqual(visible["pool"]["hard"],200)
        self.assertEqual(visible["accounts"][0]["protected_gib"],8)
        self.assertEqual(visible["accounts"][0]["extras"],dict(disk=[.5,2]))
        for bad in ([True,2],[None,3],[-1,80],[2,0],[1],["id",30],[float("inf"),5],{},None):
            entry["extras"]["disk"] = bad
            self.assertFalse(project(data,columns=cols)["accounts"][0]["extras"])

    def test_snapshot_cache_separates_display_name_settings(self):
        sock = MagicMock()
        sock.getsockopt.return_value = struct.pack("3i", 1, 0, 0)
        stream = sock.makefile.return_value.__enter__.return_value
        stream.readline.return_value = b'{"version":1,"at":50,"accounts":[{"name":"a","display_name":"A"}]}\n'
        with (
            patch.object(resources, "_cached", {}),
            patch.object(Path, "lstat", return_value=Mock(st_uid=0, st_mode=stat.S_IFSOCK)),
            patch.object(socket, "socket") as connect,
        ):
            connect.return_value.__enter__.return_value = sock
            path = "/run/example.sock"
            self.assertIn("display_name", resources.resource_snapshot(path, "Name")["accounts"][0])
            self.assertNotIn("display_name", resources.resource_snapshot(path)["accounts"][0])
            self.assertEqual(resources.resource_snapshot(path, "Name")["display_name_label"], "Name")
            self.assertEqual(connect.call_count, 2)

    def test_pending_does_not_mask_first_snapshot(self):
        sock = MagicMock()
        sock.getsockopt.return_value = struct.pack("3i", 1, 0, 0)
        stream = sock.makefile.return_value.__enter__.return_value
        stream.readline.side_effect = [
            b'{"version":1,"pending":true}\n',
            b'{"version":1,"at":50,"accounts":[]}\n',
        ]
        with (
            patch.object(resources, "_cached", {}),
            patch.object(Path, "lstat", return_value=Mock(st_uid=0, st_mode=stat.S_IFSOCK)),
            patch.object(socket, "socket") as connect,
            patch("time.monotonic", return_value=10) as clock,
        ):
            connect.return_value.__enter__.return_value = sock
            read = lambda: resources.resource_snapshot("/run/example.sock")
            self.assertTrue(read()["pending"])
            clock.return_value = 10.1
            self.assertTrue(read()["pending"])
            clock.return_value = 10.2
            self.assertEqual(read()["at"], 50)
            clock.return_value = 11
            self.assertEqual(read()["at"], 50)
            self.assertEqual(connect.call_count, 2)

    def test_optional_quality_and_quota_fields_are_restricted(self):
        feed = dict(version=1, at=50, active_window_seconds=10,
                    accounts=[dict(name="alice", quota_state="expired", scratch_warning=True,
                                   partial=["io", "secret"], active=False),
                              dict(name="bob", quota_state="secret", scratch_warning=1, partial="io")],
                    partial=["cpu", "secret"], pending_sources=["net", "secret"],
                    times=dict(devices=5, cpu=50, secret=42))
        out = project(feed)
        self.assertNotIn("secret", json.dumps(out))
        self.assertEqual(out["pending_sources"], ["net"])
        self.assertEqual(out["partial"], ["cpu"])
        self.assertEqual(out["times"]["devices"], 5)
        self.assertEqual(out["active_window_seconds"], 10)
        a, b = out["accounts"]
        self.assertEqual(a["partial"], ["io"])
        self.assertEqual(a["quota_state"], "expired")
        self.assertTrue(a["scratch_warning"])
        self.assertFalse(a["active"])
        self.assertNotIn("quota_state", b)
        self.assertNotIn("scratch_warning", b)
        self.assertNotIn("active_window_seconds", project(dict(feed, active_window_seconds=True)))

    def test_numeric_public_fields_only(self):
        account = dict(name="alice", active=True, devices=[0], pids=[3472], cpu=0.25, home="/home/alice")
        data = dict(
            at=50,
            version=1,
            accounts=[account],
            paths=[],
            times={"io": 11, "raw": 45},
            stale=["nfs", "secret"],
            volumes=[dict(name="Pool", total=10, free=3, raw=1)],
        )
        out = project(data)
        self.assertNotIn("paths", out)
        self.assertEqual(out["stale"], ["nfs"])
        self.assertNotIn("raw", out["times"])
        self.assertNotIn("raw", out["volumes"][0])
        self.assertEqual(out["accounts"][0]["cpu"], 0.25)
        self.assertEqual(out["accounts"][0]["devices"], [0])
        self.assertIsNone(out["accounts"][0]["ext_tx"])
        self.assertNotIn("pids", out["accounts"][0])
        self.assertNotIn("home", out["accounts"][0])
        for bad in (-1, True, float("nan"), float("inf"), "1.0"):
            with self.assertRaises(ValueError):
                project(dict(data, accounts=[dict(account, cpu=bad)]))

    def test_pending_and_empty(self):
        self.assertEqual(project(dict(version=1, pending=True)), {"pending": True})
        with self.assertRaises(ValueError):
            project(dict(version=1, at=None, accounts=[]))


class Metrics(unittest.TestCase):
    def test_hardware_reuse_rechecks_age_and_queue(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(status_data, "RUNTIME", Path(tmp)), \
                patch("time.time", return_value=110) as clock:
            root = Path(tmp)
            hardware = root / "hardware.json"
            queue = root / "queue.json"
            hardware.write_text('{"at":100,"available":true}')
            queue.write_text('{"at":105}')
            a = status_data.read_status(local=True)
            clock.return_value = 166
            queue.write_text('{"at":167}')
            b = status_data.read_status(local=True)
            self.assertIs(a["hardware"], b["hardware"])
            self.assertFalse(a["hardware_stale"] or a["queue_stale"])
            self.assertTrue(b["hardware_stale"] and b["queue_stale"])
            new = root / "new"
            new.write_text('{"at":160,"available":true}')
            new.replace(hardware)
            self.assertFalse(status_data.read_status(local=True)["hardware_stale"])
            hardware.write_text("{")
            self.assertIsNone(status_data.read_status(local=True)["hardware"])
            hardware.unlink()
            self.assertTrue(status_data.read_status(local=True)["hardware_stale"])

    def test_time_windows_are_open_on_left_and_expire(self):
        rows = []
        for i in range(121):
            rows = t.append(rows, 30 * i, [i % 7])
        self.assertEqual(len(rows), 120)
        windows = t.summarize(rows, 0, 0)
        for period in t.PERIODS:
            n = period // 30
            self.assertEqual(windows[str(period)], [sum(i % 7 for i in range(121 - n, 121)) / n, False, n])
        self.assertEqual(t.append(rows, 1, [1]), [[1, [1]]])
        self.assertEqual(t.append(rows, 7200, [1]), [[7200, [1]]])

    def test_missing_is_different_from_zero(self):
        rows = [[30, [100]], [60, [None]], [90, [0]], [120, [20]]]
        self.assertEqual(t.summarize(rows, 0, 0)["120"], [40, True, 3])
        self.assertEqual(t.summarize(rows[:1] + rows[2:], 0, 0)["120"], [40, True, 3])
        self.assertEqual(t.summarize([[30, [None]]], 0, 0)["120"], [None, True, 0])

    def test_recover_one_source_while_the_other_fails(self):
        good = lambda n: [dict(id=0, core=75, hbm_mib=[2, 4], processes=0, users={}, unknown=0)]
        extra = {k: {"0": 25} for k in t.DCMI_RATE_TYPES}
        with patch.object(t, "collect", side_effect=good), patch.object(t, "read_dcmi", return_value=extra):
            old = t.measure({}, 1, 100)
            with patch.object(t, "collect", side_effect=OSError):
                new = t.measure(old, 1, 130)
            self.assertEqual(new["errors"], ["smi"])
            self.assertEqual(new["last"], dict(smi=100, dcmi=130))
            self.assertEqual(new["history"]["core"], [[100, [75]]])
            self.assertFalse(new["available"])
            with patch.object(t, "read_dcmi", return_value={}):
                new = t.measure(new, 1, 160)
            self.assertTrue(new["available"])
            self.assertEqual(new["last"], dict(smi=160, dcmi=130))
            self.assertEqual(new["devices"][0]["rates"]["vector"], 25)
            self.assertEqual(new["errors"], ["dcmi"])
            self.assertEqual(set(new["history"]), set(t.KEYS))
            self.assertNotIn("hbm_mib", new["history"])
            fresh = t.measure(new, 1, 10)
            self.assertEqual(fresh["history"]["core"], [[10, [75]]])
            self.assertFalse(fresh["errors"])

    def test_per_device_dedup_and_ambiguous_pid(self):
        def proc(pid):
            if pid == 4:
                raise ProcessLookupError()
            return (100, 1001) if pid == 1 else (200, 300100)

        with (
            patch.object(t, "process_identity", side_effect=proc),
            patch.object(t.os, "sysconf", return_value=100),
            patch.object(t, "user_ranges", return_value=[(300000, 310000, 1001)]),
            patch.object(t.pwd, "getpwuid", return_value=Mock(pw_name="alice")) as lookup,
        ):
            users, unknown = t.ownership([(1, 0), (1, 0), (1, 1), (2, 0), (4, 1)], 20)
        self.assertEqual(users, {0: {"alice": [2, 19]}, 1: {"alice": [1, 19]}})
        self.assertEqual(unknown, {1: 1})
        self.assertTrue(all(call[0] == (1001,) for call in lookup.call_args_list))

    def test_overlapping_subordinates_are_ignored(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(
                t.pwd,
                "getpwall",
                return_value=[Mock(pw_name="alice", pw_uid=2001), Mock(pw_name="bob", pw_uid=2002)],
            ),
        ):
            p = Path(tmp) / "subuid"
            p.write_text("alice:50000:100\nbob:50100:100\n")
            self.assertEqual(t.user_ranges(p)[0], (50000, 50100, 2001))
            p.write_text("alice:50000:100\nbob:50050:100\n")
            self.assertFalse(t.user_ranges(p))
            p.write_text("alice:2002:1\n")
            self.assertFalse(t.user_ranges(p))
