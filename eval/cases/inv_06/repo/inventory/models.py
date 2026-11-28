"""Data classes for stock items and incoming batches."""


FIELD_MAP = {"sku": "sku", "quantity": "qty", "price": "unit_price"}


class StockItem:
    def __init__(self, sku, quantity, price, reorder_point=5):
        self.sku = sku
        self.quantity = quantity
        self.price = price
        self.reorder_point = reorder_point

    def to_record(self):
        return {
            FIELD_MAP["sku"]: self.sku,
            FIELD_MAP["quantity"]: self.quantity,
            FIELD_MAP["price"]: self.price,
        }

    @classmethod
    def from_record(cls, record):
        return cls(
            record[FIELD_MAP["sku"]],
            record[FIELD_MAP["quantity"]],
            record[FIELD_MAP["price"]],
        )

    def is_low(self):
        return self.quantity < self.reorder_point

    def adjust(self, delta):
        self.quantity = max(0, self.quantity + delta)
        return self.quantity


class Batch:
    def __init__(self, sku, quantity, cost):
        self.sku = sku
        self.quantity = quantity
        self.cost = cost

    def total_cost(self):
        return self.quantity * self.cost