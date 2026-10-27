"""Exercise the actual bounded TLS protocol without requiring VMware."""
import hashlib
import json
import os
from pathlib import Path
import pwd
import ssl
import subprocess

import pytest

from cyber_agent_flow_eval import guest_agent
from cyber_agent_flow_eval.fusion import FusionGuestAgent
from cyber_agent_flow_eval.fusion_transfer import endpoint, transfer_host


def request(channel, path, direction, limit=4*1024**2, **kwargs):
    return dict(op='network_transfer', path=str(path), direction=direction, limit=limit,
                export_user=pwd.getpwuid(os.getuid()).pw_name,
                **{k: channel[k] for k in ('host', 'port', 'certificate', 'token')}, **kwargs)


def test_real_tls_roundtrip_and_progress(tmp_path):
    content = os.urandom(2*1024**2+7)
    identity = dict(size=len(content), sha256=hashlib.sha256(content).hexdigest())
    destination = tmp_path/'guest-file'
    progress = []
    with endpoint('127.0.0.1', 'upload', limit=len(content), content=content,
                  progress=lambda *args: progress.append(args)) as channel:
        assert guest_agent.dispatch(request(channel, destination, 'upload', **identity)) == identity
    assert destination.read_bytes() == content
    assert progress[-1] == (len(content), len(content), 'fusion-tls')
    assert not list(tmp_path.glob('.caf-fusion-upload-*'))
    with endpoint('127.0.0.1', 'download', limit=len(content)) as channel:
        assert guest_agent.dispatch(request(channel, destination, 'download')) == identity
        assert channel['state']['identity'] == identity
        assert channel['received'].read_bytes() == content


def test_bad_checksum_never_publishes_upload(tmp_path):
    content = b'corrupted'
    destination = tmp_path/'absent'
    with endpoint('127.0.0.1', 'upload', limit=100, content=content) as channel:
        with pytest.raises(ValueError, match='checksum mismatch'):
            guest_agent.dispatch(request(channel, destination, 'upload', size=len(content), sha256='0'*64))
    assert not destination.exists()
    assert not list(tmp_path.glob('.caf-fusion-upload-*'))


def test_upload_does_not_overwrite_or_follow_symlink(tmp_path):
    existing = tmp_path/'existing'
    existing.write_bytes(b'keep')
    symlink = tmp_path/'link'
    symlink.symlink_to(existing)
    for destination in (existing, symlink):
        with endpoint('127.0.0.1', 'upload', limit=100, content=b'replace') as channel:
            with pytest.raises(ValueError, match='destination'):
                guest_agent.dispatch(request(channel, destination, 'upload', size=7, sha256=hashlib.sha256(b'replace').hexdigest()))
    assert existing.read_bytes() == b'keep'


def test_download_is_bounded_and_rejects_symlink(tmp_path):
    source = tmp_path/'source'
    source.write_bytes(b'evidence')
    with endpoint('127.0.0.1', 'download', limit=1) as channel:
        with pytest.raises(ValueError, match='bounded regular'):
            guest_agent.dispatch(request(channel, source, 'download', limit=1))
        assert channel['state']['identity'] is None
    link = tmp_path/'symlink'
    link.symlink_to(source)
    with endpoint('127.0.0.1', 'download', limit=100) as channel:
        with pytest.raises(OSError):
            guest_agent.dispatch(request(channel, link, 'download'))


def test_wrong_token_is_rejected_and_no_file_created(tmp_path):
    with endpoint('127.0.0.1', 'upload', limit=100, content=b'test') as channel:
        data = request(channel, tmp_path/'absent', 'upload', size=4, sha256=hashlib.sha256(b'test').hexdigest())
        data['token'] = '0'*64
        with pytest.raises(ValueError, match='Unexpected network upload response'):
            guest_agent.dispatch(data)
    assert list(tmp_path.iterdir()) == []


def test_certificate_is_pinned(tmp_path):
    with endpoint('127.0.0.1', 'upload', limit=1, content=b'a') as channel:
        with endpoint('127.0.0.1', 'upload', limit=1, content=b'a') as other:
            data = request(channel, tmp_path/'absent', 'upload', size=1, sha256=hashlib.sha256(b'a').hexdigest())
            data['certificate'] = other['certificate']
            with pytest.raises(ssl.SSLCertVerificationError):
                guest_agent.dispatch(data)
    assert not (tmp_path/'absent').exists()


def test_discovery_uses_only_attached_existing_virtual_adapter(tmp_path, monkeypatch):
    vmx = tmp_path/'test.vmx'
    networking = tmp_path/'networking'
    vmx.write_text('ethernet0.present = "TRUE"\nethernet0.connectionType = "nat"\n')
    networking.write_text('answer VNET_8_VIRTUAL_ADAPTER yes\nanswer VNET_8_HOSTONLY_SUBNET 192.168.20.0\nanswer VNET_8_HOSTONLY_NETMASK 255.255.255.0\n')
    monkeypatch.setattr('cyber_agent_flow_eval.fusion_transfer.subprocess.run', lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout='bridge102: flags=UP\n inet 192.168.20.1 netmask 0xffffff00\n'))
    assert transfer_host({'vmx':str(vmx)}, networking) == '192.168.20.1'
    networking.write_text(networking.read_text().replace('yes', 'no'))
    assert transfer_host({'vmx':str(vmx)}, networking) is None
    assert transfer_host({'vmx':str(vmx), 'transfer_host':False}, networking) is None
    assert transfer_host({'vmx':str(vmx), 'transfer_host':'192.168.20.1'}, networking) == '192.168.20.1'


def test_unavailable_network_is_cached_before_native_fallback(tmp_path, monkeypatch):
    vmx = tmp_path/'test.vmx'; vmx.touch()
    inventory = tmp_path/'inventory.json'
    inventory.write_text(json.dumps(dict(version=1,vms={'9403':dict(vmx=str(vmx),username='test',password='secret',transfer_host='192.168.20.1')})))
    inventory.chmod(0o600)
    agent = FusionGuestAgent(dict(type='fusion',inventory_file=str(inventory),max_transfer_bytes=100,command_timeout=5))
    calls=[]
    monkeypatch.setattr(agent, 'call', lambda *args, **kwargs: calls.append(args) or {'unavailable':True})
    # Use a loopback listener for the simulated guest; discovery remains configured.
    monkeypatch.setattr('cyber_agent_flow_eval.fusion.endpoint', lambda host, *args, **kwargs: endpoint('127.0.0.1', *args, **kwargs))
    assert agent._network_transfer(9403, '/tmp/test', content=b'test') is None
    assert agent._network_transfer(9403, '/tmp/test', content=b'test') is None
    assert len(calls) == 1


def test_endpoint_closes_listener_on_failure():
    import socket
    port = None
    with pytest.raises(RuntimeError):
        with endpoint('127.0.0.1', 'upload', limit=4, content=b'test') as channel:
            port = channel['port']
            raise RuntimeError('abort')
    with socket.socket() as connection:
        assert connection.connect_ex(('127.0.0.1', port)) != 0
