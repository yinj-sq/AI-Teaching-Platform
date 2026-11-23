"""轮次考勤/数值IP与机器名排序回归；集成部分仅允许隔离测试库。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import io
import time
from types import SimpleNamespace
import uuid

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from services import attendance as att


@pytest.mark.parametrize("minutes,active", [(-1, False), (0, True), (15, True), (30, False), (31, False)])
def test_window_across_midnight(minutes, active):
    start = datetime(2026, 10, 1, 23, 50)
    s = {"started_at": start, "ends_at": start + timedelta(minutes=30), "ended_at": None}
    assert att.active_window(s, start + timedelta(minutes=minutes)) is active
    s["ended_at"] = start + timedelta(minutes=10)
    assert not att.active_window(s, start + timedelta(minutes=11))


def test_ip_sort_is_numeric_ipv6_and_missing_last():
    values = ["192.168.1.10", "", "invalid", "192.168.1.2", "2001:db8::10", "2001:db8::2"]
    rows = [{"ip": v, "student_id": str(i)} for i, v in enumerate(values)]
    assert [r["ip"] for r in att.sort_rows(rows)] == ["192.168.1.2", "192.168.1.10", "2001:db8::2", "2001:db8::10", "", "invalid"]
    assert [r["ip"] for r in att.sort_rows(rows, order="desc")][-2:] == ["", "invalid"]
    assert att.ip_sort_key("::ffff:192.168.1.2") == att.ip_sort_key("192.168.1.2")


def test_machine_name_sort_natural_and_stable():
    rows = [{"hostname": h, "student_id": s} for h, s in [("PC-10", "2"), ("pc-2", "3"), ("PC-2", "1"), ("", "0")]]
    assert [r["student_id"] for r in att.sort_rows(rows, "hostname")] == ["1", "3", "2", "0"]
    assert att.sort_rows(rows, "hostname", "desc")[-1]["hostname"] == ""
    with pytest.raises(ValueError):
        att.sort_rows(rows, "unexpected")


@pytest.fixture
def school(monkeypatch):
    from config import settings
    from database import get_db
    from auth import hash_password
    from main import app
    db = get_db()
    if not db.name.startswith("aitp_test_"):
        pytest.skip("请通过 run_isolated_review.py 使用独立测试库")
    monkeypatch.setattr(settings, "LOGIN_HOSTNAME_LOOKUP", 0)
    monkeypatch.setattr(settings, "ONE_STUDENT_PER_DEVICE", 1)
    old_policy = db["system_config"].find_one({"_id": "login_policy"})
    db["system_config"].delete_one({"_id": "login_policy"})
    uid = uuid.uuid4().hex[:10]
    user, password = "att_" + uid, "attendance-test-12345"
    aid = db["admins"].insert_one({"username": user, "password_hash": hash_password(password), "token_version": 0}).inserted_id
    cid = db["classes"].insert_one({"class_name": "排序测试" + uid, "is_active": True}).inserted_id
    students = []
    for i in range(2):
        s = {"student_id": uid + str(i), "name": "同学" + str(i), "class_id": cid,
             "is_active": True, "invite_code": "INV-" + uid + str(i), "token_version": 0}
        s["_id"] = db["students"].insert_one(s).inserted_id
        students.append(s)
    with TestClient(app, client=("198.51.100." + str(int(uid[:2], 16)), 50000)) as c:
        r = c.post("/admin/login", json={"username": user, "password": password})
        assert r.status_code == 200, r.text
        h = {"Authorization": "Bearer " + r.json()["token"]}
        def login(i=0, device=None):
            s = students[i]
            return c.post("/student/login", json={"student_id": s["student_id"], "invite_code": s["invite_code"],
                                                 "device_id": device or ("device_" + uid + str(i))})
        def start():
            r = c.post("/admin/attendance/sessions", headers=h, json={"class_id": str(cid), "duration_minutes": 5, "note": "第1节"})
            assert r.status_code == 200, r.text
            return r.json()["session"]["id"]
        try:
            yield SimpleNamespace(c=c, db=db, h=h, cid=cid, students=students, login=login, start=start)
        finally:
            db["attendance_sessions"].delete_many({"class_id": cid})
            db["attendance_records"].delete_many({"class_id": cid})
            db["login_records"].delete_many({"class_id": cid})
            db["students"].delete_many({"class_id": cid})
            db["virtual_keys"].delete_many({"student_id": {"$in": [s["_id"] for s in students]}})
            db["classes"].delete_one({"_id": cid})
            db["admins"].delete_one({"_id": aid})
            db["system_config"].delete_one({"_id": "login_policy"})
            if old_policy:
                db["system_config"].insert_one(old_policy)


def test_round_lifecycle_login_heartbeat_and_clear(school):
    t = school
    assert t.c.get('/admin/attendance/sessions', headers=t.h, params={'class_id': str(t.cid)}).json()['items'] == []
    token = t.login().json()['token']
    sh = {'Authorization': 'Bearer ' + token}
    sid = t.start()  # 开始时已在线
    detail = t.c.get('/admin/attendance/sessions/' + sid, headers=t.h).json()
    assert detail['summary'] == {'total': 2, 'present': 1, 'pending': 1, 'absent': 0}
    record = t.db[att.RECORDS].find_one({'session_id': sid})
    assert record['source'] == 'initial'
    assert t.c.post('/student/heartbeat', headers=sh).status_code == 200
    assert t.db[att.RECORDS].count_documents({'session_id': sid}) == 1
    assert t.c.post('/admin/attendance/sessions/' + sid + '/end', headers=t.h).status_code == 200
    ended = t.c.get('/admin/attendance/sessions/' + sid, headers=t.h).json()
    assert ended['summary']['absent'] == 1
    assert t.c.post('/admin/attendance/sessions/' + sid + '/end', headers=t.h).json()['session']['ended_at'] == ended['session']['ended_at']
    assert t.c.post('/admin/attendance/clear', headers=t.h, json={}).status_code == 400
    cleared = t.c.post('/admin/attendance/clear', headers=t.h, json={'class_id': str(t.cid)}).json()
    assert cleared['deleted_sessions'] == 1 and cleared['deleted_records'] == 1 and cleared['deleted_logins'] == 0
    t.c.post('/student/heartbeat', headers=sh)
    assert t.c.get('/admin/attendance/sessions/' + sid, headers=t.h).status_code == 404
    assert t.c.get('/admin/attendance/sessions', headers=t.h, params={'class_id': str(t.cid)}).json()['items'] == []
    assert t.db[att.RECORDS].count_documents({'session_id': sid}) == 0
    assert t.c.get('/admin/attendance/logins', headers=t.h, params={'class_id': str(t.cid)}).json()['total'] == 1


def test_rounds_same_day_are_independent(school):
    t = school
    first = t.start()
    sh = {'Authorization': 'Bearer ' + t.login().json()['token']}
    assert t.db[att.RECORDS].find_one({'session_id': first})['source'] == 'login'
    t.c.post('/student/logout', headers=sh)
    second = t.start()
    old = t.c.get('/admin/attendance/sessions/' + first, headers=t.h).json()
    new = t.c.get('/admin/attendance/sessions/' + second, headers=t.h).json()
    assert not old['session']['active'] and old['summary']['present'] == 1
    assert new['summary']['pending'] == 2
    t.db[att.SESSIONS].update_one({'_id': ObjectId(second)}, {'$set': {'ends_at': datetime.now() - timedelta(seconds=1)}})
    assert t.c.get('/admin/attendance/sessions/' + second, headers=t.h).json()['summary']['absent'] == 2
    t.login()
    assert t.db[att.RECORDS].count_documents({'session_id': second}) == 0


def test_device_block_toggle_logout_expiry_and_nat(school):
    t = school
    first = t.login(0, 'same_device_123').json()['token']
    assert t.login(1, 'same_device_123').status_code == 409
    # 相同客户端IP、不同设备不得误伤。
    second = t.login(1, 'different_device_123')
    assert second.status_code == 200
    t.c.post('/student/logout', headers={'Authorization': 'Bearer ' + second.json()['token']})
    t.c.post('/student/logout', headers={'Authorization': 'Bearer ' + first})
    assert t.login(1, 'same_device_123').status_code == 200
    t.db['students'].update_one({'_id': t.students[1]['_id']}, {'$set': {'session.last_seen_ts': time.time() - 3600}})
    assert t.login(0, 'same_device_123').status_code == 200
    r = t.c.put('/admin/config', headers=t.h, json={'one_student_per_device': 0})
    assert r.status_code == 200
    assert t.c.get('/admin/config', headers=t.h).json()['one_student_per_device'] == 0
    assert t.login(1, 'same_device_123').status_code == 200
    assert t.c.put('/admin/config', headers=t.h, json={'one_student_per_device': 2}).status_code == 422


def test_concurrent_device_login_has_one_winner(school):
    with ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(lambda i: school.login(i, 'concurrent_device_123'), [0, 1]))
    assert sorted(r.status_code for r in replies) == [200, 409]


def test_concurrent_start_leaves_exactly_one_open_round(school):
    t = school
    cls = t.db['classes'].find_one({'_id': t.cid})
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _: att.start_session(t.db, cls, 5), [0, 1]))
    docs = list(t.db[att.SESSIONS].find({'class_id': t.cid}))
    assert len(docs) == 2
    assert sum(att.active_window(s) for s in docs) == 1


def test_sorting_export_and_hostname_backfill(school, monkeypatch):
    t = school
    sid = t.start()
    for i, ip in enumerate(('10.0.0.10', '10.0.0.2')):
        att.touch_attendance(t.db, t.students[i], t.cid, ip, 'device_'+str(i), hostname=('PC-2', 'PC-10')[i])
    get = lambda **p: t.c.get('/admin/attendance/sessions/' + sid, headers=t.h, params=p).json()['items']
    assert [r['ip'] for r in get()] == ['10.0.0.2', '10.0.0.10']
    assert [r['hostname'] for r in get(sort_by='hostname')] == ['PC-2', 'PC-10']
    assert [r['ip'] for r in get(order='desc')] == ['10.0.0.10', '10.0.0.2']
    assert t.c.get('/admin/attendance/sessions/'+sid, headers=t.h, params={'sort_by':'bad'}).status_code == 400
    r = t.c.get('/admin/attendance/sessions/export', headers=t.h, params={'session_id': sid})
    assert r.status_code == 200 and r.content[:2] == b'PK'
    book = load_workbook(io.BytesIO(r.content))
    assert book.sheetnames == ['考勤明细', '轮次汇总', '学生汇总']
    assert [book['考勤明细'].cell(i, 13).value for i in (2, 3)] == ['10.0.0.2', '10.0.0.10']
    r = t.c.get('/admin/attendance/sessions/export', headers=t.h, params={'session_id': sid, 'sort_by':'hostname', 'order':'desc'})
    book = load_workbook(io.BytesIO(r.content))
    assert [book['考勤明细'].cell(i, 14).value for i in (2, 3)] == ['PC-10', 'PC-2']
    assert book['学生汇总'].max_row == 1  # 进行中不计缺勤汇总
    from services import login_session as ls
    t.db[att.RECORDS].update_one({'session_id': sid, 'student_oid': str(t.students[0]['_id'])},
        {'$unset': {'hostname': ''}, '$set': {'login_session_id': 'unused'}})
    monkeypatch.setattr(ls.settings, 'LOGIN_HOSTNAME_LOOKUP', 1)
    monkeypatch.setattr(ls, '_HOSTNAME_CACHE', {'10.0.0.10': (time.time(), 'ROOM-2')})
    monkeypatch.setattr(ls, '_lookup_hostname', lambda _: 'ROOM-2')
    ls._fill_hostname_async(t.db, ObjectId(), t.students[0]['_id'], 'unused', '10.0.0.10')
    assert get(sort_by='hostname')[1]['hostname'] == 'ROOM-2'


def test_time_range_export_boundaries_and_injection(school):
    t = school
    sid = t.start()
    t.db[att.SESSIONS].update_one({'_id': ObjectId(sid)}, {'$set': {
        'started_at': datetime(2026, 10, 1, 8), 'ends_at': datetime(2026, 10, 1, 9), 'date': '2026-10-01', 'note': '=HYPERLINK("bad")'}})
    params = {'class_id': str(t.cid), 'start': '2026-10-01T08:00', 'end': '2026-10-01T09:00'}
    r = t.c.get('/admin/attendance/sessions/export', headers=t.h, params=params)
    assert r.status_code == 200
    book = load_workbook(io.BytesIO(r.content))
    assert book['考勤明细'].max_row == 3
    assert book['考勤明细']['F2'].data_type != 'f'
    assert book['学生汇总'].max_row == 3
    params['end'] = '2026-10-01T08:00'
    assert t.c.get('/admin/attendance/sessions/export', headers=t.h, params=params).status_code == 400
    params.update(start='2026-10-01T09:00', end='2026-10-01T10:00')
    book = load_workbook(io.BytesIO(t.c.get('/admin/attendance/sessions/export', headers=t.h, params=params).content))
    assert book['考勤明细'].max_row == 1


def test_clear_includes_logins_only_if_requested_and_class_delete(school):
    t = school
    sid = t.start()
    t.login()
    assert t.c.delete('/admin/attendance/sessions/'+sid, headers=t.h).status_code == 200
    assert t.db['login_records'].count_documents({'class_id':t.cid}) == 1
    t.c.post('/admin/attendance/clear', headers=t.h, json={'class_id':str(t.cid), 'logins': True})
    assert t.db['login_records'].count_documents({'class_id':t.cid}) == 0
    t.start()
    t.c.delete('/admin/classes/'+str(t.cid), headers=t.h).raise_for_status()
    assert t.db[att.SESSIONS].count_documents({'class_id':t.cid}) == 0
    assert t.db[att.RECORDS].count_documents({'class_id':t.cid}) == 0


def test_machine_change_does_not_reuse_old_hostname(school):
    t = school
    sid = t.start()
    att.touch_attendance(t.db, t.students[0], t.cid, '10.0.0.2', 'old_device', hostname='PC-2')
    att.touch_attendance(t.db, t.students[0], t.cid, '10.0.0.2', 'old_device')
    assert t.db[att.RECORDS].find_one({'session_id': sid})['hostname'] == 'PC-2'
    att.touch_attendance(t.db, t.students[0], t.cid, '10.0.0.10', 'new_device')
    assert t.db[att.RECORDS].find_one({'session_id': sid})['hostname'] == ''


def test_missing_device_id_keeps_legacy_login_compatible(school):
    t = school
    assert t.login(0, 'shared_device_123').status_code == 200
    s = t.students[1]
    r = t.c.post('/student/login', json={'student_id':s['student_id'], 'invite_code':s['invite_code']})
    assert r.status_code == 200


def test_clear_racing_with_heartbeat_does_not_leave_records(school, monkeypatch):
    import threading
    t = school
    sid = t.start()
    reached, proceed = threading.Event(), threading.Event()
    original = att._mark
    def paused(*args, **kwargs):
        reached.set()
        assert proceed.wait(3)
        return original(*args, **kwargs)
    monkeypatch.setattr(att, '_mark', paused)
    with ThreadPoolExecutor(2) as pool:
        touch = pool.submit(att.touch_attendance, t.db, t.students[0], t.cid)
        assert reached.wait(3)
        clear = pool.submit(att.delete_sessions, t.db, {'_id': ObjectId(sid)})
        proceed.set()
        touch.result(timeout=5)
        assert clear.result(timeout=5)['deleted_sessions'] == 1
    assert not t.db[att.RECORDS].find_one({'session_id': sid})
    assert t.c.get('/admin/attendance/sessions/'+sid, headers=t.h).status_code == 404


@pytest.mark.parametrize('duration', [0, 721, True, '45', -1])
def test_start_validates_duration(school, duration):
    assert school.c.post('/admin/attendance/sessions', headers=school.h,
                         json={'class_id':str(school.cid), 'duration_minutes':duration}).status_code == 400
