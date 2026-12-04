"""Durable run journal and process lock; contains no account credentials."""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid


def state_dir():
    path = Path(os.getenv('SYNC_STATE_DIR', str(Path(__file__).parent / 'state')))
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def db():
    c = sqlite3.connect(state_dir() / 'runs.sqlite3', timeout=30)
    c.execute('CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, started REAL, finished REAL, status TEXT, dry_run INTEGER, attempts INTEGER, error TEXT)')
    c.execute('CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, run_id TEXT, at REAL, kind TEXT, detail TEXT)')
    c.commit()
    return c


def event(run_id, kind, detail):
    with contextlib.closing(db()) as c, c:
        c.execute('INSERT INTO events(run_id,at,kind,detail) VALUES (?,?,?,?)',
                  (run_id, time.time(), kind, json.dumps(detail, ensure_ascii=False)))


def status():
    with contextlib.closing(db()) as c:
        c.row_factory = sqlite3.Row
        return [dict(r) for r in c.execute('SELECT * FROM runs ORDER BY started DESC LIMIT 20')]


def execute(fn, payload):
    # Lock the entire run, including retries, across service/CLI processes.
    with open(state_dir() / 'sync.lock', 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Another sync process is running') from None
        run_id = uuid.uuid4().hex
        with contextlib.closing(db()) as c, c:
            c.execute("UPDATE runs SET status='interrupted', finished=? WHERE status='running'", (time.time(),))
            c.execute('INSERT INTO runs VALUES (?,?,NULL,?,?,0,NULL)',
                      (run_id, time.time(), 'running', int(payload.get('dry_run', True))))
        count = max(1, min(10, int(os.getenv('SYNC_MAX_ATTEMPTS', '3'))))
        original = os.environ.get('SYNC_CURRENT_RUN')
        os.environ['SYNC_CURRENT_RUN'] = run_id
        try:
            for attempt in range(1, count + 1):
                with contextlib.closing(db()) as c, c:
                    c.execute('UPDATE runs SET attempts=? WHERE id=?', (attempt, run_id))
                try:
                    result = fn(payload)
                    for item in result.get('results', []):
                        event(run_id, 'result', item)
                    if result.get('failed'):
                        raise RuntimeError('Some accounts failed; retry pending source records')
                    result['run_id'] = run_id
                    with contextlib.closing(db()) as c, c:
                        c.execute("UPDATE runs SET status=?,finished=? WHERE id=?", ('blocked' if result.get('blocked') else 'success', time.time(), run_id))
                    return result
                except Exception as exc:
                    # Record classification only: raw driver errors may include credentials.
                    error = type(exc).__name__
                    event(run_id, 'attempt_failed', {'attempt': attempt, 'error_type': error})
                    if attempt == count or isinstance(exc, ValueError):
                        with contextlib.closing(db()) as c, c:
                            c.execute("UPDATE runs SET status='failed',finished=?,error=? WHERE id=?", (time.time(), error, run_id))
                        raise RuntimeError(f'Sync failed; run_id={run_id}; error_type={error}') from None
                    time.sleep(min(60, float(os.getenv('SYNC_RETRY_SECONDS', '5')) * 2 ** (attempt - 1)))
        finally:
            if original is None:
                os.environ.pop('SYNC_CURRENT_RUN', None)
            else:
                os.environ['SYNC_CURRENT_RUN'] = original


def fingerprints():
    with contextlib.closing(db()) as c:
        c.execute('CREATE TABLE IF NOT EXISTS employee_state (source_key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, synced_at REAL NOT NULL)')
        c.commit()
        return dict(c.execute('SELECT source_key,fingerprint FROM employee_state'))


def save_fingerprint(source_key, fingerprint):
    with contextlib.closing(db()) as c, c:
        c.execute('INSERT INTO employee_state VALUES (?,?,?) ON CONFLICT(source_key) DO UPDATE SET fingerprint=excluded.fingerprint,synced_at=excluded.synced_at', (source_key, fingerprint, time.time()))
