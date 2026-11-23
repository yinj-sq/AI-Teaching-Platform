"""V5.1.1 生产就绪审查批回归测试。

覆盖（静态守卫与运行行为验证；更完整的受控上游回归见 test_v511_runtime.py）：
  A. 打包/脚本完整性：setup.nsi 必须带 UTF-8 BOM（Unicode true + 中文文案，
     无 BOM 时 makensis 报 "Bad text encoding" 直接编译失败）；所有 .bat 必须
     CRLF（LF 批处理在 cmd 下解析错乱，实测 uninstall-service.bat 执行到半截
     把 'ssm'/'not' 当命令）；.bat/.nsi 不得含 TAB/BEL 等控制字符（V5.0.4 起
     uninstall-service.bat 的 `System32\\timeout.exe` 被转义成 TAB，4 处全坏）。
  B. ensure_env_secrets.py 在 GBK 控制台不崩溃：原 print "⚠" 抛
     UnicodeEncodeError → 退出码 1 被全部安装路径误判为 "MASTER_API_KEY 未填"。
  C. gunicorn 超时封顶 900（nginx 930 > gunicorn），LOG_DIR 空值回落默认。
  D. 生产环境关闭 /docs /openapi.json。
  E. 非流式对话审计记录上游回复正文（原实现在上游返回 usage 时恒为空）。
  F. 媒体上游错误脱敏；视频成品代理校验上游给出的地址（SSRF）。
  G. 透传端点屏蔽词覆盖全部轮次/角色（原仅最后一条用户输入，可绕过）。
  H. 凭据重置同步释放登录会话；登出不再因令牌已吊销而跳过释放。
  I. 客户端标识连字符写法兼容（claude-code == claude_code）。
  J. _normalize 改写输出与原实现逐字节一致。
  K. 前端班级名进 modal HTML 前转义（XSS）。

执行：cd backend && python -m pytest tests/test_v511_review.py -q
"""
import asyncio
import importlib
import json
import os
import pathlib
import subprocess
import sys

import pytest

BACKEND = pathlib.Path(__file__).resolve().parent.parent
PROJECT = BACKEND.parent
sys.path.insert(0, str(BACKEND))

BAT_FILES = ["start.bat", "pack/install.bat", "pack/install-service.bat",
             "pack/uninstall-service.bat", "deploy/backup_mongodb.bat"]


# ── A. 打包与脚本完整性 ──────────────────────────────────────────────────

def test_setup_nsi_has_utf8_bom():
    raw = (PROJECT / "pack" / "setup.nsi").read_bytes()
    text = raw[3:].decode("utf-8")
    assert "Unicode true" in text
    if any(ord(c) > 127 for c in text):
        assert raw.startswith(b"\xef\xbb\xbf"), \
            "setup.nsi 含非 ASCII 字符且声明 Unicode true，必须带 UTF-8 BOM（否则 makensis 编译失败）"


@pytest.mark.parametrize("rel", BAT_FILES)
def test_batch_files_are_crlf(rel):
    raw = (PROJECT / rel).read_bytes()
    lone_lf = raw.count(b"\n") - raw.count(b"\r\n")
    assert lone_lf == 0, f"{rel} 含 {lone_lf} 个裸 LF：cmd 解析 LF 批处理会错乱，必须 CRLF"


@pytest.mark.parametrize("rel", BAT_FILES + ["pack/setup.nsi"])
def test_scripts_have_no_control_chars(rel):
    raw = (PROJECT / rel).read_bytes()
    bad = sorted({hex(b) for b in raw if b < 0x20 and b not in (0x0A, 0x0D)})
    assert not bad, f"{rel} 含控制字符 {bad}（反斜杠序列被转义写坏，如 \\t→TAB、\\a→BEL）"


def test_system32_timeout_path_intact():
    for rel in BAT_FILES:
        raw = (PROJECT / rel).read_bytes()
        for line in raw.split(b"\n"):
            if b"imeout.exe" in line:
                assert b"System32\\timeout.exe" in line, f"{rel}: {line!r}"


def test_installer_text_matches_auto_secret_flow():
    nsi = (PROJECT / "pack" / "setup.nsi").read_bytes()[3:].decode("utf-8")
    block = nsi[nsi.index("Function .onInstSuccess"):nsi.index("FunctionEnd", nsi.index("Function .onInstSuccess"))]
    assert "admin_credentials.txt" in block and "MASTER_API_KEY" in block
    assert "SECRET_KEY      (>=32 chars" not in block, "SECRET_KEY 已自动生成，不应再要求手工设置"
    bat = (PROJECT / "pack" / "install.bat").read_bytes()
    assert b"Password: ADMIN_PASSWORD in deploy" not in bat
    assert b"admin_credentials.txt" in bat


# ── B. ensure_env_secrets.py GBK 控制台 ─────────────────────────────────

def _run_secrets(env_path: pathlib.Path) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONIOENCODING="gbk:strict")
    return subprocess.run([sys.executable, str(BACKEND / "ensure_env_secrets.py"), "--env", str(env_path)],
                          capture_output=True, env=env, timeout=60)


def test_ensure_env_secrets_gbk_console_placeholder(tmp_path):
    envf = tmp_path / ".env"
    envf.write_text((BACKEND / ".env.example").read_text(encoding="utf-8"), encoding="utf-8")
    r = _run_secrets(envf)
    assert b"Traceback" not in r.stderr, r.stderr.decode("gbk", "replace")[-400:]
    assert r.returncode == 1, "MASTER_API_KEY 占位符时应返回 1"
    assert (tmp_path / "admin_credentials.txt").exists()


def test_ensure_env_secrets_gbk_console_real_key_returns_zero(tmp_path):
    """修复前：首次生成密码后 print "⚠" 崩溃，即便密钥已填也返回 1。"""
    txt = (BACKEND / ".env.example").read_text(encoding="utf-8")
    txt = txt.replace("MASTER_API_KEY=sk-your-master-api-key-here", "MASTER_API_KEY=sk-real-upstream-key-1234567890")
    envf = tmp_path / ".env"
    envf.write_text(txt, encoding="utf-8")
    r = _run_secrets(envf)
    assert b"Traceback" not in r.stderr, r.stderr.decode("gbk", "replace")[-400:]
    assert r.returncode == 0, "真实密钥已填写时必须返回 0（否则服务注册被误中止）"


def test_ensure_env_secrets_prints_are_gbk_safe():
    src = (BACKEND / "ensure_env_secrets.py").read_text(encoding="utf-8")
    for line in src.splitlines():
        if "print(" in line:
            line.encode("gbk")  # 任一 print 字面量含 GBK 不可编码字符即抛错


# ── C. gunicorn 超时 / LOG_DIR ──────────────────────────────────────────

def _load_gunicorn_conf(monkeypatch, **env):
    for k in ("UPSTREAM_TIMEOUT", "LOG_DIR", "COLLAB_MODE", "WEB_CONCURRENCY", "WORKERS"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    sys.modules.pop("gunicorn_conf", None)
    import gunicorn_conf
    return importlib.reload(gunicorn_conf)


def test_gunicorn_timeout_cap_below_nginx(monkeypatch):
    g = _load_gunicorn_conf(monkeypatch, UPSTREAM_TIMEOUT="900")
    assert g.timeout == 900
    for conf in ("nginx.conf", "nginx.https.conf", "docs/AI-Teaching-Platform-nossl.conf",
                 "docs/AI-Teaching-Platform-ssl.conf"):
        assert "proxy_read_timeout 930s" in (PROJECT / conf).read_text(encoding="utf-8")


def test_log_dir_empty_falls_back_to_default(monkeypatch):
    g = _load_gunicorn_conf(monkeypatch, LOG_DIR="")
    assert g._log_dir == (PROJECT / "logs"), f"LOG_DIR 空串不得解析为当前目录：{g._log_dir}"
    main_src = (BACKEND / "main.py").read_text(encoding="utf-8")
    assert 'os.environ.get("LOG_DIR", "").strip() or' in main_src
    env_example = (BACKEND / ".env.example").read_text(encoding="utf-8")
    assert "\nLOG_DIR=\n" not in env_example, "模板不得启用空值 LOG_DIR（compose env_file 会注入空串）"


# ── D. 生产环境关闭接口文档 ──────────────────────────────────────────────

def test_docs_disabled_in_production():
    src = (BACKEND / "main.py").read_text(encoding="utf-8")
    assert 'docs_url=None if _is_production' in src
    assert 'openapi_url=None if _is_production' in src
    code = ("import os;os.environ['ENV']='production';import sys;sys.path.insert(0,'.');"
            "from main import app;print(app.docs_url, app.openapi_url)")
    r = subprocess.run([sys.executable, "-c", code], cwd=str(BACKEND), capture_output=True, text=True,
                       env=dict(os.environ, ENV="production"), timeout=120)
    assert r.returncode == 0, r.stderr[-500:]
    assert r.stdout.strip().endswith("None None"), r.stdout


# ── E. 非流式对话审计记录回复正文 ────────────────────────────────────────

def test_nonstream_chat_logs_response_content_when_usage_present():
    src = (BACKEND / "routers" / "proxy_chat.py").read_text(encoding="utf-8")
    # V5.3 审查修复：`usage = data.get("usage") or {}` 在 _responses_parse_full 中
    # 也出现——改用"该锚点最后一次出现"定位非流式处理段，避免切片扩大到全文件
    end = src.index("# ── OpenAI 非流式响应写入 LLM 缓存 ──")
    start = src.rindex('usage = data.get("usage") or {}', 0, end)
    seg = src[start:end]
    assert "if not c_t:\n                try:\n                    response_content" not in seg
    assert '_msg_content = data["choices"][0]["message"].get("content")' in seg


# ── F. 媒体错误脱敏 / 视频成品 SSRF ─────────────────────────────────────

def test_media_adapter_errors_redacted():
    from services import media_adapters as ma
    leaked = {"error": {"message": "invalid key sk-abcdefghijklmnop1234 for Authorization: Bearer abcdefghijklmn"}}
    msg = ma._err_text(leaked, "x")
    assert "sk-abcdefghijklmnop1234" not in msg and "abcdefghijklmn" not in msg.replace("Bearer ***", "")
    exc = ma._upstream_fail(401, None, "x-api-key: sk-zzzzzzzzzzzzzzzz")
    assert "sk-zzzzzzzzzzzzzzzz" not in exc.detail


def test_proxy_media_error_branches_use_redaction():
    src = (BACKEND / "routers" / "proxy_media.py").read_text(encoding="utf-8")
    assert 'content={"error": err_msg}' not in src
    assert '_base_resp.get("status_msg", ' not in src and 'base_resp.get("status_msg", "音乐' not in src
    assert src.count('content={"error": _safe_err(err_msg)}') >= 3


def test_video_content_validates_upstream_uri():
    src = (BACKEND / "routers" / "proxy_media.py").read_text(encoding="utf-8")
    seg = src[src.index('@router.get("/videos/content")'):src.index('@router.get("/videos/result")')]
    code = "\n".join(l for l in seg.splitlines() if not l.strip().startswith("#"))
    assert "follow_redirects=True" not in code, "视频成品下载必须手动跟随跳转并逐跳校验"
    assert "_validate_and_pin_public_http_url" in code and 'kind="download"' in code
    assert "_dl_sem.release()" in code


# ── G. 透传屏蔽词全量检查 ────────────────────────────────────────────────

def test_passthrough_filters_all_forwarded_texts():
    from routers.proxy_passthrough import _all_forwarded_texts
    body = {
        "system": [{"type": "text", "text": "SYS-TEXT"}],
        "messages": [
            {"role": "user", "content": "EARLY-USER"},
            {"role": "assistant", "content": [{"type": "text", "text": "ASSIST"}]},
            {"role": "user", "content": [{"type": "tool_result", "content": [{"type": "text", "text": "TOOL-OUT"}]},
                                         {"type": "text", "text": "LAST-USER"}]},
        ],
    }
    texts = _all_forwarded_texts(body, "messages")
    for t in ("SYS-TEXT", "EARLY-USER", "ASSIST", "TOOL-OUT", "LAST-USER"):
        assert t in texts, f"{t} 未纳入屏蔽词检查（可被放入更早轮次/system/工具结果绕过）"
    r = _all_forwarded_texts({"instructions": "INSTR", "input": [
        {"role": "user", "content": [{"type": "input_text", "text": "IN1"}]},
        {"type": "function_call_output", "output": "FN-OUT"}]}, "responses")
    assert {"INSTR", "IN1", "FN-OUT"} <= set(r)


def test_check_texts_cached_blocks_and_caches(monkeypatch):
    """V5.3：默认字典已清空全部规则，用 check_text 桩替代真实命中词，
    保留本测试的本意——专测 check_texts_cached 的缓存/命中不缓存机制。"""
    from services import content_filter as cf

    def _stub_check_text(text, scene="chat"):
        if "STUB-BLOCK" in text:
            return cf.FilterResult(blocked=True, category_id="stub", category_label="桩",
                                   wrong_text="blocked", matched_term="STUB-BLOCK")
        return cf.FilterResult()

    monkeypatch.setattr(cf, "check_text", _stub_check_text)
    assert cf.check_texts_cached(["hello world", "正常的教学对话"], "chat") is None
    hit = cf.check_texts_cached(["hello world", "前缀STUB-BLOCK后缀"], "chat")
    assert hit is not None and hit.blocked
    # 命中文本不进缓存：再次检查仍拦截
    assert cf.check_texts_cached(["前缀STUB-BLOCK后缀"], "chat").blocked


# ── H. 会话释放一致性 ────────────────────────────────────────────────────

def test_credential_resets_release_session():
    sa = (BACKEND / "routers" / "student_auth.py").read_text(encoding="utf-8")
    reset_seg = sa[sa.index('@router.post("/reset-code")'):sa.index('@router.post("/heartbeat")')]
    assert '"$unset": {"session": ""}' in reset_seg
    logout_seg = sa[sa.index('@router.post("/logout")'):sa.index('@router.get("/profile")')]
    logout_code = "\n".join(l for l in logout_seg.splitlines() if not l.strip().startswith("#"))
    assert "token_version" not in logout_code, "登出释放不应因令牌已吊销而跳过"
    assert '"session.session_id": sid' in logout_code
    ast = (BACKEND / "routers" / "admin_students.py").read_text(encoding="utf-8")
    for fn, nxt in (("def reset_student_code", "def batch_reset_codes"),
                    ("def batch_reset_codes", "def delete_student")):
        seg = ast[ast.index(fn):ast.index(nxt, ast.index(fn) + 1)]
        assert '"$unset": {"session": ""}' in seg, fn
    aa = (BACKEND / "routers" / "admin_auth.py").read_text(encoding="utf-8")
    seg = aa[aa.index('if target_type == "student":'):aa.index('raise HTTPException(400, "target_type')]
    assert '"$unset": {"session": ""}' in seg


def test_delete_class_uses_rmtree_force():
    src = (BACKEND / "routers" / "admin_classes.py").read_text(encoding="utf-8")
    assert "shutil.rmtree(" not in src and "rmtree_force(target)" in src


# ── I. 客户端标识命名兼容 ────────────────────────────────────────────────

def test_client_profile_hyphen_alias():
    from utils import client_profile_headers, normalize_client_profile
    assert normalize_client_profile(" Claude-Code ") == "claude_code"
    assert client_profile_headers("claude-code") == client_profile_headers("claude_code")
    assert client_profile_headers("claude-code")["User-Agent"].startswith("claude-cli/")
    from routers.proxy_passthrough import _prepare_messages_body
    from utils import CLAUDE_CODE_SYSTEM_PREFIX
    body = _prepare_messages_body({"max_tokens": 5}, {}, "claude-code")
    assert body["system"][0]["text"] == CLAUDE_CODE_SYSTEM_PREFIX


def test_model_test_injects_claude_code_system():
    src = (BACKEND / "routers" / "admin_models.py").read_text(encoding="utf-8")
    # V5.3 补：_try 增加 enable_1m 参数（1M 上下文自愈重试），锚点同步为完整签名
    seg = src[src.index("async def _try(fmt: str, enable_1m"):src.index("cur = m.get(\"api_format\")")]
    assert "_inject_claude_code_system(body)" in seg


# ── J. _normalize 语义不变 ───────────────────────────────────────────────

def _legacy_normalize(text: str) -> str:
    import re
    import unicodedata
    s = unicodedata.normalize("NFC", text)
    out = []
    for ch in s:
        code = ord(ch)
        if 0xFF01 <= code <= 0xFF5E:
            out.append(chr(code - 0xFEE0))
        elif code == 0x3000:
            out.append(" ")
        else:
            out.append(ch)
    s = "".join(out).lower()
    s = re.sub("[\u200b\u200c\u200d\ufeff]", "", s)
    return re.sub(r"(.)\1+", r"\1", s)


def test_normalize_matches_legacy_semantics():
    import random
    from services.content_filter import _normalize
    rnd = random.Random(20260928)
    pool = "ａＡ！～　\u200b\u200c\u200d\ufeffabcABC中文日本語ＸＹＺ123\u0301　傻逼"
    cases = ["", "ＡＢＣ　ｄｅｆ！", "傻傻逼逼", "a\u200bb\u200cc\u200dd\ufeffe", "e\u0301"]
    cases += ["".join(rnd.choice(pool) for _ in range(rnd.randint(0, 60))) for _ in range(500)]
    for c in cases:
        assert _normalize(c) == _legacy_normalize(c), repr(c)


# ── K. 前端 XSS ──────────────────────────────────────────────────────────

def test_frontend_class_name_escaped_in_modal():
    js = (PROJECT / "frontend" / "app.js").read_text(encoding="utf-8")
    assert "为「${b.dataset.name}」生成邀请码" not in js
    assert "为「${escapeHtml(b.dataset.name)}」生成邀请码" in js


def test_model_sync_tolerates_non_object_payload():
    from services.model_sync import _parse_model_list
    assert _parse_model_list([1, 2]) == []
    assert _parse_model_list({"data": "x"}) == []
    assert _parse_model_list({"data": [None, {"id": "gpt-5"}]})[0]["model_id"] == "gpt-5"
