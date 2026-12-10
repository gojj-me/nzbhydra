"""Database stall regressions: queue ownership, deadlines, quota queries and Newznab recovery.

Synthetic providers and disposable SQLite only; no network access. Python 2.7.
"""
from __future__ import print_function
import contextlib
import datetime
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, 'libs')]

# Central European time with daylight saving, without needing zone files. Set
# before the imports below, because the date libraries remember the zone.
os.environ['TZ'] = 'CET-1CEST,M3.5.0,M10.5.0/3'
time.tzset()

import arrow
from bunch import Bunch
from requests import Response
from playhouse.sqliteq import ResultTimeout, SqliteQueueDatabase

from nzbhydra import config, database, indexers, search, categories
from nzbhydra.nzb_search_result import NzbSearchResult
from nzbhydra.search_module import IndexerProcessingResult, SearchModule

# A statement that keeps the SQLite virtual machine busy for far longer than any
# test deadline, without touching application tables.
ENDLESS = ('WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c '
           'WHERE x < 2000000000) SELECT count(*) FROM c')


class FakeProvider(SearchModule):
    """Real request, admission and persistence paths; only HTTP and parsing are synthetic."""

    def __init__(self, name, results=0, fail=False, **limits):
        settings = Bunch(name=name, host='https://example.invalid', enabled=True,
                         accessType='both', categories=[], loadLimitOnRandom=0, score=0,
                         search_ids=['imdbid', 'tvdbid'], timeout=1,
                         hitLimit=0, downloadLimit=0, hitLimitResetTime=None)
        settings.update(limits)
        super(FakeProvider, self).__init__(settings)
        self.count = results
        self.fail = fail

    def urls(self, request):
        return ['https://example.invalid/%s/api' % self.name]

    get_search_urls = get_showsearch_urls = get_moviesearch_urls = urls

    def get(self, url, **kwargs):
        response = Response()
        response.status_code = 500 if self.fail else 200
        response.url = url
        response._content = b'synthetic'
        return response

    def check_auth(self, body):
        pass

    def process_query_result(self, result, request, maxResults=None):
        entries = []
        for index in range(self.count):
            entry = NzbSearchResult(title='synthetic %s %d' % (self.name, index),
                                    link='https://example.invalid/%s/%d' % (self.name, index),
                                    indexer=self.name, indexerguid='%s-%d' % (self.name, index),
                                    size=1000000 + index, category=categories.getUnknownCategory())
            self.getDates(entry, arrow.utcnow().replace(hours=-1))
            entries.append(entry)
        return IndexerProcessingResult(entries=entries, queries=[], total=self.count,
                                       total_known=True, has_more=False,
                                       rejected=self.getRejectedCountDict())


class Base(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp(prefix='hydra-stall-test-')
        self.path = os.path.join(self.folder, 'synthetic.db')
        database.init_db(self.path)
        database.VersionInfo.get()
        config.settings = Bunch.fromDict(config.initialConfig)
        search.pseudo_cache.clear()
        self.schedule = search.retention_cleaner.schedule
        search.retention_cleaner.schedule = lambda *args: False
        self.timeout = database.db._results_timeout

    def tearDown(self):
        database.db._results_timeout = self.timeout
        search.retention_cleaner.schedule = self.schedule
        indexers.enabled_indexers = []
        # A failed test may leave the shared connection mid-transaction.
        try:
            database.db.rollback()
        except Exception:
            pass
        database.db.stop()
        database.db.close()
        database.db._create_queues_and_workers()
        database.db._is_stopped = True
        shutil.rmtree(self.folder)

    def other(self):
        return sqlite3.connect(self.path, timeout=0.25)

    def names(self):
        connection = self.other()
        try:
            return set(row[0] for row in connection.execute('SELECT name FROM indexer'))
        finally:
            connection.close()

    def settle(self):
        # Wait until everything queued so far has run.
        database.db.execute_sql('SELECT 1', require_commit=False).fetchone()
        time.sleep(0.05)

    def external_commit(self):
        connection = self.other()
        try:
            connection.execute("INSERT INTO indexer (name) VALUES ('external-%f')" % time.time())
            connection.commit()
        finally:
            connection.close()

    def provide(self, *providers):
        for provider in providers:
            database.Indexer.create(name=provider.name)
        indexers.enabled_indexers = list(providers)


class TransactionOwnershipTests(Base):
    def test_empty_transaction_does_not_stay_open(self):
        for number in range(20):
            with database.db.atomic():
                pass
            time.sleep(0.01)
            database.Indexer.create(name='row-%d' % number)
            self.assertIn('row-%d' % number, self.names())

    def test_failed_transaction_rolls_back_and_closes(self):
        for number in range(20):
            with self.assertRaises(RuntimeError):
                with database.db.atomic():
                    raise RuntimeError('synthetic')
            time.sleep(0.01)
            database.Indexer.create(name='row-%d' % number)
            self.assertIn('row-%d' % number, self.names())

    def test_writes_work_after_external_commit_following_empty_transaction(self):
        with database.db.atomic():
            pass
        self.settle()
        list(database.Indexer.select())
        self.external_commit()
        database.Indexer.create(name='later')
        self.assertIn('later', self.names())

    def test_transaction_writes_are_atomic(self):
        for number in range(20):
            with self.assertRaises(RuntimeError):
                with database.db.atomic():
                    database.Indexer.create(name='discarded-%d' % number)
                    raise RuntimeError('synthetic')
        self.settle()
        self.assertEqual(set(), self.names())

    def test_another_thread_does_not_join_a_transaction(self):
        inside, release, done = threading.Event(), threading.Event(), threading.Event()
        errors = []

        def independent():
            try:
                database.Indexer.create(name='independent')
            except Exception as exc:
                errors.append(exc)
            done.set()

        def failing():
            try:
                with database.db.atomic():
                    database.Indexer.create(name='discarded')
                    inside.set()
                    release.wait(2)
                    raise RuntimeError('synthetic')
            except RuntimeError:
                pass

        owner = threading.Thread(target=failing)
        owner.start()
        self.assertTrue(inside.wait(2))
        writer = threading.Thread(target=independent)
        writer.start()
        self.assertFalse(done.wait(0.3), 'statement entered another thread\'s transaction')
        release.set()
        owner.join(3)
        writer.join(3)
        self.assertEqual([], errors)
        self.assertEqual({'independent'}, self.names())

    def in_other_thread(self, work, wait=3):
        outcome = []

        def run():
            try:
                outcome.append(('ok', work()))
            except Exception as exc:
                outcome.append(('error', type(exc)))

        thread = threading.Thread(target=run)
        started = time.time()
        thread.start()
        thread.join(wait)
        self.assertFalse(thread.is_alive(), 'other thread did not finish')
        return outcome[0], time.time() - started

    def test_reads_from_other_threads_proceed_during_a_transaction(self):
        # Result persistence holds a transaction across many slow lookups; other
        # searches' admission reads must not wait for all of it.
        database.Indexer.create(name='seed')
        database.db._results_timeout = 0.5
        with database.db.atomic():
            database.Indexer.create(name='pending')
            (kind, value), elapsed = self.in_other_thread(
                lambda: database.Indexer.select().where(database.Indexer.name == 'seed').count())
            self.assertEqual(('ok', 1), (kind, value))
            self.assertLess(elapsed, 0.4)
            database.Indexer.create(name='pending-too')
        self.assertEqual({'seed', 'pending', 'pending-too'}, self.names())

    def test_expired_read_from_another_thread_leaves_the_transaction_intact(self):
        with database.db.atomic():
            database.Indexer.create(name='kept')
            (kind, value), _ = self.in_other_thread(
                lambda: database.db.execute_sql('SELECT (%s)' % ENDLESS, require_commit=False,
                                                timeout=0.3).fetchone())
            self.assertEqual(('error', ResultTimeout), (kind, value))
            database.Indexer.create(name='kept-too')
        self.assertEqual({'kept', 'kept-too'}, self.names())

    def test_waiting_for_a_transaction_is_bounded(self):
        database.db._results_timeout = 0.2

        def second_transaction():
            with database.db.atomic():
                pass

        with database.db.atomic():
            (kind, value), elapsed = self.in_other_thread(second_transaction)
        self.assertEqual(('error', ResultTimeout), (kind, value))
        self.assertLess(elapsed, 2)


class DeadlineTests(Base):
    def run_sql(self, sql, timeout, commit=False):
        return database.db.execute_sql(sql, require_commit=commit, timeout=timeout).fetchone()

    def assert_healthy(self, name='healthy'):
        started = time.time()
        database.Indexer.create(name=name)
        self.assertIn(name, self.names())
        self.assertLess(time.time() - started, 2)

    def test_expired_executing_statement_is_interrupted(self):
        with self.assertRaises(ResultTimeout):
            self.run_sql(ENDLESS, 0.3)
        self.assert_healthy()

    def test_interrupted_statement_leaves_no_snapshot_behind(self):
        database.Indexer.create(name='seed')
        with self.assertRaises(ResultTimeout):
            self.run_sql('SELECT name FROM indexer WHERE (%s) > 0' % ENDLESS, 0.3)
        self.external_commit()
        self.assert_healthy()

    def test_expired_queued_read_never_runs_but_queued_write_persists(self):
        original = database.db._SqliteQueueDatabase__execute_sql
        executed = []

        def recording(sql, *args, **kwargs):
            executed.append(sql)
            return original(sql, *args, **kwargs)

        database.db._SqliteQueueDatabase__execute_sql = recording
        try:
            first = database.db.execute_sql(ENDLESS, require_commit=False, timeout=0.6)
            read = database.db.execute_sql('SELECT 12345', require_commit=False, timeout=0.1)
            write = database.db.execute_sql("INSERT INTO indexer (name) VALUES ('accounting')",
                                            timeout=0.1)
            with self.assertRaises(ResultTimeout):
                read.fetchone()
            with self.assertRaises(ResultTimeout):
                write.rowcount  # The caller gives up; the record is still wanted.
            with self.assertRaises(ResultTimeout):
                first._wait(timeout=5)
            self.assert_healthy()
        finally:
            database.db._SqliteQueueDatabase__execute_sql = original
        self.assertNotIn('SELECT 12345', executed)
        self.assertIn('accounting', self.names())

    def test_deadline_applies_only_to_its_own_statement(self):
        slow = database.db.execute_sql(ENDLESS, require_commit=False, timeout=0.3)
        patient = database.db.execute_sql(
            'WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c WHERE x < 200000) '
            'SELECT count(*) FROM c', require_commit=False, timeout=10)
        with self.assertRaises(ResultTimeout):
            slow.fetchone()
        self.assertEqual((200000,), patient.fetchone())

    def test_interrupt_inside_transaction_rolls_back_everything(self):
        database.db._results_timeout = 0.4
        with self.assertRaises(ResultTimeout):
            with database.db.atomic():
                database.Indexer.create(name='first')
                try:
                    database.db.execute_sql(ENDLESS, require_commit=False).fetchone()
                except ResultTimeout:
                    pass  # A caller that swallows the error must not partially commit.
        database.db._results_timeout = self.timeout
        self.assert_healthy()
        self.assertEqual({'healthy'}, self.names())

    def test_maintenance_work_is_not_interrupted(self):
        with database.db.unbounded():
            cursor = database.db.execute_sql(
                'WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c WHERE x < 3000000) '
                'SELECT count(*) FROM c', require_commit=False, timeout=0.05)
        cursor._wait(timeout=30)
        self.assertEqual((3000000,), cursor.fetchone())

    def test_stop_does_not_deadlock_before_first_connection(self):
        queued = SqliteQueueDatabase(os.path.join(self.folder, 'probe.db'), autostart=True)
        cursor = queued.execute_sql('SELECT 1', require_commit=False)
        stopper = threading.Thread(target=queued.stop)
        stopper.daemon = True
        stopper.start()
        stopper.join(3)
        self.assertFalse(stopper.is_alive())
        self.assertEqual((1,), cursor.fetchone())
        queued.close()


class NewznabRecoveryTests(Base):
    def setUp(self):
        super(NewznabRecoveryTests, self).setUp()
        from nzbhydra import web
        config.settings.main.apikey = 'invented-key'
        self.client = web.app.test_client()

    def get(self, query):
        search.pseudo_cache.clear()
        response = self.client.get('/api?%s&apikey=invented-key&o=json' % query)
        self.settle_quietly()
        return response

    def settle_quietly(self):
        try:
            self.settle()
        except ResultTimeout:
            pass

    def items(self, response):
        self.assertEqual(200, response.status_code, response.data)
        found = json.loads(response.data)['channel']['item']
        return found if isinstance(found, list) else [found]

    QUERIES = ('t=search', 't=search&q=synthetic', 't=movie&imdbid=0000001',
               't=tvsearch&tvdbid=1&season=1&ep=1')

    def test_rss_movie_tv_and_general_searches(self):
        self.provide(FakeProvider('alpha', results=2), FakeProvider('empty', results=0),
                     FakeProvider('broken', fail=True))
        for query in self.QUERIES:
            config.settings.searching.ignoreTemporarilyDisabled = True
            self.assertEqual(2, len(self.items(self.get(query))), query)

    def test_empty_provider_result_then_retention_commit_does_not_block_searches(self):
        self.provide(FakeProvider('empty', results=0))
        self.assertEqual(200, self.get('t=search&q=first').status_code)
        list(database.Indexer.select())  # Any later read, as the next request would do.
        self.external_commit()           # Another connection, as retention does.
        original = search.saveSearch
        search.saveSearch = original.__wrapped__
        try:
            for query in self.QUERIES:
                response = self.get(query)
                self.assertEqual(200, response.status_code, response.data)
        finally:
            search.saveSearch = original
        connection = self.other()
        try:
            self.assertEqual(1 + len(self.QUERIES),
                             connection.execute('SELECT count(*) FROM search').fetchone()[0],
                             'searches were not committed')
        finally:
            connection.close()

    def test_concurrent_managers_with_retention_commits(self):
        self.provide(FakeProvider('alpha', results=5), FakeProvider('empty', results=0,
                                                                    hitLimit=100000))
        stop, failures = threading.Event(), []

        def retention():
            while not stop.is_set():
                try:
                    self.external_commit()
                except sqlite3.OperationalError:
                    pass
                time.sleep(0.02)

        def manager(query):
            from nzbhydra import web
            client = web.app.test_client()
            for _ in range(4):
                response = client.get('/api?%s&apikey=invented-key&o=json' % query)
                if response.status_code != 200:
                    failures.append(response.status_code)

        background = threading.Thread(target=retention)
        background.start()
        threads = [threading.Thread(target=manager, args=(query,)) for query in self.QUERIES]
        try:
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(40)
                self.assertFalse(thread.is_alive())
        finally:
            stop.set()
            background.join(2)
        self.assertEqual([], failures)

    def test_search_waits_while_another_writer_holds_the_database(self):
        # The result cleanup writes on its own connection. On slow storage its
        # commit can hold the write lock longer than SQLite's default 5 seconds.
        self.provide(FakeProvider('alpha', results=1))
        writer = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        writer.execute('BEGIN IMMEDIATE')
        release = threading.Timer(7, writer.execute, ('COMMIT',))
        release.start()
        try:
            self.assertEqual(1, len(self.items(self.get('t=search'))))
        finally:
            release.join()
            writer.close()

    def test_search_deadline_allows_for_slow_storage(self):
        # Saving the results of one search can take most of a minute on a busy disk.
        self.assertGreaterEqual(self.timeout, 60)

    def test_stalled_search_returns_503_and_the_next_search_succeeds(self):
        self.provide(FakeProvider('alpha', results=1, hitLimit=1000))
        original = search.count_api_hits
        database.db._results_timeout = 0.4
        search.count_api_hits = lambda query: database.db.execute_sql(
            ENDLESS, require_commit=False).fetchone()[0]
        try:
            started = time.time()
            response = self.client.get('/api?t=search&apikey=invented-key&o=json')
            self.assertEqual(503, response.status_code, response.data)
            self.assertEqual('60', response.headers['Retry-After'])
            self.assertLess(time.time() - started, 3)
        finally:
            search.count_api_hits = original
        started = time.time()
        self.assertEqual(1, len(self.items(self.get('t=search'))))
        self.assertLess(time.time() - started, 3)

    def test_pagination_keeps_result_identity_and_persists_once(self):
        import hashlib
        self.provide(FakeProvider('alpha', results=5))
        indexer = database.Indexer.get(database.Indexer.name == 'alpha').id
        expected = set(hashlib.sha1(str(indexer) + 'alpha-%d' % n).hexdigest() for n in range(5))
        seen = []
        search.pseudo_cache.clear()
        for offset in (0, 2, 4):
            response = self.client.get('/api?t=search&q=page&limit=2&offset=%d&apikey=invented-key&o=json' % offset)
            seen += [item['guid'] for item in self.items(response)]
        self.assertEqual(5, len(seen))
        self.assertEqual(expected, set(seen))
        self.assertEqual(expected, set(row.id for row in database.SearchResult.select()))
        self.assertEqual(expected, set(item['guid'] for item in self.items(self.get('t=search&q=page'))))
        self.assertEqual(5, database.SearchResult.select().count())

    def test_uncached_then_cached_id_conversion(self):
        from nzbhydra import infos
        original = infos.imdbid_to_tmdbid
        calls = []

        def lookup(identifier):
            calls.append(identifier)
            return '42', 'Synthetic Movie'

        infos.imdbid_to_tmdbid = lookup
        try:
            self.assertEqual('42', infos.convertId('imdb', 'tmdb', 'tt0000001'))
            self.assertEqual('42', infos.convertId('imdb', 'tmdb', 'tt0000001'))
        finally:
            infos.imdbid_to_tmdbid = original
        self.assertEqual(['tt0000001'], calls)

    def test_authentication_still_required(self):
        self.assertEqual(401, self.client.get('/api?t=search').status_code)


class HistoryPageTests(Base):
    """The web history pages wait for slow storage instead of returning 503."""

    def setUp(self):
        super(HistoryPageTests, self).setUp()
        from nzbhydra import web, stats
        self.stats = stats
        self.count_seconds = getattr(stats, 'HISTORY_COUNT_SECONDS', None)
        self.client = web.app.test_client()
        for number in range(3):
            self.add_search('synthetic %d' % number)

    def tearDown(self):
        if self.count_seconds is not None:
            self.stats.HISTORY_COUNT_SECONDS = self.count_seconds
        super(HistoryPageTests, self).tearDown()

    def add_search(self, query):
        database.Search.create(internal=True, query=query, time=datetime.datetime.utcnow())
        self.settle()

    def post(self, path, body):
        response = self.client.post(path, data=json.dumps(body), content_type='application/json')
        self.assertEqual(200, response.status_code, response.data)
        return json.loads(response.data)

    def searches(self, **body):
        body.setdefault('filterModel', {})
        return self.post('/internalapi/getsearchrequests', body)

    def recent(self):
        response = self.client.get('/internalapi/getsearchrequestsforsearching')
        self.assertEqual(200, response.status_code, response.data)
        return json.loads(response.data)

    def test_history_pages_have_no_deadline(self):
        # Every deadline-bound statement now expires before it can run.
        database.db._results_timeout = 1e-9
        self.assertEqual(3, self.searches()['totalRequests'])
        self.assertEqual(3, len(self.recent()['searchRequests']))
        downloads = self.post('/internalapi/getnzbdownloads', {'filterModel': {}})
        self.assertEqual(0, downloads['totalDownloads'])
        self.assertEqual([], downloads['nzbDownloads'])

    @contextlib.contextmanager
    def blocked_queue(self):
        """Keep the queue's worker busy, as a slow statement would."""
        started, release = threading.Event(), threading.Event()

        def block():
            started.set()
            release.wait(10)
            return 1

        database.db.get_conn().create_function('synthetic_block', 0, block)
        busy = threading.Thread(target=lambda: database.db.execute_sql(
            'SELECT synthetic_block()', require_commit=False).fetchone())
        busy.start()
        try:
            self.assertTrue(started.wait(3))
            yield
        finally:
            release.set()
            busy.join(10)

    def test_history_does_not_wait_for_the_search_queue(self):
        with self.blocked_queue():
            began = time.time()
            self.assertEqual(3, len(self.searches()['searchRequests']))
            self.assertLess(time.time() - began, 3)

    STATISTICS = ('/internalapi/getstats', '/internalapi/getindexerstatuses')

    def get_statistics(self):
        for path in self.STATISTICS:
            response = self.client.get(path)
            self.assertEqual(200, response.status_code, response.data)

    def test_statistics_pages_have_no_deadline(self):
        timeout = database.db._results_timeout
        database.db._results_timeout = 1e-9
        self.get_statistics()
        # Afterwards this thread uses the queue again, including for writes.
        database.db._results_timeout = timeout
        self.add_search('written afterwards')

    def test_statistics_do_not_wait_for_the_search_queue(self):
        with self.blocked_queue():
            began = time.time()
            self.get_statistics()
            self.assertLess(time.time() - began, 3)

    def test_filters_sorting_and_paging_are_unchanged(self):
        filtered = self.searches(filterModel={'query': {'filtertype': 'freetext', 'filter': 'synthetic 1'}})
        self.assertEqual(1, filtered['totalRequests'])
        self.assertEqual(['synthetic 1'], [row['query'] for row in filtered['searchRequests']])
        second = self.searches(page=2, limit=2, sortModel={'column': 'query', 'sortMode': 1})
        self.assertEqual(3, second['totalRequests'])
        self.assertEqual(['synthetic 2'], [row['query'] for row in second['searchRequests']])

    def test_total_is_remembered_briefly_but_rows_stay_current(self):
        self.stats.HISTORY_COUNT_SECONDS = 60
        self.assertEqual(3, self.searches()['totalRequests'])
        self.add_search('synthetic new')
        again = self.searches()
        self.assertEqual(3, again['totalRequests'])
        self.assertEqual(4, len(again['searchRequests']))
        # A different filter has its own total.
        other = self.searches(filterModel={'query': {'filtertype': 'freetext', 'filter': 'new'}})
        self.assertEqual(1, other['totalRequests'])
        self.stats.HISTORY_COUNT_SECONDS = 0
        self.assertEqual(4, self.searches()['totalRequests'])


class StatisticsNumberTests(Base):
    """Numbers on the statistics page, for data small enough to work out by hand."""

    def setUp(self):
        super(StatisticsNumberTests, self).setUp()
        from nzbhydra import stats
        self.stats = stats
        self.configured = list(indexers.configured_indexers)
        del indexers.configured_indexers[:]
        indexers.configured_indexers.extend(
            Bunch(name=name, settings=Bunch(enabled=True)) for name in ('alpha', 'beta'))
        self.alpha = database.Indexer.create(name='alpha')
        self.beta = database.Indexer.create(name='beta')

    def tearDown(self):
        del indexers.configured_indexers[:]
        indexers.configured_indexers.extend(self.configured)
        super(StatisticsNumberTests, self).tearDown()

    def search(self, when, query='synthetic', answers=()):
        entry = database.Search.create(internal=True, query=query, time=when)
        for indexer, count, successful in answers:
            database.IndexerSearch.create(indexer=indexer, search=entry, time=when,
                                          resultsCount=count, successful=successful)
        return entry

    def download(self, when):
        access = database.IndexerApiAccess.create(indexer=self.alpha, time=when, type='nzb',
                                                  url='https://example.invalid/nzb',
                                                  response_successful=True, response_time=1)
        result = database.SearchResult.create(id='synthetic-%s' % when.isoformat(), indexer=self.alpha,
                                              guid=when.isoformat(), title='synthetic',
                                              link='https://example.invalid/nzb', firstFound=when)
        database.IndexerNzbDownload.create(searchResult=result, apiAccess=access,
                                           title='synthetic', mode='serve')

    def collect(self):
        self.settle()
        after = arrow.get(datetime.datetime(2026, 1, 1)).timestamp
        before = arrow.get(datetime.datetime(2026, 12, 1)).timestamp
        return self.stats.getStats(after, before)

    @staticmethod
    def counted(rows, key):
        return dict((row[key], row['count']) for row in rows if row['count'])

    def test_result_shares(self):
        when = datetime.datetime(2026, 3, 10, 12, 0)
        self.search(when, answers=[(self.alpha, 30, True), (self.beta, 70, True)])
        # beta failed here, so this search counts for alpha's share only.
        self.search(when, answers=[(self.alpha, 10, True), (self.beta, 0, False)])
        # Searches without any criteria and searches outside the period are left out.
        self.search(when, query=None, answers=[(self.alpha, 500, True)])
        self.search(datetime.datetime(2025, 3, 10), answers=[(self.beta, 900, True)])
        shares = dict((row['name'], row['avgResultsShare'])
                      for row in self.collect()['avgIndexerSearchResultsShares'])
        self.assertEqual({'alpha': 36, 'beta': 70}, shares)  # 40 of 110 and 70 of 100

    def test_result_share_without_data(self):
        shares = [row['avgResultsShare'] for row in self.collect()['avgIndexerSearchResultsShares']]
        self.assertEqual(['N/A', 'N/A'], shares)

    def test_searches_and_downloads_are_counted_in_local_time(self):
        # Winter: 23:30 UTC on Sunday 4 January is Monday 00:30 local.
        self.search(datetime.datetime(2026, 1, 4, 23, 30))
        # Summer: 12:15 UTC on Wednesday 1 July is 14:15 local.
        self.search(datetime.datetime(2026, 7, 1, 12, 15))
        self.search(datetime.datetime(2026, 7, 1, 12, 45))
        self.download(datetime.datetime(2026, 7, 4, 22, 5))  # Sunday 00:05 local
        data = self.collect()
        searches, downloads = data['timeBasedSearchStats'], data['timeBasedDownloadStats']
        self.assertEqual({'Mon': 1, 'Wed': 2}, self.counted(searches['perDayOfWeek'], 'day'))
        self.assertEqual({0: 1, 14: 2}, self.counted(searches['perHourOfDay'], 'hour'))
        self.assertEqual({'Sun': 1}, self.counted(downloads['perDayOfWeek'], 'day'))
        self.assertEqual({0: 1}, self.counted(downloads['perHourOfDay'], 'hour'))
        # Every day and hour is listed, in order, even without activity.
        self.assertEqual(['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'],
                         [row['day'] for row in searches['perDayOfWeek']])
        self.assertEqual(list(range(24)), [row['hour'] for row in searches['perHourOfDay']])


class QuotaQueryTests(Base):
    def seed(self):
        first = database.Indexer.create(name='quota')
        database.Indexer.create(name='unrelated')
        now = datetime.datetime.utcnow()
        for hours, successful in ((1, True), (2, True), (3, False), (30, True), (50, True)):
            access = database.IndexerApiAccess.create(
                indexer=first, type='search', url='https://example.invalid', response_successful=successful,
                time=arrow.get(now - datetime.timedelta(hours=hours)).datetime)
            result = database.SearchResult.create(id='r%d' % hours, indexer=first, title='synthetic',
                                                  guid='g%d' % hours, link='https://example.invalid')
            database.IndexerNzbDownload.create(searchResult=result, apiAccess=access,
                                               title='synthetic', mode='serve')
        return first

    def decision(self, **limits):
        provider = FakeProvider('quota', **limits)
        return search.checkHitOrDownloadLimit(provider)

    def decisions(self):
        reset = (arrow.utcnow().hour + 1) % 24 or 1
        return [self.decision(hitLimit=n) for n in (1, 2, 3, 4)] + \
               [self.decision(downloadLimit=n) for n in (1, 3, 4, 5)] + \
               [self.decision(hitLimit=3, hitLimitResetTime=reset),
                self.decision(downloadLimit=4, hitLimitResetTime=reset)]

    def indexes(self):
        connection = self.other()
        try:
            return set(row[1] for row in connection.execute('PRAGMA index_list(indexerapiaccess)'))
        finally:
            connection.close()

    def plans(self):
        hit = database.IndexerApiAccess.select().where(
            (database.IndexerApiAccess.indexer == 1) & (database.IndexerApiAccess.time > arrow.utcnow()) &
            database.IndexerApiAccess.response_successful)
        downloads = database.IndexerNzbDownload.select(database.IndexerApiAccess, database.IndexerNzbDownload).join(
            database.IndexerApiAccess).where((database.IndexerApiAccess.indexer == 1) &
                                             (database.IndexerApiAccess.time > arrow.utcnow()))
        connection = self.other()
        try:
            found = []
            for query in (hit, downloads):
                sql, params = query.sql()
                plan = connection.execute('EXPLAIN QUERY PLAN SELECT COUNT(1) FROM (%s) AS wrapped' % sql,
                                          [str(value) for value in params])
                found.append(' '.join(row[-1] for row in plan))
            return found
        finally:
            connection.close()

    INDEX = 'indexerapiaccess_indexer_id_time'

    def test_new_database_uses_the_time_window_index(self):
        self.assertIn(self.INDEX, self.indexes())
        for plan in self.plans():
            self.assertIn(self.INDEX + ' (indexer_id=? AND time>?)', plan)

    def test_migration_preserves_quota_decisions_and_is_repeatable(self):
        self.seed()
        database.db.execute_sql('DROP INDEX IF EXISTS ' + self.INDEX).rowcount
        database.VersionInfo.update(version=23).execute()
        before = self.decisions()
        self.assertIn((False, 'API limit reached'), before)
        self.assertIn((False, 'Download limit reached'), before)
        self.assertIn((True, None), before)
        original = database.ensure_quota_index

        def interrupted():
            original()
            raise RuntimeError('synthetic interruption after index creation')

        database.ensure_quota_index = interrupted
        try:
            with self.assertRaises(RuntimeError):
                database.update_db(self.path)
            self.assertEqual(23, database.VersionInfo.get().version)
        finally:
            database.ensure_quota_index = original
        database.update_db(self.path)
        database.update_db(self.path)
        self.assertEqual(24, database.VersionInfo.get().version)
        self.assertIn(self.INDEX, self.indexes())
        self.assertEqual(before, self.decisions())


if __name__ == '__main__':
    unittest.main(verbosity=2)
