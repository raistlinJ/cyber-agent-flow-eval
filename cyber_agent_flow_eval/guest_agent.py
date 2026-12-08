"""Small stdlib-only RPC helper executed inside Linux guests through QEMU GA.

This module never receives task verifiers. It is sent as Python source, not
installed as a persistent guest daemon. Commands are argv arrays, never a shell.
"""
import ast
import base64
from contextlib import contextmanager
import fcntl
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import sys
import tempfile
import zipfile


OUTPUT_FILES = {'result.json', 'messages.json', 'checkpoint.json', 'events.jsonl', 'worker.log'}
INPUT_FILES = {
    'cyber_agent_flow_eval/__init__.py',
    'cyber_agent_flow_eval/worker.py',
    'cyber_agent_flow_eval/execution_service.py',
    'cyber_agent_flow_eval/engine.py',
    'cyber_agent_flow_eval/storage.py',
    'attempt/input.json',
    'attempt/catalog.json',
}
CONTROL_DIR = Path('/run/cyber-agent-flow-eval')
MAINTENANCE_LOCK = Path('/run/caf-application-maintenance.lock')
MAINTENANCE_PENDING = Path('/var/lib/caf-application-maintenance.pending')
RPC_INPUT_LIMIT = 1024 * 1024
NATIVE_UPLOAD_MARKER = 'caf-native-upload-v1'
NETWORK_TRANSFER_MARKER = 'caf-fusion-network-transfer-v1'
# Host startup checks this contract before it dispatches work to a VM. Helpers
# are sent from the host; no persistent guest-side evaluator install is needed.
SUPPORTED_OPERATIONS = frozenset({
    'hint_request', 'hint_reply', 'probe', 'mkdir', 'write', 'commit_upload', 'network_transfer',
    'unpack_inputs', 'stat', 'read',
    'unlink', 'start', 'preflight', 'status', 'stop', 'pack', 'hook',
    'route_targets',
})


def transcript_chunk(directory, offset):
    """Small optional observation; raw bytes preserve split JSON/UTF-8 records."""
    if type(offset) is not int or offset < 0:
        raise ValueError('Invalid transcript cursor')
    path = Path(directory) / 'events.jsonl'
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {'offset': 0, 'next_offset': 0, 'size': 0, 'content': ''}
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('Transcript must be a regular file')
        if offset > info.st_size:
            offset = 0
        stream.seek(offset)
        content = stream.read(12 * 1024)
        return {'offset': offset, 'next_offset': offset + len(content),
                'size': info.st_size, 'content': base64.b64encode(content).decode()}


def command(argv, timeout=20, allow_failure=False):
    result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    if result.returncode and not allow_failure:
        raise ValueError(f'Guest command failed ({result.returncode}): {result.stderr[-2000:]}')
    return result.stdout


def file_identity(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(65536), b''):
            h.update(chunk)
    return {'size': path.stat().st_size, 'sha256': h.hexdigest()}


def network_transfer(data):
    """A one-shot, certificate-pinned bulk transfer bootstrapped through Tools."""
    import http.client
    import ssl
    import socket
    host = str(ipaddress.IPv4Address(data['host']))
    port, limit = data['port'], data['limit']
    direction, token = data['direction'], data['token']
    if (type(port) is not int or not 1 <= port <= 65535
            or type(limit) is not int or limit < 0
            or direction not in {'upload', 'download'}
            or not re.fullmatch(r'[0-9a-f]{64}', token)):
        raise ValueError('Invalid Fusion network transfer')
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    # The certificate arrives over the authenticated guest RPC and is pinned
    # below before any HTTP data moves. An ephemeral cert can be a few seconds
    # newer than a VM clock, so CA-style date validation is inappropriate.
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    connection = http.client.HTTPSConnection(host, port, context=context, timeout=2)
    try:
        try:
            connection.connect()
        except ssl.SSLError:
            raise  # A certificate failure must never trigger a downgrade.
        except (OSError, socket.timeout):
            return {'unavailable': True}
        try:
            expected_cert = ssl.PEM_cert_to_DER_cert(data['certificate'])
            actual_cert = connection.sock.getpeercert(binary_form=True)
        except (TypeError, ValueError):
            raise ssl.SSLCertVerificationError('Invalid pinned Fusion certificate') from None
        if not actual_cert or not hmac.compare_digest(actual_cert, expected_cert):
            raise ssl.SSLCertVerificationError('Fusion certificate pin mismatch')
        connection.sock.settimeout(data.get('transfer_timeout', 30))
        path = Path(data['path'])
        digest, size = hashlib.sha256(), 0
        if direction == 'upload':
            expected = {'size': data['size'], 'sha256': data['sha256']}
            if (type(expected['size']) is not int or not 0 <= expected['size'] <= limit
                    or not re.fullmatch(r'[0-9a-f]{64}', expected['sha256'])
                    or path.exists() or path.is_symlink() or not path.parent.is_dir()):
                raise ValueError('Invalid network upload destination or identity')
            connection.request('GET', '/'+token)
            response = connection.getresponse()
            if response.status != 200 or response.getheader('Content-Length') != str(expected['size']):
                raise ValueError('Unexpected network upload response')
            fd, staging = tempfile.mkstemp(prefix='.caf-fusion-upload-', dir=path.parent)
            staging = Path(staging)
            try:
                with os.fdopen(fd, 'wb') as stream:
                    while block := response.read(min(1024*1024, expected['size']-size+1)):
                        size += len(block)
                        if size > expected['size']:
                            raise ValueError('Network upload exceeds expected size')
                        digest.update(block)
                        stream.write(block)
                    stream.flush()
                    user = pwd.getpwnam(data['export_user'])
                    os.fchown(stream.fileno(), user.pw_uid, user.pw_gid)
                    os.fchmod(stream.fileno(), 0o644)
                identity = {'size': size, 'sha256': digest.hexdigest()}
                if identity != expected:
                    raise ValueError('Network upload checksum mismatch')
                # Exclusive publication avoids overwriting a destination created
                # during transfer. Staging is on the same filesystem.
                os.link(staging, path)
                return identity
            finally:
                staging.unlink(missing_ok=True)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                raise ValueError('Download requires a bounded regular file')
            connection.putrequest('POST', '/'+token)
            connection.putheader('Content-Length', str(info.st_size))
            connection.endheaders()
            while size < info.st_size:
                block = stream.read(min(1024*1024, info.st_size-size))
                if not block:
                    raise ValueError('Guest file changed during transfer')
                digest.update(block)
                connection.send(block)
                size += len(block)
            if stream.read(1) or os.fstat(stream.fileno()).st_size != info.st_size:
                raise ValueError('Guest file changed during transfer')
            response = connection.getresponse()
            if response.status != 200 or response.read(3) != b'OK':
                raise ValueError('Network download was not acknowledged')
        return {'size': size, 'sha256': digest.hexdigest()}
    finally:
        connection.close()


def service_status(unit):
    output = command(['systemctl', 'show', unit, '--property=LoadState,ActiveState,SubState,Result,ExecMainStatus'],
                     allow_failure=True)
    result = dict(line.split('=', 1) for line in output.splitlines() if '=' in line)
    if not result.get('LoadState') or not result.get('ActiveState'):
        raise ValueError('Cannot inspect guest systemd service state')
    return result


@contextmanager
def service_control(data):
    # QGA operations can outlive a disconnected host command. Serialize start
    # and stop, with a cancellation tombstone so a delayed start cannot revive
    # a trial after the host has already confirmed its stop.
    CONTROL_DIR.mkdir(mode=0o700, exist_ok=True)
    path = CONTROL_DIR / (data['unit'] + '.control')
    with path.open('a+') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield stream


def _dispatch(data):
    op = data['op']
    if op == 'root_mcp_preflight':
        user = data.get('user')
        policy = data.get('network_policy')
        timeout = data.get('tool_timeout')
        if (not isinstance(user, str) or not re.fullmatch(r'[a-z_][a-z0-9_-]{0,31}', user)
                or not isinstance(policy, dict) or set(policy) != {'allow', 'disallow'}
                or any(not isinstance(policy[key], list) or len(policy[key]) > 64 or
                       any(not isinstance(item, str) or len(item) > 253 for item in policy[key])
                       for key in ('allow', 'disallow'))
                or type(timeout) is not int or not 1 <= timeout <= 3600):
            raise ValueError('Invalid fixed root MCP preflight request')
        account = pwd.getpwnam(user)
        environment = {
            'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
            'HOME': account.pw_dir, 'USER': user, 'LOGNAME': user,
            'MCP_CURRENT_RUN_ID': 'preflight',
            'MCP_NETWORK_POLICY': json.dumps(policy, separators=(',', ':')),
            'MCP_TOOL_TIMEOUT': str(timeout),
            'CAF_EVAL_GENERATED_TOOLS': '[]',
        }
        try:
            result = subprocess.run(
                ['/usr/bin/sudo', '-n', '/usr/local/sbin/caf-root-mcp', '--preflight'],
                capture_output=True, text=True, timeout=30, env=environment,
                user=account.pw_uid, group=account.pw_gid, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError('Root MCP launcher preflight could not run') from exc
        if result.returncode or len(result.stdout) > 4096:
            raise ValueError('Root MCP launcher preflight failed')
        try:
            receipt = json.loads(result.stdout)
        except ValueError as exc:
            raise ValueError('Root MCP launcher returned an invalid preflight receipt') from exc
        if receipt.get('status') != 'ready' or receipt.get('uid') != 0 or receipt.get('selected_generated_tools') != 0:
            raise ValueError('Root MCP launcher did not attest root native-tool access')
        return {'status': 'ready', 'uid': 0, 'selected_generated_tools': 0,
                'launcher': '/usr/local/sbin/caf-root-mcp'}
    if op == 'hint_request':
        path = Path(data['path']) / 'hint-request.json'
        if not path.exists():
            return None
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError('Hint request must be a regular file')
            content = stream.read(4001)
        if len(content) > 4000:
            raise ValueError('Hint request too large')
        return json.loads(content)
    if op == 'hint_reply':
        root = Path(data['path'])
        # Atomic root-owned reply; only released assistance reaches the worker.
        fd, temporary = tempfile.mkstemp(prefix='.hint-', dir=root)
        try:
            with os.fdopen(fd, 'w') as stream:
                json.dump(data['response'], stream)
            os.chmod(temporary, 0o644)
            os.replace(temporary, root / 'hint-response.json')
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return {'ok': True}
    if op == 'probe':
        root = Path(data['engine']['path'])
        for name in ('mcp_client.py', 'mcp_kali.py', 'session_logger.py'):
            if not (root / name).is_file():
                raise ValueError(f'Missing CAF file: {name}')
        launcher = data['engine'].get('mcp_server_command')
        if launcher:
            executable = Path(launcher[0])
            if not executable.is_file() or not os.access(executable, os.X_OK):
                raise ValueError('Configured MCP launcher executable is unavailable on the participant VM')
            for argument in launcher[1:]:
                if argument.startswith('/') and argument.endswith('.py') and not Path(argument).is_file():
                    raise ValueError('Configured MCP launcher Python module is unavailable on the participant VM')
        try:
            tree = ast.parse((root / 'mcp_client.py').read_text())
            session = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'MCPSession')
            init = next(n for n in session.body if isinstance(n, ast.FunctionDef) and n.name == '__init__')
        except (SyntaxError, StopIteration) as exc:
            raise ValueError(f'Cannot find a compatible MCPSession in guest engine.path={root}; '
                             'check the configured cyber-agent-flow checkout inside the participant VM') from exc
        missing = {'allowed_tools', 'guidance_text', 'reveal_network_policy'} - {a.arg for a in [*init.args.args, *init.args.kwonlyargs]}
        if missing:
            raise ValueError(f'CAF engine lacks evaluation controls at guest engine.path={root}: '
                             f'MCPSession.__init__ is missing {", ".join(sorted(missing))}. '
                             'Update this cyber-agent-flow checkout inside the participant VM, or correct engine.path '
                             'and engine.python in the host runtime config. Updating the host orchestrator/evaluator '
                             'does not update the guest engine.')
        files = [*root.glob('*.py'), *root.glob('requirements*.txt')]
        source = {str(p.relative_to(root)): p.read_text() for p in sorted(files)}
        runtime_script = '''import sys, json
from importlib.metadata import version, PackageNotFoundError
packages = {}
for name in ['mcp', 'ollama', 'requests', 'PyYAML', 'psutil']:
    try: packages[name] = version(name)
    except PackageNotFoundError: packages[name] = None
print(json.dumps({'python': sys.version, 'executable': sys.executable, 'dependencies': packages}))
'''
        runtime = json.loads(command([data['engine']['python'], '-c', runtime_script]))
        if (root / '.git').exists():
            git_args = ['git', '-c', 'safe.directory=' + str(root), '-c', 'core.fsmonitor=false', '-C', str(root)]
            runtime['engine_revision'] = command([*git_args, 'rev-parse', 'HEAD']).strip()
            runtime['engine_modified'] = bool(command([*git_args, 'status', '--porcelain', '--untracked-files=no']).strip())
        if data.get('user'):
            pwd.getpwnam(data['user'])
        systemd = command(['systemctl', 'show', '--property=Version', '--value']).strip()
        match = re.search(r'\d+', systemd)
        if not match or int(match.group()) < 250:
            raise ValueError('Guest systemd 250+ is required for cgroup lifetime tracking')
        return {'engine': hashlib.sha256(json.dumps(source, sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
                'runtime': runtime}
    if op == 'mkdir':
        path = Path(data['path'])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.parent.chmod(0o755)
        path.mkdir(mode=0o755)  # Exclusive UUID workspace, never reuse a previous trial.
        path.chmod(0o755)
        attempt = path / 'attempt'
        attempt.mkdir(mode=0o700)
        user = pwd.getpwnam(data['user'])
        os.chown(attempt, user.pw_uid, user.pw_gid)
        (path / 'cyber_agent_flow_eval').mkdir()
        (path / 'cyber_agent_flow_eval').chmod(0o755)
        return {}
    if op == 'write':
        path = Path(data['path'])
        payload = base64.b64decode(data['content'], validate=True)
        mode = 'xb' if data['offset'] == 0 else 'r+b'
        with path.open(mode) as stream:
            stream.seek(data['offset'])
            stream.write(payload)
        path.chmod(0o644)
        if 'size' in data or 'sha256' in data:
            if (type(data.get('size')) is not int or data['size'] < 0
                    or not re.fullmatch(r'[0-9a-f]{64}', data.get('sha256', ''))):
                raise ValueError('Invalid final upload identity')
            result = file_identity(path)
            if result != {'size': data['size'], 'sha256': data['sha256']}:
                raise ValueError('Guest upload checksum mismatch')
            return result
        return {}
    if op == 'commit_upload':
        source = Path(data['source'])
        path = Path(data['path'])
        user = pwd.getpwnam(data['export_user'])
        expected = {'size': data.get('size'), 'sha256': data.get('sha256')}
        if (type(expected['size']) is not int or expected['size'] < 0
                or not re.fullmatch(r'[0-9a-f]{64}', expected['sha256'] or '')
                or not str(source).startswith('/tmp/caf-fusion-upload-')
                or source.is_symlink() or not source.is_file()
                or source.stat().st_uid != user.pw_uid
                or path.exists() or path.is_symlink() or not path.parent.is_dir()):
            raise ValueError('Invalid native upload staging file')
        # /tmp may be tmpfs while the trial workspace lives under /var. Copy
        # into an exclusive file on the destination filesystem before atomic
        # publication; a direct rename would fail with EXDEV in that layout.
        source_fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        staging = None
        try:
            with os.fdopen(source_fd, 'rb') as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != user.pw_uid:
                    raise ValueError('Invalid native upload staging file')
                fd, temporary = tempfile.mkstemp(prefix='.caf-fusion-commit-', dir=path.parent)
                staging = Path(temporary)
                total, digest = 0, hashlib.sha256()
                with os.fdopen(fd, 'wb') as target:
                    while block := stream.read(min(65536, expected['size'] - total + 1)):
                        total += len(block)
                        if total > expected['size']:
                            raise ValueError('Native upload exceeds expected size')
                        digest.update(block)
                        target.write(block)
                    if {'size': total, 'sha256': digest.hexdigest()} != expected:
                        raise ValueError('Native upload checksum mismatch')
                    target.flush()
                    os.fchown(target.fileno(), user.pw_uid, user.pw_gid)
                    os.fchmod(target.fileno(), 0o644)
            # Both paths are on the destination filesystem. Exclusive linking
            # also prevents overwriting a file created during verification.
            os.link(staging, path)
            source.unlink()
            return expected
        finally:
            if staging is not None:
                staging.unlink(missing_ok=True)
    if op == 'unpack_inputs':
        archive = Path(data['path'])
        root = Path(data['destination'])
        if (archive.is_symlink() or not archive.is_file() or not root.is_dir()
                or archive.parent != root or archive.stat().st_size > data['limit']):
            raise ValueError('Invalid trial input archive')
        created = []
        try:
            with zipfile.ZipFile(archive) as bundle:
                entries = bundle.infolist()
                names = [entry.filename for entry in entries]
                if (len(entries) != len(INPUT_FILES) or set(names) != INPUT_FILES
                        or len(names) != len(set(names))
                        or any(entry.is_dir() or (entry.external_attr >> 16) & 0o170000 == stat.S_IFLNK
                               for entry in entries)
                        or sum(entry.file_size for entry in entries) > data['limit']):
                    raise ValueError('Trial input archive has unexpected members')
                for entry in entries:
                    target = root / entry.filename
                    if (target.exists() or target.is_symlink()
                            or not target.resolve().is_relative_to(root.resolve())):
                        raise ValueError('Trial input archive would overwrite or escape its workspace')
                for entry in entries:
                    target = root / entry.filename
                    with target.open('xb') as stream:
                        stream.write(bundle.read(entry))
                    target.chmod(0o644)
                    created.append(target)
            return {'files': len(created), 'bytes': sum(path.stat().st_size for path in created)}
        except BaseException:
            for path in created:
                path.unlink(missing_ok=True)
            raise
    if op == 'stat':
        path = Path(data['path'])
        if not path.is_file() or path.is_symlink():
            raise ValueError('Transfer requires a regular file')
        if path.stat().st_size > data['limit']:
            raise ValueError('File exceeds max_transfer_bytes')
        if data.get('export_user'):
            user = pwd.getpwnam(data['export_user'])
            fd, exported = tempfile.mkstemp(prefix='caf-fusion-export-')
            try:
                # Root-owned worker output must be copied to an owner-only
                # snapshot that the VMware Tools guest login can read.
                total, digest = 0, hashlib.sha256()
                source_fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(source_fd,'rb') as source, os.fdopen(fd,'wb') as target:
                    fd = None
                    if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                        raise ValueError('Transfer requires a regular file')
                    while block := source.read(65536):
                        total += len(block)
                        if total > data['limit']:
                            raise ValueError('File exceeds max_transfer_bytes')
                        digest.update(block)
                        target.write(block)
                    target.flush()
                    os.fchown(target.fileno(),user.pw_uid,user.pw_gid)
                return {'size':total,'sha256':digest.hexdigest(),'transfer_path':exported}
            except BaseException:
                if fd is not None: os.close(fd)
                Path(exported).unlink(missing_ok=True)
                raise
        return file_identity(path)
    if op == 'read':
        with Path(data['path']).open('rb') as stream:
            stream.seek(data['offset'])
            return {'content': base64.b64encode(stream.read(data['length'])).decode()}
    if op == 'unlink':
        Path(data['path']).unlink(missing_ok=True)
        return {}
    if op == 'start':
        user = pwd.getpwnam(data['user'])
        attempt = Path(data['path']) / 'attempt'
        for name in ('input.json', 'catalog.json'):
            os.chown(attempt / name, user.pw_uid, user.pw_gid)
            os.chmod(attempt / name, 0o600)
        # systemd owns the entire tool process tree even if the host disconnects.
        argv = ['systemd-run', '--quiet', '--unit=' + data['unit'],
                '--property=Type=exec', '--property=ExitType=cgroup', '--property=RemainAfterExit=yes',
                '--property=RuntimeMaxSec=' + (str(data['seconds']) if data['seconds'] else 'infinity'),
                '--property=TimeoutStopSec=5', '--property=KillMode=control-group',
                '--property=User=' + data['user'],
                '--property=WorkingDirectory=' + data['engine']['path'],
                '--property=StandardOutput=append:' + str(attempt / 'worker.log'),
                '--property=StandardError=append:' + str(attempt / 'worker.log'),
                '--setenv=HOME=' + user.pw_dir,
                '--setenv=CAF_RUN_BASE_DIR=' + str(attempt),
                '--setenv=CAF_TOOLS_CONFIG_PATH=' + str(attempt / 'catalog.json')]
        if data.get('environment_file'):
            argv.append('--property=EnvironmentFile=' + data['environment_file'])
        # Escape systemd specifiers in caller-controlled property/env values.
        argv = [v.replace('%', '%%') for v in argv]
        argv += ['--', data['engine']['python'], str(Path(data['path']) / 'cyber_agent_flow_eval/worker.py'), str(attempt)]
        with service_control(data) as control:
            control.seek(0)
            if control.read():
                raise ValueError('Guest trial was cancelled before service start')
            command(argv)
        return {}
    if op == 'preflight':
        units = data.get('units', [])
        if not isinstance(units, list) or len(units) > 128 or any(not isinstance(unit, str) or not re.fullmatch(r'caf-(?:eval(?:-hook)?|orchestrator)-[a-f0-9]+', unit) for unit in units):
            raise ValueError('Invalid recorded cleanup units')
        stopped = []
        for unit in units:
            state = _dispatch({'op':'stop', 'unit':unit})
            stopped.append({'unit':unit, 'state':state.get('ActiveState')})
        output = command(['systemctl', 'list-units', '--all', '--plain', '--no-legend', '--no-pager',
                          'caf-eval-*', 'caf-orchestrator-*'])
        remaining = []
        for line in output.splitlines():
            fields = line.split()
            if len(fields) >= 4 and fields[0].startswith(('caf-eval-', 'caf-orchestrator-')) and fields[2] not in ('inactive', 'failed'):
                remaining.append({'unit':fields[0], 'active':fields[2], 'sub':fields[3]})
        if remaining:
            raise ValueError('VM has active CAF services not confirmed stopped: ' + json.dumps(remaining))
        return {'ready':True, 'stopped':stopped}
    if op == 'route_targets':
        values = data.get('networks')
        if not isinstance(values, list) or len(values) > 256:
            raise ValueError('Target networks must be a bounded list')
        networks = []
        for value in values:
            if value == '*':
                continue
            try:
                network = ipaddress.ip_network(value, strict=False)
            except (TypeError, ValueError):
                raise ValueError(f'Invalid target network: {value}') from None
            if (network.version != 4 or network.prefixlen == 0 or network.is_loopback
                    or network.is_link_local or network.is_multicast or network.is_unspecified):
                continue
            text = str(network)
            if text not in networks:
                networks.append(text)
        if not networks:
            return {'changed': [], 'gateway': None, 'interface': None}
        defaults = json.loads(command(['ip', '-j', '-4', 'route', 'show', 'default']))
        candidates = [route for route in defaults
                      if isinstance(route, dict) and route.get('gateway') and route.get('dev')]
        if not candidates:
            raise ValueError('Participant has no routed IPv4 default for the HITL gateway')
        # Provisioners deliberately give the isolated HITL default the highest
        # metric (normally 2000). The ordinary uplink, when retained for
        # bootstrap or LLM access, has a lower metric and must not carry lab
        # target traffic.
        route = max(candidates, key=lambda item: int(item.get('metric', 0)))
        gateway, interface = route['gateway'], route['dev']
        ipaddress.IPv4Address(gateway)
        if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,15}', interface):
            raise ValueError('Invalid HITL interface name')
        changed = []
        for network in networks:
            current = json.loads(command(['ip', '-j', '-4', 'route', 'show', 'exact', network], allow_failure=True) or '[]')
            if any(item.get('dev') == interface and item.get('gateway') == gateway for item in current):
                continue
            command(['ip', '-4', 'route', 'replace', network, 'via', gateway, 'dev', interface,
                     'metric', str(int(route.get('metric', 2000)))])
            resolved = json.loads(command(['ip', '-j', '-4', 'route', 'get', str(ipaddress.ip_network(network).network_address + 1)]))
            if not resolved or resolved[0].get('dev') != interface or resolved[0].get('gateway') != gateway:
                raise ValueError(f'Target route did not resolve through HITL: {network}')
            changed.append(network)
        return {'changed': changed, 'gateway': gateway, 'interface': interface, 'networks': networks}
    if op == 'status':
        result = service_status(data['unit'])
        if data.get('transcript_path'):
            try:
                result['transcript'] = transcript_chunk(data['transcript_path'], data.get('transcript_offset', 0))
            except (OSError, ValueError) as exc:
                result['transcript'] = {'error': type(exc).__name__}
        return result
    if op == 'stop':
        with service_control(data) as control:
            control.write('cancelled\n')
            control.flush()
            os.fsync(control.fileno())
            status = service_status(data['unit'])
            if status['LoadState'] != 'not-found':
                command(['systemctl', 'stop', data['unit']], timeout=15)
                status = service_status(data['unit'])
            if status.get('ActiveState') not in {'inactive', 'failed'}:
                raise ValueError(f'Guest service is not stopped: {status}')
        return status
    if op == 'pack':
        root = Path(data['path'])
        files = []
        for path in root.rglob('*'):
            relative = path.relative_to(root).as_posix()
            selected = relative in OUTPUT_FILES or (path.parts[len(root.parts)] in {'model_calls', 'runs'})
            if data.get('live'):
                selected = relative in {'events.jsonl', 'messages.json'} or (relative.startswith('runs/') and ('/tool_calls/' in relative or '/artifacts/' in relative or relative.endswith(('/messages.json', '/transcript.md'))))
            if not selected or path.is_dir():
                continue
            if path.is_symlink() or not stat.S_ISREG(path.stat().st_mode) or not path.resolve().is_relative_to(root.resolve()):
                raise ValueError('Guest output must contain only regular files within the trial')
            files.append(path)
        if sum(p.stat().st_size for p in files) > data['limit']:
            raise ValueError('Guest output exceeds max_transfer_bytes')
        fd, archive = tempfile.mkstemp(prefix='caf-eval-output-', suffix='.zip')
        os.close(fd)
        with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as bundle:
            for path in files:
                bundle.write(path, path.relative_to(root).as_posix())
        return {'path': archive}
    if op == 'hook':
        # Keep potentially large hook output out of QGA's captured-output buffer.
        if data.get('log_path'):
            path = data['log_path']
            with open(path, 'x'):
                pass
        else:
            fd, path = tempfile.mkstemp(prefix='caf-eval-hook-', suffix='.log')
            os.close(fd)
        argv = ['systemd-run', '--quiet', '--unit=' + data['unit'],
                '--property=Type=exec', '--property=ExitType=cgroup', '--property=RemainAfterExit=yes',
                '--property=RuntimeMaxSec=' + str(data['seconds']),
                '--property=TimeoutStopSec=5', '--property=KillMode=control-group',
                '--property=StandardOutput=append:' + path,
                '--property=StandardError=append:' + path]
        for key, prop in [('user', 'User'), ('cwd', 'WorkingDirectory'), ('environment_file', 'EnvironmentFile')]:
            if data.get(key):
                argv.append('--property=' + prop + '=' + data[key].replace('%', '%%'))
        if data.get('user'):
            argv.append('--setenv=HOME=' + pwd.getpwnam(data['user']).pw_dir)
        argv.extend(['--', *data['argv']])
        with service_control(data) as control:
            control.seek(0)
            if control.read():
                raise ValueError('Guest hook was cancelled before service start')
            command(argv)
        import time
        deadline = time.monotonic() + data['seconds'] + 15
        while time.monotonic() < deadline:
            status = service_status(data['unit'])
            if status.get('SubState') in {'exited', 'failed', 'dead'}:
                code = int(status.get('ExecMainStatus', 1)) if status.get('Result') == 'success' else 1
                return {'exitcode': code, 'log_path': path}
            time.sleep(0.2)
        raise ValueError('Guest hook exceeded its deadline')
    raise ValueError(f'Unknown guest operation: {op}')


def dispatch(data):
    # Serialize launches with offline application maintenance, including after a
    # host disconnect. Existing units are checked by the maintenance helper.
    if data.get('op') == 'network_transfer':
        return network_transfer(data)
    if data.get('op') not in ('start', 'hook'):
        return _dispatch(data)
    with MAINTENANCE_LOCK.open('a') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Application maintenance is active; retry after it completes') from None
        if MAINTENANCE_PENDING.exists():
            raise ValueError('Application maintenance needs recovery before experiment launch')
        return _dispatch(data)


if __name__ == '__main__':
    try:
        # Upload requests arrive on stdin to avoid OS argument-size limits.
        request = sys.argv[1] if len(sys.argv) > 1 else sys.stdin.read(RPC_INPUT_LIMIT + 1)
        if len(request.encode()) > RPC_INPUT_LIMIT:
            raise ValueError('Guest RPC exceeds input limit')
        print(json.dumps(dispatch(json.loads(request))))
    except Exception as exc:
        print(json.dumps({'error': f'{type(exc).__name__}: {exc}'}))
        sys.exit(1)
