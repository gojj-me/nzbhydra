# Local NZBHydra changes: a single worker owns the connection, application
# transactions have one owning thread (other threads may only SELECT while one
# is open), and reads have execution deadlines.
import contextlib
import itertools
import logging
import sys
import threading
import time
import weakref
from threading import Event
from threading import Thread
try:
    from Queue import Queue
except ImportError:
    from queue import Queue

try:
    import gevent
    from gevent import Greenlet as GThread
    from gevent.event import Event as GEvent
    from gevent.queue import Queue as GQueue
except ImportError:
    GThread = GQueue = GEvent = None

from playhouse.sqlite_ext import SqliteExtDatabase


logger = logging.getLogger('peewee.sqliteq')


clock = getattr(time, 'monotonic', time.time)
SLOW_SECONDS = 0.5
# SQLite virtual machine instructions between deadline checks.
PROGRESS_STEPS = 1000
LOCK_ERRORS = (('database is locked',), ('database table is locked',))
_context = threading.local()
APPLICATION_OPERATIONS = {
    'search': 'search',
    'pick_indexers': 'provider-selection',
    'count_api_hits': 'quota-hit-count',
    'first_api_hit_in_window': 'quota-hit-window',
    'count_downloads': 'quota-download-count',
    'first_download_in_window': 'quota-download-window',
    'search_and_handle_db': 'persist-provider-response',
    '_get_url_with_papi_access': 'provider-admission',
    'handle_indexer_success': 'provider-success',
    'handle_indexer_failure': 'provider-failure',
    'handle_rate_limit': 'provider-rate-limit',
    'saveIndexerStatus': 'save-provider-status',
    'indexer': 'provider-lookup',
    '_tryFromCache': 'id-cache-read',
    '_save_movie_id_cache': 'movie-id-cache-write',
    'saveSearch': 'save-search',
    'tryGetOrCreateSearchResultDbEntry': 'persist-result',
    '_cacheTvMazeIds': 'tv-metadata-cache',
}


def application_operation():
    frame = sys._getframe(1)
    while frame is not None:
        module = frame.f_globals.get('__name__', '')
        if module.startswith('nzbhydra.'):
            label = APPLICATION_OPERATIONS.get(frame.f_code.co_name)
            if label:
                return label
        frame = frame.f_back
    return 'other'


def bind_request(identifier):
    """Attach a generated correlation id to statements queued by this thread."""
    _context.request = identifier


def current_request():
    return getattr(_context, 'request', '-')


class ResultTimeout(Exception):
    pass


class AsyncCursor(object):
    __slots__ = ('sql', 'params', 'commit', 'timeout', 'deadline', 'control',
                 'token', '_event', '_exc', '_idx', '_rows', '_lastrowid',
                 '_rowcount', '_description', 'operation', 'request', 'phase',
                 'queued_at')

    def __init__(self, event, sql, params, commit, timeout, deadline=None,
                 control=None):
        self._event = event
        self.sql = sql
        self.params = params
        self.commit = commit
        self.timeout = timeout
        self.deadline = deadline
        self.control = control  # 'commit' or 'rollback'
        self.token = None       # owning transaction, if any
        self.operation = application_operation()
        self.request = current_request()
        self.phase = 'queued'
        self.queued_at = clock()
        self._exc = self._rows = self._lastrowid = None
        self._rowcount = -1
        self._description = None
        self._idx = 0

    @property
    def role(self):
        return 'writer' if self.commit else 'reader'

    def timeout_error(self, message):
        error = ResultTimeout(message)
        error.worker_state = (self.operation, self.role, self.phase)
        return error

    def set_result(self, cursor, exc=None):
        """Consume the cursor on the worker; callers never touch the connection."""
        rows = []
        if cursor is not None:
            try:
                if exc is None:
                    rows = cursor.fetchall()
                    self._lastrowid = cursor.lastrowid
                    self._rowcount = cursor.rowcount
                    self._description = cursor.description
            finally:
                cursor.close()
        self._exc = exc
        self._idx = 0
        self._rows = rows
        self._event.set()
        return self

    def _wait(self, timeout=None):
        timeout = timeout if timeout is not None else self.timeout
        if not self._event.wait(timeout=timeout) and timeout:
            raise self.timeout_error('results not ready, timed out.')
        if self._exc is not None:
            raise self._exc

    def __iter__(self):
        self._wait()
        return self

    def next(self):
        try:
            obj = self._rows[self._idx]
        except IndexError:
            raise StopIteration
        else:
            self._idx += 1
            return obj
    __next__ = next

    @property
    def lastrowid(self):
        self._wait()
        return self._lastrowid

    @property
    def rowcount(self):
        self._wait()
        return self._rowcount

    @property
    def description(self):
        self._wait()
        return self._description

    def close(self):
        pass  # The worker already closed the SQLite cursor.

    def fetchall(self):
        return list(self)  # Iterating implies waiting until populated.

    def fetchone(self):
        self._wait()
        try:
            return next(self)
        except StopIteration:
            return None


THREADLOCAL_ERROR_MESSAGE = ('threadlocals cannot be set to True when using '
                             'the Sqlite thread / queue database. All queries '
                             'are serialized through a single connection, so '
                             'allowing multiple threads to connect defeats '
                             'the purpose of this database.')
WAL_MODE_ERROR_MESSAGE = ('SQLite must be configured to use the WAL journal '
                          'mode when using this feature. WAL mode allows '
                          'one or more readers to continue reading while '
                          'another connection writes to the database.')


class SqliteQueueDatabase(SqliteExtDatabase):
    """Serialize all use of one SQLite connection through one worker thread.

    SQLite already serializes statements on a shared connection, so separate
    reader and writer threads add ordering hazards without adding concurrency.
    A transaction belongs to the thread that began it. Until it has committed or
    rolled back, other threads' writes and BEGIN wait. Their SELECT statements
    still run between its statements, so they are not delayed for as long as the
    transaction stays open; on the shared connection they can see its
    uncommitted rows. The ``readers`` argument is accepted for compatibility and
    ignored.

    Reads and BEGIN expire with their caller: expired queued work is skipped and
    an expired executing statement is interrupted. Writes are never discarded,
    because they record provider accounting and cooldown state; a write whose
    caller stopped waiting still runs.
    """

    def __init__(self, database, use_gevent=False, autostart=False, readers=1,
                 queue_max_size=None, results_timeout=None, *args, **kwargs):
        if kwargs.get('threadlocals'):
            raise ValueError(THREADLOCAL_ERROR_MESSAGE)
        if use_gevent:
            raise ValueError('Gevent is not supported with transaction ownership.')

        kwargs['threadlocals'] = False
        kwargs['check_same_thread'] = False

        # Ensure that journal_mode is WAL. This value is passed to the parent
        # class constructor below.
        pragmas = self._validate_journal_mode(
            kwargs.pop('journal_mode', None),
            kwargs.pop('pragmas', None))

        # Reference to execute_sql on the parent class. Since we've overridden
        # execute_sql(), this is just a handy way to reference the real
        # implementation.
        Parent = super(SqliteQueueDatabase, self)
        self.__execute_sql = Parent.execute_sql

        self._thread_state = threading.local()
        self._gate = threading.Condition(threading.Lock())
        self._owner = None        # (thread ident, token) of the open transaction
        self._tokens = itertools.count(1)
        self._aborted = None      # token already rolled back by the worker
        self._deadline = None     # deadline of the statement being executed
        self._transaction_started = None

        # Call the parent class constructor with our modified pragmas.
        Parent.__init__(database, pragmas=pragmas, *args, **kwargs)

        self._autostart = autostart
        self._results_timeout = results_timeout

        self._is_stopped = True
        self._thread_helper = self.get_thread_impl(use_gevent)(queue_max_size)
        self._create_queues_and_workers()
        if self._autostart:
            self.start()

    def get_thread_impl(self, use_gevent):
        return ThreadHelper

    def _validate_journal_mode(self, journal_mode=None, pragmas=None):
        if journal_mode and journal_mode.lower() != 'wal':
            raise ValueError(WAL_MODE_ERROR_MESSAGE)

        if pragmas:
            pdict = dict((k.lower(), v) for (k, v) in pragmas)
            if pdict.get('journal_mode', 'wal').lower() != 'wal':
                raise ValueError(WAL_MODE_ERROR_MESSAGE)

            return [(k, v) for (k, v) in pragmas
                    if k != 'journal_mode'] + [('journal_mode', 'wal')]
        else:
            return [('journal_mode', 'wal')]

    def _add_conn_hooks(self, conn):
        super(SqliteQueueDatabase, self)._add_conn_hooks(conn)
        conn.set_progress_handler(self._deadline_passed, PROGRESS_STEPS)

    def _deadline_passed(self):
        # Only the worker steps statements, so this can only ever interrupt the
        # statement whose deadline is currently set.
        deadline = self._deadline
        return 1 if deadline is not None and clock() >= deadline else 0

    # Peewee transaction bookkeeping is per thread, although the connection is
    # shared: one thread's transaction must not look like another's.
    def _transaction_state(self):
        state = self._thread_state
        if not hasattr(state, 'transactions'):
            state.transactions = []
            state.autocommit = None
        return state

    def push_transaction(self, transaction):
        self._transaction_state().transactions.append(transaction)

    def pop_transaction(self):
        self._transaction_state().transactions.pop()

    def transaction_depth(self):
        return len(self._transaction_state().transactions)

    def set_autocommit(self, autocommit):
        self._transaction_state().autocommit = autocommit

    def get_autocommit(self):
        state = self._transaction_state()
        if state.autocommit is None:
            state.autocommit = self.autocommit
        return state.autocommit

    @contextlib.contextmanager
    def unbounded(self):
        """No execution deadline for this thread: startup and maintenance only."""
        previous = getattr(self._thread_state, 'unbounded', False)
        self._thread_state.unbounded = True
        try:
            yield
        finally:
            self._thread_state.unbounded = previous

    @contextlib.contextmanager
    def reading_from(self, reader):
        """Run this thread's statements on ``reader`` instead of the queue."""
        previous = getattr(self._thread_state, 'reader', None)
        self._thread_state.reader = reader
        try:
            yield
        finally:
            self._thread_state.reader = previous

    def _new_cursor(self, sql, params, require_commit, timeout, control=None):
        deadline = None
        if getattr(self._thread_state, 'unbounded', False):
            timeout = None  # Wait for completion, however long it takes.
        elif timeout and sql.lstrip()[:6].upper().startswith(('SELECT', 'WITH', 'BEGIN')):
            deadline = clock() + timeout
        return AsyncCursor(self._thread_helper.event(), sql, params, require_commit,
                           timeout, deadline, control)

    def _create_queues_and_workers(self):
        self._queue = self._thread_helper.queue()
        self._worker = self._thread_helper.thread(self._run_worker_loop, self._queue)
        self._owner = self._aborted = None

    def _run_worker_loop(self, queue):
        while True:
            async_cursor = queue.get()
            if async_cursor is StopIteration:
                logger.info('worker shutting down.')
                return

            try:
                if async_cursor.control:
                    self._process_control(async_cursor)
                else:
                    self._process_execution(async_cursor)
            except Exception as exc:
                # A failure must still wake the caller and leave the worker alive.
                async_cursor.set_result(None, exc)

    def _process_execution(self, async_cursor):
        started = clock()
        cursor = error = None
        expired_phase = None
        in_transaction = async_cursor.token is not None
        if in_transaction and async_cursor.token == self._aborted:
            error = async_cursor.timeout_error('transaction was rolled back')
        elif async_cursor.deadline is not None and started >= async_cursor.deadline:
            error = async_cursor.timeout_error('expired before execution')
            expired_phase = 'queued'
        else:
            async_cursor.phase = 'execute'
            self._deadline = async_cursor.deadline
        executed = started
        try:
            if error is None:
                try:
                    cursor = self.__execute_sql(async_cursor.sql, async_cursor.params,
                                                async_cursor.commit)
                except Exception as exc:
                    error = exc
                executed = clock()
                if error is None:
                    async_cursor.phase = 'fetch'
                    try:
                        async_cursor.set_result(cursor)
                    except Exception as exc:
                        error = exc
                if (error is not None and async_cursor.deadline is not None and
                        getattr(error, 'args', ()) == ('interrupted',) and
                        clock() >= async_cursor.deadline):
                    expired_phase = async_cursor.phase
                    error = async_cursor.timeout_error('execution deadline exceeded')
        finally:
            self._deadline = None
        finished = clock()

        if expired_phase is not None:
            logger.warning('SQLite operation expired: request=%s role=%s operation=%s phase=%s '
                           'elapsed_ms=%d', async_cursor.request, async_cursor.role,
                           async_cursor.operation, expired_phase,
                           int((finished - async_cursor.queued_at) * 1000))
            if in_transaction and not async_cursor.sql.startswith('BEGIN'):
                # Never let the rest of a damaged transaction run or commit.
                self._aborted = async_cursor.token
                super(SqliteQueueDatabase, self).rollback()
        elif getattr(error, 'args', ()) in LOCK_ERRORS:
            logger.warning('SQLite execution locked: request=%s role=%s operation=%s execute_ms=%d',
                           async_cursor.request, async_cursor.role, async_cursor.operation,
                           int((executed - started) * 1000))
        if finished - started >= SLOW_SECONDS:
            logger.warning('Slow SQLite operation: request=%s role=%s operation=%s queue_ms=%d '
                           'execute_ms=%d fetch_ms=%d', async_cursor.request, async_cursor.role,
                           async_cursor.operation, int((started - async_cursor.queued_at) * 1000),
                           int((executed - started) * 1000), int((finished - executed) * 1000))
        if error is not None:
            async_cursor.set_result(None, error)
        async_cursor.phase = 'done'

    def _process_control(self, async_cursor):
        """Commit or roll back, then release transaction ownership."""
        error = None
        async_cursor.phase = 'execute'
        started = clock()
        try:
            if async_cursor.control == 'commit':
                if async_cursor.token == self._aborted:
                    raise async_cursor.timeout_error('transaction was rolled back')
                super(SqliteQueueDatabase, self).commit()
            else:
                super(SqliteQueueDatabase, self).rollback()
        except Exception as exc:
            error = exc
            logger.warning('SQLite transaction failed: request=%s event=%s operation=%s '
                           'type=%s', async_cursor.request, async_cursor.control,
                           async_cursor.operation, type(exc).__name__)
        finished = clock()
        # A failed commit keeps ownership until the owner rolls back.
        if error is None or async_cursor.control == 'rollback':
            with self._gate:
                if self._owner is not None and self._owner[1] == async_cursor.token:
                    held = finished - (self._transaction_started or started)
                    if held >= SLOW_SECONDS:
                        logger.warning('Slow SQLite transaction: request=%s operation=%s '
                                       'event=%s held_ms=%d', async_cursor.request,
                                       async_cursor.operation, async_cursor.control,
                                       int(held * 1000))
                    self._owner = self._aborted = None
                    self._gate.notify_all()
        async_cursor.set_result(None, error)
        async_cursor.phase = 'done'

    def _wait_for_gate(self, async_cursor, reentrant):
        """With the gate held, wait until this thread may queue a statement."""
        ident = threading.current_thread().ident
        while self._owner is not None and not (reentrant and self._owner[0] == ident):
            remaining = None
            if async_cursor.deadline is not None:
                remaining = async_cursor.deadline - clock()
                if remaining <= 0:
                    logger.warning('SQLite operation expired: request=%s role=%s operation=%s '
                                   'phase=transaction-wait', async_cursor.request,
                                   async_cursor.role, async_cursor.operation)
                    raise async_cursor.timeout_error('timed out waiting for a transaction')
            self._gate.wait(remaining)

    def _owned_token(self):
        owner = self._owner
        if owner is not None and owner[0] == threading.current_thread().ident:
            return owner[1]
        return None

    def begin(self, lock_type='IMMEDIATE'):
        # IMMEDIATE takes the write lock up front, so a commit from another
        # connection cannot leave this transaction with a stale snapshot.
        cursor = self._new_cursor('BEGIN %s' % lock_type, None, False,
                                  self._results_timeout)
        with self._gate:
            self._wait_for_gate(cursor, reentrant=False)
            cursor.token = next(self._tokens)
            self._owner = (threading.current_thread().ident, cursor.token)
            self._transaction_started = clock()
            self._queue.put(cursor)
        try:
            cursor._wait()
        except Exception:
            self.rollback()
            raise

    def _control(self, event):
        token = self._owned_token()
        if token is None:
            return None  # Nothing this thread owns; never touch another's work.
        cursor = self._new_cursor(event.upper(), None, True, self._results_timeout,
                                  control=event)
        cursor.token = token
        self._queue.put(cursor)
        return cursor

    def commit(self):
        cursor = self._control('commit')
        if cursor is not None:
            cursor._wait()

    def rollback(self):
        cursor = self._control('rollback')
        if cursor is not None:
            try:
                cursor._wait()
            except ResultTimeout:
                # It stays queued and releases ownership when it runs. Do not
                # replace the failure that caused the rollback.
                logger.warning('SQLite rollback still pending: request=%s operation=%s',
                               cursor.request, cursor.operation)

    def queue_size(self):
        return self._queue.qsize()

    def worker_alive(self):
        return self._worker.is_alive()

    def execute_sql(self, sql, params=None, require_commit=True, timeout=None):
        reader = getattr(self._thread_state, 'reader', None)
        if reader is not None:
            return reader.execute_sql(sql, params, require_commit=False)
        timeout = self._results_timeout if timeout is None else timeout
        cursor = self._new_cursor(sql, params, require_commit, timeout)
        # Interrupting a SELECT never rolls back an open transaction, so one from
        # another thread is safe to run inside it.
        read_only = sql.lstrip()[:6].upper() == 'SELECT'
        with self._gate:
            if not read_only:
                self._wait_for_gate(cursor, reentrant=True)
            cursor.token = self._owned_token()
            self._queue.put(cursor)
        return cursor

    def start(self):
        with self._conn_lock:
            if not self._is_stopped:
                return False
            self._worker.start()
            logger.info('worker started.')
            self._is_stopped = False
            return True

    def stop(self):
        logger.debug('environment stop requested.')
        with self._conn_lock:
            if self._is_stopped:
                return False
            self._queue.put(StopIteration)
        # Join without the connection lock: the worker may need it to connect.
        self._worker.join()
        return True

    def is_stopped(self):
        with self._conn_lock:
            return self._is_stopped


class ThreadHelper(object):
    __slots__ = ('queue_max_size',)

    def __init__(self, queue_max_size=None):
        self.queue_max_size = queue_max_size

    def event(self): return Event()

    def queue(self, max_size=None):
        max_size = max_size if max_size is not None else self.queue_max_size
        return Queue(maxsize=max_size or 0)

    def thread(self, fn, *args, **kwargs):
        thread = Thread(target=fn, args=args, kwargs=kwargs)
        thread.daemon = True
        return thread


class GreenletHelper(ThreadHelper):
    __slots__ = ('queue_max_size',)

    def event(self): return GEvent()

    def queue(self, max_size=None):
        max_size = max_size if max_size is not None else self.queue_max_size
        return GQueue(maxsize=max_size or 0)

    def thread(self, fn, *args, **kwargs):
        def wrap(*a, **k):
            gevent.sleep()
            return fn(*a, **k)
        return GThread(wrap, *args, **kwargs)
