"""Volatile counters for the current jobs and one anonymous completed scan."""
from collections import defaultdict
from datetime import datetime
from threading import Lock
from time import perf_counter
import os
from statistikk import processes, psutil


class Measurements:
    def __init__(self):
        self.lock = Lock()
        self.active = {}
        self.latest = None
        self.previous = None

    def prepare(self, folder, entries, seconds, workers, append=False, previous=None, removed=None):
        # Manifest 'file' is a server-generated random identifier. Never retain
        # upload names, page contents, sender, routes or container numbers.
        with self.lock:
            old = self.active.get(previous if previous else folder.name)
            carry = old if (previous or append) else None
            pages = {}
            for item in entries:
                for i in range(item['count']):
                    pages[folder/item['file'], i] = len(pages)+1
            work = list(carry['work']) if carry else []
            if removed:
                offset, count = removed
                work = [(n if n <= offset else n-count, *rest) for n,*rest in work
                        if n <= offset or n > offset+count]
            self.active[folder.name] = dict(finished=False,
                pages=pages, prep=seconds+(carry['prep'] if carry else 0),
                work=work, workers=workers,
                peaks=carry['peaks'].copy() if carry else [None,None])

    def discard(self, job):
        with self.lock:
            self.active.pop(job, None)

    def work(self, key, kind, start, end, ocr, workers):
        with self.lock:
            state = self.active.get(key[0].parent.name)
            if state and not state['finished'] and key in state['pages']:
                state['workers'] = workers
                state['work'].append((state['pages'][key], kind, start, end, ocr))

    def sample(self):
        if psutil is None:
            return
        with self.lock:
            ids = {k for k,v in self.active.items() if not v['finished']}
        if not ids:
            self.previous = None
            return
        now, current = perf_counter(), processes()
        ram = sum(v[1] for v in current.values())
        cpu = None
        if self.previous:
            before, old = self.previous
            seconds = sum(max(0, v[0]-old.get(k, v)[0]) for k,v in current.items())
            cpu = round(min(100, 100*seconds / max(.001, now-before) / (os.cpu_count() or 1)),1)
        self.previous = now, current
        with self.lock:
            for key in ids.intersection(self.active):
                peaks = self.active[key]['peaks']
                if cpu is not None:
                    peaks[0] = max(peaks[0] or 0, cpu)
                peaks[1] = max(peaks[1] or 0, ram)

    def finish(self, job, pages, timing, validation):
        if not isinstance(timing, dict):
            return
        # Client measurements are optional. Never include arbitrary payloads.
        def number(key, maximum):
            n = timing.get(key)
            return n if type(n) in (float,int) and 0 <= n <= maximum else 0
        with self.lock:
            state = self.active.get(job)
            if not state or state['finished'] or len(pages) != len(state['pages']):
                return
            state['finished'] = True
            count = len(pages)
            skipped = sum(bool(p.get('excluded') or p.get('dest') in ('Lokalt','Uten varelinjer')) for p in pages)
            manual = int(number('manual', count))
            elapsed = number('elapsed', 31536000)
            pause = number('pause', elapsed)
            work = state['work']
            totals = defaultdict(float)
            events = []
            ocr = images = parse = 0.0
            reads = renders = 0
            for n, kind, start, end, inner in work:
                duration = end-start
                totals[n] += duration
                if kind == 'ocr':
                    ocr += inner
                    parse += max(0,duration-inner)
                    reads += 1
                    events.extend(((start,1),(end,-1)))
                else:
                    images += duration
                    renders += 1
            active = peak = 0
            for _,delta in sorted(events):
                active += delta
                peak = max(peak,active)
            slow = max(totals, key=totals.get, default=None)
            self.latest = dict(
                completed=datetime.now().astimezone().isoformat(timespec='seconds'),
                pages=count, processed=count-skipped, skipped=skipped, manual=manual,
                workers=state['workers'], activeWorkers=peak, preparation=state['prep'],
                ocr=ocr, renders=renders, previews=images, reads=reads,
                extraction=parse+validation+number('validation',elapsed),
                delay=number('delay',elapsed), avgOcr=ocr/reads if reads else None,
                avgPreview=images/renders if renders else None,
                slowPage=slow, slowTime=totals.get(slow), cpu=state['peaks'][0],
                ram=state['peaks'][1], automatic=elapsed-pause,
                elapsed=elapsed, pause=pause, manualMode=timing.get('manualMode') is True)
