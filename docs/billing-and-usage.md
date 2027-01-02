# Read Usage and Billing from the SDK

`client.usage` exposes **read-only** access to organization usage analytics, billing summaries, plans, limits, invoices, and the billing ledger (`/usage/v2/*` and `/usage/ledger/v1/*`).

No payment-method mutations, direct charges, refunds, credit grants, or plan upgrades happen through this surface. Starting a subscription or credit top-up always opens a hosted checkout session in the dashboard or billing portal.

## Python

```python
from fi.platform import Client

with Client() as client:
    # Usage v2 analytics and billing summaries
    overview = client.usage.overview(period="2026-06")
    series = client.usage.time_series("ai_credits", period="2026-06")
    by_workspace = client.usage.workspace_breakdown("storage", period="2026-06")
    billing = client.usage.billing_overview()
    limits = client.usage.effective_limits()
    invoices = client.usage.invoices()

    # Billing ledger v1 (organization admin)
    balance = client.usage.balance()
    grouped = client.usage.ledger_usage(period="2026-06", group_by=["product", "dimension"])
    page = client.usage.ledger_entries(period="2026-06", kind=["spend", "usage_debit"], limit=50)
    csv_text = client.usage.ledger_entries(period="2026-06", format="csv")
    ledger_invoices = client.usage.ledger_invoices(limit=25)

    # Workspace-scoped ledger reads (organization admin or workspace admin)
    ws_usage = client.usage.workspace_usage("workspace-uuid", period="2026-06")
    ws_entries = client.usage.workspace_entries("workspace-uuid", period="2026-06", limit=50)
```

All methods are also available as `async` coroutines on `AsyncClient`.

## TypeScript

```ts
import { Client } from "@future-agi/sdk";

const client = new Client();

// Usage v2 analytics and billing summaries
const overview = await client.usage.overview({ period: "2026-06" });
const series = await client.usage.timeSeries("ai_credits", { period: "2026-06" });
const byWorkspace = await client.usage.workspaceBreakdown("storage", { period: "2026-06" });
const billing = await client.usage.billingOverview();
const limits = await client.usage.effectiveLimits();
const invoices = await client.usage.invoices();

// Billing ledger v1 (organization admin)
const balance = await client.usage.balance();
const grouped = await client.usage.ledgerUsage({ period: "2026-06", groupBy: ["product", "dimension"] });
const page = await client.usage.ledgerEntries({ period: "2026-06", kind: ["spend", "usage_debit"], limit: 50 });
const csvText = await client.usage.ledgerEntries({ period: "2026-06", format: "csv" });
const ledgerInvoices = await client.usage.ledgerInvoices({ limit: 25 });

// Workspace-scoped ledger reads (organization admin or workspace admin)
const wsUsage = await client.usage.workspaceUsage("workspace-uuid", { period: "2026-06" });
const wsEntries = await client.usage.workspaceEntries("workspace-uuid", { period: "2026-06", limit: 50 });
```

## Access Control and Error Handling

- **Organization ledger routes** (`/usage/ledger/v1/balance/`, `/entries/`, `/usage/`, `/invoices/`) require Organization Owner or Admin access; non-admin keys receive `PermissionDeniedError` (HTTP `403`).
- **Workspace ledger routes** (`/usage/ledger/v1/workspaces/{workspace_id}/*`) accept Organization Admins and administrators of that workspace; foreign workspaces return `NotFoundError` (HTTP `404`).
- **Deployments without billing routes** (for example, OSS installs without the billing module) raise `UsageEndpointUnavailableError` (or `UsageOverviewUnavailableError` for `overview()`), both of which subclass `NotFoundError`.
