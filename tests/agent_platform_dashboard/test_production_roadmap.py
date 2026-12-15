"""A–G evidence is computed, scoped and fails closed."""
import json
import unittest
from unittest.mock import patch

from agent_platform_dashboard import production_roadmap as roadmap
from agent_platform_dashboard.production_web import Application


NOW = 1770000000


def fixture():
    return dict(version=1, observed_at=NOW, main_sha="a" * 40,
                source_url=roadmap.SOURCE_URL, source_sha256="b" * 64,
                checks=[{"id": key, "status": "PASS" if index < 12 else "BLOCKED"}
                        for index, key in enumerate(roadmap.IDS)])


def decode(value, now=NOW):
    return roadmap.decode(json.dumps(value).encode(), now)


class RoadmapTests(unittest.TestCase):
    def test_computes_exact_counts_not_claimed_percentages(self):
        data = decode(fixture())
        self.assertEqual((data["passed"], data["total"]), (12, 35))
        self.assertEqual([s["passed"] for s in data["stages"]], [5, 5, 2, 0, 0, 0, 0])

    def test_invalid_stale_future_duplicate_and_untrusted_inputs(self):
        cases = []
        for field, value in (("observed_at", NOW - roadmap.MAX_AGE - 1),
                             ("observed_at", NOW + 1), ("version", True),
                             ("source_url", "https://example.com"),
                             ("source_sha256", "bad"), ("main_sha", "bad"),
                             ("passed", 35)):
            item = fixture()
            item[field] = value
            cases.append(item)
        for key, value in (("id", "A2"), ("id", "Z1"), ("status", "APPROVED"), ("status", None)):
            item = fixture()
            item["checks"][0][key] = value
            cases.append(item)
        item = fixture()
        item["checks"].pop()
        cases.append(item)
        for item in cases:
            with self.subTest(item=item), self.assertRaises(ValueError):
                decode(item)
        with self.assertRaises(ValueError):
            roadmap.decode(b'{"version":1,"version":1}', NOW)

    def test_source_failures_remain_unknown(self):
        with patch.object(roadmap, "read_protected", side_effect=FileNotFoundError):
            self.assertEqual(roadmap.project(NOW), {"status": "unknown"})
        with patch.object(roadmap, "read_protected", return_value=b"not-json"):
            self.assertEqual(roadmap.project(NOW), {"status": "unknown"})

    def test_opt_in_and_profile_scope(self):
        auth = dict(version=1, username="michal", salt="a"*32, verifier="b"*64,
                    profiles=["majak", "quantlab"])
        self.assertFalse(Application("/snapshot", auth).roadmap_enabled)
        self.assertTrue(Application("/snapshot", auth, roadmap_enabled=True).roadmap_enabled)
        self.assertFalse(Application("/snapshot", dict(auth, profiles=["majak"]),
                                     roadmap_enabled=True).roadmap_enabled)

    def test_api_does_not_read_roadmap_without_authorization(self):
        auth = dict(version=1, username="michal", salt="a"*32, verifier="b"*64,
                    profiles=["majak", "quantlab"])
        app = Application("/snapshot", auth, roadmap_enabled=True, now=lambda: NOW)
        env = dict(HTTP_HOST="127.0.0.1:3010", REQUEST_METHOD="GET",
                   PATH_INFO="/agent-platform/api/v1/overview")
        with patch("agent_platform_dashboard.production_web.authenticate", return_value=False),              patch.object(roadmap, "project") as project:
            self.assertEqual(app.response(env)[0], "401 Unauthorized")
            project.assert_not_called()

    def test_opt_in_projection_and_old_api_compatibility(self):
        auth = dict(version=1, username="michal", salt="a"*32, verifier="b"*64,
                    profiles=["majak", "quantlab"])
        env = dict(HTTP_HOST="127.0.0.1:3010", REQUEST_METHOD="GET",
                   PATH_INFO="/agent-platform/api/v1/overview")
        for enabled in (False, True):
            with patch("agent_platform_dashboard.production_web.authenticate", return_value=True),                  patch("agent_platform_dashboard.production_web.read", return_value=b"{}"),                  patch("agent_platform_dashboard.production_web.c.decode"),                  patch("agent_platform_dashboard.production_web.c.project", return_value={"generated_at": NOW}),                  patch.object(roadmap, "project", return_value={"status": "unknown"}) as project:
                app = Application("/snapshot", auth, roadmap_enabled=enabled, now=lambda: NOW)
                status, _, body = app.response(env)
                self.assertEqual(status, "200 OK")
                self.assertEqual("roadmap" in json.loads(body), enabled)
                self.assertEqual(project.call_count, int(enabled))
