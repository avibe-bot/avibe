"""Single-use reported-input ledger. Only the fixed work deadline limits duration."""
from schedule_fixed import CUT, HANDOFF, T0
import json
import math
import os
import time
from pathlib import Path


class Halt(Exception):
    pass

class Clock:
    def __init__(self, wall=time.time, mono=time.monotonic):
        self.wall, self.mono = wall, mono
        self.start = self.now()

    def now(self):
        w, m = self.wall(), self.mono()
        if not math.isfinite(w) or not math.isfinite(m): raise Halt('unknown clock')
        return w,m

    def left(self, end):
        w,m = self.now()
        return min(end-w, (end-self.start[0]) - (m-self.start[1])) - 2

    def require(self, end, seconds=0):
        if self.left(end) <= seconds: raise Halt('past admission cutoff')


class Budget:
    """Created once before the first chain, never restored or replayed after restart.
    The process owns all six chains. Call only under one event loop, in one process.
    The control directory is empty and private to an approved boot before launch.
    """
    def __init__(self, folder, clock):
        self.clock = clock
        clock.require(HANDOFF)
        if clock.now()[0] < T0: raise Halt('before T0')
        self.spent = self.issued = 0
        self.stopped = self.active = False
        self.drain_start = None
        self.path = Path(folder)/'work.jsonl'
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w', encoding='ascii') as f:
            info = os.fstat(fd)
            self.identity = info.st_dev, info.st_ino
            self.size = 0
            self.record('start', f)
        fd = os.open(self.path.parent,os.O_RDONLY)
        try: os.fsync(fd)
        finally: os.close(fd)

    def record(self, kind, handle=None):
        item = dict(kind=kind, n=self.issued, reported=self.spent)
        try:
            if handle is None:
                fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
                with os.fdopen(fd, 'a', encoding='ascii') as f:
                    self.record(kind, f)
                return
            info = os.fstat(handle.fileno())
            if (info.st_dev, info.st_ino) != self.identity or info.st_nlink != 1 or info.st_size != self.size:
                raise Halt('lost ledger')
            line = json.dumps(item) + '\n'
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
            self.size += len(line)
        except BaseException:
            self.latch()
            raise

    def _mark_drain(self):
        if self.drain_start is None:
            self.drain_start = self.clock.now()
        return self.drain_start

    def latch(self):
        self.stopped = True
        return self._mark_drain()

    def left(self):
        return self.clock.left(CUT)

    def stop(self, reason):
        self.latch()
        self.record(reason)
        raise Halt(reason)

    def check(self):
        if self.stopped: raise Halt('closed')
        if self.left() <= 0: self.stop('deadline')

    def before(self):
        self.check()
        if self.active: self.stop('overlap')
        self.active = True
        self.issued += 1
        self.record('dispatch')
        self.check()

    def settle(self, inclusive_input, drained):
        # No await between settlement and the caller's snapshot commit + check.
        if not self.active or drained is not True or type(inclusive_input) is not int or inclusive_input <= 0:
            self.stop('unknown usage or drain')
        self.spent += inclusive_input
        self.record('done')
        self.active = False

    def finished(self, inclusive_input, drained):
        self.settle(inclusive_input, drained)
        self.check()
