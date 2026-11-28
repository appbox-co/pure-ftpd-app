#!/usr/bin/env python3
"""Tests for a built Pure-FTPd image, run on a Linux Docker host.

Usage: image-tests.py IMAGE BASELINE_IMAGE

The server runs on its own Docker network and the checks connect to it from
the host with ftplib, over plain FTP and explicit TLS:
  - FEAT advertises EPSV and EPSV is accepted (n8n's FTP client uses EPSV
    whenever FEAT lists it; the old -b flag answered "500 Unknown command");
  - uploads and downloads work over both PASV and EPSV;
  - symlinks to folders and files are listed as folders and files;
  - a failed login and a successful login both reach `docker logs`, and
    neither password does;
  - `docker stop` with a logged-in session finishes well inside Docker's
    timeout, and the server comes back after it with logging still working;
  - a connection that has not logged in is closed with 421 about
    LOGIN_TIMEOUT seconds after it connected, whether it stays silent or
    sends a few bytes with no newline every few seconds; a client that logs
    in just before then, and stays idle past it, keeps its session;
  - additional users added and changed with /scripts/adduser.sh and
    /scripts/moduser.sh, run as cylo-serverapi runs them (docker exec as
    root, /bin/sh -c, shell-quoted arguments): a missing folder, and any
    missing folder above it, is created owned by 1000:1000 before the first
    login, so a read-only user (uid 1001) can download but cannot upload,
    create folders or delete, and the main user can delete its folder; a
    writable user can upload; a folder that already exists keeps its owner;
    a user whose folder cannot be created is still added;
    a login whose folder is missing is refused instead of creating it as the
    user, and the next start creates it as 1000:1000; a folder reached through
    a symlink out of the FTP folder is not created;
  - a read-only user whose folder its group (1000) can write to, as Appbox's
    storage folder (770) and 775 app folders are, still downloads files only
    the group can read, but every command that changes files (STOR, APPE,
    STOU, MKD, RMD, DELE, RNFR/RNTO, SITE CHMOD, MFMT, SITE UTIME) is refused
    as read-only, there, below it and from a read-only user at the top, also
    for a file it owns; nothing changes, and a writable user there can upload;
  - passwords with spaces, quotes, backslashes, `$`, `*` and a leading `-e`
    work for users added and changed by adduser.sh and moduser.sh;
  - BASELINE_IMAGE (the current release) re-created as IMAGE on the same
    passwd volume, as an Appbox update does, keeps the user and its login,
    and a read-only user the baseline added without creating its folder gets
    the folder as 1000:1000 and stays read-only.
"""
import ftplib
import io
import os
import secrets
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time

image, baseline = sys.argv[1], sys.argv[2]
suffix = secrets.token_hex(4)
net = f'pureftpd-test-{suffix}'
user = 'gateuser'
password = secrets.token_hex(16)
sub_password = secrets.token_hex(16)  # additional users
containers, volumes = [], []
failures = []
LOGIN_TIMEOUT = 60  # -DLOGIN_TIMEOUT in the Dockerfile


def docker(*args, check=True):
    return subprocess.run(['docker', *args], capture_output=True, text=True, timeout=300, check=check)


def ok(name, cond, detail=''):
    print(('PASS ' if cond else 'FAIL ') + name + (f' ({detail})' if detail and not cond else ''), flush=True)
    if not cond:
        failures.append(name)


def create_network():
    for third in range(240, 256):
        if docker('network', 'create', '--subnet', f'172.31.{third}.0/24', net, check=False).returncode == 0:
            return f'172.31.{third}.10'
    raise RuntimeError('could not create a test network')


def volume(kind):
    name = f'pureftpd-test-{kind}-{suffix}'
    docker('volume', 'create', name)
    volumes.append(name)
    return name


def wait_ready(name, ip):
    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            with socket.create_connection((ip, 21), 2) as s:
                s.settimeout(3)
                if s.recv(4).startswith(b'220'):
                    return True
        except OSError:
            pass
        time.sleep(0.5)
    logs = docker('logs', '--tail', '20', name, check=False)
    lines = (logs.stdout + logs.stderr).splitlines()
    print('\n'.join(l for l in lines if 'assword' not in l and password not in l), flush=True)
    return False


def start(img, name, home, pw, ip, work):
    docker('run', '-d', '--name', name, '--network', net, '--ip', ip,
           '--env-file', os.path.join(work, 'env'),
           '-e', f'PUBLICHOST={ip}', '-e', 'FIRST_PORT=30000', '-e', 'LAST_PORT=30009',
           '-e', 'PURE_DBFILE=/etc/pure-ftpd/pureftpd.pdb',
           '-e', 'PURE_PASSWDFILE=/etc/pure-ftpd/passwd/pureftpd.passwd',
           '-v', f'{home}:/home/ftpusers/default', '-v', f'{pw}:/etc/pure-ftpd/passwd',
           '-v', f'{work}/key.pem:/ssl/key.pem:ro', '-v', f'{work}/cert.pem:/ssl/cert.pem:ro',
           img)
    containers.append(name)
    return wait_ready(name, ip)


def connect(ip, tls):
    if tls:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        f = ftplib.FTP_TLS(context=ctx, timeout=15)
    else:
        f = ftplib.FTP(timeout=15)
    f.connect(ip, 21)
    f.login(user, password)
    if tls:
        f.prot_p()
    return f


def round_trip(ip, tls, epsv):
    f = connect(ip, tls)
    if epsv:
        f.af = socket.AF_INET6  # ftplib then sends EPSV and connects to the control peer
    data = secrets.token_bytes(65536)
    name = f'gate-{secrets.token_hex(4)}.bin'
    f.storbinary(f'STOR {name}', io.BytesIO(data))
    out = io.BytesIO()
    f.retrbinary(f'RETR {name}', out.write)
    f.delete(name)
    f.quit()
    return out.getvalue() == data


def check(label, ip, tls):
    mode = 'tls' if tls else 'plain'
    try:
        f = connect(ip, tls)
        ok(f'{label} {mode}: FEAT advertises EPSV', ' EPSV' in f.sendcmd('FEAT'))
        try:
            reply = f.sendcmd('EPSV')
        except ftplib.Error as e:
            reply = str(e)
        ok(f'{label} {mode}: EPSV accepted', reply.startswith('229'), reply)
        f.close()
        ok(f'{label} {mode}: upload/download over PASV', round_trip(ip, tls, False))
        ok(f'{label} {mode}: upload/download over EPSV', round_trip(ip, tls, True))
        f = connect(ip, tls)
        f.af = socket.AF_INET6
        facts = {n: d.get('type') for n, d in f.mlsd('/', facts=['type'])}
        ok(f'{label} {mode}: MLSD over EPSV lists symlinks as their targets',
           facts.get('linkdir') == 'dir' and facts.get('linkfile') == 'file', str(facts))
        lines = []
        f.retrlines('LIST /', lines.append)
        modes = {l.split()[-1]: l[0] for l in lines if '->' not in l}
        ok(f'{label} {mode}: LIST lists symlinks as their targets',
           modes.get('linkdir') == 'd' and modes.get('linkfile') == '-', str(modes))
        f.quit()
    except Exception as e:  # a client error is a test failure, not a crash of the gate
        ok(f'{label} {mode}: client session', False, f'{type(e).__name__}: {e}')


def container_logs(name, since=None):
    args = ['logs'] + (['--since', since] if since else []) + [name]
    out = docker(*args, check=False)
    return out.stdout + out.stderr


def log_check(label, name, ip):
    since = f'{time.time() - 1:.3f}'
    bad = secrets.token_hex(16)
    try:
        f = ftplib.FTP(timeout=15)
        f.connect(ip, 21)
        f.login(user, bad)
        f.quit()
        refused = False
    except ftplib.error_perm:
        refused = True
    ok(f'{label}: wrong password refused', refused)
    try:
        connect(ip, False).quit()
    except Exception as e:
        ok(f'{label}: login', False, f'{type(e).__name__}: {e}')
    failed, logged_in = f'Authentication failed for user [{user}]', f'{user} is now logged in'
    deadline = time.time() + 10
    while True:
        text = container_logs(name, since)
        if (failed in text and logged_in in text) or time.time() > deadline:
            break
        time.sleep(0.5)
    ok(f'{label}: failed login in docker logs', failed in text)
    ok(f'{label}: login in docker logs', logged_in in text)
    full = container_logs(name)
    ok(f'{label}: no debug lines in docker logs', '[DEBUG]' not in full)
    ok(f'{label}: no password in docker logs',
       password not in full and bad not in full and sub_password not in full)


def timed_stop(label, name, ip):
    try:
        session = connect(ip, False)
    except Exception as e:
        ok(f'{label}: login before stop', False, f'{type(e).__name__}: {e}')
        return
    began = time.time()
    docker('stop', '-t', '30', name)
    took = time.time() - began
    session.close()
    ok(f'{label}: docker stop with a logged-in session took under 10s', took < 10, f'{took:.1f}s')


def unauthenticated(ip, trickle):
    """Connect, never log in, and time how long the server keeps the session.

    With trickle, send 4 bytes with no newline every 7 seconds, as the stray
    clients that filled a customer's server did. The interval keeps a send
    away from the moment the server closes, so its 421 is read before any
    reset. Returns (seconds until the server closed, its non-banner replies).
    """
    began = time.time()
    s = socket.create_connection((ip, 21), 10)
    s.settimeout(1)
    received = b''
    next_send = began + 7
    try:
        while time.time() - began < LOGIN_TIMEOUT + 30:
            if trickle and time.time() >= next_send:
                try:
                    s.sendall(b'\x00\x00\x00\x13')
                except OSError:
                    break
                next_send += 7
            try:
                chunk = s.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if not chunk:
                break
            received += chunk
    finally:
        took = time.time() - began
        s.close()
    return took, [l for l in received.split(b'\r\n') if l and not l.startswith(b'220')]


def slow_login(ip):
    """Log in 40 seconds after connecting, then stay idle past the timeout."""
    began = time.time()
    f = ftplib.FTP(timeout=15)
    f.connect(ip, 21)
    time.sleep(40)
    f.login(user, password)
    time.sleep(max(0, began + LOGIN_TIMEOUT + 20 - time.time()))
    f.voidcmd('NOOP')
    f.quit()
    return True


def login_timeout_check(label, ip):
    results = {}

    def run(key, fn, *args):
        try:
            results[key] = fn(*args)
        except Exception as e:
            results[key] = e

    threads = [threading.Thread(target=run, args=('silent', unauthenticated, ip, False)),
               threading.Thread(target=run, args=('trickle', unauthenticated, ip, True)),
               threading.Thread(target=run, args=('slow', slow_login, ip))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(LOGIN_TIMEOUT + 60)
    for key in ('silent', 'trickle'):
        r = results.get(key)
        if isinstance(r, tuple):
            took, replies = r
            ok(f'{label}: {key} unauthenticated session closed after about {LOGIN_TIMEOUT}s',
               LOGIN_TIMEOUT - 2 <= took <= LOGIN_TIMEOUT + 10, f'{took:.1f}s')
            ok(f'{label}: {key} unauthenticated session told 421',
               len(replies) == 1 and replies[0].startswith(b'421'), repr(replies))
        else:
            ok(f'{label}: {key} unauthenticated session', False, repr(r))
    r = results.get('slow')
    ok(f'{label}: login after 40s survives past the login timeout', r is True, repr(r))


def run_script(name, script, *args):
    """Run a user script as cylo-serverapi's execCommand does."""
    command = ' '.join([script, *map(shlex.quote, args)])
    return docker('exec', name, '/bin/sh', '-c', command, check=False)


def owner(name, rel):
    """'uid:gid mode' of a path under the FTP root, or 'missing'."""
    r = docker('exec', name, 'stat', '-c', '%u:%g %a', '/home/ftpusers/default/' + rel, check=False)
    return r.stdout.strip() if r.returncode == 0 else 'missing'


def login_as(ip, account, pw=None):
    f = ftplib.FTP(timeout=15)
    f.connect(ip, 21)
    f.login(account, sub_password if pw is None else pw)
    return f


def refused(fn):
    try:
        fn()
    except ftplib.error_perm:
        return True
    return False


def login_result(ip, account, pw=None):
    """'ok', or the server's reply when the login is refused."""
    try:
        login_as(ip, account, pw).quit()
        return 'ok'
    except ftplib.Error as e:
        return str(e)


def read_only_session(label, ip, account, name, rel, expect_file=None):
    """Log in as a read-only user and check it can read but not write."""
    try:
        f = login_as(ip, account)
        if expect_file:
            out = io.BytesIO()
            f.retrbinary(f'RETR {expect_file}', out.write)
            ok(f'{label}: read-only user downloads the main user\'s file', out.getvalue() == b'from main\n')
        ok(f'{label}: read-only user cannot upload',
           refused(lambda: f.storbinary('STOR ro-upload.bin', io.BytesIO(secrets.token_bytes(1024)))))
        ok(f'{label}: read-only user cannot create a folder', refused(lambda: f.mkd('ro-folder')))
        if expect_file:
            ok(f'{label}: read-only user cannot delete', refused(lambda: f.delete(expect_file)))
        f.quit()
    except Exception as e:
        ok(f'{label}: read-only session', False, f'{type(e).__name__}: {e}')
    ok(f'{label}: read-only folder still 1000:1000 after its login', owner(name, rel) == '1000:1000 755', owner(name, rel))


def owned_by_1001(name):
    r = docker('exec', name, 'find', '/home/ftpusers/default', '-uid', '1001', check=False)
    return r.stdout.split()


def subuser_check(label, name, ip):
    """Additional users, as the dashboard adds and changes them."""
    try:
        r = run_script(name, '/scripts/adduser.sh', 'gatero', sub_password, 'shared/readonly', '1')
        ok(f'{label}: adduser.sh read-only user', r.returncode == 0, r.stderr.strip()[-300:])
        ok(f'{label}: missing parent created as 1000:1000', owner(name, 'shared') == '1000:1000 755', owner(name, 'shared'))
        ok(f'{label}: read-only folder created as 1000:1000 before login',
           owner(name, 'shared/readonly') == '1000:1000 755', owner(name, 'shared/readonly'))
        f = connect(ip, False)
        f.storbinary('STOR /shared/readonly/from-main.txt', io.BytesIO(b'from main\n'))
        f.quit()
        read_only_session(label, ip, 'gatero', name, 'shared/readonly', 'from-main.txt')

        r = run_script(name, '/scripts/adduser.sh', 'gaterw', sub_password, 'writable', '0')
        ok(f'{label}: adduser.sh writable user', r.returncode == 0, r.stderr.strip()[-300:])
        ok(f'{label}: writable folder created as 1000:1000', owner(name, 'writable') == '1000:1000 755', owner(name, 'writable'))
        try:
            f = login_as(ip, 'gaterw')
            f.storbinary('STOR rw-upload.bin', io.BytesIO(secrets.token_bytes(4096)))
            f.quit()
            uploaded = owner(name, 'writable/rw-upload.bin')
            ok(f'{label}: writable user uploads as 1000:1000', uploaded.startswith('1000:1000 '), uploaded)
        except Exception as e:
            ok(f'{label}: writable user uploads', False, f'{type(e).__name__}: {e}')

        # moduser.sh: the writable user becomes read-only in a new folder.
        r = run_script(name, '/scripts/moduser.sh', 'gaterw', sub_password, 'shared/moved', '1')
        ok(f'{label}: moduser.sh to read-only', r.returncode == 0, r.stderr.strip()[-300:])
        ok(f'{label}: moduser.sh folder created as 1000:1000', owner(name, 'shared/moved') == '1000:1000 755', owner(name, 'shared/moved'))
        read_only_session(f'{label} moduser', ip, 'gaterw', name, 'shared/moved')
        ok(f'{label}: nothing owned by uid 1001', owned_by_1001(name) == [], ' '.join(owned_by_1001(name)))

        # The main user can delete the read-only user's folder. Without -j,
        # the read-only user's next login is refused rather than creating it.
        f = connect(ip, False)
        f.delete('/shared/readonly/from-main.txt')
        f.rmd('/shared/readonly')
        f.quit()
        ok(f'{label}: main user deletes the read-only folder', owner(name, 'shared/readonly') == 'missing')
        reply = login_result(ip, 'gatero')
        ok(f'{label}: login without its folder refused with 421', reply.startswith('421'), reply)
        ok(f'{label}: refused login does not create the folder', owner(name, 'shared/readonly') == 'missing',
           owner(name, 'shared/readonly'))

        # A folder that already exists keeps its owner and mode.
        docker('exec', name, 'sh', '-c', 'mkdir /home/ftpusers/default/legacy'
               ' && chown 1001:1000 /home/ftpusers/default/legacy && chmod 700 /home/ftpusers/default/legacy')
        r = run_script(name, '/scripts/adduser.sh', 'gatelegacy', sub_password, 'legacy', '1')
        ok(f'{label}: adduser.sh for an existing folder', r.returncode == 0, r.stderr.strip()[-300:])
        ok(f'{label}: existing folder keeps its owner and mode', owner(name, 'legacy') == '1001:1000 700', owner(name, 'legacy'))
        run_script(name, '/scripts/deluser.sh', 'gatelegacy')
        docker('exec', name, 'rmdir', '/home/ftpusers/default/legacy')

        # A folder that cannot be created (on Appbox, one directly under the
        # host-owned top of the FTP folder) does not stop the user being added.
        docker('exec', name, 'sh', '-c', 'echo x > /home/ftpusers/default/notafolder')
        r = run_script(name, '/scripts/adduser.sh', 'gatefile', sub_password, 'notafolder/sub', '1')
        shown = docker('exec', name, 'pure-pw', 'show', 'gatefile', '-f', '/etc/pure-ftpd/passwd/pureftpd.passwd',
                       check=False)
        ok(f'{label}: user added when its folder cannot be created', r.returncode == 0 and shown.returncode == 0,
           r.stderr.strip()[-300:])
        reply = login_result(ip, 'gatefile')
        ok(f'{label}: its login is refused with 421', reply.startswith('421'), reply)
        ok(f'{label}: still nothing owned by uid 1001', owned_by_1001(name) == [], ' '.join(owned_by_1001(name)))
        # gatefile stays for the restart: its folder still can't be created
        # there, and the server must start anyway.

        # makehome.sh creates folders as the main user, so a path that leaves
        # the FTP folder through a symlink creates nothing.
        docker('exec', name, 'ln', '-s', '/etc', '/home/ftpusers/default/escape')
        run_script(name, '/scripts/adduser.sh', 'gateesc', sub_password, 'escape/gate-made', '1')
        made = docker('exec', name, 'test', '-e', '/etc/gate-made', check=False).returncode == 0
        ok(f'{label}: folder through a symlink out of the FTP folder not created', not made)
        docker('exec', name, 'rm', '-rf', '/etc/gate-made', '/home/ftpusers/default/escape', check=False)
        run_script(name, '/scripts/deluser.sh', 'gateesc')
    except Exception as e:
        ok(f'{label}: additional users', False, f'{type(e).__name__}: {e}')


def refusal(fn):
    """The server's 5xx reply when fn is refused, or 'allowed'."""
    try:
        fn()
    except ftplib.error_perm as e:
        return str(e)
    return 'allowed'


def tree(name, rel):
    """Owner, mode, size and mtime of everything under a folder."""
    r = docker('exec', name, 'sh', '-c', 'cd "$1" && find . -printf "%p %u:%g %m %s %T@\\n" | sort',
               'sh', '/home/ftpusers/default/' + rel)
    return r.stdout


def group_writable_check(label, name, ip):
    """A read-only user whose folder group 1000 can write to.

    Appbox's storage folder is 1000:1000 770, and apps such as ruTorrent make
    775 folders and 664 files, so file permissions alone let a read-only user
    (uid 1001, group 1000) write there. legacy.txt stands for a file it
    uploaded before 1.0.52-7, which it owns.
    """
    root = '/home/ftpusers/default/'
    try:
        docker('exec', name, 'sh', '-c',
               f'cd {root} && mkdir -p gw/app gw/empty && echo "from main" > gw/shared.txt'
               ' && echo legacy > gw/legacy.txt && echo name > gw/name.txt'
               ' && chown -R 1000:1000 gw && chown 1001:1000 gw/legacy.txt'
               ' && chmod 770 gw && chmod 775 gw/app gw/empty && chmod 660 gw/shared.txt && chmod 664 gw/name.txt')
        for account, folder in (('gategw', 'gw'), ('gatetop', '/')):
            r = run_script(name, '/scripts/adduser.sh', account, sub_password, folder, '1')
            ok(f'{label}: adduser.sh read-only user in {folder}', r.returncode == 0, r.stderr.strip()[-300:])
        before = tree(name, 'gw')
        ok(f'{label}: group-writable folder kept 1000:1000 770', owner(name, 'gw') == '1000:1000 770', owner(name, 'gw'))

        f = login_as(ip, 'gategw')
        out = io.BytesIO()
        f.retrbinary('RETR shared.txt', out.write)
        ok(f'{label}: read-only user downloads a file only its group can read', out.getvalue() == b'from main\n')
        data = lambda: io.BytesIO(b'x' * 1024)
        # Deletes come last, so that on an image without the patch each
        # command still finds its file and is shown to succeed.
        attempts = {
            'STOR a new file': lambda: f.storbinary('STOR new.bin', data()),
            'STOR over a group-writable file': lambda: f.storbinary('STOR shared.txt', data()),
            'APPE to a file it owns': lambda: f.storbinary('APPE legacy.txt', data()),
            'STOU': lambda: f.storbinary('STOU', data()),
            'STOR into a 775 folder below': lambda: f.storbinary('STOR app/new.bin', data()),
            'MKD': lambda: f.mkd('newdir'),
            'SITE CHMOD of a file it owns': lambda: f.sendcmd('SITE CHMOD 666 legacy.txt'),
            'MFMT of a file it owns': lambda: f.sendcmd('MFMT 20200101000000 legacy.txt'),
            'SITE UTIME of a file it owns':
                lambda: f.sendcmd('SITE UTIME legacy.txt 20200101000000 20200101000000 20200101000000 UTC'),
            'RNFR/RNTO': lambda: f.rename('name.txt', 'renamed.txt'),
            'RMD of an empty 775 folder': lambda: f.rmd('empty'),
            'DELE': lambda: f.delete('shared.txt'),
            'DELE of a file it owns': lambda: f.delete('legacy.txt'),
        }
        for what, fn in attempts.items():
            reply = refusal(fn)
            ok(f'{label}: read-only user refused {what} as read-only', 'read-only' in reply, reply)
        f.quit()

        f = login_as(ip, 'gatetop')
        reply = refusal(lambda: f.storbinary('STOR /gw/top.bin', data()))
        ok(f'{label}: read-only user at the top refused STOR into the group-writable folder', 'read-only' in reply, reply)
        reply = refusal(lambda: f.mkd('/gw/topdir'))
        ok(f'{label}: read-only user at the top refused MKD in the group-writable folder', 'read-only' in reply, reply)
        f.quit()
        after = tree(name, 'gw')
        ok(f'{label}: nothing changed in the group-writable folder', after == before, after)

        r = run_script(name, '/scripts/adduser.sh', 'gategwrw', sub_password, 'gw', '0')
        ok(f'{label}: adduser.sh writable user in the group-writable folder', r.returncode == 0, r.stderr.strip()[-300:])
        f = login_as(ip, 'gategwrw')
        f.storbinary('STOR rw.bin', data())
        f.quit()
        ok(f'{label}: writable user uploads there', owner(name, 'gw/rw.bin').startswith('1000:1000 '), owner(name, 'gw/rw.bin'))
    except Exception as e:
        ok(f'{label}: group-writable folder', False, f'{type(e).__name__}: {e}')
    finally:
        for account in ('gategw', 'gatetop', 'gategwrw'):
            run_script(name, '/scripts/deluser.sh', account)
        docker('exec', name, 'rm', '-rf', root + 'gw', check=False)


def password_check(label, name, ip):
    """Passwords the shell would split, glob or read as echo options."""
    first, second = '-e a b*c\\d"e\'f$g', '-n 1 * 2\\t $HOME "x\''
    try:
        r = run_script(name, '/scripts/adduser.sh', 'gatepw', first, 'pwtest', '0')
        ok(f'{label}: adduser.sh with special characters in the password', r.returncode == 0, r.stderr.strip()[-300:])
        reply = login_result(ip, 'gatepw', first)
        ok(f'{label}: login with that password', reply == 'ok', reply)
        r = run_script(name, '/scripts/moduser.sh', 'gatepw', second, 'pwtest', '1')
        ok(f'{label}: moduser.sh with special characters in the password', r.returncode == 0, r.stderr.strip()[-300:])
        reply = login_result(ip, 'gatepw', second)
        ok(f'{label}: login with the changed password', reply == 'ok', reply)
        ok(f'{label}: old password refused after moduser.sh', login_result(ip, 'gatepw', first) != 'ok')
    except Exception as e:
        ok(f'{label}: special-character passwords', False, f'{type(e).__name__}: {e}')
    finally:
        run_script(name, '/scripts/deluser.sh', 'gatepw')
        docker('exec', name, 'rm', '-rf', '/home/ftpusers/default/pwtest', check=False)


def restart_home_check(label, name, ip):
    """After a restart, using the users subuser_check left behind.

    subuser_check deleted gatero's folder shared/readonly and left gatefile,
    whose folder notafolder/sub cannot be created. The start must have
    re-created the first as 1000:1000 and started despite the second.
    """
    ok(f'{label}: start creates the missing read-only folder as 1000:1000',
       owner(name, 'shared/readonly') == '1000:1000 755', owner(name, 'shared/readonly'))
    read_only_session(label, ip, 'gatero', name, 'shared/readonly')
    ok(f'{label}: nothing owned by uid 1001', owned_by_1001(name) == [], ' '.join(owned_by_1001(name)))
    reply = login_result(ip, 'gatefile')
    ok(f'{label}: login whose folder cannot be created still refused with 421', reply.startswith('421'), reply)
    run_script(name, '/scripts/deluser.sh', 'gatefile')
    docker('exec', name, 'rm', '/home/ftpusers/default/notafolder')


def fixture(home):
    docker('run', '--rm', '--entrypoint', 'sh', '-v', f'{home}:/h', image, '-c',
           'mkdir -p /h/realdir && echo hello > /h/file.txt && echo inner > /h/realdir/inner.txt'
           ' && ln -s realdir /h/linkdir && ln -s file.txt /h/linkfile && chown -R 1000:1000 /h')


work = tempfile.mkdtemp(prefix='pureftpd-gate-')
try:
    env_path = os.path.join(work, 'env')
    with open(os.open(env_path, os.O_WRONLY | os.O_CREAT, 0o600), 'w') as env:
        env.write(f'FTP_USER={user}\nFTP_PASSWORD={password}\n')
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                    '-subj', '/CN=localhost', '-keyout', f'{work}/key.pem', '-out', f'{work}/cert.pem'],
                   capture_output=True, check=True, timeout=60)
    os.chmod(f'{work}/key.pem', 0o644)
    ip = create_network()
    docker('pull', '-q', baseline)

    # Fresh install of the new image, then a restart.
    home, pw = volume('home'), volume('pw')
    fixture(home)
    name = f'pureftpd-test-new-{suffix}'
    ok('fresh: server starts', start(image, name, home, pw, ip, work))
    check('fresh', ip, tls=False)
    check('fresh', ip, tls=True)
    log_check('fresh', name, ip)
    subuser_check('fresh', name, ip)
    group_writable_check('fresh', name, ip)
    password_check('fresh', name, ip)
    login_timeout_check('fresh', ip)
    timed_stop('stop', name, ip)
    docker('start', name)
    ok('restart: server starts', wait_ready(name, ip))
    check('restart', ip, tls=False)
    log_check('restart', name, ip)
    restart_home_check('restart', name, ip)
    docker('rm', '-f', name)

    # Update from the current release: same volumes, new container.
    home, pw = volume('uhome'), volume('upw')
    fixture(home)
    name = f'pureftpd-test-old-{suffix}'
    ok('baseline: server starts', start(baseline, name, home, pw, ip, work))
    try:
        f = connect(ip, False)
        f.nlst('/')
        f.quit()
        ok('baseline: login and PASV listing', True)
    except Exception as e:
        ok('baseline: login and PASV listing', False, f'{type(e).__name__}: {e}')
    # A read-only user that an image before 1.0.52-6 added and that has not
    # logged in yet: those images left its folder to -j. Added with pure-pw
    # directly, so the test does not depend on the baseline's scripts.
    r = run_script(name, '/bin/sh', '-c',
                   'printf "%s\\n%s\\n" "$1" "$1" | pure-pw useradd gatero -f /etc/pure-ftpd/passwd/pureftpd.passwd'
                   ' -m -d /home/ftpusers/default/shared/readonly -u 1001 -g 1000'
                   ' && pure-pw mkdb /etc/pure-ftpd/pureftpd.pdb -f /etc/pure-ftpd/passwd/pureftpd.passwd',
                   'sh', sub_password)
    ok('baseline: legacy read-only user added', r.returncode == 0, r.stderr.strip()[-300:])
    ok('baseline: its folder does not exist', owner(name, 'shared') == 'missing', owner(name, 'shared'))
    docker('rm', '-f', name)
    name = f'pureftpd-test-upd-{suffix}'
    ok('update: server starts on the baseline volumes', start(image, name, home, pw, ip, work))
    check('update', ip, tls=False)
    log_check('update', name, ip)
    ok('update: start creates the read-only folder and its parent as 1000:1000',
       owner(name, 'shared') == '1000:1000 755' and owner(name, 'shared/readonly') == '1000:1000 755',
       owner(name, 'shared') + ', ' + owner(name, 'shared/readonly'))
    read_only_session('update', ip, 'gatero', name, 'shared/readonly')
    ok('update: nothing owned by uid 1001', owned_by_1001(name) == [], ' '.join(owned_by_1001(name)))
except Exception as e:
    ok('test harness', False, f'{type(e).__name__}: {e}')
finally:
    for c in containers:
        docker('rm', '-f', c, check=False)
    for v in volumes:
        docker('volume', 'rm', '-f', v, check=False)
    docker('network', 'rm', net, check=False)
    shutil.rmtree(work, ignore_errors=True)

if failures:
    raise SystemExit(f'FAIL image tests: {len(failures)} failed')
print('PASS image tests', flush=True)
