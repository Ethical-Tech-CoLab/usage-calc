import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from usagecalc.build import build, render
from usagecalc.energy import resource_consumption
from usagecalc.personal import build_personal, render_personal
from usagecalc.store import StoreError


def synthetic_store(root):
    path = os.path.join(root, "store.db")
    con = sqlite3.connect(path)
    with con:
        con.execute("CREATE TABLE sessions (id, cwd, repository, branch, "
                    "created_at, updated_at)")
        con.execute("INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?)", (
            "resource-fixture", root, "example/project", "main",
            "2026-07-01T12:00:00Z", "2026-07-01T12:00:04Z"))
        con.execute("CREATE TABLE assistant_usage_events (id, session_id, "
                    "turn_index, model, agent_id, initiator, api_endpoint, "
                    "reasoning_effort, finish_reason, request_multiplier, "
                    "reasoning_tokens, duration_ms, time_to_first_token_ms, "
                    "created_at, token_details_json, total_nano_aiu)")
        details = json.dumps([
            {"tokenType": "input", "tokenCount": 1000,
             "costPerBatch": 1000000, "batchSize": 1000},
            {"tokenType": "output", "tokenCount": 100,
             "costPerBatch": 2000000, "batchSize": 1000},
        ])
        for i, model in enumerate(("gpt-5.3-codex", "claude-opus-4.5",
                                   "gemini-2.5-pro", "unknown")):
            con.execute("INSERT INTO assistant_usage_events VALUES "
                        "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (
                            i, "resource-fixture", i, model, None, "user",
                            "synthetic", "medium", "stop", 1, 0, 100, 10,
                            "2026-07-01T12:00:0%dZ" % i, details, 1200000))
    con.close()
    return path


def project_payload(root, db):
    with mock.patch("usagecalc.build.todo_summary", return_value=None), \
            mock.patch("usagecalc.build.siblings", return_value=None), \
            mock.patch("usagecalc.build.outputs", return_value={
                "commits": [], "commit_count": 0, "insertions": 0,
                "deletions": 0, "tracked_files": 0, "files_by_ext": {".md": 0},
                "bytes": 0, "markdown_words": 0,
            }), \
            mock.patch("usagecalc.build.dates", return_value={}), \
            mock.patch("usagecalc.build.offered_models", return_value={
                "offered": None, "used": [], "source": None,
            }):
        return build(db=db, session="resource-fixture", config={
            "root": root, "title": "Synthetic resource check",
            "contrib_dir": "contrib", "turn_labels": False,
        })


class ResourceTest(unittest.TestCase):
    def test_scales_published_statistics_without_combining_water_scopes(self):
        data = resource_consumption([{"model": "gpt-5.3-codex", "requests": 1000}])
        rows = {r["statistic"]: r for r in data["scenarios"]}
        self.assertEqual(rows["mean"]["electricity_kwh"], 2.9)
        self.assertEqual(rows["mean"]["data_center_water_l"], 0.97)
        self.assertEqual(rows["mean"]["electricity_water_l_us"], 11)
        self.assertEqual(rows["median"]["electricity_kwh"], 0.33)
        self.assertEqual(rows["median"]["data_center_water_l"], 0.002)
        self.assertEqual(rows["median"]["electricity_water_l_us"], 0.91)
        self.assertEqual(rows["p90"]["electricity_kwh"], 2.7)
        self.assertEqual(rows["p90"]["data_center_water_l"], 1)
        self.assertEqual(rows["p90"]["electricity_water_l_us"], 11)
        self.assertGreater(rows["mean"]["electricity_kwh"],
                           rows["p90"]["electricity_kwh"])
        self.assertNotIn("total_water_l", rows["mean"])
        self.assertFalse(data["measured"])

    def test_groups_model_families_using_equal_intensity_proxy(self):
        data = resource_consumption([
            {"model": "claude-opus-4.5", "requests": 100},
            {"model": "claude-sonnet-4.5", "requests": 150},
            {"model": "gpt-5.3-codex", "requests": 200},
            {"model": "o3-mini", "requests": 50},
            {"model": "gemini-2.5-pro", "requests": 250},
            {"model": "unrecognized-model", "requests": 200},
            {"model": None, "requests": 50},
        ])
        self.assertEqual(data["requests"], 1000)
        providers = {p["provider"]: p for p in data["providers"]}
        self.assertEqual(set(providers), {
            "OpenAI", "Anthropic", "Google", "Other / unknown"})
        for row in providers.values():
            self.assertEqual(row["requests"], 250)
            self.assertEqual(row["electricity_kwh"], 0.725)
            self.assertEqual(row["data_center_water_l"], 0.2425)
            self.assertEqual(row["electricity_water_l_us"], 2.75)
            self.assertEqual(row["intensity_multiplier"], 1)
            self.assertFalse(row["measured"])
        self.assertAlmostEqual(sum(p["electricity_kwh"] for p in providers.values()),
                               data["scenarios"][0]["electricity_kwh"])

    def test_empty_usage_is_zero_not_missing(self):
        data = resource_consumption([])
        self.assertEqual(data["requests"], 0)
        self.assertEqual(data["providers"], [])
        self.assertTrue(all(r["electricity_kwh"] == 0 and
                            r["data_center_water_l"] == 0 and
                            r["electricity_water_l_us"] == 0
                            for r in data["scenarios"]))

    def test_small_water_values_are_not_rounded_away(self):
        data = resource_consumption([{"model": "claude-sonnet-4.5", "requests": 1}])
        median = data["scenarios"][1]
        self.assertEqual(median["data_center_water_l"], 0.000002)
        self.assertEqual(median["electricity_kwh"], 0.00033)

    def test_invalid_counts_and_model_names_are_rejected(self):
        for count in (-1, 0.5, True, None, "10"):
            with self.subTest(count=count), self.assertRaises(StoreError):
                resource_consumption([{"model": "gpt-5", "requests": count}])
        with self.assertRaises(StoreError):
            resource_consumption([{"model": 42, "requests": 10}])


class ResourceBuildTest(unittest.TestCase):
    def test_project_uses_primary_session_while_personal_pools_sessions(self):
        with tempfile.TemporaryDirectory() as root:
            db = synthetic_store(root)
            con = sqlite3.connect(db)
            with con:
                con.execute("INSERT INTO sessions SELECT 'other-session', cwd, "
                            "'example/other', branch, created_at, updated_at "
                            "FROM sessions")
                con.execute("INSERT INTO assistant_usage_events SELECT 10, "
                            "'other-session', turn_index, model, agent_id, "
                            "initiator, api_endpoint, reasoning_effort, "
                            "finish_reason, request_multiplier, reasoning_tokens, "
                            "duration_ms, time_to_first_token_ms, created_at, "
                            "token_details_json, total_nano_aiu "
                            "FROM assistant_usage_events WHERE id=0")
            con.close()
            project = project_payload(root, db)
            personal = build_personal(db=db, github=False)
            self.assertEqual(project["resources"]["requests"], 4)
            self.assertEqual(personal["resources"]["requests"], 5)
            self.assertEqual(personal["resources"]["requests"],
                             personal["local"]["totals"]["requests"])
            providers = {p["provider"]: p
                         for p in personal["resources"]["providers"]}
            self.assertEqual(providers["OpenAI"]["requests"], 2)

    def test_both_builders_and_renderers_include_resource_estimates(self):
        with tempfile.TemporaryDirectory() as root:
            db = synthetic_store(root)
            project = project_payload(root, db)
            personal = build_personal(db=db, github=False)
            for name, data, renderer in (
                    ("project", project, render),
                    ("personal", personal, render_personal)):
                with self.subTest(dashboard=name):
                    self.assertEqual(data["resources"]["requests"], 4)
                    self.assertEqual(len(data["resources"]["providers"]), 4)
                    mean = data["resources"]["scenarios"][0]
                    self.assertEqual(mean["electricity_kwh"], 0.0116)
                    self.assertEqual(mean["data_center_water_l"], 0.00388)
                    self.assertEqual(mean["electricity_water_l_us"], 0.044)
                    output = os.path.join(root, name + ".html")
                    renderer(data, output)
                    with open(output, encoding="utf-8") as fh:
                        html = fh.read()
                    embedded = json.loads(html.split("/*USAGE*/")[1])
                    self.assertEqual(embedded["resources"], data["resources"])
                    self.assertIn('id="resourceTable"', html)
                    self.assertIn('id="providerResourceTable"', html)


if __name__ == "__main__":
    unittest.main()
