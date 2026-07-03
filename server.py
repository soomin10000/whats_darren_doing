#!/usr/bin/env python3
"""What's Darren Doing? — Bosch dishwasher monitor."""
import json
import os
import socket
import ssl
import threading
import time
from base64 import urlsafe_b64decode
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import websocket

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE, 'config.json')

_state = {
    'operation_state': None,
    'door_state': None,
    'program_phase': None,
    'program': None,
    'remaining_seconds': None,
    'progress': None,
    'error': None,
    'connected': False,
    'last_updated': None,
}
_lock = threading.Lock()

# UID → (state_key, {value_int: label}) or (state_key, None) for raw values
_UID_MAP = {
    '552': ('operation_state', {
        '0': 'Inactive', '1': 'Ready', '2': 'DelayedStart', '3': 'Run',
        '4': 'Pause', '5': 'ActionRequired', '6': 'Finished', '7': 'Error', '8': 'Aborting',
    }),
    '527': ('door_state', {'0': 'Open', '1': 'Closed'}),
    '4096': ('program_phase', {
        '0': 'None', '1': 'PreRinse', '2': 'MainWash', '3': 'FinalRinse', '4': 'Drying',
    }),
    '542': ('progress', None),
    '544': ('remaining_seconds', None),
    '256': ('program', {
        '8195': 'Auto', '8196': 'Eco', '8192': 'Intensive 70°', '8213': 'Quick 60°',
        '8215': 'Machine Care', '8202': 'Night Wash', '8200': 'Pre-Rinse',
        '8199': 'Quick 45°', '8218': 'Mixed Load', '8222': 'Quick Dry', '8212': 'Super 60°',
    }),
}


def load_config():
    with open(CONFIG_FILE) as f:
        return json.load(f)


def make_ssl_ctx(psk_bytes):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    ctx.set_ciphers('PSK')
    ctx.set_psk_client_callback(lambda hint: (b'HCCOM_Local_App', psk_bytes))
    return ctx


class DarrenWatcher:
    def __init__(self, host, psk_bytes):
        self.host = host
        self.psk_bytes = psk_bytes
        self.session_id = None
        self.tx_msg_id = 0
        self.ws = None

    def _send(self, msg):
        self.ws.send(json.dumps(msg, separators=(',', ':')))

    def _get(self, resource, version=1, action='GET', data=None):
        msg = {
            'sID': self.session_id,
            'msgID': self.tx_msg_id,
            'resource': resource,
            'version': version,
            'action': action,
        }
        if data is not None:
            msg['data'] = data if isinstance(data, list) else [data]
        self._send(msg)
        self.tx_msg_id += 1

    def _reply(self, msg, data):
        self._send({
            'sID': msg['sID'],
            'msgID': msg['msgID'],
            'resource': msg['resource'],
            'version': msg['version'],
            'action': 'RESPONSE',
            'data': [data],
        })

    def _parse(self, data):
        updates = {}
        for item in data:
            uid = str(item.get('uid', ''))
            value = item.get('value')
            if value is None or uid not in _UID_MAP:
                continue
            field, val_map = _UID_MAP[uid]
            if val_map is not None:
                updates[field] = val_map.get(str(value))
            else:
                updates[field] = value
        return updates

    def _on_open(self, ws):
        with _lock:
            _state['connected'] = True
            _state['error'] = None

    def _on_close(self, ws, code, msg):
        with _lock:
            _state['connected'] = False

    def _on_error(self, ws, err):
        with _lock:
            _state['error'] = str(err)
            _state['connected'] = False

    def _on_message(self, ws, buf):
        try:
            msg = json.loads(buf)
        except Exception as e:
            print(f'WebSocket message parse error: {e}', flush=True)
            return

        resource = msg.get('resource', '')
        action = msg.get('action', '')

        if action == 'POST' and resource == '/ei/initialValues':
            self.session_id = msg['sID']
            self.tx_msg_id = msg['data'][0]['edMsgID']
            version = msg.get('version', 1)
            self._reply(msg, {
                'deviceType': 2 if version == 1 else 'Application',
                'deviceName': 'darren-monitor',
                'deviceID': '0badcafe',
            })
            threading.Thread(target=self._handshake, daemon=True).start()

        elif action in ('RESPONSE', 'NOTIFY'):
            if resource == '/ci/services':
                self._get('/ei/deviceReady', version=2, action='NOTIFY')
                self._get('/ro/allMandatoryValues')

            elif resource in ('/ro/allMandatoryValues', '/ro/values'):
                updates = self._parse(msg.get('data', []))
                if updates:
                    with _lock:
                        _state.update(updates)
                        _state['last_updated'] = time.time()
                        _state['error'] = None

    def _handshake(self):
        self._get('/ci/services')

    def run(self):
        ctx = make_ssl_ctx(self.psk_bytes)
        raw = socket.create_connection((self.host, 443), timeout=10)
        raw.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        tls = ctx.wrap_socket(raw)

        self.ws = websocket.WebSocketApp(
            f'wss://{self.host}:443/homeconnect',
            socket=tls,
            on_open=self._on_open,
            on_message=self._on_message,
            on_close=self._on_close,
            on_error=self._on_error,
        )
        self.ws.run_forever(ping_interval=120, ping_timeout=10)


def watch_darren():
    cfg = load_config()
    host = cfg['host']
    psk_bytes = urlsafe_b64decode(cfg['key'] + '=' * (-len(cfg['key']) % 4))

    while True:
        try:
            DarrenWatcher(host, psk_bytes).run()
        except Exception as exc:
            with _lock:
                _state['error'] = str(exc)
                _state['connected'] = False
        time.sleep(5)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print(fmt % args)

    def do_GET(self):
        if self.path in ('/', '/index.html'):
            self._serve('index.html', 'text/html; charset=utf-8')
        elif self.path == '/api/status':
            with _lock:
                body = json.dumps(_state).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', len(body))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)

    def _serve(self, name, ct):
        try:
            with open(os.path.join(BASE, name), 'rb') as f:
                body = f.read()
            self.send_response(200)
            self.send_header('Content-Type', ct)
            self.send_header('Content-Length', len(body))
            self.end_headers()
            self.wfile.write(body)
        except FileNotFoundError:
            self.send_error(404)


if __name__ == '__main__':
    cfg = load_config()
    port = cfg.get('server_port', 8193)
    threading.Thread(target=watch_darren, daemon=True).start()
    srv = ThreadingHTTPServer(('0.0.0.0', port), Handler)
    print(f"What's Darren Doing? running on http://0.0.0.0:{port}")
    srv.serve_forever()
