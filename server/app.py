#!/usr/bin/env python3
"""Nanotronics Purchasing: small API for saved bills and logins (Python standard library only).

Bills (need a login):
  GET  .../api/bills  -> {"rev": N, "bills": [...]}
  PUT  .../api/bills  body {"rev": N, "bills": [...], "force": false}
       -> 200 {"rev": N+1}  or  409 {"rev": current, "bills": [...]} when rev is stale

Login:
  GET  .../api/me                      -> who is logged in, or whether the first account must be made
  POST .../api/setup   {code, username, email, password}   first account only (code is in SETUP-CODE.txt)
  POST .../api/login   {username, password}
  POST .../api/logout
  POST .../api/forgot  {name}           username or email: mails a reset link to the account's email
  POST .../api/reset   {token, password}
  POST .../api/password {old, new}      change your own password
Admin:
  GET/POST .../api/admin/users          list / add users;  POST .../api/admin/users/delete {username}
  GET/POST .../api/admin/mail           mail (SMTP) settings for the reset mails; POST .../api/admin/mail/test

Everything is kept in the state folder (default /var/lib/image-to-excel): bills.json, users.json,
sessions.json, mail.json. Nothing secret is in the code or on GitHub.
nginx forwards any URL ending in /image-to-excel/api/... to this server.
"""
import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import smtplib
import socket
import ssl
import tempfile
import threading
import time
from email.message import EmailMessage
from email.utils import formataddr
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

MAX_BODY = 50 * 1024 * 1024  # 50 MB
LOCK = threading.Lock()
DATA_FILE = '/var/lib/image-to-excel/bills.json'
STATIC_DIR = None  # only for local testing
COOKIE = 'ite_session'
SESSION_DAYS = 30
OTP_MINUTES = 10
PBKDF2_ROUNDS = 240000
FAILS = {}    # username -> [count, first_fail_time]  (5 wrong passwords = 10 minutes locked)
CLEAR_OTP = {}  # username -> OTP for "Delete all"
FORGOT = {}   # username -> [times of reset mails]    (3 per hour)


def state_dir():
    return os.path.dirname(DATA_FILE)


def path(name):
    return os.path.join(state_dir(), name)


def read_json(name, default):
    try:
        with open(path(name), encoding='utf-8') as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def write_json(name, obj):
    os.makedirs(state_dir(), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=state_dir(), suffix='.tmp')
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path(name))


def read_state():
    d = read_json(os.path.basename(DATA_FILE), None)
    if d is None:
        return {'rev': 0, 'bills': []}
    return {'rev': int(d.get('rev', 0)), 'bills': list(d.get('bills', []))}


def write_state(state):
    folder = state_dir()
    os.makedirs(folder, exist_ok=True)
    # keep a few daily backups, so an accidental "Clear all" can be undone by hand
    if os.path.exists(DATA_FILE):
        backup = os.path.join(folder, 'backup-' + time.strftime('%Y-%m-%d') + '.json')
        if not os.path.exists(backup):
            shutil.copy2(DATA_FILE, backup)
            old = sorted(p for p in os.listdir(folder) if p.startswith('backup-'))
            for p in old[:-14]:
                os.remove(os.path.join(folder, p))
    write_json(os.path.basename(DATA_FILE), state)


# ---------- users and passwords ----------
def hash_pw(pw, salt=None):
    salt = salt or secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac('sha256', pw.encode('utf-8'), bytes.fromhex(salt), PBKDF2_ROUNDS).hex()
    return 'pbkdf2$%d$%s$%s' % (PBKDF2_ROUNDS, salt, h)


def check_pw(pw, stored):
    try:
        _, rounds, salt, h = stored.split('$')
        got = hashlib.pbkdf2_hmac('sha256', pw.encode('utf-8'), bytes.fromhex(salt), int(rounds)).hex()
        return hmac.compare_digest(got, h)
    except Exception:  # noqa: BLE001
        return False


def users():
    return read_json('users.json', {'users': [], 'resets': {}})


def find_user(db, name):
    name = (name or '').strip().lower()
    for u in db['users']:
        if u['username'].lower() == name or u['email'].lower() == name:
            return u
    return None


def sha(t):
    return hashlib.sha256(t.encode('utf-8')).hexdigest()


def good_pw(pw):
    return isinstance(pw, str) and len(pw) >= 8


def good_name(n):
    return isinstance(n, str) and re.fullmatch(r'[A-Za-z0-9._-]{3,32}', n or '') is not None


def good_email(e):
    return isinstance(e, str) and re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', e or '') is not None


def setup_code():
    """First start with no account: a one-time code in SETUP-CODE.txt (only someone on the VPS can read it)."""
    if users()['users']:
        if os.path.exists(path('SETUP-CODE.txt')):
            os.remove(path('SETUP-CODE.txt'))
        return None
    try:
        with open(path('SETUP-CODE.txt'), encoding='utf-8') as f:
            return f.read().strip()
    except FileNotFoundError:
        code = '%06d' % secrets.randbelow(1000000)
        os.makedirs(state_dir(), exist_ok=True)
        with open(path('SETUP-CODE.txt'), 'w', encoding='utf-8') as f:
            f.write(code + '\n')
        print('Nanotronics Purchasing: no login account yet. Setup code: %s (also in %s)' % (code, path('SETUP-CODE.txt')), flush=True)
        return code


# ---------- sessions ----------
def new_session(username):
    tok = secrets.token_urlsafe(32)
    s = read_json('sessions.json', {})
    now = time.time()
    s = {k: v for k, v in s.items() if v['exp'] > now}
    s[sha(tok)] = {'user': username, 'exp': now + SESSION_DAYS * 86400}
    write_json('sessions.json', s)
    return tok


def drop_sessions(username=None, tok=None):
    s = read_json('sessions.json', {})
    if tok:
        s.pop(sha(tok), None)
    if username:
        s = {k: v for k, v in s.items() if v['user'] != username}
    write_json('sessions.json', s)


# ---------- mail ----------
def send_mail(to, subject, text):
    if os.environ.get('ITE_MAIL_LOG'):  # local testing only: write the mail to a file instead of sending it
        with open(os.environ['ITE_MAIL_LOG'], 'a', encoding='utf-8') as f:
            f.write('TO: %s\nSUBJECT: %s\n%s\n' % (to, subject, text))
        return
    m = read_json('mail.json', {})
    if not (m.get('host') and m.get('user') and m.get('password')):
        raise RuntimeError('mail is not set up')
    msg = EmailMessage()
    msg['From'] = m.get('from') or formataddr(('Nanotronics Purchasing', m['user']))
    msg['To'] = to
    msg['Subject'] = subject
    msg.set_content(text)
    first = int(m.get('port') or 587)
    errors = []
    # some VPS networks block one port or break IPv6: try the saved port, then the other Gmail port, IPv4 first
    for port in [first] + [p for p in (587, 465) if p != first]:
        for v4 in (True, False):
            try:
                _send_once(m, port, v4, msg)
                if port != first:
                    m['port'] = port
                    write_json('mail.json', m)
                return
            except smtplib.SMTPAuthenticationError as e:
                raise RuntimeError('Gmail said the address or App password is wrong (%s)' % e.smtp_code) from e
            except Exception as e:  # noqa: BLE001
                errors.append('port %d%s: %s' % (port, ' IPv4' if v4 else '', e))
    raise RuntimeError('; '.join(errors))


def _send_once(m, port, v4, msg):
    ctx = ssl.create_default_context()
    host = m['host']

    def sock(self, h, p, timeout):
        if not v4:
            return socket.create_connection((h, p), timeout)
        ip = socket.getaddrinfo(h, p, socket.AF_INET, socket.SOCK_STREAM)[0][4]
        return socket.create_connection(ip, timeout)

    if port == 465:
        class C(smtplib.SMTP_SSL):
            def _get_socket(self, h, p, timeout):
                return ctx.wrap_socket(sock(self, h, p, timeout), server_hostname=host)
        with C(host, port, context=ctx, timeout=20) as s:
            s.login(m['user'], m['password'])
            s.send_message(msg)
    else:
        class C(smtplib.SMTP):
            def _get_socket(self, h, p, timeout):
                return sock(self, h, p, timeout)
        with C(host, port, timeout=20) as s:
            s.starttls(context=ctx)
            s.login(m['user'], m['password'])
            s.send_message(msg)


def mail_ready():
    if os.environ.get('ITE_MAIL_LOG'):
        return True
    m = read_json('mail.json', {})
    return bool(m.get('host') and m.get('user') and m.get('password'))


class Handler(BaseHTTPRequestHandler):
    server_version = 'ImageToExcelAPI/2'

    def send_json(self, code, obj, cookie=None):
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        if cookie is not None:
            if cookie:
                self.send_header('Set-Cookie', '%s=%s; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=%d' % (COOKIE, cookie, SESSION_DAYS * 86400))
            else:
                self.send_header('Set-Cookie', '%s=; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=0' % COOKIE)
        self.end_headers()
        self.wfile.write(body)

    def route(self):
        p = self.path.split('?')[0].rstrip('/')
        i = p.find('/api/')
        return p[i + 4:] if i >= 0 else None  # "/bills", "/login", ...

    def token(self):
        for part in (self.headers.get('Cookie') or '').split(';'):
            k, _, v = part.strip().partition('=')
            if k == COOKIE and v:
                return v
        return None

    def me(self):
        tok = self.token()
        if not tok:
            return None
        s = read_json('sessions.json', {}).get(sha(tok))
        if not s or s['exp'] < time.time():
            return None
        return find_user(users(), s['user'])

    def body(self):
        if 'application/json' not in (self.headers.get('Content-Type') or ''):
            raise ValueError('send JSON')  # also stops plain cross-site form posts
        n = int(self.headers.get('Content-Length') or 0)
        if n <= 0 or n > MAX_BODY:
            raise ValueError('body missing or too large')
        d = json.loads(self.rfile.read(n).decode('utf-8'))
        if not isinstance(d, dict):
            raise ValueError('bad body')
        return d

    def do_GET(self):
        r = self.route()
        if r == '/health':
            return self.send_json(200, {'ok': True})
        if r == '/me':
            with LOCK:
                u = self.me()
                if u:
                    return self.send_json(200, {'user': u['username'], 'email': u['email'], 'admin': bool(u.get('admin')), 'mailReady': mail_ready()})
                return self.send_json(200, {'user': None, 'needSetup': setup_code() is not None})
        if r is not None:
            with LOCK:
                u = self.me()
                if not u:
                    return self.send_json(401, {'error': 'login needed'})
                if r == '/bills':
                    return self.send_json(200, read_state())
                if r == '/admin/users' and u.get('admin'):
                    return self.send_json(200, {'users': [{'username': x['username'], 'email': x['email'], 'admin': bool(x.get('admin'))} for x in users()['users']]})
                if r == '/admin/mail' and u.get('admin'):
                    m = read_json('mail.json', {})
                    return self.send_json(200, {'host': m.get('host', 'smtp.gmail.com'), 'port': m.get('port', 587), 'user': m.get('user', ''),
                                                'from': m.get('from', ''), 'baseUrl': m.get('baseUrl', 'https://deauto.in/image-to-excel/'), 'passwordSet': bool(m.get('password'))})
            return self.send_json(404, {'error': 'not found'})
        if STATIC_DIR:  # local testing only
            data = open(os.path.join(STATIC_DIR, 'index.html'), 'rb').read()
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            return self.wfile.write(data)
        self.send_json(404, {'error': 'not found'})

    def do_PUT(self):
        if self.route() != '/bills':
            return self.send_json(404, {'error': 'not found'})
        try:
            req = self.body()
            bills = req['bills']
            if not isinstance(bills, list):
                raise ValueError('bills must be a list')
        except Exception as e:  # noqa: BLE001
            return self.send_json(400, {'error': 'bad request: %s' % e})
        with LOCK:
            if not self.me():
                return self.send_json(401, {'error': 'login needed'})
            cur = read_state()
            if not req.get('force') and int(req.get('rev', -1)) != cur['rev']:
                return self.send_json(409, cur)
            new = {'rev': cur['rev'] + 1, 'bills': bills}
            write_state(new)
        self.send_json(200, {'rev': new['rev']})

    def do_POST(self):
        r = self.route()
        try:
            d = self.body()
        except Exception as e:  # noqa: BLE001
            return self.send_json(400, {'error': str(e)})
        with LOCK:
            return self.post(r, d)

    def post(self, r, d):
        db = users()
        if r == '/setup':
            code = setup_code()
            if code is None:
                return self.send_json(400, {'error': 'An account already exists. Please log in.'})
            if not hmac.compare_digest(str(d.get('code', '')).strip(), code):
                time.sleep(1)
                return self.send_json(403, {'error': 'Wrong setup code.'})
            if not good_name(d.get('username')) or not good_email(d.get('email')) or not good_pw(d.get('password')):
                return self.send_json(400, {'error': 'Username 3-32 letters/numbers, a real email, and a password of 8 or more characters.'})
            db['users'].append({'username': d['username'], 'email': d['email'].strip(), 'hash': hash_pw(d['password']), 'admin': True})
            write_json('users.json', db)
            setup_code()  # removes the code file
            return self.send_json(200, {'ok': True, 'user': d['username']}, cookie=new_session(d['username']))
        if r == '/login':
            name = str(d.get('username', '')).strip().lower()
            f = FAILS.get(name)
            if f and f[0] >= 5 and time.time() - f[1] < 600:
                return self.send_json(429, {'error': 'Too many wrong passwords. Try again in 10 minutes, or use Forgot password.'})
            u = find_user(db, name)
            if not u or not check_pw(str(d.get('password', '')), u['hash']):
                if not f or time.time() - f[1] >= 600:
                    f = FAILS[name] = [0, time.time()]
                f[0] += 1
                time.sleep(1)
                return self.send_json(401, {'error': 'Wrong username or password.'})
            FAILS.pop(name, None)
            return self.send_json(200, {'ok': True, 'user': u['username']}, cookie=new_session(u['username']))
        if r == '/logout':
            tok = self.token()
            if tok:
                drop_sessions(tok=tok)
            return self.send_json(200, {'ok': True}, cookie='')
        if r == '/forgot':  # step 1: email -> a 6-digit OTP goes to that account's email
            same = {'ok': True, 'message': 'If that email has an account, a 6-digit OTP was sent to it. It works for %d minutes.' % OTP_MINUTES}
            u = find_user(db, str(d.get('name', '')))
            if not u:
                time.sleep(1)
                return self.send_json(200, same)
            sent = [t for t in FORGOT.get(u['username'], []) if time.time() - t < 3600]
            if len(sent) >= 5:
                return self.send_json(429, {'error': 'Too many OTPs asked. Try again after an hour.'})
            otp = '%06d' % secrets.randbelow(1000000)
            now = time.time()
            db['otps'] = {k: v for k, v in db.get('otps', {}).items() if v['exp'] > now}
            db['otps'][u['username'].lower()] = {'hash': sha(otp), 'exp': now + OTP_MINUTES * 60, 'tries': 0}
            write_json('users.json', db)
            try:
                send_mail(u['email'], 'Nanotronics Purchasing OTP: %s' % otp,
                          'Hello %s,\n\nYour OTP to change the Nanotronics Purchasing password is:\n\n    %s\n\n'
                          'It works for %d minutes. If you did not ask for it, ignore this mail; your password stays the same.\n' % (u['username'], otp, OTP_MINUTES))
            except Exception as e:  # noqa: BLE001
                print('OTP mail failed: %s' % e, flush=True)
                return self.send_json(500, {'error': 'Could not send the OTP mail. The mail settings on the server need fixing.'})
            FORGOT[u['username']] = sent + [now]
            return self.send_json(200, same)
        if r in ('/otp', '/reset'):  # step 2: check the OTP; step 3: OTP + new password
            u = find_user(db, str(d.get('name', '')))
            o = db.get('otps', {}).get(u['username'].lower()) if u else None
            if not o or o['exp'] < time.time() or o['tries'] >= 5:
                time.sleep(1)
                return self.send_json(400, {'error': 'OTP expired or too many wrong tries. Ask for a new OTP.'})
            if not hmac.compare_digest(sha(str(d.get('otp', '')).strip()), o['hash']):
                o['tries'] += 1
                write_json('users.json', db)
                time.sleep(1)
                return self.send_json(400, {'error': 'Wrong OTP. %d tries left.' % (5 - o['tries'])})
            if r == '/otp':
                return self.send_json(200, {'ok': True})
            if not good_pw(d.get('password')):
                return self.send_json(400, {'error': 'Password must be 8 or more characters.'})
            del db['otps'][u['username'].lower()]
            u['hash'] = hash_pw(d['password'])
            write_json('users.json', db)
            drop_sessions(username=u['username'])  # log out everywhere
            FAILS.pop(u['username'].lower(), None)
            return self.send_json(200, {'ok': True})
        # ----- below: logged in only -----
        me = self.me()
        if not me:
            return self.send_json(401, {'error': 'login needed'})
        if r == '/password':
            if not check_pw(str(d.get('old', '')), me['hash']):
                time.sleep(1)
                return self.send_json(400, {'error': 'Old password is wrong.'})
            if not good_pw(d.get('new')):
                return self.send_json(400, {'error': 'New password must be 8 or more characters.'})
            u = find_user(db, me['username'])
            u['hash'] = hash_pw(d['new'])
            write_json('users.json', db)
            return self.send_json(200, {'ok': True})
        if r == '/clear/otp':  # "Delete all": OTP to the logged-in account's email
            sent = [t for t in FORGOT.get('clear:' + me['username'], []) if time.time() - t < 3600]
            if len(sent) >= 5:
                return self.send_json(429, {'error': 'Too many OTPs asked. Try again after an hour.'})
            otp = '%06d' % secrets.randbelow(1000000)
            CLEAR_OTP[me['username']] = {'hash': sha(otp), 'exp': time.time() + OTP_MINUTES * 60, 'tries': 0}
            try:
                send_mail(me['email'], 'Nanotronics Purchasing: OTP to delete all bills: %s' % otp,
                          'Hello %s,\n\nSomeone asked to DELETE ALL saved bills. The OTP is:\n\n    %s\n\n'
                          'It works for %d minutes. If it was not you, do not share it and change your password.\n' % (me['username'], otp, OTP_MINUTES))
            except Exception as e:  # noqa: BLE001
                print('clear OTP mail failed: %s' % e, flush=True)
                return self.send_json(500, {'error': 'Could not send the OTP mail.'})
            FORGOT['clear:' + me['username']] = sent + [time.time()]
            return self.send_json(200, {'ok': True, 'email': re.sub(r'^(.{2}).*(@.*)$', r'\1***\2', me['email'])})
        if r == '/clear':
            o = CLEAR_OTP.get(me['username'])
            if not o or o['exp'] < time.time() or o['tries'] >= 5:
                return self.send_json(400, {'error': 'OTP expired or too many wrong tries. Click Delete all again for a new OTP.'})
            if not hmac.compare_digest(sha(str(d.get('otp', '')).strip()), o['hash']):
                o['tries'] += 1
                time.sleep(1)
                return self.send_json(400, {'error': 'Wrong OTP. %d tries left.' % (5 - o['tries'])})
            CLEAR_OTP.pop(me['username'], None)
            cur = read_state()  # (post() already runs inside LOCK)
            if os.path.exists(DATA_FILE):  # keep a copy of what was deleted
                shutil.copy2(DATA_FILE, os.path.join(state_dir(), 'deleted-all-' + time.strftime('%Y-%m-%d-%H%M%S') + '.json'))
            new = {'rev': cur['rev'] + 1, 'bills': []}
            write_state(new)
            return self.send_json(200, {'ok': True, 'rev': new['rev'], 'deleted': len(cur['bills'])})
        if not me.get('admin'):
            return self.send_json(403, {'error': 'admin only'})
        if r == '/admin/users':
            if not good_name(d.get('username')) or not good_email(d.get('email')) or not good_pw(d.get('password')):
                return self.send_json(400, {'error': 'Username 3-32 letters/numbers, a real email, and a password of 8 or more characters.'})
            if find_user(db, d['username']) or find_user(db, d['email']):
                return self.send_json(400, {'error': 'That username or email is already used.'})
            db['users'].append({'username': d['username'], 'email': d['email'].strip(), 'hash': hash_pw(d['password']), 'admin': bool(d.get('admin'))})
            write_json('users.json', db)
            return self.send_json(200, {'ok': True})
        if r == '/admin/users/delete':
            u = find_user(db, str(d.get('username', '')))
            if not u or u['username'] == me['username']:
                return self.send_json(400, {'error': 'You can not remove yourself.' if u else 'No such user.'})
            db['users'].remove(u)
            write_json('users.json', db)
            drop_sessions(username=u['username'])
            return self.send_json(200, {'ok': True})
        if r == '/admin/mail':
            m = read_json('mail.json', {})
            for k in ('host', 'user', 'from', 'baseUrl'):
                if k in d:
                    m[k] = str(d[k]).strip()
            if 'port' in d:
                m['port'] = int(d['port'] or 587)
            if d.get('password'):
                m['password'] = str(d['password']).replace(' ', '')  # Gmail shows app passwords with spaces
            write_json('mail.json', m)
            return self.send_json(200, {'ok': True})
        if r == '/admin/mail/test':
            try:
                send_mail(me['email'], 'Nanotronics Purchasing: test mail', 'Mail settings work. Forgot password mails will be sent from this account.\n')
            except Exception as e:  # noqa: BLE001
                return self.send_json(400, {'error': 'Mail failed: %s' % e})
            return self.send_json(200, {'ok': True, 'message': 'Test mail sent to ' + me['email']})
        return self.send_json(404, {'error': 'not found'})

    def log_message(self, fmt, *args):
        pass  # keep the journal quiet


def set_mail():
    """One-time setup on the VPS: sudo python3 /opt/image-to-excel/app.py --set-mail"""
    import getpass
    print('Mail account that sends the OTP mails.')
    print('  Gmail address  -> needs a Gmail App password (myaccount.google.com/apppasswords).')
    print('  Your own domain mail (e.g. noreply@deauto.in on Hostinger) -> its normal mailbox password.')
    user = input('Sender email: ').strip()
    gmail = user.lower().endswith(('@gmail.com', '@googlemail.com'))
    host = 'smtp.gmail.com' if gmail else (input('SMTP server [smtp.hostinger.com]: ').strip() or 'smtp.hostinger.com')
    port = 587 if gmail else 465
    print('Nothing is shown while you type the password.')
    pw = getpass.getpass('Gmail App password (16 letters): ' if gmail else 'Mailbox password: ')
    if gmail:
        pw = pw.replace(' ', '')
    pw = pw.strip()
    if not good_email(user) or len(pw) < 6:
        print('Not saved: give a real email address and its password.')
        return 1
    m = read_json('mail.json', {})
    m.update({'host': host, 'port': port, 'user': user, 'password': pw})
    write_json('mail.json', m)
    st = os.stat(state_dir())
    try:
        os.chown(path('mail.json'), st.st_uid, st.st_gid)  # the web service runs as the folder's owner
    except OSError:
        pass
    to = next((u['email'] for u in users()['users'] if u.get('admin')), user)
    try:
        send_mail(to, 'Nanotronics Purchasing: mail works', 'This test mail shows that password-change mails can be sent.\n')
        print('Saved. A test mail was sent to %s - check the inbox (and Spam).' % to)
    except Exception as e:  # noqa: BLE001
        print('Saved, but the test mail failed: %s' % e)
        print('Check the address and password, then run this command again.')
        return 1
    return 0


def main():
    global DATA_FILE, STATIC_DIR
    ap = argparse.ArgumentParser()
    ap.add_argument('--host', default='127.0.0.1')
    ap.add_argument('--port', type=int, default=8085)
    ap.add_argument('--data', default=DATA_FILE)
    ap.add_argument('--static', default=None, help='serve index.html from this folder (testing only)')
    ap.add_argument('--set-mail', action='store_true', help='ask for the Gmail address and app password used to send mails, then exit')
    a = ap.parse_args()
    DATA_FILE, STATIC_DIR = a.data, a.static
    if a.set_mail:
        return set_mail()
    setup_code()
    ThreadingHTTPServer((a.host, a.port), Handler).serve_forever()


if __name__ == '__main__':
    raise SystemExit(main())
