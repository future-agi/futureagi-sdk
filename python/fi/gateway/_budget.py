"""Per-user and global budget management."""

from __future__ import annotations

import math
import re
import threading
import time
from dataclasses import dataclass, field

_WINDOW_PATTERN = re.compile(r"^(\d+)([mhdwM])$")


def _exceeds_cap(spend: float, cap: float) -> bool:
    """Return True when *spend* exceeds *cap* beyond floating-point rounding noise."""
    return spend > cap and not math.isclose(spend, cap, rel_tol=1e-9, abs_tol=1e-12)

_WINDOW_UNIT_SECONDS: dict[str, float] = {
    "m": 60.0,
    "h": 3600.0,
    "d": 86400.0,
    "w": 604800.0,
    "M": 2592000.0,  # 30 days
}


def _validated_cost(cost: float) -> float:
    try:
        if not isinstance(cost, bool) and math.isfinite(cost) and cost >= 0:
            return float(cost)
    except (OverflowError, TypeError):
        pass
    raise ValueError("Cost must be a finite non-negative number")


def _rounding_tolerance(cap: float, spend: float) -> float:
    scale = max(abs(cap), abs(spend), 1.0)
    # Infinite spend is not a rounding error, even though ulp(inf) is inf.
    return 8 * math.ulp(scale) if math.isfinite(scale) else 0.0


def _over_cap(projected: float, cap: float) -> bool:
    """Allow a few ulps for fractional charges that sum to the cap."""
    return projected - cap > _rounding_tolerance(cap, projected)


def _remaining(cap: float, committed: float) -> float:
    remaining = cap - committed
    if cap == committed or abs(remaining) <= _rounding_tolerance(cap, committed):
        return 0.0
    return remaining


class BudgetReservation:
    """A hold on one manager's budget for a single request."""

    def __init__(self, manager: BudgetManager) -> None:
        self._manager = manager

    def settle(self, actual_cost: float) -> None:
        """Replace the hold with the actual charge. May only be done once."""
        manager = self._manager
        with manager._lock:
            if self not in manager._holds:
                raise RuntimeError("Budget reservation is no longer active")
            cost = _validated_cost(actual_cost)
            manager._maybe_reset_window()
            user, _ = manager._holds[self]
            manager._record_cost_locked(cost, user)
            del manager._holds[self]

    def release(self) -> None:
        """Drop the hold without recording spend. Safe to call more than once."""
        with self._manager._lock:
            self._manager._holds.pop(self, None)


@dataclass
class BudgetManager:
    """Per-user and global budget management.

    Reserve an estimate before dispatch, then settle the actual charge or release
    the hold if no charge was incurred. Share the manager across workers. The
    check_budget/update_cost pair is advisory, not safe for concurrent admission.

    Usage::

        from math import isfinite

        from fi.gateway import (
            APIConnectionError, APITimeoutError, AuthenticationError, BudgetManager,
            Gateway, GuardrailWarning, RateLimitError,
        )

        gw = Gateway(max_retries=0)  # one attempt per reservation
        budget = BudgetManager(max_budget=10.0, window="1h")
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
        except GuardrailWarning as warning:  # completed request
            hold.settle(charge(warning.response.headers.get("x-agentcc-cost")))
            raise
        except APITimeoutError:  # may have been sent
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
    """

    max_budget: float | None = None
    window: str | None = None
    _current_spend: float = field(default=0.0, init=False)
    _user_budgets: dict[str, float] = field(default_factory=dict, init=False)
    _user_spend: dict[str, float] = field(default_factory=dict, init=False)
    # Neumaier compensation for the settled ledgers, so many small charges (10,000 x $0.01) still add up exactly.
    _spend_comp: float = field(default=0.0, init=False)
    _user_comp: dict[str, float] = field(default_factory=dict, init=False)
    _holds: dict[BudgetReservation, tuple[str | None, float]] = field(
        default_factory=dict, init=False, repr=False
    )
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)
    _window_start: float = field(default=0.0, init=False)

    def __post_init__(self) -> None:
        self._window_start = time.time()

    @staticmethod
    def _parse_window(window: str) -> float:
        """Convert a duration string (e.g. '1m', '5m', '1h', '1d', '1w', '1M') to seconds."""
        match = _WINDOW_PATTERN.match(window)
        if not match:
            raise ValueError(
                f"Invalid window format: {window!r}. "
                "Expected format like '1m', '5m', '1h', '1d', '1w', '1M'."
            )
        count = int(match.group(1))
        unit = match.group(2)
        return count * _WINDOW_UNIT_SECONDS[unit]

    def _maybe_reset_window(self) -> None:
        """Reset spend if the current window has expired. Must be called under lock."""
        if self.window is None:
            return
        window_seconds = self._parse_window(self.window)
        now = time.time()
        if now - self._window_start >= window_seconds:
            self._current_spend = 0.0
            self._user_spend.clear()
            self._spend_comp = 0.0
            self._user_comp.clear()
            self._window_start = now

    def _committed_spend_locked(self, user: str | None = None, candidate: float = 0.0) -> float:
        # Include the candidate as the last hold so admission and reporting round identically.
        settled = self._settled_locked(user)
        holds = (cost for owner, cost in self._holds.values() if user is None or owner == user)
        charges = [settled, *holds, candidate]
        try:
            return math.fsum(charges)
        except (OverflowError, ValueError):
            # fsum raises on overflow or mixed infinities; retain legacy inf/nan semantics.
            return sum(charges)

    def _check_budget_locked(
        self, estimated_cost: float, user: str | None, *, require_finite: bool
    ) -> None:
        from fi.gateway._exceptions import AgentCCError

        if self.max_budget is not None:
            projected = self._committed_spend_locked(candidate=estimated_cost)
            if require_finite and not math.isfinite(projected):
                raise AgentCCError("Budget exceeded: non-finite spend")
            if _over_cap(projected, self.max_budget):
                committed = self._committed_spend_locked()
                raise AgentCCError(
                    f"Budget exceeded: current spend ${committed:.4f} + "
                    f"estimated ${estimated_cost:.4f} > max ${self.max_budget:.4f}"
                )
        if user and user in self._user_budgets:
            projected = self._committed_spend_locked(user, estimated_cost)
            if require_finite and not math.isfinite(projected):
                raise AgentCCError(f"User budget exceeded for '{user}': non-finite spend")
            if _over_cap(projected, self._user_budgets[user]):
                committed = self._committed_spend_locked(user)
                raise AgentCCError(
                    f"User budget exceeded for '{user}': ${committed:.4f} + "
                    f"${estimated_cost:.4f} > ${self._user_budgets[user]:.4f}"
                )

    def check_budget(self, estimated_cost: float = 0.0, user: str | None = None) -> None:
        """Check settled spend and live holds, without reserving any budget."""
        with self._lock:
            self._maybe_reset_window()
            self._check_budget_locked(estimated_cost, user, require_finite=False)

    def reserve(self, estimated_cost: float, user: str | None = None) -> BudgetReservation:
        """Atomically check both caps and hold the estimate until settled or released."""
        with self._lock:
            cost = _validated_cost(estimated_cost)
            if user == "":
                raise ValueError("User must not be empty")
            self._maybe_reset_window()
            self._check_budget_locked(cost, user, require_finite=True)
            hold = BudgetReservation(self)
            self._holds[hold] = (user, cost)
            return hold

    def _settled_locked(self, user: str | None = None) -> float:
        if user is None:
            return self._current_spend + self._spend_comp
        return self._user_spend.get(user, 0.0) + self._user_comp.get(user, 0.0)

    @staticmethod
    def _neumaier_add(total: float, comp: float, cost: float) -> tuple[float, float]:
        new_total = total + cost
        if not math.isfinite(new_total):
            return new_total, 0.0
        if abs(total) >= abs(cost):
            comp += (total - new_total) + cost
        else:
            comp += (cost - new_total) + total
        return new_total, comp

    def _record_cost_locked(self, cost: float, user: str | None) -> None:
        self._current_spend, self._spend_comp = self._neumaier_add(self._current_spend, self._spend_comp, cost)
        if user:
            self._user_spend[user], self._user_comp[user] = self._neumaier_add(
                self._user_spend.get(user, 0.0), self._user_comp.get(user, 0.0), cost
            )

    def update_cost(self, cost: float, user: str | None = None) -> None:
        """Record cost from a completed request."""
        with self._lock:
            self._maybe_reset_window()
            self._record_cost_locked(cost, user)

    def set_user_budget(self, user: str, budget: float) -> None:
        """Set budget limit for a specific user."""
        with self._lock:
            self._user_budgets[user] = budget

    def get_current_spend(self, user: str | None = None) -> float:
        """Get current cumulative spend."""
        with self._lock:
            self._maybe_reset_window()
            return self._settled_locked(user or None)

    def get_remaining_budget(self, user: str | None = None) -> float | None:
        """Get remaining budget.  Returns ``None`` if no budget is set."""
        with self._lock:
            self._maybe_reset_window()
            if user and user in self._user_budgets:
                return _remaining(self._user_budgets[user], self._committed_spend_locked(user))
            if self.max_budget is not None:
                return _remaining(self.max_budget, self._committed_spend_locked())
            return None

    def reset(self, user: str | None = None) -> None:
        """Reset spend counters."""
        with self._lock:
            if user:
                self._user_spend[user] = 0.0
                self._user_comp.pop(user, None)
            else:
                self._current_spend = 0.0
                self._user_spend.clear()
                self._spend_comp = 0.0
                self._user_comp.clear()
                self._window_start = time.time()

    def projected_cost(self, hours: float = 24.0, user: str | None = None) -> float:
        """Estimate future spend based on current rate.

        Args:
            hours: Number of hours to project into the future (default 24).
            user: If provided, project for a specific user.

        Returns:
            Projected cost in USD.
        """
        with self._lock:
            self._maybe_reset_window()
            now = time.time()
            elapsed_hours = (now - self._window_start) / 3600.0
            if elapsed_hours <= 0:
                return 0.0

            current = self._user_spend.get(user, 0.0) if user else self._current_spend

            rate = current / elapsed_hours
            return rate * hours

    def is_valid_user(self, user: str) -> bool:
        """Check if a user has a budget set and hasn't exceeded it.

        Returns ``True`` if the user has a budget and their current spend
        is within that budget, ``False`` otherwise.
        """
        with self._lock:
            self._maybe_reset_window()
            if user not in self._user_budgets:
                return False
            # Same rounding rule as get_remaining_budget: an exactly filled cap is still valid.
            return _remaining(self._user_budgets[user], self._settled_locked(user)) >= 0.0
