import unittest

from inventory.models import Batch
from inventory.warehouse import Warehouse


class ReserveTest(unittest.TestCase):
    def setUp(self):
        self.warehouse = Warehouse(["A1"])
        self.warehouse.add_batch(Batch("AB-0001", 10, 1.5))

    def test_reserves_available_stock(self):
        self.assertTrue(self.warehouse.reserve("AB-0001", 3))
        self.assertEqual(self.warehouse.find_item("AB-0001").quantity, 7)

    def test_refuses_more_than_is_in_stock(self):
        self.assertFalse(self.warehouse.reserve("AB-0001", 11))
        self.assertEqual(self.warehouse.find_item("AB-0001").quantity, 10)

    def test_unknown_sku_is_refused_not_an_error(self):
        self.assertFalse(self.warehouse.reserve("GHOST-0001", 1))

    def test_safe_reserve_returns_false_for_an_unknown_sku(self):
        self.assertIs(self.warehouse.safe_reserve("GHOST-0001", 1), False)

    def test_release_puts_stock_back(self):
        self.warehouse.reserve("AB-0001", 4)
        self.assertEqual(self.warehouse.release("AB-0001", 4), 10)