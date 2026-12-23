"""Traces da aplicação, exportados por OTLP/HTTP para o Collector."""

import json

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from . import config


def setup() -> None:
    resource = Resource.create({"service.name": config.OTEL_SERVICE_NAME,
                                "deployment.environment.name": config.APP_ENV})
    provider = TracerProvider(resource=resource)
    exporter = OTLPSpanExporter(endpoint=f"{config.OTEL_EXPORTER_OTLP_ENDPOINT}/v1/traces")
    provider.add_span_processor(BatchSpanProcessor(exporter, schedule_delay_millis=1000))
    trace.set_tracer_provider(provider)


tracer = trace.get_tracer("assistant")


def messages_payload(messages: list[dict]) -> str:
    """Serializa as mensagens enviadas ao modelo como JSON compacto para o span.

    Vira string (e nao lista) para que a redação do Collector cubra o conteudo
    com as mesmas regras aplicadas aos demais atributos de texto.
    """
    try:
        return json.dumps(messages, ensure_ascii=False)
    except (TypeError, ValueError):
        return "[]"


def output_payload(text: str) -> str:
    return text if isinstance(text, str) else str(text)
