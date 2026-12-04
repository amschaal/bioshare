"""
Tests for how the SFTP daemon holds its database connections (sftp/server.py).

Django tidies up a web request's database connection on the way in and on the
way out.  The SFTP daemon has no web requests, only threads that live for as
long as a client stays connected, and until it did that tidying itself each of
them held one connection for the whole session.  Reading and writing file data
never queries the database, so that connection sat idle for as long as a large
file took to transfer -- and scripts/check_idle_postgres.sh terminates
connections that have been idle for over an hour.  Nothing replaced one once it
was gone: the file in flight finished, and every later request on the session
failed with "connection already closed", which the client saw as "Could not
open remote file ... Failure" for each file left in its queue.

Three things are pinned down here:

  * **The housekeeping itself** -- what _refresh_db_connections and
    _close_db_connections do to a connection, and that they leave one that is
    inside a transaction alone.

  * **Where it runs** -- around every request, after each step of the login,
    and as a session ends.

  * **That it works on a real connection** -- including one terminated the way
    the idle script terminates it.  These run on a thread of their own, as a
    session does: the test's own connection is inside the per-test transaction,
    which is exactly the case the housekeeping steps around.

Run with:  python manage.py test bioshareX.test_sftp_db_connections
"""

import contextlib
import threading
import time
from unittest import mock, skipUnless

import paramiko
from django.db import DatabaseError, Error, connection, connections
from django.test import SimpleTestCase, TestCase
from paramiko.sftp import CMD_STAT

from sftp import server as sftp_server
from sftp.server import SSHInterface


class _Connection:
    """Stands in for one of Django's per-thread database connections."""

    def __init__(self, in_atomic_block=False):
        self.in_atomic_block = in_atomic_block
        self.close = mock.Mock()
        self.close_if_unusable_or_obsolete = mock.Mock()


class TestHousekeeping(SimpleTestCase):

    def given_connections(self, *stand_ins):
        patcher = mock.patch.object(sftp_server, 'connections')
        handler = patcher.start()
        self.addCleanup(patcher.stop)
        handler.all.return_value = list(stand_ins)
        return handler

    def test_refresh_leaves_the_decision_to_django(self):
        """Age and health decide whether a connection goes, not this code."""
        one, two = _Connection(), _Connection()
        self.given_connections(one, two)

        sftp_server._refresh_db_connections()

        for stand_in in (one, two):
            stand_in.close_if_unusable_or_obsolete.assert_called_once_with()
            stand_in.close.assert_not_called()

    def test_refresh_leaves_a_connection_in_a_transaction_alone(self):
        outside, inside = _Connection(), _Connection(in_atomic_block=True)
        self.given_connections(outside, inside)

        sftp_server._refresh_db_connections()

        outside.close_if_unusable_or_obsolete.assert_called_once_with()
        inside.close_if_unusable_or_obsolete.assert_not_called()

    def test_close_closes_whatever_the_age(self):
        one, two = _Connection(), _Connection()
        self.given_connections(one, two)

        sftp_server._close_db_connections()

        for stand_in in (one, two):
            stand_in.close.assert_called_once_with()

    def test_close_leaves_a_connection_in_a_transaction_alone(self):
        outside, inside = _Connection(), _Connection(in_atomic_block=True)
        self.given_connections(outside, inside)

        sftp_server._close_db_connections()

        outside.close.assert_called_once_with()
        inside.close.assert_not_called()

    def test_only_connections_this_thread_has_opened_are_looked_at(self):
        """
        Asked without initialized_only, Django builds a connection object for
        every configured database -- on every request, since both of these run
        on the read and write path.
        """
        handler = self.given_connections()

        sftp_server._refresh_db_connections()
        sftp_server._close_db_connections()

        self.assertEqual(handler.all.mock_calls,
                         [mock.call(initialized_only=True)] * 2)


class TestEveryRequestIsRefreshed(SimpleTestCase):

    @contextlib.contextmanager
    def recording(self, events):
        with mock.patch.object(sftp_server, '_refresh_db_connections', events.refresh), \
             mock.patch.object(sftp_server, '_SFTPServer_process', events.process):
            yield

    def test_the_connection_is_refreshed_before_and_after_the_request(self):
        events = mock.Mock()
        events.process.return_value = 'reply'

        with self.recording(events):
            reply = sftp_server._SFTPServer_process_with_db_refresh('server', CMD_STAT, 7, 'msg')

        self.assertEqual(reply, 'reply')
        self.assertEqual(events.mock_calls, [
            mock.call.refresh(),
            mock.call.process('server', CMD_STAT, 7, 'msg'),
            mock.call.refresh(),
        ])

    def test_a_request_that_raises_is_still_followed_by_a_refresh(self):
        """
        The refresh afterwards is what retires a connection that failed during
        the request, so it matters most when the request did not return.
        """
        events = mock.Mock()
        events.process.side_effect = DatabaseError('connection already closed')

        with self.recording(events), self.assertRaises(DatabaseError):
            sftp_server._SFTPServer_process_with_db_refresh('server', CMD_STAT, 7, 'msg')

        self.assertEqual([name for name, args, kwargs in events.mock_calls],
                         ['refresh', 'process', 'refresh'])

    def test_this_is_what_paramiko_runs_for_every_request(self):
        self.assertIs(sftp_server.SFTPServer._process,
                      sftp_server._SFTPServer_process_with_db_refresh)


class TestTheLoginThreadKeepsNoConnection(SimpleTestCase):
    """
    The login runs on paramiko's transport thread, which never queries the
    database again once the client is in -- and, for a client that fails to
    log in, simply ends.  So each step closes the connection it opened rather
    than leaving it for a refresh that will not come.
    """

    def setUp(self):
        patcher = mock.patch.object(sftp_server, '_close_db_connections')
        self.close = patcher.start()
        self.addCleanup(patcher.stop)

    def test_after_a_password_is_accepted(self):
        interface = SSHInterface(get_user=lambda username, password: mock.Mock())
        self.assertEqual(interface.check_auth_password('someone', 'right'),
                         paramiko.AUTH_SUCCESSFUL)
        self.close.assert_called_once_with()

    def test_after_a_password_is_refused(self):
        interface = SSHInterface(get_user=lambda username, password: None)
        self.assertEqual(interface.check_auth_password('someone', 'wrong'),
                         paramiko.AUTH_FAILED)
        self.close.assert_called_once_with()

    def test_after_checking_a_password_fails_outright(self):
        def database_down(username, password):
            raise DatabaseError('down')
        interface = SSHInterface(get_user=database_down)
        with self.assertRaises(DatabaseError):
            interface.check_auth_password('someone', 'right')
        self.close.assert_called_once_with()

    def test_after_every_public_key_offered(self):
        """paramiko asks twice per key, and a client may offer several."""
        interface = SSHInterface(get_user=lambda username, password: None,
                                 get_user_by_key=lambda username, key: None)
        for offered in range(3):
            self.assertEqual(interface.check_auth_publickey('someone', object()),
                             paramiko.AUTH_FAILED)
        self.assertEqual(self.close.call_count, 3)

    def test_after_the_shares_are_loaded(self):
        with mock.patch.object(sftp_server.Share, 'user_queryset', return_value=[]):
            sftp_server.SFTPInterface(mock.Mock())
        self.close.assert_called_once_with()

    def test_after_loading_the_shares_fails(self):
        with mock.patch.object(sftp_server.Share, 'user_queryset',
                               side_effect=DatabaseError('down')):
            with self.assertRaises(DatabaseError):
                sftp_server.SFTPInterface(mock.Mock())
        self.close.assert_called_once_with()


class TestTheEndOfASession(SimpleTestCase):
    """
    session_ended records when the session's shares were last accessed.  It is
    not a request, so nothing has refreshed the connection it runs on, and it
    is the last thing the session's thread does.
    """

    def end_a_session(self, update=None):
        """End a session; return the order in which things happened."""
        with mock.patch.object(sftp_server.Share, 'user_queryset', return_value=[]), \
             mock.patch.object(sftp_server, '_close_db_connections'):
            interface = sftp_server.SFTPInterface(mock.Mock())
        interface.shares_accessed = {'a-share'}

        events = mock.Mock()
        events.update.side_effect = update
        with mock.patch.object(sftp_server, '_refresh_db_connections', events.refresh), \
             mock.patch.object(sftp_server, '_close_db_connections', events.close), \
             mock.patch.object(sftp_server, 'Share') as share:
            share.objects.filter.return_value.update = events.update
            interface.session_ended()
        return [name for name, args, kwargs in events.mock_calls]

    def test_the_connection_is_refreshed_first_and_closed_last(self):
        self.assertEqual(self.end_a_session(), ['refresh', 'update', 'close'])

    def test_a_database_error_is_logged_and_does_not_escape(self):
        """
        _SFTPServer_finish_subsystem calls session_ended before it closes the
        session's file handles, so an error escaping from here would leave
        them open.
        """
        with self.assertLogs(level='ERROR') as logs:
            order = self.end_a_session(update=DatabaseError('down'))

        self.assertEqual(order, ['refresh', 'update', 'close'])
        self.assertTrue(any('last data access' in line for line in logs.output),
                        logs.output)


def on_a_thread_of_its_own(fn):
    """
    Run `fn` on a new thread; return what it returned, or raise what it raised.

    A new thread gets a database connection of its own, as an SFTP session's
    thread does -- one outside the test's transaction, so the housekeeping
    applies to it, and one that can be terminated without taking the test
    down.  It is closed before the thread ends, because a connection left open
    would stop the test database being dropped.
    """
    outcome = {}

    def run():
        try:
            outcome['result'] = fn()
        except BaseException as e:
            outcome['error'] = e
        finally:
            connections.close_all()

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(60)
    if thread.is_alive():
        raise AssertionError('The worker thread did not finish.')
    if 'error' in outcome:
        raise outcome['error']
    return outcome['result']


def request(handler):
    """
    Put one request through the daemon's request path, with `handler` standing
    in for the SFTP operation paramiko would dispatch to.
    """
    with mock.patch.object(sftp_server, '_SFTPServer_process_original',
                           lambda server, t, request_number, msg: handler()):
        return sftp_server._SFTPServer_process_with_db_refresh(None, CMD_STAT, 1, None)


def backend_pid():
    """The server process behind this thread's connection: a query, and an identity."""
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_backend_pid()')
        return cursor.fetchone()[0]


def terminate(pid):
    """
    Terminate a connection from a second one, as check_idle_postgres.sh does
    from its psql, and wait until the server has finished with it.
    """
    other = connection.copy()
    try:
        with other.cursor() as cursor:
            cursor.execute('SELECT pg_terminate_backend(%s)', [pid])
            deadline = time.monotonic() + 10
            while True:
                cursor.execute('SELECT count(*) FROM pg_stat_activity WHERE pid = %s', [pid])
                if cursor.fetchone()[0] == 0:
                    return
                if time.monotonic() > deadline:
                    raise AssertionError('Backend %s was not terminated.' % pid)
                time.sleep(0.05)
    finally:
        other.close()


class TestConnectionsAreNotKeptIdle(TestCase):

    def test_a_request_with_no_query_of_its_own_closes_an_aged_connection(self):
        """
        During a long transfer the only requests are reads or writes, which
        never query the database -- so they are what has to close the
        connection the open before them left behind.
        """
        def session():
            connection.ensure_connection()
            connection.close_at = time.monotonic() - 1   # past CONN_MAX_AGE
            request(lambda: None)
            return connection.connection is None

        self.assertTrue(on_a_thread_of_its_own(session))

    def test_a_login_step_ends_without_a_connection(self):
        def login():
            opened = []

            def get_user(username, password):
                connection.ensure_connection()            # as authenticate() does
                opened.append(connection.connection is not None)
                return None

            SSHInterface(get_user=get_user).check_auth_password('someone', 'wrong')
            return opened, connection.connection is None

        self.assertEqual(on_a_thread_of_its_own(login), ([True], True))

    def test_a_session_ends_without_a_connection(self):
        def session():
            with mock.patch.object(sftp_server.Share, 'user_queryset', return_value=[]):
                interface = sftp_server.SFTPInterface(mock.Mock())
            # No share has this id, so the UPDATE is a real query that changes nothing.
            interface.shares_accessed = {'no-such-share'}
            with self.assertNoLogs(level='ERROR'):
                interface.session_ended()
            return connection.connection is None

        self.assertTrue(on_a_thread_of_its_own(session))


@skipUnless(connection.vendor == 'postgresql', 'Terminates a backend the way the idle script does.')
class TestAConnectionTerminatedUnderASession(TestCase):

    def test_left_alone_the_session_never_recovers(self):
        """
        The failure itself, for the record: Django does not replace a dead
        connection of its own accord, so every later query fails the same way.
        If this ever stops being true the housekeeping has become unnecessary.
        """
        def session():
            terminate(backend_pid())
            failures = 0
            for attempt in range(3):
                try:
                    backend_pid()
                except Error:
                    failures += 1
            return failures

        self.assertEqual(on_a_thread_of_its_own(session), 3)

    def test_terminated_while_idle_the_next_request_gets_a_new_connection(self):
        """
        What happened in production: the connection is terminated for sitting
        idle, and the next request is the first to find out.  It must not.
        """
        def session():
            before = backend_pid()
            terminate(before)
            # Idle for over an hour, so long past CONN_MAX_AGE.
            connection.close_at = time.monotonic() - 1
            return before, request(backend_pid)

        before, after = on_a_thread_of_its_own(session)
        self.assertNotEqual(before, after)

    def test_lost_mid_session_only_the_request_that_hit_it_fails(self):
        """
        A connection too young to have aged out -- PostgreSQL restarting
        between two requests, say -- is found dead by the request that uses
        it.  That request fails; the refresh after it retires the connection,
        so the next one does not.
        """
        def session():
            before = backend_pid()
            terminate(before)
            connection.close_at = time.monotonic() + 3600   # nowhere near CONN_MAX_AGE
            # As deployed.  With CONN_HEALTH_CHECKS on, Django would test the
            # connection before the request used it, and not even this one
            # request would be lost.
            connection.health_check_enabled = False
            with self.assertRaises(Error):
                request(backend_pid)
            return before, request(backend_pid)

        before, after = on_a_thread_of_its_own(session)
        self.assertNotEqual(before, after)
