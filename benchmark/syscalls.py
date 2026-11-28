"""Read per-process lifetime totals from strace summary output."""


def read_summary(path):
    try:
        rows = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    calls = []
    total = None
    for row in rows:
        columns = row.split()
        if len(columns) not in {5, 6} or not columns[3].isdigit():
            continue
        count = int(columns[3])
        name = columns[-1]
        if name == "total":
            total = count
        else:
            calls.append({"name": name, "calls": count})
    if total is None:
        return None
    return {"total": total, "by_syscall": sorted(calls, key=lambda item: -item["calls"])}
