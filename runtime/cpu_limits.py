"""Per-process Linux CPU limits for HAOS and standalone containers."""
import os
from pathlib import Path

MAX_THREADS = 16


def _read(path):
    try:
        return path.read_text().strip()
    except (OSError, ValueError):
        return ''


def _groups(root, membership):
    """Walk only the process's own cgroups and visible parents.

    Docker normally mounts the container cgroup as the root. A shared
    cgroup namespace can expose a longer path and limits on its ancestors.
    """
    paths = {}
    for line in membership.splitlines():
        try:
            _, names, path = line.split(':', 2)
        except ValueError:
            continue
        if names and 'cpu' not in names.split(','):
            continue
        relative = Path(path.lstrip('/'))
        if path.startswith('/') and '..' not in relative.parts:
            paths[not names] = relative
    mounts = ((True, root), (False, root / 'cpu'), (False, root / 'cpu,cpuacct'),
              (False, root / 'cpuacct,cpu'))
    for v2, base in mounts:
        if not v2 and not base.is_dir():
            continue
        group = base / paths.get(v2, '.')
        while True:
            yield group, v2
            if group == base:
                break
            group = group.parent


def _quota(group, v2):
    if v2:
        fields = _read(group / 'cpu.max').split()
    else:
        fields = [_read(group / 'cpu.cfs_quota_us'), _read(group / 'cpu.cfs_period_us')]
    try:
        quota, period = map(int, fields)
    except ValueError:  # Includes v2 "max", missing and malformed files.
        return None
    if quota > 0 and period > 0:
        return max(1, quota // period)
    return None  # -1 is unlimited on v1.


def thread_limit(root=Path('/sys/fs/cgroup'), membership=Path('/proc/self/cgroup')):
    """Conservative whole CPU budget. Refresh at startup, view and save."""
    total = os.cpu_count()
    try:
        allowed = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        allowed = total or 1
    limit = min(MAX_THREADS, total or allowed, allowed)
    for group, v2 in _groups(root, _read(membership)):
        quota = _quota(group, v2)
        if quota:
            limit = min(limit, quota)
    return max(1, limit)
