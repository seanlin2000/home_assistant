"""Finds the tracked item the user means (design doc v2/18 section 3.2): an item whose keyword is fully in the user's words first, then the items
sharing the most words with the user's, through their label, kind, and airports. Every tie is kept, so the model hears each and asks."""

import re
from dataclasses import dataclass

from price_tracking_mcp.tracker_client import TrackedItem

FILLER_WORDS = frozenset({"the", "a", "my", "price", "prices", "tracked", "watch"})
KIND_WORDS = {
    "amazon": frozenset({"amazon"}),
    "flight": frozenset({"flight", "flights", "fly"}),
    "hotel": frozenset({"hotel", "stay", "room"}),
}


@dataclass(frozen=True)
class ItemMatch:
    items: list[TrackedItem]  # the matched items, or every item when none matched
    matched: bool


def find_items(spoken: str, items: list[TrackedItem]) -> ItemMatch:
    spoken_words = words_of(spoken)
    by_keyword = [item for item in items if any(keyword_matches(keyword, spoken_words) for keyword in item.keywords)]
    if by_keyword:
        return ItemMatch(by_keyword, matched=True)
    return best_name_matches(spoken_words, items)


def best_name_matches(spoken_words: frozenset[str], items: list[TrackedItem]) -> ItemMatch:
    overlaps = {item.id: len(spoken_words & name_words(item)) for item in items}
    best_overlap = max(overlaps.values(), default=0)
    if best_overlap == 0:
        return ItemMatch(items, matched=False)
    return ItemMatch([item for item in items if overlaps[item.id] == best_overlap], matched=True)


def keyword_matches(keyword: str, spoken_words: frozenset[str]) -> bool:
    keyword_words = words_of(keyword)
    return bool(keyword_words) and keyword_words <= spoken_words


def name_words(item: TrackedItem) -> frozenset[str]:
    airports = words_of(f"{item.flight.origin} {item.flight.destination}") if item.flight else frozenset()
    return words_of(item.label) | KIND_WORDS.get(item.kind, frozenset()) | airports


def words_of(text: str) -> frozenset[str]:
    return frozenset(re.findall(r"[a-z0-9]+", text.lower())) - FILLER_WORDS
