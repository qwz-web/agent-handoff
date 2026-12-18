def accepted(events):
    """按到达顺序返回需要计数的回执行号。"""
    seen = set()
    result = []
    for row in events:
        key = row["req"]
        if key in seen:
            continue
        seen.add(key)
        if row["status"] == "ok":
            result.append(row["event"])
    return result
