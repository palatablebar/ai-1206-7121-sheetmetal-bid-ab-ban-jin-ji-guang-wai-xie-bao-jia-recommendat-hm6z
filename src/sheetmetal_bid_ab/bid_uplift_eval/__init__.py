"""Quote adoption uplift evaluation, Wilson/Newcombe intervals, and empty-vs-zero bucket semantics."""

from __future__ import annotations

from sheetmetal_bid_ab.bid_uplift_eval.contracts import (
    BucketUpliftReport,
    UpliftEvalError,
    UpliftSummaryReport,
    WilsonInterval,
)
from sheetmetal_bid_ab.bid_uplift_eval.service import BidUpliftEvalService

__all__ = [
    "BidUpliftEvalService",
    "BucketUpliftReport",
    "UpliftEvalError",
    "UpliftSummaryReport",
    "WilsonInterval",
]
