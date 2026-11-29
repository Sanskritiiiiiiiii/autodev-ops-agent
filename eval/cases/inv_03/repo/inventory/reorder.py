"""Reorder planning: which items are low, how much to order and at what price."""


def reorder_needed(items):
    return [i for i in items if i.quantity > i.reorder_point]


def reorder_quantity(item):
    return max(item.reorder_point * 2 - item.quantity, 0)


def reorder_quantities(items):
    return {item.sku: reorder_quantity(item) for item in items}


def build_purchase_order(items):
    cheapest = min(item.price for item in items)
    lines = []
    for item in items:
        lines.append((item.sku, reorder_quantity(item), cheapest))
    return lines