import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import contribution_terrain as terrain


class ContributionTerrainTests(unittest.TestCase):
    def setUp(self):
        self.source = {
            "owner_matches": True,
            "read_user_scope": True,
            "repo_scope": False,
            "started_at": "2025-12-07T00:00:00Z",
            "ended_at": "2026-12-07T00:00:00Z",
            "total": 14,
            "restricted": 0,
            "active_days": 3,
            "days": [
                {"date": "2026-12-04", "x": 0, "y": 4, "count": 8, "level": 4},
                {"date": "2026-12-05", "x": 0, "y": 5, "count": 0, "level": 0},
                {"date": "2026-12-06", "x": 0, "y": 6, "count": 2, "level": 1},
                {"date": "2026-12-07", "x": 1, "y": 0, "count": 4, "level": 2},
            ],
        }
        self.baseline = copy.deepcopy(self.source)
        self.baseline["total"] = 4
        self.baseline["days"][0]["count"] = 0
        self.baseline["days"][0]["level"] = 0
        self.baseline["days"][2]["count"] = 0
        self.baseline["days"][2]["level"] = 0

    def test_private_coverage_does_not_require_restricted_count(self):
        self.assertEqual(terrain.check_visibility(self.source, self.baseline), 10)

    def test_shared_private_counts_can_match_workflow_total(self):
        baseline = copy.deepcopy(self.source)
        baseline["owner_matches"] = False
        baseline["read_user_scope"] = False
        baseline["restricted"] = 10
        self.assertEqual(terrain.check_visibility(self.source, baseline), 0)

    def test_fetch_calendar_sends_explicit_shared_interval(self):
        start, end = "2025-12-07T16:00:00Z", "2026-12-07T15:59:59Z"
        payload = {
            "data": {
                "viewer": {"login": "example"},
                "user": {
                    "contributionsCollection": {
                        "startedAt": start,
                        "endedAt": end,
                        "restrictedContributionsCount": 6,
                        "contributionCalendar": {
                            "totalContributions": 8,
                            "weeks": [
                                {
                                    "contributionDays": [
                                        {
                                            "date": "2026-12-07",
                                            "weekday": 1,
                                            "contributionCount": 8,
                                            "contributionLevel": "FOURTH_QUARTILE",
                                        }
                                    ]
                                }
                            ],
                        },
                    }
                },
            }
        }
        with patch.object(terrain.urllib.request, "urlopen") as request:
            response = request.return_value.__enter__.return_value
            response.headers.get.return_value = "read:user"
            response.read.return_value = json.dumps(payload).encode("utf-8")
            data = terrain.fetch_calendar("FAKE_TOKEN", "example", start, end)
            variables = json.loads(request.call_args.args[0].data)["variables"]
        self.assertEqual(variables["from"], start)
        self.assertEqual(variables["to"], end)
        self.assertEqual(data["started_at"], start)
        self.assertEqual(data["ended_at"], end)

    def test_reject_wrong_owner_missing_scope_or_public_only(self):
        for field in ("owner_matches", "read_user_scope"):
            source = dict(self.source, **{field: False})
            with self.subTest(field=field), self.assertRaises(RuntimeError):
                terrain.check_visibility(source, self.baseline)
        with self.assertRaisesRegex(RuntimeError, "No private-contribution"):
            terrain.check_visibility(self.source, self.source)

    def test_reject_window_change_or_total_regression(self):
        baseline = copy.deepcopy(self.baseline)
        baseline["days"][0]["date"] = "2026-12-03"
        with self.assertRaisesRegex(RuntimeError, "date ranges"):
            terrain.check_visibility(self.source, baseline)
        baseline["days"][0]["date"] = "2026-12-04"
        baseline["total"] = 15
        with self.assertRaisesRegex(RuntimeError, "total is below"):
            terrain.check_visibility(self.source, baseline)

    def test_elevation_height_monotonicity(self):
        h0 = terrain.elevation_height(0, 40)
        h1 = terrain.elevation_height(1, 40)
        h10 = terrain.elevation_height(10, 40)
        h40 = terrain.elevation_height(40, 40)
        self.assertEqual(h0, terrain.ZERO_H)
        self.assertLess(h0, h1)
        self.assertLess(h1, h10)
        self.assertLess(h10, h40)
        self.assertAlmostEqual(h40, terrain.MAX_ACTIVE_H, places=2)

    def test_generate_and_verify_both_themes_and_reject_tampering(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            terrain.generate_from_source(self.source, folder)
            snapshot = {"source": self.source, "baseline": self.baseline}
            report = terrain.verify_outputs(snapshot, folder)

            self.assertEqual(report["total_contributions"], 14)
            self.assertEqual(report["additional_contributions_with_owner_token"], 10)
            self.assertEqual(report["verified_cells_per_svg"], 4)
            self.assertEqual(len(report["svg_sha256"]), 2)
            self.assertNotIn("days", report)

            light_path = folder / terrain.THEMES["light"]["filename"]
            original = light_path.read_text(encoding="utf-8")

            # Tamper level class
            light_path.write_text(
                original.replace('data-l="4"', 'data-l="1"', 1), encoding="utf-8"
            )
            with self.assertRaises(RuntimeError):
                terrain.verify_outputs(snapshot, folder)

            # Tamper palette color
            light_path.write_text(
                original.replace("#24292F", "#FF0000"), encoding="utf-8"
            )
            with self.assertRaisesRegex(RuntimeError, "palette"):
                terrain.verify_outputs(snapshot, folder)

            # Tamper header metrics text
            light_path.write_text(
                original.replace("14 CONTRIBS", "99 CONTRIBS"), encoding="utf-8"
            )
            with self.assertRaisesRegex(RuntimeError, "metrics header"):
                terrain.verify_outputs(snapshot, folder)

            # Remove animation
            light_path.write_text(
                original.replace("@keyframes cap-scan", "@keyframes removed"),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(RuntimeError, "animation"):
                terrain.verify_outputs(snapshot, folder)

    def test_api_errors_cannot_disclose_response_body(self):
        with patch.object(terrain.urllib.request, "urlopen") as request:
            response = request.return_value.__enter__.return_value
            response.headers.get.return_value = "read:user"
            response.read.return_value = json.dumps(
                {"errors": [{"message": "SENSITIVE_FIXTURE"}]}
            ).encode("utf-8")
            with self.assertRaises(RuntimeError) as error:
                terrain.fetch_calendar("FAKE_TOKEN", "example")
            self.assertNotIn("SENSITIVE_FIXTURE", str(error.exception))
            self.assertNotIn("FAKE_TOKEN", str(error.exception))


if __name__ == "__main__":
    unittest.main()
