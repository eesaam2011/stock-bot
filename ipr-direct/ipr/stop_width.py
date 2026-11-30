"""Unrounded structural stop width for admission and historical comparison."""
from .display_levels import normalized_price


def passes_minimum_stop_width(entry, structural_stop):
    try:
        entry = normalized_price(entry)
        stop = normalized_price(structural_stop)
    except ValueError:
        return False
    if not 0 < stop < entry:
        return False
    return (entry - stop) * 100 >= entry
