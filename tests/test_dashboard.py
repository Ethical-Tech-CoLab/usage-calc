import base64
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from test_providers import openai_response
from usagecalc.cli import main
from usagecalc.presentation import branding, read_dashboard_config
from usagecalc.provider_report import render_provider_report
from usagecalc.sample import SAMPLE_PROVIDERS, create_sample, sample_dashboard, sample_report
from usagecalc.store import StoreError


class DashboardTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = temporary.name

    def write_config(self, value):
        path = os.path.join(self.root, "dashboard-config.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(value, fh)
        return path

    def test_samples_reuse_provider_accounting_without_reading_local_usage(self):
        with mock.patch("usagecalc.provider_report.collect",
                        side_effect=AssertionError("must not collect real usage")):
            data = sample_dashboard()
        self.assertEqual(data["provider"]["name"], "copilot")
        self.assertEqual(set(data["sample_reports"]), set(SAMPLE_PROVIDERS))
        for provider, report in data["sample_reports"].items():
            with self.subTest(provider=provider):
                self.assertTrue(report["sample"])
                self.assertEqual(report["totals"]["records"], 12)
                self.assertIn("SYNTHETIC SAMPLE", report["provider"]["limitations"][0])
                if provider in ("chatgpt", "claude"):
                    self.assertIsNone(report["totals"]["metrics"]["total_tokens"]["value"])
                if provider in ("codex", "chatgpt", "claude"):
                    self.assertIsNone(report["resources"])
                else:
                    self.assertEqual(report["resources"]["requests"], 12)
                if provider.endswith("-api"):
                    cost = report["totals"]["metrics"]["cost_usd"]
                    self.assertIsNone(cost["value"])
                    self.assertEqual(cost["known_records"], 8)

    def test_scaffold_generates_copyable_preview_and_safe_configuration(self):
        target = os.path.join(self.root, "starter")
        config, page = create_sample(target, preset="earth-titans", provider="codex")
        self.assertTrue(os.path.isfile(page))
        cfg = read_dashboard_config(config)
        self.assertTrue(cfg["sample"])
        self.assertEqual(cfg["provider"], "codex")
        self.assertEqual(cfg["branding"]["preset"], "earth-titans")
        self.assertIsNone(cfg["source"])
        self.assertEqual(cfg["dashboard"], os.path.join(target, "dashboard.html"))
        with self.assertRaisesRegex(StoreError, "already exist"):
            create_sample(target)
        with open(page, encoding="utf-8") as fh:
            embedded = json.loads(fh.read().split("/*USAGE*/")[1])
        self.assertTrue(embedded["sample"])
        self.assertEqual(embedded["branding"]["preset"], "earth-titans")

    def test_copied_setup_builds_offline_until_explicitly_changed_to_live(self):
        original = os.path.join(self.root, "original")
        create_sample(original)
        copied = os.path.join(self.root, "copy")
        shutil.copytree(original, copied)
        config = os.path.join(copied, "dashboard-config.json")
        with mock.patch("usagecalc.provider_report.collect",
                        side_effect=AssertionError("must not collect real usage")), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["collect", "--config", config]), 0)
        with open(os.path.join(copied, "dashboard-data.json"), encoding="utf-8") as fh:
            self.assertTrue(json.load(fh)["sample"])

    def test_config_selects_live_provider_and_resolves_paths_from_config_location(self):
        path = self.write_config({
            "provider": "openai-api", "source": "responses.json", "sample": False,
            "out": "out\\receipt.json", "dashboard": "out\\receipt.html",
            "branding": {
                "preset": "silencing-the-span", "organization": "Example Lab",
                "project": "Example project", "title": "Our receipt",
                "accent_light": "#123456", "accent_dark": "#abcdef",
            },
        })
        with open(os.path.join(self.root, "responses.json"), "w", encoding="utf-8") as fh:
            json.dump(openai_response(), fh)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["collect", "--config", path]), 0)
        output = os.path.join(self.root, "out", "receipt.html")
        with open(output, encoding="utf-8") as fh:
            data = json.loads(fh.read().split("/*USAGE*/")[1])
        self.assertFalse(data.get("sample", False))
        self.assertNotIn("sample_reports", data)
        self.assertEqual(data["provider"]["name"], "openai-api")
        self.assertEqual(data["branding"]["organization"], "Example Lab")
        self.assertEqual(data["branding"]["accent_light"], "#123456")

    def test_cli_provider_override_wins_over_saved_sample_provider(self):
        config = self.write_config({
            "provider": "copilot", "sample": True,
            "out": "data.json", "dashboard": "receipt.html",
        })
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main([
                "collect", "--config", config, "--provider", "chatgpt"]), 0)
        with open(os.path.join(self.root, "data.json"), encoding="utf-8") as fh:
            report = json.load(fh)
        self.assertEqual(report["provider"]["name"], "chatgpt")
        self.assertIsNone(report["resources"])

    def test_invalid_settings_are_explicit_errors(self):
        for config in (
                {"sample": "false"},
                {"provider": 10},
                {"out": ""},
                {"typo": "value"},
                {"branding": {"unknown": "value"}},
                {"branding": {"preset": "unknown"}},
                {"branding": {"theme": "unknown"}},
                {"branding": {"accent_light": "red;display:none"}},
                {"branding": {"home_url": "javascript:alert(1)"}},
                {"branding": {"home_url": "http://["}},
                {"branding": {"organization": ""}},
                {"sample": True, "source": "private.json"}):
            with self.subTest(config=config), contextlib.redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(main(["collect", "--config", self.write_config(config)]), 1)
                self.assertIn("usage-calc:", stderr.getvalue())

    def test_local_logo_is_embedded_so_the_page_remains_self_contained(self):
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
            "/x8AAwMCAO+aGNwAAAAASUVORK5CYII=")
        with open(os.path.join(self.root, "logo.png"), "wb") as fh:
            fh.write(png)
        config = self.write_config({"branding": {"logo": "logo.png"}})
        brand = read_dashboard_config(config)["branding"]
        self.assertTrue(brand["logo_data"].startswith("data:image/png;base64,"))
        output = os.path.join(self.root, "logo-report.html")
        render_provider_report(sample_dashboard(), output, brand=brand)
        with open(output, encoding="utf-8") as fh:
            self.assertIn(brand["logo_data"], fh.read())
        with self.assertRaisesRegex(StoreError, "supports local"):
            branding({"logo": "https://example.org/logo.svg"}, base=self.root)

    def test_brand_text_is_escaped_without_changing_content(self):
        value = "</script><script>doNotExecute()</script>"
        brand = branding({"organization": value})
        output = os.path.join(self.root, "escape.html")
        render_provider_report(sample_report(), output, brand=brand)
        with open(output, encoding="utf-8") as fh:
            html = fh.read()
        self.assertNotIn(value, html)
        self.assertEqual(json.loads(html.split("/*USAGE*/")[1])["branding"]["organization"],
                         value)


if __name__ == "__main__":
    unittest.main()
