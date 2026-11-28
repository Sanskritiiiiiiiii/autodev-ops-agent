from inventory.models import StockItem

item = StockItem("AB-0001", 4, 2.5)
record = item.to_record()
print(record)