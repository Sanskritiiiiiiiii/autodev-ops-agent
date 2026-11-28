def average_temperature(readings):
    return sum(readings) / len(readings)


def summarize_day(readings):
    return {"average": average_temperature(readings)}


report = summarize_day([])
print(report)