"""Boundary cases for sync and async page collection."""

import asyncio

import pytest
from fi.platform import AsyncPager, FutureAGIError, SyncPager, _pagination


@pytest.fixture(params=[SyncPager, AsyncPager], ids=["sync", "async"])
def collect(request, monkeypatch):
    monkeypatch.setattr(_pagination, "MAX_PAGES", 2)
    spec = {"first_page": 1, "items": "results", "next": "next"}

    def to_list(page_count, limit=None):
        pages = {
            n: {"results": [n], "next": str(n + 1) if n < page_count else None}
            for n in range(1, page_count + 1)
        }
        if request.param is SyncPager:
            return SyncPager(pages.__getitem__, spec, int).to_list(limit)

        async def fetch(page):
            return pages[page]

        return asyncio.run(AsyncPager(fetch, spec, int).to_list(limit))

    return to_list


def test_more_pages_at_cap_raises_truncation_error(collect):
    with pytest.raises(FutureAGIError, match="Pagination truncated after 2 pages"):
        collect(3)


def test_terminal_page_at_cap_returns_all_items(collect):
    assert collect(2) == [1, 2]


def test_item_limit_met_at_cap_returns_requested_items(collect):
    assert collect(3, limit=2) == [1, 2]
