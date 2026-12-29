from email.message import Message
from io import BytesIO
import json
import os
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

from app.llm import LLMConfigurationError, OpenAICompatibleClient


class _FakeResponse:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def read(self):
        return b'{"candidates":[{"content":{"parts":[{"text":"{\\"facts\\":[]}"}]}}]}'


class _FakeOpenAIResponse(_FakeResponse):
    def read(self):
        return b'{"choices":[{"message":{"content":"{\\"facts\\":[]}"}}]}'


class GeminiConfigurationTests(unittest.TestCase):
    def test_defaults_use_gemini_fast_model_and_minimal_thinking(self):
        with patch.dict(os.environ, {"LLM_API_KEY": "test-key"}, clear=True):
            client = OpenAICompatibleClient()
            with patch("app.llm.request.urlopen", return_value=_FakeResponse()) as urlopen:
                self.assertEqual(client._complete("system", "user"), {"facts": []})

        http_request = urlopen.call_args.args[0]
        self.assertEqual(
            http_request.full_url,
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent",
        )
        self.assertEqual(http_request.get_header("X-goog-api-key"), "test-key")
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 120)
        payload = json.loads(http_request.data.decode())
        self.assertEqual(
            payload["generationConfig"]["thinkingConfig"]["thinkingLevel"],
            "MINIMAL",
        )
        self.assertEqual(payload["generationConfig"]["responseMimeType"], "application/json")
        self.assertEqual(client.model, "gemini-3.5-flash-lite")
        self.assertTrue(client.enabled)

    def test_query_predicate_resolver_returns_an_exact_registered_name(self):
        client = OpenAICompatibleClient()
        with patch.object(
            client,
            "_complete",
            return_value={"predicate": "investing in"},
        ) as complete:
            predicate = client.resolve_query_predicate(
                "Where am I investing?",
                ["investing_in", "salary"],
            )

        self.assertEqual(predicate, "investing_in")
        request_payload = json.loads(complete.call_args.args[1])
        self.assertEqual(request_payload["available_predicates"], ["investing_in", "salary"])

    def test_query_predicate_resolver_rejects_unregistered_predicate(self):
        client = OpenAICompatibleClient()
        with patch.object(client, "_complete", return_value={"predicate": "unknown"}):
            with self.assertRaisesRegex(
                LLMConfigurationError,
                "not registered",
            ):
                client.resolve_query_predicate("Where am I investing?", ["investing_in"])

    def test_existing_flash_model_keeps_low_thinking_level(self):
        env = {
            "LLM_API_KEY": "test-key",
            "LLM_MODEL": "gemini-3.8-flash",
        }
        with patch.dict(os.environ, env, clear=True):
            client = OpenAICompatibleClient()
            with patch("app.llm.request.urlopen", return_value=_FakeResponse()) as urlopen:
                client._complete("system", "user")

        payload = json.loads(urlopen.call_args.args[0].data.decode())
        self.assertEqual(
            payload["generationConfig"]["thinkingConfig"]["thinkingLevel"],
            "LOW",
        )

    def test_missing_key_disables_llm(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(OpenAICompatibleClient().enabled)

    def test_gemini_host_uses_native_generate_content_even_with_compatibility_path(self):
        env = {
            "LLM_API_KEY": "test-key",
            "LLM_BASE_URL": "https://generativelanguage.googleapis.com/v1beta/openai/",
            "LLM_MODEL": "test-model",
        }
        with patch.dict(os.environ, env, clear=True):
            client = OpenAICompatibleClient()
            with patch("app.llm.request.urlopen", return_value=_FakeResponse()) as urlopen:
                client._complete("system", "user")

        http_request = urlopen.call_args.args[0]
        self.assertEqual(
            http_request.full_url,
            "https://generativelanguage.googleapis.com/v1beta/models/test-model:generateContent",
        )

    def test_other_openai_compatible_provider_keeps_chat_completions(self):
        env = {
            "LLM_API_KEY": "test-key",
            "LLM_BASE_URL": "https://api.example/v1",
            "LLM_MODEL": "test-model",
        }
        with patch.dict(os.environ, env, clear=True):
            client = OpenAICompatibleClient()
            with patch("app.llm.request.urlopen", return_value=_FakeOpenAIResponse()) as urlopen:
                self.assertEqual(client._complete("system", "user"), {"facts": []})

        http_request = urlopen.call_args.args[0]
        self.assertEqual(http_request.full_url, "https://api.example/v1/chat/completions")

    def test_temporary_provider_503_is_retried(self):
        transient_error = HTTPError(
            "https://api.example/v1/chat/completions",
            503,
            "Service Unavailable",
            Message(),
            BytesIO(b'{"error":{"message":"temporarily overloaded"}}'),
        )
        env = {
            "LLM_API_KEY": "test-key",
            "LLM_BASE_URL": "https://api.example/v1",
        }
        with patch.dict(os.environ, env, clear=True):
            client = OpenAICompatibleClient()
            with (
                patch(
                    "app.llm.request.urlopen",
                    side_effect=[transient_error, _FakeOpenAIResponse()],
                ) as urlopen,
                patch("app.llm.time.sleep") as sleep,
            ):
                self.assertEqual(client._complete("system", "user"), {"facts": []})

        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_persistent_provider_503_includes_provider_detail(self):
        def overloaded_error():
            return HTTPError(
                "https://api.example/v1/chat/completions",
                503,
                "Service Unavailable",
                Message(),
                BytesIO(b'{"error":{"message":"model capacity unavailable"}}'),
            )

        env = {
            "LLM_API_KEY": "test-key",
            "LLM_BASE_URL": "https://api.example/v1",
        }
        with patch.dict(os.environ, env, clear=True):
            client = OpenAICompatibleClient()
            with (
                patch(
                    "app.llm.request.urlopen",
                    side_effect=[overloaded_error() for _ in range(3)],
                ) as urlopen,
                patch("app.llm.time.sleep"),
            ):
                with self.assertRaisesRegex(
                    LLMConfigurationError,
                    "HTTP 503: model capacity unavailable",
                ):
                    client._complete("system", "user")

        self.assertEqual(urlopen.call_count, 3)

    def test_gemini_overload_falls_back_to_flash_lite(self):
        overloaded = [
            HTTPError(
                "https://generativelanguage.googleapis.com/v1beta/models/"
                "gemini-3.8-flash:generateContent",
                503,
                "Service Unavailable",
                Message(),
                BytesIO(b'{"error":{"message":"model overloaded"}}'),
            )
            for _ in range(3)
        ]
        env = {
            "LLM_API_KEY": "test-key",
            "LLM_MODEL": "gemini-3.8-flash",
            "LLM_BASE_URL": "https://generativelanguage.googleapis.com",
        }
        with patch.dict(os.environ, env, clear=True):
            client = OpenAICompatibleClient()
            with (
                patch(
                    "app.llm.request.urlopen",
                    side_effect=[*overloaded, _FakeResponse()],
                ) as urlopen,
                patch("app.llm.time.sleep"),
            ):
                self.assertEqual(client._complete("system", "user"), {"facts": []})

        fallback_request = urlopen.call_args.args[0]
        self.assertIn("models/gemini-3.1-flash-lite:generateContent", fallback_request.full_url)
        self.assertEqual(client.last_model_used, "gemini-3.1-flash-lite")

    def test_gemini_timeout_falls_back_to_flash_lite(self):
        env = {
            "LLM_API_KEY": "test-key",
            "LLM_MODEL": "gemini-3.8-flash",
            "LLM_BASE_URL": "https://generativelanguage.googleapis.com",
        }
        with patch.dict(os.environ, env, clear=True):
            client = OpenAICompatibleClient()
            with patch(
                "app.llm.request.urlopen",
                side_effect=[TimeoutError("read timed out"), _FakeResponse()],
            ) as urlopen:
                self.assertEqual(client._complete("system", "user"), {"facts": []})

        self.assertEqual(urlopen.call_count, 2)
        self.assertEqual(client.last_model_used, "gemini-3.1-flash-lite")


if __name__ == "__main__":
    unittest.main()
