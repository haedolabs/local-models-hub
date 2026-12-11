"""Durable host ownership for LM Studio's stored responses."""
import hashlib
import os
import sqlite3
import time
from contextlib import closing
from functools import lru_cache

from . import llmshare

LIMIT = 65536
TTL = 30 * 86400
ROUTES = {'/api/v1/chat': '/hub/conversation/native', '/v1/responses': '/hub/conversation/openai'}


def path():
    return os.path.join(llmshare.SHARED, 'response-owners.sqlite3')


def _open(filename):
    os.makedirs(os.path.dirname(filename), mode=0o700, exist_ok=True)
    os.close(os.open(filename, os.O_RDWR | os.O_CREAT, 0o600))
    db = sqlite3.connect(filename, timeout=5)
    try:
        db.execute('CREATE TABLE IF NOT EXISTS owners (digest BLOB PRIMARY KEY, host TEXT, expires INTEGER NOT NULL)')
        db.execute('CREATE INDEX IF NOT EXISTS expiration ON owners(expires)')
    except Exception:
        db.close()
        raise
    return db


@lru_cache(maxsize=8)
def _identity(filename, upstream):
    with closing(_open(filename)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS identity (singleton INTEGER PRIMARY KEY, seed BLOB NOT NULL)')
        db.execute('INSERT OR IGNORE INTO identity VALUES (1, randomblob(32))')
        seed = db.execute('SELECT seed FROM identity WHERE singleton=1').fetchone()[0]
    return hashlib.sha256(seed + upstream.encode()).hexdigest()


def host():
    return _identity(path(), llmshare.LMSTUDIO)


def _digest(api, response_id):
    return hashlib.sha256((api + '\0' + response_id).encode('utf-8', 'surrogatepass')).digest()


def lookup(api, response_id):
    with closing(_open(path())) as db:
        row = db.execute('SELECT host FROM owners WHERE digest=? AND expires>?', (
            _digest(api, response_id), int(time.time()))).fetchone()
    return row[0] if row else None


def remember(api, response_id, host):
    now = int(time.time())
    with closing(_open(path())) as db, db:
        db.execute('DELETE FROM owners WHERE expires<=?', (now,))
        # If different hosts issued the same ID, neither may receive a continuation.
        db.execute('''INSERT INTO owners VALUES (?,?,?) ON CONFLICT(digest) DO UPDATE SET
                      host=CASE WHEN host=excluded.host THEN host END, expires=excluded.expires''',
                   (_digest(api, response_id), host, now + TTL))
        db.execute('''DELETE FROM owners WHERE rowid IN (SELECT rowid FROM owners
                      ORDER BY expires,rowid LIMIT max(0,(SELECT count(*) FROM owners)-?))''', (LIMIT,))
