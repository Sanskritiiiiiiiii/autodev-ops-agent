import unittest

from inventory.models import StockItem
from inventory.reorder import build_purchase_order, reorder_needed


class ReorderNeededTest(unittest.TestCase):
    def setUp(self):
        self.low = StockItem("AB-0001", 2, 2.5)
        self.also_low = StockItem("CD-0002", 1, 4.0)
        self.ok = StockItem("EF-0003", 9, 1.5)

    def test_returns_only_items_below_their_reorder_point(self):
        items = [self.low, self.ok, self.also_low]
        self.assertEqual(reorder_needed(items), [self.low, self.also_low])

    def test_returns_nothing_when_every_item_is_stocked(self):
        self.assertEqual(reorder_needed([self.ok]), [])

    def test_an_item_exactly_at_its_reorder_point_is_not_low(self):
        at_point = StockItem("GH-0004", 5, 3.0)
        self.assertEqual(reorder_needed([at_point]), [])

    def test_purchase_order_prices_every_line_at_the_cheapest_price(self):
        order = build_purchase_order(reorder_needed([self.low, self.ok, self.also_low]))
        self.assertEqual(order, [("AB-0001", 8, 2.5), ("CD-0002", 9, 2.5)])

    def test_a_purchase_order_can_be_built_when_every_item_is_low(self):
        order = build_purchase_order(reorder_needed([self.low, self.also_low]))
        self.assertEqual([line[0] for line in order], ["AB-0001", "CD-0002"])