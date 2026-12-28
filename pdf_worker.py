"""Process entry points. PDF objects never cross a process boundary."""
from time import perf_counter
import pymupdf
from lesing import scan


def run_page(kind, path, index):
    start = perf_counter()
    times = {'ocr': 0.0}
    try:
        with pymupdf.open(path) as doc:
            page = doc[index]
            if kind == 'ocr':
                result = scan(page, times)
            else:
                pix = page.get_pixmap(matrix=pymupdf.Matrix(2.1, 2.1))
                result = pix.tobytes('png')
                del pix
        return result, start, perf_counter(), times['ocr']
    finally:
        pymupdf.TOOLS.store_shrink(100)
