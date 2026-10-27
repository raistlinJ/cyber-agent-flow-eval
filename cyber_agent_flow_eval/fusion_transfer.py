"""Short-lived TLS bulk transfers over an existing Fusion virtual adapter.

vmrun remains the authenticated control channel. Only random single-use endpoints
are served, on a VMware host adapter, with a certificate passed through that
channel. No persistent guest service, shared folder, or routing change is needed.
"""
from contextlib import contextmanager
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
from pathlib import Path
import re
import secrets
import socket
import ssl
import subprocess
import tempfile
import threading

BLOCK = 1024 * 1024
MIN_NETWORK_BYTES = 1024 * 1024
NETWORK_MARKER = 'caf-fusion-network-transfer-v1'


def transfer_host(row, networking=Path('/Library/Preferences/VMware Fusion/networking')):
    """Discover an attached VMware adapter, with an optional inventory override."""
    override = row.get('transfer_host')
    if override is False:
        return None
    if override is not None:
        address = ipaddress.IPv4Address(override)
        if address.is_unspecified or address.is_multicast or address.is_loopback:
            raise ValueError('Fusion transfer_host must identify a VMware host adapter')
        return str(address)
    try:
        vmx = dict(re.findall(r'^\s*([\w.]+)\s*=\s*"([^"]*)"', Path(row['vmx']).read_text(), re.M))
        options = dict(re.findall(r'^answer\s+(\S+)\s+(\S+)', networking.read_text(), re.M))
        interfaces = subprocess.run(['/sbin/ifconfig'], capture_output=True, text=True,
                                    check=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    local = set(re.findall(r'\binet\s+(\d+\.\d+\.\d+\.\d+)\b', interfaces))
    adapters = []
    for key, value in vmx.items():
        if not key.endswith('.connectionType') or vmx.get(key.rsplit('.', 1)[0]+'.present', '').lower() != 'true':
            continue
        if value == 'nat':
            adapters.insert(0, '8')
        elif value in ('custom', 'hostonly'):
            vnet = vmx.get(key.rsplit('.', 1)[0]+'.vnet', 'vmnet1' if value == 'hostonly' else '')
            if re.fullmatch(r'vmnet\d+', vnet):
                adapters.append(vnet[5:])
    for adapter in adapters:
        prefix = 'VNET_' + adapter + '_'
        if options.get(prefix+'VIRTUAL_ADAPTER', '').lower() != 'yes':
            continue
        try:
            network = ipaddress.IPv4Network(options[prefix+'HOSTONLY_SUBNET']+'/'+options[prefix+'HOSTONLY_NETMASK'])
            host = str(network.network_address + 1)
        except (KeyError, ValueError):
            continue
        if host in local:
            return host
    return None


class TransferUnavailable(Exception):
    """No listener was created; falling back cannot repeat a guest write."""


@contextmanager
def endpoint(host, direction, *, limit, content=None, progress=None, timeout=30):
    """Serve one bounded file; pin this ephemeral certificate in the guest."""
    token = secrets.token_hex(32)
    with tempfile.TemporaryDirectory(prefix='caf-fusion-tls-') as folder:
        root = Path(folder)
        cert, key, received = root/'cert.pem', root/'key.pem', root/'received'
        try:
            subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt',
                            'ec_paramgen_curve:P-256', '-nodes', '-keyout', str(key),
                            '-out', str(cert), '-days', '1', '-subj', '/CN=caf-fusion-transfer',
                            '-addext', 'subjectAltName=IP:'+host],
                           check=True, capture_output=True, timeout=10)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(cert, key)
        except (OSError, subprocess.SubprocessError, ssl.SSLError) as exc:
            raise TransferUnavailable('Cannot prepare temporary TLS credentials') from exc
        state = {'identity': None}
        claim = threading.Lock()
        connections, connections_lock = set(), threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                self.request.settimeout(min(5, timeout))
                self.request = context.wrap_socket(self.request, server_side=True, do_handshake_on_connect=False)
                with connections_lock:
                    connections.add(self.request)
                self.request.do_handshake()
                self.request.settimeout(timeout)
                super().setup()

            def finish(self):
                try:
                    super().finish()
                finally:
                    with connections_lock:
                        connections.discard(self.request)

            def log_message(self, *args):
                pass  # Never log the single-use URL/token.

            def handle_file(self, method):
                if not hmac.compare_digest(self.path, '/'+token):
                    self.send_error(404)
                    return
                expected_method = 'GET' if direction == 'upload' else 'POST'
                if method != expected_method or not claim.acquire(blocking=False):
                    self.send_error(409)
                    return
                # Keep the claim until teardown: a failed transfer is not replayed.
                if method == 'GET':
                    self.send_response(200)
                    self.send_header('Content-Length', str(len(content)))
                    self.end_headers()
                    for offset in range(0, len(content), BLOCK):
                        block = content[offset:offset+BLOCK]
                        self.wfile.write(block)
                        if progress:
                            progress(offset+len(block), len(content), 'fusion-tls')
                    return
                length = self.headers.get_all('Content-Length', [])
                if len(length) != 1 or not length[0].isdigit() or int(length[0]) > limit or self.headers.get('Transfer-Encoding'):
                    self.send_error(400)
                    return
                total, size, digest = int(length[0]), 0, hashlib.sha256()
                with received.open('xb') as stream:
                    while size < total:
                        block = self.rfile.read(min(BLOCK, total-size))
                        if not block:
                            self.send_error(400)
                            return
                        stream.write(block)
                        digest.update(block)
                        size += len(block)
                        if progress:
                            progress(size, total, 'fusion-tls')
                state['identity'] = {'size': size, 'sha256': digest.hexdigest()}
                self.send_response(200)
                self.send_header('Content-Length', '2')
                self.end_headers()
                self.wfile.write(b'OK')

            def do_GET(self):
                self.handle_file('GET')

            def do_POST(self):
                self.handle_file('POST')

        class Server(ThreadingHTTPServer):
            daemon_threads = False
            block_on_close = True

        try:
            server = Server((host, 0), Handler)
        except OSError as exc:
            raise TransferUnavailable('VMware host adapter unavailable') from exc
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        thread.start()
        try:
            yield dict(host=host, port=server.server_port, certificate=cert.read_text(),
                       token=token, received=received, state=state)
        finally:
            server.shutdown()
            with connections_lock:
                for connection in connections:
                    try:
                        connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    connection.close()
            server.server_close()
            thread.join(timeout=5)
