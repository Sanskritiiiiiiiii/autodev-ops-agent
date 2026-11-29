"""Plain-text stock reports."""

from inventory.pricing import round_money


def format_row(item):
    return f"{item.sku:<10}{item.quantity:>5}{item.price:>9.2f}"


def format_rows(items):
    return [format_row(item) for item in items]


def stock_report(items):
    header = f"{'SKU':<10}{'QTY':>5}{'PRICE':>9}"
    rows = format_rows(items)
    value = round_money(sum(item.quantity * item.price for item in items))
    return "\n".join([header, *rows, f"total value: {value:.2f}"])