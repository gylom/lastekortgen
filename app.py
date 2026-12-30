from functools import wraps
from ocr_ko import MAX_WORKERS, PageQueue
from jobber import JobFiles
from statistikk import Statistics
import shutil
from threading import RLock

import hashlib
import logging
import sqlite3
from fastapi import Depends
from admin_auth import admin
from settings import PRIVATE, RESOURCES, PROFILE
from openpyxl import Workbook
import json
import os
import re
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from zipfile import BadZipFile

import pymupdf
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
import uvicorn

import asyncio
from contextlib import asynccontextmanager, suppress, ExitStack
from datetime import datetime
import arkiv
import kort
from lesing import engine
from pdf_worker import run_page
from ytelse import Measurements
from time import perf_counter

@asynccontextmanager
async def lifespan(app):
    async def cleanup():
        ticks = 0
        while True:
            await asyncio.sleep(15)
            ticks += 1
            try:
                await asyncio.to_thread(jobs.cleanup)
                if ticks % 240 == 0:
                    await asyncio.to_thread(arkiv.prune)
            except Exception:
                logging.getLogger('uvicorn.error').exception('Feil under automatisk opprydding')
    arkiv.prune()
    async def monitor():
        while True:
            try:
                await asyncio.to_thread(measurements.sample)
            except Exception:
                logging.getLogger('uvicorn.error').warning('Ytelsesmåling utilgjengelig')
            await asyncio.sleep(.5)
    sampler = asyncio.create_task(monitor())
    task = asyncio.create_task(cleanup())
    try:
        yield
    finally:
        sampler.cancel()
        with suppress(asyncio.CancelledError):
            await sampler
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await asyncio.to_thread(scans.close)

measurements = Measurements()
scans = PageQueue(measurements)
worker_settings_lock = RLock()
statistics = Statistics()
app=FastAPI(lifespan=lifespan,docs_url=None,redoc_url=None)
# Windows laster startmodulen på nytt i hver OCR-prosess. Bare serveren åpner databasen.
if __name__ != '__mp_main__':
    (PRIVATE/'temp').mkdir(exist_ok=True)
    temp=TemporaryDirectory(prefix='lastekort-',dir=PRIVATE/'temp')
    root=Path(temp.name)
    jobs=JobFiles(root, scans, on_discard=measurements.discard)
    if not kort.DB.exists(): kort.import_routes(RESOURCES/'postnummer.xlsx')

    with sqlite3.connect(kort.DB) as con:
        con.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value INTEGER NOT NULL)")
        con.execute("INSERT OR IGNORE INTO settings VALUES ('skip_local',1)")
        con.execute("INSERT OR IGNORE INTO settings VALUES ('show_previews',1)")
        con.execute("CREATE TABLE IF NOT EXISTS mail_settings (id INTEGER PRIMARY KEY, revision INTEGER NOT NULL, templates TEXT NOT NULL)")
        choice = con.execute("SELECT value FROM settings WHERE key='ocr_workers'").fetchone()
        if choice and type(choice[0]) is int and 1 <= choice[0] <= MAX_WORKERS:
            scans.configure(choice[0])

        con.execute("CREATE TABLE IF NOT EXISTS zones (zone INTEGER PRIMARY KEY, sheet TEXT NOT NULL)")
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='destinations'").fetchone():
            con.executemany("INSERT OR IGNORE INTO zones VALUES (?,?)",kort.ZONES.items())
            con.execute("CREATE TABLE destinations (name TEXT PRIMARY KEY COLLATE NOCASE)")
            con.executemany("INSERT INTO destinations VALUES (?)",[(s,) for s in kort.SHEETS])

def skip_local():
    with sqlite3.connect(kort.DB) as con:
        return bool(con.execute("SELECT value FROM settings WHERE key='skip_local'").fetchone()[0])

def show_previews():
    with sqlite3.connect(kort.DB) as con:
        row = con.execute("SELECT value FROM settings WHERE key='show_previews'").fetchone()
    return row is None or bool(row[0])

pdf_lock = RLock()

def using_job(fn):
    @wraps(fn)
    def guarded(*args, **kwargs):
        with jobs.use(kwargs['job'] if 'job' in kwargs else args[0]):
            return fn(*args, **kwargs)
    return guarded

def serialized_pdf(fn):
    @wraps(fn)
    def locked(*args, **kwargs):
        with pdf_lock:
            return fn(*args, **kwargs)
    return locked

@app.exception_handler(ValueError)
async def invalid(request,exc):
    return JSONResponse({'detail':str(exc)},status_code=400)

from fastapi.staticfiles import StaticFiles
app.mount('/bilder', StaticFiles(directory=RESOURCES/'bilder'),name='bilder')

@app.get('/')
def home(): return FileResponse(kort.BASE/'index.html',headers={'Cache-Control':'no-store'})

@app.get('/health')
def health():
    return {'status': 'ok', 'version': '21', 'ocr': bool(engine())}

@app.get('/oppsett')
def config(): return dict(ark=kort.destinations(),ruter=kort.routes(),ocr=bool(engine()),
    terminal=PROFILE['terminal'],aliases=PROFILE['aliases'],exportSheet=PROFILE['export_sheet'])

def manifest(folder):
    return json.loads((folder/'vedlegg.json').read_text(encoding='utf-8'))

def store_files(folder, files, existing=()):
    entries=list(existing)
    count=sum(e['count'] for e in entries)
    known={e['sha256'] for e in entries}
    skipped=[]
    with ExitStack() as rollback:
        for name,source in files:
            filename=uuid4().hex+'.pdf'
            path=folder/filename
            rollback.callback(path.unlink,missing_ok=True)
            hasher=hashlib.sha256()
            # Kopier i små blokker, også når et vedlegg allerede ligger på disk.
            with path.open('xb') as out:
                while chunk := source.read(256*1024):
                    if out.tell()+len(chunk)>50*1024**2:
                        raise ValueError('Hvert vedlegg kan være inntil 50 MB.')
                    hasher.update(chunk)
                    out.write(chunk)
            digest=hasher.hexdigest()
            if digest in known:
                path.unlink()
                skipped.append(name)
                continue
            known.add(digest)
            try:
                with pymupdf.open(path,filetype='pdf') as doc:
                    if doc.needs_pass or not len(doc): raise ValueError()
                    size=len(doc)
            except Exception as e: raise ValueError(f'Uleselig PDF: {name}') from e
            count+=size
            if count>250: raise ValueError('Velg maksimalt 250 PDF-sider per jobb etter at identiske vedlegg er fjernet.')
            entries.append(dict(name=name,file=filename,count=size,sha256=digest))
        if not entries: raise ValueError('Velg minst ett vedlegg.')
        tmp=folder/'vedlegg.tmp'
        tmp.write_text(json.dumps(entries,ensure_ascii=False),encoding='utf-8')
        tmp.replace(folder/'vedlegg.json')
        rollback.pop_all()
    return dict(id=folder.name,count=count,skipped=skipped,attachments=[dict(name=e['name'],count=e['count']) for e in entries])

def read_files(files):
    for f in files:
        yield f.filename or 'Vedlegg.pdf', f.file

@serialized_pdf
def start(files):
    folder=root/uuid4().hex
    folder.mkdir()
    try:
        return store_files(folder,files)
    except Exception:
        shutil.rmtree(folder,ignore_errors=True)
        raise

@app.post('/pdf')
def upload(file:list[UploadFile]=File(...),sender:str=Form(''),containers:str=Form('{}')):
    if not sender.strip(): raise ValueError('Velg eller skriv inn avsender før start.')
    try: selected=json.loads(containers)
    except ValueError: selected=None
    options=config()
    if not isinstance(selected,dict) or not any(
        sheet in options["ark"] and isinstance(value,str) and value.strip() for sheet,value in selected.items()
    ): raise ValueError('Fyll inn minst ett containernummer før start.')
    local_posts=(RESOURCES/'lokalgods.txt').read_text(encoding='utf-8-sig').split()
    if not all(re.fullmatch('[0-9]{4}',post) for post in local_posts):
        raise ValueError('Lokalgodslisten må inneholde firesifrede postnumre.')
    started=perf_counter()
    result=start(read_files(file))
    result.update(showPreviews=show_previews(),skipLocal=skip_local(),localPosts=local_posts,routes=options['ruter'],sheets=options['ark'])
    (root/result['id']/'ark.json').write_text(json.dumps(result['sheets']),encoding='utf-8')
    folder=root/result['id']
    measurements.prepare(folder,manifest(folder),perf_counter()-started,scans.workers)
    return result

@app.post('/jobb/{job}/vedlegg')
@using_job
@serialized_pdf
def append_files(job:str,expected:int,file:list[UploadFile]=File(...)):
    folder=folder_for(job)
    entries=manifest(folder)
    if sum(e['count'] for e in entries)!=expected:
        raise HTTPException(409,'Sidetallet har endret seg. Kontroller vedleggene før nytt forsøk.')
    started=perf_counter()
    result=store_files(folder,read_files(file),entries)
    if result['count'] != expected:
        measurements.prepare(folder,manifest(folder),perf_counter()-started,scans.workers,append=True)
    return result

@app.post('/jobb/{job}/uten-vedlegg/{position}')
@using_job
@serialized_pdf
def without_attachment(job:str,position:int,expected:int):
    folder=folder_for(job)
    entries=manifest(folder)
    if expected!=sum(e['count'] for e in entries):
        raise HTTPException(409,'Vedleggene har endret seg.')
    if not 0<=position<len(entries) or len(entries)<2:
        raise ValueError('Jobben må ha minst ett vedlegg.')
    def kept():
        for i,entry in enumerate(entries):
            if i!=position:
                with (folder/entry['file']).open('rb') as source:
                    yield entry['name'],source
    started=perf_counter()
    result=start(kept())
    (root/result['id']/'ark.json').write_bytes((folder/'ark.json').read_bytes())
    folder=root/result['id']
    measurements.prepare(folder,manifest(folder),perf_counter()-started,scans.workers,
                         previous=job,removed=(sum(e['count'] for e in entries[:position]),entries[position]['count']))
    return result

# Addresses and message text stay in the private settings database.
# Keep existing recipient lists and templates when the set of Excel sheets changes.
MAIL_ORIGINAL = ('Bergen', 'Stavanger', 'Oslo', 'Trondheim')
MAIL_FIELDS = {'type': 12, 'to': 1500, 'cc': 1500, 'subject': 250, 'body': 4000}


def mail_sources(con):
    zones = {}
    for zone, sheet in con.execute('SELECT zone, sheet FROM zones ORDER BY zone'):
        zones.setdefault(sheet, []).append(zone)
    aliases = {'Oslo Export': 'Oslo Eksport', **PROFILE['aliases']}
    return [dict(sheet=sheet, label=aliases.get(sheet, sheet), zones=zones.get(sheet, []))
            for sheet, in con.execute('SELECT name FROM destinations ORDER BY rowid')]


def mail_defaults(name, sheet, active):
    return dict(type='Tralle' if name == 'Stavanger' else 'Container',
                to='', cc='', body='', active=active, sheet=sheet,
                subject='FG | SANDEFJORD - ' + ('ALNABRU' if name == 'Oslo' else name.upper())
                        + ' | {type}: {nummer}')


def mail_state(con):
    sources = mail_sources(con)
    row = con.execute('SELECT revision, templates FROM mail_settings WHERE id=1').fetchone()
    stored = json.loads(row[1]) if row else {}
    routes = {}
    # Legacy records only have the five template fields. Add links on read,
    # so no database rewrite is needed when the server is updated.
    for name in dict.fromkeys([*MAIL_ORIGINAL, *stored]):
        sheet = next((item['sheet'] for item in sources if item['label'] == name), name)
        entry = mail_defaults(name, sheet, name in MAIL_ORIGINAL)
        entry.update(stored.get(name, {}))
        for field in ('to', 'cc'):
            entry[field] = mail_addresses(entry[field])
        routes[name] = entry
    names = {name.casefold() for name in routes}
    for source in sources:
        name, sheet = source['label'], source['sheet']
        if name.casefold() not in names and sheet.casefold() not in names:
            routes[name] = mail_defaults(name, sheet, False)
            names.add(name.casefold())
    return dict(revision=row[0] if row else 0, routes=routes, sources=sources)


def mail_addresses(text):
    addresses = []
    for item in re.split('[,;]', text):
        address = item.strip()
        if not address:
            continue
        if len(address) > 254 or not re.fullmatch(
                r"[A-Za-z0-9_+'-]+(?:\.[A-Za-z0-9_+'-]+)*@"
                r"(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}", address):
            raise ValueError('Kontroller e-postadressene. Skill flere adresser med semikolon.')
        addresses.append(address)
    return '; '.join(addresses)


def validate_mail(routes, state):
    existing = state['routes']
    if not isinstance(routes, dict) or not existing.keys() <= routes.keys():
        raise ValueError('Destinasjonslisten er endret. Åpne Mail Settings på nytt.')
    sources = {item['sheet'] for item in state['sources']}
    result = {}
    seen = set()
    for name, row in routes.items():
        if (not name.strip() or name.strip() != name or len(name) > 80
                or re.search(r'[\x00-\x1f\x7f]', name)
                or name.casefold() in seen
                or (name not in existing and name.casefold() in ('__proto__', 'constructor', 'prototype'))):
            raise ValueError('Velg et unikt navn på inntil 80 tegn.')
        seen.add(name.casefold())
        if not isinstance(row, dict) or set(row) != set(MAIL_FIELDS) | {'active','sheet'}:
            raise ValueError(f'Ugyldig e-postmal for {name}.')
        sheet = row['sheet']
        if type(row['active']) is not bool or not isinstance(sheet, str):
            raise ValueError(f'Kontroller status og kobling for {name}.')
        if sheet not in sources and sheet != existing.get(name, {}).get('sheet'):
            raise ValueError(f'Velg en gyldig destinasjon fra Lastesoner for {name}.')
        fields = dict(active=row['active'], sheet=sheet)
        for key, limit in MAIL_FIELDS.items():
            value = row[key]
            if not isinstance(value, str) or len(value) > limit:
                raise ValueError(f'Kontroller lengden på {key} for {name}. Maks {limit} tegn.')
            if key == 'body':
                value = value.replace('\r\n','\n').replace('\r','\n')
            if re.search(r'[\x00-\x1f\x7f]', value.replace('\n','') if key == 'body' else value):
                raise ValueError(f'Ugyldig tegn i {key} for {name}.')
            if key in ('to', 'cc'):
                value = mail_addresses(value)
                if len(value) > limit:
                    raise ValueError(f'For mange adresser for {name}.')
            fields[key] = value if key == 'body' else value.strip()
        if fields['type'] not in ('Tralle','Container') or not fields['subject']:
            raise ValueError(f'Kontroller enhet og emne for {name}.')
        result[name] = fields
    return result


def load_mail():
    with sqlite3.connect(kort.DB) as con:
        con.execute('BEGIN')
        return mail_state(con)


@app.get('/mail/settings')
def read_mail():
    state = load_mail()
    sources = {item['sheet'] for item in state['sources']}
    active = {name: row for name, row in state['routes'].items() if row['active']}
    for row in active.values():
        if row['sheet'] not in sources:
            row['sheet'] = ''
    return JSONResponse(dict(revision=state['revision'], routes=active),
                        headers={'Cache-Control':'no-store'})


@app.get('/admin/mail', dependencies=[Depends(admin)])
def edit_mail():
    return JSONResponse(load_mail(), headers={'Cache-Control':'no-store'})


@app.put('/admin/mail', dependencies=[Depends(admin)])
def save_mail(body: dict):
    revision = body.get('revision')
    with sqlite3.connect(kort.DB) as con:
        con.execute('BEGIN IMMEDIATE')
        state = mail_state(con)
        if (type(revision) is not int or revision != state['revision']
                or body.get('sources') != state['sources']):
            raise HTTPException(409, 'E-postmaler eller lastesoner er endret. Åpne Mail Settings på nytt.')
        templates = validate_mail(body.get('routes'), state)
        con.execute('INSERT OR REPLACE INTO mail_settings (id, revision, templates) VALUES (1, ?, ?)',
                    (revision + 1, json.dumps(templates, ensure_ascii=False)))
    return dict(revision=revision+1, routes=templates, sources=state['sources'])


@app.get('/admin/statistikk',dependencies=[Depends(admin)])
def stats():
    return JSONResponse(dict(statistics.read(kort.BASE,root,scans),performance=measurements.latest),headers={'Cache-Control':'no-store'})

@app.get('/admin',dependencies=[Depends(admin)])
def admin_info():
    with sqlite3.connect(kort.DB) as con:
        return dict(showPreviews=show_previews(),skipLocal=skip_local(),ocr=scans.status(),ark=kort.destinations(),soner=kort.zones(),postnumre=dict(con.execute('SELECT post,zone FROM routes')))

@app.put('/admin/ocr-workers',dependencies=[Depends(admin)])
def set_ocr_workers(body:dict):
    count = body.get('workers')
    if type(count) is not int or not 1 <= count <= MAX_WORKERS:
        raise ValueError('Velg et heltall fra 1 til 10.')
    with worker_settings_lock:
        with sqlite3.connect(kort.DB) as con:
            con.execute("INSERT OR REPLACE INTO settings VALUES ('ocr_workers', ?)", (count,))
        scans.configure(count)
        return scans.status()

@app.put('/admin/show-previews',dependencies=[Depends(admin)])
def set_previews(enabled:bool):
    with sqlite3.connect(kort.DB) as con:
        con.execute("INSERT OR REPLACE INTO settings VALUES ('show_previews',?)",(int(enabled),))
    return {'enabled':enabled}

@app.put('/admin/skip-local',dependencies=[Depends(admin)])
def set_skip_local(enabled:bool):
    with sqlite3.connect(kort.DB) as con:
        con.execute("UPDATE settings SET value=? WHERE key='skip_local'",(int(enabled),))
    return {'enabled':enabled}

@app.put('/admin/sonekart',dependencies=[Depends(admin)])
def replace_zone_map(body:dict):
    requested=body.get('after')
    if not isinstance(requested,dict): raise ValueError('Ugyldig sonekart.')
    with sqlite3.connect(kort.DB) as con:
        con.execute('BEGIN IMMEDIATE')
        before={str(z):dest for z,dest in con.execute('SELECT zone,sheet FROM zones')}
        if before!=body.get('before'): raise HTTPException(409,'Lastesonene er endret. Åpne Admin på nytt før du lagrer.')
        destinations={d for d, in con.execute('SELECT name FROM destinations')}
        if any(not re.fullmatch(r'0|[1-9][0-9]{0,4}',z) or not isinstance(dest,str) or dest not in destinations for z,dest in requested.items()):
            raise ValueError('Ugyldig lastesone eller destinasjon.')
        con.execute('DELETE FROM zones')
        con.executemany('INSERT INTO zones VALUES (?,?)',[(int(z),dest) for z,dest in requested.items()])
    return {'saved':True}

@app.delete('/admin/destinasjoner',dependencies=[Depends(admin)])
def delete_destination(name:str,body:dict):
    with sqlite3.connect(kort.DB) as con:
        con.execute('BEGIN IMMEDIATE')
        if not con.execute('SELECT 1 FROM destinations WHERE name=? COLLATE BINARY',(name,)).fetchone():
            raise HTTPException(404,'Destinasjonen finnes ikke.')
        zones=[z for z, in con.execute('SELECT zone FROM zones WHERE sheet=? ORDER BY zone',(name,))]
        if zones!=body.get('zones'):
            raise HTTPException(409,'Lastesonene er endret. Åpne Admin på nytt og kontroller sonene.')
        con.execute('DELETE FROM zones WHERE sheet=?',(name,))
        con.execute('DELETE FROM destinations WHERE name=?',(name,))
    return {'deleted':name}

@app.post('/admin/destinasjoner',dependencies=[Depends(admin)])
def save_destination(body:dict):
    name=body.get('name')
    zones=body.get('zones')
    if not isinstance(name,str) or not name.strip() or len(name)>31 or re.search(r"[\x00-\x1f\[\]:*?/\\]",name) or name.strip("' ")!=name:
        raise ValueError('Velg et gyldig Excel-arknavn på 1–31 tegn.')
    if not isinstance(zones,list) or not all(type(z) is int and 0<=z<=99999 for z in zones):
        raise ValueError('Oppgi lastesonene som heltall.')
    reserved={'history','lokalt','uten varelinjer','diverse','materiell','adr-rid-2021 tilpasset','alle un-numre uten redigering','side 2 i lastekortet','br.veiledning'}
    with sqlite3.connect(kort.DB) as con:
        con.execute('BEGIN IMMEDIATE')
        existing=[r[0] for r in con.execute('SELECT name FROM destinations')]
        if body.get('create'):
            if name.casefold() in reserved|{s.casefold() for s in existing}: raise ValueError('Arknavnet er opptatt.')
            con.execute('INSERT INTO destinations VALUES (?)',(name,))
        elif name not in existing: raise ValueError('Ukjent destinasjon.')
        con.execute('DELETE FROM zones WHERE sheet=?',(name,))
        con.executemany('INSERT OR REPLACE INTO zones VALUES (?,?)',[(z,name) for z in set(zones)])
    return {'name':name}

@app.put('/admin/zones/{zone}',dependencies=[Depends(admin)])
def change_zone(zone:int,sheet:str):
    if zone not in kort.zones() or sheet not in kort.destinations(): raise ValueError('Velg en gyldig sone og destinasjon.')
    with sqlite3.connect(kort.DB) as con:
        con.execute('UPDATE zones SET sheet=? WHERE zone=?',(sheet,zone))
    return {'sheet':sheet}

@app.put('/admin/post/{post}',dependencies=[Depends(admin)])
def edit_post(post:str,zone:int):
    if not re.fullmatch('[0-9]{4}',post) or zone not in kort.zones():
        raise ValueError('Velg fire sifre og en gyldig lastesone.')
    with sqlite3.connect(kort.DB) as con:
        con.execute('INSERT OR REPLACE INTO routes VALUES (?,?)',(post,zone))
    return {'post':post,'zone':zone}

@app.get('/admin/importmal',dependencies=[Depends(admin)])
def template():
    wb=Workbook()
    sheet=wb.active
    sheet.title='Postnummer'
    sheet.append(['post_nr','lastesone_nr'])
    with sqlite3.connect(kort.DB) as con:
        for n,(post,zone) in enumerate(con.execute('SELECT post,zone FROM routes ORDER BY post'),2):
            sheet.append([post,zone])
            sheet.cell(n,1).number_format='@'
    sheet.freeze_panes='A2'
    sheet.column_dimensions['A'].width=18
    sheet.column_dimensions['B'].width=20
    guide=wb.create_sheet('Veiledning')
    for line in ['Første ark inneholder gjeldende liste. Rediger eller legg til rader der.',
                 'post_nr: fire sifre. Behold nuller først, for eksempel 0001.',
                 'lastesone_nr: sonenummer fra listen under.',
                 'Opplasting erstatter hele postnummerlisten. Behold alle rader som fortsatt gjelder.']:
        guide.append([line])
    for zone,name in sorted(kort.zones().items()): guide.append([zone,name])
    guide.column_dimensions['A'].width=95
    stream=BytesIO()
    wb.save(stream)
    return Response(stream.getvalue(), media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                    headers={'Content-Disposition':'attachment; filename=Postnummer-importmal.xlsx'})

@app.post('/ruter',dependencies=[Depends(admin)])
def replace(file:UploadFile=File(...)):
    data=file.file.read(5*1024**2+1)
    if len(data)>5*1024**2: raise ValueError('Maksimal listestørrelse er 5 MB.')
    try: return {'antall':kort.import_routes(BytesIO(data))}
    except (BadZipFile,KeyError,OSError) as e: raise ValueError('Velg en gyldig Excel-liste (.xlsx).') from e

@app.post('/jobb/{job}/avslutt',status_code=204)
def end_job(job:str):
    jobs.discard(job)
    return Response(status_code=204)

@app.post('/jobb/{job}/aktiv',status_code=204)
@using_job
def keep_alive(job:str):
    return Response(status_code=204)

def folder_for(job):
    if not re.fullmatch(r'[a-f0-9]{32}',job) or not (root/job).is_dir(): raise HTTPException(404,'Jobben finnes ikke.')
    return root/job

def page_window(job, n, limit=1):
    # Filene er uforanderlige. Ved fjerning av et vedlegg opprettes en ny jobb.
    folder=folder_for(job)
    result=[]
    if n>0:
        for entry in manifest(folder):
            if n>entry['count']:
                n-=entry['count']
                continue
            path=folder/entry['file']
            for i in range(n-1,entry['count']):
                result.append((path,i))
                if len(result)==limit: return result
            n=1
    if not result: raise HTTPException(404,'Ukjent side.')
    return result

@app.get('/jobb/{job}/{n}/bilde')
@using_job
def image(job:str,n:int,automatic:bool=False):
    window=page_window(job,n)
    image=scans.read(window,read_serial,kind='image',priority=1 if automatic else 0)
    return Response(image,media_type='image/png',headers={'Cache-Control':'no-store'})

@serialized_pdf
def read_serial(kind,path,index):
    return run_page(kind,path,index)

@app.get('/jobb/{job}/{n}/les')
@using_job
def extract(job:str,n:int):
    window=page_window(job,n,scans.window_size)
    try:
        return scans.read(window,read_serial)
    except Exception as exc:
        logging.getLogger('uvicorn.error').exception('OCR feilet på side %d', n)
        note=str(exc) if isinstance(exc,ValueError) else 'OCR kunne ikke starte eller lese siden. Se feilen i PyCharm-terminalen.'
        return dict(post='',land='',rows=[],address='',note=note,kind='feil',review=True)

@app.post('/jobb/{job}/poeng')
@using_job
def points(job:str,body:dict):
    count=sum(e['count'] for e in manifest(folder_for(job)))
    pages=body.get('pages',[])
    if [p.get('n') for p in pages]!=list(range(1,count+1)):
        raise ValueError('Alle PDF-sider må kontrolleres.')
    started=perf_counter()
    sheets=kort.sheet_cells(pages,body.get('containers',{}),body.get('sender',''),json.loads((folder_for(job)/'ark.json').read_text(encoding='utf-8')))
    result=[]
    for sheet,cells in sheets.items():
        total=kort.sheet_points(cells)
        result.append(dict(sheet=sheet,number=str(body['containers'][sheet]).strip(),
                           points=format(total,'f'),over=total>1000,**kort.markings(cells)))
    measurements.finish(job,pages,body.get('timing'),perf_counter()-started)
    scans.release(root/job)
    return result

@app.post('/jobb/{job}/excel')
@using_job
@serialized_pdf
def output(job:str,body:dict):
    count=sum(e['count'] for e in manifest(folder_for(job)))
    pages=body.get('pages',[])
    if [p.get('n') for p in pages]!=list(range(1,count+1)): raise ValueError('Alle PDF-sider må kontrolleres.')
    data=kort.generate(pages,body.get('containers',{}),body.get('sender',''),json.loads((folder_for(job)/'ark.json').read_text(encoding='utf-8')))
    key=hashlib.sha256((job+json.dumps(body,sort_keys=True,ensure_ascii=False)).encode()).hexdigest()
    labels=', '.join(f'{s} ({v})' for s,v in body['containers'].items() if str(v).strip())
    data=arkiv.save(key,body['sender'],labels,data)
    scans.release(root/job)
    return Response(data,media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                    headers={'Content-Disposition':'attachment; filename=Lastekort.xlsx'})

@app.get('/arkiv')
def history(): return arkiv.listing()

@app.get('/arkiv/{key}')
def archived_file(key:str):
    row=arkiv.fetch(key)
    if not row: raise HTTPException(404,'Lastekortet er utløpt eller finnes ikke.')
    stamp=datetime.fromtimestamp(row['tid']).strftime('%Y-%m-%d')
    return Response(row['fil'],media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                    headers={'Content-Disposition':f'attachment; filename="Lastekort-{stamp}.xlsx"'})

if __name__=='__main__':
    from logging.handlers import RotatingFileHandler
    import tempfile
    (PRIVATE/'logs').mkdir(exist_ok=True)
    tempfile.tempdir = str(PRIVATE/'temp')
    handler = RotatingFileHandler(PRIVATE/'logs'/'server.log', maxBytes=2_000_000,
                                  backupCount=3, encoding='utf-8')
    logging.basicConfig(level=logging.INFO, handlers=[handler,logging.StreamHandler()],
                        format='%(asctime)s %(levelname)s %(message)s')
    if not (PRIVATE/'admin.json').is_file():
        raise SystemExit('Create the administrator password with admin_auth.py before startup.')
    uvicorn.run(app,host='127.0.0.1',port=8765,workers=1,access_log=False,
                log_config=None,proxy_headers=False)
