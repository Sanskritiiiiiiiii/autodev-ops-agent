import logging

from inventory.models import Batch
from inventory.warehouse import Warehouse

logging.basicConfig(format="%(levelname)s %(filename)s:%(lineno)d %(message)s")

warehouse = Warehouse(["A1", "A2"])
warehouse.add_batch(Batch("AB-0001", 10, 1.5))
print(warehouse.safe_reserve("AB-0001", 3))
print(warehouse.safe_reserve("GHOST-0001", 2))