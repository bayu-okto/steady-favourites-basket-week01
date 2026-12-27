#!/usr/bin/env python3
"""Synthetic unit tests for bot.py selection (stdlib unittest, offline).

Run:  python3 -m unittest test_bot -v
"""

from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bot  # noqa: E402


def _ts(year: int, month: int, day: int) -> float:
    return datetime(year, month, day, tzinfo=timezone.utc).timestamp()


class SharedEventSelectionTest(unittest.TestCase):
    """Two distinct markets sharing one event_id must not mix fields.

    Regression test: grouping instruments by event_id alone paired the
    first market's name/Gamma price with a sibling market's symbol
    (e.g. a "..._INCREASE_RATES..._NO" symbol labelled "Will there be
    no change in Fed interest rates..."). Candidates are now built
    per (event_id, normalized name) and deduped to one per event.
    """

    EVENT = "fed-decision-2027-01-28"
    INCREASE = "Will the Fed increase interest rates by 25 bps?"
    NO_CHANGE = "Will there be no change in Fed interest rates?"

    def _instruments(self) -> list[bot.Instrument]:
        # Interleaved on purpose: under event-only grouping the NO
        # side and the label would come from different markets.
        return [
            bot.Instrument("FED_INCREASE_25BPS_YES.POLYMARKET",
                           self.INCREASE, "yes", self.EVENT),
            bot.Instrument("FED_NO_CHANGE_YES.POLYMARKET",
                           self.NO_CHANGE, "yes", self.EVENT),
            bot.Instrument("FED_INCREASE_25BPS_NO.POLYMARKET",
                           self.INCREASE, "no", self.EVENT),
            bot.Instrument("FED_NO_CHANGE_NO.POLYMARKET",
                           self.NO_CHANGE, "no", self.EVENT),
        ]

    def _config(self) -> bot.Config:
        return bot.Config(min_positions=1, max_positions=12,
                          prefer_end_ts=_ts(2027, 1, 15),
                          min_end_ts=_ts(2027, 1, 10))

    def test_name_symbol_price_coherent_and_one_per_event(self) -> None:
        gamma = [
            # Higher volume: this market must win the event.
            bot.GammaMarket(self.INCREASE, "fed-increase-25bps",
                            yes_price=0.12, volume_24h=900_000,
                            ends_at=_ts(2027, 1, 28)),
            bot.GammaMarket(self.NO_CHANGE, "fed-no-change",
                            yes_price=0.85, volume_24h=100_000,
                            ends_at=_ts(2027, 1, 28)),
        ]
        chosen = bot.select_candidates(self._config(),
                                       self._instruments(), gamma)
        # Both markets are in the favourite band, but they share an
        # event_id, so exactly one position is selected.
        self.assertEqual(len(chosen), 1)
        cand = chosen[0]
        # Name, symbol and price all belong to the same market: the
        # increase market, whose favourite side is NO at 1 - 0.12.
        self.assertEqual(cand.question, self.INCREASE)
        self.assertEqual(cand.symbol, "FED_INCREASE_25BPS_NO.POLYMARKET")
        self.assertEqual(cand.side, "no")
        self.assertAlmostEqual(cand.yes_price, 0.12)
        self.assertAlmostEqual(cand.fav_price, 0.88)
        self.assertEqual(cand.volume_24h, 900_000)
        self.assertEqual(cand.event_key, self.EVENT)

    def test_sibling_wins_coherently_when_it_ranks_first(self) -> None:
        gamma = [
            bot.GammaMarket(self.INCREASE, "fed-increase-25bps",
                            yes_price=0.12, volume_24h=100_000,
                            ends_at=_ts(2027, 1, 28)),
            # Higher volume now: the no-change market wins instead,
            # with its own YES symbol and its own price.
            bot.GammaMarket(self.NO_CHANGE, "fed-no-change",
                            yes_price=0.85, volume_24h=900_000,
                            ends_at=_ts(2027, 1, 28)),
        ]
        chosen = bot.select_candidates(self._config(),
                                       self._instruments(), gamma)
        self.assertEqual(len(chosen), 1)
        cand = chosen[0]
        self.assertEqual(cand.question, self.NO_CHANGE)
        self.assertEqual(cand.symbol, "FED_NO_CHANGE_YES.POLYMARKET")
        self.assertEqual(cand.side, "yes")
        self.assertAlmostEqual(cand.yes_price, 0.85)
        self.assertAlmostEqual(cand.fav_price, 0.85)
        self.assertEqual(cand.volume_24h, 900_000)


if __name__ == "__main__":
    unittest.main()
