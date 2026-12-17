from datetime import datetime
import json
from pathlib import Path
from tempfile import NamedTemporaryFile


def load_store(path):
    path = Path(path)
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not all(isinstance(v, list) for v in data.values()):
        raise ValueError(f"累计库格式异常，停止覆盖: {path}")
    return data


def save_store(path, data):
    path = Path(path)
    f = NamedTemporaryFile(dir=path.parent, delete=False, encoding="utf-8", mode="w")
    tmp = Path(f.name)
    try:
        with f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def ts_of(item):
    return int(datetime.strptime(item["time"], "%Y-%m-%d %H:%M").timestamp())


def merge(old, new, cutoff_ts):
    records = {}
    legacy = {}
    for item in [*old, *new]:
        if ts_of(item) + 59 < cutoff_ts:
            continue
        key = (item["time"], item.get("sender", ""), item.get("text", ""))
        if item.get("mid"):
            # 老快照没有消息 ID，同一条历史记录只认领一次。
            identity = (item["time"], str(item["mid"]))
            if key in records:
                records[identity] = records.pop(key)
            legacy.setdefault(key, identity)
            key = identity
        else:
            key = legacy.get(key, key)
        prior = records.get(key)
        if prior is None or len(item.get("ctx") or "") > len(prior.get("ctx") or ""):
            records[key] = item
        if item.get("mid") and not records[key].get("mid"):
            records[key] = dict(records[key], mid=item["mid"])
    return sorted(records.values(), key=lambda x: x["time"])


def combine_groups(old, fresh, cutoff):
    # 群名可变，用括号内的群号匹配，优先显示最新名称。
    names = {}
    result = {}
    for source in (old, fresh):
        for label, items in source.items():
            gid = label.rsplit(" (", 1)[-1]
            previous = result.pop(names.get(gid, label), [])
            names[gid] = label
            merged = merge(previous, items, cutoff)
            if merged:
                result[label] = merged
    return result
