"""Which rendering a row read asked for (`requested_format`)."""

import pytest

from app.routes.v4.interface import requested_format
from app.routes.v4.interface import wants_csv


@pytest.mark.parametrize(
    "fmt, expected",
    [
        ("csv", "csv"),
        ("text/csv", "csv"),
        ("jsonl", "jsonl"),
        ("NDJSON", "jsonl"),
        ("application/x-ndjson", "jsonl"),
        ("application/jsonl", "jsonl"),
        ("parquet", "parquet"),
        ("application/vnd.apache.parquet", "parquet"),
        ("json", "json"),
        # Anything else keeps the long-standing behaviour: ignored, JSON.
        ("xml", "json"),
    ],
)
def test_format_option(fmt, expected):
    assert requested_format([fmt], None) == expected


@pytest.mark.parametrize(
    "accept, expected",
    [
        (None, "json"),
        ("*/*", "json"),
        ("application/json", "json"),
        ("text/csv", "csv"),
        ("application/x-ndjson", "jsonl"),
        ("application/vnd.apache.parquet", "parquet"),
        # JSON admitted alongside: JSON wins, as it always has.
        ("application/vnd.apache.parquet, application/json", "json"),
    ],
)
def test_accept_header(accept, expected):
    assert requested_format([], accept) == expected


def test_format_option_beats_accept():
    assert requested_format(["parquet"], "text/csv") == "parquet"


def test_wants_csv_still_answers_for_csv_only():
    assert wants_csv(["csv"], None)
    assert not wants_csv(["parquet"], None)
    assert not wants_csv([], "application/x-ndjson")
