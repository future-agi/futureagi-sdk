"""Hand-written additions to `client.usage`.

Scaffolded once by sdkgen/generate.py and never overwritten: methods added here survive
regeneration. The generated methods live in `fi.platform.resources.base`.

Every method in this module is strictly read-only (`GET`):
- Usage v2 analytics: `overview`, `time_series`, `workspace_breakdown`
- Billing v2 reads: `billing_overview`, `plans_and_addons`, `pricing_catalog`,
  `effective_limits`, `budgets`, `invoices`, `get_invoice`
- Billing ledger v1 reads: `balance`, `ledger_usage`, `ledger_entries`,
  `ledger_invoices`, `workspace_usage`, `workspace_entries`
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Dict, Literal, TypedDict
from urllib.parse import quote

from .. import models
from .._errors import NotFoundError
from .._transport import NOT_GIVEN, NotGiven, RequestOptions
from .base import AsyncUsageResource, UsageResource

_VALID_FORMATS = frozenset({"json", "csv"})
_DOT_SEGMENTS = frozenset({".", "..", "%2e", "%2e%2e", ".%2e", "%2e."})


class UsageEndpointUnavailableError(NotFoundError):
    """The deployment does not provide the requested billing or usage endpoint."""


class UsageOverviewUnavailableError(UsageEndpointUnavailableError):
    """The deployment does not provide the usage overview endpoint."""


_UNAVAILABLE_MESSAGE = (
    "This deployment does not provide the usage overview endpoint "
    "(GET /usage/v2/usage-overview/)."
)


class BillingBalanceRemaining(TypedDict, total=False):
    promotional_micros: int
    commit_micros: int
    purchased_micros: int


class BillingGatewayBalance(TypedDict, total=False):
    state: str
    granted_total_micros: int | None
    granted_version: int | None
    spent_micros: int | None
    held_micros: int | None
    available_micros: int | None


class BillingAutoTopup(TypedDict, total=False):
    enabled: bool
    threshold_micros: int | None
    amount_micros: int | None
    daily_count_cap: int | None
    daily_amount_cap_micros: int | None
    disabled_reason: str | None


class BillingBalance(TypedDict, total=False):
    org_id: str
    as_of: str
    currency: str
    billing_channel: str
    funding: str
    billing_path: str
    cutover_at: str | None
    balance_micros: int
    debt_micros: int
    remaining: BillingBalanceRemaining
    promotional_expiring: list[dict[str, Any]]
    refusing: bool
    gateway: BillingGatewayBalance
    low_balance_threshold_micros: int | None
    auto_topup: BillingAutoTopup


class BillingEntriesPage(TypedDict, total=False):
    items: list[dict[str, Any]]
    next_cursor: str | None


class BillingUsageReport(TypedDict, total=False):
    period: str
    rows: list[dict[str, Any]]
    totals: dict[str, Any]


class BillingInvoicesPage(TypedDict, total=False):
    items: list[dict[str, Any]]
    next_cursor: str | None


def _require_non_empty(value: str, label: str) -> str:
    text = str(value).strip()
    if not text:
        raise ValueError(f"{label} is required")
    return text


def _seg(value: str, label: str) -> str:
    text = _require_non_empty(value, label)
    if text.lower() in _DOT_SEGMENTS:
        raise ValueError(f"{label} cannot be a dot path segment ({text!r})")
    return quote(text, safe="")


def _csv_param(value: str | Sequence[str] | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        return text or None
    parts = [s for item in value if (s := str(item).strip())]
    return ",".join(parts) if parts else None


def _validate_format(value: str | None) -> Literal["json", "csv"] | None:
    if value is None:
        return None
    normalized = str(value).strip().lower()
    if normalized not in _VALID_FORMATS:
        raise ValueError("format must be 'json' or 'csv'")
    return "csv" if normalized == "csv" else "json"


def _validate_limit(value: int | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("limit must be a positive integer")
    return value


def _clean_query(
    values: Mapping[str, Any],
    extra: Mapping[str, Any] | None = None,
) -> Dict[str, Any] | None:
    out: Dict[str, Any] = {k: v for k, v in values.items() if v is not None}
    if extra:
        out.update(extra)
    return out or None


def _entries_query(
    *,
    from_: str | None = None,
    to: str | None = None,
    period: str | None = None,
    kind: str | Sequence[str] | None = None,
    product: str | None = None,
    dimension: str | None = None,
    funding: str | None = None,
    agent_id: str | None = None,
    api_key_id: str | None = None,
    purpose: str | None = None,
    cursor: str | None = None,
    limit: int | None = None,
    format: str | None = None,
    extra_query: Mapping[str, Any] | None = None,
) -> tuple[Dict[str, Any] | None, str]:
    fmt = _validate_format(format)
    query = _clean_query(
        {
            "from": from_,
            "to": to,
            "period": period,
            "kind": _csv_param(kind),
            "product": product,
            "dimension": dimension,
            "funding": funding,
            "agent_id": agent_id,
            "api_key_id": api_key_id,
            "purpose": purpose,
            "cursor": cursor,
            "limit": _validate_limit(limit),
            "format": fmt,
        },
        extra_query,
    )
    return query, "text" if fmt == "csv" else "json"


def _ledger_usage_query(
    *,
    period: str | None = None,
    group_by: str | Sequence[str] | None = None,
    product: str | None = None,
    format: str | None = None,
    extra_query: Mapping[str, Any] | None = None,
) -> tuple[Dict[str, Any] | None, str]:
    fmt = _validate_format(format)
    query = _clean_query(
        {
            "period": period,
            "group_by": _csv_param(group_by),
            "product": product,
            "format": fmt,
        },
        extra_query,
    )
    return query, "text" if fmt == "csv" else "json"


def _is_missing_route(exc: NotFoundError) -> bool:
    """Whether the server has no such route: it answers with a page or with nothing, or its JSON names no reason."""
    return isinstance(exc.body, str) or str(exc).strip(" .").lower() in ("404", "404 http 404", "404 not found")


def _unavailable(path: str, exc: NotFoundError) -> UsageEndpointUnavailableError:
    return UsageEndpointUnavailableError(
        f"This deployment does not provide the requested billing/usage endpoint (GET {path}).",
        response=exc.response,
        body=exc.body,
    )


class Usage(UsageResource):
    """`client.usage`: read-only usage analytics, billing summaries, and billing ledger queries."""

    def overview(
        self,
        *,
        period: str | None | NotGiven = NOT_GIVEN,
        period_end: str | None | NotGiven = NOT_GIVEN,
        workspace_id: str | None | NotGiven = NOT_GIVEN,
        extra_query: dict[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> models.UsageOverviewResult:
        """Return usage, or identify a deployment without GET /usage/v2/usage-overview/.

        ``workspace_id`` is only for servers before release 1.68.0. Newer ones answer it with a ``BadRequestError``,
        because this report is for the whole organization: use ``workspace_breakdown`` there."""
        try:
            return super().overview(
                period=period,
                period_end=period_end,
                extra_query={"workspace_id": workspace_id, **(extra_query or {})},
                options=options,
            )
        except NotFoundError as exc:
            if not _is_missing_route(exc):
                raise
            raise UsageOverviewUnavailableError(
                _UNAVAILABLE_MESSAGE,
                response=exc.response,
                body=exc.body,
            ) from exc

    def _get_optional(
        self,
        path: str,
        *,
        query: Dict[str, Any] | None = None,
        unwrap: str | None = "result",
        decode: str = "json",
        options: RequestOptions | None = None,
    ) -> Any:
        try:
            return self._t.raw("GET", path, query=query, unwrap=unwrap, decode=decode, options=options)
        except NotFoundError as exc:
            if not _is_missing_route(exc):
                raise
            raise _unavailable(path, exc) from exc

    def time_series(
        self,
        dimension: str,
        *,
        period: str | None = None,
        period_end: str | None = None,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """Return daily or monthly usage time-series for a dimension."""
        query = _clean_query(
            {
                "dimension": _require_non_empty(dimension, "dimension"),
                "period": period,
                "period_end": period_end,
            },
            extra_query,
        )
        return self._get_optional("/usage/v2/usage-time-series/", query=query, options=options)

    def workspace_breakdown(
        self,
        dimension: str,
        *,
        period: str | None = None,
        period_end: str | None = None,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """Return per-workspace usage breakdown for a dimension."""
        query = _clean_query(
            {
                "dimension": _require_non_empty(dimension, "dimension"),
                "period": period,
                "period_end": period_end,
            },
            extra_query,
        )
        return self._get_optional("/usage/v2/usage-workspace-breakdown/", query=query, options=options)

    def billing_overview(
        self,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """Return the current billing period cost breakdown for the organization."""
        return self._get_optional(
            "/usage/v2/billing-overview/",
            query=dict(extra_query) if extra_query else None,
            options=options,
        )

    def plans_and_addons(
        self,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """Return available plans, add-ons, and current subscription details."""
        return self._get_optional(
            "/usage/v2/plans-and-addons/",
            query=dict(extra_query) if extra_query else None,
            options=options,
        )

    def pricing_catalog(
        self,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """Return the public pricing catalog (plans, add-ons, credit policy)."""
        return self._get_optional(
            "/usage/v2/pricing-catalog/",
            query=dict(extra_query) if extra_query else None,
            options=options,
        )

    def effective_limits(
        self,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """Return effective plan limits, entitlements, and wallet status."""
        return self._get_optional(
            "/usage/v2/effective-limits/",
            query=dict(extra_query) if extra_query else None,
            options=options,
        )

    def budgets(
        self,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """List configured usage budgets for the organization."""
        return self._get_optional(
            "/usage/v2/budgets/",
            query=dict(extra_query) if extra_query else None,
            options=options,
        )

    def invoices(
        self,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """List organization invoices (read-only)."""
        return self._get_optional(
            "/usage/v2/invoices/",
            query=dict(extra_query) if extra_query else None,
            options=options,
        )

    def get_invoice(
        self,
        invoice_id: str,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """Fetch one invoice's details and line items."""
        return self._t.raw(
            "GET",
            f"/usage/v2/invoices/{_seg(invoice_id, 'invoice_id')}/",
            query=dict(extra_query) if extra_query else None,
            unwrap="result",
            options=options,
        )

    def balance(
        self,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> BillingBalance:
        """Return the organization's billing ledger balance, funding buckets, and gateway state."""
        return self._get_optional(
            "/usage/ledger/v1/balance/",
            query=dict(extra_query) if extra_query else None,
            unwrap=None,
            options=options,
        )

    def ledger_usage(
        self,
        *,
        period: str | None = None,
        group_by: str | Sequence[str] | None = None,
        product: str | None = None,
        format: Literal["json", "csv"] | None = None,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> BillingUsageReport | str:
        """Return grouped billing-ledger usage for a UTC period (JSON dict or CSV text)."""
        query, decode = _ledger_usage_query(
            period=period,
            group_by=group_by,
            product=product,
            format=format,
            extra_query=extra_query,
        )
        return self._get_optional(
            "/usage/ledger/v1/usage/",
            query=query,
            unwrap=None,
            decode=decode,
            options=options,
        )

    def ledger_entries(
        self,
        *,
        from_: str | None = None,
        to: str | None = None,
        period: str | None = None,
        kind: str | Sequence[str] | None = None,
        product: str | None = None,
        dimension: str | None = None,
        funding: str | None = None,
        agent_id: str | None = None,
        api_key_id: str | None = None,
        purpose: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
        format: Literal["json", "csv"] | None = None,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> BillingEntriesPage | str:
        """List organization billing-ledger entries (cursor-paginated JSON or CSV text)."""
        query, decode = _entries_query(
            from_=from_,
            to=to,
            period=period,
            kind=kind,
            product=product,
            dimension=dimension,
            funding=funding,
            agent_id=agent_id,
            api_key_id=api_key_id,
            purpose=purpose,
            cursor=cursor,
            limit=limit,
            format=format,
            extra_query=extra_query,
        )
        return self._get_optional(
            "/usage/ledger/v1/entries/",
            query=query,
            unwrap=None,
            decode=decode,
            options=options,
        )

    def ledger_invoices(
        self,
        *,
        cursor: str | None = None,
        limit: int | None = None,
        kind: str | Sequence[str] | None = None,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> BillingInvoicesPage:
        """List billing-ledger invoices (cursor-paginated JSON, no payment-provider calls)."""
        query = _clean_query(
            {
                "cursor": cursor,
                "limit": _validate_limit(limit),
                "kind": _csv_param(kind),
            },
            extra_query,
        )
        return self._get_optional(
            "/usage/ledger/v1/invoices/",
            query=query,
            unwrap=None,
            options=options,
        )

    def workspace_usage(
        self,
        workspace_id: str,
        *,
        period: str | None = None,
        group_by: str | Sequence[str] | None = None,
        product: str | None = None,
        format: Literal["json", "csv"] | None = None,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> BillingUsageReport | str:
        """Return grouped billing-ledger usage scoped to one workspace (JSON or CSV)."""
        query, decode = _ledger_usage_query(
            period=period,
            group_by=group_by,
            product=product,
            format=format,
            extra_query=extra_query,
        )
        return self._t.raw(
            "GET",
            f"/usage/ledger/v1/workspaces/{_seg(workspace_id, 'workspace_id')}/usage/",
            query=query,
            unwrap=None,
            decode=decode,
            options=options,
        )

    def workspace_entries(
        self,
        workspace_id: str,
        *,
        from_: str | None = None,
        to: str | None = None,
        period: str | None = None,
        kind: str | Sequence[str] | None = None,
        product: str | None = None,
        dimension: str | None = None,
        funding: str | None = None,
        agent_id: str | None = None,
        api_key_id: str | None = None,
        purpose: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
        format: Literal["json", "csv"] | None = None,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> BillingEntriesPage | str:
        """List billing-ledger entries scoped to one workspace (JSON or CSV)."""
        query, decode = _entries_query(
            from_=from_,
            to=to,
            period=period,
            kind=kind,
            product=product,
            dimension=dimension,
            funding=funding,
            agent_id=agent_id,
            api_key_id=api_key_id,
            purpose=purpose,
            cursor=cursor,
            limit=limit,
            format=format,
            extra_query=extra_query,
        )
        return self._t.raw(
            "GET",
            f"/usage/ledger/v1/workspaces/{_seg(workspace_id, 'workspace_id')}/entries/",
            query=query,
            unwrap=None,
            decode=decode,
            options=options,
        )


class AsyncUsage(AsyncUsageResource):
    """`client.usage` for `AsyncClient`: the same read-only methods as `Usage`, awaited."""

    async def overview(
        self,
        *,
        period: str | None | NotGiven = NOT_GIVEN,
        period_end: str | None | NotGiven = NOT_GIVEN,
        workspace_id: str | None | NotGiven = NOT_GIVEN,
        extra_query: dict[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> models.UsageOverviewResult:
        """Return usage, or identify a deployment without GET /usage/v2/usage-overview/.

        ``workspace_id`` is only for servers before release 1.68.0. Newer ones answer it with a ``BadRequestError``,
        because this report is for the whole organization: use ``workspace_breakdown`` there."""
        try:
            return await super().overview(
                period=period,
                period_end=period_end,
                extra_query={"workspace_id": workspace_id, **(extra_query or {})},
                options=options,
            )
        except NotFoundError as exc:
            if not _is_missing_route(exc):
                raise
            raise UsageOverviewUnavailableError(
                _UNAVAILABLE_MESSAGE,
                response=exc.response,
                body=exc.body,
            ) from exc

    async def _get_optional(
        self,
        path: str,
        *,
        query: Dict[str, Any] | None = None,
        unwrap: str | None = "result",
        decode: str = "json",
        options: RequestOptions | None = None,
    ) -> Any:
        try:
            return await self._t.raw("GET", path, query=query, unwrap=unwrap, decode=decode, options=options)
        except NotFoundError as exc:
            if not _is_missing_route(exc):
                raise
            raise _unavailable(path, exc) from exc

    async def time_series(
        self,
        dimension: str,
        *,
        period: str | None = None,
        period_end: str | None = None,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """Return daily or monthly usage time-series for a dimension."""
        query = _clean_query(
            {
                "dimension": _require_non_empty(dimension, "dimension"),
                "period": period,
                "period_end": period_end,
            },
            extra_query,
        )
        return await self._get_optional("/usage/v2/usage-time-series/", query=query, options=options)

    async def workspace_breakdown(
        self,
        dimension: str,
        *,
        period: str | None = None,
        period_end: str | None = None,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """Return per-workspace usage breakdown for a dimension."""
        query = _clean_query(
            {
                "dimension": _require_non_empty(dimension, "dimension"),
                "period": period,
                "period_end": period_end,
            },
            extra_query,
        )
        return await self._get_optional("/usage/v2/usage-workspace-breakdown/", query=query, options=options)

    async def billing_overview(
        self,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """Return the current billing period cost breakdown for the organization."""
        return await self._get_optional(
            "/usage/v2/billing-overview/",
            query=dict(extra_query) if extra_query else None,
            options=options,
        )

    async def plans_and_addons(
        self,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """Return available plans, add-ons, and current subscription details."""
        return await self._get_optional(
            "/usage/v2/plans-and-addons/",
            query=dict(extra_query) if extra_query else None,
            options=options,
        )

    async def pricing_catalog(
        self,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """Return the public pricing catalog (plans, add-ons, credit policy)."""
        return await self._get_optional(
            "/usage/v2/pricing-catalog/",
            query=dict(extra_query) if extra_query else None,
            options=options,
        )

    async def effective_limits(
        self,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """Return effective plan limits, entitlements, and wallet status."""
        return await self._get_optional(
            "/usage/v2/effective-limits/",
            query=dict(extra_query) if extra_query else None,
            options=options,
        )

    async def budgets(
        self,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """List configured usage budgets for the organization."""
        return await self._get_optional(
            "/usage/v2/budgets/",
            query=dict(extra_query) if extra_query else None,
            options=options,
        )

    async def invoices(
        self,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """List organization invoices (read-only)."""
        return await self._get_optional(
            "/usage/v2/invoices/",
            query=dict(extra_query) if extra_query else None,
            options=options,
        )

    async def get_invoice(
        self,
        invoice_id: str,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> Dict[str, Any]:
        """Fetch one invoice's details and line items."""
        return await self._t.raw(
            "GET",
            f"/usage/v2/invoices/{_seg(invoice_id, 'invoice_id')}/",
            query=dict(extra_query) if extra_query else None,
            unwrap="result",
            options=options,
        )

    async def balance(
        self,
        *,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> BillingBalance:
        """Return the organization's billing ledger balance, funding buckets, and gateway state."""
        return await self._get_optional(
            "/usage/ledger/v1/balance/",
            query=dict(extra_query) if extra_query else None,
            unwrap=None,
            options=options,
        )

    async def ledger_usage(
        self,
        *,
        period: str | None = None,
        group_by: str | Sequence[str] | None = None,
        product: str | None = None,
        format: Literal["json", "csv"] | None = None,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> BillingUsageReport | str:
        """Return grouped billing-ledger usage for a UTC period (JSON dict or CSV text)."""
        query, decode = _ledger_usage_query(
            period=period,
            group_by=group_by,
            product=product,
            format=format,
            extra_query=extra_query,
        )
        return await self._get_optional(
            "/usage/ledger/v1/usage/",
            query=query,
            unwrap=None,
            decode=decode,
            options=options,
        )

    async def ledger_entries(
        self,
        *,
        from_: str | None = None,
        to: str | None = None,
        period: str | None = None,
        kind: str | Sequence[str] | None = None,
        product: str | None = None,
        dimension: str | None = None,
        funding: str | None = None,
        agent_id: str | None = None,
        api_key_id: str | None = None,
        purpose: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
        format: Literal["json", "csv"] | None = None,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> BillingEntriesPage | str:
        """List organization billing-ledger entries (cursor-paginated JSON or CSV text)."""
        query, decode = _entries_query(
            from_=from_,
            to=to,
            period=period,
            kind=kind,
            product=product,
            dimension=dimension,
            funding=funding,
            agent_id=agent_id,
            api_key_id=api_key_id,
            purpose=purpose,
            cursor=cursor,
            limit=limit,
            format=format,
            extra_query=extra_query,
        )
        return await self._get_optional(
            "/usage/ledger/v1/entries/",
            query=query,
            unwrap=None,
            decode=decode,
            options=options,
        )

    async def ledger_invoices(
        self,
        *,
        cursor: str | None = None,
        limit: int | None = None,
        kind: str | Sequence[str] | None = None,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> BillingInvoicesPage:
        """List billing-ledger invoices (cursor-paginated JSON, no payment-provider calls)."""
        query = _clean_query(
            {
                "cursor": cursor,
                "limit": _validate_limit(limit),
                "kind": _csv_param(kind),
            },
            extra_query,
        )
        return await self._get_optional(
            "/usage/ledger/v1/invoices/",
            query=query,
            unwrap=None,
            options=options,
        )

    async def workspace_usage(
        self,
        workspace_id: str,
        *,
        period: str | None = None,
        group_by: str | Sequence[str] | None = None,
        product: str | None = None,
        format: Literal["json", "csv"] | None = None,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> BillingUsageReport | str:
        """Return grouped billing-ledger usage scoped to one workspace (JSON or CSV)."""
        query, decode = _ledger_usage_query(
            period=period,
            group_by=group_by,
            product=product,
            format=format,
            extra_query=extra_query,
        )
        return await self._t.raw(
            "GET",
            f"/usage/ledger/v1/workspaces/{_seg(workspace_id, 'workspace_id')}/usage/",
            query=query,
            unwrap=None,
            decode=decode,
            options=options,
        )

    async def workspace_entries(
        self,
        workspace_id: str,
        *,
        from_: str | None = None,
        to: str | None = None,
        period: str | None = None,
        kind: str | Sequence[str] | None = None,
        product: str | None = None,
        dimension: str | None = None,
        funding: str | None = None,
        agent_id: str | None = None,
        api_key_id: str | None = None,
        purpose: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
        format: Literal["json", "csv"] | None = None,
        extra_query: Mapping[str, Any] | None = None,
        options: RequestOptions | None = None,
    ) -> BillingEntriesPage | str:
        """List billing-ledger entries scoped to one workspace (JSON or CSV)."""
        query, decode = _entries_query(
            from_=from_,
            to=to,
            period=period,
            kind=kind,
            product=product,
            dimension=dimension,
            funding=funding,
            agent_id=agent_id,
            api_key_id=api_key_id,
            purpose=purpose,
            cursor=cursor,
            limit=limit,
            format=format,
            extra_query=extra_query,
        )
        return await self._t.raw(
            "GET",
            f"/usage/ledger/v1/workspaces/{_seg(workspace_id, 'workspace_id')}/entries/",
            query=query,
            unwrap=None,
            decode=decode,
            options=options,
        )
