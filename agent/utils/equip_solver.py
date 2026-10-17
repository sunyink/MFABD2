"""Small exact-rational optimiser for equipment planning.

Maximise c*x subject to A*x <= b and x >= 0. A two-phase simplex gives exact
rational optima; branch-and-bound enforces integrality only on chosen variables
and hands every integral point to the caller. No third-party solver or native
library is required. Not a general solver API.
"""

from dataclasses import dataclass
from fractions import Fraction
import heapq
from math import inf
from time import monotonic


class SearchLimit(Exception):
    """The caller's explicit work limit was reached."""


@dataclass
class SearchBudget:
    max_nodes: int = 4000
    seconds: float = 30.0
    nodes: int = 0

    def __post_init__(self):
        if type(self.max_nodes) is not int or self.max_nodes < 1:
            raise ValueError("max_nodes must be a positive integer")
        if type(self.seconds) not in (int, float) or not 0 < self.seconds <= 3600:
            raise ValueError("seconds must be finite and in (0, 3600]")
        self.deadline = monotonic() + self.seconds

    def check_time(self):
        if monotonic() >= self.deadline:
            raise SearchLimit("time_limit")

    def start_node(self):
        self.check_time()
        if self.nodes >= self.max_nodes:
            raise SearchLimit("node_limit")
        self.nodes += 1


def linear_maximise(matrix, caps, objective, budget):
    """Return (exact objective, exact vector), or None for infeasibility."""
    budget.start_node()
    n, m = len(objective), len(caps)
    negatives = sum(cap < 0 for cap in caps)
    columns = n + m + negatives
    rows, basis, artificial = [], [], []
    next_artificial = n + m
    for i, (coefficients, cap) in enumerate(zip(matrix, caps)):
        row = [Fraction(0)] * (columns + 1)
        sign = 1 if cap >= 0 else -1
        row[:n] = [Fraction(sign * value) for value in coefficients]
        row[n + i] = Fraction(sign)
        row[-1] = Fraction(sign * cap)
        if sign == 1:
            basis.append(n + i)
        else:
            row[next_artificial] = Fraction(1)
            basis.append(next_artificial)
            artificial.append(next_artificial)
            next_artificial += 1
        rows.append(row)

    def pivot(row_index, entering):
        row = rows[row_index]
        divisor = row[entering]
        row[:] = [value / divisor if value else Fraction(0) for value in row]
        nonzero = [(j, value) for j, value in enumerate(row) if value]
        for i, other in enumerate(rows):
            if i == row_index or not other[entering]:
                continue
            factor = other[entering]
            for j, value in nonzero:
                other[j] -= factor * value
        basis[row_index] = entering

    def optimise(cost, allowed):
        reduced = [Fraction(value) for value in cost]
        value = Fraction(0)
        for i, basic in enumerate(basis):
            if not cost[basic]:
                continue
            value += cost[basic] * rows[i][-1]
            for j in range(columns):
                if rows[i][j]:
                    reduced[j] -= cost[basic] * rows[i][j]
        while True:
            budget.check_time()
            # Bland's rule fixes both entering and leaving ties, including degeneracy.
            entering = next((j for j in allowed if reduced[j] > 0), None)
            if entering is None:
                return value
            candidates = [i for i, row in enumerate(rows) if row[entering] > 0]
            if not candidates:
                raise ValueError("unbounded equipment relaxation")
            leaving = min(candidates, key=lambda i: (rows[i][-1] / rows[i][entering], basis[i]))
            gain = reduced[entering]
            pivot(leaving, entering)
            value += gain * rows[leaving][-1]
            for j, coefficient in enumerate(rows[leaving][:-1]):
                if coefficient:
                    reduced[j] -= gain * coefficient

    if artificial:
        auxiliary = [0] * columns
        for j in artificial:
            auxiliary[j] = -1
        if optimise(auxiliary, range(columns)) != 0:
            return None
        for i in range(len(rows) - 1, -1, -1):
            if basis[i] < n + m:
                continue
            entering = next((j for j in range(n + m) if rows[i][j]), None)
            if entering is None:
                del rows[i]
                del basis[i]
            else:
                pivot(i, entering)
    value = optimise(list(objective) + [0] * (columns - n), range(n + m))
    values = [Fraction(0)] * n
    for i, basic in enumerate(basis):
        if basic < n:
            values[basic] = rows[i][-1]
    return value, tuple(values)


@dataclass
class BranchResult:
    score: int | None
    payload: object
    bound: int | None
    complete: bool
    reason: str


def branch_integral(matrix, caps, objective, integral, leaf, *, budget, tolerance=0):
    """Branch only on the `integral` variable indices.

    The objective must be integer-valued at every feasible point. When those
    variables are integral at a node's LP optimum, leaf(values) returns
    (score, payload) for any feasible point, or None. That integral point is then
    cut out of the node and the remainder keeps being searched; a leaf that scores
    below its node's LP bound leaves that bound in the result.
    Regions whose bound exceeds the best score by at most `tolerance` are not
    explored, but their bound is still reported. bound is None only when no LP
    was solved within the budget.
    """
    n = len(objective)
    best_score, best_payload, unresolved = None, None, []
    # Keys are negated parent bounds; the root's bound is unknown (infinite).
    pending = [(-inf, 0, {})]
    serial, reason = 0, "complete"

    def rows_for(bounds):
        rows, rhs = list(matrix), list(caps)
        for j, (lower, upper) in sorted(bounds.items()):
            if lower:
                rows.append([-1 if k == j else 0 for k in range(n)])
                rhs.append(-lower)
            if upper is not None:
                rows.append([1 if k == j else 0 for k in range(n)])
                rhs.append(upper)
        return rows, rhs

    def push(bound, bounds):
        nonlocal serial
        serial += 1
        heapq.heappush(pending, (-bound, serial, bounds))

    def settled(bound):
        """True when the region needs no search; a skipped bound above the best is kept."""
        if best_score is None or bound > best_score + tolerance:
            return False
        if bound > best_score:
            unresolved.append(bound)
        return True

    while pending:
        key, _, bounds = heapq.heappop(pending)
        parent = -key
        if settled(parent):
            continue
        try:
            relaxed = linear_maximise(*rows_for(bounds), objective, budget)
        except SearchLimit as error:
            push(parent, bounds)
            reason = str(error)
            break
        if relaxed is None:
            continue
        value, values = relaxed
        bound = value.numerator // value.denominator
        if settled(bound):
            continue
        fractional = [j for j in integral if values[j].denominator != 1]
        if fractional:
            j = max(fractional, key=lambda k: (min(values[k] % 1, 1 - values[k] % 1), -k))
            floor = values[j].numerator // values[j].denominator
            lower, upper = bounds.get(j, (0, None))
            push(bound, {**bounds, j: (lower, floor)})
            push(bound, {**bounds, j: (floor + 1, upper)})
            continue
        found = leaf(values)
        if found is not None and (best_score is None or found[0] > best_score):
            best_score, best_payload = found
        if found is None or found[0] < bound:
            unresolved.append(bound)
        # Remove exactly this integral point: fix earlier variables, move one later variable off it.
        fixed = dict(bounds)
        for j in integral:
            v = int(values[j])
            lower, upper = fixed.get(j, (0, None))
            if lower <= v - 1:
                push(bound, {**fixed, j: (lower, v - 1)})
            if upper is None or v + 1 <= upper:
                push(bound, {**fixed, j: (v + 1, upper)})
            fixed[j] = (v, v)
    open_bounds = [-key for key, _, _ in pending if best_score is None or -key > best_score]
    candidates = unresolved + open_bounds + ([] if best_score is None else [best_score])
    bound = max(candidates) if candidates else None
    if bound == inf:
        bound = None
    return BranchResult(best_score, best_payload, bound, not open_bounds, reason if open_bounds else "complete")
