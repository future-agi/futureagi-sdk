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


_REPORTER_EXPORTS = frozenset(
    {
        "ExperimentReport",
        "ExperimentTestRecord",
        "ExperimentTestReporter",
        "PytestExperimentReporter",
        "ScoreInput",
    }
)


def __getattr__(name: str):
    if name in _REPORTER_EXPORTS:
        from fi.experiments import reporter as _rep

        return getattr(_rep, name)
    if name in _EXPERIMENT_EXPORTS:
        from fi.platform.resources import experiments as _exp

        return getattr(_exp, name)
    if name in _DATASET_EXPORTS:
        from fi.platform.resources import datasets as _ds

        return getattr(_ds, name)
    raise AttributeError(f"module 'fi.experiments' has no attribute {name!r}")


__all__ = [
    "COLUMN_TERMINAL",
    "EXPERIMENT_TERMINAL",
    "A2ASource",
    "AgentSource",
    "ApiSource",
    "AsyncExperimentRun",
    "AsyncExperiments",
    "ClassifySource",
    "CodeSource",
    "ConditionalSource",
    "EvalMetric",
    "ExperimentEvalInput",
    "ExperimentReport",
    "ExperimentRun",
    "ExperimentSource",
    "ExperimentTestRecord",
    "ExperimentTestReporter",
    "ExperimentType",
    "Experiments",
    "ExtractEntitiesSource",
    "ExtractJsonSource",
    "HarnessSource",
    "HttpSource",
    "InlineMessagesSource",
    "McpToolSource",
    "PromptSource",
    "PytestExperimentReporter",
    "ScoreInput",
    "VectorDBSource",
    "VoiceSource",
]
