import unittest

from inventory.models import StockItem


class ToRecordTest(unittest.TestCase):
    def test_to_record_uses_the_storage_field_names(self):
        item = StockItem("AB-0001", 4, 2.5)
        self.assertEqual(item.to_record(), {"sku": "AB-0001", "qty": 4, "unit_price": 2.5})

    def test_a_record_round_trips_back_to_the_same_item(self):
        item = StockItem("AB-0001", 4, 2.5)
        copy = StockItem.from_record(item.to_record())
        self.assertEqual((copy.sku, copy.quantity, copy.price), ("AB-0001", 4, 2.5))

    def test_from_record_reads_a_stored_record(self):
        copy = StockItem.from_record({"sku": "CD-0002", "qty": 7, "unit_price": 1.5})
        self.assertEqual((copy.sku, copy.quantity, copy.price), ("CD-0002", 7, 1.5))

    def test_adjust_never_goes_below_zero(self):
        item = StockItem("AB-0001", 4, 2.5)
        self.assertEqual(item.adjust(-10), 0)

    def test_is_low_compares_against_the_reorder_point(self):
        self.assertTrue(StockItem("AB-0001", 4, 2.5).is_low())
        self.assertFalse(StockItem("AB-0001", 5, 2.5).is_low())