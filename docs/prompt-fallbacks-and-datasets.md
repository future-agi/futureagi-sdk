# Prompt Fallback Chains, DataFrame Datasets & Prompt Examples

## Caller-Defined Prompt Fallback Selectors & Chains

Both Python (`fi.prompt`) and TypeScript (`@future-agi/sdk`) support caller-defined fallback selectors and ordered fallback chains when resolving prompt templates.

### Selector Precedence

1. **Within a selector (`PromptFallbackSelector`)**:
   - `default: true` (`default=True` in Python) fetches the server's default version endpoint (`get_template_by_name`).
   - Otherwise `version` > `label` > `environment` (`environment` maps to `label` when `label` is omitted).
2. **Across the lookup chain**:
   - Primary selector first (`version` / `label` / `environment`, or `label="production"` if none is specified).
   - `fallbackSelector` / `fallback_selector`, followed by each entry of `fallbackChain` / `fallback_chain` in exact caller-defined order.
   - Server default version (`{ default: true }`) after a chain only when `allowDefaultFallback` / `allow_default_fallback` is explicitly enabled.
   - Without a chain, and with no `version`, `label` or `environment`: when no version is labelled `production`, the server chooses the default version, else the newest committed one, else the newest draft. One warning per prompt name says which version is used, and whether it is an uncommitted draft. `allowDefaultFallback: false` / `allow_default_fallback=False` raises `TemplateNotFound` instead.
   - A `version`, `label` or `environment` that you name and that does not exist is an error (`TemplateNotFound` in Python, `SDKException` in TypeScript).
3. **Exhaustion behavior**:
   - Missing or unauthorized candidates advance to the next selector in a configured chain.
   - If the chain is exhausted and any candidate failed with an authorization error, `InvalidAuthError` is raised with the full list of attempted selectors (local static `fallback` templates never bypass auth denials).
   - If all candidates are missing and no static `fallback` template is supplied, `TemplateNotFound` is raised with the attempted selector chain.

### Python Example

```python
from fi.prompt import Prompt, PromptFallbackSelector

prompt = Prompt.get_template_by_name(
    "checkout-prompt",
    environment="canary",
    fallback_chain=[
        PromptFallbackSelector(environment="staging"),
        PromptFallbackSelector(version="v2"),
        PromptFallbackSelector(default=True),
    ],
)
```

### TypeScript Example

```ts
import { Prompt } from '@future-agi/sdk';

const template = await Prompt.getTemplateByName('checkout-prompt', {
  environment: 'canary',
  fallbackChain: [
    { environment: 'staging' },
    { version: 'v2' },
    { default: true },
  ],
});
```

## Creating Datasets from `pandas.DataFrame` (Python)

`Dataset.create()` and `Dataset.create_dataset()` accept a `pandas.DataFrame` directly, serializing rows as UTF-8 JSONL to preserve scalar types, nested objects, multiline strings, and named index identity:

```python
import pandas as pd
from fi.datasets import Dataset
from fi.datasets.types import DatasetConfig, ModelTypes

df = pd.DataFrame(
    {"question": ["What is 2+2?"], "answer": ["4"]},
    index=pd.Index(["row-1"], name="row_id"),
)
ds = Dataset(dataset_config=DatasetConfig(name="math-qa", model_type=ModelTypes.GENERATIVE_LLM))
ds.create(df)
```

Empty DataFrames, 0-column DataFrames, blank column names, and duplicate column names raise `DatasetValidationError` before any network request is made.

## Bounded Dataset Example Retrieval for Application Prompts (Python)

Use `client.datasets.get_examples(...)` (sync or async) to fetch workspace-scoped, bounded dataset rows with cell values for few-shot or RAG application prompts:

```python
examples = client.datasets.get_examples(
    dataset_id="ds-123",
    limit=10,
    fields=["question", "answer"],
    order_by="question",
    order="asc",
    max_field_chars=500,
)
for row in examples["examples"]:
    print(row["row_id"], row["values"])
```

`get_examples` enforces `1 <= limit <= 200`, validates dataset scope against response metadata, filters to requested `row_ids` and `fields`, and caps string lengths with `max_field_chars`.
