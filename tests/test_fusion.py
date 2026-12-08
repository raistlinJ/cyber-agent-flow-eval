import json
from pathlib import Path
import subprocess
import pytest
from cyber_agent_flow_eval import backends
from cyber_agent_flow_eval.fusion import FusionGuestAgent, FusionBackend, inventory, vm_lock_path
from cyber_agent_flow_eval.proxmox import GuestAgent


@pytest.fixture
def config(tmp_path):
    vmx=tmp_path/'Participant VM.vmx';vmx.touch()
    path=tmp_path/'inventory.json';path.write_text(json.dumps(dict(version=1,vms={'9403':dict(vmx=str(vmx),username='participant',password='secret-test')})));path.chmod(0o600)
    return backends.resolve_backend(dict(type='fusion',participant_vmid=9403,user='participant',inventory_file=str(path)))


def test_fusion_factory_and_host_lock(config):
    assert isinstance(GuestAgent(config), FusionGuestAgent)
    backend=backends.create_backend(dict(backend=config,engine={},execution={'network_policy':{'allow':[]}}))
    assert isinstance(backend,FusionBackend)
    assert vm_lock_path(config,9403).is_relative_to(Path.home())
    assert vm_lock_path(config,9403) != vm_lock_path(dict(type='proxmox'),9403)


def test_fusion_rpc_launches_once_and_collects_atomic_reply(config,monkeypatch):
    agent=GuestAgent(config);calls=[];polls=0
    def run(vmid,op,*args,**kwargs):
        nonlocal polls
        calls.append((op,args))
        if op=='fileExistsInGuest':
            polls+=1
            return 'The file does not exist.' if polls==1 else 'The file exists.'
        if op=='copyFileFromGuestToHost':
            Path(args[1]).write_text(json.dumps({'exitcode':0,'out-data':'{"ready":true}'}))
        if op=='copyFileFromHostToGuest' and str(args[0]).endswith('rpc.py'):
            compile(Path(args[0]).read_text(),'rpc.py','exec')
        return ''
    monkeypatch.setattr(agent,'_run',run)
    monkeypatch.setattr('cyber_agent_flow_eval.fusion.time.sleep',lambda _:None)
    assert agent.call(9403,'preflight',units=[])=={'ready':True}
    launches=[args for op,args in calls if op=='runProgramInGuest' and '-noWait' in args]
    assert len(launches)==1
    assert any(op=='deleteDirectoryInGuest' for op,args in calls)


def test_fusion_credentials_never_appear_in_timeout_errors(config,monkeypatch):
    def timeout(argv,**kwargs):raise subprocess.TimeoutExpired(argv,1)
    monkeypatch.setattr('cyber_agent_flow_eval.fusion.subprocess.run',timeout)
    with pytest.raises(ValueError,match='Fusion') as error:GuestAgent(config)._run(9403,'checkToolsState')
    assert 'secret-test' not in str(error.value)


def test_fusion_retries_empty_error_guest_upload_once(config, monkeypatch):
    calls=[]
    def run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1 if len(calls)==1 else 0, '', '')
    monkeypatch.setattr('cyber_agent_flow_eval.fusion.subprocess.run',run)
    monkeypatch.setattr('cyber_agent_flow_eval.fusion.time.sleep',lambda _:None)
    assert GuestAgent(config)._run(9403,'copyFileFromHostToGuest','local','remote')==''
    assert len(calls)==2
    assert all('secret-test' in argv for argv in calls)


def test_fusion_does_not_retry_reported_guest_upload_error(config, monkeypatch):
    calls=[]
    def run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, '', 'permission denied')
    monkeypatch.setattr('cyber_agent_flow_eval.fusion.subprocess.run',run)
    with pytest.raises(ValueError,match='permission denied'):
        GuestAgent(config)._run(9403,'copyFileFromHostToGuest','local','remote')
    assert len(calls)==1


def test_fusion_inventory_rejects_public_credentials(config):
    path=Path(config['inventory_file']);path.chmod(0o644)
    with pytest.raises(ValueError,match='owner-only'):inventory(path)


def test_fusion_wrapper_executes_large_stdin_rpc_without_argument_limit(config,monkeypatch):
    import os
    import shutil
    import sys
    agent=GuestAgent(config)
    agent.script="import json,sys; d=json.loads(sys.argv[1]); print(json.dumps({'size':len(d['content'])}))"
    real_run=subprocess.run
    def sudo_run(argv,**kwargs):
        assert argv[:3]==['/usr/bin/sudo','-S','-p']
        assert 'secret-test' not in ' '.join(argv)
        return real_run([sys.executable,'-c',argv[-1]],**kwargs)
    monkeypatch.setattr('cyber_agent_flow_eval.fusion.subprocess.run',sudo_run)
    def run(vmid,op,*args,**kwargs):
        if op=='runProgramInGuest' and '-noWait' not in args:
            os.mkdir(args[-1],0o700)
        elif op=='copyFileFromHostToGuest':shutil.copyfile(args[0],args[1])
        elif op=='runProgramInGuest':
            monkeypatch.setattr(sys,'argv',[args[-2],args[-1]])
            exec(compile(Path(args[-2]).read_text(),'rpc.py','exec'),{})
        elif op=='fileExistsInGuest':return 'The file exists.' if Path(args[0]).exists() else 'The file does not exist.'
        elif op=='copyFileFromGuestToHost':shutil.copyfile(args[0],args[1])
        elif op=='deleteFileInGuest':Path(args[0]).unlink(missing_ok=True)
        elif op=='deleteDirectoryInGuest':Path(args[0]).rmdir()
        return ''
    monkeypatch.setattr(agent,'_run',run)
    assert agent.call(9403,'write',content='x'*600000)=={'size':600000}


@pytest.mark.parametrize('fusion', [False, True])
def test_guest_agent_copy_preserves_transport_and_isolates_script(config, fusion):
    from copy import copy
    backend=config if fusion else dict(type='proxmox',command_timeout=5)
    authorize=lambda args: None
    agent=GuestAgent(backend,authorize=authorize)
    copied=copy(agent)
    assert type(copied) is type(agent)
    assert copied is not agent
    assert copied.config is agent.config
    assert copied.authorize is authorize
    original=agent.script
    copied.script='replacement capture helper'
    assert agent.script==original
    assert copied.script!=agent.script


def test_fusion_download_copies_once_and_checks_bytes(config,tmp_path,monkeypatch):
    import hashlib
    content=b"native transfer"*20000
    agent=GuestAgent(config)
    rpc=[];copies=[]
    def call(vmid,op,**data):
        rpc.append(op)
        assert op=='stat'
        assert data['export_user']=='participant'
        return {'size':len(content),'sha256':hashlib.sha256(content).hexdigest(),'transfer_path':'/tmp/exported'}
    def copy(vmid,op,*args,**kwargs):
        copies.append(op)
        if op=='copyFileFromGuestToHost': Path(args[1]).write_bytes(content)
    monkeypatch.setattr(agent,'call',call)
    monkeypatch.setattr(agent,'_run',copy)
    assert agent.get(9403,'/trial/evidence.zip')==content
    assert rpc==['stat'] and copies==['copyFileFromGuestToHost','deleteFileInGuest']
    monkeypatch.setattr(agent,'_run',lambda vmid,op,*a,**k:Path(a[1]).write_bytes(b'changed') if op=='copyFileFromGuestToHost' else None)
    with pytest.raises(ValueError,match='checksum mismatch'):
        agent.get(9403,'/trial/evidence.zip')


def test_fusion_download_rejects_oversize_before_copy(config,monkeypatch):
    agent=GuestAgent(config)
    monkeypatch.setattr(agent,'call',lambda *a,**k:{'size':config['max_transfer_bytes']+1,'sha256':'none','transfer_path':'/tmp/exported'})
    monkeypatch.setattr(agent,'_run',lambda vmid,op,*a,**k:None if op=='deleteFileInGuest' else pytest.fail('No unbounded copy'))
    with pytest.raises(ValueError,match='max_transfer_bytes'):
        agent.get(9403,'/trial/evidence.zip')


def test_fusion_upload_copies_once_then_commits_verified_file(config,tmp_path,monkeypatch):
    import hashlib
    import shutil
    content=b'native upload'*50000
    destination=tmp_path/'guest'/'payload.zip';destination.parent.mkdir()
    agent=GuestAgent(config);copies=[];rpc=[]
    def run(vmid,op,*args,**kwargs):
        copies.append(op)
        if op=='copyFileFromHostToGuest':shutil.copyfile(args[0],args[1])
        elif op=='deleteFileInGuest':Path(args[0]).unlink(missing_ok=True)
    def call(vmid,op,**data):
        rpc.append(op)
        assert op=='commit_upload' and data['export_user']=='participant'
        assert data['size']==len(content) and data['sha256']==hashlib.sha256(content).hexdigest()
        shutil.move(data['source'],data['path'])
        return {'size':data['size'],'sha256':data['sha256']}
    monkeypatch.setattr(agent,'_run',run);monkeypatch.setattr(agent,'call',call)
    agent.put(9403,str(destination),content)
    assert destination.read_bytes()==content
    assert rpc==['commit_upload']
    assert copies==['copyFileFromHostToGuest','deleteFileInGuest']


def test_fusion_upload_retains_chunk_protocol_for_specialized_helpers(config,monkeypatch):
    calls=[]
    monkeypatch.setattr(GuestAgent,'put',lambda self,vmid,path,content:calls.append((vmid,path,content)))
    agent=FusionGuestAgent(config);agent.script='specialized helper without native upload support'
    agent.put(9403,'/tmp/destination',b'payload')
    assert calls==[(9403,'/tmp/destination',b'payload')]


def test_guest_native_upload_commit_is_private_atomic_and_verified(tmp_path, monkeypatch):
    import errno,hashlib,os,pwd
    from cyber_agent_flow_eval import guest_agent
    user=pwd.getpwuid(os.getuid()).pw_name
    source=Path('/tmp')/('caf-fusion-upload-'+os.urandom(8).hex())
    destination=tmp_path/'result'
    content=b'verified native upload'
    source.write_bytes(content)
    original_link = os.link
    publications = []
    def cross_device_rename(*args, **kwargs):
        raise OSError(errno.EXDEV, 'Invalid cross-device link')
    def same_filesystem_publish(staging, destination, **kwargs):
        assert Path(staging).parent == Path(destination).parent
        publications.append((staging, destination))
        return original_link(staging, destination, **kwargs)
    monkeypatch.setattr(guest_agent.os, 'replace', cross_device_rename)
    monkeypatch.setattr(guest_agent.os, 'link', same_filesystem_publish)
    try:
        identity={'size':len(content),'sha256':hashlib.sha256(content).hexdigest()}
        assert guest_agent.dispatch(dict(op='commit_upload',source=str(source),path=str(destination),export_user=user,**identity))==identity
        assert destination.read_bytes()==content and not source.exists()
        assert destination.stat().st_mode & 0o777==0o644
        assert len(publications) == 1
        assert not list(tmp_path.glob('.caf-fusion-commit-*'))
    finally:source.unlink(missing_ok=True)


def test_native_upload_checksum_failure_keeps_destination_absent_and_removes_staging(tmp_path):
    import os,pwd
    from cyber_agent_flow_eval import guest_agent
    source=Path('/tmp')/('caf-fusion-upload-'+os.urandom(8).hex())
    source.write_bytes(b'changed payload')
    destination=tmp_path/'result'
    try:
        with pytest.raises(ValueError, match='checksum mismatch'):
            guest_agent.dispatch(dict(op='commit_upload',source=str(source),path=str(destination),
                export_user=pwd.getpwuid(os.getuid()).pw_name,size=15,sha256='0'*64))
        assert not destination.exists()
        assert source.exists()
        assert not list(tmp_path.glob('.caf-fusion-commit-*'))
    finally:
        source.unlink(missing_ok=True)


def test_guest_export_is_private_bounded_and_snapshot_stable(tmp_path):
    import os,pwd,hashlib
    from cyber_agent_flow_eval import guest_agent
    source=tmp_path/'private-worker-log'
    source.write_bytes(b'evidence')
    row=guest_agent.dispatch({'op':'stat','path':str(source),'limit':100,'export_user':pwd.getpwuid(os.getuid()).pw_name})
    exported=Path(row['transfer_path'])
    try:
        source.write_bytes(b'changed')
        assert exported.read_bytes()==b'evidence'
        assert exported.stat().st_mode & 0o777 == 0o600
        assert row['sha256']==hashlib.sha256(b'evidence').hexdigest()
    finally: exported.unlink()
    with pytest.raises(ValueError,match='max_transfer_bytes'):
        guest_agent.dispatch({'op':'stat','path':str(source),'limit':1,'export_user':pwd.getpwuid(os.getuid()).pw_name})
