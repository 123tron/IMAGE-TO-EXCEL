#!/usr/bin/env python3
"""Image to Excel: tiny storage API for saved bills (Python standard library only).

GET  .../api/bills  -> {"rev": N, "bills": [...]}
PUT  .../api/bills  body {"rev": N, "bills": [...], "force": false}
     -> 200 {"rev": N+1}  or  409 {"rev": current, "bills": [...]} when rev is stale

Data is kept in one JSON file (default /var/lib/image-to-excel/bills.json).
nginx forwards any URL ending in /image-to-excel/api/... to this server.
"""
import argparse
import json
import os
import shutil
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

MAX_BODY = 50 * 1024 * 1024  # 50 MB
LOCK = threading.Lock()
DATA_FILE = '/var/lib/image-to-excel/bills.json'
STATIC_DIR = None  # only for local testing


def read_state():
    try:
        with open(DATA_FILE, encoding='utf-8') as f:
            d = json.load(f)
        return {'rev': int(d.get('rev', 0)), 'bills': list(d.get('bills', []))}
    except FileNotFoundError:
        return {'rev': 0, 'bills': []}


def write_state(state):
    folder = os.path.dirname(DATA_FILE)
    os.makedirs(folder, exist_ok=True)
    # keep a few daily backups, so an accidental "Clear all" can be undone by hand
    if os.path.exists(DATA_FILE):
        backup = os.path.join(folder, 'backup-' + time.strftime('%Y-%m-%d') + '.json')
        if not os.path.exists(backup):
            shutil.copy2(DATA_FILE, backup)
            old = sorted(p for p in os.listdir(folder) if p.startswith('backup-'))
            for p in old[:-14]:
                os.remove(os.path.join(folder, p))
    fd, tmp = tempfile.mkstemp(dir=folder, suffix='.tmp')
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, DATA_FILE)


class Handler(BaseHTTPRequestHandler):
    server_version = 'ImageToExcelAPI/1'

    def send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def is_api(self):
        return self.path.split('?')[0].rstrip('/').endswith('/api/bills')

    def do_GET(self):
        if self.is_api():
            with LOCK:
                return self.send_json(200, read_state())
        if self.path.split('?')[0].rstrip('/').endswith('/api/health'):
            return self.send_json(200, {'ok': True})
        if STATIC_DIR:  # local testing only
            p = os.path.join(STATIC_DIR, 'index.html')
            data = open(p, 'rb').read()
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            return self.wfile.write(data)
        self.send_json(404, {'error': 'not found'})

    def do_PUT(self):
        if not self.is_api():
            return self.send_json(404, {'error': 'not found'})
        n = int(self.headers.get('Content-Length') or 0)
        if n <= 0 or n > MAX_BODY:
            return self.send_json(413, {'error': 'body missing or too large'})
        try:
            req = json.loads(self.rfile.read(n).decode('utf-8'))
            bills = req['bills']
            if not isinstance(bills, list):
                raise ValueError('bills must be a list')
        except Exception as e:  # noqa: BLE001
            return self.send_json(400, {'error': 'bad request: %s' % e})
        with LOCK:
            cur = read_state()
            if not req.get('force') and int(req.get('rev', -1)) != cur['rev']:
                return self.send_json(409, cur)
            new = {'rev': cur['rev'] + 1, 'bills': bills}
            write_state(new)
        self.send_json(200, {'rev': new['rev']})

    def log_message(self, fmt, *args):
        pass  # keep the journal quiet


def main():
    global DATA_FILE, STATIC_DIR
    ap = argparse.ArgumentParser()
    ap.add_argument('--host', default='127.0.0.1')
    ap.add_argument('--port', type=int, default=8085)
    ap.add_argument('--data', default=DATA_FILE)
    ap.add_argument('--static', default=None, help='serve index.html from this folder (testing only)')
    a = ap.parse_args()
    DATA_FILE, STATIC_DIR = a.data, a.static
    ThreadingHTTPServer((a.host, a.port), Handler).serve_forever()


if __name__ == '__main__':
    main()
