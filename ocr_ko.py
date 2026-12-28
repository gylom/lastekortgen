"""Begrenset forhåndslesing. Ingen delte PDF-objekter eller godkjenninger."""
import logging
import os
from collections import Counter
from concurrent.futures import Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from multiprocessing import get_context
from threading import Condition
from time import monotonic

from pdf_worker import run_page

MAX_WORKERS = 10


def worker_count():
    default = min(4, max(1, (os.cpu_count() or 2) - 1))
    try:
        return max(1, min(MAX_WORKERS, int(os.getenv('LASTEKORT_OCR_WORKERS', default))))
    except ValueError:
        return default


class PageQueue:
    """One global CPU budget. Only dispatch work when a process is free.

    Priorities: requested OCR / operator image, automatic preview,
    then speculative OCR read-ahead. FIFO within each class. Only OCR is retained.
    """
    def __init__(self, metrics=None):
        self.metrics = metrics
        self.workers = self.configured = worker_count()
        self.failed = False
        self.pool = None
        self.lock = Condition()
        self.pending = {}   # OCR only, keyed by immutable path and page
        self.readers = Counter()
        self.waiting = {}   # result future -> (priority, kind, path, index)
        self.running = {}
        self.last_read = monotonic()

    def configure(self, count):
        if type(count) is not int or not 1 <= count <= MAX_WORKERS:
            raise ValueError('Velg et heltall fra 1 til 10.')
        with self.lock:
            self.configured = count
            self.failed = False
            self._apply_if_safe()

    def _apply_if_safe(self):
        if (self.workers != self.configured and not self.failed and
                not self.readers and not self.pending and not self.running):
            self._stop_locked()

    @property
    def window_size(self):
        return self.workers * 2 if self.workers > 1 else 1

    def _pump(self):
        # Called under the condition lock. Do not fill the executor's FIFO
        # with speculative work that would block newly requested pages.
        while self.waiting and len(self.running) < self.workers and not self.failed:
            images = sum(t[1] == 'image' for t in self.running.values())
            cap = min(2, max(1, self.workers - 1))
            candidates = (f for f,t in self.waiting.items()
                          if t[1] == 'ocr' or images < cap)
            target = min(candidates, key=lambda f:self.waiting[f][0], default=None)
            if target is None:
                return
            task = self.waiting.pop(target)
            try:
                if self.pool is None:
                    self.pool = ProcessPoolExecutor(max_workers=self.workers,
                                                    mp_context=get_context('spawn'))
                worker = self.pool.submit(run_page, *task[1:])
            except (OSError, RuntimeError) as exc:
                self._disable()
                target.set_exception(BrokenProcessPool(str(exc)))
                return
            self.running[target] = task
            worker.add_done_callback(lambda f, dest=target: self._complete(dest, f))

    def _complete(self, target, worker):
        with self.lock:
            self.running.pop(target)
            try:
                value = worker.result()
            except BrokenProcessPool as exc:
                self._disable()
                target.set_exception(exc)
            except BaseException as exc:
                target.set_exception(exc)
            else:
                target.set_result(value)
            self.last_read = monotonic()
            self._pump()
            self.lock.notify_all()

    def _disable(self):
        self.failed = True
        self.workers = 1
        logging.getLogger('uvicorn.error').exception(
            'Prosessgruppen er utilgjengelig. Leser én side om gangen.')
        if self.pool is not None:
            self.pool.shutdown(wait=False, cancel_futures=True)
            self.pool = None
        for f in self.waiting:
            f.set_exception(BrokenProcessPool())
        self.waiting.clear()
        self.pending.clear()

    def _submit(self, window, kind, priority):
        if self.failed:
            return None
        key = window[0]
        if kind == 'image':
            target = Future()
            self.waiting[target] = (priority, kind, *key)
        else:
            limit = self.workers * 4
            for old, future in list(self.pending.items()):
                if len(self.pending) + len(window) <= limit:
                    break
                if old not in window and old not in self.readers and future.done():
                    del self.pending[old]
            for k in window:
                if k not in self.pending:
                    if k != key and len(self.pending) >= limit:
                        break
                    f = self.pending[k] = Future()
                    self.waiting[f] = (0 if k == key else 2, kind, *k)
            target = self.pending[key]
            if target in self.waiting:
                self.waiting[target] = (0, kind, *key)
        self._pump()
        return target

    def read(self, window, serial, kind='ocr', priority=0):
        future = None
        key = window[0]
        with self.lock:
            self.readers[key] += 1
        try:
            with self.lock:
                future = self._submit(window, kind, priority)
            try:
                value = future.result() if future is not None else None
            except BrokenProcessPool:
                value = None
            if value is None:
                value = serial(kind, *key)
            result, start, end, ocr = value
            if self.metrics is not None:
                self.metrics.work(key, kind, start, end, ocr, self.workers)
            return result
        finally:
            with self.lock:
                if kind == 'ocr' and self.pending.get(key) is future:
                    self.pending.pop(key, None)
                self.readers[key] -= 1
                if not self.readers[key]:
                    del self.readers[key]
                self.last_read = monotonic()
                self._apply_if_safe()
                self.lock.notify_all()

    def _stop_locked(self):
        # No executor callbacks may be outstanding at a blocking shutdown.
        assert not self.running and not self.waiting
        self.pending.clear()
        if self.pool is not None:
            self.pool.shutdown(wait=True, cancel_futures=True)
            self.pool = None
        if not self.failed:
            self.workers = self.configured

    def cancel_pending(self, folder):
        # Running native calls must finish. Remove speculative work immediately
        # so a cancelled upload never keeps feeding the process pool.
        with self.lock:
            for key, f in list(self.pending.items()):
                if key[0].parent == folder and f in self.waiting and key not in self.readers:
                    del self.pending[key]
                    del self.waiting[f]
                    f.cancel()

    def release(self, folder):
        """Discard unneeded lookahead, wait for this job's open files on Windows."""
        with self.lock:
            for key, f in list(self.pending.items()):
                if key[0].parent == folder and key not in self.readers:
                    del self.pending[key]
                    if self.waiting.pop(f, None) is not None:
                        f.cancel()
            self.lock.wait_for(lambda: not any(t[2].parent == folder
                                                for t in self.running.values()))
            if not (self.pending or self.readers or self.running or self.waiting):
                self._stop_locked()

    def expire_idle(self, seconds=60):
        with self.lock:
            if (not self.readers and not self.running and not self.waiting
                    and self.pool is not None and monotonic()-self.last_read >= seconds):
                self._stop_locked()

    def status(self):
        with self.lock:
            return dict(limit=self.workers, configured=self.configured, fallback=self.failed,
                        pool=self.pool is not None, readers=len(self.readers),
                        waiting=len(self.running)+len(self.waiting),
                        ready=sum(f.done() for f in self.pending.values()))

    def close(self):
        with self.lock:
            self.lock.wait_for(lambda: not self.running and not self.waiting)
            self._stop_locked()
