import json
from types import SimpleNamespace


def _backend(temp_onetalk_home):
    from onetalk.web import backend

    backend.app.config["TESTING"] = True
    return backend


def test_legacy_config_getters_never_return_plaintext_keys(temp_onetalk_home):
    backend = _backend(temp_onetalk_home)
    backend.save_llm_config({
        "api_key": "llm-secret-value-123456",
        "base_url": "https://example.invalid/v1",
        "model_provider": "openai",
        "model_name": "test-model",
    })
    cfg = backend._load_app_config()
    cfg["asr"]["providers"]["aliyun"]["credentials"]["api_key"] = (
        "asr-secret-value-123456"
    )
    backend._atomic_write_json(backend.APP_CONFIG_FILE, cfg)

    client = backend.app.test_client()
    llm_response = client.get("/api/get_config")
    asr_response = client.get("/api/asr/get_config")

    assert b"llm-secret-value-123456" not in llm_response.data
    assert b"asr-secret-value-123456" not in asr_response.data
    assert llm_response.get_json()["has_api_key"] is True
    assert asr_response.get_json()["has_api_key"] is True


def test_blank_llm_key_preserves_stored_credential(temp_onetalk_home):
    backend = _backend(temp_onetalk_home)
    backend.save_llm_config({
        "api_key": "keep-this-secret",
        "base_url": "https://example.invalid/v1",
        "model_provider": "openai",
        "model_name": "old-model",
    })

    response = backend.app.test_client().post(
        "/api/save_config",
        json={"api_key": "", "model_name": "new-model"},
    )

    assert response.status_code == 200
    stored = json.loads(backend.LLM_CONFIG_FILE.read_text(encoding="utf-8"))
    assert stored["api_key"] == "keep-this-secret"
    assert stored["model_name"] == "new-model"


class _HttpResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def test_anthropic_adapter_uses_messages_protocol(temp_onetalk_home, monkeypatch):
    backend = _backend(temp_onetalk_home)
    captured = {}

    def fake_post(url, **kwargs):
        captured.update(url=url, **kwargs)
        return _HttpResponse({
            "content": [{"type": "text", "text": "anthropic result"}],
            "usage": {"input_tokens": 7, "output_tokens": 3},
        })

    monkeypatch.setattr(backend.httpx, "post", fake_post)
    text, usage = backend._call_configured_llm(
        {
            "api_key": "secret",
            "base_url": "https://api.anthropic.com",
            "model_provider": "anthropic",
            "model_name": "claude-test",
        },
        [{"role": "system", "content": "rules"}, {"role": "user", "content": "hello"}],
    )

    assert text == "anthropic result"
    assert usage["total_tokens"] == 10
    assert captured["headers"]["x-api-key"] == "secret"
    assert captured["json"]["system"] == "rules"


def test_azure_adapter_uses_api_key_header(temp_onetalk_home, monkeypatch):
    backend = _backend(temp_onetalk_home)
    captured = {}

    def fake_post(url, **kwargs):
        captured.update(url=url, **kwargs)
        return _HttpResponse({
            "choices": [{"message": {"content": "azure result"}}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 4},
        })

    monkeypatch.setattr(backend.httpx, "post", fake_post)
    text, usage = backend._call_configured_llm(
        {
            "api_key": "azure-secret",
            "base_url": "https://resource.openai.azure.com",
            "model_provider": "azure",
            "model_name": "deployment-name",
        },
        [{"role": "user", "content": "hello"}],
    )

    assert text == "azure result"
    assert usage["total_tokens"] == 6
    assert captured["headers"]["api-key"] == "azure-secret"
    assert "deployments/deployment-name/chat/completions" in captured["url"]


def test_completion_adapter_does_not_use_chat_endpoint(temp_onetalk_home, monkeypatch):
    backend = _backend(temp_onetalk_home)
    calls = []

    class Completions:
        def create(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                choices=[SimpleNamespace(text="completion result")],
                usage=SimpleNamespace(prompt_tokens=5, completion_tokens=2),
            )

    fake_client = SimpleNamespace(
        completions=Completions(),
        chat=SimpleNamespace(completions=SimpleNamespace(
            create=lambda **_kwargs: (_ for _ in ()).throw(AssertionError("chat called"))
        )),
    )
    monkeypatch.setattr(backend, "OpenAI", lambda **_kwargs: fake_client)
    text, usage = backend._call_configured_llm(
        {
            "api_key": "secret",
            "base_url": "https://example.invalid/v1",
            "model_provider": "openai-completion",
            "model_name": "text-model",
        },
        [{"role": "system", "content": "rules"}, {"role": "user", "content": "hello"}],
    )

    assert text == "completion result"
    assert usage["total_tokens"] == 7
    assert "system: rules" in calls[0]["prompt"]
