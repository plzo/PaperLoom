"""Validated block cache: successful batches survive retries and layout-only rebuilds."""
from __future__ import annotations
from pathlib import Path
import hashlib,json,sqlite3,threading
from . import storage

_LOCK=threading.Lock()
_VERSION='translation-block-v2-glyph-math'


def _key(settings,block,context):
    # Key is about the actual source and formula mapping, not a page's mutable IDs.
    identity={'version':_VERSION,'settings':settings.fingerprint(),'text':block.text,
              'math':[(m['token'],m.get('source','')) for m in block.inline_math],
              'paper':hashlib.sha256(json.dumps(context,sort_keys=True,ensure_ascii=False).encode()).hexdigest()}
    return hashlib.sha256(json.dumps(identity,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def _connect():
    path=storage.data_root()/'translation-blocks.sqlite3'
    db=sqlite3.connect(path,timeout=15)
    db.execute('CREATE TABLE IF NOT EXISTS blocks (key TEXT PRIMARY KEY, text TEXT NOT NULL, keep_reason TEXT NOT NULL)')
    return db


def get(settings,block,context):
    key=_key(settings,block,context)
    with _LOCK:
        db=_connect()
        try:
            row=db.execute('SELECT text,keep_reason FROM blocks WHERE key=?',(key,)).fetchone()
            return {'text':row[0],'keep_reason':row[1]} if row else None
        finally:db.close()


def put(settings,block,context,text):
    if not text or any(text.count(obj['token'])!=1 for obj in block.inline_math):return
    # Unchanged source without a model decision must still go through review.
    if text.strip()==block.text.strip() and not block.keep_reason:return
    key=_key(settings,block,context)
    with _LOCK:
        db=_connect()
        try:
            with db:db.execute('INSERT OR REPLACE INTO blocks VALUES(?,?,?)',(key,text,block.keep_reason))
        finally:db.close()
