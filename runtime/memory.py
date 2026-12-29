"""Linux process and cgroup measurements, read only on demand."""

import os
from pathlib import Path


# PSS categories are reported by Linux smaps_rollup when available.
# Private_Dirty overlaps the PSS categories: it is a separate diagnostic.
FIELDS = {'Rss': 'rss_bytes', 'VmRSS': 'rss_bytes', 'Pss': 'pss_bytes',
          'Pss_Anon': 'pss_anon_bytes', 'Pss_File': 'pss_file_bytes',
          'Pss_Shmem': 'pss_shmem_bytes', 'Private_Dirty': 'private_dirty_bytes'}
PROCESS_FIELDS = tuple(dict.fromkeys(FIELDS.values()))


def process(pid, proc_root=Path("/proc")):
    if pid is None:
        return dict.fromkeys(PROCESS_FIELDS, 0)
    result = dict.fromkeys(PROCESS_FIELDS)
    for path in (proc_root / str(pid) / 'smaps_rollup', proc_root / str(pid) / 'status'):
        try:
            for line in Path(path).read_text().splitlines():
                k, _, value = line.partition(':')
                if k in FIELDS:
                    name = FIELDS[k]
                    if result[name] is None:
                        result[name] = int(value.split()[0]) * 1024
        except (OSError, ValueError, IndexError):
            continue
        if None not in result.values():
            break
    return result


def container(root=Path("/sys/fs/cgroup")):
    """cgroup totals and diagnostic counters, not a sum of process PSS."""
    result = dict(usage_bytes=None, limit_bytes=None, limit_state='unavailable',
                  anonymous_bytes=None, file_bytes=None, inactive_file_bytes=None,
                  working_set_bytes=None, kernel_bytes=None, oom_kills=None)
    def read(base, name):
        try:
            return (base / name).read_text().strip()
        except OSError:
            return None

    def counters(base, name):
        try:
            return {k: int(v) for k, v in (line.split() for line in (read(base, name) or '').splitlines())}
        except ValueError:
            return {}

    for base, usage, limit, v2 in (
        (root, 'memory.current', 'memory.max', True),
        (root / 'memory', 'memory.usage_in_bytes', 'memory.limit_in_bytes', False),
    ):
        try:
            used = int(read(base, usage))
        except (ValueError, TypeError):
            continue
        result['usage_bytes'] = used
        cap = read(base, limit)
        try:
            maximum = None if cap == 'max' else int(cap)
            if maximum is not None and maximum >= 1 << 60:
                maximum = None
            result.update(limit_bytes=maximum, limit_state='unlimited' if maximum is None else 'limited')
        except (ValueError, TypeError):
            pass
        stat = counters(base, 'memory.stat')
        result.update(
            anonymous_bytes=stat.get('anon' if v2 else 'total_rss'),
            file_bytes=stat.get('file' if v2 else 'total_cache'),
            inactive_file_bytes=stat.get('inactive_file' if v2 else 'total_inactive_file'),
            kernel_bytes=stat.get('kernel') if v2 else None,
            oom_kills=counters(base, 'memory.events').get('oom_kill') if v2 else None,
        )
        inactive = result['inactive_file_bytes']
        if inactive is not None:
            result['working_set_bytes'] = max(0, used - inactive)
        break
    return result


def process_index(proc_root=Path("/proc")):
    """Map all visible parent PIDs to process PIDs.

    /proc/PID/task/TID/children is optional (CONFIG_CHECKPOINT_RESTORE or
    CONFIG_PROC_CHILDREN) and only lists the children of that specific thread.
    HAOS may not expose it. /proc/PID/stat provides the real PPID instead.
    One scan is shared by every component in a dashboard update.
    """
    children = {}
    for entry in proc_root.iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            # comm can contain spaces and parentheses: the last ")" ends it.
            stat = (entry / 'stat').read_text()
            fields = stat.rpartition(')')[2].split()
            state, parent = fields[0], int(fields[1])
            if state not in ('Z', 'X'):
                children.setdefault(parent, []).append(int(entry.name))
        except (OSError, ValueError, IndexError):
            # A process can exit during the scan.
            continue
    return children


def child_pids(pid, index=None):
    if index is None:
        index = process_index()
    return sorted(index.get(pid, ()))


def tree(pid, index=None, proc_root=Path("/proc")):
    if pid is None:
        return dict(process(None), process_count=0)
    if index is None:
        index = process_index(proc_root)
    seen = set()
    stack = [pid]
    metrics = []
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        stack.extend(child_pids(current, index))
        values = process(current, proc_root)
        if all(v is None for v in values.values()) and not (proc_root / str(current)).exists():
            # Process exited after the parent scan. It has no resident memory.
            continue
        metrics.append(values)
    result = {key: sum(m[key] for m in metrics) if metrics and all(m[key] is not None for m in metrics) else None
              for key in PROCESS_FIELDS}
    result['process_count'] = len(metrics)
    return result


if __name__ == '__main__':
    values = tree(1)
    for key in ('rss_bytes', 'pss_bytes'):
        value = values[key]
        print(key, value // (1024 * 1024) if value is not None else 'n/a')
