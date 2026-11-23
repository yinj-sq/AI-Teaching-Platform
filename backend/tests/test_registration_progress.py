"""服务注册无反馈与ACL失败诊断回归；只mock系统命令，不修改真实权限/服务。"""
import logging
from pathlib import Path
from types import SimpleNamespace
import subprocess

import pytest
import utils_sandbox as sb


@pytest.mark.parametrize('code', [0, 1, 4294967295])
def test_acl_reports_progress_exit_and_detaches_console(monkeypatch, caplog, code):
    calls = []
    def run(args, **kw):
        calls.append((args, kw))
        return SimpleNamespace(returncode=code, stdout='', stderr='')
    monkeypatch.setattr(sb.subprocess, 'run', run)
    with caplog.at_level(logging.INFO, logger='utils_sandbox'):
        assert sb._win_ps_acl(r'C:\test-runtime', 'AITP-Sandbox-test', 'ReadAndExecute', 'Allow') is (code == 0)
    args, kw = calls[0]
    assert args[0].endswith('icacls.exe')
    assert args[args.index('/grant:r') + 1] == 'AITP-Sandbox-test:(OI)(CI)RX'
    assert '/T' in args
    assert kw['stdin'] == subprocess.DEVNULL
    assert kw['creationflags'] == getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    assert '开始设置沙箱权限' in caplog.text
    if code:
        assert 'exit=' + str(code) in caplog.text
    else:
        assert '沙箱权限完成' in caplog.text


def test_acl_timeout_is_explicit(monkeypatch, caplog):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired('icacls', 300)
    monkeypatch.setattr(sb.subprocess, 'run', timeout)
    with caplog.at_level(logging.WARNING, logger='utils_sandbox'):
        assert not sb._win_ps_acl(r'C:\test-runtime', 'test-account', 'Read', 'Deny')
    assert '超时（300s）' in caplog.text


def test_registration_script_exposes_progress_and_checks_http():
    root = Path(__file__).resolve().parents[2]
    raw = (root / 'pack/install-service.bat').read_bytes()
    text = raw.decode('ascii')
    assert raw.count(b'\n') == raw.count(b'\r\n')
    assert b'\t' not in raw
    assert 'provision_windows_sandbox.py" >>' not in text
    assert '-u "backend\\provision_windows_sandbox.py"' in text
    assert text.index('backend\\ensure_env_secrets.py') < text.index('backend\\provision_windows_sandbox.py')
    assert 'sandbox-setup.log' in text
    assert 'http://127.0.0.1:8000/api/health' in text
    assert ':service_healthy' in text
    assert 'Backend health check failed' in text


def test_provisioning_has_dual_log_and_wait_messages():
    src = (Path(__file__).resolve().parents[1] / 'provision_windows_sandbox.py').read_text(encoding='utf-8')
    assert 'logging.StreamHandler(sys.stdout)' in src
    assert 'logging.FileHandler(log_file, encoding="utf-8")' in src
    assert 'done.wait(10)' in src
    assert 'done.set()' in src


@pytest.mark.parametrize('key', ['', 'sk-your-master-api-key-here'])
def test_startup_allows_missing_upstream_but_not_weak_identity(monkeypatch, key):
    from config import settings, _enforce_security
    monkeypatch.delenv('MONGO_ROOT_PASSWORD', raising=False)
    candidate = settings.model_copy(update={'MASTER_API_KEY': key, 'SECRET_KEY': 's' * 48,
                                           'ADMIN_PASSWORD': 'strong-admin-password-123'})
    _enforce_security(candidate)
    for update in ({'SECRET_KEY': 'short'}, {'ADMIN_PASSWORD': 'admin'}):
        with pytest.raises(RuntimeError):
            _enforce_security(candidate.model_copy(update=update))


def test_upstream_key_resolution_and_empty_guard(monkeypatch):
    from config import settings, upstream_api_key
    from routers.proxy_common import _resolve_upstream_url
    from fastapi import HTTPException
    monkeypatch.setattr(settings, 'MASTER_API_KEY', 'sk-your-master-api-key-here')
    assert upstream_api_key() == ''
    with pytest.raises(HTTPException) as exc:
        _resolve_upstream_url({'model_type': 'chat'})
    assert exc.value.status_code == 503
    assert upstream_api_key({'api_key': 'model-specific-key'}) == 'model-specific-key'


def test_install_init_allows_unconfigured_upstream(tmp_path):
    from ensure_env_secrets import ensure_env_secrets
    env = tmp_path / '.env'
    env.write_text('MASTER_API_KEY=sk-your-master-api-key-here\n', encoding='utf-8')
    assert ensure_env_secrets(env, allow_unconfigured_upstream=True) == 0
    assert (tmp_path / 'admin_credentials.txt').exists()


from test_attendance_rounds import school


def test_bootstrap_backend_login_config_and_ai_guard(school, monkeypatch):
    from config import settings, _enforce_security
    t = school
    monkeypatch.setattr(settings, 'MASTER_API_KEY', '')
    _enforce_security(settings)
    assert t.c.get('/api/health').status_code == 200
    assert t.c.get('/admin/config', headers=t.h).json()['upstream_configured'] is False
    assert t.c.get('/admin/attendance/sessions', headers=t.h).status_code == 200
    login = t.login().json()
    sh = {'Authorization': 'Bearer ' + login['token']}
    key = t.c.get('/student/keys', headers=sh).json()[0]['api_key']
    mid = 'bootstrap-test-model'
    doc = t.db['model_configs'].insert_one({'model_id': mid, 'model_name': mid, 'model_type': 'chat',
                                         'api_format': 'openai', 'is_active': True}).inserted_id
    try:
        r = t.c.post('/v1/chat/completions', headers={'Authorization': 'Bearer ' + key},
                     json={'model': mid, 'messages': [{'role': 'user', 'content': 'hello'}]})
        assert r.status_code == 503, r.text
        assert '系统配置' in r.text
        r = t.c.put('/admin/config', headers=t.h, json={'master_api_key': 'sk-bootstrap-new-key-123456'})
        assert r.status_code == 200, r.text
        assert t.c.get('/admin/config', headers=t.h).json()['upstream_configured'] is True
    finally:
        t.db['model_configs'].delete_one({'_id': doc})


def test_cold_start_with_unconfigured_upstream(school):
    """全新解释器中加载应用并执行 lifespan，不能靠已导入模块绕过启动检查。"""
    import os
    import sys
    import uuid
    root = Path(__file__).resolve().parents[1]
    username = 'bootstrap_' + uuid.uuid4().hex[:12]
    env = dict(os.environ, MASTER_API_KEY='', ADMIN_USERNAME=username,
               ADMIN_PASSWORD='bootstrap-password-12345', PYTHONIOENCODING='utf-8')
    env.pop('AITP_ALLOW_INSECURE_LAUNCH', None)
    code = '''
from fastapi.testclient import TestClient
from main import app
from config import settings
with TestClient(app) as c:
    assert settings.MASTER_API_KEY == ''
    assert c.get('/api/health').status_code == 200
    r = c.post('/admin/login', json={'username': settings.ADMIN_USERNAME, 'password': settings.ADMIN_PASSWORD})
    assert r.status_code == 200, r.status_code
    h = {'Authorization': 'Bearer ' + r.json()['token']}
    assert c.get('/admin/config', headers=h).json()['upstream_configured'] is False
    assert c.get('/admin/attendance/sessions', headers=h).status_code == 200
print('BOOTSTRAP_OK')
'''
    try:
        r = subprocess.run([sys.executable, '-c', code], cwd=root, env=env,
                           capture_output=True, text=True, encoding='utf-8', timeout=90)
        assert r.returncode == 0, r.stderr[-1500:]
        assert 'BOOTSTRAP_OK' in r.stdout
    finally:
        school.db['admins'].delete_one({'username': username})
