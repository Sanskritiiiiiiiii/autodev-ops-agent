import unittest

from inventory.models import Batch
from inventory.warehouse import Warehouse


class AddBatchTest(unittest.TestCase):
    def setUp(self):
        self.warehouse = Warehouse(["A1", "A2"])

    def test_adding_a_batch_creates_the_item_with_its_quantity(self):
        item = self.warehouse.add_batch(Batch("AB-0001", 10, 1.5))
        self.assertEqual((item.sku, item.quantity), ("AB-0001", 10))

    def test_a_second_batch_for_the_same_sku_adds_to_the_quantity(self):
        self.warehouse.add_batch(Batch("AB-0001", 10, 1.5))
        item = self.warehouse.add_batch(Batch("AB-0001", 5, 1.5))
        self.assertEqual(item.quantity, 15)

    def test_each_sku_keeps_its_own_tag_list(self):
        self.warehouse.add_batch(Batch("AB-0001", 10, 1.5))
        self.warehouse.add_batch(Batch("CD-0002", 4, 2.0))
        self.assertEqual(self.warehouse.tags["AB-0001"], ["AB-0001"])
        self.assertEqual(self.warehouse.tags["CD-0002"], ["CD-0002"])

    def test_check_invariants_finds_no_problem_after_two_batches(self):
        self.warehouse.add_batch(Batch("AB-0001", 10, 1.5))
        self.warehouse.add_batch(Batch("CD-0002", 4, 2.0))
        self.assertEqual(self.warehouse.check_invariants(), 0)

    def test_tags_given_by_the_caller_are_kept(self):
        self.warehouse.add_batch(Batch("AB-0001", 10, 1.5), tags=["fragile"])
        self.assertEqual(self.warehouse.tags["AB-0001"], ["fragile", "AB-0001"])