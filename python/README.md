<div align="center">

![Future AGI Logo](https://fi-content.s3.ap-south-1.amazonaws.com/Logo.png)

# Future AGI SDK

**The world's most accurate AI evaluation, observability and optimization platform**

[![PyPI version](https://badge.fury.io/py/futureagi.svg)](https://pypi.org/project/futureagi/)
[![Python Support](https://img.shields.io/pypi/pyversions/futureagi.svg)](https://pypi.org/project/futureagi/)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](https://github.com/future-agi/futureagi-sdk/blob/main/LICENSE)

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

### Virtual Environments and Co-Installation

Use separate virtual environments when installing `futureagi` alongside legacy `agent-learning-kit<=0.3.8` or `ai-evaluation` releases, because older wheels overlapped on `fi/` modules:

```bash
python3 -m venv .venv-sdk
source .venv-sdk/bin/activate
pip install futureagi
```

`futureagi` and `agent-learning-kit` use a PEP 420 `fi` namespace package on current development releases. If you are upgrading an existing shared environment from an older release where both packages were installed together, repair the platform SDK files with:

```bash
pip install --force-reinstall --no-deps futureagi
```

### Python
```bash
pip install futureagi
```

### Skill and agent-context tracing (Python)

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
path-sorted file list, at most 32 per load. `fi.skill.files_read.dropped_count`
counts the newly read files beyond those 32 that are not yet reported; a later
traced read of such a file reports its ordinal. `fi.skill.files_read.unmanaged_count`
counts the distinct paths in one read batch that are outside the published version,
each once per version and evidence level, without the paths. An SDK read of such a
path fails before delivery, so SDK loads do not carry it. A file is marked reported
only when the load span kept its ordinal: on a provider with a low attribute limit,
an ordinal the span dropped is reported by a later read. No file path, name or
content hash is sent; `fi.skill.digest` is the whole version's manifest digest.

`delivered` and `agent_read` loads are recorded only for a verified manifest: one
whose file list hashes to its identity digest. A read whose manifest fails that
check still returns the bytes, but records no `skill.load`, does not add the version
to `fi.skills.*` and does not enrich the current or a later span. Snapshots the SDK
resolves are verified when built, and that result is cached. A manifest passed
directly to `ContextSnapshot` with a file list other than a tuple of `FileMetadata`
is checked on each read, so a
later change to that list cannot be reported under the old digest. A repeated read
of an already reported file is different: it records no new load but still counts
as a verified read for the version lists.

A load means **Loaded**, not that a model followed the instructions. `delivered` means **Given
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
default. The variable ignores case and surrounding spaces: `false`, `0` and `no` also
mean `off`, `true`, `1` and `yes` also mean `on`, and any other value keeps tracing on
and logs one warning. `load_only` records load spans without current-span enrichment, a trace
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

### TypeScript/JavaScript
```bash
npm install @future-agi/sdk
# or
pnpm add @future-agi/sdk
```

**Requirements:** Python > 3.9 (3.10+ recommended) | Node.js >= 18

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

Bearer and Basic values of an `Authorization` header count as keys. A token of another kind, such as `Token ...` for a server of your own, is sent over plain `http://`, with one warning for each host.

```python
from fi.platform import Client
from fi.gateway import Gateway
from fi.datasets import Dataset

client = Client(base_url="http://platform.internal:8000", allow_insecure_http=True)
gw = Gateway(base_url="http://gateway.internal:8080", allow_insecure_http=True)
datasets = Dataset(fi_base_url="http://platform.internal:8000", allow_insecure_http=True)
```

Any other keyed plain-`http://` request is refused before a connection is made, with `ValueError` (`AgentCCError` for `fi.gateway`) whose `.code` is `"insecure_http_origin"`. `0.0.0.0`, `::ffff:127.0.0.1`, `localhost.localdomain`, names under `.localhost` and `host.docker.internal` are not loopback for this rule and need the opt-in. The opt-in does not unlock a host written with userinfo, non-ASCII characters, `%`, a trailing dot, or an IPv4 address in a short, whole-number, hex, octal or zero-padded form. `health_check`, `check_valid_key` and `ProviderAPIKeyClient` read the opt-in from `FI_ALLOW_INSECURE_HTTP` only.

The clients of a self-hosted server, `FleetClient` and `FutureAGIClient` with a `platform_token` (and their async versions), also send the key over plain `http://` to a private host, with one warning for each host: an address in `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16` or `fc00::/7`, a name without a dot, a name that ends in `.internal`, `.home.arpa` or `.svc.cluster.local`, or a cluster name such as `console.team.svc`. Any other host over plain `http://` needs the opt-in, also a cluster name in the short form `console.team`. These clients keep using the proxy settings of the environment or of the `http_client` you pass in.

A keyed plain-`http://` request goes directly to the host and not through `HTTP_PROXY`, `ALL_PROXY`, a session `proxies` setting or an `httpx` proxy. When you pass your own `httpx` client as `http_client` to `fi.platform` or `fi.gateway`, the transport it selects for the URL (from its `proxy=`, its `mounts`, and the environment proxies it read under `trust_env`) must go through no proxy; otherwise the request is refused with the same error. A transport counts as going through no proxy only when its connection pool is exactly `httpcore.ConnectionPool` or `httpcore.AsyncConnectionPool` with httpcore's own network backend; any other pool or backend is treated as one that may use a proxy. `https://` requests use your proxy settings as configured. These rules apply to the `fi` package in this distribution; see the [changelog](https://github.com/future-agi/futureagi-sdk/blob/main/python/CHANGELOG.md) for the full list.

A keyed request does not follow a redirect to another origin (scheme, host or port). The clients built on `requests` (such as `Dataset`, `Prompt` and `KnowledgeBase`) make two exceptions: with the opt-in they follow one from `http://` to `https://` on the same host name, and they always follow one between `localhost`, `127.0.0.1` and `::1`. In all other cases, use the address the server redirects to as the base URL. A request that creates, changes or deletes something follows a redirect from `http://` to `https://` only with status 307 or 308, or 301 for a deletion without data, because the others do not pass it on as it was sent.

---

## 🎯 Quick Start

### 📊 Dataset Management

Create and manage datasets with built-in evaluations:

```python
from fi.datasets import Dataset
from fi.datasets.types import (
    Cell, Column, DatasetConfig, DataTypeChoices,
    ModelTypes, Row, SourceChoices,
)

columns = [
    Column(name="user_query", data_type=DataTypeChoices.TEXT, source=SourceChoices.OTHERS),
    Column(name="ai_response", data_type=DataTypeChoices.TEXT, source=SourceChoices.OTHERS),
    Column(name="quality_score", data_type=DataTypeChoices.INTEGER, source=SourceChoices.OTHERS),
]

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

# Create the dataset with its rows, or use the one that is there, so that the script can run again
config = DatasetConfig(name="qa_dataset", model_type=ModelTypes.GENERATIVE_LLM)
dataset = Dataset(dataset_config=config)
if not dataset.dataset_config.id:
    dataset = dataset.create()
    dataset = dataset.add_columns(columns=columns)
    dataset = dataset.add_rows(rows=rows)

# The results of an evaluation are a column with its name
if not dataset.get_column_id("factual_accuracy"):
    dataset.add_evaluation(
        name="factual_accuracy",
        eval_template="is_factually_consistent",
        model="turing_flash",
        required_keys_to_column_names={
            "input": "user_query",
            "output": "ai_response",
            "context": "user_query",
        },
        run=True,
    )

print("✓ Dataset ready with automated evaluations")
```

`turing_flash` is a Future AGI Turing model. A self-hosted deployment without Turing models refuses it, so pass a model your deployment provides instead.

### 🎨 Prompt Workbench

Version control and A/B test your prompts:

```python
from fi.prompt import Prompt, PromptTemplate, ModelConfig

# Create a versioned prompt template
template = PromptTemplate(
    name="customer_support",
    messages=[
        {"role": "system", "content": "You are a helpful customer support agent."},
        {"role": "user", "content": "Help {{customer_name}} with {{issue_type}}."},
    ],
    variable_names={"customer_name": ["Alice"], "issue_type": ["billing"]},
    model_configuration=ModelConfig(model_name="gpt-4o-mini", temperature=0.7),
)

# Create and version the template
client = Prompt(template)
client.create()  # Create v1
client.commit_current_version("Initial version", set_default=True)

# Create a second committed version for A/B testing
client.template.messages = [
    {"role": "system", "content": "You are a concise, empathetic customer support agent."},
    {"role": "user", "content": "Help {{customer_name}} resolve {{issue_type}}."},
]
client.create_new_version()  # Open v2 as a draft with the new messages
client.commit_current_version("Concise variant")

# Create labels explicitly and assign them to committed versions
client.create_label("variant-a")
client.create_label("variant-b")
client.assign_label("Production", version="v1")
client.assign_label("variant-a", version="v1")
client.assign_label("variant-b", version="v2")

# Compile with variables
compiled = client.compile(customer_name="Bob", issue_type="refund")
print(compiled)
# [{'role': 'system', 'content': 'You are a concise, empathetic customer support agent.'}, {'role': 'user', 'content': 'Help Bob resolve refund.'}]
```

When the server already has a prompt with this name, `Prompt(template)` keeps the messages and model settings in your code and logs a warning; `client.open()` loads the server's prompt in their place. `Prompt(PromptTemplate(name="customer_support"))`, with only a name, loads it at once.

**A/B Testing Example:**

Install the optional provider client with `pip install openai`; the base
`futureagi` installation does not include it. Set `OPENAI_API_KEY` to your
OpenAI API key, separately from `FI_API_KEY` and `FI_SECRET_KEY`.

```python
import os
import random
from openai import OpenAI
from fi.prompt import Prompt

# Fetch the labeled variants created above
variant_a = Prompt.get_template_by_name("customer_support", label="variant-a")
variant_b = Prompt.get_template_by_name("customer_support", label="variant-b")

# Randomly select and compile
selected = random.choice([variant_a, variant_b])
compiled = selected.compile(customer_name="Alice", issue_type="refund")

# Send to your LLM provider
openai = OpenAI(api_key=os.environ["OPENAI_API_KEY"])
response = openai.chat.completions.create(model="gpt-4o-mini", messages=compiled)
print(f"Using variant: {selected.template.name}")
print(f"Response: {response.choices[0].message.content}")
```

**Fetching by name, fallbacks and caching (Python SDK):**

This section describes `fi.prompt.Prompt.get_template_by_name` in the Python SDK (the `futureagi` package).

`Prompt.get_template_by_name(name)` with no `version` or `label` fetches the version labelled `production`. When no version of the template has that label, the server chooses: the default version, else the newest committed one, else the newest draft. One warning per prompt name says which version is used. An uncommitted draft can change at any time, so commit and label the version your application should use, or ask for one:

```python
from fi.prompt import Prompt, PromptTemplate

# The version labelled "production", else the server's choice with a warning.
prompt = Prompt.get_template_by_name("customer_support")

# Choose the version for every caller, or for this call.
Prompt.assign_label_to_template_version(
    template_name="customer_support", version="v1", label="production"
)
prompt = Prompt.get_template_by_name("customer_support", version="v1")

# Raise TemplateNotFound when no version is labelled "production".
prompt = Prompt.get_template_by_name("customer_support", allow_default_fallback=False)

# Use your own template when the server has no such template, or not the label or version you ask for.
# A warning is logged, and the fallback is not cached, so the next call asks the server again.
prompt = Prompt.get_template_by_name(
    "customer_support",
    fallback=PromptTemplate(
        name="customer_support",
        messages=[{"role": "system", "content": "You are a helpful customer support agent."}],
    ),
)
```

A `version` or `label` that you ask for and that does not exist raises `TemplateNotFound`. Only an answer that the template, label or version does not exist (`TemplateNotFound` or HTTP 404) leads to `fallback` or to the server's choice. A denial (401/403), any other bad request, a server error or a network failure is raised instead.

Fetched templates are cached in the process, per name, version or label, and caller (API keys, base URL and plain `http://` opt-in), for 5 minutes by default. `ttl_sec` sets how long the template a call fetches (in the foreground or in the background) stays fresh; it does not change entries other calls stored. It takes a number of seconds from 0 to 86400 (one day); a negative, NaN, infinite or larger value raises `ValueError`:

```python
prompt = Prompt.get_template_by_name("customer_support", label="production", ttl_sec=60)
```

- Within the TTL, a call is answered from the cache without a request.
- After the TTL, the next call fetches the template again and returns the result.
- When that fetch gets no answer (network failure, timeout, 429 or 5xx), the call returns the cached copy, however old it is, and logs a warning.
- Every other error of that fetch is raised. An answer that the keys are refused (401/403) or that the template, label or version is gone also drops the cached copy.
- With `refresh_in_background=True`, a call during one more TTL does not wait for that fetch: it returns the cached copy at once and fetches the template again in the background, for the calls after it. When that background fetch is refused, rejected as a bad request, or answered that the template, label or version is gone, the cached copy is dropped and the next call fetches and raises the error. A call made later than that, or in a process without a background worker (for example one forked after `fi.prompt` was imported), fetches the template itself.
- With `ttl_sec=0`, that call neither uses nor stores a cached copy: it always fetches in the foreground, never returns a copy another call cached (fresh or stale, even when its fetch gets no answer), and stores nothing. It still drops the cached copy when the server refuses the template or answers that it is gone.
- A background fetch that finishes after another call dropped the cached copy (for example because the server answered that the template is gone), or after another call stored a template it fetched itself, does not store its result.
- Each call returns a template of its own: a deep copy of the cached template (fresh, served while it is fetched again, or returned when a fetch gets no answer) or of your `fallback`, and a template a call fetches is cached as a deep copy. Changing the returned `prompt.template`, down to its messages and metadata, or through the `Prompt`'s methods, does not change the cached template or what other calls in the process get.

A label moved to another version (a promotion or a rollback) therefore reaches a process when the TTL of the cached copy is over: with the default TTL, after 5 minutes at the latest. With `refresh_in_background=True` it takes up to twice the TTL. The one exception is a call whose fetch gets no answer, which returns the cached copy.

### 📚 Knowledge Base (RAG)

Manage documents for retrieval-augmented generation. Supply existing local files
in the supported formats: PDF, DOCX, TXT, RTF or Markdown (`.md`). The example expects
`manual.pdf`, `faq.txt`, `guide.docx` and `updates.pdf` in the current directory. It
deletes the example knowledge base at the end.

```python
import time
from fi.kb import KnowledgeBase

# Initialize client
kb_client = KnowledgeBase(
    fi_api_key="your_api_key",
    fi_secret_key="your_secret_key"
)

# Create a knowledge base with documents
kb = kb_client.create_kb(
    name="product_docs",
    file_paths=["manual.pdf", "faq.txt", "guide.docx"]
)

print(f"✓ Knowledge base created: {kb.kb.name}")
print(f"  Files uploaded: {len(kb.kb.files)}")

# The platform reads the files now. It takes no update before it has finished.
for _ in range(60):
    status = KnowledgeBase(
        kb_name="product_docs",
        fi_api_key="your_api_key",
        fi_secret_key="your_secret_key"
    ).kb.status
    if status == "Completed":
        break
    time.sleep(5)
print(f"  Status: {status}")

# Update with more files
updated_kb = kb_client.update_kb(
    kb_name=kb.kb.name,
    file_paths=["updates.pdf"]
)

# Delete specific files
kb_client.delete_files_from_kb(file_names=["faq.txt"], kb_name=kb.kb.name)

# Clean up
kb_client.delete_kb(kb_ids=[kb.kb.id])
```

### 🧪 Sandboxes (Python, TypeScript, and CLI)

Create isolated sandboxes and run commands via Python (`fi.sandbox` / `FutureAGIClient`), TypeScript (`@future-agi/sdk`), or the `futureagi-py sandbox` CLI. `FI_API_KEY` and `FI_SECRET_KEY` must be a personal API key, which you create in the app under Build > Keys:

```python
import os
from fi import FutureAGIClient
from fi.sandbox import Sandbox, AsyncSandbox

client = FutureAGIClient(
    api_key=os.environ["FI_API_KEY"],
    secret_key=os.environ["FI_SECRET_KEY"],
)
with client.sandboxes.create(body={"name": "hello"}) as sbx:
    res = sbx.commands.run("python3 -c 'print(6 * 7)'")
    print(res.stdout)
```

A command that fails does not raise. It succeeded only when `res.exit_code == 0`. A command that was killed, for example because memory ran out, has either `exit_code` 137 or no exit code (`None`) with `signal` set, such as `SIGKILL`. `exit_code == 0` is false in both cases. `timeout_seconds=` sets how long a command may run, in whole seconds; `res.timed_out` says that the service stopped it at its limit.

In async code, `AsyncSandbox.create(...)` can be awaited or used directly as an async context manager; leaving the `async with` block deletes the sandbox (pass `auto_delete=False` to keep it) and closes the client it opened. Without `client=...`, `AsyncSandbox` reads `FI_API_KEY`, `FI_SECRET_KEY` and `FI_BASE_URL` from the environment:

```python
import asyncio
from fi.sandbox import AsyncSandbox

async def main():
    async with AsyncSandbox.create() as sbx:
        res = await sbx.commands.run("python3 -c 'print(6 * 7)'")
        print(res.stdout)

    sbx = await AsyncSandbox.create(env={"GREETING": "hello"})  # awaiting works too
    async with sbx:
        print((await sbx.exec("echo $GREETING")).stdout)

asyncio.run(main())
```

A sandbox gets the server's default template, unless you pass `template=` or `image=`. `Sandbox.templates()`, or `futureagi-py sandbox templates`, lists the templates and sizes the server has.

```typescript
import { FutureAGIClient, Sandbox } from "@future-agi/sdk";

const client = new FutureAGIClient({
  apiKey: process.env.FI_API_KEY,
  secretKey: process.env.FI_SECRET_KEY,
});
const sbx = await client.sandboxes.create({ body: { name: "hello" } });
const res = await sbx.commands.run("node -e 'console.log(6 * 7)'");
console.log(res.stdout);
await sbx.delete();
```

```bash
futureagi-py sandbox --help
```

Sandbox requests go to `platform_base_url`, or to `/omega/api` under `base_url`. Without either argument the address comes from the environment: `FI_PLATFORM_BASE_URL`, then `OMEGA_BASE_URL`, then `/omega/api` under `FI_BASE_URL`. `Sandbox`, `AsyncSandbox` and the command line use the same rule. A client that you pass as `client=` is used as it is.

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

- With `stream=True` every chunk has a choice. The last one also has the `usage` and `agentcc_metadata["cost"]`; after the loop they are on `stream.usage` and `stream.agentcc.cost`. With `stream_options={"include_usage": True}` they come in one more chunk, without choices, as from OpenAI.
- `AsyncGateway` is the async version (`async with AsyncGateway() as gw: ...`).
- Cache and time limit of a request: pass `config=fi.gateway.GatewayConfig(...)`. For chat completions it also takes fallbacks, gateway retries and mirroring (not with `stream=True`), for example `GatewayConfig(fallback=FallbackConfig(targets=[FallbackTarget("gpt-4o-mini")]))`; these need gateway v1.68.0 or later. Each retry and each mirrored request is one more paid model call, and the client's own `max_retries` repeats the gateway's. Load balancing, conditional routing and guardrail policies are set on the key or organization.
- A request that a guardrail blocks raises `GuardrailBlockedError`, which is also a `PermissionDeniedError`. An answer that a guardrail blocks raises it too, but with `stream=True` the call has already returned: reading the stream then raises a `StreamError` with the reason in its text. A check that only warns lets the reply through: `reply.agentcc.guardrail_action` is `"warn"` and `reply.agentcc.guardrails_triggered` names the checks.
- The gateway uses its own virtual keys (`sk-agentcc-*`), not `FI_API_KEY`/`FI_SECRET_KEY`. `AGENTCC_API_KEY` and `AGENTCC_BASE_URL` still work, and the URL may end in `/v1` or not.
- Code written for `agentcc` keeps working by changing the import: `from fi.gateway import AgentCC`.
- Managing gateways (keys, providers, request logs, analytics) is a platform API: `fi.Client().gateway`.

#### Retry a stream only when dispatch is ruled out

Python streaming calls make one automatic attempt, even with `max_retries` set.
A connection-establishment or connection-pool failure before send raises
`APIConnectionError` (including `APITimeoutError`) with
`error.request_not_sent is True`. The same typed evidence is available
on sync and async non-streaming connection errors after their retry budget is
exhausted. `False` means there is no pre-send proof, not that dispatch occurred.
A connection that is lost after the request went out raises `ConnectionLostError`.
It is not an `APIConnectionError`, because the gateway may have run the request.

If your application wants one additional attempt, catch only the stream-opening
error and require the boolean `True`, not a message or a timeout class alone:

```python
from fi.gateway import APIConnectionError, Gateway

client = Gateway(max_retries=0)

def open_stream(**params):
    try:
        return client.chat.completions.create(**params, stream=True)
    except APIConnectionError as error:
        if error.request_not_sent is not True:
            raise
    # At most one caller-managed retry; a second failure propagates.
    return client.chat.completions.create(**params, stream=True)

with open_stream(
    model="your-model", messages=[{"role": "user", "content": "Hello"}],
) as stream:
    for chunk in stream:
        print(chunk.choices[0].delta.content or "", end="")
```

For `AsyncGateway`, apply the same check around
`await client.chat.completions.create(..., stream=True)` and consume the stream
with `async with` / `async for` outside the retry block. Never restart a stream
because iteration failed, or retry without pre-send proof until you have checked
the original outcome. Dispatch evidence is not a billing receipt.

#### Budgeting for concurrent requests

Share one `BudgetManager` across workers and reserve before sending each request. Release only if you know the request was not charged. A guardrail warning means the request completed; a timeout leaves the charge unknown. Choose a conservative estimate for missing or invalid costs. Settlement records the full reported charge even if it exceeds the estimate.

```python
from math import isfinite

from fi.gateway import (
    APIConnectionError, APITimeoutError, AuthenticationError, BudgetManager,
    Gateway, GuardrailWarning, RateLimitError,
)

gw = Gateway(max_retries=0)  # one attempt per reservation
budget = BudgetManager(max_budget=10.0)  # shared across requests
estimate = 0.05

def charge(raw):
    try:
        cost = float(raw)
    except (TypeError, ValueError):  # missing or malformed cost
        return estimate
    return cost if isfinite(cost) and cost >= 0 else estimate

hold = budget.reserve(estimate)
try:
    reply = gw.chat.completions.create(model="gpt-4o-mini", messages=[{"role": "user", "content": "Hello"}])
except GuardrailWarning as warning:
    hold.settle(charge(warning.response.headers.get("x-agentcc-cost")))
    raise
except APITimeoutError:  # a connection error, but the request may have been sent
    hold.settle(estimate)
    raise
except (APIConnectionError, AuthenticationError, RateLimitError):  # not sent or refused by the gateway
    hold.release()
    raise
except BaseException:  # charge unknown, including on interruption or cancellation
    hold.settle(estimate)
    raise
else:
    hold.settle(charge(reply.agentcc.cost if reply.agentcc is not None else None))
```

### 🛸 Fleet (Omega agents)

`fi.fleet` creates, runs and schedules agents on an Omega console or agent server that you or your company run. The address of the Future AGI platform does not work with `fi.fleet` yet, and `FI_API_KEY` and `FI_BASE_URL` are not used for it. Set these two, also for `Client().fleet`:

| Variable | Omega console | Omega agent server |
|---|---|---|
| `OMEGA_CONSOLE_URL` | the address you open the console with, without a path | the address of the server, such as `http://127.0.0.1:4100` |
| `OMEGA_API_KEY` | the operator key: the `OMEGA_OS_API_KEY` the console was started with. Ask the person who runs it. If people sign in to the console, use a key of your own, see below | the token of the server; in the Docker stack `docker compose exec omega-server cat /data/serve-token` shows it |

The operator key may do everything on the console, so keep it on a server and out of code. This creates an agent on a console, asks it something and prints the answer:

```python
from fi.fleet import FleetClient

fleet = FleetClient()  # reads OMEGA_CONSOLE_URL and OMEGA_API_KEY

fleet.create(
    "triage",
    purpose="Triage of new issues",
    markdown="Label each issue as bug, feature or question.",
)
fleet.deploy("triage")

run = fleet.invoke("triage", "The app crashes when I open the settings.")
print(run.status, run.output)
```

`run.is_waiting` is true when the agent asks for an approval: `fleet.approvals()` lists what waits, and `approve(id)` or `reject(id, reason=...)` decides. A name can be used once: `create` with the name of an agent that is there, or was deleted, raises `FleetConflictError`. To remove the agent, stop it first:

```python
fleet.undeploy("triage")
fleet.delete("triage")
```

**A console where people sign in.** Make a key of your own on its page Organization > API Keys, with the scopes `runs:read` and `runs:write`, and set it as `OMEGA_API_KEY`. Use `mode="workspace"`: the agents belong to your workspace, are described with `purpose` and `responsibilities`, and are called by their `id`, not by their name. What the operator key creates is not shown to people who are signed in.

```python
from fi.fleet import FleetClient

team = FleetClient(mode="workspace")
agent = team.create(
    "Triage",
    purpose="Triage of new issues",
    responsibilities=["Label each issue as bug, feature or question"],
)
run = team.invoke(agent.id, "The app crashes when I open the settings.")
print(run.status, run.output)

team.delete(agent.id)
```

**An agent server** takes its agents from your project: `fleet.list()` names them, `invoke` runs them, and `create` is refused.

`AsyncFleetClient` has the same methods for `await`.

A schedule gives the default agent a prompt again and again:

```python
schedule = fleet.schedules.create("Label the issues of today.", "weekdays")
print(schedule.id, schedule.cadence)
```

`fleet.schedules.delete(schedule.id)` removes it.

| `cadence` | Runs |
|---|---|
| `"hourly"` | at the start of each hour |
| `"daily"`, `"weekdays"`, `"weekly"`, `"monthly"` | at 09:00 UTC: each day, Monday to Friday, on Monday, on the first of the month |
| `"15m"`, `"every 6h"`, `"1d"` | each time after this many minutes, hours or days, at least one minute |
| `"30 8 * * 1-5"` | a cron line with five fields, in UTC; days are numbers, 0 is Sunday |
| `{"kind": "cron", "expr": "30 8 * * 1-5", "tz": "Europe/Berlin"}` | the same in a time zone |

An agent server takes only the cron line; `agent_id` names the entry, without it the first one runs.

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

- **[Complete Documentation](https://docs.futureagi.com/docs/sdk)**
- **[Dataset SDK Guide](https://docs.futureagi.com/docs/dataset/guides/create-a-dataset)**
- **[Scoring with Code Evaluators, and its Known Limits](https://github.com/future-agi/futureagi-sdk/blob/main/docs/evaluations.md)**
- **[Prompt Workbench Guide](https://docs.futureagi.com/docs/prompt/reference/sdk-api)**
- **[Knowledge Base Guide](https://docs.futureagi.com/docs/knowledge-base)**
- **[API Reference](https://docs.futureagi.com)**
- **[Changelog](https://github.com/future-agi/futureagi-sdk/releases)**

---

## 🤝 Language Support

| Language | Package | Status |
|----------|---------|--------|
| **Python** | `futureagi` | ✅ Full Support |
| **TypeScript/JavaScript** | `@future-agi/sdk` | ✅ Full Support |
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

## Target Service & Credentials

| Surface | Target Service | Credentials |
|---|---|---|
| Datasets, Experiments & Evaluations (`fi.datasets`, `fi.platform`, `futureagi-py evals`) | Future AGI platform (`FI_BASE_URL`) | Workspace API key pair (`FI_API_KEY`, `FI_SECRET_KEY`) |
| Sandboxes (`fi.sandbox`, `futureagi-py sandbox`) | Future AGI platform (`FI_BASE_URL`) | Personal API key pair (`FI_API_KEY`, `FI_SECRET_KEY`) |

Sandboxes need a personal API key, which you create in the app under Build > Keys. With full access, which is the default, it works for every row of this table. The key `system_org_key` that is already listed there is the key of the organization and does not work for sandboxes. Only owners and admins see this page.

Sandboxes refuse the default key of the organization with the error `403 omega_key_not_admitted`, and the key of a viewer with `403 omega_viewer_not_admitted`.

Platform dataset experiments, evaluations, and sandboxes always run against the Future AGI platform using your key pair. They are separate from Omega local score comparison and Omega server runtime commands.

---

## 📄 License

This project is licensed under the Apache License 2.0 - see the [LICENSE](https://github.com/future-agi/futureagi-sdk/blob/main/LICENSE) file for details.

---

<div align="center">

**[Get Started Now](https://app.futureagi.com) | [View Documentation](https://docs.futureagi.com)**

Made with ❤️ by the Future AGI Team

</div>

## Package Status & Legacy Migrations

Older standalone Python packages have been retired or consolidated into `futureagi` and `agent-learning-kit`. Users on `futureagi 0.5.x` should upgrade to `futureagi>=0.8.1` for updated security and dependency floors.

| Legacy Package | Status | Replacement |
| --- | --- | --- |
| `ai-evaluation` | Retired | `pip install agent-learning-kit` (`fi.evals`) or `pip install futureagi` |
| `agent-opt` | Retired (archived) | `pip install agent-learning-kit` |
| `agent-simulate` | Retired (archived) | `pip install agent-learning-kit` |
| `agentcc` | Deprecated (archived) | `pip install futureagi` (`from fi.gateway import Gateway, AgentCC`) |
