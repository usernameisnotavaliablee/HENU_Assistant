"""Interpret the school seat code together with its label for all read paths."""


def seat_state(row):
    if not isinstance(row, dict) or type(row.get("status")) not in (str, int):
        return "unknown"
    status, name = str(row["status"]), row.get("status_name")
    if name is None:
        name = ""
    if not isinstance(name, str):
        return "unknown"
    if status == "0" and not name:
        return "closed"
    if status == "1":
        return "free" if name in {"", "空闲", "可用"} else "unknown"
    if status == "2" and name == "已预约":
        return "reserved"
    if name in {"使用中", "在用", "已占用"}:
        return "in_use"
    if name in {"暂停使用", "已关闭", "不可用"}:
        return "closed"
    return "unknown"
