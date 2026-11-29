import logging

from inventory.models import Batch
from inventory.warehouse import Warehouse

logging.basicConfig(format="%(levelname)s %(filename)s:%(lineno)d %(message)s")

warehouse = Warehouse(["A1", "A2"])
warehouse.add_batch(Batch("AB-0001", 10, 1.5))
warehouse.add_batch(Batch("CD-0002", 4, 2.0))
print(warehouse.check_invariants())