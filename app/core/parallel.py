"""Run independent database work on separate sessions, keeping request timing."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context

from app.database import SessionLocal


def run_parallel(jobs: list):
    if len(jobs) == 1:
        return [jobs[0]()]

    contexts = [copy_context() for _ in jobs]

    def wrap(index):
        return contexts[index].run(jobs[index])

    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = [pool.submit(wrap, index) for index in range(len(jobs))]
        return [future.result() for future in futures]


def with_session(fn):
    db = SessionLocal()
    try:
        return fn(db)
    finally:
        db.close()
