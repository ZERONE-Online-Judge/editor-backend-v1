"""Briefly collect independent ordered-work calls; callers own every worker."""
from collections import deque
from threading import Condition, Event
from time import monotonic


class Entry:
    def __init__(self, value):
        self.value = value
        self.done = Event()
        self.assigned = False
        self.cancelled = None
        self.result = None
        self.error = None


class ToolCoalescer:
    def __init__(self, execute, check, *, maximum=4, window_seconds=.01, key=None, maximum_cohorts=3):
        self.execute, self.check = execute, check
        self.maximum, self.window = maximum, window_seconds
        self.key = key or self.key
        self.condition = Condition()
        self.pending = deque()
        self.active = 0
        self.maximum_cohorts = maximum_cohorts

    @staticmethod
    def key(value):
        p = value['payload']
        return tuple(p[k] for k in ('runtime', 'job_kind', 'catalog_id', 'catalog_digest', 'runtime_profile_id'))

    def submit(self, value):
        entry = Entry(value)
        with self.condition:
            self.pending.append(entry)
            self.condition.notify_all()
        while not entry.done.is_set():
            try:
                self.check()
            except BaseException as error:
                with self.condition:
                    entry.cancelled = error
                    if not entry.assigned:
                        self.pending.remove(entry)
                        entry.error = error
                        entry.done.set()
                    self.condition.notify_all()
            group = None
            with self.condition:
                if entry.done.is_set():
                    break
                if self.active < self.maximum_cohorts and self.pending and self.pending[0] is entry:
                    deadline = monotonic() + self.window
                    while len(self.pending) < self.maximum and monotonic() < deadline and not entry.cancelled:
                        self.condition.wait(max(0, deadline-monotonic()))
                    group = []
                    key = self.key(entry.value)
                    while self.pending and len(group) < self.maximum and self.key(self.pending[0].value) == key:
                        member = self.pending.popleft()
                        member.assigned = True
                        group.append(member)
                    self.active += 1
                else:
                    self.condition.wait(.05)
            if group is not None:
                def check():
                    self.check()
                    for member in group:
                        if member.cancelled is not None:
                            raise member.cancelled
                try:
                    check()
                    results = self.execute([member.value for member in group], check)
                    check()
                    if len(results) != len(group):
                        raise RuntimeError('Tool batch returned incomplete results')
                    errors = None
                except BaseException as error:
                    results, errors = [None] * len(group), error
                with self.condition:
                    for member, result in zip(group, results):
                        member.result, member.error = result, errors
                        member.done.set()
                    self.active -= 1
                    self.condition.notify_all()
        if entry.error is not None:
            raise entry.error
        return entry.result
