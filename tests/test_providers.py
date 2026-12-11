import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from test_resources import synthetic_store
from usagecalc.cli import main
from usagecalc.provider_report import build_provider_report, render_provider_report
from usagecalc.providers import (UsageProvider, UsageRecord, collect, get_provider,
                                 register_provider)
from usagecalc.store import StoreError


def openai_response(identifier="resp-1", usage=True):
    response = {
        "id": identifier, "object": "response", "model": "gpt-5.3-codex",
        "created_at": 1782907200, "status": "completed",
        "output": [{"content": "PRIVATE-RESPONSE"}],
    }
    if usage:
        response["usage"] = {
            "input_tokens": 100, "output_tokens": 30, "total_tokens": 130,
            "input_tokens_details": {"cached_tokens": 40},
            "output_tokens_details": {"reasoning_tokens": 10},
        }
    return response


def codex_rows(totals, last=None):
    rows = [
        {"type": "session_meta", "payload": {"id": "codex-session", "cwd": "C:\\project"}},
        {"type": "turn_context", "payload": {"model": "gpt-5.3-codex"}},
    ]
    for i, total in enumerate(totals):
        counts = dict(zip(
            ("input_tokens", "cached_input_tokens", "output_tokens",
             "reasoning_output_tokens", "total_tokens"), total))
        rows.append({
            "type": "event_msg", "timestamp": "2026-07-01T12:00:%02dZ" % i,
            "payload": {"type": "token_count", "info": {
                "total_token_usage": counts,
                "last_token_usage": last[i] if last is not None else counts,
            }},
        })
    return rows


class FixtureTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = temporary.name

    def write(self, data, name="source.json"):
        path = Path(self.root) / name
        with open(path, "w", encoding="utf-8") as fh:
            if path.suffix == ".jsonl":
                for row in data:
                    fh.write(json.dumps(row) + "\n")
            else:
                json.dump(data, fh)
        return str(path)


class APIProviderTest(FixtureTest):
    def test_openai_responses_keep_cache_and_reasoning_as_subsets(self):
        path = self.write(openai_response())
        _, records = collect("openai-api", path)
        record = records[0]
        self.assertEqual((record.input_tokens, record.output_tokens, record.total_tokens),
                         (100, 30, 130))
        self.assertEqual((record.cache_read_tokens, record.reasoning_tokens), (40, 10))
        self.assertIsNone(record.cost_usd)
        self.assertIsNone(record.duration_ms)
        self.assertEqual(record.occurred_at, "2026-07-01T12:00:00.000000Z")

    def test_openai_chat_completions_use_native_field_names(self):
        path = self.write({
            "object": "chat.completion", "id": "chat-1", "model": "gpt-5",
            "usage": {"prompt_tokens": 100, "completion_tokens": 25,
                      "total_tokens": 125,
                      "prompt_tokens_details": {"cached_tokens": 50},
                      "completion_tokens_details": {"reasoning_tokens": 5}},
        })
        _, records = collect("openai-api", path)
        self.assertEqual(records[0].total_tokens, 125)
        self.assertEqual(records[0].cache_read_tokens, 50)
        self.assertEqual(records[0].reasoning_tokens, 5)
        self.assertIsNone(records[0].occurred_at)

    def test_anthropic_includes_cache_reads_and_writes_in_input_once(self):
        path = self.write({
            "type": "message", "role": "assistant", "id": "msg-1", "model": "claude-opus-4-6",
            "usage": {"input_tokens": 10, "output_tokens": 20,
                      "cache_read_input_tokens": 80, "cache_creation_input_tokens": 30},
        })
        _, records = collect("anthropic-api", path)
        record = records[0]
        self.assertEqual(record.input_tokens, 120)
        self.assertEqual(record.total_tokens, 140)
        self.assertEqual(record.cache_write_tokens, 30)
        self.assertIsNone(record.reasoning_tokens)

    def test_gemini_adds_thoughts_to_output_but_not_to_cached_input(self):
        path = self.write({
            "responseId": "gemini-1", "modelVersion": "gemini-2.5-pro",
            "usageMetadata": {"promptTokenCount": 100, "cachedContentTokenCount": 40,
                              "candidatesTokenCount": 20, "thoughtsTokenCount": 30,
                              "totalTokenCount": 150},
        })
        _, records = collect("gemini-api", path)
        self.assertEqual(records[0].input_tokens, 100)
        self.assertEqual(records[0].output_tokens, 50)
        self.assertEqual(records[0].reasoning_tokens, 30)
        self.assertEqual(records[0].total_tokens, 150)

    def test_envelope_adds_caller_metrics_without_retaining_sensitive_fields(self):
        path = self.write({
            "response": openai_response(), "duration_ms": 150.5, "cost_usd": 0.02,
            "session_id": "work-1", "workspace": "C:\\project",
            "timestamp": "2026-07-01T10:00:00-04:00",
            "prompt": "PRIVATE-PROMPT", "headers": {"authorization": "PRIVATE-KEY"},
        })
        data = build_provider_report("openai-api", path)
        record = data["records"][0]
        self.assertEqual(record["duration_ms"], 150.5)
        self.assertEqual(record["cost_usd"], 0.02)
        self.assertEqual(record["cost_kind"], "caller_recorded")
        self.assertEqual(record["occurred_at"], "2026-07-01T14:00:00.000000Z")
        self.assertNotIn("PRIVATE-", json.dumps(data))

    def test_unknown_metrics_are_null_with_explicit_partial_coverage(self):
        path = self.write([openai_response(), openai_response("resp-2", usage=False)])
        data = build_provider_report("openai-api", path)
        metric = data["totals"]["metrics"]["input_tokens"]
        self.assertIsNone(metric["value"])
        self.assertEqual(metric["known_sum"], 100)
        self.assertEqual(metric["known_records"], 1)
        self.assertEqual(metric["records"], 2)
        self.assertIsNone(data["totals"]["metrics"]["cost_usd"]["known_sum"])
        self.assertEqual(data["resources"]["requests"], 2)

    def test_metadata_filters_do_not_assign_unknown_workspaces(self):
        path = self.write([
            {"response": openai_response(), "workspace": "C:\\project", "session_id": "s1"},
            {"response": openai_response("resp-2"), "session_id": "s2"},
        ])
        by_workspace = build_provider_report("openai-api", path, cwd="C:\\project")
        self.assertEqual(by_workspace["totals"]["records"], 1)
        self.assertEqual(by_workspace["resources"]["requests"], 1)
        self.assertEqual(build_provider_report(
            "openai-api", path, session="s2")["totals"]["records"], 1)
        with self.assertRaisesRegex(StoreError, "no provider records match"):
            build_provider_report("openai-api", path, session="missing")

    def test_duplicate_responses_are_deduplicated_and_conflicts_are_refused(self):
        response = openai_response()
        path = self.write([response, response])
        self.assertEqual(len(collect("openai-api", path)[1]), 1)
        changed = openai_response()
        changed["usage"]["output_tokens"] = 31
        changed["usage"]["total_tokens"] = 131
        path = self.write([response, changed])
        with self.assertRaisesRegex(StoreError, "conflicting duplicate"):
            collect("openai-api", path)

    def test_bad_metrics_and_unaggregated_streams_are_refused(self):
        cases = []
        for value in (-1, True, 0.5, "100"):
            response = openai_response()
            response["usage"]["input_tokens"] = value
            cases.append(response)
        cases.extend([
            {"id": "chunk", "object": "chat.completion.chunk"},
            dict(openai_response(), status="in_progress"),
            dict(openai_response(), usage=[]),
        ])
        for i, response in enumerate(cases):
            with self.subTest(case=i):
                path = self.write(response)
                with self.assertRaises(StoreError):
                    collect("openai-api", path)

    def test_missing_response_identity_requires_explicit_recording_id(self):
        response = {"modelVersion": "gemini-2.5-pro", "usageMetadata": {}}
        path = self.write(response)
        with self.assertRaises(StoreError):
            collect("gemini-api", path)
        path = self.write({"response": response, "request_id": "caller-id"})
        self.assertEqual(collect("gemini-api", path)[1][0].record_id, "caller-id")

    def test_gemini_python_sdk_serialization_is_supported(self):
        path = self.write({
            "response_id": "sdk-1", "model_version": "gemini-2.5-pro",
            "usage_metadata": {"prompt_token_count": 100, "candidates_token_count": 20,
                               "thoughts_token_count": 30, "cached_content_token_count": 40,
                               "total_token_count": 150},
        })
        _, records = collect("gemini-api", path)
        self.assertEqual(records[0].record_id, "sdk-1")
        self.assertEqual(records[0].model, "gemini-2.5-pro")
        self.assertEqual(records[0].output_tokens, 50)

    def test_gemini_tool_use_prompts_are_included_in_normalized_input(self):
        path = self.write({
            "responseId": "tools-1", "modelVersion": "gemini-2.5-pro",
            "usageMetadata": {"promptTokenCount": 100, "toolUsePromptTokenCount": 10,
                              "candidatesTokenCount": 20, "thoughtsTokenCount": 30,
                              "totalTokenCount": 160},
        })
        data = build_provider_report("gemini-api", path)
        self.assertEqual(data["records"][0]["input_tokens"], 110)
        self.assertEqual(data["records"][0]["output_tokens"], 50)
        self.assertEqual(data["metadata_coverage"]["occurred_at"]["known_records"], 0)


class AssistantProviderTest(FixtureTest):
    def test_claude_code_merges_repeated_message_snapshots_not_blocks(self):
        rows = []
        for output in (10, 30, 30):
            rows.append({
                "type": "assistant", "sessionId": "session-1",
                "timestamp": "2026-07-01T12:00:00Z", "cwd": "C:\\project",
                "uuid": "different-block-%d" % len(rows),
                "message": {"id": "msg-1", "model": "claude-opus-4-6",
                            "content": [{"text": "PRIVATE-RESPONSE"}],
                            "usage": {"input_tokens": 10, "output_tokens": output,
                                      "cache_read_input_tokens": 80,
                                      "cache_creation_input_tokens": 30}},
            })
        rows.append({"type": "user", "message": {"content": "PRIVATE-PROMPT"}})
        path = self.write(rows, "transcript.jsonl")
        data = build_provider_report("claude-code", path)
        self.assertEqual(data["totals"]["records"], 1)
        self.assertEqual(data["totals"]["metrics"]["input_tokens"]["value"], 120)
        self.assertEqual(data["totals"]["metrics"]["output_tokens"]["value"], 30)
        self.assertEqual(data["resources"]["requests"], 1)
        self.assertNotIn("PRIVATE-", json.dumps(data))

    def test_codex_differences_cumulative_usage_and_ignores_repeated_snapshots(self):
        totals = [(100, 40, 20, 5, 120), (100, 40, 20, 5, 120), (160, 60, 35, 10, 195)]
        last = [
            {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
            {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
            {"input_tokens": 60, "output_tokens": 15, "total_tokens": 75},
        ]
        rows = codex_rows(totals, last)
        path = self.write(rows, "rollout.jsonl")
        self.write(rows, "copy.jsonl")
        data = build_provider_report("codex", self.root)
        self.assertEqual(data["totals"]["records"], 2)
        self.assertEqual(data["totals"]["units"], {"usage_delta": 2})
        self.assertEqual(data["totals"]["metrics"]["input_tokens"]["value"], 160)
        self.assertEqual(data["totals"]["metrics"]["output_tokens"]["value"], 35)
        self.assertEqual(data["totals"]["metrics"]["total_tokens"]["value"], 195)
        self.assertEqual(data["totals"]["metrics"]["reasoning_tokens"]["value"], 10)
        self.assertEqual(data["records"][1]["input_tokens"], 60)
        self.assertIsNone(data["resources"])
        self.assertEqual(data["resource_coverage"]["excluded_records"], 2)

    def test_claude_code_merges_partial_native_channels_before_inclusive_totals(self):
        rows = [{
            "type": "assistant", "sessionId": "session-1",
            "message": {"id": "message-1", "model": "claude-sonnet-4-6", "usage": usage},
        } for usage in (
            {"input_tokens": 100, "cache_read_input_tokens": 50, "output_tokens": 10},
            {"input_tokens": 0, "cache_creation_input_tokens": 20, "output_tokens": 30},
        )]
        path = self.write(rows, "partial.jsonl")
        _, records = collect("claude-code", path)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].input_tokens, 170)
        self.assertEqual(records[0].output_tokens, 30)
        self.assertEqual(records[0].total_tokens, 200)

    def test_codex_does_not_assign_a_cumulative_prefix_to_the_current_model(self):
        path = self.write(codex_rows(
            [(500, 100, 100, 20, 600)],
            [{"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}]),
            "rollout.jsonl")
        _, records = collect("codex", path)
        self.assertIsNone(records[0].model)
        self.assertEqual(records[0].total_tokens, 600)

    def test_codex_refuses_counter_resets_instead_of_adding_them(self):
        path = self.write(codex_rows(
            [(100, 20, 20, 5, 120), (90, 10, 15, 2, 105)]), "rollout.jsonl")
        with self.assertRaisesRegex(StoreError, "decreased"):
            collect("codex", path)

    def test_codex_sorts_fractional_and_whole_second_timestamps_chronologically(self):
        rows = codex_rows([(100, 20, 20, 5, 120), (150, 30, 30, 6, 180)])
        rows[-1]["timestamp"] = "2026-07-01T12:00:00.001Z"
        path = self.write(rows, "rollout.jsonl")
        data = build_provider_report("codex", path)
        self.assertEqual(data["totals"]["metrics"]["total_tokens"]["value"], 180)
        self.assertEqual(data["records"][1]["total_tokens"], 60)

    def test_chatgpt_export_counts_assistant_messages_without_inventing_tokens(self):
        path = self.write([{
            "id": "conversation-1", "title": "PRIVATE-TITLE",
            "mapping": {
                "root": {"message": None},
                "user": {"message": {"author": {"role": "user"}, "content": "PRIVATE-PROMPT"}},
                "assistant": {"message": {
                    "id": "a-1", "author": {"role": "assistant"}, "create_time": 1782907200,
                    "metadata": {"model_slug": "gpt-5"}, "content": "PRIVATE-RESPONSE"}},
                "tool": {"message": {"author": {"role": "tool"}, "content": "PRIVATE-TOOL"}},
            },
        }])
        data = build_provider_report("chatgpt", path)
        self.assertEqual(data["totals"]["units"], {"assistant_message": 1})
        self.assertEqual(data["records"][0]["model"], "gpt-5")
        self.assertTrue(all(m["value"] is None for m in data["totals"]["metrics"].values()))
        self.assertIsNone(data["resources"])
        self.assertNotIn("PRIVATE-", json.dumps(data))

    def test_claude_web_export_has_message_counts_not_model_usage(self):
        path = self.write([{
            "uuid": "conversation-1", "name": "PRIVATE-TITLE",
            "chat_messages": [
                {"uuid": "u-1", "sender": "human", "text": "PRIVATE-PROMPT"},
                {"uuid": "a-1", "sender": "assistant", "created_at": "2026-07-01T12:00:00Z",
                 "text": "PRIVATE-RESPONSE"},
            ],
        }])
        data = build_provider_report("claude", path)
        self.assertEqual(data["totals"]["records"], 1)
        self.assertIsNone(data["records"][0]["model"])
        self.assertIsNone(data["resources"])
        self.assertNotIn("PRIVATE-", json.dumps(data))

    def test_invalid_json_and_wrong_export_shapes_are_reported(self):
        path = self.write([], "broken.jsonl")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write('{"type":')
        with self.assertRaisesRegex(StoreError, "invalid JSON"):
            collect("claude-code", path)
        path = self.write({"uuid": "conversation", "chat_messages": []})
        with self.assertRaisesRegex(StoreError, "mapping"):
            collect("chatgpt", path)


class IntegrationTest(FixtureTest):
    def test_default_copilot_adapter_uses_existing_strict_ledger(self):
        db = synthetic_store(self.root)
        with mock.patch.dict(os.environ, {"COPILOT_SESSION_STORE": db}):
            data = build_provider_report()
        self.assertEqual(data["provider"]["name"], "copilot")
        self.assertEqual(data["totals"]["records"], 4)
        self.assertEqual(data["totals"]["metrics"]["input_tokens"]["value"], 4000)
        self.assertEqual(data["totals"]["metrics"]["output_tokens"]["value"], 400)
        self.assertEqual(data["totals"]["metrics"]["duration_ms"]["value"], 400)
        self.assertAlmostEqual(data["totals"]["metrics"]["cost_usd"]["value"], 0.000048)
        self.assertEqual(data["totals"]["cost_kinds"], ["list_price_equivalent"])

    def test_copilot_null_duration_is_not_reported_as_measured_zero(self):
        import sqlite3

        db = synthetic_store(self.root)
        con = sqlite3.connect(db)
        with con:
            con.execute("UPDATE assistant_usage_events SET duration_ms=NULL WHERE id=0")
        con.close()
        data = build_provider_report(source=db)
        duration = data["totals"]["metrics"]["duration_ms"]
        self.assertIsNone(duration["value"])
        self.assertEqual(duration["known_sum"], 300)
        self.assertEqual(duration["known_records"], 3)

    def test_collect_cli_defaults_to_copilot(self):
        db = synthetic_store(self.root)
        output = os.path.join(self.root, "default.json")
        with mock.patch.dict(os.environ, {"COPILOT_SESSION_STORE": db}), \
                contextlib.redirect_stdout(io.StringIO()):
            code = main(["collect", "--root", self.root, "--no-html", "--out", output])
        self.assertEqual(code, 0)
        with open(output, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["provider"]["name"], "copilot")

    def test_custom_provider_is_pluggable_without_report_changes(self):
        class ExampleProvider(UsageProvider):
            name = "test-provider"
            label = "Example"

            def read(self, source=None):
                yield UsageRecord(record_id="custom-1", unit="api_response",
                                  model="custom-model", input_tokens=2, output_tokens=3)

        with mock.patch.dict("usagecalc.providers._REGISTERED", {}, clear=True):
            register_provider(ExampleProvider())
            data = build_provider_report("test-provider")
            self.assertEqual(data["totals"]["metrics"]["total_tokens"]["value"], 5)
            self.assertEqual(data["resources"]["requests"], 1)
            with self.assertRaisesRegex(StoreError, "already registered"):
                register_provider(ExampleProvider())
        with self.assertRaises(StoreError):
            get_provider("not-installed")

    def test_installed_entry_point_can_supply_a_provider(self):
        class InstalledProvider(UsageProvider):
            name = "installed"

            def read(self, source=None):
                yield UsageRecord(record_id="one", unit="assistant_message")

        entry = mock.Mock(name="entry")
        entry.name = "installed"
        entry.load.return_value = InstalledProvider
        with mock.patch("usagecalc.providers._plugins", return_value=[entry]):
            data = build_provider_report("installed")
        self.assertEqual(data["totals"]["records"], 1)
        self.assertIsNone(data["resources"])

    def test_cli_build_and_personal_select_provider_without_copilot_database(self):
        path = self.write(openai_response())
        for command in ("build", "personal", "collect"):
            output = os.path.join(self.root, command + ".json")
            html = os.path.join(self.root, command + ".html")
            with self.subTest(command=command), contextlib.redirect_stdout(io.StringIO()):
                code = main([
                    command, "--provider", "openai-api", "--source", path,
                    "--root", self.root, "--out", output, "--dashboard", html])
                self.assertEqual(code, 0)
                with open(output, encoding="utf-8") as fh:
                    self.assertEqual(json.load(fh)["totals"]["records"], 1)
                self.assertTrue(os.path.isfile(html))

    def test_legacy_commands_still_default_to_copilot(self):
        with mock.patch("usagecalc.cli.build_payload", side_effect=StoreError("default-used")) as build:
            with contextlib.redirect_stderr(io.StringIO()):
                code = main(["build", "--no-html"])
        self.assertEqual(code, 1)
        build.assert_called_once()

    def test_incompatible_options_and_invalid_inputs_return_cli_errors(self):
        for args in (
                ["build", "--provider", "chatgpt", "--db", "other.db"],
                ["personal", "--provider", "claude", "--scan-root", self.root],
                ["collect", "--provider", "unknown"],
                ["collect", "--provider", "openai-api"],
                ["collect", "--provider", "openai-api", "--source", "missing.json"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(main(args), 1)
                self.assertIn("usage-calc:", stderr.getvalue())

    def test_renderer_embeds_sanitized_records_and_does_not_allow_script_termination(self):
        response = openai_response()
        response["model"] = "</script><script>bad()</script>"
        path = self.write(response)
        data = build_provider_report("openai-api", path)
        output = os.path.join(self.root, "report.html")
        render_provider_report(data, output)
        with open(output, encoding="utf-8") as fh:
            html = fh.read()
        self.assertNotIn("</script><script>bad()", html)
        embedded = json.loads(html.split("/*USAGE*/")[1])
        self.assertEqual(embedded["records"][0]["model"], response["model"])
        self.assertNotIn("PRIVATE-", html)

    def test_provider_cli_preserves_existing_non_provider_dashboards_without_fresh(self):
        path = self.write(openai_response())
        output = os.path.join(self.root, "output.json")
        dashboard = os.path.join(self.root, "custom.html")
        with open(dashboard, "w", encoding="utf-8") as fh:
            fh.write("<h1>Existing customized Copilot dashboard</h1>")
        arguments = ["collect", "--provider", "openai-api", "--source", path,
                     "--root", self.root, "--out", output, "--dashboard", dashboard]
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(arguments), 1)
        self.assertFalse(os.path.exists(output))
        with open(dashboard, encoding="utf-8") as fh:
            self.assertIn("Existing customized", fh.read())
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(arguments + ["--fresh"]), 0)

    def test_record_validation_rejects_nonfinite_values_and_subset_overcounts(self):
        for values in (
                {"cost_usd": float("nan"), "cost_kind": "caller_recorded"},
                {"duration_ms": float("inf")},
                {"input_tokens": 10, "cache_read_tokens": 11},
                {"input_tokens": 10, "cache_read_tokens": 6, "cache_write_tokens": 5},
                {"output_tokens": 5, "reasoning_tokens": 6},
                {"input_tokens": 10, "output_tokens": 5, "total_tokens": 14},
                {"occurred_at": "2026-07-01T12:00:00"},
                {"cost_usd": 0.1}):
            with self.subTest(values=values), self.assertRaises(StoreError):
                UsageRecord(record_id="one", unit="api_response", **values)


if __name__ == "__main__":
    unittest.main()
