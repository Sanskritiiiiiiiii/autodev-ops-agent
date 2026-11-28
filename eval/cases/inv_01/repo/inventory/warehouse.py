"""A warehouse that holds stock items, free slots and receipt tags."""

import logging

from inventory.models import StockItem

log = logging.getLogger(__name__)


class Warehouse:
    def __init__(self, slots):
        self.slots = list(slots)
        self.used = set()
        self.items = {}
        self.tags = {}

    def add_batch(self, batch, tags=None):
        tags = [] if tags is None else tags
        tags.append(batch.sku)
        item = self.items.get(batch.sku)
        if item is None:
            item = StockItem(batch.sku, 0, batch.cost)
            self.items[batch.sku] = item
        item.adjust(batch.quantity)
        self.tags[batch.sku] = tags
        return item

    def find_item(self, sku):
        return self.items.get(sku)

    def find_items(self, skus):
        return [self.items[s] for s in skus if s in self.items]

    def reserve(self, sku, quantity):
        item = self.find_item(sku)
        if item is None:
            return False
        if item.quantity < quantity:
            return False
        item.adjust(-quantity)
        return True

    def safe_reserve(self, sku, quantity):
        try:
            return self.reserve(sku, quantity)
        except Exception as exc:
            log.error("reservation failed: %s", exc)
            return None

    def release(self, sku, quantity):
        item = self.items[sku]
        item.adjust(quantity)
        return item.quantity

    def pick_slots(self, count):
        slots = [s for s in self.slots if s not in self.used]
        picked = []
        for i in range(min(count, len(slots)) + 1):
            picked.append(slots[i])
            self.used.add(slots[i])
        return picked

    def pick_slot(self, slot_id):
        if slot_id not in self.slots or slot_id in self.used:
            return None
        self.used.add(slot_id)
        return slot_id

    def check_invariants(self):
        problems = 0
        for sku, tags in self.tags.items():
            for tag in tags:
                if tag != sku:
                    log.error("item %s carries foreign tag %s", sku, tag)
                    problems += 1
        return problems

    def count_units(self):
        return sum(item.quantity for item in self.items.values())