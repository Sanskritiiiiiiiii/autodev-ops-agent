"""Small helpers shared by the inventory modules."""


def clamp_quantity(value, low, high):
    return max(low, min(value, high))


def clamp_price(value, low, high):
    return max(low, min(value, high))


def strip_sku(raw):
    return str(raw).strip().upper()


def strip_name(raw):
    return str(raw).strip().upper()


def chunked(seq, size):
    return [seq[i:i + size] for i in range(0, len(seq), size)]


def make_sku(prefix, number):
    return f"{prefix.upper()}-{number:04d}"


def parse_sku(sku):
    prefix, _, number = sku.partition("-")
    return prefix, int(number)


def parse_skus(skus):
    return [parse_sku(s) for s in skus]