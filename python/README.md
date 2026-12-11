<div align="center">

![Future AGI Logo](https://fi-content.s3.ap-south-1.amazonaws.com/Logo.png)

# Future AGI SDK

**The world's most accurate AI evaluation, observability and optimization platform**

[![PyPI version](https://badge.fury.io/py/futureagi.svg)](https://pypi.org/project/futureagi/)
[![Python Support](https://img.shields.io/pypi/pyversions/futureagi.svg)](https://pypi.org/project/futureagi/)
[![License](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE.md)

[Documentation](https://docs.futureagi.com) | [Website](https://www.futureagi.com) | [Community](https://www.linkedin.com/company/futureagi)

</div>

---

## 🚀 What is Future AGI?

Future AGI empowers GenAI teams to build near-perfect AI applications through comprehensive evaluation, monitoring, and optimization. Our platform provides everything you need to develop, test, and deploy production-ready AI systems with confidence.

### ✨ Key Features

- **🎯 World-Class Evaluations** — Industry-leading evaluation frameworks powered by our Critique AI agent
- **⚡ Ultra-Fast Guardrails** — Real-time safety checks with sub-100ms latency
- **📊 Dataset Management** — Programmatically create, update, and manage AI training datasets
- **🎨 Prompt Workbench** — Version control, A/B testing, and deployment management for prompts
- **📚 Knowledge Base** — Intelligent document management and retrieval for RAG applications
- **📈 Advanced Analytics** — Deep insights into model performance and behavior
- **🤖 Simulate your AI system** — Simulate your AI system with different scenarios and see how it performs
- **Add Observability** — Add observability to your AI system to monitor its performance and behavior


---

## 📦 Installation

### Python
```bash
pip install futureagi
```

### Skill and agent-context tracing (Python)

Preview source build only. These APIs are not implied by the current published package version.

Optional dependencies: `pip install 'futureagi[otel]'`. The application owns its
OpenTelemetry provider, exporter, sampling, and service resource. The SDK never
creates or registers a provider, installs a propagator, or exports spans itself.
It does not import OpenTelemetry when it is absent; setup later in the process is
picked up by the next read. The SDK selects a configured provider first, then the
latest traceAI provider (requires the provider-registry release), then the OTel
global provider. Pass a non-global vanilla provider explicitly.

```python
from fi.telemetry import agent_scope, configure, declare_skill, status

configure(tracer_provider=provider)  # your existing application-owned provider
with agent_scope(agent="refund-agent"):
    with provider.get_tracer("application").start_as_current_span("request"):
        snapshot = skills.resolve("refund-policy", label="production")
        instructions = snapshot.read_file("SKILL.md")
        # Later spans in this scope carry the loaded skill-version lists.
```

A load is recorded on the first read of **each** file of a skill version inside a
recording trace. A read of a supporting file alone has
`fi.skill.load.root_file=false`. The SDK emits one `skill.load` per read that
reaches new files of a version, per evidence level, per scope; a `read_all` is one
load. Declarations are recorded once per version. Each load lists the newly read
files as `fi.skill.files_read.ordinal`: positions in the published version's
path-sorted file list, at most 32 per load, with `fi.skill.files_read.dropped_count`
for the rest. No file path, name or content hash is sent. This means
**Loaded**, not that a model followed the instructions. `delivered` means **Given
to the app**, `agent_read` means **Read by the agent**, and `declared` means
**Reported by the app**. `declare_skill(snapshot_or_lock_entry)` records the last
kind explicitly; it never proves a file read. Fetches and connected-app delivery
receipts are different evidence. No loads recorded does not mean unused.

For a skill installed with `python -m fi.skills`, declare the installed copy:
`declare_skill(installed=fi.skills.installed(project, "refund-policy"))`, or
`declare_skill(installed=(project, "refund-policy"))`. Each call checks the
project's ownership receipt against its lock file, then hashes every installed
file of that skill and recomputes the bundle digest. When everything matches, it
records a `declared` load with the installed identity (`fi.skill.load.via=lock`).
When a file was changed, removed or added under the skill's directory, it records a
failed load with `error.type=local_modification` and no skill identity. A project
without an ownership receipt, a lock that does not match it, or a skill the project
does not own records nothing. Unsupported input is logged once at debug level and is
never raised into the application.

The two primary controls are `FI_SKILLS_TRACING=off` and
`configure(skills_tracing="off")`; programmatic configuration wins. `on` is the
default. `load_only` records load spans without current-span enrichment, a trace
registry, or processor stamping. `configure()` restores environment and provider
discovery. Reference-only switches: `SkillsClient(client, tracing=False)`,
`ContextClient(client, tracing=False)`, `snapshot.read_file(path, trace=False)` and
`snapshot.read_all(trace=False)` (also on the async equivalents). Resolve sends
`X-FI-Skills-Tracing`; all requests use the versioned Python user agent.

`agent_scope(agent=..., context=...)` is a sync/async context manager and a
function, coroutine, or async-generator decorator. A nested context replaces
context identity and starts a fresh skills list. A nested plain scope inherits
its parent's lists without modifying the parent. Wrap a synchronous generator's
body explicitly rather than decorating it. Thread pools need
`contextvars.copy_context().run`; processes need their own explicitly restored
trace/context. Do not reuse one context-manager instance concurrently.

Automatic mode enriches the current span and stamps **later** spans in the trace.
Already-started ancestors cannot be changed, head-sampled-out spans are not
stamped, and providers without the processor do not stamp later spans. Multiple
agents interleaved in one automatic trace share lists: use explicit scopes to
separate them. Lists cap at 32 versions with a truncation flag; automatic state
is bounded to 4,096 traces with a one-hour TTL. Without `agent=`, a framework
agent name or context name is used when available. The SDK never sets the
service resource or substitutes the project name for an agent name.

`status()` returns provider/mode/processor facts, agent-name source and the most
recent load. `python -m fi.telemetry doctor` prints safe diagnostics and setup
fixes without printing credentials, arbitrary identity values, or file contents.
The first read logs an informational diagnosis; `off` silences it.

Context `read_all` emits only `context.load`, **not** skill loads for its closure.
A subsequent linked-file read emits the child identity from that verified
closure. The Deep Agents backend emits `agent_read` for read/download only;
listing, search and mounting emit no loads. Session snapshots carry binding and
session IDs, distinct from Observe's `session.id`. Verification/authorization
errors are never swallowed: failed-load spans contain the name, selector and
scope, never a skill ID, version ID or digest.

**Integration limits pending the next lane pass:** the current lazy manifest has
no linked-skill identities. Direct linked-file reads before a verified
`read_all`, and the linked list on a root-only `AGENTS.md` read, need a verified
closure supplied by the consumption contract; the bridge deliberately does not
fetch extra files or invent IDs. CLI registry consumers must opt out at their call sites before this
change ships; those files are owned outside this lane. Generated low-level
platform calls remain untraced. Do not treat this draft as cloud-qualified.

### TypeScript/JavaScript
```bash
npm install @futureagi/sdk
# or
pnpm add @futureagi/sdk
```

**Requirements:** Python >= 3.6 | Node.js >= 14

---

## 🔑 Authentication

Get your API credentials from the [Future AGI Dashboard](https://app.futureagi.com):

```bash
export FI_API_KEY="your_api_key"
export FI_SECRET_KEY="your_secret_key"
```

Or set them programmatically:

```python
import os
os.environ["FI_API_KEY"] = "your_api_key"
os.environ["FI_SECRET_KEY"] = "your_secret_key"
os.environ["FI_BASE_URL"] = "https://api.futureagi.com"
```

### Plain `http://`, loopback and proxies

The SDK sends API keys to `https://` URLs. A request that carries a key to a plain `http://` URL is sent only when:

- the host is loopback: `localhost`, an address in `127.0.0.0/8`, or `::1`; or
- the opt-in is on: set `FI_ALLOW_INSECURE_HTTP=1`, or pass `allow_insecure_http=True` to the client. An `allow_insecure_http` value other than `True` (such as `False`) turns the opt-in off for that client, whatever the variable says.

```python
from fi.platform import Client
from fi.gateway import Gateway
from fi.datasets import Dataset

client = Client(base_url="http://platform.internal:8000", allow_insecure_http=True)
gw = Gateway(base_url="http://gateway.internal:8080", allow_insecure_http=True)
datasets = Dataset(fi_base_url="http://platform.internal:8000", allow_insecure_http=True)
```

Any other keyed plain-`http://` request is refused before a connection is made, with `ValueError` (`AgentCCError` for `fi.gateway`) whose `.code` is `"insecure_http_origin"`. `0.0.0.0`, `::ffff:127.0.0.1`, `localhost.localdomain`, names under `.localhost` and `host.docker.internal` are not loopback for this rule and need the opt-in. The opt-in does not unlock a host written with userinfo, non-ASCII characters, `%`, a trailing dot, or an IPv4 address in a short, whole-number, hex, octal or zero-padded form. `health_check`, `check_valid_key` and `ProviderAPIKeyClient` read the opt-in from `FI_ALLOW_INSECURE_HTTP` only.

A keyed plain-`http://` request goes directly to the host and not through `HTTP_PROXY`, `ALL_PROXY`, a session `proxies` setting or an `httpx` proxy. When you pass your own `httpx` client as `http_client` to `fi.platform` or `fi.gateway`, the transport it selects for the URL (from its `proxy=`, its `mounts`, and the environment proxies it read under `trust_env`) must go through no proxy; otherwise the request is refused with the same error. A transport counts as going through no proxy only when its connection pool is exactly `httpcore.ConnectionPool` or `httpcore.AsyncConnectionPool` with httpcore's own network backend; any other pool or backend is treated as one that may use a proxy. `https://` requests use your proxy settings as configured. These rules apply to the `fi` package in this distribution; see the [changelog](https://github.com/future-agi/futureagi-sdk/blob/main/python/CHANGELOG.md) for the full list.

---

## 🎯 Quick Start

### 📊 Dataset Management

Create and manage datasets with built-in evaluations:

```python
from fi.datasets import Dataset
from fi.datasets.types import (
    Cell, Column, DatasetConfig, DataTypeChoices,
    ModelTypes, Row, SourceChoices
)

# Create a new dataset
config = DatasetConfig(name="qa_dataset", model_type=ModelTypes.GENERATIVE_LLM)
dataset = Dataset(dataset_config=config)
dataset = dataset.create()

# Define columns
columns = [
    Column(name="user_query", data_type=DataTypeChoices.TEXT, source=SourceChoices.OTHERS),
    Column(name="ai_response", data_type=DataTypeChoices.TEXT, source=SourceChoices.OTHERS),
    Column(name="quality_score", data_type=DataTypeChoices.INTEGER, source=SourceChoices.OTHERS),
]

# Add data
rows = [
    Row(order=1, cells=[
        Cell(column_name="user_query", value="What is machine learning?"),
        Cell(column_name="ai_response", value="Machine learning is a subset of AI..."),
        Cell(column_name="quality_score", value=9),
    ]),
    Row(order=2, cells=[
        Cell(column_name="user_query", value="Explain quantum computing"),
        Cell(column_name="ai_response", value="Quantum computing uses quantum bits..."),
        Cell(column_name="quality_score", value=8),
    ]),
]

# Push data and run evaluations
dataset = dataset.add_columns(columns=columns)
dataset = dataset.add_rows(rows=rows)

# Add automated evaluation
dataset.add_evaluation(
    name="factual_accuracy",
    eval_template="is_factually_consistent",
    required_keys_to_column_names={
        "input": "user_query",
        "output": "ai_response",
        "context": "user_query",
    },
    run=True
)

print("✓ Dataset created with automated evaluations")
```

### 🎨 Prompt Workbench

Version control and A/B test your prompts:

```python
from fi.prompt import Prompt, PromptTemplate, ModelConfig, MessageBase

# Create a versioned prompt template
template = PromptTemplate(
    name="customer_support",
    messages=[
        {"role": "system", "content": "You are a helpful customer support agent."},
        {"role": "user", "content": "Help {{customer_name}} with {{issue_type}}."},
    ],
    variable_names={"customer_name": ["Alice"], "issue_type": ["billing"]},
    model_configuration=ModelConfig(model_name="gpt-4o-mini", temperature=0.7)
)

# Create and version the template
client = Prompt(template)
await client.open()  # Draft v1
await client.commitCurrentVersion("Initial version", set_as_default=True)

# Assign deployment labels
await client.labels().assign("Production", "v1")

# Compile with variables
compiled = client.compile({"customer_name": "Bob", "issue_type": "refund"})
print(compiled)
```

**A/B Testing Example:**

```python
import OpenAI from "openai"
from fi.prompt import Prompt

# Fetch different variants
variant_a = await Prompt.getTemplateByName("customer_support", label="variant-a")
variant_b = await Prompt.getTemplateByName("customer_support", label="variant-b")

# Randomly select and use
import random
selected = random.choice([variant_a, variant_b])
client = Prompt(selected)
compiled = client.compile({"customer_name": "Alice", "issue_type": "refund"})

# Send to your LLM provider
openai = OpenAI(api_key="your_key")
response = openai.chat.completions.create(model="gpt-4o", messages=compiled)
```

**Fetching by name, fallbacks and caching (Python SDK):**

This section describes `fi.prompt.Prompt.get_template_by_name` in the Python SDK (the `futureagi` package).

`Prompt.get_template_by_name(name)` with no `version` or `label` fetches the version labelled `production`. When no version of the template has that label, it raises `TemplateNotFound`; it does not serve another version unless you ask for one:

```python
from fi.prompt import Prompt, PromptTemplate
from fi.utils.errors import TemplateNotFound

# Raises TemplateNotFound when no version is labelled "production".
prompt = Prompt.get_template_by_name("customer_support")

# Use your own template when the server answers that the template, label or version does not exist.
# A warning is logged, and the fallback is not cached, so the next call asks the server again.
prompt = Prompt.get_template_by_name(
    "customer_support",
    fallback=PromptTemplate(
        name="customer_support",
        messages=[{"role": "system", "content": "You are a helpful customer support agent."}],
    ),
)

# Earlier releases served the template's default version whenever the "production" lookup failed with
# a not-found answer or another bad request. allow_default_fallback=True is narrower: the default version
# is fetched only when the server answers that no version has the "production" label or that the template
# does not exist (TemplateNotFound or HTTP 404). A warning is logged each time the default version is fetched.
prompt = Prompt.get_template_by_name("customer_support", allow_default_fallback=True)
```

Only an answer that the template, label or version does not exist (`TemplateNotFound` or HTTP 404) leads to `fallback` or to the default version. A denial (401/403), any other bad request, a server error or a network failure is raised instead.

Fetched templates are cached in the process, per name, version or label, and caller (API keys, base URL and plain `http://` opt-in), for 5 minutes by default. `ttl_sec` sets how long the template a call fetches (in the foreground or in the background) stays fresh; it does not change entries other calls stored. It takes a number of seconds from 0 to 86400 (one day); a negative, NaN, infinite or larger value raises `ValueError`:

```python
prompt = Prompt.get_template_by_name("customer_support", label="production", ttl_sec=60)
```

- Within the TTL, a call is answered from the cache without a request.
- During one more TTL after that, a call returns the cached copy at once and fetches the template again in the background; calls after that fetch completes get the result.
- When that background fetch is refused (401/403), rejected as a bad request, or answered that the template, label or version is gone, the cached copy is dropped and the next call fetches and raises the error. A network failure, timeout, 429 or 5xx keeps the cached copy.
- A call made later than that (the copy expired more than one TTL ago) fetches the template itself, and so does any call after the TTL when no background worker runs in the process (for example in a process forked after `fi.prompt` was imported). Such a call returns the cached copy only when its fetch gets no answer.
- With `ttl_sec=0`, that call neither uses nor stores a cached copy: it always fetches in the foreground, never returns a copy another call cached (fresh or stale, even when its fetch gets no answer), and stores nothing. It still drops the cached copy when the server refuses the template or answers that it is gone.
- A background fetch that finishes after another call dropped the cached copy (for example because the server answered that the template is gone), or after another call stored a template it fetched itself, does not store its result.
- Each call returns a template of its own: a deep copy of the cached template (fresh, served while it is fetched again, or returned when a fetch gets no answer) or of your `fallback`, and a template a call fetches is cached as a deep copy. Changing the returned `prompt.template`, down to its messages and metadata, or through the `Prompt`'s methods, does not change the cached template or what other calls in the process get.

A label moved to another version (a promotion or a rollback) therefore reaches a process within twice the TTL the cached copy was stored with (the TTL plus the one TTL in which an expired copy is still served while it is fetched again): while the server answers, no call returns a copy fetched longer ago than that. With the default TTL, that is 10 minutes. The one exception is a call whose fetch gets no answer (network failure, timeout, 429 or 5xx), which may return an older cached copy.

### 📚 Knowledge Base (RAG)

Manage documents for retrieval-augmented generation:

```python
from fi.kb import KnowledgeBase

# Initialize client
kb_client = KnowledgeBase(
    fi_api_key="your_api_key",
    fi_secret_key="your_secret_key"
)

# Create a knowledge base with documents
kb = kb_client.create_kb(
    name="product_docs",
    file_paths=["manual.pdf", "faq.txt", "guide.md"]
)

print(f"✓ Knowledge base created: {kb.kb.name}")
print(f"  Files uploaded: {len(kb.kb.file_names)}")

# Update with more files
updated_kb = kb_client.update_kb(
    kb_id=kb.kb.id,
    file_paths=["updates.pdf"]
)

# Delete specific files
kb_client.delete_files_from_kb(file_ids=["file_id_here"])

# Clean up
kb_client.delete_kb(kb_ids=[kb.kb.id])
```

### 🛰️ Gateway (Agent Command Center)

Call any LLM through the Future AGI gateway with an OpenAI-compatible client. This is the AgentCC SDK (formerly the separate `agentcc` package), now part of `futureagi`:

```python
from fi.gateway import Gateway

gw = Gateway(session_id="checkout-flow")   # FI_GATEWAY_API_KEY (sk-agentcc-...), FI_GATEWAY_URL
reply = gw.chat.completions.create(
    model="gpt-4o-mini",
    messages=[{"role": "user", "content": "Hello"}],
)
print(reply.choices[0].message.content)
```

- `AsyncGateway` is the async version (`async with AsyncGateway() as gw: ...`).
- Routing, fallbacks, caching and guardrails: pass `config=fi.gateway.GatewayConfig(...)`.
- The gateway uses its own virtual keys (`sk-agentcc-*`), not `FI_API_KEY`/`FI_SECRET_KEY`. `AGENTCC_API_KEY` and `AGENTCC_BASE_URL` still work, and the URL may end in `/v1` or not.
- Code written for `agentcc` keeps working by changing the import: `from fi.gateway import AgentCC`.
- Managing gateways (keys, providers, request logs, analytics) is a platform API: `fi.Client().gateway`.

---

## 🎯 Core Use Cases

| Feature | Use Case | Benefit |
|---------|----------|---------|
| **Datasets** | Store and version training/test data | Reproducible experiments, automated evaluations |
| **Prompt Workbench** | Version control for prompts | A/B testing, deployment management, rollback |
| **Knowledge Base** | RAG document management | Intelligent retrieval, document versioning |
| **Evaluations** | Automated quality checks | No human-in-the-loop, 100% configurable |
| **Guardrails** | Real-time safety filters | Sub-100ms latency, production-ready |

---

## 📚 Documentation

- **[Complete Documentation](https://docs.futureagi.com)**
- **[Dataset SDK Guide](https://docs.futureagi.com/future-agi/get-started/dataset/adding-dataset/using-sdk)**
- **[Prompt Workbench Guide](https://docs.futureagi.com/products/prompt/how-to/prompt-workbench-using-sdk)**
- **[Knowledge Base Guide](https://docs.futureagi.com/future-agi/get-started/knowledge-base/how-to/create-kb-using-sdk)**
- **[API Reference](https://docs.futureagi.com)**

---

## 🤝 Language Support

| Language | Package | Status |
|----------|---------|--------|
| **Python** | `futureagi` | ✅ Full Support |
| **TypeScript/JavaScript** | `@futureagi/sdk` | ✅ Full Support |
| **REST API** | cURL/HTTP | ✅ Available |

---

## 🆘 Support & Community

- **📧 Email:** support@futureagi.com
- **💼 LinkedIn:** [Future AGI Company](https://www.linkedin.com/company/futureagi)
- **🐦 X (Twitter):** [@FutureAGI_](https://x.com/FutureAGI_)
- **📰 Substack:** [Future AGI Blog](https://substack.com/@futureagi)

---

## 💡 Why Future AGI?

### 🤖 Human-Free Evaluations
Our Critique AI agent delivers powerful evaluations without human-in-the-loop. It's 100% configurable for any use case — if you can imagine it, you can evaluate it.

### 🔒 Privacy First
Don't want to share data? Install our SDK in your private cloud and get all the benefits while keeping your data secure.

### 🎨 Multimodal Support
Work with text, images, audio, video, or any data type. Our platform is truly data-agnostic.

### ⚡ 2-Minute Integration
Just a few lines of code and your data starts flowing. No complex setup, no lengthy onboarding.

---

## 📄 License

This project is licensed under the MIT License - see the [LICENSE.md](LICENSE.md) file for details.

---

<div align="center">

**[Get Started Now](https://app.futureagi.com) | [View Documentation](https://docs.futureagi.com)**

Made with ❤️ by the Future AGI Team

</div>
