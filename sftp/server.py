import errno
import functools
import logging
import os
import socket
import stat as stdlib_stat
import threading
import time
from django.utils import timezone
from django.contrib.auth import authenticate
import paramiko
from paramiko import SFTPServer, SFTPServerInterface
from paramiko.sftp import CMD_CLOSE, SFTP_BAD_MESSAGE, SFTP_OK, SFTP_OP_UNSUPPORTED
from paramiko.common import o666
from bioshareX.models import Share, ShareLog, SSHKey
from paramiko.sftp_handle import SFTPHandle
from bioshareX.utils import paths_contain
from django.conf import settings
from django.contrib.auth.models import User
from django.db import connections

SFTP_UPDATE_SHARE_MODIFIED_DATE_FREQUENCY_SECONDS = getattr(settings, 'SFTP_UPDATE_SHARE_MODIFIED_DATE_FREQUENCY_SECONDS',60)

# Database connections
#
# Django opens a database connection per thread, the first time that thread
# runs a query, and only ever closes one by itself around a web request.  This
# daemon has no web requests: every SFTP connection is a pair of threads that
# live for as long as the client stays connected -- paramiko's transport
# thread, which runs the login, and the SFTP session's own thread, which runs
# the requests.  Left alone, each holds its database connection for the life
# of the session, and that goes wrong twice over:
#
#   * The connections sit idle.  Reading and writing file data never touches
#     the database, so a session's connection is idle for as long as one large
#     file takes to transfer, and the login thread's is never used again at
#     all.  That is two idle connections per SFTP connection, counted
#     against the limits scripts/check_idle_postgres.sh enforces.
#
#   * A connection that dies is never replaced.  Once the database side has
#     closed it -- that script terminating connections idle for over an hour,
#     or PostgreSQL restarting -- every permission check on that session fails
#     with "connection already closed" until the client reconnects.  The file
#     in flight completes, and every file after it is refused with nothing but
#     "Failure".
#
# The two functions below are the daemon's stand-in for what Django does at
# the edges of a web request.  Both leave a connection that is inside a
# transaction alone: closing it would abandon the transaction, and Django
# will not reconnect until the atomic block is left.  Nothing here holds a
# transaction open across requests, so in practice that is what keeps the
# test suite's per-test transaction intact.

def _refresh_db_connections():
    """
    Close this thread's database connection if it is older than CONN_MAX_AGE,
    or if it has hit an error and no longer answers, so that the next query
    opens a new one -- the housekeeping django.db.close_old_connections()
    does around a web request.

    Run before and after every SFTP request (_SFTPServer_process_with_db_refresh).
    Before, so that a request never starts on a connection older than
    CONN_MAX_AGE -- which, with that set below the idle script's hour, every
    connection the script has terminated is.  After, so that a connection is
    not kept past that age while a transfer runs.  With CONN_MAX_AGE = 0 the
    connection is closed after every request that used it; with None nothing
    ages out, and a dead connection costs one failed request before it is
    replaced.
    """
    for connection in connections.all(initialized_only=True):
        if not connection.in_atomic_block:
            connection.close_if_unusable_or_obsolete()

def _close_db_connections():
    """
    Close this thread's database connections outright, whatever their age.

    For a thread that is finished with the database: the transport thread
    after each step of the login, and a session's thread as it ends.  Neither
    has a later request coming whose refresh would close the connection, and a
    thread that exits with one open does not release it then either -- it
    stays open, idle, until the garbage collector gets to it.
    """
    for connection in connections.all(initialized_only=True):
        if not connection.in_atomic_block:
            connection.close()

def _closes_db_connections(fn):
    """Run `fn`, then _close_db_connections(), whether or not it raised."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        finally:
            _close_db_connections()
    return wrapper

# Ceiling on live SSH transports. Every connection costs a file descriptor and
# at least one thread, and neither is reclaimed until the client goes away, so
# without a bound a connection flood exhausts the process fd limit -- at which
# point accept() starts failing for everyone. SOCKET_BACKLOG bounds only the
# pending-accept queue, not live sessions.
SFTP_MAX_SESSIONS = getattr(settings, 'SFTP_MAX_SESSIONS', 100)
# Seconds a connection may stay open without completing authentication.
SFTP_AUTH_TIMEOUT_SECONDS = getattr(settings, 'SFTP_AUTH_TIMEOUT_SECONDS', 30)
# How often the reaper sweeps for stalled and finished sessions.
SFTP_SESSION_SWEEP_INTERVAL_SECONDS = getattr(settings, 'SFTP_SESSION_SWEEP_INTERVAL_SECONDS', 5)
# Keepalive interval for established transports; detects clients that vanished
# without closing (NAT timeouts, killed laptops) so their slot is released.
SFTP_KEEPALIVE_SECONDS = getattr(settings, 'SFTP_KEEPALIVE_SECONDS', 60)

# Buffer size for handles opened write-only, i.e. uploads.
#
# This only pays off above the client's block size.  Python's BufferedWriter
# passes any write larger than its buffer straight through to the fd, so with
# the 8KB default and rclone's ~32KB blocks every block was a syscall no matter
# what -- which is why dropping the per-block flush() alone changed nothing.
# At 256KB those 32KB blocks coalesce roughly 8:1.
#
# Costs one buffer per open upload handle, so the worst case is roughly
# SFTP_MAX_SESSIONS * concurrent uploads per session * this.  Read handles keep
# the default: a big read buffer means readahead, which would help sequential
# downloads but multiply the cost of the scattered small reads sshfs and
# rclone's VFS layer make.
SFTP_WRITE_BUFFER_SIZE = getattr(settings, 'SFTP_WRITE_BUFFER_SIZE', 256 * 1024)

class BioshareSFTPServer(object):
    """
    Create an SFTP server which serves the files in `root` and authenticates
    itself with the supplied `host key` file.

    `serve_forver` starts the server listening on the supplied host and port
    and handles each connection in a new thread.

    A `get_user` method must be supplied. This should accept a username and
    password and return either a User object or None if the credentials are
    invalid.

    A User object should implement two methods: `has_read_access` and
    `has_write_access`.  Each method should accept a path (relative to `root`)
    and return True or False appropriately. Users should also have a sensible
    `__str__` representation for use in logging.
    """

    SOCKET_BACKLOG = 50

    # Seconds to pause after an accept() failure caused by resource exhaustion.
    # Those errors recur instantly, so continuing without a pause would spin the
    # accept loop at full speed and log-flood the disk.
    ACCEPT_ERROR_BACKOFF_SECONDS = 1

    # accept() errors that mean "out of a resource" rather than "that one client
    # went away", and so warrant backing off before trying again.
    _EXHAUSTION_ERRNOS = frozenset(
        e for e in (getattr(errno, name, None)
                    for name in ('EMFILE', 'ENFILE', 'ENOBUFS', 'ENOMEM'))
        if e is not None)

    def __init__(self, host_key_path, get_user=None, get_user_by_key=None):
        self.host_key = paramiko.PKey.from_path(host_key_path)
        if get_user is not None:
            self.get_user = get_user
        if get_user_by_key is not None:
            self.get_user_by_key = get_user_by_key
        # Transport -> monotonic timestamp of the accept() that produced it.
        # Read and written by both the accept loop and the reaper thread.
        self._sessions = {}
        self._sessions_lock = threading.Lock()

    def serve_forever(self, host, port):
        server_socket = socket.socket()
        server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, True)
        server_socket.bind((host, port))
        server_socket.listen(self.SOCKET_BACKLOG)
        threading.Thread(target=self._reap_sessions_forever, name='sftp-session-reaper',
                         daemon=True).start()
        logging.info('SFTP server listening on %s:%s (max %s sessions)', host, port, SFTP_MAX_SESSIONS)
        while True:
            # Nothing in this loop may be allowed to escape: this thread is the
            # only acceptor, and startup.sh backgrounds `manage.py start_sftp`
            # with no supervisor, so an exception here takes SFTP down for every
            # user until the container is restarted.
            try:
                conn, address = server_socket.accept()
            except Exception as e:
                # accept() itself fails on ECONNABORTED (peer reset between SYN
                # and accept) and on fd exhaustion. The former is routine; the
                # latter repeats until something frees a descriptor.
                logging.exception('SFTP accept() failed')
                if getattr(e, 'errno', None) in self._EXHAUSTION_ERRNOS:
                    time.sleep(self.ACCEPT_ERROR_BACKOFF_SECONDS)
                continue
            try:
                if not self._has_session_capacity():
                    logging.warning('Refusing SFTP connection from %s: %s live sessions',
                                    address, SFTP_MAX_SESSIONS)
                    conn.close()
                    continue
                self.start_sftp_session(conn)
            except Exception:
                # Only reachable if setup failed, in which case paramiko never
                # took ownership of the socket and we still have to close it.
                # (Handshake and auth failures are *not* seen here: start_server
                # returns as soon as the negotiation thread is running, so those
                # surface as paramiko.transport log records instead.)
                logging.exception('SFTP session setup failed for %s', address)
                conn.close()

    # Algorithms considered weak/legacy that should not be negotiated.
    # `keys` covers the host key we present; `pubkeys` covers client keys offered
    # for publickey auth. SSHKey.KEY_TYPES already refuses to store an ssh-dss
    # key, so this is belt-and-braces -- but it rejects one at negotiation rather
    # than after a pointless database lookup.
    DISABLED_ALGORITHMS = {
        'ciphers': ['blowfish-cbc', '3des-cbc', 'aes128-cbc', 'aes192-cbc', 'aes256-cbc'],
        'macs': ['hmac-md5', 'hmac-md5-96', 'hmac-sha1-96'],
        'kex': ['diffie-hellman-group1-sha1', 'diffie-hellman-group-exchange-sha1'],
        'keys': ['ssh-dss'],
        'pubkeys': ['ssh-dss'],
    }

    def start_sftp_session(self, conn):
        # Note: no conn.settimeout() here. Transport.__init__ immediately
        # replaces any socket timeout with its own 0.1s active-check interval,
        # so setting one has no effect. Liveness is handled by set_keepalive()
        # below and by _reap_sessions_forever().
        transport = paramiko.Transport(conn, disabled_algorithms=self.DISABLED_ALGORITHMS)
        transport.add_server_key(self.host_key)
        transport.set_subsystem_handler(
            'sftp', SFTPServer, SFTPInterface)
        if SFTP_KEEPALIVE_SECONDS:
            transport.set_keepalive(SFTP_KEEPALIVE_SECONDS)
        # The SFTP session runs in a separate thread. We pass in `event`
        # so `start_server` doesn't block; we're not actually interested
        # in waiting for the event though.
        transport.start_server(
                server=SSHInterface(self.get_user, self.get_user_by_key),
                event=threading.Event())
        self._register_session(transport)
        return transport

    def _has_session_capacity(self):
        """Drop finished sessions and report whether there is room for one more."""
        with self._sessions_lock:
            for transport in [t for t in self._sessions if not t.is_active()]:
                del self._sessions[transport]
            return len(self._sessions) < SFTP_MAX_SESSIONS

    def _register_session(self, transport):
        with self._sessions_lock:
            self._sessions[transport] = time.monotonic()

    def _sweep_sessions(self):
        """Forget finished sessions and close ones stuck before authentication.

        paramiko has no server-side auth timeout -- Transport.auth_timeout is
        only consulted by the *client* -- so a peer that completes the handshake
        and then simply stops holds a thread and a file descriptor forever. That
        is what lets an idle attacker fill SFTP_MAX_SESSIONS, and past the
        process fd limit it is what makes accept() start failing.

        Returns the transports it closed, for logging and tests.
        """
        now = time.monotonic()
        stalled = []
        with self._sessions_lock:
            for transport, started in list(self._sessions.items()):
                if not transport.is_active():
                    del self._sessions[transport]
                elif (not transport.is_authenticated()
                        and now - started > SFTP_AUTH_TIMEOUT_SECONDS):
                    del self._sessions[transport]
                    stalled.append(transport)
        for transport in stalled:
            logging.warning('Closing SFTP connection that did not authenticate within %ss',
                            SFTP_AUTH_TIMEOUT_SECONDS)
            try:
                transport.close()
            except Exception:
                logging.exception('Error closing stalled SFTP transport')
        return stalled

    def _reap_sessions_forever(self):
        while True:
            time.sleep(SFTP_SESSION_SWEEP_INTERVAL_SECONDS)
            try:
                self._sweep_sessions()
            except Exception:
                # The reaper is the only thing reclaiming slots; letting it die
                # would silently reintroduce the exhaustion it exists to prevent.
                logging.exception('SFTP session reaper error')

    ALLOW_ANONYMOUS = getattr(settings, 'SFTP_ALLOW_ANONYMOUS', False)

    def get_user(self, username, password):
        if username == 'anonymous':
            if not self.ALLOW_ANONYMOUS:
                return None
            return User.objects.filter(id=-1).first()
        return authenticate(username=username, password=password)

    def get_user_by_key(self, username, key):
        """Resolve a User from a public key paramiko received from the client.

        `authenticate()` is unusable here because there is no password, which
        means the is_active check ModelBackend.user_can_authenticate() normally
        applies has to be made explicitly -- otherwise a deactivated account
        would keep SFTP access for as long as one of its keys was on file.

        Anonymous access is not reachable this way: it is a password-path
        concept and has no key to present.
        """
        if username == 'anonymous':
            return None
        user = User.objects.filter(username=username, is_active=True).first()
        if user is None:
            return None
        # Public keys are not secrets, so a plain comparison is fine. Comparing
        # the parsed wire-format blob rather than the stored text sidesteps
        # comments and whitespace, and means the algorithm name the client chose
        # (rsa-sha2-512 vs ssh-rsa) doesn't affect the match.
        presented = key.asbytes()
        for ssh_key in SSHKey.objects.filter(user=user):
            try:
                stored = ssh_key.blob
            except ValueError:
                logging.warning('Ignoring unparseable stored SSH key id=%s for %s',
                                ssh_key.id, username)
                continue
            if stored == presented:
                return user
        return None


class SSHInterface(paramiko.ServerInterface):

    # Password auth runs Django's password hasher (PBKDF2, ~100ms of CPU per
    # call), so its budget is deliberately tight.
    MAX_AUTH_ATTEMPTS = 5
    # Public key auth gets its own, larger budget rather than sharing the above.
    # A stock OpenSSH client offers every key in ~/.ssh before falling back to a
    # password, and paramiko calls check_auth_publickey *twice* per key -- once
    # for the client's unsigned "would you accept this?" probe, once with the
    # signature. Sharing one counter would therefore lock a legitimate user with
    # three keys out of the password fallback they were heading for anyway. A
    # key comparison is a single indexed query, so a looser bound costs little.
    MAX_PUBLICKEY_ATTEMPTS = 20

    def __init__(self, get_user, get_user_by_key=None):
        self.get_user = get_user
        self.get_user_by_key = get_user_by_key
        self._auth_attempts = 0
        self._publickey_attempts = 0

    def get_allowed_auths(self, username):
        # paramiko's default advertises password only, so clients never try a
        # key. Listing publickey first is what makes them offer one before
        # prompting.
        if self.get_user_by_key is None:
            return 'password'
        return 'publickey,password'

    # Both auth callbacks run on paramiko's transport thread, which has no
    # further use for the database once the client is logged in.
    @_closes_db_connections
    def check_auth_password(self, username, password):
        self._auth_attempts += 1
        if self._auth_attempts > self.MAX_AUTH_ATTEMPTS:
            logging.warning(u'Auth attempt limit exceeded for %s' % username)
            return paramiko.AUTH_FAILED
        user = self.get_user(username, password)
        if user:
            logging.info(u'Auth successful for %s' % username)
            self.user = user
            return paramiko.AUTH_SUCCESSFUL
        else:
            logging.info(u'Auth failed for %s' % username)
            return paramiko.AUTH_FAILED

    @_closes_db_connections
    def check_auth_publickey(self, username, key):
        if self.get_user_by_key is None:
            return paramiko.AUTH_FAILED
        self._publickey_attempts += 1
        if self._publickey_attempts > self.MAX_PUBLICKEY_ATTEMPTS:
            logging.warning(u'Public key attempt limit exceeded for %s' % username)
            return paramiko.AUTH_FAILED
        try:
            user = self.get_user_by_key(username, key)
        except Exception:
            # A database error here must not be reported as a successful auth,
            # and must not escape into paramiko's auth handler either.
            logging.exception(u'Error resolving public key for %s' % username)
            return paramiko.AUTH_FAILED
        if user:
            # Returning AUTH_SUCCESSFUL only tells paramiko the key is
            # acceptable; it then verifies the client's signature over the
            # session blob and fails the auth itself if that doesn't check out.
            # No channel can be opened unless that verification passes, so
            # setting self.user on the unsigned probe is safe.
            logging.info(u'Public key auth successful for %s' % username)
            self.user = user
            return paramiko.AUTH_SUCCESSFUL
        logging.info(u'Public key auth failed for %s' % username)
        return paramiko.AUTH_FAILED

    def check_channel_request(self, kind, chanid):
        if kind == 'session':
            return paramiko.OPEN_SUCCEEDED
        else:
            return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

class PermissionDenied(Exception):
    pass

def sftp_response(fn):
    """
    Decorator which converts exceptions into appropriate SFTP error codes,
    returns OK for functions which don't have a return value
    """
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            value = fn(*args, **kwargs)
        except (OSError, IOError) as e:
            # SFTP v3 has four status codes and convert_errno folds almost every
            # errno into SFTP_FAILURE, so the client is told "Failure" and
            # nothing else -- paramiko sends the status code alone, with no
            # description, for every operation but close. The errno exists only
            # here. Log it, or diagnosing a failed transfer means guessing.
            #
            # ENOENT is routine: clients stat paths that do not exist as a
            # matter of course, and logging that at WARNING would bury the
            # interesting failures under it.
            if e.errno in (errno.ENOENT, errno.ENOTDIR):
                logging.debug('SFTP %s: %s', fn.__name__, e)
            else:
                logging.warning('SFTP %s failed: %s', fn.__name__, e)
            return SFTPServer.convert_errno(e.errno)
        except PermissionDenied:
            return paramiko.SFTP_PERMISSION_DENIED
        except Exception:
            # A bug in the operation, not a client error. paramiko's request
            # loop already answers SFTP_FAILURE for anything that escapes, but
            # it logs the traceback at DEBUG (sftp_server.py:158-160) while
            # start_sftp runs the root logger at INFO -- so the client saw a
            # failure and the server recorded nothing at all. That is how
            # thousands of failed renames left no trace to diagnose them by.
            logging.exception('Unhandled error in SFTP %s', fn.__name__)
            return paramiko.SFTP_FAILURE
        if value is None:
            return paramiko.SFTP_OK
        else:
            return value
    return wrapper


class permissions_required(object):

    def __init__(self, permissions=[],path_arg_ind=1,operator='AND'):
        self.permissions = permissions
        self.path_arg_index = path_arg_ind
        self.operator = operator
    def __call__(self, f):
        # functools.wraps, as sftp_response and log_event already do: without it
        # every decorated operation is named 'wrapped_f' in tracebacks, and in
        # sftp_response's unhandled-error log line.
        @functools.wraps(f)
        def wrapped_f(*args,**kwargs):
            interface = args[0]
            path = args[self.path_arg_index]
            if path == '/':
                return f(*args,**kwargs)
            permissions = interface._get_bioshare_path_permissions(path)
            perm_num = len(set(permissions).intersection(set(self.permissions)))
            if self.operator == 'OR' and perm_num == 0 or self.operator == 'AND' and len(self.permissions) != perm_num: 
                raise PermissionDenied()
            return f(*args,**kwargs)
        return wrapped_f

def log_event(method):
    """
    Decorator which logs SFTP events along with the current user
    """
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        string_args = u':'.join([arg for arg in args if isinstance(arg, str)])
        msg = u'%s:%%s:%s:%s' % (method.__name__, self.user, string_args)
        try:
            response = method(self, *args, **kwargs)
        except Exception:
            logging.info((msg % 'error').encode('utf-8'))
            raise
        else:
            logging.info((msg % 'ok').encode('utf-8'))
        return response
    return wrapper

def _may_set_mtime(attr):
    """
    Whether an SFTPAttributes a client wants applied should be honoured.

    Only the modification time is applied. Ownership and mode are not: shares
    have their own conventions (FILES_OWNER, FILES_GROUP, UMASK) that the web
    application depends on, and letting an SFTP client rewrite them is how a
    file ends up unreadable through the browser. A request that asks for those
    *alongside* an mtime still succeeds and still sets the mtime -- `sftp -p`
    sends both, and failing the whole transfer over the half we decline would
    be the same mistake as refusing SetModTime outright.

    A size is refused rather than ignored. set_file_attr implements it as
    open(filename, 'w+'), which truncates the file to zero before truncating it
    to the requested length, and quietly returning OK for a truncate that never
    happened would be a lie a client can act on. Clients that want to truncate
    can open() with O_TRUNC, which goes through the write permission check and
    the modification tracking.
    """
    if attr._flags & attr.FLAG_SIZE:
        return False
    if not attr._flags & attr.FLAG_AMTIME:
        # Nothing we support was asked for -- most likely a bare chmod. Saying
        # OK here would report success for doing nothing at all.
        return False
    return True

def _SFTPHandle_stat(self):
    try:
        # os.fstat reports what the kernel has, which since writes stopped being
        # flushed per block is short of what the client has sent us.  A client
        # that fstats its own upload handle to check progress would see the size
        # lag by up to SFTP_WRITE_BUFFER_SIZE, so drain first.  This is per
        # fstat request, not per block, so it costs nothing on the hot path.
        writefile = getattr(self, 'writefile', None)
        if writefile is not None:
            writefile.flush()
        return paramiko.SFTPAttributes.from_stat(os.fstat(self.readfile.fileno()))
    except OSError as e:
        return SFTPServer.convert_errno(e.errno)

def _SFTPHandle_chattr(self, attr):
    """
    Set the modification time on an already-open handle (CMD_FSETSTAT).

    This used to hand the whole attribute set to SFTPServer.set_file_attr with
    no authorisation check of any kind. paramiko routes CMD_FSETSTAT straight to
    the handle (sftp_server.py:489-499) without going near the share, so this
    function is the only place the check can happen -- and set_file_attr acts on
    FLAG_SIZE by doing open(filename, 'w+'), which truncates. A session holding
    a handle opened for *reading*, which needs only view + download, could
    therefore truncate the file to nothing. It could also chmod it.

    See _may_set_mtime for what is and isn't honoured.
    """
    if Share.PERMISSION_WRITE not in self.permissions:
        return paramiko.SFTP_PERMISSION_DENIED
    if not _may_set_mtime(attr):
        return SFTP_OP_UNSUPPORTED
    # python doesn't have equivalents to fchown or fchmod, so we have to
    # use the stored filename
    try:
        os.utime(self.filename, (attr.st_atime, attr.st_mtime))
    except OSError as e:
        return SFTPServer.convert_errno(e.errno)
    return SFTP_OK

def _SFTPHandle_write(self, offset, data):
    #Custom Auth
    if Share.PERMISSION_WRITE not in self.permissions:
        raise PermissionDenied()
    #Below this is implementation from SFTPHandle
    writefile = getattr(self, 'writefile', None)
    if writefile is None:
        return SFTP_OP_UNSUPPORTED
    try:
        # in append mode, don't care about seeking
        if (self.__flags & os.O_APPEND) == 0:
            if self.__tell is None:
                self.__tell = writefile.tell()
            if offset != self.__tell:
                writefile.seek(offset)
                self.__tell = offset
        writefile.write(data)
        # Deliberately not flushed here.  Flushing every block defeated the
        # buffering os.fdopen sets up in open(); the buffer is drained on close
        # instead, and _SFTPHandle_close makes sure a failure there still
        # reaches the client.
    except IOError as e:
        self.__tell = None
        return SFTPServer.convert_errno(e.errno)
    if self.__tell is not None:
        self.__tell += len(data)
    return SFTP_OK
def _SFTPHandle_read(self, offset, length):
    """
    Read up to ``length`` bytes from this file, starting at position
    ``offset``.  The offset may be a Python long, since SFTP allows it
    to be 64 bits.

    If the end of the file has been reached, this method may return an
    empty string to signify EOF, or it may also return `.SFTP_EOF`.

    The default implementation checks for an attribute on ``self`` named
    ``readfile``, and if present, performs the read operation on the Python
    file-like object found there.  (This is meant as a time saver for the
    common case where you are wrapping a Python file object.)

    :param offset: position in the file to start reading from.
    :type offset: int or long
    :param int length: number of bytes to attempt to read.
    :return: data read from the file, or an SFTP error code, as a `str`.
    """
    if Share.PERMISSION_VIEW not in self.permissions:
        raise PermissionDenied()
    readfile = getattr(self, 'readfile', None)
    if readfile is None:
        return SFTP_OP_UNSUPPORTED
    try:
        if self.__tell is None:
            self.__tell = readfile.tell()
        if offset != self.__tell:
            readfile.seek(offset)
            self.__tell = offset
        data = readfile.read(length)
    except IOError as e:
        self.__tell = None
        return SFTPServer.convert_errno(e.errno)
    self.__tell += len(data)
    return data

def _SFTPHandle___init__(self, flags=0,permissions=[]):
    self.permissions = permissions
    #Below this is implementation from SFTPHandle
    self.__flags = flags
    self.__name = None
    # only for handles to folders:
    self.__files = {}
    self.__tell = None
    
def _SFTPHandle_close(self):
    """
    Drain the write buffer, then close as paramiko normally would.

    Writes are no longer flushed per block, so the tail of an upload -- and any
    error writing it, ENOSPC and EDQUOT above all -- surfaces here rather than
    on the write that filled the disk.  paramiko's CMD_CLOSE handler sends
    SFTP_OK as soon as close() returns and has no branch for a close that
    failed (sftp_server.py:393-396), so letting the exception escape is the only
    way to tell the client its upload did not land: the request loop catches it
    and replies SFTP_FAILURE for this same request number
    (sftp_server.py:156-164).  Swallowing it here would report a truncated
    upload as a complete one.
    """
    writefile = getattr(self, 'writefile', None)
    try:
        if writefile is not None:
            writefile.flush()
    except (OSError, IOError) as e:
        # The client gets SFTP_FAILURE, which carries no errno, so this log line
        # is the only record of which file failed and why.
        logging.error('Error flushing %s on close: %s', getattr(self, 'filename', None), e)
        raise
    finally:
        # Release the descriptor even if the flush failed.  If this raises too
        # it is the same underlying error, and it still reaches the client.
        _SFTPHandle_close_original(self)

def _SFTPServer_finish_subsystem(self):
    """
    Close whatever handles the session left open, one failure at a time.

    _SFTPHandle_close raises when the final flush fails -- that is what tells a
    client its upload was truncated.  At teardown there is no client left to
    tell, and paramiko closes the handle tables in a bare loop
    (sftp_server.py:172-175) that the first raising handle aborts, leaving the
    descriptor behind every remaining handle open.  A full filesystem fails
    every session's flush at once, so that would turn one ENOSPC into exactly
    the descriptor exhaustion SFTP_MAX_SESSIONS and the reaper exist to prevent.

    Otherwise identical to paramiko's version.
    """
    self.server.session_ended()
    super(SFTPServer, self).finish_subsystem()
    # close any file handles that were left open
    # (so we can return them to the OS quickly)
    for table in (self.file_table, self.folder_table):
        for handle in table.values():
            try:
                handle.close()
            except Exception as e:
                logging.error('Error closing an SFTP handle at session end: %s', e)
    self.file_table = {}
    self.folder_table = {}

def _SFTPServer_process(self, t, request_number, msg):
    """
    Answer CMD_CLOSE ourselves, so a failed upload can say why it failed.
    Every other request goes to paramiko untouched.

    paramiko replies SFTP_OK the moment close() returns and has no branch for a
    close that failed (sftp_server.py:387-400).  When _SFTPHandle_close raises,
    the request loop's catch-all does reply SFTP_FAILURE -- the client correctly
    learns the upload did not land -- but with the generic description
    "Failure".  Since writes stopped being flushed per block, that is the entire
    response a client gets for a full filesystem, and the errno survives only in
    the server's own log.

    SFTP v3 has no status code for ENOSPC; convert_errno folds it into
    SFTP_FAILURE along with everything else, so the code cannot carry the
    reason.  The description can -- _send_status accepts one and clients print
    it -- which turns rclone's `sftp: "Failure"` into `sftp: "No space left on
    device"` without inventing anything off-protocol.
    """
    if t != CMD_CLOSE:
        return _SFTPServer_process_original(self, t, request_number, msg)

    handle = msg.get_binary()
    if handle in self.folder_table:
        del self.folder_table[handle]
        return self._send_status(request_number, SFTP_OK)
    if handle in self.file_table:
        # Drop the handle before closing rather than after: paramiko's version
        # leaves a handle whose close() raised in the table, where
        # finish_subsystem later closes it a second time.
        file_obj = self.file_table.pop(handle)
        try:
            file_obj.close()
        except (OSError, IOError) as e:
            return self._send_status(request_number,
                                     SFTPServer.convert_errno(e.errno),
                                     e.strerror or str(e))
        return self._send_status(request_number, SFTP_OK)
    return self._send_status(request_number, SFTP_BAD_MESSAGE, 'Invalid handle')

def _SFTPServer_process_with_db_refresh(self, t, request_number, msg):
    """
    Handle one SFTP request, with the database connection refreshed on either
    side of it.  See _refresh_db_connections.

    Every request a client makes comes through here, on the session's own
    thread -- reads and writes included.  Those never query the database, but
    during a long transfer they are the only requests there are, so they are
    what closes the connection the preceding open left behind.  A thread
    with no connection open pays for a loop over the configured databases
    and nothing else.
    """
    _refresh_db_connections()
    try:
        return _SFTPServer_process(self, t, request_number, msg)
    finally:
        _refresh_db_connections()

_SFTPServer_process_original = SFTPServer._process
_SFTPHandle_close_original = SFTPHandle.close

SFTPHandle.__init__ = _SFTPHandle___init__
SFTPHandle.close = _SFTPHandle_close
SFTPServer.finish_subsystem = _SFTPServer_finish_subsystem
SFTPServer._process = _SFTPServer_process_with_db_refresh
SFTPHandle.stat = _SFTPHandle_stat
SFTPHandle.chattr = _SFTPHandle_chattr
SFTPHandle.write = _SFTPHandle_write
SFTPHandle.read = _SFTPHandle_read

SYMLINK_RECHECK_INTERVAL_SECONDS = getattr(settings, 'SFTP_SYMLINK_RECHECK_INTERVAL_SECONDS', 300)

# How long a share's permission set and lock flag may be reused within one
# session before being re-read.  Every open() and every permissions_required
# operation ran a fresh guardian lookup, so transferring 10,000 files cost on
# the order of 10,000 permission queries -- the main reason a many-small-files
# transfer is slower over SFTP than over rsync.  Memoising collapses that to
# one lookup per share per interval.
#
# The tradeoff: a permission revoked mid-session takes up to this long to take
# effect.  Keep it short -- most of the benefit is in collapsing the thousands
# of queries a single bulk transfer makes over a few seconds, which even a very
# small window captures.  Set it to 0 to check every time, as before.
SFTP_PERMISSION_CACHE_SECONDS = getattr(settings, 'SFTP_PERMISSION_CACHE_SECONDS', 60)

class SFTPInterface (SFTPServerInterface):
    # paramiko builds this on the transport thread, when the client asks for
    # the sftp subsystem; loading the shares is that thread's last query.
    @_closes_db_connections
    def __init__(self, server):
        self.server = server
        self.user = server.user
        self.shares = {}
        self.shares_accessed = set()
        self.modified_date = {}
        self._symlink_checked = {}
        # share.id -> (timezone.now() at the lookup, permission list).  See
        # SFTP_PERMISSION_CACHE_SECONDS.
        self._permissions_checked = {}
        # share.id -> timezone.now() at the last lock-flag re-read.
        self._lock_checked = {}
        for share in Share.user_queryset(self.user,include_stats=False):
            self.shares[share.slug_or_id] = share
    def session_ended(self):
        SFTPServerInterface.session_ended(self)
        # This is not a request, so nothing has refreshed the connection it
        # runs on, and it is the last thing the session's thread does.
        _refresh_db_connections()
        try:
            Share.objects.filter(id__in=list(self.shares_accessed)).update(last_data_access=timezone.now())
        except Exception:
            # _SFTPServer_finish_subsystem calls this before it closes the
            # session's file handles, and paramiko discards whatever that
            # raises.  Failing to record an access time must not be what
            # leaves those handles open.
            logging.exception('Error recording last data access at the end of an SFTP session')
        finally:
            _close_db_connections()
    def _split_path(self, path):
        """
        Take a client path apart: '/<share>/<subpath>' -> (share key, subpath).

        Every method that turns a client path into a share or a filesystem path
        goes through here, so that they all agree on what a path means.
        paramiko hands over the path as the client sent it -- only REALPATH is
        canonicalised -- so this is where it is normalised.

        It is normalised lexically, as posixpath.normpath would: empty and '.'
        components are dropped and '..' removes the component before it.  The
        subpath that comes back is always relative and never contains '..', so
        joining it onto a share's root stays under that root.  Symlinks inside
        the share are a separate matter, handled by _realpath and is_realpath.

        '..' is resolved rather than refused because clients send it as typed
        (`ls ..`, `get ../other/file`).  '/a/../b/x' is '/b/x', and is
        authorised as that.

        A path containing NUL, or one that names no share, is refused.
        """
        if '\x00' in path:
            logging.warning('Received an invalid path: %r', path)
            raise PermissionDenied("Received an invalid path")
        components = []
        for component in path.split('/'):
            if component in ('', '.'):
                continue
            if component == '..':
                if components:
                    components.pop()
                continue
            components.append(component)
        if not components:
            # '/' itself, or something that resolves to it.  The root is not a
            # share; the operations that act on it check for '/' themselves.
            logging.warning('Received an invalid path: %r', path)
            raise PermissionDenied("Received an invalid path: %s" % path)
        return components[0], '/'.join(components[1:])
    def _get_share(self,path):
        share_key, _ = self._split_path(path)
        if share_key not in self.shares and self.user.id == -1: #Anonymous users don't yet have a dictionary of shares.
            try:
                share = Share.get_by_slug_or_id(share_key)
                self.shares[share.slug_or_id] = share
            except Share.DoesNotExist:
                pass
        if share_key not in self.shares:
            logging.warning('Share does not exist: {}, {}'.format(path, self.shares))
            raise PermissionDenied("Share does not exist: {}".format(share_key))
        share = self.shares[share_key]
        now = timezone.now()
        last_checked = self._symlink_checked.get(share.id)
        if not last_checked or (now - last_checked).total_seconds() > SYMLINK_RECHECK_INTERVAL_SECONDS:
            if share.symlinks_found:
                share.check_paths()
            self._symlink_checked[share.id] = now
        self._refresh_lock_state(share)
        if share.locked:
            raise PermissionDenied('Share is locked.  Contact the application administrator.')
        return share
    def _refresh_lock_state(self, share):
        """
        Re-read `share.locked` from the database, at most once per
        SFTP_PERMISSION_CACHE_SECONDS.

        The Share objects in self.shares are loaded once, when the session
        starts, so their `locked` flag is whatever it was at connect time.  The
        only thing that updated it mid-session was check_paths() finding an
        illegal symlink, and that runs only for shares that already have
        symlinks.  For everything else an administrator locking a share had no
        effect at all on a session already in progress.

        That matters more now that permissions are cached: locking is the
        immediate escape hatch that makes a bounded staleness window on
        permissions acceptable, so it has to actually be immediate -- or at
        least no staler than the cache it backstops.
        """
        now = timezone.now()
        last_checked = self._lock_checked.get(share.id)
        if last_checked and (now - last_checked).total_seconds() < SFTP_PERMISSION_CACHE_SECONDS:
            return
        self._lock_checked[share.id] = now
        locked = Share.objects.filter(id=share.id).values_list('locked', flat=True).first()
        if locked is None:
            # The row is gone underneath us.  Deny rather than carry on against
            # a share that no longer exists.
            logging.warning('Share disappeared during an SFTP session: %s', share.id)
            share.locked = True
        else:
            share.locked = locked
    def _share_permissions(self, share):
        """
        This user's permissions on `share`, re-read at most once per
        SFTP_PERMISSION_CACHE_SECONDS.
        """
        now = timezone.now()
        cached = self._permissions_checked.get(share.id)
        if cached and (now - cached[0]).total_seconds() < SFTP_PERMISSION_CACHE_SECONDS:
            permissions = cached[1]
        else:
            permissions = share.get_user_permissions(self.user)
            self._permissions_checked[share.id] = (now, permissions)
        # Callers narrow the result in place -- see _get_bioshare_path_permissions,
        # which removes WRITE and DELETE for paths that aren't real -- so hand out
        # a copy.  Returning the cached list itself would let the first caller's
        # narrowing leak into every later caller's answer, which for a path under
        # a symlink would silently strip write access from the whole session.
        return list(permissions)
    def _path_modified(self,path):
        share = self._get_share(path)
        previous_date = self.modified_date.get(share.id,None)
        current_date = timezone.now()
        if not previous_date or (current_date-previous_date).seconds > SFTP_UPDATE_SHARE_MODIFIED_DATE_FREQUENCY_SECONDS:
            self.modified_date[share.id] = current_date
            Share.objects.filter(id=share.id,updated__lt=current_date).update(updated=current_date)
    def _get_subpath(self, path): # takes /<share_id>/subpath
        return self._split_path(path)[1]
    def _create_log(self, path, action, text): # takes /<share_id>/subpath for path
        ShareLog.create(share=self._get_share(path),user=self.user,action=action,paths=[self._get_subpath(path)], text=text)
    def _get_bioshare_path_permissions(self,path):
        share = self._get_share(path)
        self.shares_accessed.add(share.id)
        permissions = self._share_permissions(share)
        if not self.is_realpath(path): # Don't allow any write operations if it isn't a real directory under the share root
            if Share.PERMISSION_DELETE in permissions:
                permissions.remove(Share.PERMISSION_DELETE)
            if Share.PERMISSION_WRITE in permissions:
                permissions.remove(Share.PERMISSION_WRITE)
        return permissions
    def _get_path_permissions(self,path):
        permissions = self._get_bioshare_path_permissions(path)
        #translate
#         PERMISSION_VIEW = 'view_share_files'
#         PERMISSION_DELETE = 'delete_share_files'
#         PERMISSION_DOWNLOAD = 'download_share_files'
#         PERMISSION_WRITE = 'write_to_share'
#         PERMISSION_LINK_TO_PATH = 'link_to_path'
#         PERMISSION_ADMIN
        return permissions
    def _realpath(self, path):
#         print 'realpath'
#         print path
        share = self._get_share(path)
        realpath = os.path.realpath(os.path.join(share.get_realpath(), self._get_subpath(path)))
        # The subpath is relative and has no `..` in it (see _split_path), so
        # what this checks is where symlinks inside the share lead.
        #
        # Containment is to THIS share's own root plus LINK_TO_DIRECTORIES, the
        # directories shares may link to -- not the global DIRECTORY_WHITELIST,
        # which also holds FILESYSTEM_DIRECTORIES (e.g. /data/shares), the
        # parent of every share.
        allowed_roots = [share.get_realpath()] + list(getattr(settings, 'LINK_TO_DIRECTORIES', []))
        if not paths_contain(allowed_roots,realpath):
            share.check_paths()
            raise PermissionDenied("Encountered a path outside the share")
        return realpath
#         print self.ROOT + self.canonicalize(path)
#         return self.ROOT + self.canonicalize(path)
    def is_realpath(self, path):
        share = self._get_share(path)
        return share.is_realpath(self._get_subpath(path))
    def _root_attributes(self):
        """Synthetic attrs for the virtual SFTP root '/' (no real fs path)."""
        now = int(timezone.now().timestamp())
        attr = paramiko.SFTPAttributes()
        attr.st_mode = stdlib_stat.S_IFDIR | 0o755
        attr.st_size = 0
        attr.st_uid = 0
        attr.st_gid = 0
        attr.st_atime = now
        attr.st_mtime = now
        return attr
    @sftp_response
    def list_shares(self):
#         print "LIST SHARES"
        if self.user.id == -1:
            return []
        try:
            out = []
            for id,share in self.shares.items():
                try:
#                     print id
                    attr = paramiko.SFTPAttributes.from_stat(os.stat(share.get_realpath()))
                    attr.filename = id
                    out.append(attr)
                except Exception as e:
                    pass #directory may be missing
            return out
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)
    @sftp_response
    @permissions_required([Share.PERMISSION_VIEW])
    def list_folder(self, path):
        if path == '/':
            return self.list_shares()
        permissions = self._get_path_permissions(path)
        path = self._realpath(path)
        try:
            out = []
            flist = os.listdir(path)
            for fname in flist:
                try:
                    attr = paramiko.SFTPAttributes.from_stat(os.stat(os.path.join(path, fname)))
                    attr.filename = fname
                    out.append(attr)
                except Exception as e:
                    logging.warning('Error reading file attributes: %s: %s', os.path.join(path, fname), e)
            return out
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)

    @sftp_response
    @permissions_required([Share.PERMISSION_VIEW])
    def stat(self, path):
        if path == '/':
            return self._root_attributes()
        path = self._realpath(path)
        try:
            return paramiko.SFTPAttributes.from_stat(os.stat(path))
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)
    @sftp_response
    @permissions_required([Share.PERMISSION_VIEW])
    def lstat(self, path):
        if path == '/':
            return self._root_attributes()
        path = self._realpath(path)
        try:
            return paramiko.SFTPAttributes.from_stat(os.lstat(path))
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)
    @sftp_response
    def open(self, path, flags, attr):
        permissions = self._get_bioshare_path_permissions(path)
        IS_WRITE = flags & os.O_CREAT or flags & os.O_WRONLY or flags & os.O_RDWR or flags & os.O_APPEND
        if not ((not IS_WRITE and Share.PERMISSION_VIEW in permissions and Share.PERMISSION_DOWNLOAD in permissions) or  (IS_WRITE and Share.PERMISSION_WRITE in permissions and Share.PERMISSION_VIEW in permissions)):
#         if Share.PERMISSION_WRITE not in permissions:
            raise PermissionDenied()
        if flags & os.O_CREAT or flags & os.O_WRONLY or flags & os.O_RDWR or flags & os.O_APPEND:
            self._path_modified(path)
        path = self._realpath(path)
        try:
            binary_flag = getattr(os, 'O_BINARY', 0)
            flags |= binary_flag
            mode = getattr(attr, 'st_mode', None)
            if mode is not None:
                fd = os.open(path, flags, mode)
            else:
                # os.open() defaults to 0777 which is
                # an odd default mode for files
                fd = os.open(path, flags, o666)
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)
        try:
            if (flags & os.O_CREAT) and (attr is not None):
                attr._flags &= ~attr.FLAG_PERMISSIONS
                SFTPServer.set_file_attr(path, attr)
            if flags & os.O_WRONLY:
                if flags & os.O_APPEND:
                    fstr = 'ab'
                else:
                    fstr = 'wb'
            elif flags & os.O_RDWR:
                if flags & os.O_APPEND:
                    fstr = 'a+b'
                else:
                    fstr = 'r+b'
            else:
                # O_RDONLY (== 0)
                fstr = 'rb'
        except Exception as e:
            logging.error('Error setting file flags: %s', e)
        try:
            # Uploads get a buffer bigger than the client's block size; see
            # SFTP_WRITE_BUFFER_SIZE.  Read-write modes keep the default, since
            # a large buffer there would penalise seeking clients.
            buffering = SFTP_WRITE_BUFFER_SIZE if fstr in ('wb', 'ab') else -1
            f = os.fdopen(fd, fstr, buffering)
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)
        fobj = SFTPHandle(flags,permissions=permissions)
        fobj.filename = path
        fobj.readfile = f
        fobj.writefile = f
        return fobj
    @sftp_response
    @permissions_required([Share.PERMISSION_DELETE])
    def remove(self, path):
#         if not Share.PERMISSION_DELETE in self._get_bioshare_path_permissions(path):
#             return PermissionDenied()
        real_path = self._realpath(path)
        # No local OSError handler: sftp_response converts it identically, and
        # logs the errno on the way past. Catching it here would swallow that.
        os.remove(real_path)
        self._path_modified(path)
        self._create_log(path, ShareLog.ACTION_DELETED, 'SFTP delete')
        return SFTP_OK
    @sftp_response
    @permissions_required([Share.PERMISSION_DELETE,Share.PERMISSION_WRITE])
    def rename(self, oldpath, newpath):
        # Verify write permission on destination share (decorator only checks oldpath)
        dest_permissions = self._get_bioshare_path_permissions(newpath)
        if Share.PERMISSION_WRITE not in dest_permissions:
            raise PermissionDenied()
        # Kept in separate names rather than reassigned: _path_modified and
        # _create_log take the SFTP path (/<share>/subpath) and re-resolve the
        # share from it, so handing them a real filesystem path sent them
        # looking for a share called 'data'. Every other operation here already
        # keeps the two apart -- see remove and mkdir.
        real_oldpath = self._realpath(oldpath)
        real_newpath = self._realpath(newpath)
        os.rename(real_oldpath, real_newpath)
        self._path_modified(oldpath)
        old = os.path.basename(real_oldpath)
        new = os.path.basename(real_newpath)
        self._create_log(oldpath, ShareLog.ACTION_RENAMED, 'SFTP renamed {} to {}'.format(old, new))
        return SFTP_OK
    @sftp_response
    @permissions_required([Share.PERMISSION_WRITE])
    def mkdir(self, path, attr):
        real_path = self._realpath(path)
        try:
            os.mkdir(real_path)
        except FileExistsError:
            # "Make sure this directory exists" is what clients actually mean
            # here, and with more than one transfer in flight they race each
            # other to create a shared parent: rclone checks whether the
            # directory is there and then creates it, so concurrent workers all
            # pass the check and all but one get EEXIST. Failing that aborts a
            # file copy over nothing.
            #
            # Still a failure if the name is taken by something that is not a
            # directory -- that is a real conflict, not a race.
            if os.path.isdir(real_path):
                return SFTP_OK
            raise
        self._path_modified(path)
        if attr is not None:
            SFTPServer.set_file_attr(real_path, attr)
        self._create_log(path, ShareLog.ACTION_FOLDER_CREATED, 'SFTP folder created')
        return SFTP_OK
    @sftp_response
    @permissions_required([Share.PERMISSION_DELETE])
    def rmdir(self, path):
        real_path = self._realpath(path)
        os.rmdir(real_path)
        self._path_modified(path)
        self._create_log(path, ShareLog.ACTION_DELETED, 'SFTP directory deleted')
        return SFTP_OK
    @sftp_response
    @permissions_required([Share.PERMISSION_WRITE])
    def chattr(self, path, attr):
        """
        Set the modification time on a path (CMD_SETSTAT).

        Refusing this outright made the server unusable with rclone: it sets the
        modtime after every upload and treats the failure as a failed copy, so a
        1GB file would transfer completely and then be discarded. It also left
        mtime-based sync comparison unavailable to every other client.

        See _may_set_mtime for what is and isn't honoured.
        """
        if not _may_set_mtime(attr):
            return SFTP_OP_UNSUPPORTED
        real_path = self._realpath(path)
        try:
            os.utime(real_path, (attr.st_atime, attr.st_mtime))
        except OSError as e:
            return SFTPServer.convert_errno(e.errno)
        self._path_modified(path)
    @sftp_response
    def symlink(self, target_path, path):
        return SFTP_OP_UNSUPPORTED
#         path = self._realpath(path)
#         if (len(target_path) > 0) and (target_path[0] == '/'):
#             # absolute symlink
#             target_path = os.path.join(self.ROOT, target_path[1:])
#             if target_path[:2] == '//':
#                 # bug in os.path.join
#                 target_path = target_path[1:]
#         else:
#             # compute relative to path
#             abspath = os.path.join(os.path.dirname(path), target_path)
#             if abspath[:len(self.ROOT)] != self.ROOT:
#                 # this symlink isn't going to work anyway -- just break it immediately
#                 target_path = '<error>'
#         try:
#             os.symlink(target_path, path)
#         except OSError as e:
#             return SFTPServer.convert_errno(e.errno)
#         return SFTP_OK
    @sftp_response
    def readlink(self, path):
        return SFTP_OP_UNSUPPORTED
#         path = self._realpath(path)
#         try:
#             symlink = os.readlink(path)
#         except OSError as e:
#             return SFTPServer.convert_errno(e.errno)
#         # if it's absolute, remove the root
#         if os.path.isabs(symlink):
#             if symlink[:len(self.ROOT)] == self.ROOT:
#                 symlink = symlink[len(self.ROOT):]
#                 if (len(symlink) == 0) or (symlink[0] != '/'):
#                     symlink = '/' + symlink
#             else:
#                 symlink = '<error>'
#         return symlink

def sftp_attributes(filepath, follow_links=False):
    """
    Return an SFTPAttributes object for the given path
    """
    filename = os.path.basename(filepath)
    stat = os.stat if follow_links else os.lstat
    return paramiko.SFTPAttributes.from_stat(
        stat(filepath), filename=filename)


def flags_to_string(flags):
    """
    Convert bitmask of flags as taken by `os.open` into a mode string
    as taken by `open`
    """
    if flags & os.O_WRONLY:
        if flags & os.O_APPEND:
            mode = 'a'
        else:
            mode = 'w'
    elif flags & os.O_RDWR:
        if flags & os.O_APPEND:
            mode = 'a+'
        else:
            mode = 'r+'
    else:
        mode = 'r'
    # Force binary mode
    mode += 'b'
    return mode