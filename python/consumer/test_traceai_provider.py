"""Exercise both processor installation paths with the installed distributions."""
import pytest
from fi.telemetry._otel import install, select_provider
from fi.telemetry.processor import FutureAGISkillsSpanProcessor
from fi_instrumentation.otel import get_registered_tracer_providers, register
from opentelemetry import trace
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter


@pytest.mark.parametrize("opt_in", [False, True], ids=["sdk-install", "traceai-install"])
def test_registered_provider(opt_in):
    provider = register(
        project_name="compatibility-test",
        set_global_tracer_provider=False,
        skills_processor=opt_in,
        span_exporter=InMemorySpanExporter(),
        batch=False,
        verbose=False,
    )
    try:
        assert trace.get_tracer_provider() is not provider
        assert provider in get_registered_tracer_providers()
        selected, source = select_provider()
        assert selected is provider and source == "traceai"

        def processor_count():
            return sum(
                isinstance(p, FutureAGISkillsSpanProcessor)
                for p in provider._active_span_processor._span_processors
            )

        # The SDK adds the processor unless traceAI already installed it at registration.
        assert processor_count() == int(opt_in)
        install(selected)
        assert processor_count() == 1
    finally:
        provider.shutdown()
