"""Persistent Kept webhook delivery records used for print deduplication."""

import hashlib
import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Optional


class DeliveryStoreError(RuntimeError):
    """The delivery ledger cannot be read or updated."""


class KeptDeliveryStore:
    DEFAULT_RETENTION = 10_000

    def __init__(self, path: Optional[str] = None):
        memory = os.environ.get('LABEL_MEMORY_FILE', 'saved_labels.json')
        default = Path(memory).with_name('kept_webhook_deliveries.sqlite3')
        self.path = Path(path or os.environ.get(
            'KEPT_WEBHOOK_DELIVERY_FILE', str(default)))
        self.lock = threading.Lock()
        self._initialized = False

    def _retention_limit(self) -> int:
        raw = os.environ.get(
            'KEPT_WEBHOOK_DELIVERY_RETENTION', str(self.DEFAULT_RETENTION))
        try:
            limit = int(raw)
        except ValueError:
            raise DeliveryStoreError(
                'KEPT_WEBHOOK_DELIVERY_RETENTION must be an integer') from None
        if limit < 1:
            raise DeliveryStoreError(
                'KEPT_WEBHOOK_DELIVERY_RETENTION must be positive')
        return limit

    def _connect(self) -> sqlite3.Connection:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(str(self.path), timeout=5)
            connection.execute('PRAGMA journal_mode=WAL')
            connection.execute('PRAGMA synchronous=FULL')
            return connection
        except OSError as exc:
            raise DeliveryStoreError(
                f'Could not open Kept delivery ledger: {exc}') from exc

    def _initialize(self) -> None:
        try:
            with self._transaction() as connection:
                connection.execute(
                    '''
                    CREATE TABLE IF NOT EXISTS deliveries (
                        delivery TEXT PRIMARY KEY,
                        body_hash TEXT NOT NULL,
                        state TEXT NOT NULL,
                        job_id INTEGER,
                        created_at TEXT NOT NULL,
                        completed_at TEXT
                    )
                    '''
                )
                connection.execute(
                    '''
                    CREATE TABLE IF NOT EXISTS webhook_jobs (
                        id TEXT PRIMARY KEY,
                        delivery TEXT,
                        event TEXT,
                        kind TEXT,
                        name TEXT,
                        http_status INTEGER NOT NULL,
                        success INTEGER NOT NULL,
                        error TEXT,
                        message TEXT,
                        job_id INTEGER,
                        replayed INTEGER NOT NULL DEFAULT 0,
                        test INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        completed_at TEXT NOT NULL
                    )
                    '''
                )
        except sqlite3.Error as exc:
            raise DeliveryStoreError(
                f'Could not initialize Kept delivery ledger: {exc}') from exc

    def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        self._initialize()
        self._initialized = True

    @contextmanager
    def _transaction(self):
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    @staticmethod
    def body_hash(raw_body: bytes) -> str:
        return hashlib.sha256(raw_body).hexdigest()

    def claim(self, delivery: str, body_hash: str, created_at: str) -> Optional[dict]:
        """Create an in-flight claim or return the previous matching claim."""
        self._ensure_initialized()
        try:
            with self._transaction() as connection:
                row = connection.execute(
                    'SELECT delivery, body_hash, state, job_id FROM deliveries '
                    'WHERE delivery = ?',
                    (delivery,),
                ).fetchone()
                if row is not None:
                    if row[1] != body_hash:
                        raise ValueError('Kept-Delivery was reused with another body')
                    return {
                        'delivery': row[0], 'body_hash': row[1],
                        'state': row[2], 'job_id': row[3],
                    }
                connection.execute(
                    'INSERT INTO deliveries '
                    '(delivery, body_hash, state, created_at) VALUES (?, ?, ?, ?)',
                    (delivery, body_hash, 'in_progress', created_at),
                )
                return None
        except sqlite3.Error as exc:
            raise DeliveryStoreError(
                f'Could not claim Kept delivery: {exc}') from exc

    def complete(self, delivery: str, job_id: int, completed_at: str) -> None:
        self._ensure_initialized()
        try:
            with self._transaction() as connection:
                updated = connection.execute(
                    'UPDATE deliveries SET state = ?, job_id = ?, completed_at = ? '
                    'WHERE delivery = ?',
                    ('complete', job_id, completed_at, delivery),
                ).rowcount
                if updated != 1:
                    raise DeliveryStoreError('Kept delivery claim is missing')
                limit = self._retention_limit()
                connection.execute(
                    '''
                    DELETE FROM deliveries
                    WHERE rowid IN (
                        SELECT rowid FROM deliveries
                        ORDER BY created_at DESC, delivery DESC
                        LIMIT -1 OFFSET ?
                    )
                    ''',
                    (limit,),
                )
        except sqlite3.Error as exc:
            raise DeliveryStoreError(
                f'Could not complete Kept delivery: {exc}') from exc

    def abandon(self, delivery: str) -> None:
        self._ensure_initialized()
        try:
            with self._transaction() as connection:
                connection.execute(
                    'DELETE FROM deliveries WHERE delivery = ? AND state = ?',
                    (delivery, 'in_progress'),
                )
        except sqlite3.Error as exc:
            raise DeliveryStoreError(
                f'Could not abandon Kept delivery: {exc}') from exc

    def record_job(
        self,
        job: dict,
    ) -> None:
        """Persist the final result of one received webhook request."""
        self._ensure_initialized()
        try:
            with self._transaction() as connection:
                connection.execute(
                    '''
                    INSERT INTO webhook_jobs (
                        id, delivery, event, kind, name, http_status, success,
                        error, message, job_id, replayed, test, created_at,
                        completed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ''',
                    (
                        job['id'],
                        job.get('delivery'),
                        job.get('event'),
                        job.get('kind'),
                        job.get('name'),
                        job['http_status'],
                        int(job['success']),
                        job.get('error'),
                        job.get('message'),
                        job.get('job_id'),
                        int(job.get('replayed', False)),
                        int(job.get('test', False)),
                        job['created_at'],
                        job['completed_at'],
                    ),
                )
                limit = self._retention_limit()
                connection.execute(
                    '''
                    DELETE FROM webhook_jobs
                    WHERE rowid IN (
                        SELECT rowid FROM webhook_jobs
                        ORDER BY created_at DESC, rowid DESC
                        LIMIT -1 OFFSET ?
                    )
                    ''',
                    (limit,),
                )
        except sqlite3.Error as exc:
            raise DeliveryStoreError(
                f'Could not record Kept webhook job: {exc}') from exc

    def list_jobs(self) -> list[dict]:
        """Return recorded webhook jobs, most recent first."""
        self._ensure_initialized()
        try:
            with self._transaction() as connection:
                rows = connection.execute(
                    '''
                    SELECT id, delivery, event, kind, name, http_status, success,
                           error, message, job_id, replayed, test, created_at,
                           completed_at
                    FROM webhook_jobs
                    ORDER BY created_at DESC, rowid DESC
                    '''
                ).fetchall()
            keys = (
                'id', 'delivery', 'event', 'kind', 'name', 'http_status',
                'success', 'error', 'message', 'job_id', 'replayed', 'test',
                'created_at', 'completed_at',
            )
            return [
                {
                    key: bool(value) if key in ('success', 'replayed', 'test')
                    else value
                    for key, value in zip(keys, row)
                }
                for row in rows
            ]
        except sqlite3.Error as exc:
            raise DeliveryStoreError(
                f'Could not list Kept webhook jobs: {exc}') from exc
