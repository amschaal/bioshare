"""
Tests for the paramiko SFTP daemon in sftp/server.py.

Seven concerns are covered here:

  * **Availability** -- the accept loop in ``BioshareSFTPServer.serve_forever``
    is the single acceptor for the whole daemon, and ``startup.sh`` backgrounds
    it with no supervisor, so anything that escapes it takes SFTP down for every
    user until the container restarts. These tests drive the loop with a fake
    listening socket and assert it survives, cleans up, and enforces its
    session ceiling.

  * **Public key authentication** -- that a stored SSHKey admits its owner, that
    nothing else does, and that the per-method attempt budgets don't lock out a
    legitimate client.

  * **Permission caching** -- a bulk transfer used to cost one guardian query
    per file opened. These tests assert the memo holds within its window, and
    pin down what it costs: a revocation is not seen until the window passes,
    while locking the share still bites immediately.

  * **Upload buffering** -- writes are no longer flushed per block, which moves
    the reporting of a failed write from the write to the close. These tests
    assert the bytes still land, and that a failure draining the buffer reaches
    both the client and the log rather than passing as a complete upload.

  * **Path handling** -- a client path is ``/<share>/<subpath>``, normalised
    before use so that the subpath always resolves within that share. These
    tests cover repeated separators, ``.`` and ``..`` for every operation. A
    path that names a share itself is not one a client can remove, rename or
    create.

  * **Opening files** -- what an open() needs depends on what its flags can
    do: a plain read needs view and download, anything that can create, change
    or empty a file needs view and write, and reading through any handle needs
    download. An open that fails gives its descriptor back, and a connection
    can hold only so many files open at once. Of the attributes a client sends
    with a create, or with a mkdir, only the modification time is used.

  * **Share state** -- a session loads its shares when it connects. These tests
    check that it goes on acting on each share as it is now, and that nothing
    it does writes the row back as it was then.

They live in bioshareX/ rather than sftp/ so ``manage.py test bioshareX`` picks
them up; the sftp package is not in INSTALLED_APPS.

Run with:  python manage.py test bioshareX.test_sftp
"""

import base64
import contextlib
import datetime
import errno
import logging
import os
import shutil
import stat as stdlib_stat
import subprocess
import tempfile
import unittest
from unittest import mock

import paramiko
from django.conf import settings
from django.db import DatabaseError
from django.test import TestCase
from django.utils import timezone
from guardian.shortcuts import remove_perm
from paramiko.sftp import (CMD_CLOSE, SFTP_BAD_MESSAGE, SFTP_FAILURE, SFTP_OK,
                           SFTP_OP_UNSUPPORTED, SFTP_PERMISSION_DENIED)

from bioshareX.models import Filesystem, Share, ShareLog, SSHKey
from bioshareX.test_base import ShareTestBase, make_public_key
from sftp import server as sftp_server
from sftp.server import BioshareSFTPServer, PermissionDenied, SSHInterface


class _StopLoop(BaseException):
    """Breaks out of serve_forever's `while True`.

    Deliberately a BaseException: serve_forever catches Exception around every
    part of the loop precisely so that nothing escapes, so an ordinary exception
    could not end the test.
    """


class _FakeTransport:
    def __init__(self, active=True, authenticated=False):
        self._active = active
        self._authenticated = authenticated
        self.closed = False

    def is_active(self):
        return self._active

    def is_authenticated(self):
        return self._authenticated

    def close(self):
        self.closed = True
        self._active = False


def _fake_conn():
    conn = mock.Mock()
    conn.closed = False
    conn.close.side_effect = lambda: setattr(conn, 'closed', True)
    return conn


class TestServeForeverResilience(TestCase):
    """The accept loop must survive everything short of process death."""

    def setUp(self):
        super().setUp()
        with mock.patch.object(paramiko.PKey, 'from_path', return_value=mock.Mock()):
            self.server = BioshareSFTPServer('/nonexistent/host_key')

    def _run_loop(self, accept_results, **patches):
        """Drive serve_forever over a scripted accept() sequence, then stop.

        Each entry is either an exception to raise or a (conn, address) tuple.

        Every path through the loop is required to log, both because a silent
        crash-turned-continue leaves no breadcrumb to debug and because
        assertLogs captures the records instead of letting the tracebacks print
        over the test runner's output.
        """
        listening = mock.Mock()
        accepted = []

        def accept():
            if not accept_results:
                raise _StopLoop()
            result = accept_results.pop(0)
            if isinstance(result, BaseException):
                raise result
            accepted.append(result[0])
            return result

        listening.accept.side_effect = accept
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(sftp_server.socket, 'socket',
                                                  return_value=listening))
            stack.enter_context(mock.patch.object(BioshareSFTPServer,
                                                  '_reap_sessions_forever'))
            self.sleep = stack.enter_context(mock.patch.object(sftp_server.time, 'sleep'))
            if patches:
                stack.enter_context(mock.patch.multiple(BioshareSFTPServer, **patches))
            logs = stack.enter_context(self.assertLogs(level='WARNING'))
            with self.assertRaises(_StopLoop):
                self.server.serve_forever('0.0.0.0', 2233)
        self.logs = logs.output
        return accepted

    def test_accept_error_does_not_kill_the_loop(self):
        """A failed accept() is logged and the next connection is still served."""
        conn = _fake_conn()
        started = []
        self._run_loop(
            [OSError(errno.ECONNABORTED, 'aborted'), (conn, ('10.0.0.1', 5000))],
            start_sftp_session=lambda self_, c: started.append(c))
        self.assertEqual(started, [conn])
        self.assertFalse(conn.closed)  # handed to paramiko, not closed by us
        self.assertIn('SFTP accept() failed', self.logs[0])

    def test_non_oserror_from_accept_also_survived(self):
        """The loop catches Exception, not just OSError: nothing may escape it."""
        conn = _fake_conn()
        started = []
        self._run_loop([RuntimeError('unexpected'), (conn, ('10.0.0.1', 1))],
                       start_sftp_session=lambda self_, c: started.append(c))
        self.assertEqual(started, [conn])
        self.assertIn('SFTP accept() failed', self.logs[0])

    def test_fd_exhaustion_backs_off_instead_of_spinning(self):
        self._run_loop([OSError(errno.EMFILE, 'too many open files')])
        self.sleep.assert_called_once_with(BioshareSFTPServer.ACCEPT_ERROR_BACKOFF_SECONDS)

    def test_transient_accept_error_does_not_back_off(self):
        self._run_loop([OSError(errno.ECONNABORTED, 'aborted')])
        self.sleep.assert_not_called()

    def test_session_setup_failure_closes_socket_and_continues(self):
        """A handshake-time blowup must not leak the fd or stop the daemon."""
        bad, good = _fake_conn(), _fake_conn()
        calls = []

        def start(self_, conn):
            calls.append(conn)
            if conn is bad:
                raise paramiko.SSHException('negotiation exploded')

        self._run_loop([(bad, ('10.0.0.1', 1)), (good, ('10.0.0.2', 2))],
                       start_sftp_session=start)
        self.assertEqual(calls, [bad, good])
        self.assertTrue(bad.closed)     # we still owned it, so we closed it
        self.assertFalse(good.closed)   # paramiko owns this one
        self.assertIn('SFTP session setup failed', self.logs[0])

    def test_thread_exhaustion_does_not_kill_the_daemon(self):
        """The realistic crash: Transport.start_server() calls Thread.start(),
        which raises RuntimeError once the process is out of threads. Under a
        connection flood that is what used to take SFTP down for everyone."""
        first, second = _fake_conn(), _fake_conn()
        seen = []

        def start(self_, conn):
            seen.append(conn)
            if conn is first:
                raise RuntimeError("can't start new thread")

        self._run_loop([(first, ('10.0.0.1', 1)), (second, ('10.0.0.2', 2))],
                       start_sftp_session=start)
        self.assertEqual(seen, [first, second])
        self.assertTrue(first.closed)
        self.assertIn('SFTP session setup failed', self.logs[0])

    def test_connection_refused_past_session_ceiling(self):
        self.server._sessions = {_FakeTransport(): 0.0
                                 for _ in range(sftp_server.SFTP_MAX_SESSIONS)}
        conn = _fake_conn()
        started = []
        self._run_loop([(conn, ('10.0.0.1', 1))],
                       start_sftp_session=lambda self_, c: started.append(c))
        self.assertEqual(started, [])
        self.assertTrue(conn.closed)
        self.assertIn('Refusing SFTP connection', self.logs[0])

    def test_capacity_reclaimed_from_finished_sessions(self):
        """Dead transports must not permanently consume the session budget."""
        self.server._sessions = {_FakeTransport(active=False): 0.0
                                 for _ in range(sftp_server.SFTP_MAX_SESSIONS)}
        self.assertTrue(self.server._has_session_capacity())
        self.assertEqual(self.server._sessions, {})


class TestSessionReaper(TestCase):
    """paramiko applies no server-side auth timeout; _sweep_sessions is ours."""

    def setUp(self):
        super().setUp()
        with mock.patch.object(paramiko.PKey, 'from_path', return_value=mock.Mock()):
            self.server = BioshareSFTPServer('/nonexistent/host_key')

    def test_closes_connections_stalled_before_authentication(self):
        stalled = _FakeTransport(authenticated=False)
        fresh = _FakeTransport(authenticated=False)
        now = sftp_server.time.monotonic()
        self.server._sessions = {
            stalled: now - sftp_server.SFTP_AUTH_TIMEOUT_SECONDS - 1,
            fresh: now,
        }
        with self.assertLogs(level='WARNING') as logs:
            self.assertEqual(self.server._sweep_sessions(), [stalled])
        self.assertTrue(stalled.closed)
        self.assertFalse(fresh.closed)
        self.assertEqual(list(self.server._sessions), [fresh])
        self.assertIn('did not authenticate', logs.output[0])

    def test_leaves_authenticated_sessions_alone(self):
        """A long transfer is old but authenticated, and must not be cut off."""
        transferring = _FakeTransport(authenticated=True)
        self.server._sessions = {transferring: sftp_server.time.monotonic() - 86400}
        self.assertEqual(self.server._sweep_sessions(), [])
        self.assertFalse(transferring.closed)

    def test_forgets_transports_that_ended_on_their_own(self):
        done = _FakeTransport(active=False, authenticated=True)
        self.server._sessions = {done: 0.0}
        self.assertEqual(self.server._sweep_sessions(), [])
        self.assertEqual(self.server._sessions, {})

    def test_reaper_survives_a_failing_sweep(self):
        sweeps = []

        def sweep(self_):
            sweeps.append(1)
            if len(sweeps) == 1:
                raise RuntimeError('transient')
            raise _StopLoop()

        with mock.patch.object(sftp_server.time, 'sleep'), \
                mock.patch.object(BioshareSFTPServer, '_sweep_sessions', sweep):
            with self.assertLogs(level='ERROR') as logs:
                with self.assertRaises(_StopLoop):
                    self.server._reap_sessions_forever()
        self.assertEqual(len(sweeps), 2)  # it kept going after the failure
        self.assertIn('SFTP session reaper error', logs.output[0])


class _PresentedKey:
    """Stands in for the paramiko PKey the auth handler hands the server."""

    def __init__(self, line):
        self._blob = base64.b64decode(line.split()[1])

    def asbytes(self):
        return self._blob


class TestPublicKeyAuth(ShareTestBase):

    def setUp(self):
        super().setUp()
        with mock.patch.object(paramiko.PKey, 'from_path', return_value=mock.Mock()):
            self.server = BioshareSFTPServer('/nonexistent/host_key')
        self.key_line = make_public_key('ssh-ed25519', comment='laptop')
        self.stored = SSHKey.objects.create(user=self.owner, name='laptop',
                                            key=self.key_line)

    def test_uploaded_key_authenticates_its_owner(self):
        user = self.server.get_user_by_key(self.owner.username,
                                           _PresentedKey(self.key_line))
        self.assertEqual(user, self.owner)

    def test_key_does_not_authenticate_a_different_account(self):
        self.assertIsNone(self.server.get_user_by_key(
            self.other.username, _PresentedKey(self.key_line)))

    def test_deleted_key_stops_working_immediately(self):
        self.stored.delete()
        self.assertIsNone(self.server.get_user_by_key(
            self.owner.username, _PresentedKey(self.key_line)))

    def test_unknown_key_is_rejected(self):
        self.assertIsNone(self.server.get_user_by_key(
            self.owner.username, _PresentedKey(make_public_key(filler=b'\x99'))))

    def test_deactivated_account_cannot_use_its_key(self):
        """authenticate() would apply this check for us; the key path can't."""
        self.owner.is_active = False
        self.owner.save()
        self.assertIsNone(self.server.get_user_by_key(
            self.owner.username, _PresentedKey(self.key_line)))

    def test_anonymous_has_no_key_path(self):
        """Anonymous access is a password-path concept; it has no key to present."""
        self.assertIsNone(self.server.get_user_by_key(
            'anonymous', _PresentedKey(self.key_line)))

    def test_unparseable_stored_key_is_skipped_not_fatal(self):
        """A row predating validation must be stepped over, not raised through.

        Deleting the good key first is what makes this deterministic: the loop
        returns on the first match and the queryset has no explicit ordering, so
        with both rows present the garbage one may never be reached at all.
        """
        self.stored.delete()
        SSHKey.objects.create(user=self.owner, name='legacy', key='garbage')
        with self.assertLogs(level='WARNING') as logs:
            user = self.server.get_user_by_key(self.owner.username,
                                               _PresentedKey(self.key_line))
        self.assertIsNone(user)
        self.assertIn('unparseable stored SSH key', logs.output[0])

    def test_unparseable_row_does_not_block_a_valid_key(self):
        """Whichever order the two rows come back in, the good one still wins."""
        SSHKey.objects.create(user=self.owner, name='legacy', key='garbage')
        # The garbage row may or may not be reached before the match, so whether
        # a warning is emitted is not something this test can assert either way.
        # Mute instead, so the outcome doesn't depend on row order.
        logging.disable(logging.WARNING)
        self.addCleanup(logging.disable, logging.NOTSET)
        user = self.server.get_user_by_key(self.owner.username,
                                           _PresentedKey(self.key_line))
        self.assertEqual(user, self.owner)

    def test_matching_is_independent_of_comment_and_whitespace(self):
        body = self.key_line.split()[1]
        self.stored.key = '  ssh-ed25519  %s  someone@elsewhere  \n' % body
        self.stored.save()
        self.assertEqual(
            self.server.get_user_by_key(self.owner.username, _PresentedKey(self.key_line)),
            self.owner)


class TestSSHInterfaceAuth(TestCase):
    """The paramiko-facing auth surface: advertised methods and attempt budgets."""

    def _interface(self, user=None, key_user=None):
        return SSHInterface(get_user=lambda u, p: user,
                            get_user_by_key=lambda u, k: key_user)

    def test_publickey_is_advertised_first(self):
        self.assertEqual(self._interface().get_allowed_auths('bob'),
                         'publickey,password')

    def test_only_password_advertised_without_a_key_resolver(self):
        interface = SSHInterface(get_user=lambda u, p: None)
        self.assertEqual(interface.get_allowed_auths('bob'), 'password')
        self.assertEqual(interface.check_auth_publickey('bob', object()),
                         paramiko.AUTH_FAILED)

    def test_successful_key_auth_sets_the_session_user(self):
        sentinel = object()
        interface = self._interface(key_user=sentinel)
        self.assertEqual(interface.check_auth_publickey('bob', object()),
                         paramiko.AUTH_SUCCESSFUL)
        self.assertIs(interface.user, sentinel)

    def test_key_offers_do_not_consume_the_password_budget(self):
        """paramiko calls check_auth_publickey twice per key, and OpenSSH offers
        every key in ~/.ssh before falling back to a password. A shared counter
        would deny the fallback the client was legitimately heading for."""
        interface = self._interface(user='pw-user', key_user=None)
        for _ in range(SSHInterface.MAX_AUTH_ATTEMPTS * 2):
            interface.check_auth_publickey('bob', object())
        self.assertEqual(interface.check_auth_password('bob', 'secret'),
                         paramiko.AUTH_SUCCESSFUL)

    def test_password_budget_still_bounded(self):
        interface = self._interface(user=None)
        for _ in range(SSHInterface.MAX_AUTH_ATTEMPTS):
            self.assertEqual(interface.check_auth_password('bob', 'wrong'),
                             paramiko.AUTH_FAILED)
        interface.get_user = lambda u, p: 'right-this-time'
        with self.assertLogs(level='WARNING') as logs:
            self.assertEqual(interface.check_auth_password('bob', 'correct'),
                             paramiko.AUTH_FAILED)
        self.assertIn('Auth attempt limit exceeded', logs.output[0])

    def test_key_budget_bounded_too(self):
        interface = self._interface(key_user=None)
        for _ in range(SSHInterface.MAX_PUBLICKEY_ATTEMPTS):
            interface.check_auth_publickey('bob', object())
        interface.get_user_by_key = lambda u, k: 'right-this-time'
        with self.assertLogs(level='WARNING') as logs:
            self.assertEqual(interface.check_auth_publickey('bob', object()),
                             paramiko.AUTH_FAILED)
        self.assertIn('Public key attempt limit exceeded', logs.output[0])

    def test_resolver_error_fails_closed(self):
        def boom(username, key):
            raise RuntimeError('database is on fire')
        interface = SSHInterface(get_user=lambda u, p: None, get_user_by_key=boom)
        with self.assertLogs(level='ERROR') as logs:
            self.assertEqual(interface.check_auth_publickey('bob', object()),
                             paramiko.AUTH_FAILED)
        self.assertFalse(hasattr(interface, 'user'))
        self.assertIn('Error resolving public key', logs.output[0])


class _FakeSession:
    """Stands in for the SSHInterface the SFTP subsystem is handed."""

    def __init__(self, user):
        self.user = user


class _FlushFails:
    """
    Wraps an open file so that flush() fails the way a full filesystem makes it
    fail, while close() still records that the descriptor was released.
    """

    def __init__(self, wrapped, error):
        self._wrapped = wrapped
        self._error = error
        self.close_called = False

    def flush(self):
        raise self._error

    def close(self):
        self.close_called = True
        self._wrapped.close()

    def __getattr__(self, name):
        return getattr(self._wrapped, name)


class _SFTPInterfaceTestCase(ShareTestBase):

    def interface_for(self, user):
        return sftp_server.SFTPInterface(_FakeSession(user))

    def path(self, subpath='hello.txt', share=None):
        return '/%s/%s' % ((share or self.share).slug_or_id, subpath)

    @contextlib.contextmanager
    def no_cache(self):
        """Run with the memo disabled, as SFTP_PERMISSION_CACHE_SECONDS = 0 does."""
        with mock.patch.object(sftp_server, 'SFTP_PERMISSION_CACHE_SECONDS', 0):
            yield


class TestPermissionCaching(_SFTPInterfaceTestCase):
    """
    Permissions used to be read from guardian on every open() and every
    operation behind permissions_required, so a bulk transfer cost one query
    per file. See SFTP_PERMISSION_CACHE_SECONDS.
    """

    def test_repeated_lookups_do_not_re_query(self):
        interface = self.interface_for(self.writer)
        interface._get_bioshare_path_permissions(self.path())
        # The point of the change: opening 500 more files costs no queries.
        with self.assertNumQueries(0):
            for _ in range(500):
                interface._get_bioshare_path_permissions(self.path())

    def test_a_zero_window_disables_the_memo_entirely(self):
        with self.no_cache():
            interface = self.interface_for(self.writer)
            self.assertIn(Share.PERMISSION_WRITE,
                          interface._get_bioshare_path_permissions(self.path()))
            remove_perm(Share.PERMISSION_WRITE, self.writer, self.share)
            self.assertNotIn(Share.PERMISSION_WRITE,
                             interface._get_bioshare_path_permissions(self.path()))

    def test_a_revocation_inside_the_window_is_not_seen_until_it_expires(self):
        """
        The cost of caching, asserted rather than left to folklore: a
        permission revoked mid-session keeps working for up to
        SFTP_PERMISSION_CACHE_SECONDS. Locking the share is the immediate
        escape hatch -- see TestLockStateFreshness.
        """
        interface = self.interface_for(self.writer)
        self.assertIn(Share.PERMISSION_WRITE,
                      interface._get_bioshare_path_permissions(self.path()))

        remove_perm(Share.PERMISSION_WRITE, self.writer, self.share)

        # Still granted, because the window has not passed.
        self.assertIn(Share.PERMISSION_WRITE,
                      interface._get_bioshare_path_permissions(self.path()))
        # Gone as soon as it has.
        with self.no_cache():
            self.assertNotIn(Share.PERMISSION_WRITE,
                             interface._get_bioshare_path_permissions(self.path()))

    def test_narrowing_one_result_does_not_narrow_the_next(self):
        """
        _get_bioshare_path_permissions strips WRITE and DELETE in place for
        paths that aren't real. Were it handed the cached list itself, that
        removal would persist, and one request for a path under a symlink would
        silently strip write access for the rest of the session.
        """
        interface = self.interface_for(self.writer)
        interface._share_permissions(self.share).remove(Share.PERMISSION_WRITE)
        self.assertIn(Share.PERMISSION_WRITE,
                      interface._share_permissions(self.share))

    def test_each_share_is_memoised_separately(self):
        second = self.make_share(self.owner, name='Second')
        self.grant(self.writer, Share.PERMISSION_VIEW, share=second)
        self.write_share_file('other.txt', share=second)
        interface = self.interface_for(self.writer)

        self.assertIn(Share.PERMISSION_WRITE,
                      interface._get_bioshare_path_permissions(self.path()))
        self.assertNotIn(Share.PERMISSION_WRITE,
                         interface._get_bioshare_path_permissions(
                             self.path('other.txt', share=second)))


class TestLockStateFreshness(_SFTPInterfaceTestCase):
    """
    A session's Share objects are loaded once at connect time, so before
    _refresh_share_state an administrator locking a share had no effect at all
    on a transfer already in progress.
    """

    def lock_in_database(self):
        """Lock without touching the session's in-memory Share, as the web UI does."""
        Share.objects.filter(id=self.share.id).update(locked=True)

    def test_a_share_locked_mid_session_stops_being_served(self):
        interface = self.interface_for(self.writer)
        self.assertTrue(interface._get_share(self.path()))
        self.lock_in_database()
        with self.no_cache():
            with self.assertRaises(PermissionDenied):
                interface._get_share(self.path())

    def test_locking_overrides_a_still_warm_permission_memo(self):
        interface = self.interface_for(self.writer)
        interface._get_bioshare_path_permissions(self.path())
        self.lock_in_database()
        with self.no_cache():
            with self.assertRaises(PermissionDenied):
                interface._get_bioshare_path_permissions(self.path())

    def test_the_lock_flag_is_not_re_read_on_every_operation(self):
        interface = self.interface_for(self.writer)
        interface._get_share(self.path())
        with self.assertNumQueries(0):
            for _ in range(100):
                interface._get_share(self.path())

    def test_a_share_deleted_mid_session_is_denied(self):
        interface = self.interface_for(self.writer)
        interface._get_share(self.path())
        Share.objects.filter(id=self.share.id).delete()

        with self.no_cache():
            with self.assertLogs(level='WARNING') as logs:
                with self.assertRaises(PermissionDenied):
                    interface._get_share(self.path())
        self.assertIn('Share disappeared', logs.output[0])

    def test_a_re_read_that_fails_is_made_again_by_the_next_request(self):
        """
        A re-read that raises has told the session nothing. It does not count
        as one made: the next request asks again, rather than serving the share
        as it was for another SFTP_PERMISSION_CACHE_SECONDS.
        """
        interface = self.interface_for(self.writer)
        self.lock_in_database()

        with mock.patch.object(Share.objects, 'filter',
                               side_effect=DatabaseError('connection already closed')):
            with self.assertRaises(DatabaseError):
                interface._get_share(self.path())

        with self.assertRaises(PermissionDenied):
            interface._get_share(self.path())


class TestUploadBuffering(_SFTPInterfaceTestCase):
    """
    Writes are no longer flushed per block (SFTP_WRITE_BUFFER_SIZE), which
    moves the reporting of a failed write from the write to the close.
    """

    def open_handle(self, subpath, flags, user=None):
        interface = self.interface_for(user or self.writer)
        handle = interface.open(self.path(subpath), flags, None)
        self.assertNotIsInstance(handle, int, 'open() failed: %r' % (handle,))
        return handle

    def open_for_write(self, subpath='upload.bin'):
        handle = self.open_handle(subpath, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
        return handle, os.path.join(self.share.get_path(), subpath)

    def test_blocks_are_buffered_rather_than_written_straight_through(self):
        handle, real_path = self.open_for_write()
        for i in range(4):
            self.assertEqual(handle.write(i * 32768, b'x' * 32768), SFTP_OK)
        self.assertEqual(os.path.getsize(real_path), 0)
        handle.close()
        self.assertEqual(os.path.getsize(real_path), 4 * 32768)

    def test_a_block_larger_than_the_buffer_still_lands(self):
        handle, real_path = self.open_for_write()
        payload = b'y' * (sftp_server.SFTP_WRITE_BUFFER_SIZE * 2)
        self.assertEqual(handle.write(0, payload), SFTP_OK)
        handle.close()
        with open(real_path, 'rb') as f:
            self.assertEqual(f.read(), payload)

    def test_fstat_on_the_handle_accounts_for_buffered_bytes(self):
        """A client checking its own upload's size must not see it lag."""
        handle, _ = self.open_for_write()
        handle.write(0, b'z' * 1024)
        self.assertEqual(handle.stat().st_size, 1024)
        handle.close()

    def test_a_failed_flush_on_close_is_reported_and_logged(self):
        """
        paramiko answers CMD_CLOSE with SFTP_OK unless close() raises, so
        swallowing this would report a truncated upload as a complete one.
        """
        handle, _ = self.open_for_write()
        handle.write(0, b'w' * 1024)
        handle.readfile = handle.writefile = _FlushFails(
            handle.writefile, OSError(errno.ENOSPC, 'No space left on device'))

        with self.assertLogs(level='ERROR') as logs:
            with self.assertRaises(OSError):
                handle.close()

        self.assertIn('upload.bin', logs.output[0])
        self.assertIn('No space left', logs.output[0])
        # The descriptor is released even though the flush failed.
        self.assertTrue(handle.writefile.close_called)

    def test_uploads_are_buffered_above_the_client_block_size(self):
        """
        Python writes anything larger than the buffer straight to the fd, so
        this only pays off while the buffer exceeds the client's block size --
        which is why dropping the per-block flush() on its own changed nothing.
        """
        self.assertGreater(sftp_server.SFTP_WRITE_BUFFER_SIZE, 32768)

    def test_downloads_keep_pythons_default_buffer(self):
        """
        A large read buffer means readahead, which would multiply the cost of
        the scattered small reads sshfs and rclone's VFS layer make.
        """
        buffering = []
        real_open_file = sftp_server._open_file

        def record(path, flags, mode, fstr, size):
            if fstr in ('rb', 'wb'):
                buffering.append((fstr, size))
            return real_open_file(path, flags, mode, fstr, size)

        with mock.patch.object(sftp_server, '_open_file', record):
            self.open_handle('hello.txt', os.O_RDONLY, user=self.downloader).close()
            self.open_for_write()[0].close()

        self.assertEqual(buffering,
                         [('rb', -1), ('wb', sftp_server.SFTP_WRITE_BUFFER_SIZE)])


class TestSessionTeardown(_SFTPInterfaceTestCase):

    def test_one_failing_handle_does_not_strand_the_others(self):
        """
        A full filesystem fails every session's flush at once, and paramiko
        closes the handle table in a bare loop (sftp_server.py:172-175) that the
        first raising handle aborts -- leaving every later handle's descriptor
        open, which is the exhaustion SFTP_MAX_SESSIONS exists to prevent.
        """
        interface = self.interface_for(self.writer)
        handles = []
        for name in ('a.bin', 'b.bin', 'c.bin'):
            handle = interface.open(self.path(name), os.O_WRONLY | os.O_CREAT, None)
            self.assertNotIsInstance(handle, int, 'open() failed: %r' % (handle,))
            handle.write(0, b'data')
            handles.append(handle)

        broken = handles[1]
        broken.readfile = broken.writefile = _FlushFails(
            broken.writefile, OSError(errno.ENOSPC, 'No space left on device'))

        # Bypass SFTPServer.__init__; only these three attributes are touched,
        # plus the channel SubsystemHandler.finish_subsystem closes (name-mangled
        # because it is set in that class's own __init__).
        server = sftp_server.SFTPServer.__new__(sftp_server.SFTPServer)
        server.server = mock.Mock()
        server._SubsystemHandler__channel = mock.Mock()
        server.file_table = {str(i): h for i, h in enumerate(handles)}
        server.folder_table = {}

        with self.assertLogs(level='ERROR') as logs:
            sftp_server._SFTPServer_finish_subsystem(server)

        self.assertTrue(any('Error closing an SFTP handle' in line
                            for line in logs.output), logs.output)
        self.assertTrue(handles[0].writefile.closed)
        self.assertTrue(handles[2].writefile.closed)
        self.assertTrue(broken.writefile.close_called)
        self.assertEqual(server.file_table, {})


class _CloseMessage:
    """The CMD_CLOSE payload paramiko hands _process: just a handle."""

    def __init__(self, handle):
        self.handle = handle

    def get_binary(self):
        return self.handle


class TestCloseStatus(_SFTPInterfaceTestCase):
    """
    Since writes stopped being flushed per block, close() is where a failed
    upload surfaces -- so the close response is the client's only report, and
    it has to carry the reason. See _SFTPServer_process.
    """

    def sftp_server(self):
        server = sftp_server.SFTPServer.__new__(sftp_server.SFTPServer)
        server.file_table = {}
        server.folder_table = {}
        server.sent = []
        server._send_status = lambda number, code, desc=None: server.sent.append((code, desc))
        return server

    def open_upload(self, subpath='upload.bin'):
        interface = self.interface_for(self.writer)
        handle = interface.open(self.path(subpath), os.O_WRONLY | os.O_CREAT, None)
        self.assertNotIsInstance(handle, int, 'open() failed: %r' % (handle,))
        handle.write(0, b'payload')
        return handle

    def close_through_process(self, server, handle):
        server.file_table[b'H'] = handle
        sftp_server._SFTPServer_process(server, CMD_CLOSE, 1, _CloseMessage(b'H'))

    def test_a_clean_close_still_reports_success(self):
        server = self.sftp_server()
        self.close_through_process(server, self.open_upload())
        self.assertEqual(server.sent, [(SFTP_OK, None)])

    def test_a_full_filesystem_reports_why_not_just_failure(self):
        """
        SFTP v3 has no status code for ENOSPC, so the code is SFTP_FAILURE
        either way -- but the description is what rclone prints, and 'Failure'
        alone sends the operator to the server log.
        """
        handle = self.open_upload()
        handle.readfile = handle.writefile = _FlushFails(
            handle.writefile, OSError(errno.ENOSPC, 'No space left on device'))

        server = self.sftp_server()
        with self.assertLogs(level='ERROR'):
            self.close_through_process(server, handle)

        self.assertEqual(server.sent, [(SFTP_FAILURE, 'No space left on device')])

    def test_the_errno_still_selects_the_status_code(self):
        handle = self.open_upload()
        handle.readfile = handle.writefile = _FlushFails(
            handle.writefile, OSError(errno.EACCES, 'Permission denied'))

        server = self.sftp_server()
        with self.assertLogs(level='ERROR'):
            self.close_through_process(server, handle)

        self.assertEqual(server.sent, [(SFTP_PERMISSION_DENIED, 'Permission denied')])

    def test_a_failed_close_does_not_leave_the_handle_behind(self):
        """
        paramiko's version deletes the handle only after close() returns, so a
        close that raised left it in the table for finish_subsystem to close a
        second time.
        """
        handle = self.open_upload()
        handle.readfile = handle.writefile = _FlushFails(
            handle.writefile, OSError(errno.ENOSPC, 'No space left on device'))

        server = self.sftp_server()
        with self.assertLogs(level='ERROR'):
            self.close_through_process(server, handle)

        self.assertEqual(server.file_table, {})
        self.assertTrue(handle.writefile.close_called)

    def test_an_unknown_handle_is_rejected(self):
        server = self.sftp_server()
        sftp_server._SFTPServer_process(server, CMD_CLOSE, 1, _CloseMessage(b'nope'))
        self.assertEqual(server.sent, [(SFTP_BAD_MESSAGE, 'Invalid handle')])

    def test_every_other_request_is_left_to_paramiko(self):
        server = self.sftp_server()
        with mock.patch.object(sftp_server, '_SFTPServer_process_original') as original:
            for opcode in (CMD_CLOSE + 1, CMD_CLOSE + 2):
                sftp_server._SFTPServer_process(server, opcode, 1, _CloseMessage(b'x'))
        self.assertEqual(original.call_count, 2)
        self.assertEqual(server.sent, [])


def attrs(mtime=None, mode=None, size=None, atime=None):
    """Build the SFTPAttributes a client sends with SETSTAT / FSETSTAT."""
    attr = paramiko.SFTPAttributes()
    attr._flags = 0
    if mtime is not None:
        attr.st_atime = atime if atime is not None else mtime
        attr.st_mtime = mtime
        attr._flags |= attr.FLAG_AMTIME
    if mode is not None:
        attr.st_mode = mode
        attr._flags |= attr.FLAG_PERMISSIONS
    if size is not None:
        attr.st_size = size
        attr._flags |= attr.FLAG_SIZE
    return attr


A_TIME = 1400000000  # 2014-05-13, safely distinct from anything the tests create


class TestSetModificationTime(_SFTPInterfaceTestCase):
    """
    Refusing CMD_SETSTAT outright made the server unusable with rclone, which
    sets the modtime after every upload and discards the transfer if it fails.
    """

    def real(self, subpath='hello.txt'):
        return os.path.join(self.share.get_path(), subpath)

    def test_a_client_can_set_the_modification_time(self):
        interface = self.interface_for(self.writer)
        self.assertEqual(interface.chattr(self.path(), attrs(mtime=A_TIME)), SFTP_OK)
        self.assertEqual(int(os.stat(self.real()).st_mtime), A_TIME)

    def test_the_access_time_comes_along(self):
        interface = self.interface_for(self.writer)
        interface.chattr(self.path(), attrs(mtime=A_TIME, atime=A_TIME + 60))
        self.assertEqual(int(os.stat(self.real()).st_atime), A_TIME + 60)

    def test_it_requires_write_permission(self):
        """Setting an mtime is a modification, so view alone must not do it."""
        before = os.stat(self.real()).st_mtime
        interface = self.interface_for(self.downloader)
        self.assertEqual(interface.chattr(self.path(), attrs(mtime=A_TIME)),
                         SFTP_PERMISSION_DENIED)
        self.assertEqual(os.stat(self.real()).st_mtime, before)

    def test_a_bare_chmod_is_still_refused(self):
        """
        Shares have their own ownership and mode conventions that the web
        application depends on. Reporting OK for a chmod we did not perform
        would be worse than refusing it.
        """
        before = os.stat(self.real()).st_mode
        interface = self.interface_for(self.writer)
        self.assertEqual(interface.chattr(self.path(), attrs(mode=0o777)),
                         SFTP_OP_UNSUPPORTED)
        self.assertEqual(os.stat(self.real()).st_mode, before)

    def test_a_mode_alongside_an_mtime_does_not_fail_the_request(self):
        """
        `sftp -p` sends both. Failing the whole transfer over the half we
        decline would repeat the mistake that broke rclone.
        """
        before = os.stat(self.real()).st_mode
        interface = self.interface_for(self.writer)
        self.assertEqual(interface.chattr(self.path(), attrs(mtime=A_TIME, mode=0o777)),
                         SFTP_OK)
        self.assertEqual(int(os.stat(self.real()).st_mtime), A_TIME)
        self.assertEqual(os.stat(self.real()).st_mode, before)

    def test_a_size_is_refused_rather_than_ignored(self):
        """
        set_file_attr implements a size change as open(filename, 'w+'), which
        truncates. Silently returning OK for a truncate that did not happen
        would be a lie the client can act on.
        """
        interface = self.interface_for(self.writer)
        self.assertEqual(interface.chattr(self.path(), attrs(size=0)),
                         SFTP_OP_UNSUPPORTED)
        self.assertEqual(os.path.getsize(self.real()), len(b'Hello bioshare!\n'))

    def test_a_size_is_refused_even_alongside_an_mtime(self):
        interface = self.interface_for(self.writer)
        self.assertEqual(interface.chattr(self.path(), attrs(mtime=A_TIME, size=0)),
                         SFTP_OP_UNSUPPORTED)
        self.assertEqual(os.path.getsize(self.real()), len(b'Hello bioshare!\n'))

    def test_a_locked_share_still_refuses(self):
        interface = self.interface_for(self.writer)
        Share.objects.filter(id=self.share.id).update(locked=True)
        with self.no_cache():
            self.assertEqual(interface.chattr(self.path(), attrs(mtime=A_TIME)),
                             SFTP_PERMISSION_DENIED)


class TestSetModificationTimeOnAnOpenHandle(_SFTPInterfaceTestCase):
    """
    CMD_FSETSTAT is routed straight to the handle without going near the share
    (paramiko sftp_server.py:489-499), so the handle is the only place
    authorisation can be checked -- and it never was.
    """

    def real(self, subpath='hello.txt'):
        return os.path.join(self.share.get_path(), subpath)

    def open_as(self, user, flags=os.O_RDONLY, subpath='hello.txt'):
        handle = self.interface_for(user).open(self.path(subpath), flags, None)
        self.assertNotIsInstance(handle, int, 'open() failed: %r' % (handle,))
        return handle

    def test_a_writer_can_set_the_modification_time(self):
        handle = self.open_as(self.writer, os.O_WRONLY | os.O_CREAT)
        self.assertEqual(handle.chattr(attrs(mtime=A_TIME)), SFTP_OK)
        handle.close()
        self.assertEqual(int(os.stat(self.real()).st_mtime), A_TIME)

    def test_a_read_only_handle_cannot_truncate_the_file(self):
        """
        The hole this closes: opening for reading needs only view + download,
        and FSETSTAT with a size reached set_file_attr, which truncates. A user
        with no write permission could empty any file they could download.
        """
        handle = self.open_as(self.downloader)
        self.assertEqual(handle.chattr(attrs(size=0)), SFTP_PERMISSION_DENIED)
        handle.close()
        self.assertEqual(os.path.getsize(self.real()), len(b'Hello bioshare!\n'))

    def test_a_read_only_handle_cannot_chmod_the_file(self):
        before = os.stat(self.real()).st_mode
        handle = self.open_as(self.downloader)
        self.assertEqual(handle.chattr(attrs(mode=0o777)), SFTP_PERMISSION_DENIED)
        handle.close()
        self.assertEqual(os.stat(self.real()).st_mode, before)

    def test_a_read_only_handle_cannot_set_the_modification_time_either(self):
        before = os.stat(self.real()).st_mtime
        handle = self.open_as(self.downloader)
        self.assertEqual(handle.chattr(attrs(mtime=A_TIME)), SFTP_PERMISSION_DENIED)
        handle.close()
        self.assertEqual(os.stat(self.real()).st_mtime, before)

    def test_a_writer_still_cannot_truncate_through_fsetstat(self):
        handle = self.open_as(self.writer, os.O_WRONLY | os.O_CREAT)
        self.assertEqual(handle.chattr(attrs(size=0)), SFTP_OP_UNSUPPORTED)
        handle.close()
        self.assertEqual(os.path.getsize(self.real()), len(b'Hello bioshare!\n'))


class TestRename(_SFTPInterfaceTestCase):
    """
    rclone uploads to <name>.<hash>.partial and renames on completion, so every
    single file in a transfer goes through here.
    """

    def setUp(self):
        super().setUp()
        # rename requires write AND delete; the base writer holds only write.
        self.grant(self.writer, Share.PERMISSION_DELETE)

    def real(self, subpath):
        return os.path.join(self.share.get_path(), subpath)

    def test_a_rename_reports_success(self):
        """
        The regression: rename reassigned oldpath to the real filesystem path
        and then passed it to _path_modified, which re-resolves the share from
        an SFTP path and so went looking for a share called 'data'. os.rename
        had already run, so the file moved and the client was told it had not --
        rclone reported 'partial file rename failed' for every file in the
        transfer.
        """
        interface = self.interface_for(self.writer)
        self.write_share_file('upload.partial', b'contents')
        result = interface.rename(self.path('upload.partial'), self.path('upload.txt'))
        self.assertEqual(result, SFTP_OK)
        self.assertTrue(os.path.exists(self.real('upload.txt')))
        self.assertFalse(os.path.exists(self.real('upload.partial')))

    def test_a_rename_is_logged_against_the_share(self):
        interface = self.interface_for(self.writer)
        self.write_share_file('upload.partial', b'contents')
        interface.rename(self.path('upload.partial'), self.path('upload.txt'))

        log = ShareLog.objects.filter(share=self.share,
                                      action=ShareLog.ACTION_RENAMED).last()
        self.assertIsNotNone(log, 'no ShareLog written')
        self.assertIn('upload.partial', log.text)
        self.assertIn('upload.txt', log.text)
        # The subpath within the share, not /data/shares/<id>/... -- a real
        # filesystem path is what the bug would have recorded here.
        self.assertEqual(log.paths, ['upload.partial'])

    def test_a_rename_updates_the_share_modified_date(self):
        was = timezone.now() - datetime.timedelta(days=1)
        Share.objects.filter(id=self.share.id).update(updated=was)

        interface = self.interface_for(self.writer)
        self.write_share_file('upload.partial', b'contents')
        interface.rename(self.path('upload.partial'), self.path('upload.txt'))

        self.share.refresh_from_db()
        self.assertGreater(self.share.updated, was)

    def test_renaming_into_a_share_without_write_is_refused(self):
        elsewhere = self.make_share(self.other, name='Someone elses share')
        self.grant(self.writer, Share.PERMISSION_VIEW, share=elsewhere)
        interface = self.interface_for(self.writer)
        self.write_share_file('upload.partial', b'contents')

        result = interface.rename(self.path('upload.partial'),
                                  self.path('landing.txt', share=elsewhere))

        self.assertEqual(result, SFTP_PERMISSION_DENIED)
        self.assertTrue(os.path.exists(self.real('upload.partial')))
        self.assertFalse(os.path.exists(
            os.path.join(elsewhere.get_path(), 'landing.txt')))

    def test_renaming_something_that_is_not_there(self):
        interface = self.interface_for(self.writer)
        result = interface.rename(self.path('nope.partial'), self.path('nope.txt'))
        self.assertEqual(result, paramiko.SFTP_NO_SUCH_FILE)

    def test_a_read_only_session_cannot_rename(self):
        interface = self.interface_for(self.downloader)
        self.write_share_file('upload.partial', b'contents')
        self.assertEqual(
            interface.rename(self.path('upload.partial'), self.path('upload.txt')),
            SFTP_PERMISSION_DENIED)
        self.assertTrue(os.path.exists(self.real('upload.partial')))


class TestUnknownShareIsDenied(_SFTPInterfaceTestCase):

    def test_an_unknown_share_is_denied_not_reported_as_a_server_fault(self):
        """
        The message this raises never formatted: a stray '}' made str.format
        raise ValueError, which sftp_response did not catch, so paramiko's
        catch-all answered SFTP_FAILURE. A path naming a share the session
        cannot see came back as a server fault rather than a denial -- and it is
        what turned the rename bug into an opaque 'Failure'.
        """
        interface = self.interface_for(self.writer)
        with self.assertLogs(level='WARNING'):
            with self.assertRaises(PermissionDenied):
                interface._get_share('/data/shares/somewhere/else')

    def test_the_denial_names_the_share_it_could_not_find(self):
        interface = self.interface_for(self.writer)
        with self.assertLogs(level='WARNING'):
            with self.assertRaises(PermissionDenied) as caught:
                interface._get_share('/nosuchshare/file.txt')
        self.assertIn('nosuchshare', str(caught.exception))


class TestUnexpectedErrorsAreLogged(_SFTPInterfaceTestCase):

    def test_an_unexpected_exception_is_logged_and_reported(self):
        """
        paramiko answers SFTP_FAILURE for anything that escapes an operation,
        but logs the traceback at DEBUG while start_sftp runs the root logger at
        INFO. Thousands of failed renames left nothing on the server to diagnose
        them by.
        """
        interface = self.interface_for(self.owner)
        with mock.patch.object(sftp_server.SFTPInterface, '_realpath',
                               side_effect=ValueError('something unforeseen')):
            with self.assertLogs(level='ERROR') as logs:
                result = interface.remove(self.path())

        self.assertEqual(result, SFTP_FAILURE)
        self.assertIn('Unhandled error in SFTP remove', logs.output[0])
        self.assertIn('something unforeseen', logs.output[0])

    def test_ordinary_denials_are_not_logged_as_errors(self):
        """A denial is a normal outcome, not a server fault."""
        interface = self.interface_for(self.downloader)
        with self.assertLogs(level='ERROR') as logs:
            # assertLogs fails outright with no records, so emit one of our own
            # and assert nothing joined it.
            logging.getLogger().error('sentinel')
            self.assertEqual(interface.remove(self.path()), SFTP_PERMISSION_DENIED)
        self.assertEqual(len(logs.output), 1, logs.output)


class TestMkdir(_SFTPInterfaceTestCase):

    def real(self, subpath):
        return os.path.join(self.share.get_path(), subpath)

    def test_a_directory_is_created(self):
        interface = self.interface_for(self.writer)
        self.assertEqual(interface.mkdir(self.path('new'), None), SFTP_OK)
        self.assertTrue(os.path.isdir(self.real('new')))

    def test_creating_a_directory_that_is_already_there_succeeds(self):
        """
        Clients mean "make sure this exists". With more than one transfer in
        flight they race on a shared parent -- rclone checks and then creates,
        so every worker passes the check and all but one gets EEXIST. Failing
        that aborted a file copy over nothing.
        """
        interface = self.interface_for(self.writer)
        self.assertEqual(interface.mkdir(self.path('docs'), None), SFTP_OK)
        self.assertTrue(os.path.isdir(self.real('docs')))

    def test_concurrent_creates_all_succeed(self):
        interface = self.interface_for(self.writer)
        results = [interface.mkdir(self.path('shared'), None) for _ in range(5)]
        self.assertEqual(results, [SFTP_OK] * 5)

    def test_a_file_in_the_way_is_still_a_failure(self):
        """A real conflict, not a race -- this must not be smoothed over."""
        interface = self.interface_for(self.writer)
        with self.assertLogs(level='WARNING') as logs:
            result = interface.mkdir(self.path('hello.txt'), None)
        self.assertEqual(result, SFTP_FAILURE)
        self.assertFalse(os.path.isdir(self.real('hello.txt')))
        self.assertIn('SFTP mkdir failed', logs.output[0])

    def test_it_requires_write_permission(self):
        interface = self.interface_for(self.downloader)
        self.assertEqual(interface.mkdir(self.path('new'), None),
                         SFTP_PERMISSION_DENIED)
        self.assertFalse(os.path.exists(self.real('new')))


class TestOSErrorsAreLogged(_SFTPInterfaceTestCase):
    """
    SFTP v3 has four status codes and convert_errno folds nearly every errno
    into SFTP_FAILURE, so a client is told 'Failure' and nothing else. The errno
    exists only on the server -- three failures in a row were diagnosed by
    guesswork before it was written down.
    """

    def test_a_failing_operation_logs_its_errno(self):
        interface = self.interface_for(self.deleter)
        # A directory is not removable with os.remove: EISDIR.
        with self.assertLogs(level='WARNING') as logs:
            result = interface.remove(self.path('docs'))
        self.assertEqual(result, SFTP_FAILURE)
        self.assertIn('SFTP remove failed', logs.output[0])
        self.assertIn('directory', logs.output[0].lower())

    def test_a_missing_file_is_not_logged_as_a_warning(self):
        """
        Clients stat and remove paths that do not exist as a matter of course.
        Logging that at WARNING would bury the failures worth reading.
        """
        interface = self.interface_for(self.deleter)
        with self.assertLogs(level='WARNING') as logs:
            logging.getLogger().warning('sentinel')
            self.assertEqual(interface.remove(self.path('nope.txt')),
                             paramiko.SFTP_NO_SUCH_FILE)
        self.assertEqual(len(logs.output), 1, logs.output)

    def test_rmdir_reports_a_non_empty_directory(self):
        interface = self.interface_for(self.deleter)
        with self.assertLogs(level='WARNING') as logs:
            result = interface.rmdir(self.path('docs'))
        self.assertEqual(result, SFTP_FAILURE)
        self.assertIn('SFTP rmdir failed', logs.output[0])
        self.assertTrue(os.path.isdir(os.path.join(self.share.get_path(), 'docs')))


class TestPathHandling(_SFTPInterfaceTestCase):
    """
    A client path is /<share>/<subpath>, and paramiko hands it over as the
    client sent it. SFTPInterface._split_path normalises it lexically -- empty
    and '.' components dropped, '..' resolved -- so the subpath is always
    relative to the share named.

    These tests check that for every operation: whatever the spelling, a path
    resolves inside the share it names, and files and directories elsewhere on
    the filesystem are left alone.

    The session is the share's owner, who holds every permission on it.
    """

    def setUp(self):
        super().setUp()
        # A directory outside every share that shares may link to, as
        # LINK_TO_DIRECTORIES is used in production. The filesystem directory
        # stays in the list too, as the base class has it.
        self.link_dir = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.link_dir, ignore_errors=True)
        settings.LINK_TO_DIRECTORIES = [self.fs_dir, self.link_dir]  # tearDown restores it
        self.linked_file = os.path.join(self.link_dir, 'reference.txt')
        with open(self.linked_file, 'wb') as f:
            f.write(b'reference data\n')
        os.mkdir(os.path.join(self.link_dir, 'empty'))

        # A share this session has no access to.
        self.elsewhere = self.make_share(self.other, name='Someone elses share')
        self.private = self.write_share_file('private.txt', b'private data\n',
                                             share=self.elsewhere)

    # -- helpers -------------------------------------------------------------

    def real(self, subpath):
        return os.path.join(self.share.get_path(), subpath)

    def repeated_separator(self, target):
        """/<share>/ followed by a path that itself begins with a slash."""
        self.assertTrue(os.path.isabs(target))
        return '/%s/%s' % (self.share.slug_or_id, target)

    def assertStaysInShare(self, result):
        """
        The path names something inside the share that does not exist, so the
        operation reports that -- or a denial -- and does not succeed.
        """
        if isinstance(result, paramiko.SFTPHandle):
            result.close()
            self.fail('the operation opened a file outside the share')
        self.assertIn(result, (SFTP_PERMISSION_DENIED, paramiko.SFTP_NO_SUCH_FILE))

    def read_all(self, interface, path):
        handle = interface.open(path, os.O_RDONLY, None)
        self.assertIsInstance(handle, paramiko.SFTPHandle, handle)
        try:
            return handle.read(0, 1024)
        finally:
            handle.close()

    # -- repeated separators ----------------------------------------------------

    def test_repeated_separators_stay_in_the_share_on_read(self):
        interface = self.interface_for(self.owner)
        self.assertStaysInShare(
            interface.open(self.repeated_separator(self.linked_file), os.O_RDONLY, None))

    def test_repeated_separators_stay_in_the_share_on_list_and_stat(self):
        interface = self.interface_for(self.owner)
        self.assertStaysInShare(interface.list_folder(self.repeated_separator(self.link_dir)))
        self.assertStaysInShare(interface.stat(self.repeated_separator(self.linked_file)))
        self.assertStaysInShare(interface.lstat(self.repeated_separator(self.linked_file)))

    def test_repeated_separators_stay_in_the_share_on_create(self):
        interface = self.interface_for(self.owner)
        target = os.path.join(self.link_dir, 'new.txt')
        self.assertStaysInShare(interface.open(
            self.repeated_separator(target), os.O_WRONLY | os.O_CREAT, None))
        self.assertFalse(os.path.exists(target))

    def test_repeated_separators_stay_in_the_share_on_overwrite(self):
        interface = self.interface_for(self.owner)
        self.assertStaysInShare(interface.open(
            self.repeated_separator(self.linked_file), os.O_WRONLY | os.O_TRUNC, None))
        with open(self.linked_file, 'rb') as f:
            self.assertEqual(f.read(), b'reference data\n')

    def test_repeated_separators_stay_in_the_share_on_remove(self):
        interface = self.interface_for(self.owner)
        self.assertStaysInShare(interface.remove(self.repeated_separator(self.linked_file)))
        self.assertTrue(os.path.exists(self.linked_file))

    def test_repeated_separators_stay_in_the_share_on_mkdir_and_rmdir(self):
        interface = self.interface_for(self.owner)
        made = os.path.join(self.link_dir, 'made')
        self.assertStaysInShare(interface.mkdir(self.repeated_separator(made), None))
        self.assertFalse(os.path.exists(made))

        empty = os.path.join(self.link_dir, 'empty')
        self.assertStaysInShare(interface.rmdir(self.repeated_separator(empty)))
        self.assertTrue(os.path.isdir(empty))

    def test_repeated_separators_stay_in_the_share_on_rename(self):
        interface = self.interface_for(self.owner)

        target = os.path.join(self.link_dir, 'moved.txt')
        self.assertStaysInShare(
            interface.rename(self.path('hello.txt'), self.repeated_separator(target)))
        self.assertTrue(os.path.exists(self.real('hello.txt')))
        self.assertFalse(os.path.exists(target))

        self.assertStaysInShare(
            interface.rename(self.repeated_separator(self.linked_file), self.path('mine.txt')))
        self.assertTrue(os.path.exists(self.linked_file))
        self.assertFalse(os.path.exists(self.real('mine.txt')))

    def test_repeated_separators_stay_in_the_share_on_setstat(self):
        interface = self.interface_for(self.owner)
        self.assertStaysInShare(interface.chattr(
            self.repeated_separator(self.linked_file), attrs(mtime=A_TIME)))
        self.assertNotEqual(int(os.stat(self.linked_file).st_mtime), A_TIME)

    def test_repeated_separators_do_not_name_another_share(self):
        interface = self.interface_for(self.owner)
        self.assertStaysInShare(
            interface.open(self.repeated_separator(self.private), os.O_RDONLY, None))
        self.assertStaysInShare(interface.open(
            self.repeated_separator(self.private), os.O_WRONLY | os.O_TRUNC, None))
        with open(self.private, 'rb') as f:
            self.assertEqual(f.read(), b'private data\n')

    def test_repeated_separators_do_not_name_a_symlink_beside_the_share(self):
        """A linked share's own directory is a symlink in the filesystem directory."""
        linked = os.path.join(self.fs_dir, 'a-linked-share')
        os.symlink(self.link_dir, linked)
        interface = self.interface_for(self.owner)
        self.assertStaysInShare(interface.open(
            self.repeated_separator(os.path.join(linked, 'reference.txt')),
            os.O_RDONLY, None))

    # -- `..` --------------------------------------------------------------------

    def test_dot_dot_into_a_share_without_access_is_denied(self):
        interface = self.interface_for(self.owner)
        path = '/%s/../%s/private.txt' % (self.share.slug_or_id, self.elsewhere.slug_or_id)
        self.assertEqual(interface.open(path, os.O_RDONLY, None), SFTP_PERMISSION_DENIED)
        self.assertEqual(interface.stat(path), SFTP_PERMISSION_DENIED)

    def test_dot_dot_to_the_root_names_no_share(self):
        interface = self.interface_for(self.owner)
        above = '/%s/..' % self.share.slug_or_id
        self.assertEqual(interface.stat(above), SFTP_PERMISSION_DENIED)
        self.assertEqual(interface.list_folder(above), SFTP_PERMISSION_DENIED)
        self.assertEqual(interface.stat('/..'), SFTP_PERMISSION_DENIED)

    def test_dot_dot_into_another_share_gets_that_shares_permissions(self):
        """
        /A/../B/x is /B/x, and is treated as exactly that: reachable when the
        session has B, with B's permissions rather than A's.
        """
        self.grant(self.owner, Share.PERMISSION_VIEW, Share.PERMISSION_DOWNLOAD,
                   share=self.elsewhere)
        interface = self.interface_for(self.owner)
        path = '/%s/../%s/private.txt' % (self.share.slug_or_id, self.elsewhere.slug_or_id)

        self.assertEqual(self.read_all(interface, path), b'private data\n')
        # Owning A grants nothing in B: view and download only.
        self.assertEqual(interface.open(path, os.O_WRONLY | os.O_TRUNC, None),
                         SFTP_PERMISSION_DENIED)
        self.assertEqual(interface.remove(path), SFTP_PERMISSION_DENIED)
        with open(self.private, 'rb') as f:
            self.assertEqual(f.read(), b'private data\n')

    # -- ordinary use -------------------------------------------------------------

    def test_untidy_paths_inside_the_share_resolve(self):
        interface = self.interface_for(self.owner)
        share = self.share.slug_or_id
        self.assertEqual(self.read_all(interface, '/%s/./docs//notes.txt' % share),
                         b'notes here\n')
        self.assertEqual(self.read_all(interface, '/%s/docs/../hello.txt' % share),
                         b'Hello bioshare!\n')
        self.assertEqual(self.read_all(interface, '//%s/hello.txt' % share),
                         b'Hello bioshare!\n')
        listing = interface.list_folder('/%s/docs/' % share)
        self.assertEqual([attr.filename for attr in listing], ['notes.txt'])

    def test_a_path_through_dot_dot_is_writable(self):
        """docs/../fresh.txt is the share's own root, with no symlink in it."""
        interface = self.interface_for(self.owner)
        handle = interface.open('/%s/docs/../fresh.txt' % self.share.slug_or_id,
                                os.O_WRONLY | os.O_CREAT, None)
        self.assertIsInstance(handle, paramiko.SFTPHandle, handle)
        handle.close()
        self.assertTrue(os.path.exists(self.real('fresh.txt')))

    def test_a_repeated_separator_is_a_single_separator(self):
        """And what it names is logged as a path within the share."""
        interface = self.interface_for(self.owner)
        result = interface.mkdir('/%s//fresh' % self.share.slug_or_id, None)

        self.assertEqual(result, SFTP_OK)
        self.assertTrue(os.path.isdir(self.real('fresh')))
        log = ShareLog.objects.get(share=self.share, action=ShareLog.ACTION_FOLDER_CREATED)
        self.assertEqual(log.paths, ['fresh'])

    def test_content_linked_from_inside_the_share_is_readable_not_writable(self):
        """
        A symlink that lives in the share and points into LINK_TO_DIRECTORIES
        can be read through, and cannot be written through.
        """
        os.symlink(self.link_dir, self.real('reference'))
        interface = self.interface_for(self.owner)

        self.assertEqual(self.read_all(interface, self.path('reference/reference.txt')),
                         b'reference data\n')
        self.assertEqual(
            interface.open(self.path('reference/new.txt'),
                           os.O_WRONLY | os.O_CREAT, None),
            SFTP_PERMISSION_DENIED)
        self.assertFalse(os.path.exists(os.path.join(self.link_dir, 'new.txt')))

    def test_a_missing_path_does_not_run_a_symlink_scan(self):
        """
        check_paths() -- a find over the whole share, and a save -- is for a
        symlink inside the share that leads somewhere it should not. A path
        that simply does not exist is answered without it.
        """
        interface = self.interface_for(self.owner)
        with mock.patch.object(Share, 'check_paths') as check_paths:
            self.assertStaysInShare(interface.stat(self.repeated_separator(self.outside_dir)))
        check_paths.assert_not_called()

    # -- the parser itself ---------------------------------------------------------

    def test_how_a_client_path_is_taken_apart(self):
        interface = self.interface_for(self.owner)
        for path, expected in (
            ('/share',                 ('share', '')),
            ('/share/',                ('share', '')),
            ('/share/a/b.txt',         ('share', 'a/b.txt')),
            ('/share/a/',              ('share', 'a')),
            ('/share//a',              ('share', 'a')),
            ('//share/a',              ('share', 'a')),
            ('/share//a/b',            ('share', 'a/b')),
            ('/share/./a/./b',         ('share', 'a/b')),
            ('/share/a/../b',          ('share', 'b')),
            ('/share/a/../../other/b', ('other', 'b')),
            ('/../share/a',            ('share', 'a')),
            ('share/a',                ('share', 'a')),
        ):
            with self.subTest(path=path):
                self.assertEqual(interface._split_path(path), expected)

    def test_a_path_that_names_no_share_is_refused(self):
        interface = self.interface_for(self.owner)
        for path in ('', '/', '//', '/.', '/..', '/share/..', '/share/a/../..',
                     '/share/\x00', '/sha\x00re/a'):
            with self.subTest(path=path):
                with self.assertRaises(PermissionDenied):
                    interface._split_path(path)


class _OpenTestCase(_SFTPInterfaceTestCase):
    """Helpers for the tests that open files."""

    CONTENT = b'Hello bioshare!\n'

    def real(self, subpath='hello.txt'):
        return os.path.join(self.share.get_path(), subpath)

    def open(self, interface, subpath='hello.txt', flags=os.O_RDONLY, attr=None):
        """interface.open(), closing whatever it returns when the test ends."""
        result = interface.open(self.path(subpath), flags, attr)
        if isinstance(result, paramiko.SFTPHandle):
            self.addCleanup(self.close_quietly, result)
        return result

    @staticmethod
    def close_quietly(handle):
        try:
            handle.close()
        except Exception:
            pass  # already closed by the test itself

    def assertOpened(self, result):
        self.assertIsInstance(result, paramiko.SFTPHandle, 'open() returned %r' % (result,))
        return result

    def content(self, subpath='hello.txt'):
        with open(self.real(subpath), 'rb') as f:
            return f.read()


class TestWhatAnOpenNeeds(_OpenTestCase):
    """
    A plain read needs view and download. An open whose flags can create,
    change or empty a file -- write, read-write, create, append or truncate,
    in any combination -- needs view and write, and counts as a modification
    of the share.
    """

    MODIFYING = (
        ('write', os.O_WRONLY),
        ('read-write', os.O_RDWR),
        ('create', os.O_RDONLY | os.O_CREAT),
        ('append', os.O_RDONLY | os.O_APPEND),
        ('truncate', os.O_RDONLY | os.O_TRUNC),
        ('write, create and truncate', os.O_WRONLY | os.O_CREAT | os.O_TRUNC),
    )

    def test_a_plain_read_needs_view_and_download(self):
        self.assertEqual(self.open(self.interface_for(self.viewer)), SFTP_PERMISSION_DENIED)
        self.assertEqual(self.open(self.interface_for(self.writer)), SFTP_PERMISSION_DENIED)
        handle = self.assertOpened(self.open(self.interface_for(self.downloader)))
        self.assertEqual(handle.read(0, 1024), self.CONTENT)

    def test_every_modifying_flag_needs_write(self):
        interface = self.interface_for(self.downloader)
        for name, flags in self.MODIFYING:
            with self.subTest(flags=name):
                self.assertEqual(self.open(interface, flags=flags), SFTP_PERMISSION_DENIED)
                self.assertEqual(self.content(), self.CONTENT)

    def test_every_modifying_flag_is_allowed_with_view_and_write(self):
        interface = self.interface_for(self.writer)
        for name, flags in self.MODIFYING:
            with self.subTest(flags=name):
                self.assertOpened(self.open(interface, flags=flags))

    def test_truncate_with_a_read_only_access_mode_needs_write(self):
        """The access mode says read; the flag still empties the file."""
        interface = self.interface_for(self.downloader)
        result = self.open(interface, flags=os.O_RDONLY | os.O_TRUNC)
        self.assertEqual(result, SFTP_PERMISSION_DENIED)
        self.assertEqual(self.content(), self.CONTENT)

    def test_an_open_that_truncates_counts_as_a_modification(self):
        was = timezone.now() - datetime.timedelta(days=1)
        Share.objects.filter(id=self.share.id).update(updated=was)

        self.assertOpened(self.open(self.interface_for(self.writer),
                                    flags=os.O_RDONLY | os.O_TRUNC))

        self.assertEqual(self.content(), b'')
        self.share.refresh_from_db()
        self.assertGreater(self.share.updated, was)

    def test_a_plain_read_does_not_count_as_a_modification(self):
        was = timezone.now() - datetime.timedelta(days=1)
        Share.objects.filter(id=self.share.id).update(updated=was)

        self.assertOpened(self.open(self.interface_for(self.downloader)))

        self.share.refresh_from_db()
        self.assertEqual(self.share.updated, was)


class TestReadingNeedsDownload(_OpenTestCase):
    """
    Reading through a handle needs view and download, whatever the handle was
    opened for. The base class's writer holds view and write only.
    """

    def test_a_read_write_handle_writes_but_does_not_read_without_download(self):
        handle = self.assertOpened(self.open(self.interface_for(self.writer), flags=os.O_RDWR))
        self.assertEqual(handle.read(0, 1024), SFTP_PERMISSION_DENIED)
        self.assertEqual(handle.write(0, b'J'), SFTP_OK)
        handle.close()
        self.assertEqual(self.content(), b'Jello bioshare!\n')

    def test_a_handle_opened_with_create_does_not_read_without_download(self):
        handle = self.assertOpened(self.open(self.interface_for(self.writer),
                                             flags=os.O_RDONLY | os.O_CREAT))
        self.assertEqual(handle.read(0, 1024), SFTP_PERMISSION_DENIED)

    def test_a_handle_opened_with_append_does_not_read_without_download(self):
        handle = self.assertOpened(self.open(self.interface_for(self.writer),
                                             flags=os.O_RDWR | os.O_APPEND))
        self.assertEqual(handle.read(0, 1024), SFTP_PERMISSION_DENIED)

    def test_a_read_write_handle_reads_with_download(self):
        self.grant(self.writer, Share.PERMISSION_DOWNLOAD)
        handle = self.assertOpened(self.open(self.interface_for(self.writer), flags=os.O_RDWR))
        self.assertEqual(handle.read(0, 1024), self.CONTENT)

    def test_a_read_only_handle_reads_with_download(self):
        handle = self.assertOpened(self.open(self.interface_for(self.downloader)))
        self.assertEqual(handle.read(0, 5), b'Hello')
        self.assertEqual(handle.read(6, 8), b'bioshare')


def open_descriptors():
    return len(os.listdir('/proc/self/fd'))


@unittest.skipUnless(os.path.isdir('/proc/self/fd'), 'counts descriptors through /proc')
class TestAnOpenGivesItsDescriptorBack(_OpenTestCase):
    """
    Every open() takes a file descriptor from the one pool the whole daemon
    shares. Whatever the outcome -- a handle that is later closed, or an
    error -- the process holds no more descriptors afterwards than before.
    """

    def assertNoDescriptorsKept(self, attempt, times=20):
        attempt()  # once first: anything opened lazily on a first call is not ours
        before = open_descriptors()
        for _ in range(times):
            attempt()
        self.assertEqual(open_descriptors(), before)

    def test_a_directory_cannot_be_opened_as_a_file(self):
        interface = self.interface_for(self.downloader)

        def attempt():
            self.assertEqual(interface.open(self.path('docs'), os.O_RDONLY, None), SFTP_FAILURE)

        self.assertNoDescriptorsKept(attempt)

    def test_the_share_itself_cannot_be_opened_as_a_file(self):
        interface = self.interface_for(self.downloader)
        root = '/%s' % self.share.slug_or_id

        def attempt():
            self.assertEqual(interface.open(root, os.O_RDONLY, None), SFTP_FAILURE)

        self.assertNoDescriptorsKept(attempt)

    def test_a_missing_file(self):
        interface = self.interface_for(self.downloader)

        def attempt():
            self.assertEqual(interface.open(self.path('nope.txt'), os.O_RDONLY, None),
                             paramiko.SFTP_NO_SUCH_FILE)

        self.assertNoDescriptorsKept(attempt)

    def test_a_file_opened_and_closed(self):
        interface = self.interface_for(self.downloader)

        def attempt():
            self.assertOpened(interface.open(self.path(), os.O_RDONLY, None)).close()

        self.assertNoDescriptorsKept(attempt)

    def test_attributes_that_cannot_be_applied_do_not_fail_the_open(self):
        """
        A client may send attributes with a create. If applying them fails the
        file is still open and usable, the failure is logged, and closing the
        handle releases it as usual.
        """
        interface = self.interface_for(self.writer)
        refused = OSError(errno.EPERM, 'Operation not permitted')

        def attempt():
            with mock.patch.object(sftp_server.os, 'utime', side_effect=refused):
                with self.assertLogs(level='ERROR') as logs:
                    handle = interface.open(self.path('created.bin'),
                                            os.O_WRONLY | os.O_CREAT, attrs(mtime=A_TIME))
            self.assertOpened(handle)
            self.assertIn('Error setting file flags', logs.output[0])
            self.assertEqual(handle.write(0, b'data'), SFTP_OK)
            handle.close()

        self.assertNoDescriptorsKept(attempt, times=5)
        self.assertEqual(self.content('created.bin'), b'data')


class TestOpenFileLimit(_OpenTestCase):
    """
    A connection may hold SFTP_MAX_OPEN_FILES_PER_SESSION files open at once,
    counted across all of its channels. An open beyond that is refused until
    one of the others is closed.
    """

    def limited_to(self, limit, user=None):
        with mock.patch.object(sftp_server, 'SFTP_MAX_OPEN_FILES_PER_SESSION', limit):
            return self.interface_for(user or self.downloader)

    def test_an_open_beyond_the_limit_is_refused(self):
        interface = self.limited_to(3)
        for _ in range(3):
            self.assertOpened(self.open(interface))
        with self.assertLogs(level='WARNING') as logs:
            self.assertEqual(self.open(interface), SFTP_FAILURE)
        self.assertIn('open files', logs.output[0])

    def test_the_refusal_is_logged_once_per_connection(self):
        interface = self.limited_to(1)
        self.assertOpened(self.open(interface))
        with self.assertLogs(level='WARNING'):
            self.assertEqual(self.open(interface), SFTP_FAILURE)
        with self.assertNoLogs(level='WARNING'):
            self.assertEqual(self.open(interface), SFTP_FAILURE)

    def test_closing_a_file_makes_room_for_another(self):
        interface = self.limited_to(2)
        first = self.assertOpened(self.open(interface))
        self.assertOpened(self.open(interface))
        with self.assertLogs(level='WARNING'):
            self.assertEqual(self.open(interface), SFTP_FAILURE)

        first.close()

        self.assertOpened(self.open(interface))

    def test_closing_a_file_twice_makes_room_only_once(self):
        interface = self.limited_to(2)
        first = self.assertOpened(self.open(interface))
        self.assertOpened(self.open(interface))
        first.close()
        self.close_quietly(first)

        self.assertOpened(self.open(interface))
        with self.assertLogs(level='WARNING'):
            self.assertEqual(self.open(interface), SFTP_FAILURE)

    def test_an_open_that_fails_does_not_count(self):
        interface = self.limited_to(2)
        for _ in range(5):
            self.assertEqual(self.open(interface, 'nope.txt'), paramiko.SFTP_NO_SUCH_FILE)
            self.assertEqual(self.open(interface, 'docs'), SFTP_FAILURE)
            self.assertEqual(self.open(interface, flags=os.O_WRONLY), SFTP_PERMISSION_DENIED)
        self.assertOpened(self.open(interface))
        self.assertOpened(self.open(interface))

    def test_the_count_is_shared_by_a_connections_channels(self):
        """Each channel has its own SFTPInterface; the connection is what is counted."""
        connection = _FakeSession(self.downloader)
        connection.open_files = sftp_server._OpenFileLimit(2)
        one = sftp_server.SFTPInterface(connection)
        another = sftp_server.SFTPInterface(connection)

        self.assertOpened(self.open(one))
        self.assertOpened(self.open(another))
        with self.assertLogs(level='WARNING'):
            self.assertEqual(self.open(one), SFTP_FAILURE)
        self.assertEqual(self.open(another), SFTP_FAILURE)

    def test_connections_are_counted_separately(self):
        one = SSHInterface(get_user=lambda username, password: None)
        another = SSHInterface(get_user=lambda username, password: None)
        self.assertIsInstance(one.open_files, sftp_server._OpenFileLimit)
        self.assertIsNot(one.open_files, another.open_files)

    def test_zero_means_no_limit(self):
        interface = self.limited_to(0)
        for _ in range(20):
            self.assertOpened(self.open(interface))


class TestSessionActsOnTheShareAsItIsNow(_OpenTestCase):
    """
    A session's Share objects are loaded when it connects, and a session can
    stay connected for days. The columns it acts on -- lock, read-only, secure,
    owner and filesystem -- are re-read at most once per
    SFTP_PERMISSION_CACHE_SECONDS, alongside the permissions that depend on
    them. See _refresh_share_state.

    Changes are made here with update(), which leaves the session's own
    in-memory Share untouched, as a change made through the web UI does.
    """

    def change(self, **columns):
        Share.objects.filter(id=self.share.id).update(**columns)

    def test_a_share_made_read_only_stops_taking_writes(self):
        interface = self.interface_for(self.writer)
        self.assertEqual(interface.mkdir(self.path('before'), None), SFTP_OK)

        self.change(read_only=True)

        with self.no_cache():
            self.assertEqual(interface.mkdir(self.path('after'), None), SFTP_PERMISSION_DENIED)
        self.assertFalse(os.path.exists(self.real('after')))

    def test_a_share_made_secure_stops_serving_its_public_access(self):
        # Not secure: anyone who can see the share may download from it.
        self.change(secure=False)
        interface = self.interface_for(self.viewer)
        self.assertOpened(self.open(interface))

        self.change(secure=True)

        with self.no_cache():
            self.assertEqual(self.open(interface), SFTP_PERMISSION_DENIED)

    def test_a_share_given_to_a_new_owner_stops_serving_the_old_one_as_owner(self):
        interface = self.interface_for(self.owner)
        self.assertEqual(interface.mkdir(self.path('before'), None), SFTP_OK)

        self.change(owner=self.other)

        with self.no_cache():
            self.assertEqual(interface.mkdir(self.path('after'), None), SFTP_PERMISSION_DENIED)
            self.assertEqual(self.open(interface), SFTP_PERMISSION_DENIED)

    def test_a_change_is_not_held_back_by_the_permission_memo(self):
        """
        Permissions are derived from these columns, so when one of them is
        found to have changed the memoised permissions go with it.
        """
        interface = self.interface_for(self.writer)
        self.assertIn(Share.PERMISSION_WRITE,
                      interface._get_bioshare_path_permissions(self.path()))
        self.change(read_only=True)

        interface._state_checked.clear()  # the state is due a re-read; the memo is not

        self.assertNotIn(Share.PERMISSION_WRITE,
                         interface._get_bioshare_path_permissions(self.path()))

    def test_within_the_window_the_state_is_not_re_read(self):
        interface = self.interface_for(self.writer)
        interface._get_bioshare_path_permissions(self.path())
        self.change(read_only=True)
        with self.assertNumQueries(0):
            self.assertIn(Share.PERMISSION_WRITE,
                          interface._get_bioshare_path_permissions(self.path()))

    def test_a_share_moved_to_another_filesystem_is_followed_there(self):
        elsewhere = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, elsewhere, ignore_errors=True)
        other_filesystem = Filesystem.objects.create(
            name='otherfs', description='another filesystem', path=elsewhere,
            type=Filesystem.TYPE_STANDARD)
        interface = self.interface_for(self.owner)
        self.assertEqual(interface.mkdir(self.path('before'), None), SFTP_OK)

        # Moved by an administrator: the data, then the row.
        shutil.move(self.share.get_path(), os.path.join(elsewhere, self.share.id))
        self.change(filesystem=other_filesystem)

        with self.no_cache():
            self.assertEqual(interface.mkdir(self.path('after'), None), SFTP_OK)
        self.assertTrue(os.path.isdir(os.path.join(elsewhere, self.share.id, 'after')))

    def test_a_share_that_gains_symlinks_starts_being_scanned(self):
        """
        Whether a share has symlinks decides whether a session re-scans it from
        time to time. A session that connected before the share had any finds
        out along with the rest of the share's state.
        """
        interface = self.interface_for(self.owner)
        interface.stat(self.path())
        os.symlink(self.real('docs'), self.real('docs-link'))
        Share.objects.get(id=self.share.id).check_paths()  # as the web application does

        with self.no_cache():
            interface.stat(self.path())
        interface._symlink_checked.clear()  # the next scan is due
        with mock.patch.object(Share, 'check_paths', autospec=True,
                               side_effect=Share.check_paths) as check_paths:
            interface.stat(self.path())

        check_paths.assert_called_once()

    def test_a_new_scan_date_does_not_drop_the_permission_memo(self):
        """
        The date symlinks were last found moves with every scan, and
        permissions do not depend on it.
        """
        interface = self.interface_for(self.writer)
        interface._get_bioshare_path_permissions(self.path())
        self.change(symlinks_found=timezone.now())

        interface._state_checked.clear()  # the state is due a re-read; the memo is not

        with self.assertNumQueries(1):
            interface._get_bioshare_path_permissions(self.path())


class TestSessionDoesNotWriteTheShareRowBack(_OpenTestCase):
    """
    Nothing a session does saves the Share row from its own copy of it. That
    copy dates from when the session connected, so saving it would put every
    column back as it was then -- and Share's pre-save hook acts on a change
    of filesystem or link target by moving the share.

    The operations that log (mkdir, rename, remove, rmdir) record a ShareLog
    and update the modified date on their own; the symlink scan runs on a copy
    of the row read at that moment.
    """

    def setUp(self):
        super().setUp()
        self.interface = self.interface_for(self.owner)
        # An administrator edits the share after the session has connected.
        Share.objects.filter(id=self.share.id).update(
            name='Renamed since', notes='edited since', read_only=False)

    def assertRowUntouched(self):
        row = Share.objects.get(id=self.share.id)
        self.assertEqual((row.name, row.notes), ('Renamed since', 'edited since'))

    def test_operations_that_log_leave_the_row_alone(self):
        steps = (
            ('mkdir', lambda: self.interface.mkdir(self.path('made'), None)),
            ('rename', lambda: self.interface.rename(self.path('hello.txt'),
                                                     self.path('renamed.txt'))),
            ('remove', lambda: self.interface.remove(self.path('renamed.txt'))),
            ('rmdir', lambda: self.interface.rmdir(self.path('made'))),
        )
        for name, step in steps:
            with self.subTest(operation=name):
                self.assertEqual(step(), SFTP_OK)
                self.assertRowUntouched()
        self.assertEqual(ShareLog.objects.filter(share=self.share).count(), len(steps))

    def test_operations_that_log_still_move_the_modified_date(self):
        was = timezone.now() - datetime.timedelta(days=1)
        Share.objects.filter(id=self.share.id).update(updated=was)

        self.assertEqual(self.interface.mkdir(self.path('made'), None), SFTP_OK)

        self.assertGreater(Share.objects.get(id=self.share.id).updated, was)

    def test_the_modified_date_moves_again_a_day_later(self):
        """
        A session moves the date at most once a minute. The time since it last
        did is measured whole: a day and ten seconds is not ten seconds.
        """
        was = timezone.now() - datetime.timedelta(days=2)
        Share.objects.filter(id=self.share.id).update(updated=was)
        self.interface.modified_date[self.share.id] = (
            timezone.now() - datetime.timedelta(days=1, seconds=10))

        self.assertEqual(self.interface.mkdir(self.path('made'), None), SFTP_OK)

        self.assertGreater(Share.objects.get(id=self.share.id).updated, was)

    def test_a_share_with_no_modified_date_is_given_one(self):
        Share.objects.filter(id=self.share.id).update(updated=None)

        self.assertEqual(self.interface.mkdir(self.path('made'), None), SFTP_OK)

        self.assertIsNotNone(Share.objects.get(id=self.share.id).updated)

    def test_an_upload_leaves_the_row_alone(self):
        handle = self.assertOpened(self.open(self.interface, 'upload.bin',
                                             os.O_WRONLY | os.O_CREAT))
        handle.write(0, b'data')
        handle.close()
        self.assertRowUntouched()

    def test_a_share_moved_since_is_not_moved_back(self):
        elsewhere = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, elsewhere, ignore_errors=True)
        other_filesystem = Filesystem.objects.create(
            name='otherfs', description='another filesystem', path=elsewhere,
            type=Filesystem.TYPE_STANDARD)
        os.makedirs(os.path.join(elsewhere, self.share.id))
        Share.objects.filter(id=self.share.id).update(filesystem=other_filesystem)

        with mock.patch.object(Share, 'move_share') as move_share:
            with self.no_cache():
                self.interface.mkdir(self.path('made'), None)

        move_share.assert_not_called()
        self.assertEqual(Share.objects.get(id=self.share.id).filesystem_id,
                         other_filesystem.id)


class TestSymlinkScanFromASession(_OpenTestCase):
    """
    A share that has symlinks is re-scanned from time to time while a session
    uses it, and again whenever a path resolves outside it. The scan runs on
    the row as it is at that moment and records only what it found, so the
    rest of the row stays as it is -- including anything changed while the
    scan was running. The session's copy picks up the result.

    A scan that cannot be completed is logged and changes nothing. The share
    goes on being served, each path still checked on its own, and the scan is
    tried again when the next one is due.
    """

    FIND_FAILED = subprocess.CalledProcessError(1, ['find'])

    def setUp(self):
        super().setUp()
        # A link that is allowed: it stays inside the share.
        os.symlink(self.real('docs'), self.real('docs-link'))
        self.share.check_paths()
        self.assertTrue(self.share.symlinks_found)
        self.interface = self.interface_for(self.owner)

    def test_the_scan_leaves_the_rest_of_the_row_alone(self):
        Share.objects.filter(id=self.share.id).update(name='Renamed since', notes='edited since')

        with mock.patch.object(Share, 'check_paths', autospec=True,
                               side_effect=Share.check_paths) as check_paths:
            self.interface.stat(self.path())

        check_paths.assert_called_once()
        row = Share.objects.get(id=self.share.id)
        self.assertEqual((row.name, row.notes), ('Renamed since', 'edited since'))
        self.assertTrue(row.symlinks_found)

    def test_a_share_edited_during_the_scan_keeps_those_edits(self):
        """
        The scan is a find over the whole share and can take a long time. What
        an administrator does to the share meanwhile -- locking it, above all
        -- is not undone when the scan records what it found.
        """
        scan = Share.check_paths

        def scan_while_an_administrator_edits(share, *args, **kwargs):
            Share.objects.filter(id=share.id).update(
                locked=True, read_only=True, name='Renamed during')
            return scan(share, *args, **kwargs)

        with mock.patch.object(Share, 'check_paths', autospec=True,
                               side_effect=scan_while_an_administrator_edits):
            self.interface.stat(self.path())

        row = Share.objects.get(id=self.share.id)
        self.assertTrue(row.locked)
        self.assertTrue(row.read_only)
        self.assertEqual(row.name, 'Renamed during')

    def test_the_scan_records_what_it_found(self):
        os.symlink(self.real('docs'), self.real('more-docs'))
        Share.objects.filter(id=self.share.id).update(last_checked=None)

        self.interface.stat(self.path())

        row = Share.objects.get(id=self.share.id)
        self.assertIsNotNone(row.last_checked)
        self.assertTrue(any(link['path'].endswith('/more-docs') for link in row.meta['symlinks']),
                        row.meta['symlinks'])

    def test_what_the_scan_finds_reaches_the_session(self):
        """A link that leaves the allowed directories locks the share."""
        os.symlink(self.outside_dir, self.real('elsewhere'))

        self.assertEqual(self.interface.stat(self.path()), SFTP_PERMISSION_DENIED)

        self.assertTrue(Share.objects.get(id=self.share.id).locked)
        self.assertTrue(self.interface.shares[self.share.slug_or_id].locked)

    def test_a_share_deleted_before_the_scan_is_denied(self):
        Share.objects.filter(id=self.share.id).delete()
        with self.assertLogs(level='WARNING') as logs:
            self.assertEqual(self.interface.stat(self.path()), SFTP_PERMISSION_DENIED)
        self.assertIn('Share disappeared', logs.output[0])

    def test_a_scan_that_cannot_be_completed_does_not_stop_the_share_being_served(self):
        ways_to_fail = (
            ('find exits non-zero', dict(side_effect=self.FIND_FAILED)),
            ('find times out', dict(side_effect=subprocess.TimeoutExpired(['find'], 30))),
            ('find cannot be run', dict(side_effect=OSError(errno.ENOMEM, 'Cannot allocate memory'))),
            ('a name that is not UTF-8', dict(return_value=b'/somewhere/\xff\n')),
        )
        for name, behaviour in ways_to_fail:
            with self.subTest(name):
                interface = self.interface_for(self.owner)
                with mock.patch.object(subprocess, 'check_output', **behaviour):
                    with self.assertLogs(level='WARNING') as logs:
                        result = interface.stat(self.path())
                self.assertIsInstance(result, paramiko.SFTPAttributes)
                self.assertIn('could not be completed', logs.output[0])

    def test_a_scan_that_cannot_be_completed_is_not_tried_again_until_one_is_due(self):
        with mock.patch.object(subprocess, 'check_output', side_effect=self.FIND_FAILED) as find:
            with self.assertLogs(level='WARNING'):
                self.interface.stat(self.path())
            self.interface.stat(self.path())
            self.interface.stat(self.path('docs'))

        find.assert_called_once()

    def test_a_scan_that_cannot_be_completed_records_nothing(self):
        columns = sftp_server.SFTPInterface._SCAN_FIELDS + ('locked',)
        before = Share.objects.filter(id=self.share.id).values(*columns).get()

        with mock.patch.object(subprocess, 'check_output', side_effect=self.FIND_FAILED):
            with self.assertLogs(level='WARNING'):
                self.interface.stat(self.path())

        self.assertEqual(Share.objects.filter(id=self.share.id).values(*columns).get(), before)
        self.assertFalse(self.interface.shares[self.share.slug_or_id].locked)

    def test_a_path_that_leaves_the_share_is_denied_without_a_completed_scan(self):
        """Each path is checked on its own, whatever became of the scan."""
        os.symlink(self.outside_dir, self.real('elsewhere'))

        with mock.patch.object(subprocess, 'check_output', side_effect=self.FIND_FAILED):
            with self.assertLogs(level='WARNING'):
                self.assertEqual(self.interface.stat(self.path('elsewhere')),
                                 SFTP_PERMISSION_DENIED)


class TestAShareItselfIsNotAClientsToChange(_OpenTestCase):
    """
    A client path names a share, or something inside one. Removing, renaming
    and creating are for what is inside: a share's own directory is created,
    moved and removed by the application, along with the share's row. See
    _refuse_share_itself.
    """

    def setUp(self):
        super().setUp()
        # Before the session connects, so that it is one of the session's shares.
        self.empty = self.make_share(self.owner, name='Empty')
        self.interface = self.interface_for(self.owner)

    def share_path(self, share=None):
        return '/%s' % (share or self.share).slug_or_id

    def test_rmdir_does_not_remove_a_shares_directory(self):
        self.assertEqual(self.interface.rmdir(self.share_path(self.empty)),
                         SFTP_PERMISSION_DENIED)
        self.assertTrue(os.path.isdir(self.empty.get_path()))

    def test_a_share_is_recognised_however_its_path_is_written(self):
        share = self.share_path(self.empty)
        for path in (share + '/', share + '/.', share + '//', share + '/docs/..'):
            with self.subTest(path=path):
                self.assertEqual(self.interface.rmdir(path), SFTP_PERMISSION_DENIED)
        self.assertTrue(os.path.isdir(self.empty.get_path()))

    def test_remove_does_not_apply_to_a_share(self):
        self.assertEqual(self.interface.remove(self.share_path(self.empty)),
                         SFTP_PERMISSION_DENIED)
        self.assertTrue(os.path.isdir(self.empty.get_path()))

    def test_a_share_is_not_renamed_into_another(self):
        self.assertEqual(
            self.interface.rename(self.share_path(), self.path('moved', share=self.empty)),
            SFTP_PERMISSION_DENIED)
        self.assertEqual(self.content(), self.CONTENT)
        self.assertEqual(os.listdir(self.empty.get_path()), [])

    def test_a_rename_does_not_put_something_in_a_shares_place(self):
        self.assertEqual(
            self.interface.rename(self.path('docs'), self.share_path(self.empty)),
            SFTP_PERMISSION_DENIED)
        self.assertTrue(os.path.isdir(self.real('docs')))
        self.assertEqual(os.listdir(self.empty.get_path()), [])

    def test_mkdir_of_a_share_that_is_there_is_answered_like_any_directory(self):
        self.assertEqual(self.interface.mkdir(self.share_path(), None), SFTP_OK)
        self.assertEqual(ShareLog.objects.filter(share=self.share).count(), 0)

    def test_mkdir_does_not_create_a_shares_directory(self):
        os.rmdir(self.empty.get_path())
        self.assertEqual(self.interface.mkdir(self.share_path(self.empty), None),
                         SFTP_PERMISSION_DENIED)
        self.assertFalse(os.path.exists(self.empty.get_path()))


class TestWhatACreateTakesFromTheClient(_OpenTestCase):
    """
    A client can send attributes with an open that creates a file, and with a
    mkdir. Only the modification time is taken from them: what is created gets
    the mode and owner the daemon gives anything it creates. See
    _set_mtime_on_create.

    Modes are compared with those of a file and a directory made with no
    attributes at all, so the tests do not depend on the umask they run under.
    """

    def setUp(self):
        super().setUp()
        self.interface = self.interface_for(self.writer)

    def create(self, subpath, attr):
        """Open with O_CREAT, as an upload does, and close again."""
        handle = self.assertOpened(
            self.open(self.interface, subpath, os.O_WRONLY | os.O_CREAT, attr))
        handle.close()

    def mode(self, subpath):
        return stdlib_stat.S_IMODE(os.stat(self.real(subpath)).st_mode)

    def test_a_new_file_gets_the_same_mode_whatever_mode_is_asked_for(self):
        self.create('plain.bin', None)
        for asked in (0o600, 0o777, 0o4755):
            with self.subTest(asked=oct(asked)):
                name = 'asked-%o.bin' % asked
                self.create(name, attrs(mode=asked))
                self.assertEqual(oct(self.mode(name)), oct(self.mode('plain.bin')))

    def test_a_new_directory_gets_the_same_mode_whatever_mode_is_asked_for(self):
        self.assertEqual(self.interface.mkdir(self.path('plain'), None), SFTP_OK)
        for asked in (0o700, 0o777, 0o1777):
            with self.subTest(asked=oct(asked)):
                name = 'asked-%o' % asked
                self.assertEqual(self.interface.mkdir(self.path(name), attrs(mode=asked)),
                                 SFTP_OK)
                self.assertEqual(oct(self.mode(name)), oct(self.mode('plain')))

    def test_an_owner_asked_for_is_not_applied(self):
        attr = attrs()
        attr.st_uid, attr.st_gid = os.getuid(), os.getgid()
        attr._flags |= attr.FLAG_UIDGID

        with mock.patch.object(sftp_server.os, 'chown') as chown:
            self.create('owned.bin', attr)
            self.assertEqual(self.interface.mkdir(self.path('owned'), attr), SFTP_OK)

        chown.assert_not_called()

    def test_a_size_sent_with_a_create_leaves_a_file_that_exists_as_it_is(self):
        self.create('hello.txt', attrs(size=0))
        self.assertEqual(self.content(), self.CONTENT)

    def test_the_modification_time_asked_for_is_applied(self):
        self.create('dated.bin', attrs(mtime=A_TIME))
        self.assertEqual(self.interface.mkdir(self.path('dated'), attrs(mtime=A_TIME)),
                         SFTP_OK)
        self.assertEqual(int(os.stat(self.real('dated.bin')).st_mtime), A_TIME)
        self.assertEqual(int(os.stat(self.real('dated')).st_mtime), A_TIME)

    def test_a_time_that_cannot_be_applied_does_not_fail_the_mkdir(self):
        refused = OSError(errno.EPERM, 'Operation not permitted')
        with mock.patch.object(sftp_server.os, 'utime', side_effect=refused):
            with self.assertLogs(level='ERROR') as logs:
                self.assertEqual(
                    self.interface.mkdir(self.path('dated'), attrs(mtime=A_TIME)), SFTP_OK)
        self.assertIn('Error setting directory time', logs.output[0])
        self.assertTrue(os.path.isdir(self.real('dated')))
