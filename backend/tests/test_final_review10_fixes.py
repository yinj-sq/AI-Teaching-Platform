"""终审十批（最后一次全面审查）修复项回归测试。

覆盖（对应审查发现）：
  P1   _JsonBodyLimitMiddleware 对"body: dict + Depends(_limit_body)"端点生效——
       补 test_body_limit 盲区（原最小应用无 body 参数，未覆盖真实生产模式）
  P2   proxy_media 视频路径 4 处 + collab_hub 2 处同步 DB 移入线程池
  P3   图片下载重定向循环以 3xx 收尾不再当成功保存
  P3   proxy_chat is_stream 大小写归一 / 上游响应日志脱敏
  P3   admin_auth put_config 拒绝 .env 模板占位符
  P3   admin_students 占位学号改 uuid 片段（防跨班撞号）
  P3   作业导出 zip 条目去重 / graded_at 复用 _fmt_dt
  P3   student_workspace mkdir 深度限制 / 5MB 按字节 / 编码回退
  P3   填空题规则批改满分缺失阈值兜底（不误判优秀）
  部署 .dockerignore 根锚定 / nginx 四份 $http_host / 301 安全头 /
        backup_mongodb.sh TOOLS_IMAGE 变量化 / docs icacls SID / WEB_CONCURRENCY /
        README mkdir -p deploy / 屏蔽词字典去重与时间戳
  pack  setup.nsi cmd /c 调用 + 服务校验 + 防火墙 + NoModify + 崩溃重启 +
        PIP_INDEX_URL + .gitattributes 排除 + MB_ICONEXCLAMATION（NSIS 无
        MB_ICONWARNING 常量，原写法安装器编译失败）；
        install-service/uninstall-service 提权检查 + 错误码检查

执行：cd backend && pytest tests/test_final_review10_fixes.py -q
"""
import io
import json
import os
import pathlib
import sys

BACKEND = pathlib.Path(__file__).resolve().parent.parent
PROJECT = BACKEND.parent
sys.path.insert(0, str(BACKEND))

os.environ.setdefault("ENV", "development")

_failed = 0


def _check(name, ok, detail=""):
    global _failed
    label = "[PASS]" if ok else "[FAIL]"
    print(f"  {label} {name}{(' — ' + detail) if detail else ''}")
    if not ok:
        _failed += 1
        if "pytest" in sys.modules:
            raise AssertionError(f"{name}: {detail or 'check failed'}")


def _read(rel):
    # bat 文件为 GBK 编码（.gitattributes 强制 CRLF+GBK），其余 UTF-8
    if rel.endswith(".bat"):
        return (PROJECT / rel).read_text(encoding="gbk")
    return (PROJECT / rel).read_text(encoding="utf-8")


# ── P1：body 限制中间件对"body 参数 + 依赖"端点生效（测试盲区补测）────

def test_body_limit_middleware_covers_body_param_endpoints():
    """P1：FastAPI 对声明 body 参数的端点先 request.body()（依赖解析前整读），
    _limit_body 依赖的拒绝已太晚——防护必须由 _JsonBodyLimitMiddleware 在路由
    前完成。此测试用最小 ASGI 应用模拟"handler 内 request.body() 读取"的真实
    生产模式，断言超限请求在读取前被 413 拒绝。"""
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient
    from main import _JsonBodyLimitMiddleware

    app = FastAPI()

    @app.post("/admin/echo")
    async def echo(request: Request):
        # 模拟 FastAPI 对 body 参数的处理：依赖解析前无上限整读
        body = await request.body()
        return {"len": len(body)}

    wrapped = _JsonBodyLimitMiddleware(app)
    c = TestClient(wrapped)

    # admin 上限 10MB：11MB 必须 413
    big = "x" * (11 * 1024 * 1024)
    r = c.post("/admin/echo", content=big, headers={"Content-Type": "application/json"})
    _check("admin 端点 11MB body → 413（未整读）", r.status_code == 413, f"status={r.status_code}")

    # student 上限 5MB：6MB 必须 413
    app2 = FastAPI()

    @app2.post("/student/echo")
    async def echo2(request: Request):
        body = await request.body()
        return {"len": len(body)}

    c2 = TestClient(_JsonBodyLimitMiddleware(app2))
    r2 = c2.post("/student/echo", content="y" * (6 * 1024 * 1024),
                 headers={"Content-Type": "application/json"})
    _check("student 端点 6MB body → 413", r2.status_code == 413, f"status={r2.status_code}")

    # 合法小请求体正常通过且 handler 能读到完整 body
    r3 = c.post("/admin/echo", json={"ok": 1})
    _check("小 body 正常放行且完整可读", r3.status_code == 200 and r3.json()["len"] > 0,
           f"status={r3.status_code}")

    # 非 JSON（multipart 上传等）跳过中间件、交下游处理
    r4 = c.post("/admin/echo", data=b"plain-text-not-json",
                headers={"Content-Type": "text/plain"})
    _check("非 JSON content-type 不误拦", r4.status_code == 200, f"status={r4.status_code}")
    assert r.status_code == 413 and r2.status_code == 413


# ── P2：async 路径同步 DB 移入线程池（防回归源码断言）────────────────────

def test_proxy_media_video_db_calls_offloaded():
    """P2：视频任务路径 4 处同步 pymongo 调用全部移入线程池（video_tasks
    update_one/find_one/find_one_and_update/find_one_and_delete）。"""
    import re
    src = _read("backend/routers/proxy_media.py")
    # 调用以 await asyncio.to_thread( 开头、目标为 database["video_tasks"]
    offs = len(re.findall(r'await asyncio\.to_thread\(\s*\n?\s*database\["video_tasks"\]', src))
    _check("video_tasks 4 处调用均 to_thread", offs >= 4, f"offloads={offs}")
    assert offs >= 4


def test_collab_hub_db_calls_offloaded():
    """P2：collab_hub WebSocket 处理器 2 处同步 find_one 移入线程池。"""
    src = _read("backend/collab_hub.py")
    ok = src.count("asyncio.to_thread(db[\"system_config\"].find_one") >= 2
    _check("collab_hub 2 处 to_thread", ok)
    assert ok


# ── P3：逻辑与健壮性修复 ─────────────────────────────────────────────

def test_proxy_media_redirect_loop_requires_2xx():
    """P3：重定向循环结束后必须 2xx 才保存图片——原 status_code < 400 会把
    5 次重定向后仍为 302 的空/HTML 响应体当图片保存。"""
    src = _read("backend/routers/proxy_media.py")
    ok = "200 <= _dl_resp.status_code < 300" in src
    _check("重定向循环 2xx 收尾判定", ok)
    assert ok


def test_proxy_chat_stream_lowercase_normalized():
    """P3：is_stream 大小写归一——str 值统一 lower() 判定，覆盖 TRUE 等变体。"""
    src = _read("backend/routers/proxy_chat.py")
    ok = 'is_stream = _stream_raw is True or str(_stream_raw).lower() in ("1", "true")' in src
    _check("is_stream 大小写归一", ok)
    assert ok


def test_proxy_chat_upstream_log_redacted():
    """P3：上游响应日志先脱敏再截断——响应正文可能回显用户对话/凭据。"""
    src = _read("backend/routers/proxy_chat.py")
    ok = "_redact_upstream_msg(log_text)[:500]" in src
    _check("上游日志脱敏", ok)
    assert ok


def test_admin_auth_put_config_rejects_placeholder():
    """保存有效配置时仍拒绝把模板占位符当作真实上游密钥。"""
    from fastapi import HTTPException
    from schemas import AdminConfig
    import routers.admin_auth as aa

    original = aa.update_env
    aa.update_env = lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应写 .env"))
    try:
        try:
            aa.put_config(AdminConfig(master_api_key="sk-your-master-api-key-here"),
                          database={}, _=None)
            raise AssertionError("expected HTTPException")
        except HTTPException as e:
            _check("占位符被拒绝(400)", e.status_code == 400, f"status={e.status_code}")
    finally:
        aa.update_env = original  # 不污染后续真实配置写入的集成测试


def test_admin_students_tmp_id_uses_uuid():
    """P3：占位学号改 uuid 短片段（16 位 hex）——原 ObjectId 末 3 位 hex +
    序号跨班 1/4096 撞号（student_id 无唯一索引，撞号共享登录锁定键）。"""
    src = _read("backend/routers/admin_students.py")
    ok = 'f"TMP{_uuid.uuid4().hex[:16]}"' in src
    _check("占位学号 uuid 化", ok)
    assert ok


def test_export_zip_entries_deduplicated():
    """P3：优秀作业 zip 条目去重——同班同名学生条目互相覆盖会静默丢文件。"""
    src = _read("backend/routers/admin_assignments_export.py")
    ok = "_used_entries" in src and "entry_name in _used_entries" in src
    _check("zip 条目去重", ok)
    assert ok


def test_export_graded_at_uses_fmt_dt():
    """P3：graded_at 复用 _fmt_dt 类型保护——历史脏数据为字符串时不再 500。"""
    src = _read("backend/routers/admin_assignments_export.py")
    ok = "_fmt_dt(grading.get(\"graded_at\")" in src
    _check("graded_at 类型保护", ok)
    assert ok


def test_student_workspace_write_limit_by_bytes():
    """P3：write_file 5MB 上限按 UTF-8 字节数——原 len(content) 字符口径下
    CJK 内容实际可写 3 倍。"""
    src = _read("backend/routers/student_workspace.py")
    ok = 'len(content.encode("utf-8")) > 5 * 1024 * 1024' in src
    _check("5MB 按字节计", ok)
    assert ok


def test_student_workspace_mkdir_depth_limited():
    """P3：mkdir 深度限制 64 层（对齐 _tree）——Windows MAX_PATH 下超深路径
    原 OSError 未捕获转 500。"""
    src = _read("backend/routers/student_workspace.py")
    ok = "len(target.relative_to(BASE / s[\"id\"]).parts) > 64" in src
    _check("mkdir 深度限制", ok)
    assert ok


def test_student_workspace_encoding_fallback():
    """P3：编码探测样本仅 64KB，全文混合编码时 decode 失败回退 utf-8/gbk。"""
    src = _read("backend/routers/student_workspace.py")
    ok = "except (UnicodeDecodeError, LookupError):" in src
    _check("编码转换回退", ok)
    assert ok


def test_fill_blank_threshold_inf_when_no_max_score():
    """P3：填空题满分无法计算时阈值 +inf——原 0 阈值下任何得分（含 0 分）都判
    优秀，is_excellent 误标。"""
    src = _read("backend/routers/admin_assignments_grading.py")
    ok = 'effective_threshold = _calc_excellent_threshold(assignment, max_score) if max_score > 0 else float("inf")' in src
    _check("满分缺失阈值兜底", ok)
    assert ok


# ── 部署文件修复 ─────────────────────────────────────────────────────

def test_dockerignore_glob_anchored():
    """P1：m*.js/p*.js 等调试通配根锚定——无斜杠模式按任意层级 basename 匹配，
    把 frontend/lib/marked.min.js、purify.min.js 排除出 build context（镜像
    分发时 /static/lib/ 404、DOMPurify 过滤缺失）。"""
    src = _read(".dockerignore")
    for pat in ("/m*.js", "/n*.js", "/p*.js", "/tc*.js", "/test*.js"):
        if pat not in src:
            _check(f"{pat} 根锚定", False)
            raise AssertionError(pat)
    _check("调试通配全部根锚定", True)
    assert True


def test_nginx_host_http_host_in_all_configs():
    """P1：四份 nginx 配置 Host 头全部用 $http_host——$host 不含端口，文档推荐
    的 8443 共存 HTTPS 部署下 WS 同源校验（Origin 带端口 vs Host 无端口）恒不
    匹配，协作必挂。"""
    for rel in ("nginx.conf", "nginx.https.conf",
                "docs/AI-Teaching-Platform-nossl.conf",
                "docs/AI-Teaching-Platform-ssl.conf"):
        src = _read(rel)
        if "proxy_set_header Host       $host;" in src or "proxy_set_header Host $host;" in src:
            _check(f"{rel} 无 $host 残留", False)
            raise AssertionError(rel)
    _check("四份 nginx 全部 $http_host", True)
    assert True


def test_nginx_https_301_server_security_headers():
    """P3：HTTPS 301 重定向 server 补安全头（与 443 server 一致）。"""
    ok = _read("nginx.https.conf").count("add_header X-Content-Type-Options nosniff always;") >= 2
    _check("https 301 块安全头", ok)
    assert ok
    ok2 = _read("docs/AI-Teaching-Platform-ssl.conf").count("add_header X-Content-Type-Options nosniff always;") >= 2
    _check("docs ssl 301 块安全头", ok2)
    assert ok2


def test_backup_mongodb_tools_image_variable():
    """P2：backup_mongodb.sh 工具镜像提为可配置变量（原 latest 漂移）。
    终审十八批：默认值进一步锁定具体 tag——latest 默认与脚本自身
    "建议锁版本"的注释相悖，上游漂移即备份链路失效（备份是最后防线）。"""
    src = _read("deploy/backup_mongodb.sh")
    import re as _re
    m = _re.search(r'TOOLS_IMAGE="\$\{TOOLS_IMAGE:-mongodb/mongodb-database-tools:([^}]+)\}"', src)
    ok = bool(m) and m.group(1) != "latest" and '"$TOOLS_IMAGE"' in src
    _check("TOOLS_IMAGE 变量化且默认锁定具体 tag", ok,
           m.group(1) if m else "未匹配到 TOOLS_IMAGE 定义")
    assert ok


# ── 文档修复 ─────────────────────────────────────────────────────────

def test_windows_deploy_icacls_uses_sid():
    """P0：WINDOWS_DEPLOY.md 手动收紧命令含 SYSTEM/Administrators SID——
    仅授权当前用户时 NSSM（LocalSystem）服务重启读不到 .env。"""
    src = _read("docs/WINDOWS_DEPLOY.md")
    ok = '*S-1-5-18:(R,W)' in src and '*S-1-5-32-544:(R,W)' in src
    _check("WINDOWS_DEPLOY.md icacls SID", ok)
    assert ok


def test_windows_guide_icacls_sid_and_web_concurrency():
    """P0+P1：部署指南 icacls 命令含 SID；多 worker 步骤含 NSSM
    AppEnvironmentExtra WEB_CONCURRENCY（--workers 只是 uvicorn 参数，
    后端额度按 WEB_CONCURRENCY 判定）。

    V5.3：原独立速查卡（Windows生产部署指南.txt）已合并进 WINDOWS_DEPLOY.md。
    """
    src = _read("docs/WINDOWS_DEPLOY.md")
    ok = '*S-1-5-18:(R,W)' in src and '*S-1-5-32-544:(R,W)' in src
    _check("WINDOWS_DEPLOY icacls SID（安全清单）", ok)
    assert ok
    ok2 = 'AppEnvironmentExtra "COLLAB_MODE=multi" "WEB_CONCURRENCY=4"' in src
    _check("WINDOWS_DEPLOY 多 worker NSSM 命令含 WEB_CONCURRENCY", ok2)
    assert ok2


def test_nginx_docs_access_log_absolute():
    """P1：docs 裸机 conf access_log 改绝对路径——相对路径按 prefix 解析，
    Linux（信创）prefix=/etc/nginx 无 logs 目录，nginx -t 即启动失败。"""
    for rel in ("docs/AI-Teaching-Platform-nossl.conf",
                "docs/AI-Teaching-Platform-ssl.conf"):
        src = _read(rel)
        if "access_log logs/access.log" in src:
            _check(f"{rel} 无相对路径残留", False)
            raise AssertionError(rel)
    _check("docs conf access_log 绝对路径", True)
    assert True


def test_readme_mkdir_deploy():
    """P3：Docker 快速开始必须先创建 deploy 目录（deploy/ 被 .gitignore，
    全新克隆后直接复制 .env 会失败）。

    V5.3：Docker 操作步骤从 README 移到 WINDOWS_DEPLOY.md「Docker 方式」一节。
    """
    doc = _read("docs/WINDOWS_DEPLOY.md")
    ok = ("New-Item -ItemType Directory -Force deploy" in doc
          or "mkdir -p deploy" in doc)
    _check("WINDOWS_DEPLOY Docker 步骤先建 deploy 目录", ok)
    assert ok


def test_filter_dictionary_dedup_and_timestamp():
    """P3：屏蔽词字典 media 重复词条已去重、meta 时间戳更新为 2026-08-20。"""
    data = json.loads(_read("docs/屏蔽词字典.txt"))
    dups = []
    for section in ("chat", "media"):
        for cat in data[section]["categories"]:
            seen = set()
            for t in cat.get("terms", []):
                if t in seen:
                    dups.append((section, cat.get("id"), t))
                seen.add(t)
    _check("字典无重复词条", not dups, str(dups))
    assert not dups
    ok = data["meta"]["updated_at"] == "2026-08-20"
    _check("字典 meta 时间戳更新", ok, data["meta"]["updated_at"])
    assert ok


# ── pack 封装修复 ────────────────────────────────────────────────────

def test_setup_nsi_compiles_after_fixes():
    """P1：setup.nsi 不再使用 NSIS 不存在的 MB_ICONWARNING 常量（原写法
    安装器编译失败）；含 cmd /c 执行注册脚本、错误码检查、服务状态校验、
    防火墙规则、NoModify/NoRepair、崩溃自动重启、PIP_INDEX_URL、
    .gitattributes 排除。"""
    src = _read("pack/setup.nsi")
    checks = {
        "cmd /c 包裹注册脚本": 'cmd /c ""$INSTDIR\\register-service.bat""' in src,
        "注册失败错误码提示": 'Service registration script failed (exit code $0)' in src,
        "无 MB_ICONWARNING": "MB_ICONWARNING" not in src,
        "崩溃自动重启": 'AppExit Default Restart' in src,
        "防火墙入站规则": 'netsh advfirewall firewall add rule name="AI Teaching Platform Backend"' in src,
        "卸载删防火墙": 'firewall delete rule name="AI Teaching Platform Backend"' in src,
        "NoModify": 'WriteRegDWORD ${PRODUCT_UNINST_ROOT_KEY} "${PRODUCT_UNINST_KEY}" "NoModify" 1' in src,
        "PIP_INDEX_URL 优先": 'ReadEnvStr $R0 "PIP_INDEX_URL"' in src,
        ".gitattributes 排除": '/x ".gitattributes"' in src,
        "服务已存在先移除": 'sc query AI-Teaching-Backend >nul 2>&1' in src,
        # V5.0.5：run-state 校验由 cmd/sc query 管道改为 PowerShell 单命令——
        # nsExec 内嵌 cmd 管道在 NSIS 下解析崩溃（每轮误报 NOT running，实测事故）
        "启动后 RUNNING 校验": 'ServiceControllerStatus]::Running' in src
                               and 'Get-Service AI-Teaching-Backend' in src,
        "Python 版本校验": 'sys.version_info >= (3, 11)' in src,
        "端口占用检测": 'netstat -ano | findstr :8000' in src,
    }
    for name, ok in checks.items():
        _check(f"setup.nsi: {name}", ok)
        assert ok, name


def test_service_bats_elevation_and_errorlevel():
    """P1：install-service/uninstall-service 提权检查 + nssm/sc 错误码检查——
    非提权运行时原实现不中断且结尾仍打印 [OK]。"""
    for rel in ("pack/install-service.bat", "pack/uninstall-service.bat"):
        src = _read(rel)
        ok = "net session >nul 2>&1" in src
        _check(f"{rel} 提权检查", ok)
        assert ok
    src = _read("pack/install-service.bat")
    ok = "nssm install errorlevel" in src
    _check("install-service 错误码检查", ok)
    assert ok
    src = _read("pack/uninstall-service.bat")
    ok = "Service removal FAILED" in src
    _check("uninstall-service 错误码检查", ok)
    assert ok


def test_packing_guide_nginx_wording():
    """P3：打包指南 nginx 措辞修正——根目录 nginx.conf 为 Docker 专用，
    Windows 生产用包内 docs/AI-Teaching-Platform-*.conf。"""
    src = _read("pack/打包指南.txt")
    ok = "Docker Compose 容器挂载专用" in src
    _check("打包指南 nginx 措辞", ok)
    assert ok