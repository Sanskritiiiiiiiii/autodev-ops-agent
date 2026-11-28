from inventory.models import StockItem
from inventory.reorder import build_purchase_order, reorder_needed

items = [
    StockItem("AB-0001", 2, 2.5),
    StockItem("CD-0002", 1, 4.0),
    StockItem("EF-0003", 0, 1.5),
]
needed = reorder_needed(items)
order = build_purchase_order(needed)
print(order)