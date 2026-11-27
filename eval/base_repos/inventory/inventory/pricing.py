"""Price calculations for stock items and orders."""


def net_price(price, rate):
    value = price * (1 - rate)
    return round(value, 2)


def gross_price(price, rate):
    value = price * (1 + rate)
    return round(value, 2)


def apply_discount(total, percent):
    return round_money(total * (100 - percent) / 100)


def apply_discounts(total, percents):
    for percent in percents:
        total = apply_discount(total, percent)
    return total


def line_total(item, quantity):
    return round_money(item.price * quantity)


def order_total(lines):
    total = sum(line_total(item, quantity) for item, quantity in lines)
    return round_money(total)


def round_money(value):
    return round(value, 2)