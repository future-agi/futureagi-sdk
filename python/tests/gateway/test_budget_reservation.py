"""Concurrent admission and settlement through the gateway budget helper."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from threading import Barrier, BrokenBarrierError, Event, Thread, current_thread

import httpx
import pytest
import respx

from fi.gateway import ConnectionLostError
from fi.gateway._budget import BudgetManager
from fi.gateway._exceptions import (
    APIConnectionError,
    APITimeoutError,
    AgentCCError,
    AuthenticationError,
    GuardrailWarning,
    InternalServerError,
    RateLimitError,
)


def _assert_no_holds(budget: BudgetManager, cap: float, user: str | None = None) -> None:
    """No hold is left: none in the manager, and the remaining budget is the cap less settled spend."""
    assert not budget._holds
    assert budget.get_remaining_budget(user) == cap - budget.get_current_spend(user)


@pytest.mark.parametrize("user", [None, "alice"], ids=["global-cap", "user-cap"])
def test_only_one_concurrent_request_is_dispatched(user: str | None) -> None:
    budget = BudgetManager(max_budget=10 if user is None else None)
    if user is not None:
        budget.set_user_budget(user, 10)
    entered, finish = Event(), Event()
    dispatched: list[str] = []

    def request(worker: str) -> None:
        hold = budget.reserve(6, user)
        dispatched.append(worker)
        if worker == "A":
            entered.set()
            assert finish.wait(timeout=10), "first dispatch was never released"
        hold.settle(6)

    errors: dict[str, BaseException] = {}

    def run(worker: str) -> None:
        try:
            if worker == "A":
                request(worker)
                assert budget.get_current_spend() == 6
                if user is not None:
                    assert budget.get_current_spend(user) == 6
            else:
                assert entered.wait(timeout=10), "first request did not reach dispatch"
                prefix = "Budget exceeded" if user is None else "User budget exceeded for 'alice'"
                with pytest.raises(AgentCCError, match=prefix):
                    request(worker)
                assert budget.get_current_spend() == 0
        except BaseException as exc:
            errors[worker] = exc
        finally:
            if worker == "B":
                finish.set()

    workers = [Thread(name=name, target=run, args=(name,), daemon=True) for name in ("A", "B")]
    for thread in workers:
        thread.start()
    for thread in workers:
        thread.join(timeout=15)
        assert not thread.is_alive(), f"worker {thread.name} did not finish (possible budget deadlock)"
    for exc in errors.values():
        raise exc
    assert dispatched == ["A"]


def test_reserve_keeps_cap_check_and_hold_atomic(monkeypatch) -> None:
    budget = BudgetManager(max_budget=10)
    checked, go, second_finished = Event(), Event(), Event()
    original_check = budget._check_budget_locked

    def pause_after_first_check(*args, **kwargs):
        original_check(*args, **kwargs)
        if not checked.is_set():
            checked.set()
            assert go.wait(timeout=1), "first check was never released"

    monkeypatch.setattr(budget, "_check_budget_locked", pause_after_first_check)
    holds, errors = [], []

    def reserve(worker):
        try:
            holds.append(budget.reserve(6))
        except BaseException as exc:
            errors.append(exc)
        finally:
            if worker == "B":
                second_finished.set()

    first, second = [Thread(target=reserve, args=(w,), daemon=True) for w in ("A", "B")]
    lock = budget._lock

    # Let B run at A's first unlock after the check. If reserve uses two critical
    # sections, A cannot win the race to reacquire the lock and mask the gap.
    class HandoffLock:
        def __enter__(self):
            return lock.__enter__()

        def __exit__(self, *exc_info):
            lock.__exit__(*exc_info)
            if current_thread() is first and checked.is_set():
                assert second_finished.wait(timeout=2), "second reservation did not finish"

    monkeypatch.setattr(budget, "_lock", HandoffLock())
    first.start()
    try:
        assert checked.wait(timeout=2), "first reservation did not reach its cap check"
        second.start()
        second_finished.wait(timeout=0.2)
    finally:
        go.set()
        first.join(timeout=3)
        if second.ident is not None:
            second.join(timeout=3)
    assert not first.is_alive() and not second.is_alive()
    assert len(holds) == 1, errors
    assert len(errors) == 1 and isinstance(errors[0], AgentCCError), errors
    assert "Budget exceeded" in str(errors[0])


def test_refusal_leaves_neither_scope_partially_reserved() -> None:
    budget = BudgetManager(max_budget=10)
    budget.set_user_budget("alice", 5)
    with pytest.raises(AgentCCError, match="User budget exceeded for 'alice'"):
        budget.reserve(6, "alice")
    assert budget.get_remaining_budget() == 10
    assert budget.get_remaining_budget("alice") == 5

    budget.reserve(8, "bob")
    with pytest.raises(AgentCCError, match="Budget exceeded"):
        budget.reserve(3, "alice")
    assert budget.get_remaining_budget() == 2
    assert budget.get_remaining_budget("alice") == 5


def test_global_cap_counts_holds_across_users() -> None:
    budget = BudgetManager(max_budget=12)
    for user in ("alice", "bob"):
        budget.set_user_budget(user, 10)
        budget.reserve(6, user)
        assert budget.get_remaining_budget(user) == 4
    assert budget.get_remaining_budget() == 0
    with pytest.raises(AgentCCError, match="Budget exceeded"):
        budget.reserve(1, "alice")


@pytest.mark.parametrize("user", [None, "alice"], ids=["global-cap", "user-cap"])
def test_fractional_holds_at_cap_leave_room_for_zero(user: str | None) -> None:
    budget = BudgetManager(max_budget=0.60 if user is None else None)
    if user is not None:
        budget.set_user_budget(user, 0.60)
    budget.update_cost(0.30, user)
    budget.reserve(0.20, user)
    budget.check_budget(0.10, user)
    budget.reserve(0.10, user)
    assert budget.get_remaining_budget(user) == 0.0
    budget.check_budget(0, user)
    budget.reserve(0, user)


@pytest.mark.parametrize("user", [None, "alice"], ids=["global-cap", "user-cap"])
def test_settling_a_hold_at_its_estimate_keeps_an_exact_fill_at_cap(user: str | None) -> None:
    budget = BudgetManager(max_budget=0.60 if user is None else None)
    if user is not None:
        budget.set_user_budget(user, 0.60)
    budget.update_cost(0.30, user)
    first = budget.reserve(0.20, user)
    second = budget.reserve(0.10, user)
    second.settle(0.10)  # settled 0.30 + 0.10 rounds to 0.4; with the 0.20 hold the sum lands just above 0.60
    assert budget.get_remaining_budget(user) == 0.0
    budget.reserve(0, user)
    first.settle(0.20)
    assert budget.get_remaining_budget(user) == 0.0
    budget.check_budget(0, user)


def test_large_cap_does_not_hide_small_overrun() -> None:
    cap = 1e9
    budget = BudgetManager(max_budget=cap)
    budget.reserve(cap).settle(cap)
    with pytest.raises(AgentCCError, match="Budget exceeded"):
        budget.reserve(1e-3)
    assert budget.get_remaining_budget() == 0.0

    # A charge can exceed its estimate; report the resulting deficit.
    budget.reserve(0).settle(1e-3)
    assert budget.get_remaining_budget() == cap - (cap + 1e-3)


def test_overflowing_sum_refuses_reservation_without_changing_hold() -> None:
    budget = BudgetManager(max_budget=1e308)
    budget.reserve(1e308)
    with pytest.raises(AgentCCError, match="non-finite spend"):
        budget.reserve(1e308)
    assert budget.get_remaining_budget() == 0.0


def test_out_of_order_settlement_charges_only_actuals_once() -> None:
    budget = BudgetManager(max_budget=12)
    budget.set_user_budget("alice", 10)
    first = budget.reserve(7, "alice")
    second = budget.reserve(3, "alice")
    second.settle(4)
    assert budget.get_remaining_budget("alice") == -1  # 4 charged, 7 still held
    first.settle(2)
    with pytest.raises(RuntimeError):
        second.settle(8)
    assert budget.get_current_spend() == budget.get_current_spend("alice") == 6
    assert budget.get_remaining_budget() == 6
    assert budget.get_remaining_budget("alice") == 4


def test_release_restores_capacity_and_is_idempotent() -> None:
    budget = BudgetManager(max_budget=10)
    budget.set_user_budget("alice", 10)
    old = budget.reserve(10, "alice")
    old.release()
    new = budget.reserve(10, "alice")
    old.release()
    with pytest.raises(RuntimeError):
        old.settle(1)
    assert budget.get_remaining_budget() == budget.get_remaining_budget("alice") == 0
    new.release()
    assert budget.get_remaining_budget() == budget.get_remaining_budget("alice") == 10


@pytest.mark.parametrize("user", [None, "alice"], ids=["global-cap", "user-cap"])
def test_reserve_refuses_nonfinite_legacy_spend(user: str | None) -> None:
    budget = BudgetManager(max_budget=10 if user is None else None)
    if user is not None:
        budget.set_user_budget(user, 10)
    budget.update_cost(float("nan"), user)
    budget.check_budget(1, user)  # The legacy probe does not validate the ledger.
    prefix = "Budget exceeded" if user is None else "User budget exceeded for 'alice'"
    with pytest.raises(AgentCCError, match=prefix):
        budget.reserve(1, user)


def test_reserve_rejects_empty_user() -> None:
    budget = BudgetManager(max_budget=10)
    with pytest.raises(ValueError):
        budget.reserve(10, "")
    assert budget.get_remaining_budget() == 10


def test_check_budget_sees_holds_but_does_not_reserve() -> None:
    budget = BudgetManager(max_budget=10)
    budget.set_user_budget("alice", 8)
    hold = budget.reserve(6, "alice")
    budget.check_budget(2, "alice")
    budget.check_budget(4)
    with pytest.raises(AgentCCError, match="User budget exceeded for 'alice'"):
        budget.check_budget(3, "alice")
    with pytest.raises(AgentCCError, match="Budget exceeded"):
        budget.check_budget(5)
    assert budget.get_remaining_budget("uncapped") == 4  # falls back to global
    hold.release()
    assert budget.get_remaining_budget() == 10
    assert budget.get_remaining_budget("alice") == 8


@pytest.mark.parametrize("cost", [-1, float("nan"), float("inf"), float("-inf"), "1", None])
def test_invalid_cost_does_not_change_hold_or_spend(cost) -> None:
    budget = BudgetManager(max_budget=10)
    hold = budget.reserve(4)
    with pytest.raises(ValueError):
        budget.reserve(cost)
    with pytest.raises(ValueError):
        hold.settle(cost)
    assert budget.get_current_spend() == 0
    assert budget.get_remaining_budget() == 6
    hold.settle(0)
    assert budget.get_remaining_budget() == 10


@pytest.mark.parametrize("reset", ["user", "global", "rollover"])
def test_hold_survives_spend_reset(reset: str) -> None:
    budget = BudgetManager(max_budget=10, window="1m")
    budget.set_user_budget("alice", 10)
    budget.update_cost(2, "alice")
    hold = budget.reserve(6, "alice")
    if reset == "rollover":
        budget._window_start -= 120
    elif reset == "global":
        budget.reset()
    else:
        budget.reset("alice")
    assert budget.get_remaining_budget("alice") == 4
    assert budget.get_remaining_budget() == (2 if reset == "user" else 4)
    hold.settle(3)
    assert budget.get_current_spend("alice") == 3
    assert budget.get_current_spend() == (5 if reset == "user" else 3)


@pytest.mark.parametrize("user", [None, "alice"], ids=["global-cap", "user-cap"])
def test_ten_thousand_cents_fill_a_100_cap_exactly(user: str | None) -> None:
    budget = BudgetManager(max_budget=100.0 if user is None else None)
    if user is not None:
        budget.set_user_budget(user, 100.0)
    for _ in range(10_000):
        budget.reserve(0.01, user).settle(0.01)
    assert budget.get_remaining_budget(user) == 0.0
    budget.reserve(0, user)
    with pytest.raises(AgentCCError):
        budget.reserve(0.01, user)
    if user is not None:
        assert budget.is_valid_user(user)


@pytest.fixture
def fast_thread_switches():
    """Ask the interpreter to switch threads every microsecond instead of every ~5 ms, so a
    thread can be preempted between the cap check and the hold inside one reserve() call."""
    old = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        yield
    finally:
        sys.setswitchinterval(old)


@pytest.mark.usefixtures("fast_thread_switches")
@pytest.mark.parametrize("user", [None, "alice"], ids=["global-cap", "user-cap"])
def test_twenty_workers_released_together_admit_exactly_five(user: str | None) -> None:
    workers, rounds, cap, estimate = 20, 200, 10.0, 2.0  # the cap holds exactly five estimates
    prefix = "Budget exceeded" if user is None else "User budget exceeded for 'alice'"
    # The main thread is one party of `start` and `done`: it puts a fresh manager in place before
    # each round and checks the round after every worker has settled.
    start = Barrier(workers + 1, timeout=10)
    decided = Barrier(workers, timeout=10)
    done = Barrier(workers + 1, timeout=10)
    barriers = (start, decided, done)
    current: list[BudgetManager] = []
    settled: list[float] = []
    refused: list[AgentCCError] = []
    errors: list[BaseException] = []

    def fresh_budget() -> BudgetManager:
        budget = BudgetManager(max_budget=cap if user is None else None)
        if user is not None:
            budget.set_user_budget(user, cap)
        return budget

    def run(worker: int) -> None:
        try:
            for _ in range(rounds):
                start.wait()
                try:
                    hold = current[0].reserve(estimate, user)
                except AgentCCError as exc:
                    hold = None
                    refused.append(exc)
                # No worker settles until every worker has been admitted or refused, so a charge
                # below the estimate cannot free room for a sixth admission.
                decided.wait()
                if hold is not None:
                    actual = (worker % 5) * 0.5  # 0.0 to 2.0, never above the estimate
                    hold.settle(actual)
                    settled.append(actual)
                done.wait()
        except BrokenBarrierError:
            pass  # another party failed and broke the barriers; that failure is reported instead
        except BaseException as exc:
            errors.append(exc)
            for barrier in barriers:
                barrier.abort()

    threads = [Thread(name=f"worker-{i}", target=run, args=(i,), daemon=True) for i in range(workers)]
    for thread in threads:
        thread.start()
    failure: BaseException | None = None
    try:
        for round_no in range(rounds):
            current[:] = [fresh_budget()]
            settled.clear()
            refused.clear()
            start.wait()
            done.wait()
            budget = current[0]
            assert (len(settled), len(refused)) == (5, 15), f"round {round_no}: admitted {len(settled)}"
            assert all(str(exc).startswith(prefix) for exc in refused), (round_no, refused)
            assert budget.get_current_spend(user) == sum(settled), round_no
            _assert_no_holds(budget, cap, user)
            assert budget.get_remaining_budget(user) == cap - sum(settled), round_no
    except BaseException as exc:
        failure = exc
        for barrier in barriers:
            barrier.abort()
    for thread in threads:
        thread.join(timeout=15)
        assert not thread.is_alive(), f"{thread.name} did not finish (possible budget deadlock)"
    for exc in errors:
        raise exc
    if failure is not None:
        raise failure


class _NotSent(Exception):
    """The request was refused before it was sent, so nothing was charged."""


class _UpstreamError(Exception):
    """The request failed after it may have been charged."""


def _send_with_hold(
    budget: BudgetManager, estimate: float, outcome: float | BaseException, user: str | None = None
) -> None:
    """Reserve, then settle or release as the README recipe does. ``outcome`` is the
    charge the request reports, or the exception it raises."""
    hold = budget.reserve(estimate, user)
    try:
        if isinstance(outcome, BaseException):
            raise outcome
        charge = outcome
    except _NotSent:
        hold.release()
        raise
    except BaseException:  # charge unknown, including on interruption or cancellation
        hold.settle(estimate)
        raise
    else:
        hold.settle(charge)


def test_mixed_settle_release_error_and_cancel_leave_no_hold() -> None:
    cap, user_cap, estimate = 10.0, 6.0, 1.0
    budget = BudgetManager(max_budget=cap)
    budget.set_user_budget("alice", user_cap)
    steps: list[tuple[float | BaseException, float]] = [
        (0.5, 0.5),  # completed, settled at the reported charge
        (_NotSent("refused before sending"), 0.0),  # released
        (_UpstreamError("charge unknown"), estimate),  # settled at the estimate
        (asyncio.CancelledError(), estimate),
        (KeyboardInterrupt(), estimate),
        (3.0, 3.0),  # a charge above the estimate is recorded in full
    ]
    expected = 0.0
    for outcome, charged in steps:
        if isinstance(outcome, BaseException):
            with pytest.raises(type(outcome)):
                _send_with_hold(budget, estimate, outcome, "alice")
        else:
            _send_with_hold(budget, estimate, outcome, "alice")
        expected += charged
        assert budget.get_current_spend() == budget.get_current_spend("alice") == expected, outcome
        _assert_no_holds(budget, cap)
        _assert_no_holds(budget, user_cap, "alice")

    # alice is now over her cap; a refused reservation leaves no hold either.
    with pytest.raises(AgentCCError, match="User budget exceeded for 'alice'"):
        _send_with_hold(budget, estimate, 0.5, "alice")
    assert budget.get_current_spend("alice") == expected == 6.5
    _assert_no_holds(budget, cap)
    _assert_no_holds(budget, user_cap, "alice")
    assert budget.get_remaining_budget("alice") == -0.5
    assert budget.get_remaining_budget() == 3.5


def test_asyncio_tasks_leave_no_hold_after_success_release_error_and_cancel() -> None:
    cap, estimate, tasks_started = 10.0, 1.0, 14  # ten estimates fit; four tasks are refused
    budget = BudgetManager(max_budget=cap)
    settled: list[float] = []

    async def scenario():
        go, all_decided = asyncio.Event(), asyncio.Event()
        admitted: list[asyncio.Task] = []
        refused: list[AgentCCError] = []

        def decided() -> None:
            if len(admitted) + len(refused) == tasks_started:
                all_decided.set()

        async def request() -> str:
            try:
                hold = budget.reserve(estimate)
            except AgentCCError as exc:
                refused.append(exc)
                decided()
                return "refused"
            # Behaviour follows admission order, not creation order.
            kind = ("ok", "not-sent", "error", "cancel")[len(admitted) % 4]
            admitted.append(asyncio.current_task())
            decided()
            try:
                await go.wait()  # in flight, holding the estimate
                if kind == "not-sent":
                    raise _NotSent("refused before sending")
                if kind == "error":
                    raise _UpstreamError("charge unknown")
            except _NotSent:
                hold.release()
                raise
            except BaseException:  # charge unknown, including cancellation
                hold.settle(estimate)
                settled.append(estimate)
                raise
            else:
                hold.settle(0.5)
                settled.append(0.5)
                return kind

        tasks = [asyncio.ensure_future(request()) for _ in range(tasks_started)]
        await asyncio.wait_for(all_decided.wait(), timeout=10)
        assert len(admitted) == 10 and len(refused) == 4
        assert all(str(exc).startswith("Budget exceeded") for exc in refused), refused
        assert budget.get_remaining_budget() == 0.0
        cancelled = admitted[3::4]  # every task in the "cancel" slot, while it is in flight
        for task in cancelled:
            task.cancel()
        go.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=10)
        return admitted, dict(zip(tasks, results))

    admitted, outcomes = asyncio.run(scenario())
    expected_types = {"ok": str, "not-sent": _NotSent, "error": _UpstreamError, "cancel": asyncio.CancelledError}
    for slot, task in enumerate(admitted):
        kind = ("ok", "not-sent", "error", "cancel")[slot % 4]
        assert isinstance(outcomes[task], expected_types[kind]), (slot, outcomes[task])
    assert sorted(result for result in outcomes.values() if isinstance(result, str)) == ["ok"] * 3 + ["refused"] * 4
    # Slots 0, 4, 8 settle 0.5; slots 2, 6 (error) and 3, 7 (cancelled) settle the estimate; 1, 5, 9 release.
    assert sum(settled) == 5.5
    assert budget.get_current_spend() == sum(settled)
    _assert_no_holds(budget, cap)
    budget.reserve(cap - sum(settled)).release()  # the released and settled holds really gave room back


_README = Path(__file__).resolve().parents[2] / "README.md"
_COMPLETION = {
    "id": "chatcmpl-budget",
    "object": "chat.completion",
    "created": 1709000000,
    "model": "gpt-4o-mini",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "Hello!"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
}
_GATEWAY_HEADERS = {"x-agentcc-request-id": "req-budget", "x-agentcc-provider": "openai"}


def _readme_budget_recipe() -> str:
    text = _README.read_text(encoding="utf-8")
    heading = text.find("#### Budgeting for concurrent requests")
    assert heading >= 0, "README budget section not found"
    start = text.find("```python\n", heading)
    end = text.find("\n```", start + 1)
    assert 0 <= start < end, "README budget recipe not found"
    assert "\n#" not in text[heading + 1 : start], "README budget recipe is not in the budget section"
    return text[start + len("```python\n") : end + 1]


@pytest.mark.parametrize(
    ("effect", "raised", "charged"),
    [
        ((200, _COMPLETION, {**_GATEWAY_HEADERS, "x-agentcc-cost": "0.03"}), None, 0.03),
        ((200, _COMPLETION, _GATEWAY_HEADERS), None, "estimate"),
        ((200, _COMPLETION, {**_GATEWAY_HEADERS, "x-agentcc-cost": "n/a"}), None, "estimate"),
        (
            (
                246,
                {**_COMPLETION, "error": {"message": "Sensitive content detected"}},
                {**_GATEWAY_HEADERS, "x-agentcc-cost": "0.02", "x-agentcc-guardrail-action": "warn"},
            ),
            GuardrailWarning,
            0.02,
        ),
        (httpx.ReadTimeout, APITimeoutError, "estimate"),
        (httpx.ConnectError, APIConnectionError, 0.0),
        (httpx.ReadError, ConnectionLostError, "estimate"),
        (httpx.RemoteProtocolError, ConnectionLostError, "estimate"),
        ((401, {"error": {"message": "Invalid key"}}, {}), AuthenticationError, 0.0),
        ((429, {"error": {"message": "Rate limited"}}, {}), RateLimitError, 0.0),
        ((500, {"error": {"message": "Internal error"}}, {}), InternalServerError, "estimate"),
    ],
    ids=[
        "reported-cost",
        "missing-cost",
        "malformed-cost",
        "guardrail-warning",
        "timeout",
        "connect-error",
        "connection-reset",
        "connection-closed",
        "unauthorized",
        "rate-limited",
        "server-error",
    ],
)
def test_readme_budget_recipe_settles_or_releases(monkeypatch, effect, raised, charged) -> None:
    monkeypatch.setenv("FI_GATEWAY_API_KEY", "sk-test")
    monkeypatch.setenv("FI_GATEWAY_URL", "https://gateway.test")
    recipe = compile(_readme_budget_recipe(), str(_README), "exec")
    namespace: dict = {"__name__": "readme_budget_recipe"}
    with respx.mock:
        route = respx.post("https://gateway.test/v1/chat/completions")
        if isinstance(effect, tuple):
            status, body, headers = effect
            route.respond(status, json=body, headers=headers)
        else:
            route.mock(side_effect=effect)  # raised by the transport, as a network failure would be
        if raised is None:
            exec(recipe, namespace)
        else:
            with pytest.raises(raised) as excinfo:
                exec(recipe, namespace)
            if raised is ConnectionLostError:  # raised as the class for the httpx error it stands for
                assert isinstance(excinfo.value, (raised, effect)) and not isinstance(excinfo.value, APIConnectionError)
            else:
                assert type(excinfo.value) is raised
        assert route.call_count == 1  # one attempt per reservation; respx resets the count on exit
    budget = namespace["budget"]
    expected = namespace["estimate"] if charged == "estimate" else charged
    assert budget.get_current_spend() == expected
    _assert_no_holds(budget, budget.max_budget)
