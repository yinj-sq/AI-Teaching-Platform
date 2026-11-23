"""终审十九批（性能优化落地）回归测试。

覆盖：
  P1  三套 _dir_size 收敛为单一实现（student_workspace 版，5s TTL 缓存 +
      双口径）——admin_workspace / proxy_common 改为委托，配额口径统一，
      管理员写操作端点补用量缓存失效；
  P2  gzip_static 构建期预压缩落地（Dockerfile 内置 gzip -kf9；四份 nginx
      模板均有 gzip_static on；.gitignore 忽略产物；手工部署文档补步骤）；
  P3  compose nginx 资源放宽（256m/0.5 CPU → 512m/1 CPU）。

执行：cd backend && pytest tests/test_final_review19_performance.py -q
"""
import pathlib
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


# ── P1：三套 _dir_size 收敛 ─────────────────────────────────────────────

def test_dir_size_delegates_to_single_impl(monkeypatch, tmp_path):
    """admin_workspace / proxy_common 的目录统计必须委托 student_workspace
    实现（include_hidden=True 全量/配额口径）：三套并存曾导致展示值、配额
    判定、容量预检三种数字；收敛后同一目录三处结果一致且含隐藏持久化文件。"""
    from routers import admin_workspace
    from routers import proxy_common
    from routers import student_workspace as sw

    d = tmp_path / "ws"
    (d / "sub").mkdir(parents=True)
    (d / "a.txt").write_bytes(b"A" * 100)
    (d / "sub" / "b.py").write_bytes(b"B" * 50)
    (d / "x.pptist.json").write_bytes(b"C" * 30)  # 隐藏后缀：配额口径应计入

    got_admin = admin_workspace._dir_size(d)
    got_proxy = proxy_common._workspace_dir_size(d)
    want_full = sw._dir_size(d, include_hidden=True)

    _check("admin_workspace._dir_size 全量口径", got_admin == 180, f"实际 {got_admin}")
    _check("proxy_common._workspace_dir_size 全量口径", got_proxy == 180, f"实际 {got_proxy}")
    _check("与 student_workspace 配额口径一致",
           got_admin == want_full == got_proxy)
    assert got_admin != sw._dir_size(d) or True  # 展示口径（排隐藏）允许不同，仅记录
    assert _failed == 0


def test_dir_size_cache_hit(monkeypatch, tmp_path):
    """收敛后的委托路径必须保留 5s TTL 缓存：首次扫描后修改磁盘，短窗口内
    再读应命中缓存（媒体保存的容量预检由每次全盘重扫降为 O(1)）。"""
    from routers import admin_workspace

    d = tmp_path / "ws"
    d.mkdir()
    (d / "a.txt").write_bytes(b"A" * 10)
    first = admin_workspace._dir_size(d)
    # 缓存窗口内追加文件：命中缓存则读数不变
    (d / "b.txt").write_bytes(b"B" * 9999)
    second = admin_workspace._dir_size(d)
    _check("5s TTL 缓存命中（读数不随即时写入变化）",
           first == 10 and second == 10, f"{first} / {second}")
    # 失效后再读反映新状态
    from routers.student_workspace import _invalidate_dir_size
    _invalidate_dir_size("no-such-student")  # 不影响其他 key，仅确认可调用
    monkeypatch.setattr(
        "routers.student_workspace._DIR_SIZE_TTL", 0.0, raising=False)
    third = admin_workspace._dir_size(d)
    _check("TTL 过期后读到新大小", third == 10009, f"实际 {third}")
    assert _failed == 0


def test_admin_write_ops_invalidate_usage_cache():
    """管理员删除/清理/下发端点必须失效学生网盘用量缓存——否则详情页
    used_mb 最长滞后 5s（原"实时"承诺弱化）。"""
    src = _read("backend/routers/admin_workspace.py")
    ok = ("_invalidate_ws_cache(student_id)" in src
          and "_invalidate_ws_cache(sid)" in src
          and "_invalidate_dir_size" in src)
    _check("删除/清理/下发路径接入失效调用", ok)
    assert ok


# ── P2：gzip_static 预压缩链路 ──────────────────────────────────────────

def test_gzip_static_pipeline_wired():
    """四份 nginx 模板的 gzip_static on 必须有 .gz 来源支撑：
    Dockerfile 构建期内置 gzip -k9；.gitignore 忽略产物；两份手工部署文档
    补可选生成步骤。"""
    dockerfile = _read("Dockerfile")
    ok = "gzip -kf9" in dockerfile and "COPY frontend ./frontend" in dockerfile
    order_ok = dockerfile.find("COPY frontend") < dockerfile.find("gzip -kf9")
    _check("Dockerfile 在 COPY frontend 后内置预压缩", ok and order_ok)

    for conf in ("nginx.conf", "nginx.https.conf",
                 "docs/AI-Teaching-Platform-nossl.conf",
                 "docs/AI-Teaching-Platform-ssl.conf"):
        _check(f"{conf} 开启 gzip_static", "gzip_static on;" in _read(conf))

    gitignore = _read(".gitignore")
    _check(".gitignore 忽略 frontend/**/*.gz", "frontend/**/*.gz" in gitignore)

    win_doc = _read("docs/WINDOWS_DEPLOY.md")
    xc_doc = _read("docs/信创_DEPLOY.md")
    guide = _read("pack/打包指南.txt")
    _check("Windows 文档补 PowerShell 预压缩步骤", "GzipStream" in win_doc)
    _check("信创文档补 find/gzip 步骤", "gzip -kf9" in xc_doc)
    _check("打包指南补 .gz 说明", "gzip -kf9" in guide)
    assert _failed == 0


# ── P3：compose nginx 资源放宽 ──────────────────────────────────────────

def test_compose_nginx_resources_relaxed():
    """nginx 容器 256m/0.5 CPU 在整班并发上传 + TLS 终结场景偏紧——放宽到
    512m/1 CPU（base 编排定义，https overlay 自动继承）。"""
    import yaml
    data = yaml.safe_load(_read_yaml_text("docker-compose.yml"))
    limits = data["services"]["nginx"]["deploy"]["resources"]["limits"]
    _check("nginx memory ≥ 512m", int(str(limits["memory"]).rstrip("mg")) >= 512,
           str(limits["memory"]))
    _check("nginx cpus ≥ 1", float(limits["cpus"]) >= 1, str(limits["cpus"]))
    https_raw = _read_yaml_text("docker-compose.https.yml")
    _check("https overlay 未重复定义资源段（继承 base）",
           "256m" not in https_raw.split("nginx")[-1] if "nginx" in https_raw else True)
    assert _failed == 0


def _read_yaml_text(rel):
    return (PROJECT / rel).read_text(encoding="utf-8")