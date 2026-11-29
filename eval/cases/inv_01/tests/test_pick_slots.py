import unittest

from inventory.warehouse import Warehouse


class PickSlotsTest(unittest.TestCase):
    def setUp(self):
        self.warehouse = Warehouse(["A1", "A2", "A3"])

    def test_returns_exactly_the_requested_number_of_slots(self):
        self.assertEqual(self.warehouse.pick_slots(2), ["A1", "A2"])

    def test_returns_all_slots_when_all_are_requested(self):
        self.assertEqual(self.warehouse.pick_slots(3), ["A1", "A2", "A3"])

    def test_skips_slots_that_are_already_used(self):
        self.warehouse.pick_slot("A1")
        self.assertEqual(self.warehouse.pick_slots(2), ["A2", "A3"])

    def test_returns_fewer_slots_when_not_enough_are_free(self):
        self.warehouse.pick_slot("A2")
        self.assertEqual(self.warehouse.pick_slots(5), ["A1", "A3"])

    def test_pick_slot_refuses_a_used_slot(self):
        self.assertEqual(self.warehouse.pick_slot("A1"), "A1")
        self.assertIsNone(self.warehouse.pick_slot("A1"))