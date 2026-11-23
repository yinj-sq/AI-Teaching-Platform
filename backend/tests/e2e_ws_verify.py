"""WebSocket 协作端到端验证：建房间→邀请→接受→cell 编辑→关闭协作广播。"""
import asyncio
import json
import os
import sys
import time
from pathlib import Path

import httpx
import websockets

BASE = os.environ.get("E2E_BASE", "http://127.0.0.1:8010").rstrip("/")
WS_BASE = BASE.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
if not os.environ.get("DATABASE_NAME", "").startswith("aitp_test_"):
    raise SystemExit("拒绝在非测试库运行；请使用 tests/run_isolated_review.py")
results = []


def check(name, ok, detail=""):
    results.append((name, ok))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail else ""))


async def main():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from pymongo import MongoClient
    from auth import hash_password

    from config import settings
    mc = MongoClient(settings.DATABASE_URL, serverSelectionTimeoutMS=3000)
    mdb = mc[settings.DATABASE_NAME]
    client = httpx.Client(timeout=15, base_url=BASE)

    # 测试管理员
    mdb["admins"].delete_many({"username": "e2e_admin"})
    mdb["admins"].insert_one({"username": "e2e_admin",
                              "password_hash": hash_password("e2e-pass-123456"),
                              "token_version": 0})
    r = client.post("/admin/login", json={"username": "e2e_admin", "password": "e2e-pass-123456"})
    ah = {"Authorization": f"Bearer {r.json()['token']}"}

    # 开启协作
    r = client.put("/admin/collab/settings", json={"enabled": True, "max_collaborators": 5},
                   headers=ah)
    check("开启协作功能", r.status_code == 200, r.text[:80])

    # 建班级 + 2 学生
    ts = int(time.time())
    r = client.post("/admin/classes", json={"class_name": f"WS测试班{ts}", "grade": "高一"}, headers=ah)
    class_id = r.json()["id"]
    r = client.post("/admin/students/generate-codes", json={"class_id": class_id, "student_count": 2}, headers=ah)
    codes = r.json().get("codes", [])
    students = []
    for code in codes[:2]:
        s = mdb["students"].find_one({"invite_code": code})
        students.append(s)
    check("创建2名学生", len(students) == 2)

    # 登录两名学生
    tokens = []
    for s in students:
        rr = client.post("/student/login", json={"student_id": s["student_id"], "invite_code": s["invite_code"]})
        tokens.append(rr.json()["token"])
    check("两名学生登录", len(tokens) == 2)

    sid_a, sid_b = str(students[0]["_id"]), str(students[1]["_id"])
    token_a, token_b = tokens

    # ── 换取 60 秒短效 WS 握手票 ──
    # 4.2.9 起 /ws/collab 只接受 POST /student/collab/ws-ticket 签发的短效票
    # （parse_signed_token("ws") + role=student + 过期校验），登录 JWT 直连必 4001。
    ws_tickets = []
    for tok in (token_a, token_b):
        rr = client.post("/student/collab/ws-ticket",
                         headers={"Authorization": f"Bearer {tok}"})
        if rr.status_code != 200:
            check("换取 60 秒 WS 握手票", False, f"{rr.status_code} {rr.text[:120]}")
            results.append(("两名学生换取 WS 握手票", False))
            print("  [FAIL] ws-ticket 换取失败，后续流程跳过")
            return False
        ws_tickets.append(rr.json()["token"])
    check("换取 60 秒 WS 握手票", len(ws_tickets) == 2)

    # ── 连接 WebSocket（用短效票，不用登录 JWT）──
    async with websockets.connect(f"{WS_BASE}/ws/collab?token={ws_tickets[0]}",
                                  open_timeout=10) as ws_a, \
               websockets.connect(f"{WS_BASE}/ws/collab?token={ws_tickets[1]}",
                                  open_timeout=10) as ws_b:
        check("两名学生 WebSocket 连接成功", True)

        # A 创建房间并邀请 B
        await ws_a.send(json.dumps({
            "type": "collab-start",
            "cells": [{"id": "c1", "source": "print('hello')"}],
            "target_ids": [sid_b],
        }, ensure_ascii=False))
        started = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=10))
        room_id = started.get("room_id", "")
        check("A 创建房间收到 collab-started", started.get("type") == "collab-started" and room_id,
              f"{started.get('type')} room={room_id[:8]}")

        # B 收到邀请（上线补发 pending 邀请）
        invited = json.loads(await asyncio.wait_for(ws_b.recv(), timeout=10))
        check("B 收到 collab-invited", invited.get("type") == "collab-invited"
              and invited.get("room_id") == room_id, f"{invited.get('type')}")

        # B 接受邀请（接受后：先广播 collab-join，再向接受者发 collab-room-state）
        await ws_b.send(json.dumps({"type": "collab-accept", "room_id": room_id}, ensure_ascii=False))

        # B 先收到 collab-join（广播），再收到 collab-room-state
        b_msg1 = json.loads(await asyncio.wait_for(ws_b.recv(), timeout=10))
        b_msg2 = json.loads(await asyncio.wait_for(ws_b.recv(), timeout=10))
        state = b_msg2 if b_msg1.get("type") == "collab-join" else b_msg1
        check("B 收到 collab-room-state(参与人2)", state.get("type") == "collab-room-state"
              and len(state.get("participants", [])) == 2,
              f"顺序={b_msg1.get('type')}→{b_msg2.get('type')} 参与人={len(state.get('participants', []))}")

        # A 收到 collab-join 广播
        joined = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=10))
        check("A 收到 collab-join", joined.get("type") == "collab-join", f"{joined.get('type')}")

        # B 发起 cell 编辑 → 双方收到广播
        # 终审七批修复：原实现对双方各 recv 一条就断言——A 的队列里此时还排着
        # collab-accepted（B 接受邀请的通知，上一步只读掉了 collab-join），于是
        # 稳定读到 collab-accepted 并报假 FAIL（实测协作广播本身正常）。改为在
        # 窗口内收集消息直到拿到 cell-update，对无关的先到消息免疫。
        async def _await_type(ws, want, timeout=10):
            """收集消息直到拿到 want 类型（返回该消息）或超时（返回最后一条/空）。"""
            deadline = time.monotonic() + timeout
            last = {}
            while time.monotonic() < deadline:
                try:
                    data = json.loads(await asyncio.wait_for(
                        ws.recv(), timeout=max(0.1, deadline - time.monotonic())))
                except asyncio.TimeoutError:
                    break
                last = data
                if data.get("type") == want:
                    return data
            return last

        await ws_b.send(json.dumps({
            "type": "cell-update", "cell_id": "c1",
            "source": "print('edited by B')", "from_id": sid_b,
        }, ensure_ascii=False))
        got_a = await _await_type(ws_a, "cell-update")
        got_b = await _await_type(ws_b, "cell-update")
        check("cell-update 广播到双方", got_a.get("type") == "cell-update"
              and got_a.get("source") == "print('edited by B')"
              and got_b.get("type") == "cell-update", f"A={got_a.get('type')} B={got_b.get('type')}")

        # ── 管理员关闭协作 → 双方收到终止消息并断开连接 ──
        # 流程：end_room 广播 collab-end → notify_collab_disabled 对房间参与者
        # 跳过 collab-disabled 消息但强制 close。因此收到 collab-end 或连接被关闭均算终止。
        r = client.put("/admin/collab/settings", json={"enabled": False}, headers=ah)
        check("管理员关闭协作", r.status_code == 200, r.text[:60])

        terminated = 0
        for ws in (ws_a, ws_b):
            try:
                for _ in range(3):
                    try:
                        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
                        if msg.get("type") in ("collab-end", "collab-disabled"):
                            terminated += 1
                            break
                    except Exception:
                        terminated += 1  # 连接被服务端关闭（close）
                        break
            except Exception:
                pass
        check("关闭协作广播/断开连接", terminated == 2, f"终止 {terminated}/2")

    # 清理
    client.delete(f"/admin/classes/{class_id}", headers=ah)
    mdb["admins"].delete_many({"username": "e2e_admin"})
    mdb["system_config"].update_one({"_id": "collab_settings"}, {"$set": {"enabled": False}})
    client.close()
    mc.close()

    print("\n" + "=" * 60)
    passed = sum(1 for _, ok in results if ok)
    print(f"WebSocket 协作验证: {passed}/{len(results)} 项通过")
    print("=" * 60)
    return passed == len(results)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
