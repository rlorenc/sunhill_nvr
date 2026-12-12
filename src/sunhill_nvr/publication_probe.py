"""Bounded read-only staging probes, independent of the recorder tick.

Only the supervisor owns publication, health, filesystem mutation and callbacks.
Completed results are valid for one observed file identity and never authorize
publication: the supervisor must still check activity and identity under lock.
"""
from concurrent.futures import ThreadPoolExecutor

PENDING=object()


class PublicationProbes:
    def __init__(self, inspect, *, workers=4, capacity=16):
        if type(workers) is not int or type(capacity) is not int or not 1<=workers<=4 or not workers<=capacity<=64:
            raise ValueError('invalid publication probe limits')
        self.inspect=inspect
        self.capacity=capacity
        self.pool=ThreadPoolExecutor(max_workers=workers,thread_name_prefix='publication-probe')
        self.tasks={}
        self.orphans=set()

    def _reap(self):
        self.orphans={future for future in self.orphans if not future.done()}

    def discard(self,path):
        task=self.tasks.pop(path,None)
        if task is not None:
            future=task[2]
            if not future.cancel() and not future.done():self.orphans.add(future)

    def retain(self,identities):
        for path,(_,identity,_) in list(self.tasks.items()):
            if identities.get(path)!=identity:self.discard(path)
        self._reap()

    def request(self,slug,path,identity):
        self._reap()
        task=self.tasks.get(path)
        if task is not None and task[1]!=identity:
            self.discard(path);task=None
        if task is None:
            # At most one outstanding probe per camera. A broken camera with
            # many stale files cannot fill the whole bounded queue by itself.
            if len(self.tasks)+len(self.orphans)>=self.capacity or any(t[0]==slug for t in self.tasks.values()):return PENDING
            future=self.pool.submit(self.inspect,path)
            self.tasks[path]=(slug,identity,future)
        else:future=task[2]
        if not future.done():return PENDING
        del self.tasks[path]
        return future.result()

    def invalidate(self):
        for path in list(self.tasks):self.discard(path)
        self._reap()

    def close(self):
        self.invalidate()
        # Running FFprobe has its own hard timeout. Do not wait in the
        # supervisor/maintenance path; no probe performs a write.
        self.pool.shutdown(wait=False,cancel_futures=True)
