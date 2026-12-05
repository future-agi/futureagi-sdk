"""Concurrent admission and settlement through the gateway budget helper."""

from __future__ import annotations

from threading import Event, Thread, current_thread

import pytest

from fi.gateway._budget import BudgetManager
from fi.gateway._exceptions import AgentCCError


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
