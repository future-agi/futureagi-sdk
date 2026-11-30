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

A load is recorded on the first read of **any** file of a skill version inside a
recording trace. A supporting-file first read has `fi.skill.load.root_file=false`.
The SDK emits one `skill.load` per version and evidence level per scope. This means
**Loaded**, not that a model followed the instructions. `delivered` means **Given
to the app**, `agent_read` means **Read by the agent**, and `declared` means
**Reported by the app**. `declare_skill(snapshot_or_lock_entry)` records the last
kind explicitly; it never proves a file read. Fetches and connected-app delivery
receipts are different evidence. No loads recorded does not mean unused.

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

## Upgrading from 0.8 to 0.9
Requests that carry your API keys are stricter in 0.9.0 in three ways:
- Plain `http://` to a Future AGI host (`futureagi.com` or one of its subdomains) is refused whatever the setting,
  `FI_ALLOW_INSECURE_HTTP=1` included, with `InsecureHttpRefusedError`. Use `https://`.
- Plain `http://` through a proxy is refused. Where plain HTTP is otherwise allowed (a loopback host or an eligible
  host with `FI_ALLOW_INSECURE_HTTP=1`), the error is `KeyedProxyRefusedError`. This applies to a proxy selected for
  the request by a caller's `requests.Session` or `FuturesSession` passed to `fi.api.auth.HttpClient`, including a
  proxy selected by the inner session that sends. A proxy configured only on a forwarding outer session does not
  cause a refusal. Use `https://` or a direct route; the session the SDK builds sends permitted plain HTTP directly.
- `fi.platform.Client`, `fi.platform.AsyncClient`, `fi.api.auth.HttpClient` and `fi.kb` uploads follow at most five
  same-origin redirects with a readable `Location` on a 301, 302, 303, 307 or 308. The scheme, host and port must
  match; an off-origin redirect raises `KeyedRedirectRefusedError`, which `fi.kb` uploads wrap in `SDKException`.
  A 300 is not followed. `HttpClient` honors a lower redirect limit on the session that sends, and its original
  request and redirect hops share the call's retry budget. Gateway clients do not follow redirects.
  Call the final URL directly.

Other answers are stricter in three ways:
- `health_check` requests `/healthz` and falls back to `/health` only on HTTP 404; 0.8.1 requested `/health`.
  A 3xx answer, including `304 Not Modified`, produces the `error` status rather than `ok`. Neither `health_check`
  nor `check_valid_key` follows a redirect, and `check_valid_key` returns `False` for a 3xx answer.
- A gateway base URL with no scheme (`//host:port`) needs a caller `http_client` with an absolute HTTP(S) base
  URL. The SDK checks the URL that client builds. Without such a client, pass a full `http://` or `https://`
  gateway URL to avoid `AgentCCError`.
- `fi.api.auth.HttpClient` retries connection errors and timeouts, including a timeout while reading the response
  body. A truncated body that raises `requests.exceptions.ChunkedEncodingError`, a content decoding error, or an
  unreadable redirect `Location` does not trigger a retry. 0.8.1 could repeat a request after these errors.

Code written for 0.8.1 keeps its call forms: `allow_insecure_http` on `AgentCC`, `AsyncAgentCC`, `Gateway`,
`AsyncGateway`, `fi.platform.Client`, `fi.platform.AsyncClient` and the `Prompt` class methods, and as the fourth
positional argument of `fi.api.auth.HttpClient`; the 0.8.1 field order of the gateway `RequestOptions`; and
`FI_GATEWAY_URL` or `AGENTCC_BASE_URL`, read before `FI_GATEWAY_BASE_URL`, for the gateway origin.
The section "Changed:
the 0.8.1 call forms are accepted" lists each form. Caller clients passed to `fi.platform` or the gateway model clients,
and sessions passed to `HttpClient`, use their own proxy routing, including `trust_env`. Exact `httpx.MockTransport`,
`httpx.WSGITransport` and `httpx.ASGITransport` answer in process on the platform and gateway model clients;
subclasses are checked as custom transports. `Prompt.delete_template_by_name` looks up the name on the 0.8.1
prompt-labels route before deleting it.

### Changed: what a keyed request is judged on
- `HttpClient` uses the class's `request` method to decide which sessions to check for headers, `auth` and cookies.
  A session using `requests.Session.request` is checked itself, even if it holds another session in `session`.
  A `FuturesSession` using its standard `request` method is checked through the session it delegates to, if it has one.
  A class that overrides `request` is checked along with the session it holds.
- `HttpClient` treats callable session `auth` and tuple subclasses as carrying credentials before preparing a request.
  For these requests, plain HTTP to a non-loopback host requires `FI_ALLOW_INSECURE_HTTP=1` where the opt-in applies;
  a proxied plain-HTTP route is refused. For a plain `(user, password)` tuple of `str` or `bytes` values, the check
  uses the prepared headers, a check that 0.8.1 also performed.
- SDK-built `requests` sessions disable automatic redirects on keyed requests. The sessions used by `HttpClient`
  and `fi.kb` uploads return a readable same-origin 301, 302, 303, 307 or 308 to the SDK's redirect handler, which
  checks the next request before sending. These sessions raise `KeyedRedirectRefusedError` for those statuses if
  the redirect cannot be followed, or for another 3xx with a non-empty `Location`.
- When the header check treats a request as keyed solely because a value exceeds the scan limit, a refusal from that
  check starts by naming the limit: 65,536 characters for text or 65,536 bytes for a `bytes` value.
  Keep the value within
  the limit or use an `https://` address.

### Changed: credential resolution and client settings
- 0.8.1 already kept credentials on individual clients. In 0.9.0, reading `_fi_api_key` or `_fi_secret_key`
  on `APIKeyAuth` or a subclass returns `None` and emits `DeprecationWarning`; read them on the instance.
  `APIKeyManager` is a process-wide singleton with shared credentials.
- `fi.Client` and `fi.AsyncClient` (`fi.platform.Client` and `fi.platform.AsyncClient`) take the API key and secret key as
  one pair: both from `api_key=` and `secret_key=`, or, when neither argument is given, both from `FI_API_KEY` and
  `FI_SECRET_KEY`, then from the saved login when it is bound to the base URL in use (`base_url=`, else `FI_BASE_URL`,
  else `https://api.futureagi.com`). One key given without the other, or one key given with the other as an empty
  string, raises `fi.errors.MissingAuthError` before any request, and so does a missing pair; two empty strings count as
  no argument, so the pair comes from the environment or the saved login; a key from the environment does not
  complete a pair the caller started. Breaking: 0.8.1 took an omitted or empty key from the environment and
  raised `ValueError` if a key remained missing. Catch `fi.errors.AuthError` for `MissingAuthError` in 0.9.0.
- 0.8.1 already cached dataset configurations by base URL and keys and built a separate `Dataset` for each lookup.
  In 0.9.0, the `Dataset` name cache separates entries by default and extra headers rather than by the plain-HTTP
  opt-in. The cache stores the configuration, not the client.

### Changed: a key that reaches a request through a header follows the plain-http rules
- 0.8.1 checked the merged headers, session headers and prepared request for named key headers and Basic or Bearer
  authorization. In 0.9.0, `HttpClient` treats `X-Api-Key`, `X-Secret-Key` and `Authorization` as key headers even
  when empty.
  A session header counts even if the call replaces it. The plain-HTTP and proxy rules apply when the check
  finds a key, and the opt-in does not allow plain HTTP to a Future AGI host.
  `HttpClient.request` passes `allow_redirects=False` to the session, with or without credentials, and handles
  same-origin redirects itself. An off-origin 301, 302, 303, 307 or 308 raises `KeyedRedirectRefusedError`. For a
  keyed request, an SDK-built session also refuses other 3xx responses with a non-empty `Location`.
- A plain `requests.Session` passed to `fi.api.auth.HttpClient` sends the request and returns its response, under the same
  routing checks as a `FuturesSession`. A keyed plain-`http://` request that the sending session would route through
  a proxy raises `KeyedProxyRefusedError` before sending. A proxy setting that does not select the request does not
  cause that refusal. 0.8.1 sent the request directly and the call with a plain session then raised `AttributeError`.
- The credential check reads mappings, `httpx.Headers`, lists, tuples and iterators of `(name, value)` pairs.
  0.8.1 already matched key header names case-insensitively, removed surrounding white space, read `_` as `-` and
  accepted `bytes` names.
- For `requests` sessions, 0.8.1 checked the prepared request with session authentication, cookies and `.netrc`
  credentials applied. In 0.9.0, `HttpClient` prepares headers without reading the upload body when `auth` is absent
  or is a plain `(user, password)` tuple of `str` or `bytes`. Auth objects and callables, including `HTTPBasicAuth`,
  `HTTPDigestAuth` and tuple subclasses, count as credentials without being called for the check; the session runs
  authentication when preparing each send attempt. A standard `FuturesSession` that delegates to another session
  uses the sending session's headers, authentication and cookies. The sending session's proxy settings decide the
  route; settings on an outer session that only forwards the call do not. Basic authorization counts as a key
  header. A `Cookie` header containing a cookie named `X-Api-Key` or `X-Secret-Key` makes the request keyed by name,
  regardless of the value. Cookie names are matched without regard to case, ignoring surrounding whitespace and
  treating `_` as `-`. Cookie values are also checked for the environment's keys.
- For response hooks and custom adapters on caller sessions, `HttpClient` checks sends on up to 16 objects with a
  callable `send` along the `session` chain. It starts at the supplied session and stops at the end of the chain,
  at a repeated object, or after the 16th such object. Deeper sends are outside this hook check.
- `fi.api.auth.HttpClient`
  and the clients built on it, the gateway clients, `fi.platform.Client`, `fi.platform.AsyncClient` and the `Prompt`
  class methods take `True` only, as in 0.8.1: any other value given there (`"1"`, `False`, `"yes"`, a number) turns the
  opt-in off whatever `FI_ALLOW_INSECURE_HTTP` says. On every client, `False` opts out whatever the environment says and
  `None` (not given) leaves the decision to `FI_ALLOW_INSECURE_HTTP`. Prefer `https://` for hosts that are not loopback.

### Changed: the 0.8.1 call forms are accepted
- `AgentCC`, `AsyncAgentCC` (and `Gateway`, `AsyncGateway`, which pass it on), `fi.platform.Client` and
  `fi.platform.AsyncClient` accept the keyword `allow_insecure_http`, and so do the `Prompt` class methods
  `list_templates`, `delete_template_by_name`, `get_template_by_name`, `assign_label_to_template_version`,
  `remove_label_from_template_version`, `set_default_version` and `get_template_labels`, each in the position 0.8.1
  gave it. `True` opts that client or call in as `FI_ALLOW_INSECURE_HTTP=1` does; `False` opts out whatever the variable
  says. The opt-in does not extend to a Future AGI host over plain `http://`, to a plain-http request a proxy would
  carry, or to a keyed redirect to another origin: those are refused with it as without it. Copies made with
  `with_options()` keep the setting.
- `fi.api.auth.HttpClient` takes `allow_insecure_http` as its fourth positional argument, as in 0.8.1
  (`HttpClient(base_url, session, default_headers, True)`), and `extra_headers` by keyword only.
- `HttpClient.request` sends query parameters held in `RequestConfig.params` as an iterator or a generator of pairs (set
  on the config after it is built; the `RequestConfig` constructor takes a mapping): they are read once, and the same
  pairs go out on the request and on each retry.
- `HttpClient.request` retries `ConnectionError` and `Timeout` failures, including timeouts while reading the body.
  It does not retry `requests.exceptions.ChunkedEncodingError` from a truncated body, content decoding errors, or
  errors from an unreadable redirect `Location`. In 0.8.1 an unreadable `Location` could also trigger retries, up to
  the configured `retry_attempts` per call (three total attempts by default). A prompt lookup that fell back to a
  second call could send six requests.
- Gateway clients select `base_url=`, `FI_GATEWAY_URL`, `AGENTCC_BASE_URL`, then `FI_GATEWAY_BASE_URL`, in that
  order. When the SDK reads the environment and configured variables disagree, the warning names the variables
  and the selected source without printing their values.
- The gateway `RequestOptions` takes its fields in the 0.8.1 order (`method`, `url`, `body`, `headers`, `files`,
  `timeout`, `max_retries`), and `fi.gateway.resources.audio` and `fi.gateway.resources.chat.completions` expose the
  names 0.8.1 did (`RequestOptions`; for audio also `Transcription`, `Translation`, `build_extra_headers`,
  `collect_agentcc_params` and `merge_session_headers`).

- Caller httpx clients passed to `fi.platform.Client`, `fi.platform.AsyncClient`, `AgentCC` or `AsyncAgentCC`, and
  caller `requests` sessions passed to `HttpClient` or clients built on it, use their library's routing for the
  proxy check. This includes explicit proxies, mounted transports or adapters, and environment proxy settings when
  `trust_env` is enabled. With `trust_env=False`, `HTTP_PROXY` alone does not cause refusal on a direct client or
  session for an otherwise permitted destination.
- For `FuturesSession(session=inner)`, the proxy check uses the route selected by `inner`. A proxy configured only
  on an outer session that forwards the call does not cause refusal, including when the outer session overrides
  `request` to forward it. A send through the outer session itself is checked on its own route. The standard
  `requests` adapter's cached proxy managers do not determine the route; it uses a proxy selected for the request.
- Behaviour change: a caller's `FuturesSession` passed to `fi.api.auth.HttpClient` or a client built on it raises
  `KeyedProxyRefusedError` before sending a keyed plain-HTTP request if the session that sends selects a proxy.
  This includes a proxy selected from the environment with `trust_env` enabled, and a proxy selected by a
  `FuturesSession` that sends through itself. 0.8.1 sent the request directly without using the session's proxy.
  Use a session that routes directly to the destination, or an `https://` address.
- On `fi.platform.Client`, `fi.platform.AsyncClient`, `AgentCC` and `AsyncAgentCC`, a caller transport of exact type
  `httpx.MockTransport`, `httpx.WSGITransport` or `httpx.ASGITransport` answers in process without making a network
  connection or applying the plain-HTTP, opt-in and proxy checks. This includes hostnames with non-ASCII characters.
  Subclasses are checked as custom transports.
- `Prompt.delete_template_by_name` looks up the template on the 0.8.1 route, `model-hub/prompt-labels/get-by-name/`,
  with `name` as a query parameter, then deletes it.
- `fi.platform.Client`, `fi.platform.AsyncClient`, `HttpClient` and `fi.kb` uploads follow 301, 302, 303, 307 and 308
  only to the origin of the request they answer. For the platform clients that origin must also match `base_url`.
  Origins match by scheme, host and port, including an explicit default port. Each hop passes the destination and
  routing checks before sending. An off-origin redirect, including HTTPS to HTTP on the same host, is refused at
  the first hop off the origin with `KeyedRedirectRefusedError`. A 300 or a response without `Location` is not followed.
- The platform clients use `GET` for 303 and for a 301 or 302 after a `POST`. If the method changes, they drop the
  body. `HttpClient` and `fi.kb` uploads use the `requests` rules: 302 or 303 becomes `GET` except for `HEAD`, a 301
  after `POST` becomes `GET`, and 301, 302 and 303 drop the body. The redirect target supplies the query string.
  A sixth consecutive redirect raises `APIConnectionError` on the platform clients or `requests.TooManyRedirects`
  in the `requests` redirect handler. `KnowledgeBase.create_kb` and `KnowledgeBase.update_kb` wrap the latter in
  `SDKException`, as they do `KeyedRedirectRefusedError`.
- `HttpClient` respects a lower `max_redirects` on the session that sends. A followed hop uses the session's cookie
  jar and the authentication headers from the preceding request without rerunning its authentication callable.
  It replays prepared byte or text bodies on 307 and 308, including multipart bytes. The final response includes
  its redirect history, and a `Location` without a fragment carries the preceding request's fragment.
- Behaviour change: `HttpClient` shares the call's retry budget across the original request and redirect hops.
  It retries the failed hop rather than replaying the chain. 0.8.1 could follow an off-origin redirect that passed
  its checks, use the session's redirect limit (30 by default) and retry the chain. Use the final URL when possible.

### Changed: gateway base URLs the SDK cannot send to carry a code
- 0.8.1 already refused keyed plain HTTP when the gateway host was written with a non-ASCII full stop or a backslash.
  In 0.9.0, a refusal for those forms or for a plain-HTTP URL `httpx` cannot parse is an `AgentCCError`, even with
  `FI_ALLOW_INSECURE_HTTP=1`. A non-ASCII host rejected by gateway validation or a URL `httpx` cannot parse gives
  an error that is also an `httpx.InvalidURL`. The plain-transport code applies except when the URL is classified as
  a plain-HTTP Future AGI host, which gets `InsecureHttpRefusedError`. For these refusals, `health_check` reports an
  error status and `check_valid_key` returns `False` without sending; 0.8.1 raised its keyed plain-HTTP refusal.
  With `AgentCC` or `AsyncAgentCC` and a caller client using an exact in-process transport, a non-ASCII host uses
  httpx's ASCII hostname encoding for both HTTP and HTTPS, as in 0.8.1.

### Changed: a credentials URL with user info is refused
- 0.8.1 already rejects a keyed `http://` request with user info in the authority, including loopback.
  `AgentCC` and `AsyncAgentCC` raise `InsecureHttpRefusedError` only for plain `http://` on a Future AGI host.
  For other URLs with user info they raise the plain-transport refusal.
  The messages omit the user and password.
  Pass credentials through key options, not the URL.

### Changed: platform proxy routing
- In 0.8.1, `fi.platform` already uses httpx's environment proxy routing for HTTPS and sends plain HTTP directly.
- For
  loopback HTTPS, `fi.platform.Client` and `fi.platform.AsyncClient` use httpx's environment proxy rules; an
  applicable proxy carries a `CONNECT` tunnel. Proxy URL credentials are sent to the proxy as `Proxy-Authorization`.

### Changed: direct sends over plain HTTP and destination checks
- 0.8.1 sends permitted keyed plain HTTP directly on SDK-built gateway, platform and `fi.api` paths.
  For a permitted
  direct send, `NO_PROXY` does not affect the route. Use an `https://` address if the request needs a proxy.
- The shared Python loopback check recognizes the same hosts as the 0.8.1 plain-HTTP rule: the exact name
  `localhost` (any case), an address in 127.0.0.0/8, or `::1`. A trailing dot, a short or alternate IPv4 spelling,
  or an IPv6 zone identifier does not qualify. Individual URL validators may reject those forms outright. Use
  `localhost`, a canonical loopback IPv4 address, or `[::1]` in a URL.
- Under the shared origin policy, guarded credential-bearing requests can use plain HTTP to loopback. A remote
  destination requires an explicit opt-in and must pass its destination and proxy checks. The opt-in does not apply
  to `futureagi.com` or its subdomains. A percent-encoded host is refused by the shared plain-HTTP URL check even
  with the opt-in. The shared check uses `ConfigurationError` for an origin refusal; gateway clients use
  `AgentCCError`. `health_check` reports an error status and `check_valid_key` returns `False` on a refused origin.
- The shared plain-HTTP check writes one opt-in notice per process to standard error, naming
  `FI_ALLOW_INSECURE_HTTP` and the origin without a path or credential.
- The shared credential URL check refuses plain `http://` text with surrounding whitespace or control characters
  with a `ConfigurationError` instead of sending to a URL normalized by an HTTP library.
- Breaking: 0.7.1 shipped `KeyedProxyRefusedError` on a separate release line. The published 0.8.1 also checks
  adapters for keyed plain HTTP and inspects wrapped `requests` sessions. In 0.9.0, the platform and gateway model
  clients check the transport selected by a supplied httpx client. `HttpClient` checks the sending `requests`
  session's proxy route and adapter, including the inner session of a `FuturesSession` and requests to loopback.
  These callers use the sending library's routing, including environment proxies when `trust_env` is enabled. Other
  callers use the shared environment check where applicable. A route that counts as proxied for an otherwise
  permitted keyed plain-HTTP request raises `KeyedProxyRefusedError` (also a `ConfigurationError`) before sending.
  A plain URL with user info is refused for its user info regardless of proxies. Send with a direct client or let
  the SDK build the transport.
- Breaking: 0.7.1 shipped keyed redirect refusal for `HttpClient` and `fi.kb` uploads on a separate release line.
  Published 0.8.1 follows permitted redirects on `fi.api` paths and same-origin redirects for `fi.platform`.
  In 0.9.0, `fi.platform.Client`, `fi.platform.AsyncClient`, `HttpClient` and `fi.kb` uploads follow the supported
  redirect statuses only on the original origin. The redirect handlers raise `KeyedRedirectRefusedError` for a
  redirect to another origin. `fi.kb` uploads wrap the error in `SDKException`; in 0.8.1 they could follow a
  permitted off-origin redirect. Gateway clients decline all 3xx responses with a subclass of
  `KeyedRedirectRefusedError`.
  `UnexpectedRedirectError` names the same base class, which is not a `requests.RequestException`.
  Refusals report `status_code` and, when `Location` can be read, name the origin of the redirect target
  (`scheme://host:port`, without path, query or user info) in the message and in `target_origin`. When `HttpClient`
  handles the response itself, its refusal also carries `target_host` if `Location` supplies a readable hostname,
  including in a scheme-relative URL. Call the final URL directly: set the base URL to the final address.
- 0.8.1 refuses keyed plain HTTP to hosts written with non-ASCII dots. In 0.9.0, the shared plain-HTTP check does
  not count an address written with an ideographic, fullwidth or halfwidth full stop as loopback. The `fi.platform`
  clients refuse such plain-HTTP base URLs at construction. Gateway clients refuse them on network sends even with
  `FI_ALLOW_INSECURE_HTTP=1`.
  Use ASCII dots for loopback addresses.
- Breaking: the shared credential check refuses plain HTTP to `futureagi.com` and its subdomains even with
  `FI_ALLOW_INSECURE_HTTP=1`. The check uses the normalized connection host. It raises `InsecureHttpRefusedError`
  (also a `ConfigurationError`, available from `fi`, `fi.errors` and `fi.utils.errors`). Gateway clients also use
  this error for a readable Future AGI host in a plain-HTTP base URL with user info. Gateway helpers report their
  failure values instead of raising.
  Use an `https://` address for Future AGI.
- The shared credential URL check refuses an empty host, backslashes in the authority and user info in HTTP
  and HTTPS URLs, including percent-encoded backslashes and brackets in user info. For plain HTTP it also refuses
  an `@` after the authority. The shared check does not count nonstandard IPv4 spellings as loopback; individual
  clients can also reject a URL that their parser cannot read.

### Changed: redirect handling and direct sends by client
- On the platform and gateway model clients, exact `httpx.MockTransport`, `httpx.ASGITransport` and
  `httpx.WSGITransport` answer in process without the plain-HTTP or proxy checks, as in 0.8.1. Subclasses are
  checked as custom transports. For network calls, an exact `HTTPTransport` or `AsyncHTTPTransport` can use a
  direct pool. A wrapper without a pool counts as direct if the SDK finds at least one delegate and every delegate
  counts as direct. The check reads instance attributes and slots, including transports held in containers or by
  embedded httpx clients. An `HTTPTransport` or `AsyncHTTPTransport` subclass with a pool, an uninspectable
  transport, or a transport that would proxy the request triggers `KeyedProxyRefusedError` on an otherwise
  permitted keyed plain-HTTP request, including to loopback. Use an exact `HTTPTransport` or `AsyncHTTPTransport`
  for network calls, or `httpx.MockTransport` or `create_mock_client()` in tests.
- 0.8.1 sends permitted keyed plain HTTP directly for SDK-built gateway clients, `check_valid_key` and `health_check`.
  In 0.9.0, a plain-HTTP `health_check` without a key also goes directly. Neither follows a redirect: `health_check`
  reports `error` for any 3xx response, a `304 Not Modified` included, where 0.8.1 reported `ok`, and `check_valid_key`
  returns `False` for it.
- Remote HTTPS routes retain environment
  proxy settings. The gateway utilities use `httpx.get` or `httpx.post` for remote HTTPS and the gateway's direct
  client for loopback or plain HTTP.
- `health_check` and `check_valid_key` retain `SSL_CERT_FILE` and `SSL_CERT_DIR` when bypassing an environment proxy,
  so loopback HTTPS can use a locally configured CA. The legacy `fi.api` and knowledge-base `requests` paths continue
  to support `.netrc`, as in 0.8.1.
  The httpx gateway
  clients and utilities do not read `.netrc`; pass credentials as arguments or environment variables.
- Gateway clients already declined redirects in 0.8.1, with an `APIStatusError`. In 0.9.0, a 3xx response raises an
  error that is both an `APIConnectionError` and a `KeyedRedirectRefusedError` (`get_error_code()` is
  `KEYED_REDIRECT_REFUSED`, `status_code` is set, and `target_host` is `None`). The message names the origin of the
  target (`scheme://host:port`, also in `target_origin`) and omits the rest of `Location`. Sync, async and streaming
  calls do not follow or retry the redirect; `health_check` reports `error` for a 3xx response. Call the final URL
  directly: set the base URL to the final address.
- `health_check` sends `GET /healthz` and tries `GET /health` only if that returns HTTP 404. In 0.8.1 it sent
  `GET /health` directly.

### Changed: gateway destinations the SDK refuses
- With a caller `http_client` that has an absolute HTTP(S) `base_url`, `AgentCC`, `AsyncAgentCC`, `Gateway` and
  `AsyncGateway` accept a gateway base URL with no scheme (`//host:port`). The request uses the caller client's
  origin and path prefix, rather than the host after `//`. The SDK checks the resulting URL and the caller's
  route before sending. On a network route, plain HTTP to a Future AGI host is refused, other non-loopback hosts
  require opt-in, and plain HTTP through a proxy is refused. Without a caller client with an absolute HTTP(S)
  `base_url`, the SDK raises `AgentCCError` before sending. Supply a full `http://` or `https://` gateway URL.
- `check_valid_key` returns `False` without sending the key to these destinations: plain `http://` to a Future AGI host,
  plain `http://` to a host that is not loopback without `FI_ALLOW_INSECURE_HTTP=1`, or a base URL with user info.
  `health_check` returns the `error` status for the same destinations when it has a gateway key; with no key it sends
  to a plain `http://` host and reports that host's answer, and a base URL with user info gives `error`. Neither raises
  for them.
- A gateway client called with a base URL that httpx cannot read (an octal address such as `0177.0.0.1`, or a host name
  httpx cannot encode) sends nothing, whether or not `FI_ALLOW_INSECURE_HTTP=1` is set. For an `https://` URL whose host httpx
  cannot read it raises httpx's own `httpx.InvalidURL` (a port that cannot be read raises `AgentCCError` first); for an `http://` URL it raises the SDK's refusal, an `AgentCCError` that is also an
  `httpx.InvalidURL` (see gateway base URLs above), so `except httpx.InvalidURL` catches both.
- Breaking: 0.8.1 refuses user info in keyed plain-HTTP URLs. In 0.9.0, gateway clients and helpers refuse a
  base URL with user info on HTTP or HTTPS.
  Remove user info from the base URL and supply credentials through the client's authentication options.
- 0.8.1 refuses keyed plain HTTP to a host written with non-ASCII characters even with the opt-in. In 0.9.0, for a
  plain-HTTP host such as `api.ｆutureagi.com` that httpx cannot encode, `HttpClient` and `fi.kb` report
  `ConfigurationError` without the opt-in. With `FI_ALLOW_INSECURE_HTTP=1`, `HttpClient` reports
  `requests.exceptions.InvalidURL`, `create_kb(...)` wraps that error in `SDKException`, and a lookup in the
  constructor reports the named knowledge base as not found. No request is sent. Write the host in ASCII and use
  `https://`.

### Changed: error codes for refused requests
- Gateway model clients raise `AgentCCError` for destination refusals. The coded refusals expose the same value
  through `.code` and `get_error_code()`. If a supplied `http_client` may proxy an otherwise permitted plain-HTTP
  request, the gateway model clients raise `KeyedProxyRefusedError` instead of `AgentCCError`.
  `KnowledgeBase(kb_name=...)` propagates `ConfigurationError` from the lookup; 0.8.1 already propagated the
  plain-HTTP `ValueError`.
- Gateway model clients and `fi.platform.Client` refuse keyed plain-HTTP requests with an empty host, user info,
  brackets in user info, a backslash in the authority, or an `@` after the authority, even with the opt-in.
  `fi.platform.Client` and `fi.platform.AsyncClient` also check the plain-HTTP base URL at construction for a
  backslash anywhere or an ideographic, fullwidth or halfwidth full stop in the host. They raise
  `InsecureHttpRefusedError` if httpx identifies a Future AGI host, and `ConfigurationError` with the code of the
  plain-transport rule otherwise. Gateway model clients refuse such full stops in a plain-HTTP host on network
  sends. For a plain-HTTP URL with a backslash only in its path that httpx can parse, they raise `AgentCCError` without a
  refusal code for other hosts, and `InsecureHttpRefusedError` for Future AGI hosts.
  With user info and a Future AGI host, the platform clients raise `InsecureHttpRefusedError` over HTTP or HTTPS.
  Gateway model clients use that class over HTTP and the plain-transport code over HTTPS.
  For refused destinations, `health_check` reports `error` and `check_valid_key` returns `False` rather than
  sending a request. A keyless `health_check` can send with an `@` in the path of a plain-HTTP base URL.
- `openai_kwargs()` builds arguments for an OpenAI client you create. The default client reads the proxy
  environment itself. The helper checks the gateway destination first, then raises `KeyedProxyRefusedError` if
  an otherwise permitted plain-HTTP URL, including loopback, is judged to use an environment proxy. Use an
  `https://` URL or a `NO_PROXY` entry that the applicable routers match.

### Changed: dependency floors
- Raise the base dependency minimums to anyio 4.14.2, certifi 2026.10.18,
  idna 3.15, requests 2.33.0 and urllib3 2.8.0 to exclude versions affected
  by published advisories. Retain the anyio <5 upper bound.

### Changed: dataset error compatibility
- SDK-owned `fi.utils.errors.RateLimitError` / `ServerError` also subclass their
  `fi.errors` counterparts, retaining `DatasetError` catches, legacy messages and
  `(message=None, cause=None)` constructors. No `fi.RateLimitError` / `fi.ServerError`
  root aliases are added; the dataset 503 `ServiceUnavailableError` stays as it is.
- Legacy construction has no response metadata: inherited status fields are nominal
  429 / 500 with `payload=None`, not the observed 5xx response. Copy and pickle retain
  the legacy one-message reconstruction; exception causes are not serialized.
- This bridge requires futureagi's own `fi/utils/errors.py`. If an older sibling
  distribution overwrites it, its dataset hierarchy wins; `fi.errors` stays SDK-owned.

### Deprecated: string audio paths
- Bare string audio uploads send literal content by default, as in 0.8.1. The new
  `audio_upload_mode="normalized"` option on `AgentCC` and `AsyncAgentCC` treats bare strings as file paths.
  Its `DeprecationWarning` recommends `pathlib.Path(...)` and announces `TypeError` for bare strings in 1.0.
- In normalized mode, string paths containing NUL, newline or carriage-return characters raise `TypeError` before any file
  read. Paths are opened read-only, and no request is sent if opening fails. Bytes, binary files and tuples with bytes
  content are sent as given; an `os.PathLike` path is read and sent under its file name, and a tuple whose content is an
  `os.PathLike` path is read and sent under the tuple's own file name.

### Changed: agent-learning-kit namespace
- The separate `agent-learning-kit` distribution owns `fi.alk` and its subpackages. Like 0.8.1,
  futureagi ships no `fi/alk/` files.
- If no installed package provides `fi.simulate` or `fi.opt`, the SDK gives an import error pointing to
  `fi.alk.simulate` or `fi.alk.optimize`.
  The SDK does not import or install ALK, and namespace extension supports
  separate install paths.

### Changed: credential isolation
- `APIKeyAuth` already stored credentials on each client instance in 0.8.1. In 0.9.0, reading
  `_fi_api_key` or `_fi_secret_key` from the class or an SDK subclass returns `None` and also emits
  a `DeprecationWarning` that contains neither key. Read those attributes from the client instance.
- `APIKeyManager` shares credentials process-wide and is unsuitable as a per-tenant store;
  credential isolation applies only to `APIKeyAuth` client instances. This release
  emits no deprecation warning for the manager.

### Unsupported legacy helpers
`fi.client.Client.log` retains its signature, validation and
`POST /sdk/api/v1/log/model/` request and emits a `DeprecationWarning`; an HTTP 404
raises `fi.client.LegacyModelLogUnavailableError`, a `requests.HTTPError`.

### Changed: published compatibility
- Bulk annotation and queue response models keep the snake_case names published in 0.7.0 and retained in 0.8.1.
  Version 0.9.0 accepts legacy camelCase input aliases for bulk annotations and 32 queue fields, and adds
  camelCase read/write properties for bulk annotations. Each alias warns once per process. Schemas and
  dictionary and JSON dumps, including nested models and `by_alias=True`, use the published snake_case names.
  Extra-field and exclusion handling follows Pydantic; the aliases apply to response models, not request payloads.
- `EmbeddingResponse` keeps accepting `Usage` instances and defaulting missing completion tokens to zero,
  as in 0.8.1. Version 0.9.0 adds the `EmbeddingUsage` subtype for dictionary inputs and accepts its instances
  without changing the public `Usage` field annotation.

### Changed: dataset payloads
- `Dataset.add_run_prompt` sends `max_tokens`, `temperature`, `presence_penalty`,
  `frequency_penalty` and `top_p` under `config.run_prompt_config`, matching the
  server's readers. Model, messages, output format, concurrency, tools, tool
  choice and response format are direct children of `config`. Explicit zero
  values and supplied empty tools/response formats are retained; omitted
  optional fields stay absent. Public argument names, order, types, defaults,
  validation, column translation and return identity stay the same. The payload
  change is in the 0.9.0 client, not the server or the published 0.6.13 package.

### Changed: published compatibility
- `BulkAnnotationResponse` accepts the 0.6.13 spellings `annotationsCreated`, `annotationsUpdated`,
  `notesCreated`, `succeededCount`, `errorsCount` and `warningsCount` as constructor inputs and read/write
  attributes. Model fields and serialized names use the snake_case spellings from 0.7.0 and 0.8.1.
  Extra fields are ignored.
- Restore all 32 published queue input aliases while preserving snake_case fields
  and `extra='allow'`, including nested and JSON validation:
  - `QueueDetail`: `assignmentStrategy`, `annotationsRequired`,
    `reservationTimeoutMinutes`, `requiresReview`, `createdAt`, `updatedAt`,
    `itemCount`, `completedCount`.
  - `QueueItem`: `sourceType`, `sourceId`, `assignedTo`, `createdAt`.
  - `QueueProgress`: `inProgress`, `progressPct`, `annotatorStats`.
  - `QueueAnalytics`: `annotatorPerformance`, `labelDistribution`, `statusBreakdown`.
  - `QueueAgreement`: `overallAgreement`, `perLabel`, `annotatorPairs`.
  - `Score`: `labelId`, `labelName`, `scoreSource`, `annotatorId`, `annotatorName`,
    `sourceType`, `sourceId`, `createdAt`.
  - `ExportToDatasetResponse`: `datasetId`, `datasetName`, `rowsCreated`.
- Restore `fi.api.auth.DatasetNotFoundError` for 0.6.13 compatibility. As in 0.8.1, `fi.client` exports
  `HttpMethod`, `RequestConfig` and `Routes`, and `AnnotationQueue.list_queues` accepts `page_size=20`.
  Queue and item listing send `page_size` as `limit` and keep the 1-based `page` and the existing defaults.
- Queue `create` displays `OMITTED_LABEL_IDS` in its Python signature instead of an
  object address.

### Changed
- Queue `create` accepts omitted `label_ids`, with one `DeprecationWarning` saying
  that callers must supply them in a future version. `get_or_create_default` uses exactly one legacy scope
  to obtain labels; that lookup can create or restore the default queue even if the
  label check then fails, but the SDK does not scope the new queue. If no single scope or
  no usable labels exist, `fi.queues.DefaultQueueLabelError` (a `ValueError`, also
  exported from `fi`) explains why no truthful default is available. Explicit label
  ids avoid this lookup and warning. The legacy project, dataset and agent-definition
  fields have equal priority for default-label lookup; none scopes the new queue.
- Require Python >=3.10; supported classifiers are 3.10 through 3.13.
- Raise the `anyio` minimum from 4.0 to 4.14.2; retain the `fi/py.typed` marker shipped in 0.8.1.
- The 0.8.1 wheel already includes the `fi.gateway` data-plane client (`AgentCC` and `AsyncAgentCC`).
  The 0.9.0 wheel and source distribution include it and omit tests and bytecode. Raise the
  `typing-extensions` minimum from 4.7 to 4.12.2. Packaging checks do not establish live gateway behavior.
- Platform namespaces are 0.x APIs.

### Deprecated
- The SDK accepts the restored camelCase inputs and exposes the bulk response attributes.
  Prefer the corresponding snake_case field (for example `annotations_created`
  or `created_at`). Using each old alias warns once per process with a
  `DeprecationWarning` naming the new field; canonical-only construction and
  access are silent. When both inputs are present, the canonical value wins.

### Added
- Gateway HTTP-backed chat and text completion streams support `with` and `async with`. Exiting closes
  the response and discards unread chunks, including on early exit or a body exception. A cleanup error
  can take precedence over the body exception. `close()` and `aclose()` are idempotent, as in 0.8.1.
  Closed streams and their existing iterators are exhausted, including buffered SSE and cache-hit JSON;
  re-entering a closed stream does not reopen it. Closing during a pending read attempts to release the
  response without raising a generator-busy error from iterator cleanup. The pending reader may report
  a transport interruption; wait for that reader to finish before iterating again.

### Not in this release

- The Python `fi.simulate` facade is not offered; its import error points to `fi.alk.simulate`.
  The sync and async `fi.platform` clients retain the `simulation` resource shipped in 0.8.1.

## 📄 License

This project is licensed under the MIT License - see the [LICENSE.md](LICENSE.md) file for details.

---

<div align="center">

**[Get Started Now](https://app.futureagi.com) | [View Documentation](https://docs.futureagi.com)**

Made with ❤️ by the Future AGI Team

</div>
