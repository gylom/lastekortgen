"""Ressurser for selve appen, dens underprosesser og vertsmaskinen."""
import os
from settings import PRIVATE
import shutil
import time
from threading import Lock

try:
    import psutil
except (ImportError, OSError):
    # En manglende pakke eller DLL skal ikke hindre skanning og eksport.
    psutil = None


def processes():
    parent = psutil.Process()
    result = {}
    for proc in [parent, *parent.children(recursive=True)]:
        try:
            with proc.oneshot():
                cpu = proc.cpu_times()
                result[proc.pid, proc.create_time()] = (cpu.user + cpu.system, proc.memory_info().rss)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue  # En OCR-prosess kan ha blitt avsluttet under målingen.
    return result


def size(path):
    try:
        return path.stat().st_size if path.is_file() else 0
    except OSError:
        return 0


def tree_size(path):
    return sum(size(f) for f in path.rglob('*')) if path.is_dir() else 0


def volume(path):
    v = shutil.disk_usage(path)
    return dict(total=v.total, used=v.used, free=v.free)


def storage(base, root):
    data = PRIVATE / 'data'
    archive = sum(size(f) for f in data.glob('arkiv.sqlite3*'))
    settings = max(0, tree_size(data) - archive)
    program = tree_size(PRIVATE/'resources') + sum(size(f) for f in base.iterdir()
                                                if f.suffix.lower() in {'.py','.html','.cmd','.txt','.md'})
    temp = tree_size(root)
    return dict(archive=archive, settings=settings, program=program, temp=temp,
                total=archive+settings+program+temp, volume=volume(data),
                tempVolume=volume(root) if root.stat().st_dev != data.stat().st_dev else None,
                jobs=sum(p.is_dir() for p in root.iterdir()))


class Statistics:
    def __init__(self):
        self.started = time.monotonic()
        self.lock = Lock()
        self.sample = None
        self.taken = 0

    def read(self, base, root, scans):
        with self.lock:
            if self.sample is not None and time.monotonic()-self.taken < 1:
                return self.sample
            if psutil is None:
                self.taken = time.monotonic()
                self.sample = dict(
                    cpu=None, serverCpu=None, cores=os.cpu_count(), rss=None,
                    memoryTotal=None, memoryFree=None, children=None,
                    ocr=scans.status(), disk=storage(base, root),
                    uptime=int(self.taken-self.started))
                return self.sample
            cpus = psutil.cpu_count() or 1
            before = processes()
            start = time.monotonic()
            server_cpu = psutil.cpu_percent(interval=.3)
            after = processes()
            duration = time.monotonic()-start
            cpu_secs = sum(max(0, cpu-before[key][0]) for key, (cpu, _) in after.items() if key in before)
            memory = psutil.virtual_memory()
            self.sample = dict(
                cpu=round(min(100, 100*cpu_secs/(duration*cpus)), 1),
                serverCpu=server_cpu, cores=cpus, rss=sum(rss for _,rss in after.values()),
                memoryTotal=memory.total, memoryFree=memory.available,
                children=max(0, len(after)-1), ocr=scans.status(), disk=storage(base, root),
                uptime=max(0, int(time.time()-psutil.Process(os.getpid()).create_time())))
            self.taken = time.monotonic()
            return self.sample
