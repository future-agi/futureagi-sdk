"""Dataset experiments runner, typed run sources, and `ExperimentRun` handles."""

from __future__ import annotations

_EXPERIMENT_EXPORTS = frozenset(
    {
        "A2ASource",
        "AgentSource",
        "AsyncExperimentRun",
        "AsyncExperiments",
        "EXPERIMENT_TERMINAL",
        "EvalMetric",
        "ExperimentEvalInput",
        "ExperimentRun",
        "ExperimentSource",
        "ExperimentType",
        "Experiments",
        "HarnessSource",
        "HttpSource",
        "InlineMessagesSource",
        "McpToolSource",
        "PromptSource",
        "VoiceSource",
    }
)

_DATASET_EXPORTS = frozenset(
    {
        "ApiSource",
        "COLUMN_TERMINAL",
        "ClassifySource",
        "CodeSource",
        "ConditionalSource",
        "ExtractEntitiesSource",
        "ExtractJsonSource",
        "VectorDBSource",
    }
)


def __getattr__(name: str):
    if name in _EXPERIMENT_EXPORTS:
        from fi.platform.resources import experiments as _exp

        return getattr(_exp, name)
    if name in _DATASET_EXPORTS:
        from fi.platform.resources import datasets as _ds

        return getattr(_ds, name)
    raise AttributeError(f"module 'fi.experiments' has no attribute {name!r}")


__all__ = sorted(_EXPERIMENT_EXPORTS | _DATASET_EXPORTS)
