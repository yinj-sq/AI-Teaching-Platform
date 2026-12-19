"""端到端功能验证脚本（本地真实 MongoDB + 启动的服务）。

用法：cd backend && python tests/e2e_verify.py
      （E2E_BASE=http://127.0.0.1:8001 可指向其他端口的服务，如开发副本）
覆盖：健康检查 / 管理认证 / 班级学生 / 作业全流程 / 作业批量操作（批量发布、
批量清除提交、分页）/ 网盘 / 沙箱 / 用量 / token 吊销。
注意：不触发真实上游 AI 调用（避免费用），AI 相关验证到 prompt-preview 为止。
"""
import base64
import json
import os
import sys
import time
import urllib.parse
from pathlib import Path

import httpx

# 默认打本机 8000；E2E_BASE 环境变量可指向其他端口（如 8001 的开发副本），
# 避免与同机正式服务相互干扰
BASE = os.environ.get("E2E_BASE", "http://127.0.0.1:8010").rstrip("/")
if not os.environ.get("DATABASE_NAME", "").startswith("aitp_test_"):
    raise SystemExit("拒绝在非测试库运行；请使用 tests/run_isolated_review.py")
results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail and not ok else ""))


def show(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail else ""))


client = httpx.Client(timeout=20, base_url=BASE)

# ─────────────────────────────────────────
# 1. 健康检查与公共配置
# ─────────────────────────────────────────
print("\n[1] 基础服务")
r = client.get("/api/health")
check("GET /api/health", r.status_code == 200 and r.json().get("status") == "ok", r.text)
r = client.get("/api/public-settings")
check("GET /api/public-settings", r.status_code == 200 and "public_base_url" in r.json(), r.text)
r = client.get("/")
check("GET / 前端首页", r.status_code == 200 and "html" in r.headers.get("content-type", ""))
r = client.get("/static/app.js", follow_redirects=True)
check("静态资源 /static/app.js", r.status_code == 200 and len(r.content) > 100_000, f"{len(r.content)} bytes")

# ─────────────────────────────────────────
# 2. 管理员认证
# ─────────────────────────────────────────
print("\n[2] 管理员认证")
# 使用独立测试管理员（不触碰已有 admin 数据；验证结束删除）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from auth import hash_password
from pymongo import MongoClient as _MC
from config import settings
_mc = _MC(settings.DATABASE_URL, serverSelectionTimeoutMS=3000)
_mdb = _mc[settings.DATABASE_NAME]
_admin_user = "e2e_admin"
_admin_pass = "e2e-pass-123456"
_mdb["admins"].delete_many({"username": _admin_user})
_mdb["admins"].insert_one({
    "username": _admin_user,
    "password_hash": hash_password(_admin_pass),
    "token_version": 0,
    "created_at": time.time(),
})

r = client.post("/admin/login", json={"username": "wrong-user", "password": "wrong-pass"})
# 401=密码错误被拒；429=管理员登录 IP 限流（10次/分）生效，同样是拒绝
check("管理员错误密码被拒", r.status_code in (401, 429), f"{r.status_code}")
r = client.post("/admin/login", json={"username": _admin_user, "password": _admin_pass})
admin_ok = r.status_code == 200 and "token" in r.json()
check("管理员正确登录", admin_ok, f"{r.status_code} {r.text[:120]}")
if not admin_ok:
    print("后续步骤依赖管理员登录，终止。")
    sys.exit(1)
admin_token = r.json()["token"]
admin_headers = {"Authorization": f"Bearer {admin_token}"}

# 未认证访问管理端点 → 401
r = client.get("/admin/classes")
check("未认证访问 /admin/classes 被拒", r.status_code == 401, f"{r.status_code}")

# ─────────────────────────────────────────
# 3. 班级与学生管理
# ─────────────────────────────────────────
print("\n[3] 班级与学生管理")
# 清理历史残留的 E2E 测试数据（上次中断运行的遗留）
_mdb["classes"].delete_many({"class_name": {"$regex": "^E2E测试班"}})
# 终审十七批（P3）：残留学生清理收窄到 E2E 测试班——原条件「name 为空 +
# student_id 以 TMP 开头」与 tests/ui_probe.py 的 _ui_fixture.json 占位学生
# 格式完全重叠（/admin/students/generate-codes 生成的占位学生即该格式），
# E2E 先行运行会把 ui_probe fixture 学生误删，导致随后的「学生正确登录」
# 用例失败。改为仅删除 E2E 班级名下的学生。
_e2e_class_ids = [c["_id"] for c in _mdb["classes"].find(
    {"class_name": {"$regex": "^E2E测试班"}}, {"_id": 1})]
if _e2e_class_ids:
    _mdb["students"].delete_many({
        "class_id": {"$in": _e2e_class_ids},
        "name": {"$in": ["", None]},
        "student_id": {"$regex": "^TMP"}})
_mdb["assignments"].delete_many({"title": {"$regex": "^E2E作业"}})
# 终审修复（P2-7）：原实现 submissions/gradings 全量清库（delete_many({})）——
# 本脚本与真实环境共用 MongoDB，历史残留与真实数据同库，全量删除会连带
# 清空他人提交/批改（不可恢复）。改为定向清理：只删除标题前缀为 E2E作业
# 的测试作业关联的提交，并删除这些提交对应的批改记录。
_e2e_aid_strs = [str(a["_id"]) for a in
                 _mdb["assignments"].find({"title": {"$regex": "^E2E作业"}}, {"_id": 1})]
if _e2e_aid_strs:
    _e2e_sub_ids = [str(s["_id"]) for s in
                    _mdb["submissions"].find({"assignment_id": {"$in": _e2e_aid_strs}}, {"_id": 1})]
    if _e2e_sub_ids:
        _mdb["gradings"].delete_many({"submission_id": {"$in": _e2e_sub_ids}})
    _mdb["submissions"].delete_many({"assignment_id": {"$in": _e2e_aid_strs}})
ts = int(time.time())
class_name = f"E2E测试班{ts}"
r = client.post("/admin/classes", json={"class_name": class_name, "grade": "高一"}, headers=admin_headers)
check("创建班级", r.status_code == 200 and "id" in r.json(), f"{r.status_code} {r.text[:150]}")
class_id = r.json()["id"]

r = client.post("/admin/classes", json={"class_name": class_name}, headers=admin_headers)
check("重复班级被拒", r.status_code == 400, f"{r.status_code}")

# 批量生成学生（占位学生：学号自动生成 TMPxxx，邀请码由接口返回）
r = client.post("/admin/students/generate-codes", json={
    "class_id": class_id, "student_count": 2,
}, headers=admin_headers)
gen_ok = r.status_code == 200
codes = r.json().get("codes", []) if gen_ok else []
check("批量生成学生(2名)", gen_ok and len(codes) == 2,
      f"{r.status_code} 生成{len(codes)}名")
if len(codes) < 2:
    print("后续步骤依赖学生，终止。")
    sys.exit(1)
# 从数据库取占位学生的学号（按邀请码逐一反查，保证 学号-邀请码 配对正确）
stu_by_code = {}
for code in codes[:2]:
    d = _mdb["students"].find_one({"invite_code": code})
    if d:
        stu_by_code[code] = d
stu1_no = stu_by_code.get(codes[0], {}).get("student_id", "")
stu1_code = codes[0]
stu2_no = stu_by_code.get(codes[1], {}).get("student_id", "") if len(codes) > 1 else ""
stu2_code = codes[1]

r = client.get("/admin/classes", headers=admin_headers)
cls_list = r.json() if r.status_code == 200 else []
cls_item = next((c for c in cls_list if c.get("id") == class_id), {})
check("班级列表含学生数", bool(cls_item) and cls_item.get("student_count") == 2,
      f"student_count={cls_item.get('student_count')}")

# ─────────────────────────────────────────
# 4. 学生认证
# ─────────────────────────────────────────
print("\n[4] 学生认证")
r = client.post("/student/login", json={"student_id": stu1_no, "invite_code": "bad-code"})
check("学生错误邀请码被拒", r.status_code == 401, f"{r.status_code}")
r = client.post("/student/login", json={"student_id": stu1_no, "invite_code": stu1_code})
stu1_ok = r.status_code == 200 and "token" in r.json()
check("学生1登录", stu1_ok, f"{r.status_code}")
stu1_token = r.json()["token"]
stu1_headers = {"Authorization": f"Bearer {stu1_token}"}

r = client.post("/student/login", json={"student_id": stu2_no, "invite_code": stu2_code})
stu2_token = r.json().get("token", "")
stu2_headers = {"Authorization": f"Bearer {stu2_token}"} if stu2_token else {}
check("学生2登录", bool(stu2_token))

# profile（验证修复后的 id 字段）
r = client.get("/student/profile", headers=stu1_headers)
profile = r.json() if r.status_code == 200 else {}
check("学生 profile（id 字段非空）", r.status_code == 200 and profile.get("id"), f"id={profile.get('id')}")

# ─────────────────────────────────────────
# 5. 虚拟密钥 + 代理认证链路
# ─────────────────────────────────────────
print("\n[5] 虚拟密钥与 /v1 代理链路")
r = client.post("/student/keys", json={"key_name": "e2e-key"}, headers=stu1_headers)
vk_ok = r.status_code == 200 and r.json().get("api_key")
check("创建虚拟密钥", vk_ok, f"{r.status_code}")
api_key = r.json().get("api_key", "")
vkey_headers = {"Authorization": f"Bearer {api_key}"}

r = client.get("/v1/models", headers=vkey_headers)
models = r.json().get("data", []) if r.status_code == 200 else []
check("/v1/models（虚拟密钥认证）", r.status_code == 200, f"{r.status_code} 模型数={len(models)}")

r = client.get("/v1/models", headers={"Authorization": "Bearer invalid-key"})
check("/v1/models 无效密钥被拒", r.status_code == 401, f"{r.status_code}")

# 密钥数量上限（连续创建 11 个）
ok_count = 0
for i in range(11):
    rr = client.post("/student/keys", json={"key_name": f"k{i}"}, headers=stu1_headers)
    if rr.status_code == 200:
        ok_count += 1
check("密钥数量上限(10个)", ok_count <= 10 and client.post("/student/keys", json={"key_name": "x"}, headers=stu1_headers).status_code == 400,
      f"成功创建 {ok_count} 个后第11个被拒")

# 学生访问管理端点 → 403
r = client.get("/admin/classes", headers=stu1_headers)
check("学生访问管理端点被拒(403)", r.status_code == 403, f"{r.status_code}")

# 学生访问他人密钥 → 404
r = client.post("/student/keys", json={"key_name": "tmp"}, headers=stu2_headers)
stu2_key_id = r.json().get("id", "")
r = client.delete(f"/student/keys/{stu2_key_id}", headers=stu1_headers)
check("学生无法删除他人密钥(404)", r.status_code == 404, f"{r.status_code}")

# ─────────────────────────────────────────
# 6. 沙箱
# ─────────────────────────────────────────
print("\n[6] 代码沙箱")
r = client.post("/student/run-code", json={"code": "print(6*7)"}, headers=stu1_headers)
sb = r.json() if r.status_code == 200 else {}
check("学生沙箱正常执行", sb.get("returncode") == 0 and "42" in sb.get("stdout", ""), f"{sb.get('stdout', '')[:60]}")
r = client.post("/student/run-code", json={
    "code": "import socket\ns = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\ns.connect(('1.2.3.4', 80))",
}, headers=stu1_headers)
check("沙箱网络拦截", "禁止" in r.json().get("stderr", ""), r.json().get("stderr", "")[:80])
r = client.post("/student/run-code", json={"code": "import subprocess; subprocess.run(['dir'])"}, headers=stu1_headers)
check("沙箱命令执行拦截", "禁止" in r.json().get("stderr", ""), r.json().get("stderr", "")[:60])
r = client.post("/admin/assignments/run-code", json={"code": "print('admin-sb')"}, headers=admin_headers)
check("教师沙箱", r.json().get("returncode") == 0, f"{r.status_code}")
r = client.post("/student/run-code", json={
    "code": "n = 2\ns = 0\nfor i in range(n):\n    s = s + i\nprint(s)",
    "flowchart": True,
}, headers=stu1_headers)
fc = r.json() if r.status_code == 200 else {}
check("学生运行代码返回流程图与轨迹",
      bool((fc.get("flowchart") or {}).get("ok"))
      and len((fc.get("flowchart") or {}).get("nodes") or []) >= 5
      and len(fc.get("trace") or []) >= 3
      and "1" in fc.get("stdout", ""),
      f"{r.status_code} {str(fc)[:120]}")
r = client.post("/student/notebook/run", json={
    "session_id": "e2e-flow", "code": "a = 2\nprint(a * 3)", "flowchart": True,
}, headers=stu1_headers)
nbf = r.json() if r.status_code == 200 else {}
check("Notebook 运行返回流程图与轨迹",
      bool((nbf.get("flowchart") or {}).get("ok"))
      and len(nbf.get("trace") or []) >= 2 and "6" in nbf.get("stdout", ""),
      f"{r.status_code} {str(nbf)[:120]}")
r = client.post("/admin/assignments/run-code", json={
    "code": "b = 3\nprint(b + 1)", "flowchart": True,
}, headers=admin_headers)
adf = r.json() if r.status_code == 200 else {}
check("教师试运行返回流程图与轨迹",
      bool((adf.get("flowchart") or {}).get("ok"))
      and len(adf.get("trace") or []) >= 2 and "4" in adf.get("stdout", ""),
      f"{r.status_code} {str(adf)[:120]}")

# Python 题库 V6.4：知识图谱 / 练习留痕 / 错题本 / 学情分析
_bank_p = Path(__file__).resolve().parent.parent / "assets" / "python_bank" / "questions.json"
_bank_qs = json.loads(_bank_p.read_text(encoding="utf-8"))["questions"]
_q3 = next(q for q in _bank_qs if q["id"] == "q3")
_q98 = next(q for q in _bank_qs if q["id"] == "q98")
def _bank_ans(q):
    c = q["template"]
    for i, b in enumerate(q.get("blanks") or []):
        if i < 10:
            c = c.replace("①②③④⑤⑥⑦⑧⑨⑩"[i], str((b.get("answers") or ["____"])[0]), 1)
    return c
r = client.get("/student/python-bank/graph", headers=stu1_headers)
_g = r.json() if r.status_code == 200 else {}
check("题库知识图谱接口", r.status_code == 200 and len(_g.get("nodes") or []) >= 12 and _g.get("edges"),
      f"{r.status_code}")
r = client.get("/student/python-bank?difficulty=1", headers=stu1_headers)
_list = r.json() if r.status_code == 200 else {}
r_kp = client.get("/student/python-bank?knowledge=list", headers=stu1_headers)
_kplist = r_kp.json() if r_kp.status_code == 200 else {}
check("题库难度/知识点筛选", r.status_code == 200 and _list.get("count", 0) >= 1
      and all(it.get("difficulty") == 1 for it in _list.get("items") or [])
      and r_kp.status_code == 200 and _kplist.get("count", 0) >= 1
      and all("list" in (it.get("knowledge_points") or []) for it in _kplist.get("items") or []),
      f"{r.status_code}/{r_kp.status_code} {_list.get('count')}/{_kplist.get('count')}")
r = client.post("/student/run-code", json={"code": "print('practice')", "practice_qid": "q98"}, headers=stu1_headers)
check("练习运行留痕", r.status_code == 200 and r.json().get("practice_recorded") is True, f"{r.status_code}")
_bad3 = _bank_ans(_q3).replace("score.append(   a   )", "score.append(1)")
r = client.post("/student/python-bank/q3/check", json={"code": _bad3}, headers=stu1_headers)
_chk = r.json() if r.status_code == 200 else {}
check("题库自测答错进入错题本", r.status_code == 200 and _chk.get("passed") is False
      and _chk.get("score", 100) < 100, f"{r.status_code} {str(_chk)[:100]}")
r = client.get("/student/python-bank/dashboard", headers=stu1_headers)
_dash = r.json() if r.status_code == 200 else {}
check("学生练习看板/错题本", r.status_code == 200
      and any(it.get("id") == "q3" for it in _dash.get("wrong_book") or [])
      and "q98" in (_dash.get("progress") or {})
      and _dash.get("knowledge_edges"), f"{r.status_code}")
r = client.post("/student/python-bank/q3/check", json={"code": _bank_ans(_q3)}, headers=stu1_headers)
_chk2 = r.json() if r.status_code == 200 else {}
r = client.get("/student/python-bank/dashboard", headers=stu1_headers)
_dash2 = r.json() if r.status_code == 200 else {}
check("自测全对自动掌握并移出错题本", _chk2.get("passed") is True
      and any(it.get("id") == "q3" for it in _dash2.get("mastered_questions") or [])
      and all(it.get("id") != "q3" for it in _dash2.get("wrong_book") or []),
      f"{_chk2.get('score')}")
r = client.post("/student/python-bank/q3/answer-view", headers=stu1_headers)
check("查看答案留痕接口", r.status_code == 200 and r.json().get("answer_code"), f"{r.status_code}")
r = client.get(f"/admin/python-bank/analytics?class_id={class_id}", headers=admin_headers)
_an = r.json() if r.status_code == 200 else {}
check("教师端题库学情分析", r.status_code == 200 and _an.get("summary", {}).get("active_students", 0) >= 1
      and _an.get("questions") and any(s.get("mastered", 0) >= 1 for s in _an.get("students") or []),
      f"{r.status_code} {str(_an.get('summary'))[:120]}")
r = client.get(f"/admin/python-bank/students/{profile.get('id','')}", headers=admin_headers)
_sd = r.json() if r.status_code == 200 else {}
check("教师查看学生练习详情", r.status_code == 200 and _sd.get("student", {}).get("id") == profile.get("id")
      and _sd.get("summary", {}).get("mastered", 0) >= 1, f"{r.status_code}")
r = client.get("/admin/python-bank/analytics", headers=stu1_headers)
check("学生访问题库学情分析被拒(403)", r.status_code == 403, f"{r.status_code}")
r = client.post("/student/python-bank/ai-flowchart", json={"code": "x = ①" + chr(10) + "print(x)", "qid": "q3"},
                headers=stu1_headers)
check("AI 辅助流程图拒绝占位符(400)", r.status_code == 400 and "占位符" in r.text, f"{r.status_code} {r.text[:80]}")
r = client.post("/student/python-bank/ai-flowchart", json={"code": "if True:" + chr(10) + "print(1)"},
                headers=stu1_headers)
check("AI 辅助流程图拒绝不完整代码(400)", r.status_code == 400 and "语法错误" in r.text, f"{r.status_code} {r.text[:80]}")

# ─────────────────────────────────────────
# 7. 作业全流程
# ─────────────────────────────────────────
print("\n[7] 作业全流程")
r = client.post("/admin/assignments", json={
    "title": f"E2E作业{ts}",
    "description": "编写一个函数计算两数之和",
    "due_date": "2099-12-31",
    "target_class_ids": [class_id],
    "reference_solution": "def add(a,b): return a+b",
    "assignment_type": "programming",
    "excellent_threshold": 80,
}, headers=admin_headers)
aid = r.json().get("id", "") if r.status_code == 200 else ""
check("教师创建作业", bool(aid), f"{r.status_code} {r.text[:100]}")

r = client.post(f"/admin/assignments/{aid}/publish", headers=admin_headers)
check("发布作业(复制到学生网盘)", r.status_code == 200 and r.json().get("published") == 2,
      f"{r.status_code} {r.json()}")

# 学生作业列表
r = client.get("/student/assignments", headers=stu1_headers)
items = r.json() if r.status_code == 200 else []
check("学生作业列表", r.status_code == 200 and len(items) == 1 and items[0]["id"] == aid,
      f"{r.status_code} 数量={len(items)}")

# 学生提交：先从网盘确认作业目录中的文件
r = client.get("/student/workspace/tree", headers=stu1_headers)
tree = r.json().get("files", []) if r.status_code == 200 else []
hw_path = ""
def find_hw(nodes, prefix=""):
    global hw_path
    for n in nodes:
        p = f"{prefix}/{n['name']}" if prefix else n["name"]
        # 作业发布目录名 = {标题}_{作业ID}，精确匹配以 _{aid} 结尾的目录
        if n.get("type") == "dir" and n["name"].endswith(f"_{aid}"):
            hw_path = p
            return True
        if n.get("type") == "dir" and find_hw(n.get("children", []), p):
            return True
    return False
find_hw(tree)
check("网盘含作业目录", bool(hw_path), hw_path)

# 在作业目录中创建文件再提交（write 接口为 JSON；upload 接口为 multipart）
r = client.post("/student/workspace/write", json={
    "path": f"{hw_path}/solution.py",
    "content": "def add(a, b):\n    return a + b\nprint(add(1,2))",
}, headers=stu1_headers)
check("写入作业文件", r.status_code == 200, f"{r.status_code}")

r = client.post(f"/student/assignments/{aid}/submit", json={
    "files": [{"path": f"{hw_path}/solution.py"}],
    "note": "完成",
}, headers=stu1_headers)
check("学生提交作业", r.status_code == 200, f"{r.status_code} {r.text[:100]}")

# 重复提交（重交计数）
r = client.post(f"/student/assignments/{aid}/submit", json={
    "files": [{"path": f"{hw_path}/solution.py"}],
    "note": "重交",
}, headers=stu1_headers)
check("学生重交", r.status_code == 200, f"{r.status_code}")

# 截止日期校验：把截止时间改为过去 → 提交被拒
client.put(f"/admin/assignments/{aid}", json={"due_date": "2000-01-01"}, headers=admin_headers)
r = client.post(f"/student/assignments/{aid}/submit", json={
    "files": [{"path": f"{hw_path}/solution.py"}],
    "note": "逾期",
}, headers=stu1_headers)
check("截止后提交被拒", r.status_code == 403, f"{r.status_code}")
client.put(f"/admin/assignments/{aid}", json={"due_date": "2099-12-31"}, headers=admin_headers)

# 教师查看提交 → 人工批改
r = client.get(f"/admin/assignments/{aid}/submissions", headers=admin_headers)
subs = r.json() if r.status_code == 200 else []
sub_id = subs[0]["id"] if subs else ""
# 占位测试学生姓名为空属预期（学生姓名由真实账号信息填充）
check("教师查看提交", bool(sub_id) and subs[0].get("status") == "submitted", f"提交数={len(subs)}")

r = client.post(f"/admin/assignments/{aid}/grade/{sub_id}", json={
    "score": 92, "comment": "实现正确，逻辑清晰", "is_excellent": True,
}, headers=admin_headers)
check("教师人工批改", r.status_code == 200, f"{r.status_code}")

# prompt-preview（不触发上游调用）
r = client.post(f"/admin/assignments/{aid}/prompt-preview/{sub_id}", headers=admin_headers)
check("AI 批改提示词预览", r.status_code == 200 and r.json().get("items"), f"{r.status_code}")

# 学生查看批改结果
r = client.get(f"/student/assignments/{aid}/result", headers=stu1_headers)
res = r.json() if r.status_code == 200 else {}
check("学生查看批改结果", r.status_code == 200 and res.get("grading", {}).get("score") == 92,
      f"score={res.get('grading', {}).get('score')}")

# 统计接口
r = client.get("/admin/assignments/stats", headers=admin_headers)
check("作业统计", r.status_code == 200 and r.json().get("total_assignments", 0) >= 1, f"{r.status_code}")
r = client.get("/admin/assignments/stats/student", headers=admin_headers)
check("学生作业矩阵", r.status_code == 200 and len(r.json().get("students", [])) >= 2, f"学生数={len(r.json().get('students', []))}")

# ─────────────────────────────────────────
# 7b. 作业批量操作（批量发布 / 批量清除提交 / 分页）
# ─────────────────────────────────────────
print("\n[7b] 作业批量操作与分页")

# 批量发布：两个无接收班级的作业统一发布并设定接收班级
_batch_aids = []
for _i in (1, 2):
    r = client.post("/admin/assignments", json={
        "title": f"E2E作业{ts}-批量{_i}",
        "description": "批量发布测试",
        "assignment_type": "programming",
    }, headers=admin_headers)
    if r.status_code == 200:
        _batch_aids.append(r.json()["id"])
check("批量发布前置：创建 2 个作业", len(_batch_aids) == 2, f"创建{len(_batch_aids)}个")

r = client.post("/admin/assignments/batch-publish", json={"assignment_ids": _batch_aids}, headers=admin_headers)
check("批量发布缺班级 → 400", r.status_code == 400, f"{r.status_code}")
r = client.post("/admin/assignments/batch-publish", json={"assignment_ids": _batch_aids, "class_ids": [class_id]}, headers=admin_headers)
bp = r.json() if r.status_code == 200 else {}
check("批量发布统一设定接收班级并发布",
      r.status_code == 200 and bp.get("succeeded") == 2 and bp.get("failed") == 0
      and all(x.get("ok") and x.get("published") == 2 and x.get("total_students") == 2 for x in bp.get("results", [])),
      f"{r.status_code} {str(bp)[:150]}")
r = client.get(f"/admin/assignments/{_batch_aids[0]}", headers=admin_headers)
check("批量发布后作业状态/接收班级已更新",
      r.status_code == 200 and r.json().get("status") == "published"
      and class_id in (r.json().get("target_class_ids") or []),
      f"{r.json().get('status')} targets={r.json().get('target_class_ids')}")
r = client.post("/admin/assignments/batch-publish",
                json={"assignment_ids": ["000000000000000000000000"] + _batch_aids[:1], "class_ids": [class_id]},
                headers=admin_headers)
bp2 = r.json() if r.status_code == 200 else {}
check("批量发布含不存在作业时逐作业报告（成功1失败1）",
      r.status_code == 200 and bp2.get("succeeded") == 1 and bp2.get("failed") == 1
      and bp2.get("results", [{}])[0].get("ok") is False,
      f"{str(bp2)[:150]}")
for _aid in _batch_aids:
    client.delete(f"/admin/assignments/{_aid}", headers=admin_headers)

# 批量清除提交记录：按「班级 × 作业」清除该班提交与批改（上文 stu1 已提交并批改）
r = client.post("/admin/assignments/submissions/clear-batch", json={"assignment_ids": [aid]}, headers=admin_headers)
check("批量清除缺班级 → 400", r.status_code == 400, f"{r.status_code}")
r = client.post("/admin/assignments/submissions/clear-batch",
                json={"class_ids": [class_id], "assignment_ids": [aid]}, headers=admin_headers)
cb = r.json() if r.status_code == 200 else {}
check("批量清除提交记录（含批改）",
      r.status_code == 200 and cb.get("deleted") == 1 and cb.get("deleted_gradings") == 1,
      f"{r.status_code} {cb}")
r = client.get(f"/admin/assignments/{aid}/submissions", headers=admin_headers)
check("清除后提交记录为空", r.status_code == 200 and r.json() == [], f"{r.status_code} {r.text[:80]}")
r = client.post("/admin/assignments/submissions/clear-batch",
                json={"class_ids": [class_id], "assignment_ids": ["000000000000000000000000"]}, headers=admin_headers)
check("清除不存在作业 → deleted=0", r.status_code == 200 and r.json().get("deleted") == 0, f"{r.status_code}")

# 分页：再建 21 个作业挂到测试班级（原 aid 也指向该班 → 共 22 条，第 1 页 20 条、第 2 页 2 条）
_paged_aids = []
for _i in range(21):
    r = client.post("/admin/assignments", json={
        "title": f"E2E作业{ts}-分页{_i:02d}",
        "target_class_ids": [class_id],
    }, headers=admin_headers)
    if r.status_code == 200:
        _paged_aids.append(r.json()["id"])
r = client.get(f"/admin/assignments?class_id={class_id}&page_size=20&page=1", headers=admin_headers)
pg1 = r.json() if r.status_code == 200 else {}
check("作业分页：第 1 页 20 条 / total=22 / 页码元信息",
      r.status_code == 200 and len(pg1.get("items", [])) == 20 and pg1.get("total") == 22
      and pg1.get("page") == 1 and pg1.get("page_size") == 20,
      f"items={len(pg1.get('items', []))} total={pg1.get('total')}")
r = client.get(f"/admin/assignments?class_id={class_id}&page_size=20&page=2", headers=admin_headers)
pg2 = r.json() if r.status_code == 200 else {}
check("作业分页：第 2 页余量 2 条且不与第 1 页重叠",
      r.status_code == 200 and len(pg2.get("items", [])) == 2
      and not ({it["id"] for it in pg2.get("items", [])} & {it["id"] for it in pg1.get("items", [])}),
      f"items={len(pg2.get('items', []))}")
for _aid in _paged_aids:
    client.delete(f"/admin/assignments/{_aid}", headers=admin_headers)
check("分页测试作业清理完成", True, f"删除{len(_paged_aids)}个")

# ─────────────────────────────────────────
# 8. 网盘
# ─────────────────────────────────────────
print("\n[8] 学生网盘")
r = client.post("/student/workspace/write", json={"path": "notes/数学.txt", "content": "二次函数"}, headers=stu1_headers)
check("创建目录并写入文件", r.status_code == 200, f"{r.status_code}")
# read 接口返回带签名的 raw_url（10 分钟有效）→ 无鉴权直接访问
r = client.get("/student/workspace/read", params={"path": "notes/数学.txt"}, headers=stu1_headers)
raw_url = r.json().get("raw_url", "") if r.status_code == 200 else ""
check("read 返回签名 raw_url", bool(raw_url), raw_url)
if raw_url:
    r2 = client.get(raw_url)
    check("签名 raw 访问文件内容", r2.status_code == 200 and "二次函数" in r2.text, f"{r2.status_code}")
    # 篡改 token → 拒绝
    bad_url = raw_url.replace("token=", "token=BAD")
    r3 = client.get(bad_url)
    check("篡改签名 token 被拒", r3.status_code == 403, f"{r3.status_code}")
r = client.post("/student/workspace/rename", json={"path": "notes/数学.txt", "new_name": "数学笔记.txt"}, headers=stu1_headers)
check("重命名", r.status_code == 200 and r.json().get("new_path", "").endswith("数学笔记.txt"), f"{r.json()}")
r = client.post("/student/workspace/move", json={"path": "notes/数学笔记.txt", "dest": "/"}, headers=stu1_headers)
check("移动文件", r.status_code == 200, f"{r.status_code}")
r = client.request("DELETE", "/student/workspace/delete", json={"path": "notes"}, headers=stu1_headers)
check("删除目录", r.status_code == 200, f"{r.status_code}")
r = client.get("/student/workspace/capacity", headers=stu1_headers)
check("网盘容量", r.status_code == 200 and "used_mb" in r.json(), f"{r.json()}")

# 越权：学生1读学生2网盘（学生2有自己的 workspace 吗？没有文件也应能访问自己的）
r = client.get("/student/workspace/tree", headers=stu2_headers)
check("学生2网盘树", r.status_code == 200, f"{r.status_code}")
r = client.get("/student/workspace/read", params={"path": "不存在.txt"}, headers=stu1_headers)
check("读取不存在文件 404", r.status_code == 404, f"{r.status_code}")

# ─────────────────────────────────────────
# 9. 附件与签名 URL
# ─────────────────────────────────────────
print("\n[9] 附件")
r = client.post("/admin/assignments/upload-attachment",
                files={"file": ("题目.pdf", b"%PDF-1.4 test attachment", "application/pdf")},
                headers=admin_headers)
att = r.json() if r.status_code == 200 else {}
check("上传附件", bool(att.get("id")), f"{r.status_code}")
r = client.get(f"/admin/assignments/attachment/{att['id']}/public-url", headers=admin_headers)
signed_url = r.json().get("url", "") if r.status_code == 200 else ""
check("签发公开预览URL", bool(signed_url), signed_url)
r = client.get(signed_url)
check("无鉴权访问公开URL(带签名)", r.status_code == 200 and b"test attachment" in r.content, f"{r.status_code}")
r = client.get(f"/admin/assignments/attachment/{att['id']}/public-raw")
check("无签名访问被拒", r.status_code == 403, f"{r.status_code}")
r = client.delete(f"/admin/assignments/attachment/{att['id']}", headers=admin_headers)
check("删除附件", r.status_code == 200, f"{r.status_code}")

# ─────────────────────────────────────────
# 10. 用量统计
# ─────────────────────────────────────────
print("\n[10] 用量统计")
r = client.get("/admin/usage/overview", headers=admin_headers)
check("用量总览", r.status_code == 200 and "total_students" in r.json(), f"{r.status_code}")
r = client.get("/admin/usage/statistics", headers=admin_headers)
check("用量明细", r.status_code == 200, f"{r.status_code}")
r = client.get("/admin/usage/statistics", params={"start": "2026/13/45"}, headers=admin_headers)
check("非法日期参数 400", r.status_code == 400, f"{r.status_code}")
r = client.get("/student/usage", headers=stu1_headers)
check("学生用量", r.status_code == 200, f"{r.status_code}")

# ─────────────────────────────────────────
# 11. token 吊销
# ─────────────────────────────────────────
print("\n[11] token 吊销")
r = client.post("/admin/revoke-tokens", json={"target_type": "student", "target": stu1_no}, headers=admin_headers)
check("吊销学生 token", r.status_code == 200, f"{r.status_code}")
r = client.get("/student/profile", headers=stu1_headers)
check("吊销后旧 token 失效(401)", r.status_code == 401, f"{r.status_code}")

# 重新登录恢复
r = client.post("/student/login", json={"student_id": stu1_no, "invite_code": stu1_code})
stu1_headers = {"Authorization": f"Bearer {r.json()['token']}"}
r = client.get("/student/profile", headers=stu1_headers)
check("重新登录恢复访问", r.status_code == 200, f"{r.status_code}")

# ─────────────────────────────────────────
# 12. 清理：删除测试班级（级联删学生/密钥/网盘）
# ─────────────────────────────────────────
print("\n[12] 清理")
r = client.delete(f"/admin/classes/{class_id}", headers=admin_headers)
check("删除测试班级(级联清理)", r.status_code == 200, f"{r.status_code} {r.json()}")
r = client.delete(f"/admin/assignments/{aid}", headers=admin_headers)
check("删除测试作业", r.status_code == 200, f"{r.status_code}")

# ─────────────────────────────────────────
print("\n" + "=" * 60)
passed = sum(1 for _, ok, _ in results if ok)
print(f"结果: {passed}/{len(results)} 项通过")
if passed < len(results):
    print("失败项:")
    for name, ok, detail in results:
        if not ok:
            print(f"  - {name}: {detail}")
print("=" * 60)
# 清理测试管理员
try:
    _mdb["admins"].delete_many({"username": _admin_user})
except Exception:
    pass
sys.exit(0 if passed == len(results) else 1)
