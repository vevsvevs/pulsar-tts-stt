"""Linux process and cgroup measurements, read only on demand."""

import os
from pathlib import Path


def process(pid):
    if pid is None:
        return {'rss_bytes': 0, 'pss_bytes': 0}
    result = {'rss_bytes': None, 'pss_bytes': None}
    for path in (f'/proc/{pid}/smaps_rollup', f'/proc/{pid}/status'):
        try:
            for line in Path(path).read_text().splitlines():
                k, _, value = line.partition(':')
                if k in ('Rss', 'VmRSS', 'Pss'):
                    name = 'pss_bytes' if k == 'Pss' else 'rss_bytes'
                    if result[name] is None:
                        result[name] = int(value.split()[0]) * 1024
        except (OSError, ValueError, IndexError):
            continue
        if None not in result.values():
            break
    return result


def container():
    for usage, limit in (
        ('/sys/fs/cgroup/memory.current', '/sys/fs/cgroup/memory.max'),
        ('/sys/fs/cgroup/memory/memory.usage_in_bytes', '/sys/fs/cgroup/memory/memory.limit_in_bytes'),
    ):
        try:
            used = int(Path(usage).read_text().strip())
            cap = Path(limit).read_text().strip()
            maximum = None if cap == 'max' else int(cap)
            if maximum is not None and maximum >= 1 << 60:
                maximum = None
            return {'usage_bytes': used, 'limit_bytes': maximum}
        except (OSError, ValueError):
            continue
    return {'usage_bytes': None, 'limit_bytes': None}


def child_pids(pid):
    # The gateway creates children from the event-loop thread.
    try:
        return [int(n) for n in Path(f'/proc/{pid}/task/{pid}/children').read_text().split()]
    except (OSError, ValueError):
        return []


def tree(pid):
    metrics = [process(pid)] + [tree(p) for p in child_pids(pid)]
    return {key: sum(m[key] for m in metrics) if all(m[key] is not None for m in metrics) else None
            for key in ('rss_bytes', 'pss_bytes')}


if __name__ == '__main__':
    values = tree(1)
    for key, value in values.items():
        print(key, value // (1024 * 1024) if value is not None else 'n/a')
