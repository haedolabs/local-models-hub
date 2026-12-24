"""Durable host ownership for LM Studio's stored responses."""
import hashlib
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from functools import lru_cache

from . import llmshare

LIMIT = 65536
TTL = 30 * 86400
ROUTES = {'/api/v1/chat': '/hub/conversation/native', '/v1/responses': '/hub/conversation/openai'}


def path():
    return os.path.join(llmshare.SHARED, 'response-owners.sqlite3')


@contextmanager
def _open(filename):
    os.makedirs(os.path.dirname(filename), mode=0o700, exist_ok=True)
    os.close(os.open(filename, os.O_RDWR | os.O_CREAT, 0o600))
    with closing(sqlite3.connect(filename, timeout=5)) as db:
        db.execute('CREATE TABLE IF NOT EXISTS owners (digest BLOB PRIMARY KEY, host TEXT, expires INTEGER NOT NULL)')
        db.execute('CREATE INDEX IF NOT EXISTS expiration ON owners(expires)')
        # Workers draining during a deploy still insert three columns into owners.
        db.execute('CREATE TABLE IF NOT EXISTS contexts (digest BLOB PRIMARY KEY, tokens INTEGER NOT NULL)')
        for event in ('DELETE', 'UPDATE'):
            db.execute(f'''CREATE TRIGGER IF NOT EXISTS clear_on_{event} AFTER {event} ON owners
                           BEGIN DELETE FROM contexts WHERE digest=OLD.digest; END''')
        yield db


@lru_cache(maxsize=8)
def _identity(filename, upstream):
    with _open(filename) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS identity (singleton INTEGER PRIMARY KEY, seed BLOB NOT NULL)')
        db.execute('INSERT OR IGNORE INTO identity VALUES (1, randomblob(32))')
        seed = db.execute('SELECT seed FROM identity WHERE singleton=1').fetchone()[0]
    return hashlib.sha256(seed + upstream.encode()).hexdigest()


def host():
    return _identity(path(), llmshare.LMSTUDIO)


def _digest(api, response_id):
    return hashlib.sha256((api + '\0' + response_id).encode('utf-8', 'surrogatepass')).digest()


def lookup(api, response_id):
    return resolve(api, response_id)[0]


def resolve(api, response_id):
    with _open(path()) as db:
        row = db.execute('''SELECT host,tokens FROM owners LEFT JOIN contexts USING(digest)
                            WHERE digest=? AND expires>?''', (
            _digest(api, response_id), int(time.time()))).fetchone()
    return row if row and row[0] else (None, None)


def remember(api, response_id, host, tokens=None):
    now = int(time.time())
    digest = _digest(api, response_id)
    with _open(path()) as db, db:
        db.execute('DELETE FROM owners WHERE expires<=?', (now,))
        # If different hosts issued the same ID, neither may receive a continuation.
        db.execute('''INSERT INTO owners VALUES (?,?,?) ON CONFLICT(digest) DO UPDATE SET
                      host=CASE WHEN host=excluded.host THEN host END, expires=excluded.expires''',
                   (digest, host, now + TTL))
        if type(tokens) is int and 0 < tokens <= 2**31 - 1:
            db.execute('INSERT OR REPLACE INTO contexts VALUES (?,?)', (digest, tokens))
        db.execute('''DELETE FROM owners WHERE rowid IN (SELECT rowid FROM owners
                      ORDER BY expires,rowid LIMIT max(0,(SELECT count(*) FROM owners)-?))''', (LIMIT,))
