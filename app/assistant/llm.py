import httpx

from . import config, telemetry

_client = httpx.Client(
    base_url=config.PROVIDER_BASE_URL,
    headers={"Authorization": f"Bearer {config.PROVIDER_API_KEY}"},
    timeout=20.0,
)


def chat(messages: list[dict]) -> tuple[str, dict]:
    """Devolve o texto gerado e o objeto usage do provider."""
    with telemetry.tracer.start_as_current_span(f"chat {config.CHAT_MODEL}") as span:
        span.set_attribute("gen_ai.request.model", config.CHAT_MODEL)
        if config.capture_content():
            span.set_attribute("gen_ai.input.messages", telemetry.messages_payload(messages))

        response = _client.post("/chat/completions", json={"model": config.CHAT_MODEL, "messages": messages})
        response.raise_for_status()
        body = response.json()
        text = body["choices"][0]["message"]["content"]
        usage = body.get("usage", {})

        span.set_attribute("gen_ai.usage.input_tokens", usage.get("prompt_tokens", 0))
        span.set_attribute("gen_ai.usage.output_tokens", usage.get("completion_tokens", 0))
        cached_tokens = 0
        details = usage.get("prompt_tokens_details") or {}
        if isinstance(details, dict):
            cached_tokens = details.get("cached_tokens") or 0
        span.set_attribute("gen_ai.usage.cache_read.input_tokens", cached_tokens)
        if config.capture_content():
            span.set_attribute("gen_ai.output.messages", telemetry.output_payload(text))
        return text, usage


def embed(texts: list[str]) -> list[list[float]]:
    with telemetry.tracer.start_as_current_span(f"embeddings {config.EMBEDDING_MODEL}") as span:
        span.set_attribute("gen_ai.request.model", config.EMBEDDING_MODEL)
        response = _client.post("/embeddings", json={"model": config.EMBEDDING_MODEL, "input": texts})
        response.raise_for_status()
        body = response.json()
        data = sorted(body["data"], key=lambda item: item["index"])
        usage = body.get("usage", {})
        span.set_attribute("gen_ai.usage.input_tokens", usage.get("prompt_tokens", 0))
        return [item["embedding"] for item in data]
