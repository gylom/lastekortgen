"""Begrenset forhåndslesing. Ingen delte PDF-objekter eller godkjenninger."""
import logging
import os
from collections import Counter
from concurrent.futures import CancelledError, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from multiprocessing import get_context
from threading import Lock
from time import monotonic

from lesing import scan_file

MAX_WORKERS = 10


def worker_count():
    default = min(4, max(1, (os.cpu_count() or 2) - 1))
    try:
        return max(1, min(MAX_WORKERS, int(os.getenv('LASTEKORT_OCR_WORKERS', default))))
    except ValueError:
        return default


class PageQueue:
    def __init__(self):
        self.workers = worker_count()
        self.configured = self.workers
        self.failed = False
        self.pool = None
        self.lock = Lock()
        self.pending = {}
        self.readers = Counter()
        self.last_read = monotonic()

    def configure(self, count):
        if type(count) is not int or not 1 <= count <= MAX_WORKERS:
            raise ValueError('Velg et heltall fra 1 til 10.')
        with self.lock:
            self.configured = count
            self.failed = False
            self._apply_if_safe()

    def _apply_if_safe(self):
        # Bytt aldri prosessgruppe mens en side fortsatt behandles.
        if (self.workers != self.configured and not self.failed
                and not self.readers and not self.pending):
            self._stop_locked()

    @property
    def window_size(self):
        return self.workers + 1 if self.workers > 1 else 1

    def _submit(self, window):
        with self.lock:
            if self.workers == 1:
                return None
            if self.pool is None:
                self.pool = ProcessPoolExecutor(max_workers=self.workers,
                                                mp_context=get_context('spawn'))
            # Et oppslag gjelder én privat PDF-fil og en side, aldri bare et sidetall.
            # Fjern gamle, ferdige svar før nye sider legges i kø.
            limit = self.workers * 4
            for key in list(self.pending):
                if len(self.pending) + len(window) <= limit:
                    break
                if key not in window and self.pending[key].done():
                    del self.pending[key]
            for key in window:
                if key not in self.pending:
                    if key != window[0] and len(self.pending) >= limit:
                        break  # Prioriter sider som faktisk er etterspurt.
                    self.pending[key] = self.pool.submit(scan_file, *key)
            return self.pending[window[0]]

    def read(self, window, serial):
        """Tell også pågående sider som leses uten underprosesser."""
        with self.lock:
            self.readers[window[0]] += 1
        try:
            page = self._read(window)
            return serial(*window[0]) if page is None else page
        finally:
            with self.lock:
                key = window[0]
                self.readers[key] -= 1
                if not self.readers[key]:
                    del self.readers[key]
                self.last_read = monotonic()
                self._apply_if_safe()

    def _read(self, window):
        try:
            future = self._submit(window)
        except (OSError, RuntimeError):
            self._disable()
            return None
        if future is None:
            return None
        try:
            return future.result()
        except (BrokenProcessPool, CancelledError):
            self._disable()
            return None
        finally:
            with self.lock:
                if self.pending.get(window[0]) is future:
                    del self.pending[window[0]]

    def _disable(self):
        with self.lock:
            if self.workers == 1:
                return
            self.workers = 1
            self.failed = True
            logging.getLogger('uvicorn.error').exception(
                'Parallell OCR er utilgjengelig. Leser én side om gangen.')
            if self.pool is not None:
                self.pool.shutdown(wait=False, cancel_futures=True)
                self.pool = None
            self.pending.clear()

    def _stop_locked(self):
        self.pending.clear()
        if self.pool is not None:
            self.pool.shutdown(wait=True, cancel_futures=True)
            self.pool = None
        if not self.failed:
            self.workers = self.configured

    def release(self, folder):
        """Frigi denne jobben uten å avbryte andre brukeres lesing."""
        with self.lock:
            for key in list(self.pending):
                if key[0].parent == folder and key not in self.readers:
                    self.pending.pop(key).cancel()
            if not self.pending and not self.readers:
                self._stop_locked()

    def expire_idle(self, seconds=60):
        with self.lock:
            if not self.readers and self.pool is not None and monotonic()-self.last_read >= seconds:
                self._stop_locked()

    def status(self):
        with self.lock:
            return dict(limit=self.workers, configured=self.configured, fallback=self.failed,
                        pool=self.pool is not None, readers=len(self.readers),
                        waiting=sum(not f.done() for f in self.pending.values()),
                        ready=sum(f.done() for f in self.pending.values()))

    def close(self):
        with self.lock:
            self._stop_locked()
