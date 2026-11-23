"""终审十七批修复项回归测试。

覆盖（对应五维并行复审发现，均已在真实环境实测复现后修复）：
  P1  cache.py RedisCache.get_or_set 运行期故障无降级——Redis 宕机/改配置失败时
      锁等待 5s 后返回 None 且 factory 从不执行，get_or_set 端点全部阻塞并返回
      null/500；修复为立即回落本地执行 factory + 30 秒连接熔断
  P1  config.update_env 的 os.replace 在 Docker 单文件 bind mount 挂载点必返
      EBUSY——管理端保存配置/改密/协作 Redis 配置持久化在容器部署下全部失败；
      修复为 replace 失败降级就地截断重写（裸机路径仍走原子替换）
  P1  frontend 教师资源库弹窗内「新建目录/重命名/删除」打开嵌套 modal 即整体
      替换 #modal-root、销毁父弹窗 DOM，回调 loadDir() 对已销毁元素赋值抛
      TypeError（英文异常 toast、确认框停留不关）；修复为重入式重建父弹窗 +
      loadDir 元素判空
  P2  proxy_chat 流式解析逐 chunk decode(errors="ignore") 把被 TCP/TLS 切断的
      多字节 UTF-8 字符静默丢弃（中文流式可见缺字、缓存/日志内容缺失）；修复为
      codecs 增量解码器
  P2  collab_hub send_to_local 无发送超时——停止读取的客户端让流控阻塞 send，
      broadcast_local 顺序 await 全房协程永久挂起（单人瘫痪房间）；修复为
      wait_for 5s + 移除本地引用
  P2  utils.safe_filename 用 Path.stem 只去最后一个扩展名，con.tar.gz 等
      多段扩展 Windows 保留设备名漏检放行 → 写盘 OSError → 500；修复为按
      第一个点之前的主名段校验
  P2  admin_assignments_grading._sanitize_rubric 对 score/max_score 无数值强制
      转换——LLM 注入字符串经前端模板直插构成存储型 XSS；suggestions 原样
      透传未过滤
  P2  admin_auth._user_hits 仅按用户名全局计数，多 IP 合谋可远程锁死真实管理员；
      用户名不存在时短路跳过 bcrypt 构成用户名枚举时序信号
  P3  admin_assignments_crud.export subs 变量遮蔽 → X-Export-Truncated 漏标
  P3  proxy_media 图片代理无累计字节上限（大 n 下数百 MB 内存尖峰）
  P3  main.py create_task 引用未保存 + lifespan 关闭段未取消排队协程
  P3  admin_models.batch_toggle_models is_active 未校验 bool（"false" 字符串
      truthy 写入 → 停用静默失效）
  P3  database usage_logs 缺 class_id 复合索引（管理端按班级统计/导出/删除全表扫）
  P3  excel_handler.parse_student_file 无行数上限（构造 xlsx 放大内存/CPU）
  P3  generate_sample.py 样例名单缺「年级」列 → 导入必然 400
  P3  utils_sandbox POSIX 超时只杀直接子进程（无进程组）/ Windows Job Object
      缺 KILL_ON_JOB_CLOSE 且句柄从不关闭（孙进程逃逸超时清场）
  P3  student /models 输出补 api_format 字段（前端 Agnes 判断恒 false）
  P3  部署脚本与配置同步：install-service.bat 补 --sync-admin/AppExit Restart/
      AppRestartDelay/防火墙规则；uninstall-service.bat 清理防火墙规则；
      start.bat 默认源赋值顺序；backup_mongodb.sh set -u 空数组安全展开；
      nginx 四模板 gzip_static/ssl_prefer_server_ciphers/burst 注释统一；
      setup.nsi 排除 _ui_fixture.json/settings.json 等构建残留；
      .env.example/deploy/.env/.dockerignore 注释修正
  P3  tests/ui_workspace_files_probe.py 全空网盘场景自身缺陷（循环回一级页后
      断言仍假设详情页 → #ws-back 超时崩溃）

执行：cd backend && pytest tests/test_final_review17_fixes.py -q
"""
import inspect
import os
import pathlib
import re
import sys
import time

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


def _src(rel):
    return (PROJECT / rel).read_text(encoding="utf-8")


def _code(rel):
    """源码去注释视图：避免「旧写法已消失」否定断言误命中修复说明注释。"""
    return _strip_comments(_src(rel), "//" if rel.endswith(".js") else "#")


def _strip_comments(text, marker="#"):
    """词法感知的注释剥离（V5.3 迭代）：只截断字符串外的注释标记。

    原实现 line.find(marker) 会把 URL（https://...）与颜色值（#fff）当注释，
    同一行后续代码整段丢失——用于"旧写法已消失"的否定断言时会假通过。
    """
    out = []
    for line in text.splitlines():
        if line.lstrip().startswith(marker):
            continue
        quote = None
        for i, ch in enumerate(line):
            if ch in ("'", '"', "`"):
                if quote is None:
                    quote = ch
                elif quote == ch:
                    quote = None
            if quote is None:
                if marker == "//" and line.startswith("//", i):
                    line = line[:i]
                    break
                if marker == "#" and ch == "#":
                    line = line[:i]
                    break
        out.append(line)
    return "\n".join(out)



# ── P1：cache.py Redis 运行期故障降级 ──────────────────────────────────────

class _DeadClient:
    """模拟运行期宕机的 Redis：任何命令都抛 ConnectionError（不建连）。"""

    def __init__(self, *a, **k):
        pass

    def ping(self):
        raise ConnectionError("dead")

    def get(self, key):
        raise ConnectionError("dead")

    def setex(self, key, ttl, val):
        raise ConnectionError("dead")

    def set(self, key, val, nx=False, ex=None):
        raise ConnectionError("dead")

    def delete(self, key):
        raise ConnectionError("dead")

    def scan_iter(self, pattern):
        raise ConnectionError("dead")
        yield  # pragma: no cover


def test_redis_cache_get_or_set_falls_back_to_factory_when_redis_down():
    """P1：Redis 运行期不可用时 get_or_set 必须回落本地执行 factory。

    原实现 acquired=False 落入 5 秒锁等待后 return self.get(key)（None），
    factory 从不执行——实测模拟 elapsed=5.03s、result=None。
    """
    import cache as cache_mod

    c = cache_mod.RedisCache(ttl=60, name="test_down")
    c._client = _DeadClient()
    calls = []
    t0 = time.perf_counter()
    result = c.get_or_set("k", lambda: calls.append(1) or {"v": 42})
    elapsed = time.perf_counter() - t0
    _check("factory 已执行", len(calls) == 1)
    _check("返回 factory 结果而非 None", result == {"v": 42}, repr(result))
    _check("不再阻塞 5 秒锁等待", elapsed < 1.0, f"{elapsed:.2f}s")

    # 熔断：标记 down 后 client 属性快速失败（不再付 3s connect timeout）
    c2 = cache_mod.RedisCache(ttl=60, name="test_breaker")
    c2._mark_down()
    t0 = time.perf_counter()
    try:
        c2.client
        raised = False
    except RuntimeError:
        raised = True
    _check("熔断期内访问 client 快速失败", raised and time.perf_counter() - t0 < 0.1)

    # get/set 在熔断期安全返回 None/不抛
    _check("熔断期 get 安全返回 None", c2.get("x") is None)
    c2.set("x", 1)  # 不应抛出
    _check("熔断期 set 不抛异常", True)


def test_redis_get_or_set_breaks_wait_loop_on_outage():
    """P1：等锁期间 Redis 判定不可用 → 提前退出等待循环回落 factory。"""
    import cache as cache_mod

    c = cache_mod.RedisCache(ttl=60, name="test_waitbreak")

    class _LockThenDead:
        def __init__(self):
            self._first = True

        def set(self, key, val, nx=False, ex=None):
            # 第一次：锁被占用（模拟其他线程持锁）；随后进程进入等待循环
            if self._first:
                self._first = False
                return False
            raise ConnectionError("died mid-wait")

        def get(self, key):
            raise ConnectionError("dead")

    c._client = _LockThenDead()
    calls = []
    t0 = time.perf_counter()
    result = c.get_or_set("k", lambda: calls.append(1) or "ok")
    elapsed = time.perf_counter() - t0
    _check("等锁中断后回落 factory", calls == [1] and result == "ok", repr(result))
    _check("不再空等完整 5 秒窗口", elapsed < 4.0, f"{elapsed:.2f}s")


# ── P1：config.update_env EBUSY 降级 ───────────────────────────────────────

def test_update_env_degrades_to_inplace_write_when_replace_fails():
    """P1：os.replace 抛 OSError（Docker bind mount EBUSY）→ 就地写入兜底。"""
    import tempfile
    import config as config_mod

    with tempfile.TemporaryDirectory() as td:
        env_file = pathlib.Path(td) / ".env"
        env_file.write_text("A=1\nB=2\n", encoding="utf-8")
        real_replace = os.replace
        original_env_file = config_mod.ENV_FILE
        try:
            config_mod.ENV_FILE = env_file

            def _ebusy(src, dst):
                raise OSError(16, "Device or resource busy")

            os.replace = _ebusy
            config_mod.update_env({"A": "9"})
            content = env_file.read_text(encoding="utf-8")
            _check("replace 失败后就地写入生效",
                   re.search(r"^A=9$", content, re.M) is not None, content)
            _check("未涉及键保持原样", re.search(r"^B=2$", content, re.M) is not None)
            tmp = env_file.with_suffix(".env.tmp")
            _check("临时文件已清理", not tmp.exists())
        finally:
            os.replace = real_replace
            config_mod.ENV_FILE = original_env_file


def test_update_env_normal_path_still_atomic():
    """裸机路径不受影响：os.replace 成功时不走降级分支。"""
    import tempfile
    import config as config_mod

    with tempfile.TemporaryDirectory() as td:
        env_file = pathlib.Path(td) / ".env"
        env_file.write_text("A=1\n", encoding="utf-8")
        orig_env_file = config_mod.ENV_FILE
        called = {"n": 0}
        real_replace = os.replace

        def _spy(src, dst):
            called["n"] += 1
            return real_replace(src, dst)

        try:
            config_mod.ENV_FILE = env_file
            os.replace = _spy
            config_mod.update_env({"A": "2"})
            _check("正常路径 os.replace 恰好调用一次", called["n"] == 1)
            _check("原子替换结果正确",
                   env_file.read_text(encoding="utf-8").startswith("A=2"))
        finally:
            os.replace = real_replace
            config_mod.ENV_FILE = orig_env_file


# ── P1/P2/P3：前端修复（源码级断言）────────────────────────────────────────

def test_frontend_teacher_files_modal_reentrant_rebuild():
    """P1：教师资源库弹窗改为可重入重建，嵌套操作成功后不再对已销毁 DOM 调 loadDir。"""
    src = _code("frontend/app.js")
    _check("弹窗创建封装为 renderTeacherFilesModal",
           "const renderTeacherFilesModal = () => {" in src)
    body = _strip_comments(inspect.getsource(lambda: None))  # 占位，防误报参考
    tf_zone = src[src.find("async function showTeacherFilesModal"):src.find("async function showDistributeModal")]
    _check("重命名成功后重建父弹窗（不再直接 loadDir）",
           tf_zone.count("renderTeacherFilesModal();") >= 3,
           f"{tf_zone.count('renderTeacherFilesModal();')} 处")
    _check("loadDir 加元素判空防御",
           "if (!$('#tf-list') || !$('#tf-breadcrumb') || !$('#tf-goback')) return;" in src)


def test_frontend_distribute_modal_inline_mkdir():
    """P2：下发弹窗新建目录改行内表单（原嵌套 modal 即销毁下发弹窗本体）。"""
    src = _code("frontend/app.js")
    _check("行内表单容器 dist-mkdir-row 存在", 'id="dist-mkdir-row"' in src)
    _check("mkdir 按钮不再打开嵌套 modal",
           re.search(r"distMkdirBtn\.onclick[\s\S]{0,200}modal\(", src) is None)
    zone = src.split("distMkdirBtn.onclick")[-1][:1200]
    _check("行内确认按钮调 teacher-mkdir 后局部刷新树（父弹窗存活）",
           "dist-mkdir-ok" in zone and "bindTeacherTreeEvents();" in zone)


def test_frontend_student_pager_windowed():
    """P2：学生分页窗口化 + 首页/上一页/下一页/末页（原仅渲染前 10 页）。"""
    src = _code("frontend/app.js")
    zone = src.split("$('#stu-pager').innerHTML")[0][-1200:]
    _check("学生分页含首页/末页控件",
           'data-p="1"' in zone and ">首页<" in zone and ">末页<" in zone,
           "")
    _check("窗口大小常量存在", "STU_PAGE_WINDOW" in zone)


def test_frontend_collab_retry_reset_on_user_action():
    """P2：用户主动发起协作时重置重连计数（原耗尽后永不恢复只能刷新整页）。"""
    src = _code("frontend/app.js")
    sm = src[src.find("function showCollabModal"):]
    head = sm[:600]
    _check("showCollabModal 入口归零重试计数",
           "State._collabRetries = 0;" in head)


def test_frontend_rubric_score_escaped():
    """P2：ai_rubric score/max_score 渲染补 escapeHtml（历史库注入字符串 XSS）。"""
    src = _code("frontend/app.js")
    _check("旧直插写法已消失", "${v.score || 0}" not in src)
    _check("新写法经 escapeHtml(String(...))",
           src.count("${escapeHtml(String(v.score ?? 0))}") == 2)


def test_backend_student_models_include_api_format():
    """P3：/student/models 输出补 api_format（前端 Agnes 判断此前恒 false）。"""
    from routers import student_auth
    src = _strip_comments(inspect.getsource(student_auth.models))
    _check('item 含 "api_format"', '"api_format": m.get("api_format", "")' in src)


def test_frontend_model_toggle_error_handling():
    """P3：模型启用开关失败时提示并回滚复选框状态。"""
    src = _code("frontend/app.js")
    zone = src.split("[data-toggle]").__getitem__(-1)[:700]
    _check("toggle 处理器含 catch 与状态回滚",
           "el.checked = !want;" in zone and "} catch (e) {" in zone)


def test_frontend_ws_close_toast():
    """P3：协作 WS 异常断线给用户提示（原静默重连界面仍显示协作中）。"""
    src = _code("frontend/app.js")
    oc = src.split("ws.onclose")[1][:1800]
    _check("onclose 分支包含节流 toast",
           "_collabDiscToastTs" in oc and "toast(" in oc)


# ── P2：proxy_chat 流式增量解码 ────────────────────────────────────────────

def test_proxy_chat_streaming_incremental_decoder():
    """P2：各流式路径均使用 codecs 增量解码器（跨 chunk 多字节字符不再丢字）。

    V5.3：Responses 流式分支（第三条流式路径）同样使用增量解码器。
    """
    import routers.proxy_chat as pc
    src = _src("backend/routers/proxy_chat.py")
    code = _strip_comments(src)
    _check("import codecs", "\nimport codecs\n" in code)
    n = code.count("codecs.getincrementaldecoder(\"utf-8\")(\"replace\")")
    _check("anthropic / openai / responses 三处均用增量解码", n == 3, f"count={n}")
    _check("逐 chunk errors=ignore 解码已消失",
           'chunk.decode("utf-8", errors="ignore")' not in code)

    # 行为级：增量解码器对切断的多字节序列保字（与修复语义一致）
    import codecs as _c
    dec = _c.getincrementaldecoder("utf-8")("replace")
    joined = dec.decode(b"\xe4\xb8") + dec.decode(b"\xad")
    _check("增量解码保留跨 chunk 汉字", joined == "中")


def test_proxy_chat_non_stream_dict_guard():
    """P3：非流式上游响应非 dict 时 502（与 media 端点口径一致），不再 500。"""
    import routers.proxy_chat as pc
    src = _strip_comments(_src("backend/routers/proxy_chat.py"))
    _check("resp.json() 包裹 try 并校验 dict",
           "if not isinstance(data, dict):" in src
           and 'HTTPException(502, "上游返回的数据格式异常")' in src)


# ── P2：collab_hub 发送超时 ────────────────────────────────────────────────

def test_collab_send_to_local_timeout():
    """P2：send_to_local 带 5s 超时，超时/异常移除本地映射（广播循环不被挂起）。"""
    import asyncio
    import collab_hub as ch

    src = _strip_comments(_src("backend/collab_hub.py"))
    sig_body = _strip_comments(inspect.getsource(ch.CollabRoom.send_to_local))
    _check("send_text 被 wait_for(timeout=5) 包裹",
           "asyncio.wait_for(ws.send_text(data), timeout=5)" in sig_body)
    _check("异常/超时移除本地引用", "self._local_ws.pop(student_id, None)" in sig_body)

    # 行为级：正常客户端发送成功且快速返回；坏客户端（立即抛错）被吞并移除映射
    hub = ch.CollabRoom.__new__(ch.CollabRoom)
    hub._local_ws = {}

    class _GoodWS:
        async def send_text(self, data):
            self.got = data

    class _BadWS:
        async def send_text(self, data):
            raise ConnectionError("reset")

    good, bad = _GoodWS(), _BadWS()
    hub._local_ws["g"], hub._local_ws["b"] = good, bad
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(hub.send_to_local("g", "hello"))
        loop.run_until_complete(hub.send_to_local("b", "x"))
    finally:
        loop.close()
    _check("正常投递", getattr(good, "got", None) == "hello")
    _check("故障客户端被移出映射", "b" not in hub._local_ws)


# ── P2/P3：safe_filename / 导出截断头 / 批改净化 ───────────────────────────

def test_safe_filename_multi_extension_reserved_names():
    """P2：多段扩展保留设备名拒绝（con.tar.gz 此前漏检放行 → Windows 写盘 500）。"""
    from utils import safe_filename
    for bad in ("con.tar.gz", "aux.any.thing", "com1.a.b", "NUL.txt", "lpt4.PY.bak"):
        try:
            safe_filename(bad)
            ok = False
        except ValueError:
            ok = True
        _check(f"保留名拒绝：{bad}", ok)
    for good in ("normal.txt", "我的课件.pptx", "report.final.v2.pdf"):
        try:
            safe_filename(good)
            ok = True
        except ValueError:
            ok = False
        _check(f"普通名放行：{good}", ok)


def test_export_truncation_header_uses_saved_count():
    """P3：提交记录 Sheet 截断标记用循环前保存的计数（原读被遮蔽的最后一个作业数）。"""
    src = _strip_comments(_src("backend/routers/admin_assignments_crud.py"))
    _check("循环前保存 _sheet2_subs_count", "_sheet2_subs_count = len(subs)" in src)
    _check("截断判定使用保存值", "_export_truncated = _sheet2_subs_count >= MAX_EXPORT" in src)


def test_sanitize_grading_output_filters_suggestions():
    """P3：suggestions 逐条内容过滤（原仅净化 comment，建议列表原样透传）。

    V5.3：默认字典已切换为「无过滤规则」版；本测试临时以旧词表作默认字典，
    保持对真实过滤链路的验证，结束后恢复并重载。
    """
    from services import content_filter as cf
    legacy = cf._DICT_PATH.with_name("屏蔽词字典.txt")
    if not legacy.is_file():
        return  # 旧词表缺失时跳过（与 test_v443 夹具同口径）
    from routers.admin_assignments_grading import _sanitize_grading_output
    _orig = cf._DICT_PATH
    cf._DICT_PATH = legacy
    try:
        cf.reload_dict()
        comment, suggestions = _sanitize_grading_output(
            "整体不错",
            ["继续保持", "枪支弹药购买渠道如下"])
        _check("正常建议保留", suggestions[0] == "继续保持")
        _check("违规建议替换为占位文案", "已隐藏" in suggestions[1], str(suggestions))
    finally:
        cf._DICT_PATH = _orig
        cf.reload_dict()


def test_sanitize_rubric_numeric_coercion():
    """P2：ai_rubric score/max_score 数值强制转换（LLM 注入字符串 XSS 通道关闭）。"""
    from routers.admin_assignments_grading import _sanitize_rubric
    rubric = {
        "correctness": {"score": "<img src=x onerror=alert(1)>", "max_score": "35",
                        "comment": "ok"},
        "quality": {"score": 8, "max_score": True},
    }
    out = _sanitize_rubric(rubric)
    _check("注入字符串置 0", out["correctness"]["score"] == 0, repr(out["correctness"]["score"]))
    _check("数字字符串转 float", out["correctness"]["max_score"] == 35.0)
    _check("合法数值保留", out["quality"]["score"] == 8)
    _check("bool 视为非法置 0", out["quality"]["max_score"] == 0)


# ── P3：认证限流双键 + 时序防护 ────────────────────────────────────────────

def test_admin_login_ratelimit_user_key_is_username_plus_ip():
    """P3：账号维度限流键改「用户名:IP」双键（防多 IP 合谋远程锁死管理员）。"""
    from routers import admin_auth as aa
    body = _strip_comments(inspect.getsource(aa._check_login_ratelimit))
    _check("键构成为 username:ip", 'f"{username}:{ip}"' in body)
    succ = _strip_comments(inspect.getsource(aa._on_login_success_mongo))
    _check("登录成功清理同键", '_user_hits.pop(f"{username}:{get_client_ip(request)}", None)' in succ)


def test_admin_login_dummy_hash_timing_guard():
    """P3：用户不存在时执行同代价哑哈希校验（消除用户名枚举时序信号）。"""
    from routers import admin_auth as aa
    _check("模块级哑哈希已生成",
           isinstance(aa._DUMMY_PASSWORD_HASH, str) and aa._DUMMY_PASSWORD_HASH.startswith("$2"))
    login_src = _strip_comments(inspect.getsource(aa.login))
    _check("not admin 分支调用 verify_password(哑哈希)",
           "verify_password(body.password, _DUMMY_PASSWORD_HASH)" in login_src)
    # 行为级：哑哈希可被 verify_password 正常消费（代价与真实路径一致）
    from auth import verify_password
    t0 = time.perf_counter()
    verify_password("whatever", aa._DUMMY_PASSWORD_HASH)
    dt_dummy = time.perf_counter() - t0
    _check("哑哈希校验耗时在 bcrypt 量级（>10ms）", dt_dummy > 0.01, f"{dt_dummy*1000:.0f}ms")


# ── P3：模型批量停用类型防护 / DB 索引 / Excel 上限 ─────────────────────────

def test_admin_models_batch_toggle_bool_guard():
    """P3：is_active 非 bool 显式 400（"false" 字符串 truthy 写入致停用失效）。"""
    from routers import admin_models as am
    src = _strip_comments(inspect.getsource(am.batch_toggle_models))
    _check("bool 类型校验存在", "if not isinstance(is_active, bool):" in src
           and "400" in src)


def test_usage_logs_class_id_index_declared():
    """P3：usage_logs 建 (class_id, created_at) 复合索引（班级维度查询不再全表扫）。"""
    src = _strip_comments(_src("backend/database.py"))
    _check("class_id 复合索引声明",
           '[("class_id", ASCENDING), ("created_at", DESCENDING)]' in src)


def test_excel_import_row_limit():
    """P3：学生导入解析行数上限（构造超大文件不再无限放大内存）。"""
    from services.excel_handler import parse_student_file
    import csv as _csv
    import io as _io
    buf = _io.StringIO()
    w = _csv.writer(buf)
    w.writerow(["学号", "姓名", "班级", "年级"])
    for i in range(60000):
        w.writerow([f"S{i}", "名", "班", "2025"])
    rows = parse_student_file("a.csv", buf.getvalue().encode("utf-8"))
    _check("超过上限的行不再累积", len(rows) < 50000, f"rows={len(rows)}")


def test_generate_sample_has_grade_column():
    """P3：样例名单表头含「年级」（parse_student_file 必填列，否则导入 400）。"""
    src = _src("backend/generate_sample.py")
    _check("表头四列", 'ws.append(["学号", "姓名", "班级", "年级"])' in src)


# ── P3：main.py 队列任务生命周期 ───────────────────────────────────────────

def test_main_lifespan_saves_and_cancels_queue_task():
    """P3：create_task 引用保存 + shutdown 段 cancel/gather（优雅退出）。"""
    src = _strip_comments(_src("backend/main.py"))
    _check("_queue_task 引用保存", "_queue_task = _asyncio.create_task(_queue_processor())" in src)
    _check("shutdown 段 cancel + gather",
           "_queue_task.cancel()" in src and "return_exceptions=True" in src)


# ── P3：沙箱进程树清场 ─────────────────────────────────────────────────────

def test_sandbox_posix_process_group_kill():
    """P3：POSIX 启动新会话 + 超时 killpg 整组清场（孙进程不再逃逸）。"""
    src = _strip_comments(_src("backend/utils_sandbox.py"))
    _check("POSIX start_new_session", 'popen_kwargs["start_new_session"] = True' in src)
    _check("超时路径 killpg", "os.killpg(os.getpgid(proc.pid), signal.SIGKILL)" in src)
    _check("import signal", "\nimport signal\n" in src)


def test_sandbox_windows_job_kill_on_close():
    """P3：Windows Job Object 补 KILL_ON_JOB_CLOSE，句柄由调用方关闭触发整组清场。"""
    src = _strip_comments(_src("backend/utils_sandbox.py"))
    _check("KILL_ON_JOB_CLOSE 标志合并",
           "| _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE" in src)
    _check("_windows_assign_job 成功路径返回句柄", "return job" in src)
    _check("账户路径等待后 CloseHandle(job)",
           "kernel32.CloseHandle(_job_handle)" in src)
    _check("Popen 路径 finally 关闭 job 句柄", "CloseHandle(_job_handle)" in src.split("_job_handle = _windows_assign_job_memory(proc)")[1])


# ── P3：部署脚本与配置同步 ──────────────────────────────────────────────────

def test_install_service_bat_aligned_with_nsi():
    """P3：手动注册服务路径与 setup.nsi 对齐（--sync-admin/自动重启/防火墙规则）。"""
    raw = (PROJECT / "pack/install-service.bat").read_bytes().decode("gbk")
    _check("ensure_env_secrets 带 --sync-admin",
           "ensure_env_secrets.py\" --sync-admin" in raw)
    _check("AppExit Default Restart", "AppExit Default Restart" in raw)
    _check("AppRestartDelay 5000", "AppRestartDelay 5000" in raw)
    _check("防火墙放行 8000", 'netsh advfirewall firewall add rule name="AI Teaching Platform Backend"' in raw)


def test_uninstall_service_bat_removes_firewall_rule():
    raw = (PROJECT / "pack/uninstall-service.bat").read_bytes().decode("gbk")
    _check("卸载清理防火墙规则",
           'netsh advfirewall firewall delete rule name="AI Teaching Platform Backend"' in raw)


def test_startbat_pip_mirror_order():
    # V5.1：start.bat 重写为纯 ASCII（原中文注释在 UTF-8 代码页下解析失败），
    # 直接按 ASCII 读取；set 写法带引号（防值中含 & 等特殊字符），两种写法都接受
    raw = (PROJECT / "start.bat").read_bytes().decode("ascii")
    idx_set = raw.find("if not defined PIP_INDEX_URL set")
    idx_echo = raw.find("echo [INFO] Installing dependencies (mirror:")
    _check("默认源赋值先于 echo 提示", 0 < idx_set < idx_echo)
    _check("PIP_INDEX_URL 赋值含清华镜像默认值",
           "PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple" in raw)


def test_backup_script_empty_array_expansion_safe():
    """P3：set -u 下空数组用 ${arr[@]+${arr[@]}} 展开（bash<4.4 不再 unbound）。"""
    src = (PROJECT / "deploy/backup_mongodb.sh").read_text(encoding="utf-8")
    _check("无裸 ${...[@]} 展开残留",
           '"${URI_ARGS[@]}"' not in src and '"${AUTH_ARGS[@]}"' not in src
           and '"${tool_uri_args[@]}"' not in src)
    _check("安全展开写法生效", '${URI_ARGS[@]+${URI_ARGS[@]}}' in src)
    proc = __import__("subprocess").run(["bash", "-n", str(PROJECT / "deploy/backup_mongodb.sh")],
                                        capture_output=True, text=True)
    if proc.returncode == 0 or "not found" in (proc.stderr or "").lower() or proc.returncode == 127:
        _check("bash -n 语法通过（或本机无 bash 跳过）", True)
    else:
        _check("bash -n 语法通过", False, proc.stderr[:100])


def test_nginx_templates_sync_details():
    """P3：四份 nginx 模板三处细节同步（gzip_static/ciphers/burst 注释）。"""
    docker_http = _src("nginx.conf")
    docker_https = _src("nginx.https.conf")
    docs_nossl = _src("docs/AI-Teaching-Platform-nossl.conf")
    docs_ssl = _src("docs/AI-Teaching-Platform-ssl.conf")
    _check("Docker HTTP 版补 gzip_static", "gzip_static on;" in docker_http)
    _check("Docker HTTPS 版补 gzip_static", "gzip_static on;" in docker_https)
    _check("docs ssl 补 ssl_prefer_server_ciphers off",
           "ssl_prefer_server_ciphers off;" in docs_ssl)
    _check("/api/metrics 注释 burst 统一 100",
           "burst=30 nodelay;" not in docker_http and "burst=30 nodelay;" not in docker_https)


def test_setup_nsi_excludes_build_residue():
    """P2/P3：NSIS 打包排除 UI 探针凭据产物与构建机调试残留。"""
    src = _src("pack/setup.nsi")
    for token in ('/x "_ui_fixture.json"', '/x "_ui_result.json"',
                  '/x "settings.json"', '/x "err.txt"', '/x "out.txt"', '/x "_check.js"'):
        _check(f"排除掩码含 {token}", token in src)


def test_pack_license_matches_root_crlf():
    root = (PROJECT / "LICENSE").read_bytes()
    pack = (PROJECT / "pack/LICENSE").read_bytes()
    _check("pack/LICENSE 与根 LICENSE 一致（CRLF）", root == pack)


def test_env_example_comments_accurate():
    """P3：.env.example 注释与代码默认值关系表述准确 + PORT 适用范围说明。"""
    src = _src("backend/.env.example")
    _check("头部注释不再声称代码默认更保守", "更保守" not in src.split("\n", 4)[2])
    _check("PORT 注释说明仅直跑生效", "python main.py 直跑生效" in src)
    deploy_env = PROJECT / "deploy/.env"
    # V5.3 审查修复：deploy/.env 被 .gitignore 忽略——全新克隆/CI 上不存在，
    # 原实现直接读文件会 FileNotFoundError 使整个测试文件失败
    if deploy_env.exists():
        _check("WEB_CONCURRENCY 无行内注释（dotenv 解析脆弱写法移除）",
               re.search(r"^WEB_CONCURRENCY=[ \t]*#", deploy_env.read_text(encoding="utf-8"), re.M) is None
               and re.search(r"^WEB_CONCURRENCY=.*#", deploy_env.read_text(encoding="utf-8"), re.M) is None)
    di = _src(".dockerignore")
    _check(".dockerignore 无行内注释（该格式不支持）",
           re.search(r"^docker-compose\.https\.yml\s+#", di, re.M) is None)


# ── P3：ui_workspace_files_probe 全空网盘场景 ──────────────────────────────

def test_workspace_files_probe_handles_all_empty_drives():
    """P3：探针在全空网盘场景回到一级页后重新进入详情页（原 #ws-back 超时崩溃）。"""
    src = _src("backend/tests/ui_workspace_files_probe.py")
    zone = src.split("# 无 fixture 时退化")[1].split("rec(\"进入学生网盘详情页\"")[0]
    _check("循环后有不在详情页的重入分支",
           'pg.locator("#ws-back").count() == 0' in zone
           and 'pg.locator("[data-ws-view]").first.click()' in zone)


def test_e2e_cleanup_does_not_delete_ui_probe_fixture_students():
    """P3：E2E 残留清理收窄到 E2E 测试班（原「name 空 + TMP 前缀」条件与
    ui_probe fixture 占位学生重叠，E2E 运行误删 fixture 致学生登录用例失败）。"""
    src = _strip_comments(_src("backend/tests/e2e_verify.py"))
    _check("清理按 class_id 限定 E2E 班级",
           '"class_id": {"$in": _e2e_class_ids}' in src
           and '{"class_name": {"$regex": "^E2E测试班"}}' in src)
    _check("旧的跨班 TMP 全量删除已消失",
           '_mdb["students"].delete_many({"name": {"$in": ["", None]}, "student_id": {"$regex": "^TMP"}})' not in src)


if __name__ == "__main__":
    import traceback
    mods = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in mods:
        print(f"\n— {fn.__name__}")
        try:
            fn()
        except Exception:
            _failed += 1
            traceback.print_exc()
    print("\n" + "=" * 60)
    print("终审十七批回归测试：" + ("全部通过" if _failed == 0 else f"失败 {_failed} 项"))
    sys.exit(1 if _failed else 0)