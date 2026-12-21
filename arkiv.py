"""Ferdige Excel-filer. En transaksjon lagrer fil og søkbare opplysninger."""
import sqlite3
import time

from settings import PRIVATE

DB = PRIVATE / 'data' / 'arkiv.sqlite3'
TTL = 30 * 86400

def connect():
    DB.parent.mkdir(exist_ok=True)
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA secure_delete=ON')
    con.execute('CREATE TABLE IF NOT EXISTS kort (id TEXT PRIMARY KEY, tid INTEGER, sender TEXT, ruter TEXT, fil BLOB)')
    con.execute('DELETE FROM kort WHERE tid <= ?', (int(time.time()) - TTL,))
    return con

def prune():
    with connect() as con:
        pass
    con.close()

def save(key, sender, routes, data):
    with connect() as con:
        con.execute('INSERT OR IGNORE INTO kort VALUES (?,?,?,?,?)',
                    (key, int(time.time()), sender, routes, data))
        saved = con.execute('SELECT fil FROM kort WHERE id=?',(key,)).fetchone()[0]
    con.close()
    return saved

def listing():
    with connect() as con:
        rows = [dict(r) for r in con.execute('SELECT id,tid,sender,ruter FROM kort ORDER BY tid DESC,rowid DESC')]
    con.close()
    return rows

def fetch(key):
    with connect() as con:
        row = con.execute('SELECT fil,tid FROM kort WHERE id=?',(key,)).fetchone()
    con.close()
    return row
