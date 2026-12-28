"""Levetid for de midlertidige filene i én serverprosess."""
import logging
import os
import re
import shutil
import time
from collections import Counter
from contextlib import contextmanager
from threading import Lock

from fastapi import HTTPException


class JobFiles:
    def __init__(self, root, scans, ttl=7200, on_discard=None):
        self.on_discard = on_discard
        self.root = root
        self.scans = scans
        self.ttl = ttl
        self.lock = Lock()
        self.users = Counter()
        self.closing = set()
        self.deleting = set()

    @contextmanager
    def use(self, job):
        folder = self.root / job
        with self.lock:
            if (not re.fullmatch('[0-9a-f]{32}', job) or job in self.closing
                    or not folder.is_dir()):
                raise HTTPException(404, 'Jobben er avsluttet eller utløpt. Start et nytt lastekort.')
            self.users[job] += 1
        try:
            yield folder
        finally:
            with self.lock:
                self.users[job] -= 1
                if not self.users[job]:
                    del self.users[job]
                closing = job in self.closing
                if not closing:
                    os.utime(folder)
            if closing:
                self.discard(job)

    def discard(self, job, *, before=None):
        if not re.fullmatch('[0-9a-f]{32}', job):
            return
        folder = self.root / job
        with self.lock:
            if job in self.deleting:
                return
            if not folder.is_dir():
                self.closing.discard(job)
                return
            if before is not None and job not in self.closing:
                if self.users[job] or folder.stat().st_mtime > before:
                    return
            self.closing.add(job)
            if self.users[job]:
                self.scans.cancel_pending(folder)
                return  # Siste forespørsel fjerner mappen.
            self.deleting.add(job)
        try:
            if self.on_discard:
                self.on_discard(job)
            self.scans.release(folder)
            shutil.rmtree(folder)
        except OSError:
            # Windows kan holde filen åpen mens en påbegynt bakgrunnslesing fullføres.
            logging.getLogger('uvicorn.error').warning('Jobbmappen er opptatt. Prøver ved neste opprydding.')
        finally:
            with self.lock:
                self.deleting.discard(job)
                if not folder.exists():
                    self.closing.discard(job)

    def cleanup(self):
        self.scans.expire_idle()
        cutoff = time.time() - self.ttl
        for folder in self.root.iterdir():
            if folder.is_dir():
                self.discard(folder.name, before=cutoff)
