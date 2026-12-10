"""Chat DSR card structure, form parsing, and token refusal. Pure: no database, no network."""

from datetime import date
from decimal import Decimal

import pytest

from daily_task_bot.domain.chat_cards import (
    NO_CHANGE,
    CardTask,
    StatusChoice,
    build_dsr_card,
    parse_dsr_form,
)
from daily_task_bot.services.chat_events import ChatAuthError, verify_chat_token

DAY = date(2026, 11, 23)


def _card(tasks):
    return build_dsr_card(
        employee_name="Asha", dsr_date=DAY,
        tasks=[CardTask(w, f"Task {w}", "Tested") for w in tasks],
        status_choices=[StatusChoice(7, "In progress"), StatusChoice(11, "Test failed")],
    )


def _widgets(card):
    return [w for s in card["cardsV2"][0]["card"]["sections"] for w in s["widgets"]]


def test_card_has_inputs_and_a_submit_button_for_each_task():
    widgets = _widgets(_card([2481]))
    names = [list(w.values())[0].get("name") for w in widgets if isinstance(w, dict)]
    names = [n for n in names if n]
    assert {"hours_2481", "work_2481", "remaining_2481", "status_2481"} <= set(names)
    buttons = [w for w in widgets if "buttonList" in w and w["buttonList"]["buttons"][0]["text"] != "Set"]
    assert len(buttons) == 1  # the Set button on the Due row is separate from Submit
    action = buttons[0]["buttonList"]["buttons"][0]["onClick"]["action"]
    assert action["function"] == "submit_dsr"
    assert action["parameters"][:1] == [{"key": "dsr_date", "value": "2026-11-23"}]


def test_card_status_dropdown_defaults_to_no_change():
    widgets = _widgets(_card([2481]))
    dropdown = next(w["selectionInput"] for w in widgets if "selectionInput" in w)
    assert dropdown["items"][0] == {"text": "No change", "value": NO_CHANGE, "selected": True}
    assert [i["value"] for i in dropdown["items"][1:]] == ["7", "11"]


def test_card_without_tasks_says_so_and_has_no_submit_button():
    widgets = _widgets(_card([]))
    assert not any("buttonList" in w for w in widgets)
    assert any("no open tasks assigned to you" in w.get("textParagraph", {}).get("text", "")
               for w in widgets)


def _main_sections(card):
    """The sections without the folded "Due" rows that sit under each task."""
    return [s for s in card["cardsV2"][0]["card"]["sections"] if not s.get("collapsible")]


def _section_headers(card):
    """The coloured heading at the top of each section (None for sections without one)."""
    import re
    headings = []
    for section in _main_sections(card):
        first = (section.get("widgets") or [{}])[0].get("textParagraph", {}).get("text", "")
        match = re.fullmatch(r'<font color="[^"]+"><b>(.+)</b></font>', first)
        headings.append(match.group(1) if match else None)
    return headings


def test_card_puts_overdue_and_due_soon_tasks_in_their_own_sections():
    card = build_dsr_card(
        employee_name="Asha", dsr_date=DAY, status_choices=[],
        tasks=[CardTask(1, "Late one", "In progress", date(2026, 11, 20), "OVERDUE"),
               CardTask(2, "Soon one", "In progress", date(2026, 11, 25), "DUE_SOON")],
    )
    assert _section_headers(card) == [None, "Overdue", "Due in the next 7 days", None]
    sections = _main_sections(card)
    late = sections[1]["widgets"][1]["decoratedText"]["text"]
    assert "Late one" in late and "(In progress, due 20 Nov)" in late
    soon = sections[2]["widgets"][1]["decoratedText"]["text"]
    assert "Soon one" in soon and "(In progress, due 25 Nov)" in soon
    assert "buttonList" in sections[3]["widgets"][0]


def test_card_with_only_due_soon_tasks_has_no_overdue_section():
    card = build_dsr_card(employee_name="Asha", dsr_date=DAY, status_choices=[], window_days=5,
                          tasks=[CardTask(2, "Soon one", "New", date(2026, 11, 23), "DUE_SOON")])
    assert _section_headers(card) == [None, "Due in the next 5 days", None]


def _form(**values):
    return {name: {"stringInputs": {"value": [value]}} for name, value in values.items()}


ALLOWED = frozenset({7, 11})


def test_parses_a_complete_task_row():
    parsed = parse_dsr_form(_form(hours_2481="2.5", work_2481="Fixed export",
                                  remaining_2481="Test on staging", status_2481="7"), ALLOWED)
    assert parsed.errors == []
    entry = parsed.entries[0]
    assert (entry.work_package_id, entry.hours, entry.work_done) == (2481, Decimal("2.5"), "Fixed export")
    assert entry.remaining_work == "Test on staging" and entry.new_status_id == 7


def test_blank_hours_means_the_task_was_not_worked_and_is_skipped():
    parsed = parse_dsr_form(_form(hours_2481="", work_2481=""), ALLOWED)
    assert parsed.entries == [] and parsed.errors == []


def test_hours_without_a_description_is_an_error():
    parsed = parse_dsr_form(_form(hours_2481="1"), ALLOWED)
    assert parsed.entries == [] and "work description" in parsed.errors[0]


def test_non_numeric_hours_are_an_error():
    parsed = parse_dsr_form(_form(hours_2481="two", work_2481="x"), ALLOWED)
    assert parsed.errors and "must be a number" in parsed.errors[0]


def test_status_outside_the_approved_list_is_refused():
    parsed = parse_dsr_form(_form(hours_2481="1", work_2481="x", status_2481="2"), ALLOWED)
    assert parsed.entries == [] and "not an approved choice" in parsed.errors[0]


def test_no_change_status_is_stored_as_none():
    parsed = parse_dsr_form(_form(hours_2481="1", work_2481="x", status_2481=NO_CHANGE), ALLOWED)
    assert parsed.entries[0].new_status_id is None


def test_missing_audience_refuses_every_token():
    with pytest.raises(ChatAuthError, match="audience"):
        verify_chat_token("anything", None)


def test_a_malformed_token_is_refused_without_network():
    with pytest.raises(ChatAuthError):
        verify_chat_token("not-a-jwt", "https://example.test/chat")


def test_card_groups_tasks_under_their_project_with_a_no_due_date_heading():
    card = build_dsr_card(employee_name="Asha", dsr_date=DAY, status_choices=[], tasks=[
        CardTask(1, "Old fix", "New", DAY, "OVERDUE", "GPL", "Phase 2"),
        CardTask(2, "Spec", "New", None, "NO_DUE", "GPL"),
        CardTask(3, "Login", "New", DAY, "DUE_SOON", "L&T"),
    ])
    sections = _main_sections(card)
    # the project title heads its group once: the sub-project under its client, then the client's own tasks
    assert [s.get("header") for s in sections[1:-1]] == ["GPL › Phase 2", "GPL", "L&T"]
    headings = [s["widgets"][0]["textParagraph"]["text"] for s in sections[1:-1]]
    assert ["Overdue" in headings[0], "No due date" in headings[1], "Due in the next" in headings[2]] == [True] * 3
    rows = [w["decoratedText"]["text"] for s in sections for w in s["widgets"] if "decoratedText" in w]
    assert "Old fix" in rows[0] and "[" not in rows[0]  # the project is in the heading, not on the task


def test_card_has_no_missing_dates_note_when_there_are_none():
    texts = [w.get("textParagraph", {}).get("text", "") for w in _widgets(_card([2481]))]
    assert not any(t.startswith("Missing dates") for t in texts)


def test_subjects_and_names_are_escaped_before_formatting():
    from datetime import date as _date

    from daily_task_bot.domain.chat_cards import CardTask, build_dsr_card

    card = build_dsr_card(employee_name="A & B", dsr_date=_date(2026, 11, 23),
                          tasks=[CardTask(1, "<b>x</b> & y", "New")], status_choices=[])
    widgets = [w for s in card["cardsV2"][0]["card"]["sections"] for w in s["widgets"]]
    row = next(w["decoratedText"]["text"] for w in widgets if "decoratedText" in w)
    assert "&lt;b&gt;x&lt;/b&gt; &amp; y" in row
    assert "<b>x</b>" not in row
    greeting = card["cardsV2"][0]["card"]["sections"][0]["widgets"][0]["textParagraph"]["text"]
    assert "A &amp; B" in greeting


def test_the_greeting_keeps_chat_s_own_text_colour():
    card = build_dsr_card(employee_name="Asha", dsr_date=date(2026, 11, 30), tasks=[], status_choices=[])
    greeting = card["cardsV2"][0]["card"]["sections"][0]["widgets"][0]["textParagraph"]["text"]
    assert greeting.startswith("Hi Asha") and "<font" not in greeting


def test_remaining_hours_are_parsed_as_a_number_and_are_optional():
    parsed = parse_dsr_form(_form(hours_2481="2", work_2481="Fixed export", remhours_2481="1.5"), ALLOWED)
    assert parsed.errors == [] and parsed.entries[0].remaining_hours == Decimal("1.5")
    parsed = parse_dsr_form(_form(hours_2481="2", work_2481="Fixed export", remhours_2481=""), ALLOWED)
    assert parsed.entries[0].remaining_hours is None
    parsed = parse_dsr_form(_form(hours_2481="2", work_2481="Fixed export", remhours_2481="0"), ALLOWED)
    assert parsed.entries[0].remaining_hours == Decimal("0")  # nothing left


def test_bad_remaining_hours_are_an_error():
    for bad in ("soon", "-1", "10000"):
        parsed = parse_dsr_form(_form(hours_2481="2", work_2481="Fixed export", remhours_2481=bad), ALLOWED)
        assert parsed.entries == [] and "remaining hours for #2481" in parsed.errors[0]


def test_zero_hours_means_the_task_was_not_worked_and_is_skipped():
    parsed = parse_dsr_form(_form(hours_2481="0", work_2481="Not yet started"), ALLOWED)
    assert parsed.entries == [] and parsed.errors == []
    parsed = parse_dsr_form(_form(hours_2481="0.00", work_2481="Not yet started"), ALLOWED)
    assert parsed.entries == [] and parsed.errors == []


def test_hours_outside_the_range_are_an_error():
    for raw in ("-1", "25"):
        parsed = parse_dsr_form(_form(hours_2481=raw, work_2481="x"), ALLOWED)
        assert parsed.entries == [] and "above 0 and at most 24" in parsed.errors[0]


def _widget_count(card):
    """Every widget Chat counts, including the pickers inside the Due row's columns."""
    def count(node):
        if isinstance(node, dict):
            return (1 if node.keys() & {"textParagraph", "decoratedText", "textInput", "selectionInput",
                                        "dateTimePicker", "buttonList", "columns"} else 0) + sum(
                count(v) for v in node.values())
        if isinstance(node, list):
            return sum(count(v) for v in node)
        return 0
    return count(card["cardsV2"][0]["card"]["sections"])


def test_a_long_task_list_stays_within_chats_widget_limit_and_keeps_the_submit_button():
    from daily_task_bot.domain.chat_cards import fit_form
    groups = ["NO_DUE"] * 70 + ["DUE_SOON"] * 3 + ["OVERDUE"] * 3
    tasks = [CardTask(i, f"Task {i}", "New", None, g, f"Client {i % 9}") for i, g in enumerate(groups, 1)]
    shown, ranked = fit_form(tasks, frozenset({1}))
    assert {t.work_package_id for t in shown} == {t.work_package_id for t in ranked}
    ids = {t.work_package_id for t in shown}
    assert 1 in ids and set(range(71, 77)) <= ids  # saved today, then overdue and due soon
    card = build_dsr_card(employee_name="Asha", dsr_date=date(2026, 12, 8), tasks=shown, status_choices=[],
                          hidden=len(tasks) - len(shown))
    assert _widget_count(card) <= 100
    assert "buttonList" in card["cardsV2"][0]["card"]["sections"][-1]["widgets"][0]
    assert f"{len(tasks) - len(shown)} more open tasks" in str(card)


def test_hours_that_are_not_real_numbers_are_errors_not_crashes():
    def box(value):
        return {"stringInputs": {"value": [value]}}
    for hours, remaining in (("nan", "1"), ("1", "nan")):
        parsed = parse_dsr_form({"hours_5": box(hours), "work_5": box("x"), "remhours_5": box(remaining)}, frozenset())
        assert parsed.errors and not parsed.entries
