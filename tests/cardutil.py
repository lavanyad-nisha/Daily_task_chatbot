"""Helpers for reading cards in tests."""
from typing import Any


def flat_widgets(card: dict[str, Any]) -> list[dict[str, Any]]:
    """Every widget on a card, in order, with the widgets inside side-by-side columns brought out."""
    out: list[dict[str, Any]] = []
    for section in card["cardsV2"][0]["card"]["sections"]:
        for widget in section.get("widgets", []):
            if "columns" in widget:
                out += [inner for column in widget["columns"]["columnItems"] for inner in column["widgets"]]
            else:
                out.append(widget)
    return out
