"""Levelling the balances of one master's accounts.

A hedged pair earns on one account what it loses on the other, so over many
cycles the money drifts to one side. Sizes and stacking are held to the
smaller account, and the smaller account is the one nearer liquidation.

Only the arithmetic is here: `settle` for the Balance button, `level` for the
run, which also has to respect what an account with open positions can spare.
Nothing here reads or sends.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

# A capped transfer smaller than this is not worth a transaction.
MIN_MOVE_USD = 1.0


@dataclass(frozen=True)
class Balance:
    pubkey: str
    # What the account is worth: its margin plus the open result.
    equity: float
    # What the exchange would let it send right now.
    transferable: float


def read_balance(pubkey: str, account: dict) -> Balance:
    """From an unwrapped fullAccount. ValueError when it carries no margin:
    an unread balance must never pass for an empty account."""
    margin = account.get("margin")
    if not margin or margin.get("totalMargin") is None:
        raise ValueError("the account came back without its margin")
    return Balance(
        pubkey,
        equity=float(margin["totalMargin"]) + float(margin.get("unrealizedPnl") or 0.0),
        transferable=float(margin.get("transferableBalance") or 0.0),
    )


def settle(balances: Sequence[tuple[str, str, float]]) -> list[tuple[str, str, float]]:
    """The transfers that bring a set of balances level, greedily matched."""
    target = sum(bal for _, _, bal in balances) / len(balances)

    # Anything below a cent is noise; moving it costs a transaction for nothing.
    senders = [(pk, bal - target) for _, pk, bal in balances if bal - target > 0.01]
    receivers = [(pk, target - bal) for _, pk, bal in balances if target - bal > 0.01]

    moves = []
    si = ri = 0
    while si < len(senders) and ri < len(receivers):
        (src, surplus), (dst, deficit) = senders[si], receivers[ri]
        amount = round(min(surplus, deficit), 2)
        if amount > 0.01:
            moves.append((src, dst, amount))
        senders[si] = (src, surplus - amount)
        receivers[ri] = (dst, deficit - amount)
        if senders[si][1] <= 0.01:
            si += 1
        if receivers[ri][1] <= 0.01:
            ri += 1
    return moves


def level(balances: Sequence[Balance], threshold: float) -> list[tuple[str, str, float]]:
    """(from, to, amount) once the richest and poorest differ by more than
    `threshold`; nothing otherwise. No account sends more than it can spare."""
    if threshold <= 0 or len(balances) < 2:
        return []
    equities = [b.equity for b in balances]
    if max(equities) - min(equities) <= threshold:
        return []
    spare = {b.pubkey: b.transferable for b in balances}
    moves = []
    for src, dst, wanted in settle([("", b.pubkey, b.equity) for b in balances]):
        # Down to the cent: rounding up would ask for more than there is.
        amount = min(wanted, math.floor(spare[src] * 100) / 100)
        if amount < MIN_MOVE_USD:
            continue
        spare[src] -= amount
        moves.append((src, dst, amount))
    return moves
