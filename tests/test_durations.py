"""Hours typed as minutes are accepted everywhere an employee types time."""
from decimal import Decimal

import pytest

from daily_task_bot.domain.chat_cards import (
    hours_field,
    parse_dsr_form,
    remaining_hours_field,
    work_field,
)
from daily_task_bot.domain.chat_commands import parse_command
from daily_task_bot.domain.durations import leading_duration, parse_hours


@pytest.mark.parametrize("text,expected", [
    ("1.5", "1.50"), ("2", "2.00"), (".5", "0.50"), ("1,5", "1.50"), ("0.25", "0.25"),
    ("1h 20m", "1.33"), ("1 h 20 mins", "1.33"), ("1hr20min", "1.33"), ("1 hour and 20 minutes", "1.33"),
    ("1h, 20m", "1.33"), ("1H 20M", "1.33"), ("80 min", "1.33"), ("45m", "0.75"), ("90 minutes", "1.50"),
    ("1:20", "1.33"), ("0:45", "0.75"), ("1.5h", "1.50"), ("2 hrs", "2.00"), ("  1 hour  ", "1.00"),
    ("0", "0.00"), ("-1", "-1.00"),
])
def test_accepted_forms(text, expected):
    assert parse_hours(text) == Decimal(expected)


@pytest.mark.parametrize("text", [
    "", " ", "abc", "h", "m", "1x", "1h 20", "20m 1h", "1 2", "-1h", "1:75", "1:", "1e1", "nan", "inf", "1h 20m 5s",
    "5" * 60,
])
def test_rejected_forms(text):
    assert parse_hours(text) is None
    assert parse_hours(None) is None


def test_leading_duration_takes_the_longest_time_and_leaves_the_work_words():
    assert leading_duration(["1", "h", "20", "min", "fixed", "login"]) == (Decimal("1.33"), 4)
    assert leading_duration(["2", "hours", "testing"]) == (Decimal("2.00"), 2)
    assert leading_duration(["1", "20", "fixes"]) == (Decimal("1.00"), 1)
    assert leading_duration(["fixed", "login"]) is None


def test_update_command_accepts_minutes():
    for text, hours, work in (("UPDATE 3 1.5 fixed login", "1.50", "fixed login"),
                              ("UPDATE 3 80min fixed login", "1.33", "fixed login"),
                              ("UPDATE 3 1h 20m fixed login", "1.33", "fixed login"),
                              ("UPDATE 3 1 hour 20 minutes fixed login", "1.33", "fixed login")):
        command = parse_command(text)
        assert command.name == "UPDATE", text
        assert command.args == {"task": 3, "hours": Decimal(hours), "work": work}, text


def test_update_command_still_refuses_bad_or_out_of_range_hours():
    for text in ("UPDATE 3 abc fixed login", "UPDATE 3 25 fixed login", "UPDATE 3 0 fixed login",
                 "UPDATE 3 90 hours fixed"):
        assert parse_command(text).name == "ERROR", text
    assert parse_command("UPDATE 3 2h").name == "ERROR"  # a work description is still required


def _form(wp, hours, remaining=""):
    return {hours_field(wp): {"stringInputs": {"value": [hours]}},
            work_field(wp): {"stringInputs": {"value": ["did the thing"]}},
            remaining_hours_field(wp): {"stringInputs": {"value": [remaining]}}}


def test_dsr_form_accepts_minutes_and_reports_a_clear_error():
    parsed = parse_dsr_form(_form(3358, "1 h 20 mins", "45 min"), frozenset())
    assert not parsed.errors
    assert parsed.entries[0].hours == Decimal("1.33") and parsed.entries[0].remaining_hours == Decimal("0.75")
    bad = parse_dsr_form(_form(3358, "lots"), frozenset())
    assert bad.errors == ["hours for #3358 must be a number or a time (for example 1.5, 1h 20m or 80 min)"]
    over = parse_dsr_form(_form(3358, "30"), frozenset())
    assert not over.entries and over.errors == ["hours for #3358 must be above 0 and at most 24"]
    assert not parse_dsr_form(_form(3358, "0"), frozenset()).errors  # 0 still means not worked on today
