"""终审九批（最后一次全面审查）修复项回归测试。

覆盖：
  P0-1  docker-compose mongodb 补最小能力集（cap_add CHOWN/SETGID/SETUID）
  P0-2  docker-compose redis 显式 user: redis（绕过 gosu 降权的 AOF 写盘失败）
  P1-1  前端批量生成邀请码不再对 ObjectId 做一元 + 强转（NaN → null → 400）
  P1-2  docker-compose backend 挂载 ./frontend（/、/static/、/pptist/ 三处同源）
  P2-1  内容过滤 check_messages/check_text 移入线程池（不再阻塞事件循环）
  P2-1' deploy/.env 文件权限收紧（setup.sh chmod 600；update_env icacls 改
        SID 授权：补 SYSTEM——NSSM LocalSystem 服务重启可读；服务上下文
        名称解析失败不再致收紧静默失效）
  P3    协作容量预检 off-by-one / move_file 400 化 / .env 持久化失败提示 /
        MASTER_API_KEY 强度校验 / 批改退避释放信号量 / teacher_upload 异步写盘 /
        metrics 标签前缀修正 / 死代码删除 / 前端分页窗口化 / 卸载补 README.md

执行：cd backend && pytest tests/test_final_review9_fixes.py -q
"""
import os
import pathlib
import subprocess
import sys

BACKEND = pathlib.Path(__file__).resolve().parent.parent
PROJECT = BACKEND.parent
sys.path.insert(0, str(BACKEND))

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
    return (PROJECT / rel).read_text(encoding="utf-8")


def _read_yaml(rel):
    import yaml
    return yaml.safe_load((PROJECT / rel).read_text(encoding="utf-8"))


# ── P0：Docker 部署启动阻断修复 ─────────────────────────────────────────

def test_compose_mongodb_cap_add_minimal_set():
    """P0-1：mongo 官方镜像 entrypoint 以 root 启动，chown（CAP_CHOWN）+
    gosu（CAP_SETGID/SETUID）所需最小能力——cap_drop: ALL 下容器 crash-loop，
    backend 的 depends_on: service_healthy 永不满足，整条 Docker 链路不可用。"""
    data = _read_yaml("docker-compose.yml")
    mongo = data["services"]["mongodb"]
    caps = set(mongo.get("cap_add") or [])
    ok = {"CHOWN", "SETGID", "SETUID"} <= caps
    _check("mongodb cap_add 含 CHOWN/SETGID/SETUID", ok, str(sorted(caps)))
    assert ok


def test_compose_redis_runs_as_redis_user():
    """P0-2：redis 服务 command 以 sh -c 包裹（首参数非 redis-server），镜像
    entrypoint 不降权；cap_drop: ALL 下以 root（无 CAP_DAC_OVERRIDE）运行，
    --appendonly yes 写 /data 卷失败 crash-loop。显式 user: redis 后按镜像内
    属主 redis:redis 常规权限运行，保留 cap_drop 加固语义。"""
    data = _read_yaml("docker-compose.yml")
    redis_svc = data["services"]["redis"]
    ok = redis_svc.get("user") == "redis"
    _check("redis 服务显式 user: redis", ok, f"user={redis_svc.get('user')!r}")
    assert ok


def test_compose_backend_mounts_frontend():
    """P1-2：nginx /static/ 由宿主挂载实时提供，而 / 与 /pptist/ 代理到后端读
    镜像内烧录副本——三处来源不同源，宿主更新 frontend/ 即出现混合版本。"""
    data = _read_yaml("docker-compose.yml")
    vols = [v for v in data["services"]["backend"]["volumes"]
            if "frontend" in v]
    ok = any(v.startswith("./frontend:") for v in vols)
    _check("backend 卷挂载 ./frontend（三处同源）", ok, str(vols))
    assert ok


def test_compose_env_allow_override():
    """P3：ENV 允许被 deploy/.env 覆盖（默认仍 production）——原硬编码
    ENV=production 使调试 CORS 白名单行为时不可见地失效。"""
    data = _read_yaml("docker-compose.yml")
    envs = data["services"]["backend"]["environment"]
    ok = any(e == "ENV=${ENV:-production}" for e in envs)
    _check("backend ENV 可被 .env 覆盖", ok, str(envs))
    assert ok


# ── P1：前端批量生成邀请码（NaN 强转）───────────────────────────────────

def test_frontend_generate_codes_no_unary_plus():
    """P1-1：class_id 来自后端 ObjectId 的 24 位十六进制字符串，一元 + 强转
    得 NaN → JSON 序列化为 null → 后端恒返回 400，批量生成邀请码完全不可用。"""
    js = _read("frontend/app.js")
    # 绑定处（弹窗确认回调）与渲染处（data-gen="${c.id}"）必须保留字符串传递
    ok = "class_id: b.dataset.gen" in js
    _check("generate-codes 传字符串 class_id（无一元 +）", ok)
    assert ok
    ok = '+b.dataset.gen' not in js
    _check("不存在一元 + 强转残留", ok)
    assert ok


def test_frontend_conversation_table_escapes_student_id():
    """P3：对话记录表 student_id 单元格补转义（与同表其余列一致）。"""
    js = _read("frontend/app.js")
    ok = "<td>${escapeHtml(x.student_id)}</td>" in js
    _check("student_id 单元格已转义", ok)
    assert ok


def test_frontend_pagination_windowed():
    """P3：会话记录分页改为页码窗口（原逐页渲染按钮，数据量大时 DOM 线性膨胀）。"""
    js = _read("frontend/app.js")
    ok = "PAGE_WINDOW" in js and "首页" in js
    _check("分页已窗口化（PAGE_WINDOW + 首页/末页）", ok)
    assert ok


def test_frontend_dead_code_removed():
    """P3：cid 死代码与管理端附件预览 xls 不可达分支已删除。"""
    js = _read("frontend/app.js")
    ok = "(document.getElementById('sub-class-filter')||{}).value || ''" not in js
    _check("导出弹窗 cid 死代码已删", ok)
    assert ok
    # 管理端附件预览：xls 在 downloadOnlyExts3 提前 return（仅下载）且不在
    # jitExts 列表，旧 `let fileSrc = fullRaw;` + xls fetch 分支不可达——已删除。
    # （学生端 3 处 ext === 'xls' 为有效代码：后端 preview-url 恒返回
    # jit-viewer 模式，OLE2 复合文档必须 fetch 为 File 对象 JitViewer 才能解析）
    ok = "let fileSrc = fullRaw" not in js
    _check("管理端附件预览 xls 不可达分支已删", ok)
    assert ok


# ── P2：内容过滤移入线程池 ──────────────────────────────────────────────

def test_chat_filter_offloaded_to_thread():
    """P2-1：check_messages 对全部消息做 177 关键词 + 约 30 正则的纯 CPU 扫描
    （请求体上限 2MB），同步执行会阻塞事件循环——单 worker 部署下全站停顿。"""
    txt = _read("backend/routers/proxy_chat.py")
    ok = "await asyncio.to_thread(check_messages, messages, scene=\"chat\")" in txt
    _check("chat 过滤已移入线程池", ok)
    assert ok


def test_media_filter_offloaded_to_thread():
    """P2-1：proxy_media 四处 check_text 同步调用同步修复（图片/negative_prompt/
    音乐描述/歌词）。"""
    txt = _read("backend/routers/proxy_media.py")
    n = txt.count("await asyncio.to_thread(check_text")
    ok = n == 4
    _check("media 过滤 4 处均已移入线程池", ok, f"count={n}")
    assert ok


def test_teacher_upload_write_offloaded():
    """P3：teacher_upload 的 20MB 同步写盘移入线程池（async 路由不阻塞事件循环）。"""
    txt = _read("backend/routers/admin_workspace.py")
    ok = "await asyncio.to_thread(dest.write_bytes, content)" in txt
    _check("teacher_upload 异步写盘", ok)
    assert ok


def test_list_models_offloaded():
    """P3：list_models 的 model_cache.get_or_set 移入线程池（factory 内同步
    pymongo 查询 + SENTINEL 占位期 time.sleep 轮询均不阻塞事件循环）。"""
    txt = _read("backend/routers/proxy_chat.py")
    ok = "await asyncio.to_thread(model_cache.get_or_set" in txt
    _check("list_models 缓存读取移入线程池", ok)
    assert ok


# ── P3：后端逻辑修复 ────────────────────────────────────────────────────

def test_collab_capacity_precheck_off_by_one():
    """P3：容量预检 > 改为 >=，与后验口径一致——恰好满员（len == max+1）时
    预检直接拒绝，消除"加入→踢出"瞬时超员状态（且后验在房间被并发删除时
    会整体跳过，超员无法纠正）。"""
    txt = _read("backend/collab_hub.py")
    ok = "len(current_participants) >= max_collaborators + 1" in txt
    _check("协作容量预检 >=（满员直接拒绝）", ok)
    assert ok
    ok = "len(current_participants) > max_collaborators + 1" not in txt
    _check("预检不再使用 >", ok)
    assert ok


def test_move_file_illegal_path_400():
    """P3：把目录移入其自身/子目录此前抛 OSError → 500；现预检 400 + 兜底
    except OSError 转 400。"""
    txt = _read("backend/routers/student_workspace.py")
    ok = "dest.is_relative_to(target)" in txt
    _check("move_file 预检目录自包含", ok)
    assert ok
    ok = "except OSError as e:" in txt and "移动失败" in txt
    _check("move_file OSError 兜底转 400", ok)
    assert ok


def test_redis_env_persist_failure_surfaced():
    """P3：update_env 失败不再静默吞掉——记录日志并在响应返回 env_persisted，
    避免"保存成功但重启回退"的 DB/.env 永久不一致。"""
    txt = _read("backend/routers/admin_collab.py")
    ok = "env_persisted" in txt and "logger.exception" in txt
    _check("update_redis_settings .env 失败已提示", ok)
    assert ok


def test_master_api_key_strength_validation():
    """P3：MASTER_API_KEY 补长度 ≥16 / 无空白字符校验（原仅非空即写入）。"""
    txt = _read("backend/routers/admin_auth.py")
    ok = "len(body.master_api_key) < 16" in txt
    _check("MASTER_API_KEY 强度校验", ok)
    assert ok


def test_ai_grade_retry_releases_semaphore():
    """P3：批改重试退避 sleep 期间先释放信号量（不占用上游并发额度），
    sleep 后重新获取——上游持续 429/503 时不拖垮整个批改队列。"""
    txt = _read("backend/routers/admin_assignments_grading.py")
    ok = "_sem.release()" in txt and "_sem.acquire()" in txt
    _check("批改重试退避释放信号量", ok)
    assert ok


def test_metrics_path_label_prefix_fixed():
    """P3：_path_label 前缀 /metrics 改 /api/metrics——实际端点路径带 /api/，
    原前缀永不命中，metrics 端点指标标签退化为 other。"""
    txt = _read("backend/main.py")
    ok = '"/api/metrics"' in txt
    _check("metrics 标签前缀为 /api/metrics", ok)
    assert ok


def test_hourly_remaining_dead_code_removed():
    """P3：_get_hourly_remaining 全库无调用方（死代码），已删除。"""
    txt = _read("backend/routers/proxy_common.py")
    ok = "_get_hourly_remaining" not in txt
    _check("proxy_common 死代码已删", ok)
    assert ok


# ── 部署脚本 / 文档 / 打包 ───────────────────────────────────────────────

def test_backup_script_tmp_outdir():
    """P2：备份脚本容器内 mongodump 输出 /tmp/dump_tmp（容器根目录 /dump_tmp
    为 root 属主 0755，降权后的 mongodb 用户无法 mkdir，该分支恒失败）。"""
    txt = _read("deploy/backup_mongodb.sh")
    ok = "--out /tmp/dump_tmp" in txt and "rm -rf /tmp/dump_tmp" in txt
    _check("备份脚本输出目录改为 /tmp/dump_tmp", ok)
    assert ok


def test_windows_deploy_no_yjs():
    """P2：WINDOWS_DEPLOY 原宣称协作基于 Yjs CRDT——代码中无任何 Yjs
    （collab_hub.py 为自研 WebSocket cell 级同步协议），描述已更正。"""
    txt = _read("docs/WINDOWS_DEPLOY.md")
    ok = "Yjs" not in txt
    _check("WINDOWS_DEPLOY 无 Yjs 描述", ok)
    assert ok


def test_windows_deploy_origin_docs_consistent():
    """P2：17.1 节与 .env.example 口径统一——同源部署留空即可（推荐），
    仅前后端不同源时须配置白名单。"""
    txt = _read("docs/WINDOWS_DEPLOY.md")
    ok = "同源部署（nginx 托管前端 + 后端" in txt
    _check("WINDOWS_DEPLOY 17.1 同源留空口径", ok)
    assert ok


def test_setup_nsi_uninstall_readme():
    """P3：setup.nsi 卸载段补 Delete README.md——File /r 安装它但卸载未删，
    RMDir 因残留文件失败，遗留空安装目录。"""
    txt = _read("pack/setup.nsi")
    ok = 'Delete "$INSTDIR\\README.md"' in txt
    _check("setup.nsi 卸载删除 README.md", ok)
    assert ok


def test_license_unified_noncommercial():
    """P2（权利人裁定，2026-12-19 更新）：根 LICENSE 与 pack/LICENSE 统一为
    Non-Commercial 授权（代码）+ CC BY-NC 4.0（文档）——安装器
    （MUI_PAGE_LICENSE + File）展示/安装的即 pack/LICENSE，两份文本必须一致；
    前端页脚（app.js + index.html 静态回退）不再声明"仅供个人学习使用"。"""
    root_lic = _read("LICENSE")
    pack_lic = _read("pack/LICENSE")
    ok = pack_lic.strip() == root_lic.strip()
    _check("pack/LICENSE 与根 LICENSE 文本一致", ok)
    assert ok
    ok = "Non-Commercial" in pack_lic and "CC BY-NC 4.0" in pack_lic
    _check("pack/LICENSE 为 Non-Commercial + CC BY-NC 4.0 授权文本", ok)
    assert ok
    ok = "188878477@qq.com" in pack_lic
    _check("pack/LICENSE 含权利人联系邮箱", ok)
    assert ok
    js = _read("frontend/app.js")
    html = _read("frontend/index.html")
    ok = "仅供个人学习使用" not in js and "仅供个人学习使用" not in html
    _check("前端页脚已移除个人学习/商用限制声明", ok)
    assert ok
    # 2026-12-20 授权改版：页脚必须与 Non-Commercial 授权一致（此前为 MIT）
    ok = "以 MIT 协议开源" not in js and "以 MIT 协议开源" not in html
    _check("前端页脚已移除 MIT 字样", ok)
    assert ok
    ok = "师生免费" in js and "师生免费" in html and "188878477@qq.com" in js and "188878477@qq.com" in html
    _check("前端页脚已同步 Non-Commercial 授权与联系方式", ok)
    assert ok
    guide = _read("pack/打包指南.txt")
    ok = "Non-Commercial" in guide and "CC BY-NC 4.0" in guide
    _check("打包指南 LICENSE 描述已同步", ok)
    assert ok


def test_backend_modules_import_clean():
    """全部改动后端模块可导入（语法/导入回归）。"""
    import main  # noqa: F401
    import collab_hub  # noqa: F401
    import routers.proxy_chat  # noqa: F401
    import routers.proxy_media  # noqa: F401
    import routers.proxy_common  # noqa: F401
    import routers.student_workspace  # noqa: F401
    import routers.admin_collab  # noqa: F401
    import routers.admin_auth  # noqa: F401
    import routers.admin_assignments_grading  # noqa: F401
    import routers.admin_workspace  # noqa: F401
    _check("改动模块导入无异常", True)


# ── P2-1'（权限加固）：update_env 的 ACL 收紧 / setup.sh chmod 600 ───────

def test_update_env_tightens_acl_with_system_and_administrators():
    """update_env() 后 .env 必须去掉继承并显式授予 SYSTEM/Administrators。

    原实现（仅授权 USERNAME）的两处缺陷：NSSM 服务默认 LocalSystem 运行
    （install-service.bat 未设 ObjectName），收紧后服务重启读不到 .env；
    且 LocalSystem 进程的 USERNAME 为机器名/为空，名称解析失败会中止
    整条命令（rc!=0 不抛异常）——收紧静默失效。SID 授权两者皆免。
    """
    import config
    tmp = pathlib.Path(os.environ.get("TEMP", ".")) / "aitp_acl_test_env"
    tmp.write_text("ACL_TEST_MARKER=before\n", encoding="utf-8")
    marker = os.environ.get("ACL_TEST_MARKER")
    real_env_file = config.ENV_FILE
    config.ENV_FILE = tmp
    try:
        config.update_env({"ACL_TEST_MARKER": "after"})
        if os.name == "nt":
            r = subprocess.run(["icacls", str(tmp)],
                               capture_output=True, timeout=10)
            out = (r.stdout.decode("gbk", errors="replace")
                   + r.stderr.decode("gbk", errors="replace"))
            no_inherit = "(I)" not in out
            has_system = "S-1-5-18" in out or "SYSTEM" in out.upper()
            has_admins = "S-1-5-32-544" in out or "ADMINISTRATORS" in out.upper()
            _check("Windows：继承 ACE 全部剥离（无 (I)）", no_inherit,
                   out.strip().replace("\n", " | "))
            _check("Windows：显式授予 SYSTEM", has_system)
            _check("Windows：显式授予 Administrators", has_admins)
            assert no_inherit and has_system and has_admins
        else:
            mode = os.stat(tmp).st_mode & 0o777
            _check("Linux：chmod 600", mode == 0o600, f"mode={oct(mode)}")
            assert mode == 0o600
    finally:
        config.ENV_FILE = real_env_file
        if marker is None:
            os.environ.pop("ACL_TEST_MARKER", None)
        else:
            os.environ["ACL_TEST_MARKER"] = marker
        try:
            tmp.unlink()
        except OSError:
            pass


def test_update_env_replace_works_after_tightening():
    """收紧为 (R,W) 后再次 update_env 必须仍能 os.replace 覆盖目标。

    这是管理员第二次保存配置的真实路径——若收紧掩码过严（缺写/替换
    权限），保存配置会在 os.replace 处抛 PermissionError → 接口 500。
    """
    import config
    tmp = pathlib.Path(os.environ.get("TEMP", ".")) / "aitp_acl_test_env2"
    tmp.write_text("ACL_TEST_MARKER=round1\n", encoding="utf-8")
    marker = os.environ.get("ACL_TEST_MARKER")
    real_env_file = config.ENV_FILE
    config.ENV_FILE = tmp
    try:
        config.update_env({"ACL_TEST_MARKER": "round1"})   # 第一次写入 + 收紧
        config.update_env({"ACL_TEST_MARKER": "round2"})   # 收紧后再次覆盖
        content = tmp.read_text(encoding="utf-8")
        ok = ("ACL_TEST_MARKER=round2" in content
              and "ACL_TEST_MARKER=round1" not in content)
        _check("收紧后二次 os.replace 成功且内容正确", ok, content.strip())
        assert ok
    finally:
        config.ENV_FILE = real_env_file
        if marker is None:
            os.environ.pop("ACL_TEST_MARKER", None)
        else:
            os.environ["ACL_TEST_MARKER"] = marker
        try:
            tmp.unlink()
        except OSError:
            pass


def test_config_uses_sid_grants_not_name_only():
    """config.py 的 icacls 必须包含 SYSTEM/Administrators 的 SID 授权。"""
    src = (BACKEND / "config.py").read_text(encoding="utf-8")
    ok = "*S-1-5-18:(R,W)" in src and "*S-1-5-32-544:(R,W)" in src
    _check("config.py 含 *S-1-5-18 与 *S-1-5-32-544 SID 授权", ok)
    assert ok


def test_setup_sh_chmods_env_600():
    """setup.sh 必须对 deploy/.env 无条件 chmod 600（Linux 创建期收紧）。"""
    src = (BACKEND.parent / "setup.sh").read_text(encoding="utf-8")
    ok = "chmod 600 deploy/.env" in src
    _check("setup.sh 含 chmod 600 deploy/.env", ok)
    assert ok


if __name__ == "__main__":
    print("=" * 60)
    print("终审九批修复回归")
    print("=" * 60)
    test_compose_mongodb_cap_add_minimal_set()
    test_compose_redis_runs_as_redis_user()
    test_compose_backend_mounts_frontend()
    test_compose_env_allow_override()
    test_frontend_generate_codes_no_unary_plus()
    test_frontend_conversation_table_escapes_student_id()
    test_frontend_pagination_windowed()
    test_frontend_dead_code_removed()
    test_chat_filter_offloaded_to_thread()
    test_media_filter_offloaded_to_thread()
    test_teacher_upload_write_offloaded()
    test_list_models_offloaded()
    test_collab_capacity_precheck_off_by_one()
    test_move_file_illegal_path_400()
    test_redis_env_persist_failure_surfaced()
    test_master_api_key_strength_validation()
    test_ai_grade_retry_releases_semaphore()
    test_metrics_path_label_prefix_fixed()
    test_hourly_remaining_dead_code_removed()
    test_backup_script_tmp_outdir()
    test_changelog_ninth_batch_numbers()
    test_windows_deploy_no_yjs()
    test_windows_deploy_origin_docs_consistent()
    test_setup_nsi_uninstall_readme()
    test_license_unified_mit()
    test_backend_modules_import_clean()
    test_update_env_tightens_acl_with_system_and_administrators()
    test_update_env_replace_works_after_tightening()
    test_config_uses_sid_grants_not_name_only()
    test_setup_sh_chmods_env_600()
    print("=" * 60)
    print(f"终审九批修复回归：{'全部通过' if _failed == 0 else f'{_failed} 项失败'}")
    sys.exit(1 if _failed else 0)