from inventory.warehouse import Warehouse

warehouse = Warehouse(["A1", "A2", "A3"])
picked = warehouse.pick_slots(3)
print(picked)