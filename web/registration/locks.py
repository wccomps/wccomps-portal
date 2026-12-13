from collections.abc import Iterator
from contextlib import contextmanager
from typing import cast

from django.db import connection, transaction

from core.utils import advisory_lock

# Arbitrary, but fixed (and not prepare_database's): every holder asks for the same lock.
SCHOOL_LIST_LOCK_ID = 7_261_640_002
SCHOOL_LIST_BUSY = "The school list is being updated. Try again shortly."


def school_list_lock() -> None:
    """Acquire the transaction-scoped advisory lock serializing school list, open-event, registration review, and
    packet distribution writes; released at commit before any email is sent. Re-entrant within one transaction."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [SCHOOL_LIST_LOCK_ID])


def try_school_list_read_lock() -> bool:
    """In a transaction, prevent roster writes until commit without waiting for an existing writer."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_xact_lock_shared(%s)", [SCHOOL_LIST_LOCK_ID])
        return cast("tuple[bool]", cursor.fetchone())[0]


@contextmanager
def school_list_held() -> Iterator[None]:
    """Hold the school list lock (the same lock, for the whole session) around a transaction opened inside it.

    For a REPEATABLE READ transaction: its snapshot is taken at its first statement, so a lock taken inside it would
    come after the snapshot, and a wait for the lock would leave it reading what was there before the holder
    committed. Outside any transaction only. school_list_lock() inside it returns at once.
    """
    with advisory_lock(SCHOOL_LIST_LOCK_ID, wait=True):
        yield


@contextmanager
def scorecard_snapshot() -> Iterator[None]:
    """Acquire school_list_held and any other session locks before opening this snapshot."""
    with transaction.atomic(durable=True):
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        yield
