<div align="center">

![Future AGI Logo](Logo.png)

# Future AGI SDK

**The open-source SDK for AI evaluation, observability, and optimization**

[![PyPI version](https://badge.fury.io/py/futureagi.svg)](https://pypi.org/project/futureagi/)
[![Downloads](https://static.pepy.tech/badge/futureagi)](https://pepy.tech/project/futureagi)
[![Python Support](https://img.shields.io/pypi/pyversions/futureagi.svg)](https://pypi.org/project/futureagi/)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)
[![GitHub Stars](https://img.shields.io/github/stars/future-agi/futureagi-sdk?style=social)](https://github.com/future-agi/futureagi-sdk)

[📖 Docs](https://docs.futureagi.com) • [🌐 Website](https://www.futureagi.com) • [💬 Community](https://www.linkedin.com/company/futureagi) • [🎯 Dashboard](https://app.futureagi.com)

</div>

---

## 📖 Table of Contents

- [What is Future AGI?](#-what-is-future-agi)
- [Installation](#-installation)
- [Authentication](#-authentication)
- [Quick Start](#-quick-start)
  - [Dataset Management](#-dataset-management)
  - [Prompt Workbench](#-prompt-workbench)
  - [Knowledge Base (RAG)](#-knowledge-base-rag)
  - [Sandboxes (Python, TypeScript, and CLI)](#-sandboxes-python-typescript-and-cli)
- [Core Use Cases](#-core-use-cases)
- [Why Choose Future AGI?](#-why-choose-future-agi)
- [Supported Integrations](#-supported-integrations)
- [Documentation](#-documentation)
- [Language Support](#-language-support)
- [Support & Community](#-support--community)
- [Contributing](#-contributing)
- [Testimonials](#-testimonials)
- [Roadmap](#-roadmap)
- [Troubleshooting & FAQ](#-troubleshooting--faq)

---

## 🚀 What is Future AGI?

Your agent passed every eval. Then it hallucinated a refund policy that doesn't exist. Future AGI gives you the tools to catch that — datasets, prompt versioning, knowledge bases, evaluations, and guardrails. One SDK, one feedback loop.

```bash
# Get started in 30 seconds
pip install futureagi
export FI_API_KEY="your_key"
export FI_SECRET_KEY="your_secret"
```

**👉 [Get Free API Keys](https://app.futureagi.com/signup) • [View Live Demo](https://docs.futureagi.com) • [Read Quick Start Guide](https://docs.futureagi.com/docs/sdk)**

### ✨ Key Features

- **🎯 Evaluations** — 50+ metrics, LLM-as-judge, and custom rubrics powered by the Critique AI agent
- **⚡ Guardrails** — Real-time safety checks with sub-100ms latency
- **📊 Datasets** — Programmatically create, version, and manage training and test datasets
- **🎨 Prompt Workbench** — Version control, A/B testing, and deployment labels for prompts
- **📚 Knowledge Base** — Document management and retrieval for RAG applications
- **📈 Analytics** — Model performance, token costs, and behavior insights
- **🤖 Simulate** — Test your AI system against realistic scenarios before users hit it
- **🔍 Observability** — OpenTelemetry-native tracing across 50+ frameworks

### Package Status and Migrations

Active packages for Future AGI SDK workflows:

- **Python SDK (`futureagi`):** unified package for platform APIs, datasets, prompts, experiments, sandboxes (`fi.sandbox`), fleet governance (`fi.fleet` / `FleetClient`), gateway access (`fi.gateway`), and the `futureagi-py` command (`futureagi-py sandbox`, `futureagi-py evals`, `futureagi-py experiments`). The command `futureagi` belongs to the [Future AGI CLI](https://www.npmjs.com/package/@future-agi/cli) (`@future-agi/cli` on npm).
- **TypeScript SDK (`@future-agi/sdk`):** unified package for platform APIs, datasets (`ModelTypes`, `Dataset`), prompts, experiments, sandboxes, and telemetry.
- **Agent Learning Kit (`agent-learning-kit` / `@future-agi/agent-learning-kit`):** local agent evaluations (`fi.evals`), optimization, and environment evaluation workflows.

Legacy packages superseded by the packages above:

| Legacy Package | Ecosystem | Status | Replacement |
| --- | --- | --- | --- |
| `ai-evaluation` | PyPI | Retired | `pip install agent-learning-kit` (`fi.evals`) or `pip install futureagi` (hosted eval runs via `futureagi-py evals run`) |
| `@future-agi/ai-evaluation` | npm | Retired | `npm install @future-agi/agent-learning-kit` or `npm install @future-agi/sdk` |
| `agent-opt` | PyPI | Retired | `pip install agent-learning-kit` |
| `agentcc` | PyPI | Deprecated | `pip install futureagi` (`from fi.gateway import Gateway, AgentCC`) |
| `@agentcc/client`, `@agentcc/vercel`, `@agentcc/langchain`, `@agentcc/llamaindex`, `@agentcc/react` | npm | Deprecated | TypeScript gateway client is not shipped in `@future-agi/sdk` yet (for Python, use `fi.gateway` in `futureagi`) |
| `agent-simulate` | PyPI | Retired | `pip install agent-learning-kit` |

Users running `futureagi` `0.5.x` releases should upgrade to `futureagi>=0.8.1` to receive current dependency constraints and evaluation APIs.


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
```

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
kb_client.delete_files_from_kb(file_names=["updates.pdf"])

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

## 🎯 Core Use Cases

| Feature | Use Case | Benefit |
|---------|----------|---------|
| **Datasets** | Store and version training/test data | Reproducible experiments, automated evaluations |
| **Prompt Workbench** | Version control for prompts | A/B testing, deployment management, rollback |
| **Knowledge Base** | Evaluations and synthetic data | Intelligent retrieval, document versioning |
| **Evaluations** | Automated quality checks | No human-in-the-loop, 100% configurable |
| **Protect** | Real-time safety filters | Sub-100ms latency, production-ready |

---

## 🔥 Why Choose Future AGI?

| Feature | Future AGI | Traditional Tools | Other Platforms |
|---------|-----------|-------------------|-----------------|
| **Evaluation Speed** | ⚡ Sub-100ms | 🐌 Seconds-Minutes | 🐢 Minutes-Hours |
| **Human in Loop** | ❌ Fully Automated | ✅ Required | ✅ Often Required |
| **Multimodal Support** | ✅ Text, Image, Audio, Video | ⚠️ Limited | ⚠️ Text Only |
| **Setup Time** | ⏱️ 2 minutes | ⏳ Days-Weeks | ⏳ Hours-Days |
| **Configurability** | 🎯 100% Customizable | 🔒 Fixed Metrics | ⚙️ Some Flexibility |
| **Privacy Options** | 🔐 Cloud + Self-hosted | ☁️ Cloud Only | ☁️ Cloud Only |
| **A/B Testing** | ✅ Built-in | ❌ Manual | ⚠️ Limited |
| **Prompt Versioning** | ✅ Git-like Control | ❌ Not Available | ⚠️ Basic |
| **Real-time Guardrails** | ✅ Production-ready | ❌ Not Available | ⚠️ Experimental |

---

## 🔌 Supported Integrations

Future AGI works seamlessly with your existing AI stack:

**LLM Providers**  
`OpenAI` • `Anthropic` • `Google Gemini` • `Azure OpenAI` • `AWS Bedrock` • `Cohere` • `Mistral` • `Ollama` • `vLLM`

**Frameworks**  
`LangChain` • `LlamaIndex` • `CrewAI` • `AutoGen` • `Haystack` • `Semantic Kernel`

**Vector Databases**  
`Pinecone` • `Weaviate` • `Qdrant` • `Milvus` • `Chroma` • `FAISS`

**Observability**  
`OpenTelemetry` • `Custom Logging` • `Trace Context Propagation`

---

## 📚 Documentation

- **[Complete Documentation](https://docs.futureagi.com/docs/sdk)**
- **[Dataset SDK Guide](https://docs.futureagi.com/docs/dataset/guides/create-a-dataset)**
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

## 🤝 Contributing

We welcome contributions! Here's how to get involved:

- **🐛 Report bugs**: [Open an issue](https://github.com/future-agi/futureagi-sdk/issues)
- **💡 Request features**: [Start a discussion](https://github.com/orgs/future-agi/discussions)
- **🔧 Submit PRs**: Fork, create a feature branch, and submit a pull request
- **📖 Improve docs**: Help us make our documentation better

See [CONTRIBUTING.md](https://github.com/future-agi/futureagi-sdk/blob/main/CONTRIBUTING.md) for detailed guidelines.

---

## 🌟 Testimonials

> "Future AGI cut our evaluation time from days to minutes. The automated critiques are spot-on!"  
> — **AI Engineering Team, Fortune 500 Company**

> "The prompt versioning alone saved us countless headaches. A/B testing is now trivial."  
> — **ML Lead, Healthcare Startup**

> "Sub-100ms guardrails in production. Game changer for our customer-facing AI."  
> — **CTO, E-commerce Platform**

---

## 📊 Roadmap

- [x] Datasets with automated evaluations
- [x] Prompt workbench with versioning
- [x] Knowledge base for RAG
- [x] Real-time guardrails (sub-100ms)
- [x] Multi-language SDK (Python + TypeScript)
- [x] Bulk Annotations for Human in the Loop
- [ ] On-premise deployment toolkit

---

## ❓ Troubleshooting & FAQ

<details>
<summary><strong>Import Error: `ModuleNotFoundError: No module named 'fi'`</strong></summary>

Make sure Future AGI is installed:
```bash
pip install futureagi --upgrade
```
</details>

<details>
<summary><strong>Authentication Error: Invalid API credentials</strong></summary>

1. Check your API keys at [Dashboard](https://app.futureagi.com/dashboard/keys)
2. Ensure environment variables are set correctly:
```bash
[ -n "$FI_API_KEY" ] && echo "FI_API_KEY is set" || echo "FI_API_KEY is not set"
[ -n "$FI_SECRET_KEY" ] && echo "FI_SECRET_KEY is set" || echo "FI_SECRET_KEY is not set"
```
3. Try setting them programmatically in your code
</details>

<details>
<summary><strong>How do I switch between environments (dev/staging/prod)?</strong></summary>

Use prompt labels to manage different deployment environments:
```python
client.assign_label("Development", version="v1")
client.assign_label("Staging", version="v2")
client.assign_label("Production", version="v3")
```
</details>

<details>
<summary><strong>Can I use Future AGI without sending data to the cloud?</strong></summary>

Yes! Future AGI supports self-hosted deployments. Contact us at support@futureagi.com for enterprise on-premise options.
</details>

<details>
<summary><strong>What LLM providers are supported?</strong></summary>

All major providers: OpenAI, Anthropic, Google, Azure, AWS Bedrock, Cohere, Mistral, and open-source models via vLLM/Ollama.
</details>

**Need more help?** Check our [complete FAQ](https://docs.futureagi.com/faq) or [join our community](https://www.linkedin.com/company/futureagi).

---

## 📄 License

This project is licensed under the Apache License 2.0 - see the [LICENSE](LICENSE) file for details.

---

<div align="center">

**Built with ❤️ by the [Future AGI](https://www.futureagi.com/) team and [contributors](https://github.com/future-agi/futureagi-sdk/graphs/contributors).**

If Future AGI helps you ship better AI, a ⭐ helps more teams find us.

[![Star History Chart](https://api.star-history.com/svg?repos=future-agi/futureagi-sdk&type=Date)](https://star-history.com/#future-agi/futureagi-sdk&Date)

[🌐 futureagi.com](https://futureagi.com) · [📖 docs.futureagi.com](https://docs.futureagi.com) · [☁️ app.futureagi.com](https://app.futureagi.com)

</div>
