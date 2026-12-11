"""Offline adapters for final, recorded native API response objects."""

from .providers import (UsageProvider, UsageRecord, json_documents, object_value,
                        number, optional_object, source_files)
from .store import StoreError


def _alias(obj, wire, sdk):
    if wire in obj and sdk in obj and obj[wire] != obj[sdk]:
        raise StoreError("conflicting %s and %s fields" % (wire, sdk))
    return obj.get(wire, obj.get(sdk))


class APIProvider(UsageProvider):
    capabilities = ("API response count", "model", "token usage when returned",
                    "request ID", "optional caller-recorded timestamp/duration/cost",
                    "optional caller-supplied workspace/session")
    limitations = (
        "Offline response import, not a live API client or account-wide billing collector.",
        "Use final aggregated responses, not SSE chunks or organization usage summaries.",
        "Prices and durations are unknown unless supplied in the recording envelope.",
        "API keys, prompts, responses, headers, and tool content are never retained.",
    )

    def read(self, source=None):
        for path in source_files(source):
            for doc in json_documents(path):
                doc = object_value(doc, "API recording")
                wrapped = "response" in doc
                response = object_value(doc["response"] if wrapped else doc,
                                        "API response")
                meta = doc if wrapped else {}
                usage = self.tokens(response)
                yield UsageRecord(
                    record_id=response.get("id") or response.get("responseId")
                    or response.get("response_id") or meta.get("request_id"),
                    unit="api_response", session_id=meta.get("session_id"),
                    model=response.get("model") or response.get("modelVersion")
                    or response.get("model_version") or meta.get("model"),
                    occurred_at=meta.get("timestamp", response.get(
                        "created_at", response.get("created", response.get(
                            "createTime", response.get("create_time"))))),
                    workspace=meta.get("workspace"), repository=meta.get("repository"),
                    duration_ms=meta.get("duration_ms"), cost_usd=meta.get("cost_usd"),
                    cost_kind="caller_recorded" if meta.get("cost_usd") is not None else None,
                    **usage
                )

    def tokens(self, response):
        raise NotImplementedError


class OpenAIAPIProvider(APIProvider):
    name = "openai-api"
    label = "OpenAI Responses / Chat Completions recordings"

    def tokens(self, response):
        kind = response.get("object")
        if kind not in ("response", "chat.completion"):
            raise StoreError("OpenAI import requires a final response or chat.completion object")
        if response.get("status") in ("queued", "in_progress"):
            raise StoreError("OpenAI response is not final")
        usage = optional_object(response.get("usage"), "OpenAI usage")
        chat = kind == "chat.completion"
        input_details = optional_object(usage.get(
            "prompt_tokens_details" if chat else "input_tokens_details"),
            "OpenAI input token details")
        output_details = optional_object(usage.get(
            "completion_tokens_details" if chat else "output_tokens_details"),
            "OpenAI output token details")
        return {
            "input_tokens": usage.get("prompt_tokens" if chat else "input_tokens"),
            "output_tokens": usage.get("completion_tokens" if chat else "output_tokens"),
            "cache_read_tokens": input_details.get("cached_tokens"),
            "reasoning_tokens": output_details.get("reasoning_tokens"),
            "total_tokens": usage.get("total_tokens"),
        }


def anthropic_tokens(usage):
    usage = optional_object(usage, "Anthropic usage")
    fresh = number(usage.get("input_tokens"), "input_tokens", integer=True)
    read = number(usage.get("cache_read_input_tokens"), "cache_read_input_tokens", integer=True)
    write = number(usage.get("cache_creation_input_tokens"), "cache_creation_input_tokens", integer=True)
    return {
        "input_tokens": (fresh + (read or 0) + (write or 0)
                         if fresh is not None else None),
        "output_tokens": usage.get("output_tokens"),
        "cache_read_tokens": read,
        "cache_write_tokens": write,
    }


class AnthropicAPIProvider(APIProvider):
    name = "anthropic-api"
    label = "Anthropic Messages API recordings"

    def tokens(self, response):
        if response.get("type") != "message" or response.get("role") != "assistant":
            raise StoreError("Anthropic import requires a final assistant message object")
        if "stop_reason" in response and response["stop_reason"] is None:
            raise StoreError("Anthropic message is not final; aggregate the stream first")
        return anthropic_tokens(response.get("usage"))


class GeminiAPIProvider(APIProvider):
    name = "gemini-api"
    label = "Gemini GenerateContent recordings"

    def tokens(self, response):
        if not any(k in response for k in (
                "usageMetadata", "usage_metadata", "candidates", "promptFeedback", "prompt_feedback")):
            raise StoreError("Gemini import requires a GenerateContent response object")
        usage = optional_object(_alias(response, "usageMetadata", "usage_metadata"), "Gemini usage")
        candidates = number(_alias(usage, "candidatesTokenCount", "candidates_token_count"),
                            "candidatesTokenCount", integer=True)
        thoughts = number(_alias(usage, "thoughtsTokenCount", "thoughts_token_count"),
                          "thoughtsTokenCount", integer=True)
        prompt = number(_alias(usage, "promptTokenCount", "prompt_token_count"),
                        "promptTokenCount", integer=True)
        tools = number(_alias(usage, "toolUsePromptTokenCount", "tool_use_prompt_token_count"),
                       "toolUsePromptTokenCount", integer=True)
        return {
            "input_tokens": prompt + (tools or 0) if prompt is not None else None,
            "output_tokens": (candidates + (thoughts or 0)
                              if candidates is not None else None),
            "cache_read_tokens": _alias(usage, "cachedContentTokenCount", "cached_content_token_count"),
            "reasoning_tokens": thoughts,
            "total_tokens": _alias(usage, "totalTokenCount", "total_token_count"),
        }
