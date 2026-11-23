"""真实浏览器验证轮次创建、IP/机器名排序、Excel下载、多轮与清除。

仅用于 run_isolated_review.py 的独立数据库；IP/机器名作为测试样本写入本次记录。
"""
import io
import json
import os
from pathlib import Path
import uuid

import httpx
from dotenv import dotenv_values
from openpyxl import load_workbook
from playwright.sync_api import sync_playwright, expect
from pymongo import MongoClient
from bson import ObjectId

ROOT = Path(__file__).resolve().parent.parent
if not os.environ.get('DATABASE_NAME', '').startswith('aitp_test_'):
    raise SystemExit('只能在隔离测试库运行')


def main():
    env = dotenv_values(ROOT.parent / 'deploy' / '.env')
    fixture = json.loads((ROOT / '_ui_fixture.json').read_text(encoding='utf-8'))
    cid = fixture['class_id']
    base = os.environ['E2E_BASE']
    mc = MongoClient(os.environ['DATABASE_URL'])
    db = mc[os.environ['DATABASE_NAME']]
    students = fixture['students']
    db['students'].update_many({'class_id': ObjectId(cid)}, {'$unset': {'is_placeholder': '', 'session': ''}})
    with httpx.Client(base_url=base, timeout=20) as c, sync_playwright() as pw:
        browser = pw.chromium.launch(channel='msedge', headless=True)
        page = browser.new_page(viewport={'width': 1600, 'height': 1000})
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))
        page.goto(base)
        page.locator('#tab-tea').click()
        page.locator('#u').fill(env['ADMIN_USERNAME'])
        page.locator('#p').fill(env['ADMIN_PASSWORD'])
        page.locator('#login-tea').click()
        page.locator('.sidebar').wait_for()
        h = {'Authorization': 'Bearer ' + page.evaluate('State.token')}
        try:
            page.locator('[data-tab="attendance"]').click()
            expect(page.locator('#att-sort')).to_have_value('ip')
            page.locator('#att-new-class').select_option(cid)
            page.locator('#att-duration').select_option('custom')
            page.locator('#att-custom-duration').fill('2')
            page.locator('#att-note').fill('浏览器第1节')
            with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/attendance/sessions')) as created:
                page.locator('#att-begin').click()
            sid = created.value.json()['session']['id']
            expect(page.locator('#att-summary')).to_contain_text('未到 2')
            print('[PASS] 开始考勤及默认IP升序')
            tokens = []
            for i, s in enumerate(students):
                r = c.post('/student/login', json={'student_id': s['student_id'], 'invite_code': s['invite_code'], 'device_id': uuid.uuid4().hex})
                r.raise_for_status()
                tokens.append(r.json()['token'])
                db['attendance_records'].update_one({'session_id': sid, 'student_oid': s['id']},
                    {'$set': {'ip': ('10.0.0.10', '10.0.0.2')[i], 'hostname': ('PC-2', 'PC-10')[i]}})
            page.locator('#att-go').click()
            expect(page.locator('#att-tbody tr').first).to_contain_text(students[1]['student_id'])
            page.locator('#att-sort').select_option('hostname')
            expect(page.locator('#att-tbody tr').first).to_contain_text(students[0]['student_id'])
            page.locator('#att-order').select_option('desc')
            expect(page.locator('#att-tbody tr').first).to_contain_text(students[1]['student_id'])
            print('[PASS] IP数值排序、机器名自然排序与降序')
            page.screenshot(path=str(ROOT / '_ui_shots' / 'attendance-sorting.png'), full_page=True)
            with page.expect_download() as download:
                page.locator('#att-single-export').click()
            exported = ROOT / '_ui_shots' / 'attendance-sorted.xlsx'
            download.value.save_as(exported)
            book = load_workbook(io.BytesIO(exported.read_bytes()))
            assert [book['考勤明细'].cell(i, 14).value for i in (2, 3)] == ['PC-10', 'PC-2']
            print('[PASS] 浏览器实际下载Excel，机器名顺序与页面一致')
            page.locator(f'[data-end="{sid}"]').first.click()
            page.locator('#m-ok').click()
            expect(page.locator('#att-summary')).to_contain_text('已结束')
            for token in tokens:
                c.post('/student/logout', headers={'Authorization': 'Bearer ' + token}).raise_for_status()
            page.locator('#att-note').fill('浏览器第2节')
            page.locator('#att-begin').click()
            page.locator('#m-ok').click()  # 30分钟内重新开始的确认
            expect(page.locator('#att-rounds tr')).to_have_count(2)
            expect(page.locator('#att-summary')).to_contain_text('未到 2')
            print('[PASS] 一日多轮互相独立，已退出学生不计本轮到课')
            page.screenshot(path=str(ROOT / '_ui_shots' / 'attendance-rounds.png'), full_page=True)
            page.locator('#att-clear').click()
            page.locator('#clr-mode').select_option('all')
            page.locator('#clr-class').select_option(cid)
            expect(page.locator('#clr-logins')).not_to_be_checked()
            page.locator('#m-ok').click()
            expect(page.locator('#att-rounds')).to_contain_text('暂无考勤轮次')
            page.locator('#att-go').click()
            expect(page.locator('#att-tbody')).to_contain_text('暂无轮次')
            assert db['attendance_records'].count_documents({'class_id': ObjectId(cid)}) == 0
            assert db['login_records'].count_documents({'class_id': ObjectId(cid)}) >= 2
            assert not errors, errors
            print('[PASS] 清除后不复活缺勤，保留登录流水，无JS异常')
        finally:
            c.post('/admin/attendance/clear', headers=h, json={'class_id': cid})
            browser.close()
            mc.close()
    print('考勤浏览器验收：5 PASS / 0 FAIL')


if __name__ == '__main__':
    main()
