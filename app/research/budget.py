"""Per-job hard budget (M5) and the hook the provider gateway checks.

A research job runs with its `JobBudget` set in a context variable. The
provider gateway -- the single path to every paid upstream call, for searches
and for Web Reader extracts alike -- asks the active budget before each call:

- `max_calls`: upstream provider calls actually sent (cache hits are free and
  do not count; calls refused locally never count);
- `max_credits`: billed units of providers billed in credits (Tavily, search
  and Extract alike), reserved at the estimate before the call and settled to
  what was booked after it (failed calls book 0);
- `max_seconds`: no call starts after the job's deadline.

`max_reads` is counted by the engine itself (one per page read attempt).
Reaching it ends the read phase but does not stop the job at once: reads
already started are within the cap and may still need their provider calls,
so the engine records the stop (`finish_reads`) once they have finished.

The first refusal stops the job for good: every later call is refused too, and
the engine schedules nothing new -- the hard cap is a stop, not a retry. Calls
already in flight finish and are booked normally.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass

CREDIT_UNIT = "credit"

# Stop reasons that are budget limits (stop_reason "budget").
LIMIT_CALLS = "max_calls"
LIMIT_READS = "max_reads"
LIMIT_CREDITS = "max_credits"
LIMIT_SECONDS = "max_seconds"
LIMIT_PACKAGE = "max_package_chars"
BUDGET_LIMITS = (LIMIT_CALLS, LIMIT_READS, LIMIT_CREDITS, LIMIT_SECONDS, LIMIT_PACKAGE)
# Other stops.
STOP_CANCELLED = "cancelled"
STOP_SHUTDOWN = "shutdown"


class JobBudgetRefused(Exception):
    def __init__(self, limit: str, message: str):
        self.limit = limit
        self.message = message
        super().__init__(message)


@dataclass
class Ticket:
    provider: str
    credits: float  # reserved against max_credits (0 for non-credit providers)


class JobBudget:
    def __init__(
        self,
        *,
        max_calls: int,
        max_reads: int,
        max_credits: float,
        max_seconds: float,
        provider_budget_factor: float = 1.0,
        background_max_wait: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.max_calls = max_calls
        self.max_reads = max_reads
        self.max_credits = max_credits
        self.provider_budget_factor = provider_budget_factor
        self.background_max_wait = background_max_wait
        self.clock = clock
        self.deadline = clock() + max_seconds
        self.calls = 0
        self.reads = 0
        self.credits = 0.0
        self.stopped: str | None = None
        self.stop_message: str | None = None
        self.reads_capped = False

    # ---- stopping ---------------------------------------------------------------
    def stop(self, reason: str, message: str | None = None) -> None:
        if self.stopped is None:
            self.stopped = reason
            self.stop_message = message

    def cancel(self, message: str) -> None:
        """The client's cancel. It also replaces a limit the job already stopped
        on while its last calls were finishing: the client was told "status
        becomes cancelled", and the job used to end as done / budget instead."""
        if self.stopped != STOP_SHUTDOWN:
            self.stopped, self.stop_message = STOP_CANCELLED, message

    def check_deadline(self) -> None:
        if self.stopped is None and self.clock() >= self.deadline:
            self.stop(LIMIT_SECONDS, "the job's time limit was reached")

    @property
    def active(self) -> bool:
        self.check_deadline()
        return self.stopped is None

    def _refuse(self, limit: str, message: str) -> JobBudgetRefused:
        self.stop(limit, message)
        return JobBudgetRefused(self.stopped or limit, self.stop_message or message)

    # ---- upstream calls (called by the gateway) -----------------------------------
    def check_call(self, units: float, unit: str) -> float:
        """Refuse (JobBudgetRefused, stopping the job) when one more call does not
        fit. Claims nothing; returns the credits the call would take."""
        self.check_deadline()
        if self.stopped is not None:
            raise JobBudgetRefused(self.stopped, f"research job stopped ({self.stopped}); no further calls")
        if self.calls + 1 > self.max_calls:
            raise self._refuse(LIMIT_CALLS, f"research job budget: max_calls ({self.max_calls}) reached")
        credits = float(units) if unit == CREDIT_UNIT else 0.0
        if credits and self.max_credits <= 0:
            # max_credits = 0 is "spend no credits": the providers billed in credits
            # are passed over and the job goes on with the others. (Refusing here
            # used to stop the whole job before anything was sent.)
            raise JobBudgetRefused(LIMIT_CREDITS, "research job budget: max_credits is 0, credit-billed calls are not made")
        if credits and self.credits + credits > self.max_credits:
            raise self._refuse(
                LIMIT_CREDITS,
                f"research job budget: max_credits ({self.max_credits:g}) would be exceeded "
                f"({self.credits:g} used, {credits:g} needed)",
            )
        return credits

    def reserve_call(self, provider: str, units: float, unit: str) -> Ticket:
        """Claim one upstream call (and its credits). Synchronous: atomic in the
        event loop. The gateway claims right before it sends, after every local
        check has passed, so a ticket is always a call that goes out."""
        credits = self.check_call(units, unit)
        self.calls += 1
        self.credits += credits
        return Ticket(provider, credits)

    def settle(self, ticket: Ticket, billed_units: float, unit: str) -> None:
        """Replace the estimate by what was booked for the call."""
        if unit == CREDIT_UNIT:
            self.credits += float(billed_units) - ticket.credits

    # ---- reads (called by the engine) ---------------------------------------------
    def reserve_read(self) -> bool:
        """Claim one page read. At the cap: refuse, without stopping the job yet
        -- reads in flight were reserved within the cap and keep their provider
        calls (stopping here refused those, so they fell back to the local tier
        or failed). The engine calls `finish_reads` when they are done."""
        if not self.active:
            return False
        if self.reads + 1 > self.max_reads:
            self.reads_capped = True
            return False
        self.reads += 1
        return True

    def finish_reads(self) -> None:
        """The read phase is over: record the max_reads stop if the cap refused a read."""
        if self.reads_capped:
            self.stop(LIMIT_READS, f"research job budget: max_reads ({self.max_reads}) reached")


_ACTIVE: ContextVar[JobBudget | None] = ContextVar("research_job_budget", default=None)


def active_budget() -> JobBudget | None:
    """The budget of the research job running in this task, if any."""
    return _ACTIVE.get()


def bind_budget(budget: JobBudget | None) -> None:
    """Set the budget for the current task (and tasks it starts from now on)."""
    _ACTIVE.set(budget)
