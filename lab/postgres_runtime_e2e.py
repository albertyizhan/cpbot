"""Drive the compiled cpbot polling process over an isolated Bot API."""

from collections import deque
from datetime import datetime
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import select
import signal
import subprocess
from threading import Condition, Thread, Event
from zoneinfo import ZoneInfo
import re
import zipfile
import time


def exercise_runtime(base, source, sql, dsn, image, membership_dsn):
    incoming = deque()
    events = []
    files = {}
    delayed_files = {}
    rate_limits = deque()
    condition = Condition()
    update_id, message_id = 890001, 1000
    today = datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d')
    sql('runtime', "UPDATE cpbot.jobs SET state='done'; INSERT INTO cpbot.settings(cluster_id,key,value) "
        f"VALUES (1,'last_check','{today}'),(2,'last_check','{today}') ON CONFLICT(cluster_id,key) DO UPDATE SET value=excluded.value")
    sql('runtime', "INSERT INTO cpbot.chat_ownership VALUES(-1003001,1); "
        "INSERT INTO cpbot.bindings(cluster_id,mode,chat_id,title) VALUES(1,'lookup',-1003001,'验收查档群')")
    sql('runtime', "INSERT INTO cpbot.chat_ownership VALUES(-1004001,1); "
        "INSERT INTO cpbot.bindings(cluster_id,mode,chat_id,title) VALUES(1,'feed',-1004001,'验收直发'); "
        "UPDATE cpbot.teachers SET username='teacher_saved' WHERE (cluster_id,id)=(1,1); "
        "INSERT INTO cpbot.people(cluster_id,user_id) VALUES(1,42); "
        "INSERT INTO cpbot.settings VALUES(1,'cluster_member_sources','[-1000101]')")

    class BotAPI(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def send_bytes(self, data, content_type):
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except BrokenPipeError:
                pass

        def do_GET(self):
            if self.path == '/file/bot-test/photos/proof.jpg':
                self.send_bytes(image, 'image/jpeg')
                return
            key = self.path.rsplit('/', 1)[-1]
            if key in delayed_files:
                started, release = delayed_files[key]
                started.set()
                release.wait(20)
            self.send_bytes(files[key], 'application/octet-stream')

        def do_POST(self):
            nonlocal message_id
            method = self.path.rsplit('/', 1)[-1]
            payload = self.rfile.read(int(self.headers['Content-Length']))
            content_type = self.headers['Content-Type']
            if content_type.startswith('multipart/'):
                data = BytesParser(policy=policy.default).parsebytes(f'Content-Type: {content_type}\r\n\r\n'.encode() + payload)
                params = {}
                for part in data.iter_parts():
                    name = part.get_param('name', header='Content-Disposition')
                    value = part.get_payload(decode=True)
                    if name in ('photo', 'document'):
                        params[name] = value.hex()
                    else:
                        try:
                            params[name] = json.loads(value)
                        except ValueError:
                            params[name] = value.decode()
            else:
                params = json.loads(payload)
            with condition:
                event = {'method': method, 'params': params}
                if method == 'editMessageText' and params.get('text', '').startswith('图片资料 · 3 张'):
                    event['error'] = 502
                    events.append(event)
                    condition.notify_all()
                    with (base / 'bot-runtime-api.jsonl').open('a', encoding='utf-8') as out:
                        out.write(json.dumps(event, ensure_ascii=False) + '\n')
                    self.send_response(502)
                    self.end_headers()
                    return
                if rate_limits and rate_limits[0][0](method, params):
                    _, retry_after = rate_limits.popleft()
                    event['error'] = 429
                    events.append(event)
                    condition.notify_all()
                    with (base / 'bot-runtime-api.jsonl').open('a', encoding='utf-8') as out:
                        out.write(json.dumps(event, ensure_ascii=False) + '\n')
                    self.send_response(429)
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    self.wfile.write(json.dumps({'ok': False, 'error_code': 429, 'parameters': {'retry_after': retry_after}}).encode())
                    return
                if method == 'getMe':
                    result = {'id': 99, 'username': 'review_bot', 'first_name': 'cpbot', 'is_bot': True}
                elif method == 'getUpdates':
                    while incoming and incoming[0]['update_id'] < params['offset']:
                        incoming.popleft()
                    if not incoming:
                        condition.wait(0.35)
                    result = list(incoming)[:params.get('limit', 100)]
                elif method == 'getChat':
                    cid = params['chat_id']
                    linked = {-1000001: -1000101, -1000101: -1000001, -1000002: -1000102, -1000102: -1000002}
                    result = {'id': cid, 'title': f'验收 {cid}', 'type': 'channel' if cid in (-1000001, -1000002, -1004001) else 'supergroup', 'linked_chat_id': linked.get(cid, 0)}
                elif method == 'getChatAdministrators':
                    result = [
                        {'user': {'id': 710, 'first_name': '普通管理员'}, 'status': 'administrator'},
                        {'user': {'id': 711, 'first_name': '群主'}, 'status': 'creator'},
                        {'user': {'id': 712, 'first_name': '授权管理员'}, 'status': 'administrator', 'can_promote_members': True},
                    ]
                elif method == 'getChatMember' and params['user_id'] in (710, 711, 712) and params['chat_id'] in (-1000001, -1000101, -1003001, -1004001):
                    result = {'status': 'creator' if params['user_id'] == 711 else 'administrator',
                              'can_promote_members': params['user_id'] == 712}
                elif method == 'getChatMember':
                    result = {'status': 'administrator' if params['user_id'] == 99 or (params['user_id'] == 777 and params['chat_id'] == -1005001)
                              else 'member' if (params['chat_id'], params['user_id']) in ((-1000101, 2), (-1004001, 556), (-1003001, 8677037631)) else 'left',
                              'can_post_messages': True, 'can_edit_messages': True}
                elif method == 'getFile':
                    key = params['file_id']
                    result = {'file_path': 'photos/proof.jpg' if key == 'proof-photo' else 'backup/' + key}
                elif method in ('sendMessage', 'sendPhoto', 'sendDocument'):
                    message_id += 1
                    result = {'message_id': message_id}
                elif method == 'sendMediaGroup':
                    result = []
                    for _ in params['media']:
                        message_id += 1
                        result.append({'message_id': message_id, 'media_group_id': str(message_id - len(result))})
                elif method == 'editMessageText':
                    result = {'message_id': params['message_id']}
                else:
                    result = True
                event['result'] = result
                events.append(event)
                condition.notify_all()
                if method != 'getUpdates' or result:
                    with (base / 'bot-runtime-api.jsonl').open('a', encoding='utf-8') as out:
                        out.write(json.dumps(event, ensure_ascii=False) + '\n')
            self.send_bytes(json.dumps({'ok': True, 'result': result}).encode(), 'application/json')

    def wait_for(predicate, start=0):
        with condition:
            def ready():
                return next((event for event in events[start:] if predicate(event)), None)
            if not condition.wait_for(ready, timeout=20):
                raise AssertionError(f'Bot API 未出现期望响应。查看 {base / "bot-runtime-api.jsonl"}')
            return ready()

    def submit_update(value):
        nonlocal update_id
        with condition:
            start = len(events)
            value['update_id'] = update_id
            update_id += 1
            incoming.append(value)
            condition.notify_all()
            return start

    def private(text='', user=1, **extra):
        return submit_update({'message': {'chat': {'type': 'private', 'id': user}, 'message_id': 1,
                                         'from': {'id': user, 'first_name': '验收用户'}, 'text': text, **extra}})

    def panel_for(start, text, user=1):
        return wait_for(lambda e: e['method'] in ('sendMessage', 'editMessageText') and e['params'].get('chat_id') == user
                        and 'error' not in e and text in e['params'].get('text', ''), start)

    def callback(data, mid, user=1):
        return submit_update({'callback_query': {'id': f'c{update_id}', 'data': data,
            'message': {'message_id': mid, 'chat': {'type': 'private', 'id': user}}, 'from': {'id': user, 'first_name': '验收用户'}}})

    def click(panel, label, user=1):
        data = next(button['callback_data'] for row in panel['params']['reply_markup']['inline_keyboard']
                    for button in row if button['text'] == label)
        return callback(data, panel['result']['message_id'], user), data

    local = ThreadingHTTPServer(('127.0.0.1', 0), BotAPI)
    thread = Thread(target=local.serve_forever, daemon=True)
    thread.start()
    mini_url = 'https://reviews.example.invalid/'
    env = {**os.environ, 'DATABASE_URL': dsn, 'SUPERADMIN_IDS': '1,557', 'CPBOT_MINI_APP_URL': mini_url}
    cmd = [str(base / 'cpbot'), 'run-lab', '--source', str(source), '--api', f'http://127.0.0.1:{local.server_port}']
    with (base / 'bot-runtime.log').open('w', encoding='utf-8') as log:
        process = subprocess.Popen(cmd, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            poll = wait_for(lambda e: e['method'] == 'getUpdates')
            assert poll['params']['offset'] == 890001
            ordinary = panel_for(private('/admin', user=710), '管理后台', user=710)
            owner = panel_for(private('/admin', user=711), '管理后台', user=711)
            start, _ = click(owner, '🔐 管理权限', user=711)
            permissions = panel_for(start, '管理权限 · 黑名单', user=711)
            buttons = [button['text'] for row in permissions['params']['reply_markup']['inline_keyboard'] for button in row]
            assert sum('普通管理员' in text for text in buttons) == 1
            assert sum('🔒' in text for text in buttons) == 2
            start, _ = click(permissions, next(text for text in buttons if '普通管理员' in text), user=711)
            permissions = panel_for(start, '管理权限 · 黑名单', user=711)
            start, _ = click(ordinary, '修改集群名称', user=710)
            panel_for(start, '仅当前集群管理员', user=710)
            panel_for(private('/admin', user=710), '当前没有可管理的集群', user=710)
            panel_for(private('/admin', user=712), '管理后台', user=712)
            start, _ = click(permissions, '切换黑名单 / 白名单', user=711)
            permissions = panel_for(start, '管理权限 · 白名单', user=711)
            panel_for(private('/admin', user=710), '当前没有可管理的集群', user=710)
            buttons = [button['text'] for row in permissions['params']['reply_markup']['inline_keyboard'] for button in row]
            start, _ = click(permissions, next(text for text in buttons if '普通管理员' in text), user=711)
            permissions = panel_for(start, '管理权限 · 白名单', user=711)
            ordinary = panel_for(private('/admin', user=710), '管理后台', user=710)
            start, _ = click(ordinary, '🔐 管理权限', user=710)
            panel_for(start, '仅群主', user=710)
            start, _ = click(permissions, '切换黑名单 / 白名单', user=711)
            panel_for(start, '管理权限 · 黑名单', user=711)
            panel_for(private('/admin', user=710), '当前没有可管理的集群', user=710)
            sql('runtime', "DELETE FROM cpbot.settings WHERE cluster_id=1 AND key='admin_policy'")
            start = private('/start c1_review_1', user=555)
            panel_for(start, '请先加入', user=555)
            panel = panel_for(private('/start review_1'), '已填写 1/9 项')
            start, _ = click(panel, '提交')
            panel_for(start, '请补齐所有字段')
            start, _ = click(panel, '时间')
            panel_for(start, '请输入评价日期')
            panel_for(private('2026-02-30'), '日期格式应为 YYYY-MM-DD')
            panel = panel_for(private('2026-11-25'), '已填写 2/9 项')
            start, _ = click(panel, '出击证明')
            panel_for(start, '请以照片发送')
            panel_for(private('不是照片'), '请以照片方式发送')
            panel = panel_for(private(photo=[{'file_id': 'proof-photo', 'file_size': len(image)}]), '已上传')
            for i, field in enumerate(('人照', '颜值', '身材', '服务', '态度', '环境')):
                start, _ = click(panel, field)
                scores = panel_for(start, '评分')
                start, _ = click(scores, str(i+4))
                panel = panel_for(start, f'已填写 {i+3}/9 项')
            start, _ = click(panel, '过程')
            panel_for(start, '请发送过程文字')
            panel = panel_for(private('真实进程端到端验收 <&>'), '已填写 9/9 项')
            start, _ = click(panel, '预览')
            preview = panel_for(start, '车评预览')
            assert '【综合】：6.5' in preview['params']['text']
            assert '【老师】：老师1\n@teacher_saved\n' in preview['params']['text']
            start, submit_data = click(preview, '提交')
            panel_for(start, '车评 #2 已提交')
            start = callback(submit_data, preview['result']['message_id'])
            assert wait_for(lambda e: e['method'] == 'answerCallbackQuery' and '已过期' in e['params']['text'], start)
            public = wait_for(lambda e: e['method'] == 'sendPhoto' and e['params']['chat_id'] == -1000101)
            feed = wait_for(lambda e: e['method'] == 'sendPhoto' and e['params']['chat_id'] == -1004001)
            for delivery in (public, feed):
                params = delivery['params']
                assert params['photo'] == image.hex()
                assert '【老师】：老师1\n@teacher_saved\n' in params['caption']
                assert '【综合】：6.5' in params['caption'] and '【作者】' not in params['caption']
                assert '真实进程端到端验收 &lt;&amp;&gt;' in params['caption']
                assert params['reply_markup']['inline_keyboard'] == [[{
                    'text': '评价当前老师', 'url': 'https://t.me/review_bot?start=c1_review_1',
                }]]
            assert public['params']['reply_parameters']['message_id'] == 30
            assert 'reply_parameters' not in feed['params']
            review_command = '/start ' + feed['params']['reply_markup']['inline_keyboard'][0][0]['url'].split('start=')[1]
            panel_for(private(review_command, user=556), '请联系集群管理员确认该频道', user=556)
            panel_for(private(review_command, user=557), '已填写 1/9 项', user=557)
            selector = panel_for(private('/admin'), '选择要管理的集群')
            admin = panel_for(click(selector, '1')[0], '管理后台')
            bindings = panel_for(click(admin, '📣 频道 / 群绑定')[0], '频道 / 群绑定')
            binding = panel_for(click(bindings, '车评直发 · 验收直发')[0], '请在「成员资格来源」勾选此频道')
            sources = panel_for(click(binding, '成员资格来源')[0], '已启用成员核验')
            sources = panel_for(click(sources, '◻️ 验收直发')[0], '已启用成员核验')
            panel_for(private(review_command, user=556), '已填写 1/9 项', user=556)
            panel_for(private(review_command, user=555), '请先加入', user=555)
            panel_for(click(sources, '✅ 验收直发')[0], '已启用成员核验')
            panel_for(private(review_command, user=556), '请先加入', user=556)
            wait_for(lambda e: e['method'] == 'getUpdates' and e['params']['offset'] == update_id, start=0)
            assert sql('runtime', "SELECT author,status,data->>'综合' FROM cpbot.reviews WHERE (cluster_id,id)=(1,2)") == '1|accepted|6.5'
            assert sql('runtime', 'SELECT count(*) FROM cpbot.reviews') == '3'
            assert sql('runtime', "SELECT count(*) FROM cpbot.publications WHERE (cluster_id,review,photo)=(1,2,true)") == '2'
            assert sql('runtime', "SELECT count(*) FROM cpbot.jobs WHERE (cluster_id,review,kind)=(1,2,'proof')") == '0'
            assert sql('runtime', "SELECT count(*) FROM cpbot.drafts WHERE (cluster_id,user_id)=(1,1)") == '0'
            path = sql('runtime', "SELECT data->>'出击证明' FROM cpbot.reviews WHERE (cluster_id,id)=(1,2)")
            assert (Path(source).parent / 'proofs' / path).read_bytes() == image
            home = panel_for(private('/start'), '车评主菜单')
            inline = home['params']['reply_markup']['inline_keyboard']
            assert inline[0] == [{'text': '📖 查车评', 'web_app': {'url': mini_url}}], inline
            start, _ = click(home, '📋 我的车评')
            mine = panel_for(start, '我的车评')
            assert f"https://t.me/c/0101/{public['result']['message_id']}" in mine['params']['text']
            start, _ = click(mine, '返回主菜单')
            home = panel_for(start, '车评主菜单')
            start, _ = click(home, '🔎 找老师')
            picker = panel_for(start, '选择集群')
            start, _ = click(picker, '1')
            teachers = panel_for(start, '选择老师')
            for term, expected in (('师1', True), ('1师', False), ('师师', False), ('%', False),
                                   ('@teacher_s', False), ('@TEACHER_SAVED', True), ('全部', True)):
                teachers = panel_for(private(term), '选择老师')
                buttons = teachers['params']['reply_markup']['inline_keyboard']
                assert any(b['text'] == '老师1 · #1' for row in buttons for b in row) == expected, term
            start, _ = click(teachers, '老师1 · #1')
            listing = panel_for(start, '老师1 · 车评')
            assert f"#{2} · 2026-11-25" in listing['params']['text']

            panel_for(private('/start', user=42, date=int(datetime.now().timestamp()), **{
                'from': {'id': 42, 'username': 'teacher_live', 'first_name': '老师1'}}), '车评主菜单', user=42)
            sql('runtime', "INSERT INTO cpbot.drafts(cluster_id,user_id,data,token) "
                "SELECT 1,2,data || jsonb_build_object('过程',repeat('长',1200)),'long-draft' "
                "FROM cpbot.reviews WHERE (cluster_id,id)=(1,2)")
            long_draft = panel_for(private('/start c1_review_1', user=2), '已填写 9/9 项', user=2)
            start, _ = click(long_draft, '提交', user=2)
            panel_for(start, '图片说明最多 1024 字', user=2)
            assert sql('runtime', "SELECT count(*) FROM cpbot.reviews WHERE (cluster_id,author)=(1,2)") == '0'
            start, _ = click(long_draft, '出击证明 ✅', user=2)
            proof_panel = panel_for(start, '选填', user=2)
            start, _ = click(proof_panel, '移除证明', user=2)
            clean_draft = panel_for(start, '已移除出击证明', user=2)
            start, _ = click(clean_draft, '提交', user=2)
            submitted = panel_for(start, '已提交', user=2)
            plain_review_id = int(re.search(r'车评 #(\d+) 已提交', submitted['params']['text']).group(1))
            plain_deliveries = []
            for chat in (-1000101, -1004001):
                plain = wait_for(lambda e: e['method'] == 'sendMessage' and e['params']['chat_id'] == chat, start)
                assert '【老师】：老师1\n@teacher_live\n' in plain['params']['text']
                assert '长' * 1200 in plain['params']['text']
                assert plain['params']['reply_markup'] == feed['params']['reply_markup']
                plain_deliveries.append(plain)
            assert plain_deliveries[0]['params']['reply_parameters']['message_id'] == 30
            assert 'reply_parameters' not in plain_deliveries[1]['params']

            start = submit_update({'message': {'chat': {'type': 'supergroup', 'id': -1003001},
                'message_id': 98, 'from': {'id': 1}, 'date': 1760000100, 'text': '@customer'}})
            group_card = wait_for(lambda e: e['method'] == 'sendMessage' and e['params']['chat_id'] == -1003001, start)
            assert re.fullmatch(
                r'名称：客户\nID：6789123456789\n用户名：@customer\n是否在群：否\n'
                r'查询时间：\d{4}-\d{2}-\d{2} \d{2}:\d{2}\n🏷️ 标签：标签1', group_card['params']['text'])
            assert group_card['params']['reply_parameters']['message_id'] == 98
            link = group_card['params']['reply_markup']['inline_keyboard'][0][0]['url']
            panel_for(private('/start ' + link.split('start=')[1]), '发送要追加的标签')
            panel_for(private('新版标签'), '标签1、新版标签')
            assert sql('runtime', 'SELECT cluster_id,tags FROM cpbot.people WHERE user_id=6789123456789 ORDER BY cluster_id') == (
                '1|标签1、新版标签\n2|标签2')
            assert sql('runtime', "SELECT count(*) FROM cpbot.history WHERE action='新增标签'") == '1'

            # The member is in the lookup group but not in the configured target.
            sql('runtime', "INSERT INTO cpbot.membership_targets VALUES(1,-1000101,'验收判定群'); "
                "INSERT INTO cpbot.people(cluster_id,user_id,tags) VALUES(1,8677037631,'标签甲、标签乙')")
            start = submit_update({'message': {'chat': {'type': 'supergroup', 'id': -1003001},
                'message_id': 99, 'from': {'id': 1}, 'date': 1760000101, 'text': '@unseen_customer',
                'forward_origin': {'type': 'user', 'date': 1760000000, 'sender_user': {
                    'id': 8677037631, 'first_name': '这事不好说', 'last_name': '这事不好说'}}}})
            forwarded = wait_for(lambda e: e['method'] == 'sendMessage' and e['params'].get('text', '').startswith(
                '名称：这事不好说'), start)
            assert re.fullmatch(
                r'名称：这事不好说 这事不好说\nID：8677037631\n用户名：未知\n是否在群：否\n'
                r'查询时间：\d{4}-\d{2}-\d{2} \d{2}:\d{2}\n🏷️ 标签：标签甲，标签乙', forwarded['params']['text'])
            unknown = wait_for(lambda e: e['method'] == 'sendMessage' and e['params'].get('text', '').startswith(
                '名称：未知\nID：未知\n用户名：@unseen_customer'), start)
            assert re.fullmatch(
                r'名称：未知\nID：未知\n用户名：@unseen_customer\n是否在群：无法确认\n'
                r'查询时间：\d{4}-\d{2}-\d{2} \d{2}:\d{2}\n🏷️ 标签：无', unknown['params']['text'])
            sql('runtime', 'DELETE FROM cpbot.membership_targets WHERE cluster_id=1')
            selector = panel_for(private('/admin'), '选择要管理的集群')
            start, _ = click(selector, '1')
            admin = panel_for(start, '管理后台')
            start, _ = click(admin, '📤 发布任务')
            jobs = panel_for(start, '发布任务')
            start, _ = click(jobs, '暂停任务')
            jobs = panel_for(start, '已暂停')
            start, _ = click(jobs, '返回')
            admin = panel_for(start, '管理后台')
            assert all(button['text'] != '📥 批量导入老师'
                       for row in admin['params']['reply_markup']['inline_keyboard'] for button in row)
            start, _ = click(admin, '➕ 添加老师')
            panel_for(start, '请发送一位老师')
            panel_for(private('新增甲\n新增乙'), '老师名称需要')
            prompt = panel_for(private('取消老师'), '👱‍♀️艺名：取消老师')
            assert sql('runtime', "SELECT count(*) FROM cpbot.teachers WHERE name='取消老师'") == '0'
            start, _ = click(prompt, '取消 / 返回')
            panel_for(start, '请发送一位老师')
            prompt = panel_for(private('新增甲'), '👱‍♀️艺名：新增甲')
            def labels(form):
                rows = form['params']['reply_markup']['inline_keyboard']
                assert all(len(row) == 1 for row in rows)
                return [row[0]['text'] for row in rows]

            def fill(form, label, value):
                panel_for(click(form, label)[0], '请发送「')
                return panel_for(private(value), '各项均可选填')

            assert labels(prompt) == ['地区', '联系', '双向', '价格', '图片资料', '取消 / 返回', '完成输入']
            panel_for(click(prompt, '地区')[0], '请发送「地区」')
            panel_for(private('长' * 1501), '最多 1500 字')
            form = panel_for(private('香港 <九龙>'), '各项均可选填')
            assert labels(form)[0] == '✅ 地区'
            form = fill(form, '联系', 'https://example.invalid/a;b?x=1&y=2\n@waitingteacher')
            form = fill(form, '双向', '是')
            form = fill(form, '价格', '1000')
            assert sql('runtime', "SELECT count(*) FROM cpbot.teachers WHERE name IN ('新增甲','新增乙','取消老师')") == '0'
            admin = panel_for(click(form, '完成输入')[0], '老师已添加')
            assert sql('runtime', "SELECT region,contact,bidirectional,price FROM cpbot.teachers WHERE name='新增甲'") == (
                '香港 <九龙>|https://example.invalid/a;b?x=1&y=2\n@waitingteacher|是|1000')
            # Contact text is independent of the optional teacher account binding.
            assert sql('runtime', "SELECT user_id IS NULL AND username IS NULL FROM cpbot.teachers WHERE name='新增甲'") == 't'
            start, _ = click(admin, '➕ 添加老师')
            panel_for(start, '请发送一位老师')
            panel_for(private('新增甲'), '此老师名称已经存在')
            form = panel_for(private('新增乙'), '👱‍♀️艺名：新增乙')
            admin = panel_for(click(form, '完成输入')[0], '老师已添加')
            start, _ = click(admin, '👩‍🏫 老师列表')
            roster = panel_for(start, '老师列表')
            teacher_a = next(button['text'] for row in roster['params']['reply_markup']['inline_keyboard']
                             for button in row if button['text'].startswith('新增甲 · #'))
            start, _ = click(roster, teacher_a)
            detail = panel_for(start, '车评用户名：暂无')
            start, _ = click(detail, '登记用户名')
            panel_for(start, '发送老师的 Telegram @用户名')
            detail = panel_for(private('@waitingteacher'), '等待识别 @waitingteacher')
            panel_for(private('/start', user=99991, **{'from': {'id': 99991, 'username': 'waitingteacher'}}), '车评主菜单', user=99991)
            assert sql('runtime', "SELECT user_id FROM cpbot.teachers WHERE name='新增甲'") == '99991'
            start, _ = click(detail, '返回老师列表')
            roster = panel_for(start, '老师列表')
            new_teacher = next(button['text'] for row in roster['params']['reply_markup']['inline_keyboard']
                               for button in row if button['text'].startswith('新增乙 · #'))
            start, _ = click(roster, new_teacher)
            detail = panel_for(start, '车评用户名：暂无')
            # Two real admin sessions start from the same published photo.
            sql('runtime', "UPDATE cpbot.teachers SET profile_photos='{old-photo}',price=repeat('长',915) WHERE name='新增乙'")
            panel_for(click(detail, '修改名称')[0], '发送新的老师名称')
            panel_for(private('新增甲'), '此老师名称已经存在')
            panel_for(private('名' * 80), '图文专帖超过')
            assert sql('runtime', "SELECT count(*) FROM cpbot.teachers WHERE name='新增乙'") == '1'
            detail = panel_for(private('新增乙'), '老师资料已保存')
            other = panel_for(private('/admin', user=711), '管理后台', user=711)
            other = panel_for(click(other, '👩‍🏫 老师列表', 711)[0], '老师列表', 711)
            other = panel_for(click(other, new_teacher, 711)[0], '车评用户名：暂无', 711)
            stale = panel_for(click(other, '修改资料', 711)[0], '各项均可选填', 711)
            panel_for(click(stale, '✅ 价格', 711)[0], '请发送「价格」', 711)
            stale = panel_for(private('其他管理员的价格', 711), '各项均可选填', 711)
            form = panel_for(click(detail, '修改资料')[0], '各项均可选填')
            photos = panel_for(click(form, '✅ 图片资料（1 张）')[0], '图片资料 · 1 张')
            form = panel_for(click(photos, '清空图片')[0], '各项均可选填')
            price_prompt = panel_for(click(form, '✅ 价格')[0], '请发送「价格」')
            form = panel_for(click(price_prompt, '清空此项')[0], '各项均可选填')
            detail = panel_for(click(form, '完成输入')[0], '老师资料已保存')
            panel_for(click(stale, '完成输入', 711)[0], '本次未保存', 711)
            assert sql('runtime', "SELECT profile_photos IS NULL AND price='' FROM cpbot.teachers WHERE name='新增乙'") == 't'
            start, _ = click(detail, '修改资料')
            form = panel_for(start, '👱‍♀️艺名：新增乙')
            assert not any(label.startswith('✅') for label in labels(form))
            form = fill(form, '地区', '九龙')
            form = fill(form, '联系', '@new_teacher_b')
            form = fill(form, '双向', '未提供')
            form = fill(form, '价格', '2000')
            photos = panel_for(click(form, '图片资料')[0], '图片资料 · 0 张')
            panel_for(private('不是照片'), '请以照片形式发送图片')
            album = ['large', 'second', 'third', 'fourth', 'fifth']
            with condition:
                start = len(events)
                for i, photo in enumerate(album):
                    private(photo=[{'file_id': f'small-{i}'}, {'file_id': photo}],
                            media_group_id='teacher-album', message_id=2000 + i)
            wait_for(lambda e: e.get('error') == 502 and e['params']['text'].startswith('图片资料 · 3 张'), start)
            panel_for(start, '图片资料 · 5 张')
            # A click already in flight from the photo screen remains valid.
            form = panel_for(click(photos, '返回资料列表')[0], '各项均可选填')
            assert labels(form)[:5] == ['✅ 地区', '✅ 联系', '✅ 双向', '✅ 价格', '✅ 图片资料（5 张）']
            detail = panel_for(click(form, '完成输入')[0], '老师资料已保存')
            form = panel_for(click(detail, '修改资料')[0], '各项均可选填')
            photos = panel_for(click(form, '✅ 图片资料（5 张）')[0], '图片资料 · 5 张')
            start, _ = click(photos, '查看图片')
            for photo in album:
                wait_for(lambda e: e['method'] == 'sendPhoto' and e['params'].get('photo') == photo and e['params']['chat_id'] == 1, start)
            form = panel_for(click(photos, '返回资料列表')[0], '各项均可选填')
            price = panel_for(click(form, '✅ 价格')[0], '请发送「价格」')
            form = panel_for(click(price, '清空此项')[0], '各项均可选填')
            assert labels(form)[3] == '价格'
            form = fill(form, '价格', '2500')
            detail = panel_for(click(form, '完成输入')[0], '老师资料已保存')
            assert '💲价格：2500' in detail['params']['text']
            start, _ = click(detail, '绑定本人账号（可选）')
            panel_for(start, '发送老师的 Telegram 数字 ID')
            detail = panel_for(private('88888'), '老师资料已保存')
            binding = next(line for line in detail['params']['text'].splitlines() if line.startswith('已绑定本人账号'))
            start, _ = click(detail, '登记用户名')
            panel_for(start, '发送老师的 Telegram @用户名')
            panel_for(private('@teacher_live'), '此用户名属于另一个已知账号')
            detail = panel_for(private('@new_teacher_b'), '车评显示：@new_teacher_b')
            assert binding in detail['params']['text'].splitlines()
            start, _ = click(detail, '返回老师列表')
            roster = panel_for(start, '老师列表')
            start, _ = click(roster, '返回管理后台')
            admin = panel_for(start, '管理后台')
            start, _ = click(admin, '评论按钮')
            grid = panel_for(start, '选择格子编辑')
            start, _ = click(grid, '＋')
            cell = panel_for(start, '评论按钮')
            start, _ = click(cell, '填写名称和链接')
            panel_for(start, '分两行')
            cell = panel_for(private('关于评价\nhttps://example.invalid/{review_id}'), '关于评价')
            start, _ = click(cell, '返回格子')
            grid = panel_for(start, '选择格子编辑')
            start, _ = click(grid, '返回')
            admin = panel_for(start, '管理后台')
            start, _ = click(admin, '📤 发布任务')
            jobs = panel_for(start, '发布任务')
            resume, _ = click(jobs, '继续任务')
            jobs = panel_for(resume, '发布任务')
            tid_b = int(sql('runtime', "SELECT id FROM cpbot.teachers WHERE name='新增乙'"))
            album_post = wait_for(lambda e: e['method'] == 'sendMediaGroup' and e['params']['chat_id'] == -1000001, resume)
            assert [item['media'] for item in album_post['params']['media']] == album
            assert len({msg['media_group_id'] for msg in album_post['result']}) == 1
            album_id = album_post['result'][0]['message_id']
            caption = album_post['params']['media'][0]['caption']
            assert '👱‍♀️艺名：新增乙' in caption and '💲价格：2500' in caption
            assert f'https://t.me/review_bot?start=c1_review_{tid_b}' in caption
            assert '返回老师专帖' not in caption
            assert sql('runtime', f'SELECT message FROM cpbot.posts WHERE (cluster_id,teacher)=(1,{tid_b})') == str(album_id)
            published = [(2, public), (2, feed)]
            published.extend((plain_review_id, plain) for plain in plain_deliveries)
            for review_id, delivery in published:
                target = delivery['params']['chat_id'], delivery['result']['message_id']
                updated = wait_for(lambda e: e['method'] == 'editMessageReplyMarkup' and
                                   (e['params']['chat_id'], e['params']['message_id']) == target, resume)
                assert updated['params']['reply_markup']['inline_keyboard'] == [[
                    {'text': '评价当前老师', 'url': 'https://t.me/review_bot?start=c1_review_1'},
                    {'text': '关于评价', 'url': f'https://example.invalid/{review_id}'},
                ]]
            start, _ = click(jobs, '返回')
            admin = panel_for(start, '管理后台')
            panel_for(private(f'/start c1_review_{tid_b}', user=2), '【老师】：新增乙', user=2)
            start, _ = click(admin, '🛠 车评处理')
            panel_for(start, '发送要处理的车评编号')
            detail = panel_for(private('2'), '车评 #2')
            start, _ = click(detail, '更正字段')
            editor = panel_for(start, '更正车评 #2')
            start, _ = click(editor, '时间')
            panel_for(start, '请输入评价日期')
            panel_for(private('2026-02-30'), '日期格式应为')
            editor = panel_for(private('2026-11-26'), '更正已保存')
            start, _ = click(editor, '人照')
            scores = panel_for(start, '评分')
            panel_for(private('11'), '请使用 1～10')
            start, _ = click(scores, '10')
            editor = panel_for(start, '更正已保存')
            assert sql('runtime', "SELECT data->>'人照',data->>'综合',data->>'时间',author,anonymous,teacher FROM cpbot.reviews WHERE (cluster_id,id)=(1,2)") == '10|7.5|2026-11-26|1|1|1'
            start, _ = click(editor, '过程')
            panel_for(start, '请发送过程文字')
            panel_for(private('超' * 1601), '过程需要 1～1600 字')
            panel_for(private('长' * 1000), '完整图片说明最多 1024 字')
            editor = panel_for(private('按钮更正的过程'), '更正已保存')
            panel_for(private('{"老师":2}'), '包含不可修改的字段')
            panel_for(private('{"人照":11}'), '分数需要 1～10')
            panel_for(private('{"作者":2,"匿名":false}'), '包含不可修改的字段')
            start, _ = click(editor, '批量更正（JSON）')
            panel_for(start, '发送要更正的日期')
            start = private('{"过程":"管理员更正后的过程"}')
            detail = panel_for(start, '更正已保存')
            for delivery in (public, feed):
                target = delivery['params']['chat_id'], delivery['result']['message_id']
                corrected = wait_for(lambda e: e['method'] == 'editMessageCaption' and
                                     (e['params']['chat_id'], e['params']['message_id']) == target and
                                     '管理员更正后的过程' in e['params']['caption'], start)
                assert '管理员更正后的过程' in corrected['params']['caption']
            start, _ = click(detail, '撤下车评')
            confirm = panel_for(start, '撤下后车评不再计分')
            sql('runtime', "UPDATE cpbot.jobs SET state='blocked',error='证明图不可用' WHERE (cluster_id,kind,review)=(1,'comment',2)")
            start, _ = click(confirm, '确认撤下')
            detail = panel_for(start, '车评已撤下')
            assert sql('runtime', "SELECT state FROM cpbot.jobs WHERE (cluster_id,kind,review)=(1,'comment',2)") == 'superseded'
            for delivery in (public, feed):
                target = delivery['params']['chat_id'], delivery['result']['message_id']
                removed = wait_for(lambda e: e['method'] == 'editMessageMedia' and
                                   (e['params']['chat_id'], e['params']['message_id']) == target, start)
                assert removed['params']['media']['caption'] == '此评价已由管理员撤下。'
                assert removed['params']['reply_markup'] == {'inline_keyboard': []}
            start, _ = click(detail, '返回')
            admin = panel_for(start, '管理后台')
            # Retry only the outbound request while keeping this user's order.
            with condition:
                rate_limits.append((lambda method, p: method == 'sendMessage' and p.get('chat_id') == 720, 6))
            slow = private('/start', user=720)
            limited = wait_for(lambda e: e.get('error') == 429, slow)
            first_id = update_id - 1
            private('/cancel', user=720)
            fast = private('/start', user=721)
            began = time.monotonic()
            panel_for(fast, '车评主菜单', user=721)
            assert time.monotonic() - began < 4
            assert not any(e['method'] == 'sendMessage' and e['params'].get('chat_id') == 720 and 'error' not in e for e in events[slow:])
            sql('runtime', "INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,generation) VALUES(1,'summary',1,1,909090909)")
            wait_for(lambda e: e['method'] == 'editMessageText' and e['params'].get('chat_id') == -1000001, slow)
            assert int(sql('runtime', "SELECT value FROM cpbot.settings WHERE (cluster_id,key)=(1,'offset')")) == first_id
            with condition:
                assert condition.wait_for(lambda: len([e for e in events[slow:] if e['method'] == 'sendMessage' and e['params'].get('chat_id') == 720 and 'error' not in e]) == 2, timeout=12)
            successes = [e for e in events[slow:] if e['method'] == 'sendMessage' and e['params'].get('chat_id') == 720 and 'error' not in e]
            assert limited['params'] == successes[0]['params']
            assert successes[0]['params'] != successes[1]['params']

            # Persist a text attempt at an older generation and non-default settings.
            expected_policy = {'mode': 'whitelist', 'blacklist': [710], 'whitelist': [710, 555]}
            sql('runtime', "INSERT INTO cpbot.settings(cluster_id,key,value) VALUES "
                "(1,'admin_policy','" + json.dumps(expected_policy) + "'),(1,'teacher_trash_days','0073'),"
                "(2,'teacher_trash_days','111') ON CONFLICT(cluster_id,key) DO UPDATE SET value=excluded.value; "
                "INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,review,generation,state,attempt_generation) "
                "VALUES(1,'check',1,1,1,20261129,'uncertain',7)")
            start, _ = click(admin, '📤 发布任务')
            jobs = panel_for(start, '发布任务')
            historical_id = int(sql('runtime', "SELECT id FROM cpbot.jobs WHERE (cluster_id,kind,generation)=(1,'check',20261129)"))
            label = next(button['text'] for row in jobs['params']['reply_markup']['inline_keyboard'] for button in row if button['text'].startswith(f'#{historical_id} '))
            start, _ = click(jobs, label)
            history_job = panel_for(start, f'任务 #{historical_id}')
            assert '发送代：7' in history_job['params']['text'] and '属于历史代' in history_job['params']['text']
            assert '当前讨论根消息：30' in history_job['params']['text'] and 'https://t.me/c/0101/30' in history_job['params']['text']
            assert '第 7 代正文：未登记' in history_job['params']['text']
            start, _ = click(history_job, '返回')
            jobs = panel_for(start, '发布任务')
            sql('runtime', f"UPDATE cpbot.jobs SET attempt_generation=1 WHERE (cluster_id,id)=(1,{historical_id})")
            start, _ = click(jobs, label)
            known_job = panel_for(start, f'任务 #{historical_id}')
            assert '第 1 代正文：31' in known_job['params']['text'] and 'https://t.me/c/0101/31' in known_job['params']['text']
            sql('runtime', f"UPDATE cpbot.jobs SET attempt_generation=7 WHERE (cluster_id,id)=(1,{historical_id})")
            start, _ = click(known_job, '返回')
            jobs = panel_for(start, '发布任务')
            start, _ = click(jobs, '返回')
            admin = panel_for(start, '管理后台')
            sql('runtime', 'UPDATE cpbot.publications SET missing=true WHERE (cluster_id,binding,review)=(1,1,2)')
            start, _ = click(admin, '💾 导出数据备份')
            admin = panel_for(start, '备份文件已发送')
            docs = [bytes.fromhex(e['params']['document']) for e in events[start:] if e['method'] == 'sendDocument']
            assert len(docs) == 2
            exported = json.loads(docs[0])
            assert all('review_date' not in row for row in exported['tables']['jobs'])
            assert sum(row.get('photo', False) for row in exported['tables']['publications']) == 2
            assert [row['review'] for row in exported['tables']['publications'] if row.get('missing')] == [2]
            assert exported['admin_policy'] == expected_policy
            assert exported['teacher_trash_days'] == 73
            exported_teacher = next(row for row in exported['tables']['teachers'] if row['name'] == '新增乙')
            assert exported_teacher['publish_profile_photos'] is True
            assert exported_teacher['profile_photos'] == album
            exported_post = next(row for row in exported['tables']['posts'] if row['teacher'] == tid_b and row['profile_album'])
            assert exported_post['history_from'] == 1
            assert exported_post['profile_album'] == {'photos': album, 'messages': [msg['message_id'] for msg in album_post['result']]}
            assert [exported_teacher[key] for key in ('region', 'contact', 'bidirectional', 'price')] == [
                '九龙', '@new_teacher_b', '未提供', '2500']
            text_attempt = next(row for row in exported['tables']['jobs'] if row['generation'] == 20261129)
            assert text_attempt['attempt_generation'] == 7 and not text_attempt.get('attempt_photo', False)
            (base/'export.json').write_bytes(docs[0])
            (base/'export.zip').write_bytes(docs[1])
            files.update({'roundtrip.json': docs[0], 'roundtrip.zip': docs[1]})
            sql('runtime', "UPDATE cpbot.settings SET value='9' WHERE (cluster_id,key)=(1,'teacher_trash_days'); "
                "UPDATE cpbot.settings SET value='{\"mode\":\"blacklist\",\"blacklist\":[],\"whitelist\":[]}' "
                "WHERE (cluster_id,key)=(1,'admin_policy')")
            start, _ = click(admin, '📥 导入数据备份')
            panel_for(start, '发送同一批')
            files['slow.zip'] = docs[1]
            began_download, release_download = Event(), Event()
            delayed_files['slow.zip'] = (began_download, release_download)
            start = private(document={'file_id':'slow.zip','file_name':'slow.zip','file_size':len(docs[1])})
            assert began_download.wait(10)
            panel_for(private('/start', user=722), '车评主菜单', user=722)
            release_download.set()
            panel_for(start, '已收到图片 ZIP')
            for index, (field, value, error) in enumerate((
                ('admin_policy', {'mode': 'unknown'}, '管理权限模式无效'),
                ('admin_policy', {'mode': 'blacklist', 'blacklist': [710, 710]}, '管理权限名单无效'),
                ('admin_policy', {'mode': 'whitelist', 'whitelist': [-1]}, '管理权限名单无效'),
                ('teacher_trash_days', 0, '保留天数须为'),
                ('teacher_trash_days', 3651, '保留天数须为'),
            )):
                invalid = {**exported, field: value}
                key = f'invalid-{index}.json'
                files[key] = json.dumps(invalid).encode()
                (base/key).write_bytes(files[key])
                panel_for(private(document={'file_id': key, 'file_name': key, 'file_size': len(files[key])}), error)
                assert sql('runtime', "SELECT value FROM cpbot.settings WHERE (cluster_id,key)=(1,'teacher_trash_days')") == '9'
                assert sql('runtime', 'SELECT count(*) FROM cpbot.bindings WHERE cluster_id=1 AND active=1') == '3'
            restored = panel_for(private(document={'file_id':'roundtrip.json','file_name':'roundtrip.json','file_size':len(docs[0])}), '备份校验通过')
            assert sql('runtime', 'SELECT count(*) FROM cpbot.bindings WHERE cluster_id=1 AND active=1') == '3'
            # Two real local files individually fit the photo cap while the
            # complete protection ZIP exceeds Telegram's document allowance.
            heavy_names = ['d' * 32 + '.jpg', 'e' * 32 + '.jpg']
            for name in heavy_names:
                (Path(source).parent/'proofs'/name).write_bytes(image + b'\0' * ((10 << 20) - len(image)))
            sql('runtime', "UPDATE cpbot.reviews SET data=jsonb_set(data,'{出击证明}',to_jsonb(CASE WHEN id=1 THEN '" + heavy_names[0] + "' ELSE '" + heavy_names[1] + "' END)) WHERE cluster_id=1 AND data?'出击证明'")
            owner_admin = panel_for(private('/admin', user=711), '管理后台', user=711)
            start, _ = click(owner_admin, '💾 导出数据备份', user=711)
            panel_for(start, '图片 ZIP 超过 19 MB', user=711)
            # Existing data exceeds Telegram's JSON cap, but local protection
            # must still be complete before an otherwise valid import commits.
            sql('runtime', "INSERT INTO cpbot.audit(cluster_id,actor,action,detail,created) "
                "SELECT 1,1,'large-recovery',repeat('x',1024*1024),extract(epoch FROM now()) FROM generate_series(1,16)")
            owner_admin = panel_for(private('/admin', user=711), '管理后台', user=711)
            start, _ = click(owner_admin, '💾 导出数据备份', user=711)
            panel_for(start, 'JSON 数据超过 15 MB', user=711)
            blocker = Path(source).parent/'recovery'
            blocker.write_text('isolated recovery write failure', encoding='utf-8')
            start, _ = click(restored, '确认覆盖并恢复')
            panel_for(start, '无法保存恢复前的图片备份')
            assert sql('runtime', "SELECT count(*) FROM cpbot.audit WHERE action='large-recovery'") == '16'
            assert sql('runtime', 'SELECT count(*) FROM cpbot.bindings WHERE cluster_id=1 AND active=1') == '3'
            blocker.unlink()
            start, _ = click(restored, '确认覆盖并恢复')
            admin = panel_for(start, '备份已恢复')
            assert sql('runtime', 'SELECT count(*) FROM cpbot.bindings WHERE cluster_id=1 AND active=1') == '0'
            assert sql('runtime', 'SELECT count(*) FROM cpbot.bindings WHERE cluster_id=2 AND active=1') == '1'
            assert sql('runtime', 'SELECT count(*) FROM cpbot.publications WHERE cluster_id=1 AND photo') == '2'
            assert sql('runtime', 'SELECT review FROM cpbot.publications WHERE cluster_id=1 AND missing') == '2'
            assert sql('runtime', f'SELECT history_from FROM cpbot.posts WHERE cluster_id=1 AND teacher={tid_b}') == '1'
            assert sql('runtime', "SELECT count(*) FROM cpbot.jobs WHERE cluster_id=1 AND kind='withdraw' AND state='pending'") == '2'
            assert sql('runtime', "SELECT count(*) FROM cpbot.jobs j JOIN cpbot.reviews r ON (j.cluster_id,j.review)=(r.cluster_id,r.id) "
                       "WHERE j.state='pending' AND j.review_date IS DISTINCT FROM (r.data->>'时间')") == '0'
            recovery_files = list((Path(source).parent/'recovery').glob('before-import-*.json'))
            assert len(recovery_files) == 1 and recovery_files[0].stat().st_size > 15 << 20
            with zipfile.ZipFile(recovery_files[0].with_suffix('.zip')) as local_images:
                assert local_images.fp.seek(0, 2) > 19 << 20
                assert all(local_images.getinfo(name).file_size == 10 << 20 for name in heavy_names)
            previous = json.loads(recovery_files[0].read_text())
            assert sum(row['action'] == 'large-recovery' for row in previous['tables']['audit']) == 16
            assert json.loads(sql('runtime', "SELECT value FROM cpbot.settings WHERE (cluster_id,key)=(1,'admin_policy')")) == expected_policy
            assert sql('runtime', "SELECT cluster_id,value FROM cpbot.settings WHERE key='teacher_trash_days' ORDER BY cluster_id") == '1|73\n2|111'
            assert sql('runtime', "SELECT attempt_generation,attempt_photo FROM cpbot.jobs WHERE (cluster_id,kind,generation)=(1,'check',20261129)") == '7|f'
            panel_for(private('/admin', user=555), '当前没有可管理的集群', user=555)

            # Old JSON has no new settings or cleanup target column. Preserve current values.
            assert sql('runtime', "SELECT price,profile_photos FROM cpbot.teachers WHERE name='新增乙'") == '2500|{large,second,third,fourth,fifth}'
            legacy = {k: v for k, v in exported.items() if k not in ('admin_policy', 'teacher_trash_days')}
            for row in legacy['tables']['teachers']:
                for field in ('region', 'contact', 'bidirectional', 'price', 'profile_photos', 'publish_profile_photos'):
                    row.pop(field, None)
            for row in legacy['tables']['posts']:
                row.pop('profile_album', None)
                row.pop('history_from', None)
            for row in legacy['tables']['publications']:
                row.pop('missing', None)
            for row in legacy['tables']['jobs']:
                row.pop('target_message', None)
            files['legacy.json'] = json.dumps(legacy).encode()
            (base/'legacy.json').write_bytes(files['legacy.json'])
            sql('runtime', "UPDATE cpbot.settings SET value='19' WHERE (cluster_id,key)=(1,'teacher_trash_days')")
            start, _ = click(admin, '📥 导入数据备份')
            panel_for(start, '发送同一批')
            panel_for(private(document={'file_id':'roundtrip.zip','file_name':'roundtrip.zip','file_size':len(docs[1])}), '已收到图片 ZIP')
            restored = panel_for(private(document={'file_id':'legacy.json','file_name':'legacy.json','file_size':len(files['legacy.json'])}), '备份校验通过')
            start, _ = click(restored, '确认覆盖并恢复')
            admin = panel_for(start, '备份已恢复')
            assert sql('runtime', "SELECT value FROM cpbot.settings WHERE (cluster_id,key)=(1,'teacher_trash_days')") == '19'
            assert json.loads(sql('runtime', "SELECT value FROM cpbot.settings WHERE (cluster_id,key)=(1,'admin_policy')")) == expected_policy
            assert len(list((Path(source).parent/'recovery').glob('before-import-*.json'))) == 2

            assert sql('runtime', "SELECT region IS NULL AND contact IS NULL AND bidirectional IS NULL AND price IS NULL AND profile_photos IS NULL AND NOT publish_profile_photos FROM cpbot.teachers WHERE name='新增乙'") == 't'

            # Delete a teacher while a feed photo result is unknown. Purge is
            # denied both before confirmation and before the new cleanup runs.
            teacher_id = int(sql('runtime', "SELECT id FROM cpbot.teachers WHERE cluster_id=1 AND name='新增乙'"))
            feed_id = int(sql('runtime', "SELECT id FROM cpbot.bindings WHERE cluster_id=1 AND mode='feed'"))
            sql('runtime', "INSERT INTO cpbot.reviews(cluster_id,author,identity,teacher,data,anonymous,status,created,submission) "
                f"SELECT 1,author,identity,{teacher_id},data || jsonb_build_object('老师',{teacher_id}),anonymous,'accepted',created,'late-trash' "
                "FROM cpbot.reviews WHERE (cluster_id,id)=(1,1)")
            late_review = int(sql('runtime', "SELECT id FROM cpbot.reviews WHERE cluster_id=1 AND submission='late-trash'"))
            sql('runtime', "INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,review,generation,state,attempt_generation,attempt_photo) "
                f"VALUES(1,'feed',{feed_id},{teacher_id},{late_review},1,'uncertain',1,true)")
            late_job = int(sql('runtime', f"SELECT id FROM cpbot.jobs WHERE (cluster_id,teacher,kind)=(1,{teacher_id},'feed')"))
            # This retired text post had already been marked obsolete on rebuild.
            sql('runtime', "INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,generation,target_message,state) "
                f"VALUES(1,'redactpost',1,{teacher_id},1,7988,'done')")
            proof_dir = Path(source).parent / 'proofs'
            purge_dir = proof_dir / '.purge'
            purge_dir.mkdir(exist_ok=True)
            purge_files = [letter * 32 + '.jpg' for letter in ('b', 'c')]
            for name in purge_files:
                (proof_dir / name).write_bytes(image)
                sql('runtime', "INSERT INTO cpbot.reviews(cluster_id,author,identity,teacher,data,anonymous,status,created,submission) "
                    f"SELECT 1,author,identity,teacher,data || jsonb_build_object('出击证明','{name}'),anonymous,'accepted',created,'purge-{name}' "
                    f"FROM cpbot.reviews WHERE (cluster_id,id)=(1,{late_review})")
            start, _ = click(admin, '👩‍🏫 老师列表')
            roster = panel_for(start, '老师列表')
            start, _ = click(roster, new_teacher)
            detail = panel_for(start, f'#{teacher_id}')
            start, _ = click(detail, '删除老师')
            confirm = panel_for(start, '确定删除老师')
            start, _ = click(confirm, '确认')
            trash = panel_for(start, '老师回收站')
            start, _ = click(trash, new_teacher)
            detail = panel_for(start, f'#{teacher_id}')
            start, _ = click(detail, '彻底删除')
            purge = panel_for(start, '确定彻底删除')
            start, _ = click(purge, '确认')
            panel_for(start, '公开内容仍在清除或待核对')
            # Open the real task detail using a current panel's callback token.
            start, _ = click(purge, '取消')
            detail = panel_for(start, f'#{teacher_id}')
            start, _ = click(detail, '返回回收站')
            trash = panel_for(start, '老师回收站')
            start, _ = click(trash, '返回管理后台')
            admin = panel_for(start, '管理后台')
            start, _ = click(admin, '📤 发布任务')
            jobs = panel_for(start, '发布任务')
            label = next(button['text'] for row in jobs['params']['reply_markup']['inline_keyboard']
                         for button in row if button['text'].startswith(f'#{late_job} '))
            start, _ = click(jobs, label)
            job = panel_for(start, f'任务 #{late_job}')
            job_text = job['params']['text']
            assert f'绑定 #{feed_id} · 车评直发' in job_text and '本次请求目标：-1004001' in job_text
            assert f'老师：新增乙 · #{teacher_id}' in job_text and f'车评：#{late_review} · trashed' in job_text
            assert '发送代：1' in job_text and '发送格式：图片和说明' in job_text and '第 1 代正文：未登记' in job_text
            assert any(btn['text'] == '确认未发送，结束任务' for row in job['params']['reply_markup']['inline_keyboard'] for btn in row)
            start, _ = click(job, '已发送，登记消息 ID')
            panel_for(start, '数字 message_id')
            jobs = panel_for(private('7999'), '发布任务')
            assert sql('runtime', f"SELECT state FROM cpbot.jobs WHERE (cluster_id,teacher,kind)=(1,{teacher_id},'redact')") == 'pending'
            start, _ = click(jobs, '返回')
            admin = panel_for(start, '管理后台')
            start, _ = click(admin, '🗑 老师回收站')
            trash = panel_for(start, '老师回收站')
            start, _ = click(trash, new_teacher)
            detail = panel_for(start, f'#{teacher_id}')
            start, _ = click(detail, '彻底删除')
            purge = panel_for(start, '确定彻底删除')
            start, _ = click(purge, '确认')
            panel_for(start, '公开内容仍在清除或待核对')
            sql('runtime', "UPDATE cpbot.bindings SET active=1 WHERE cluster_id=1; "
                "UPDATE cpbot.settings SET value='0' WHERE (cluster_id,key)=(1,'publishing_paused')")
            wait_for(lambda e: e['method'] == 'deleteMessage' and e['params']['message_id'] == 7999, start)
            wait_for(lambda e: e['method'] == 'editMessageText' and e['params']['message_id'] == 7988 and
                     '此老师已删除' in e['params']['text'], start)
            # Wait for the loop to commit delivery before confirming purge.
            wait_for(lambda e: e['method'] == 'getUpdates' and e['params']['offset'] == update_id, len(events)-1)
            # A collision on the second move must restore the first image as
            # well as the SQL records. Verify the ZIP, not just the filenames.
            blocked_move = purge_dir / purge_files[1]
            blocked_move.mkdir()
            panel_for(click(purge, '确认')[0], '证明图删除失败')
            assert all((proof_dir / name).read_bytes() == image for name in purge_files)
            assert not (purge_dir / purge_files[0]).exists()
            assert sql('runtime', f"SELECT count(*) FROM cpbot.reviews WHERE teacher={teacher_id} AND status='trashed'") == '3'
            admin711 = panel_for(private('/admin', user=711), '管理后台', 711)
            export_start = click(admin711, '💾 导出数据备份', 711)[0]
            panel_for(export_start, '备份文件已发送', 711)
            documents = [bytes.fromhex(e['params']['document']) for e in events[export_start:] if e['method'] == 'sendDocument']
            (base / 'purge-rollback.zip').write_bytes(documents[1])
            with zipfile.ZipFile(base / 'purge-rollback.zip') as backup:
                assert all(backup.read(name) == image for name in purge_files)
            blocked_move.rename(base / 'purge-conflict')
            start, _ = click(purge, '确认')
            panel_for(start, '老师回收站')
            assert sql('runtime', f'SELECT count(*) FROM cpbot.teachers WHERE (cluster_id,id)=(1,{teacher_id})') == '0'
            assert all(not (root / name).exists() for root in (proof_dir, purge_dir) for name in purge_files)

            landing = panel_for(private('/start'), '车评主菜单')
            start, _ = click(landing, '👑 Superadmin 后台')
            super_pick = panel_for(start, '👑 选择集群')
            start, _ = click(super_pick, '＋ 新建集群')
            super_panel = panel_for(start, '集群已创建')
            start, _ = click(super_panel, '生成授权码')
            issue = panel_for(start, '授权码只显示一次')
            code = re.search(r'(?m)^[A-Za-z0-9_-]{32}$', issue['params']['text']).group()
            panel_for(private('/register', user=777), '请输入 Superadmin',user=777)
            panel_for(private(code, user=777), '管理群管理员',user=777)
            panel_for(private('-1005001',user=777), '管理群已绑定',user=777)
            assert sql('runtime', 'SELECT cluster_id FROM cpbot.cluster_management_groups WHERE chat_id=-1005001') == '9'
            # Leave an early update waiting, complete a later group response,
            # then restart against the unacknowledged batch retained by Bot API.
            with condition:
                rate_limits.append((lambda method, p: method == 'sendMessage' and p.get('chat_id') == 730, 60))
            slow = private('/start', user=730)
            wait_for(lambda e: e.get('error') == 429 and e['params'].get('chat_id') == 730, slow)
            early_id = update_id - 1
            start = submit_update({'message': {'chat': {'type': 'supergroup', 'id': -1003001},
                'message_id': 909, 'from': {'id': 1}, 'date': 1760000200, 'text': '@customer'}})
            completed_id = update_id - 1
            wait_for(lambda e: e['method'] == 'sendMessage' and e['params'].get('chat_id') == -1003001, start)
            deadline = time.monotonic() + 5
            while completed_id not in json.loads(sql('runtime', "SELECT value FROM cpbot.settings WHERE (cluster_id,key)=(1,'poll_completed')")):
                assert time.monotonic() < deadline
                time.sleep(.05)
            assert int(sql('runtime', "SELECT value FROM cpbot.settings WHERE (cluster_id,key)=(1,'offset')")) == early_id
            process.send_signal(signal.SIGTERM)
            assert process.wait(timeout=8) == 0
            # Restart with interrupted moves on both sides of the commit.
            referenced = sql('runtime', "SELECT data->>'出击证明' FROM cpbot.reviews WHERE (cluster_id,id)=(1,1)")
            (proof_dir / referenced).rename(purge_dir / referenced)
            (purge_dir / purge_files[0]).write_bytes(image)
            restarted = len(events)
            process = subprocess.Popen(cmd, env=env, stdout=log, stderr=subprocess.STDOUT)
            panel_for(restarted, '车评主菜单', user=730)
            wait_for(lambda e: e['method'] == 'getUpdates' and e['params']['offset'] == update_id, restarted)
            assert not any(e['method'] == 'sendMessage' and e['params'].get('chat_id') == -1003001 for e in events[restarted:])
            assert sql('runtime', "SELECT value FROM cpbot.settings WHERE (cluster_id,key)=(1,'poll_completed')") == '[]'
            assert (proof_dir / referenced).read_bytes() == image
            assert not (purge_dir / purge_files[0]).exists()

            # A separate one-cluster installation distinguishes an absent
            # setting from [] without changing the multi-cluster fixture.
            process.send_signal(signal.SIGTERM)
            assert process.wait(timeout=8) == 0
            sql('membership', "INSERT INTO cpbot.clusters(name) VALUES('公开集群'); INSERT INTO cpbot.cluster_authorizations VALUES(1); "
                "INSERT INTO cpbot.chat_ownership VALUES(-1004001,1),(-1000101,1); "
                "INSERT INTO cpbot.bindings(cluster_id,mode,chat_id,title) VALUES(1,'feed',-1004001,'直发'); "
                "INSERT INTO cpbot.membership_targets VALUES(1,-1000101,'判定群'); "
                "INSERT INTO cpbot.teachers(cluster_id,name) VALUES(1,'单集群老师'); "
                f"INSERT INTO cpbot.settings VALUES(1,'offset','{update_id}')")
            single_cmd = [str(base / 'cpbot'), 'run-lab', '--source', str(base / 'single.sqlite3'), '--api', cmd[-1]]
            process = subprocess.Popen(single_cmd, env={**env, 'DATABASE_URL': membership_dsn}, stdout=log, stderr=subprocess.STDOUT)
            panel_for(private('/start c1_review_1', 555), '单集群老师', 555)
            # Hold one real UPSERT open. A different draft must be committed and
            # checkpointed while the first user's next command is still queued.
            psql = Path(os.environ.get('CPBOT_PG_BIN', '')) / 'psql'
            with subprocess.Popen([psql, '-XqAt', '-v', 'ON_ERROR_STOP=1', '-d', membership_dsn],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as locker:
                print("BEGIN; SELECT 'locked' FROM cpbot.drafts WHERE user_id=555 FOR UPDATE;", file=locker.stdin, flush=True)
                assert select.select([locker.stdout], [], [], 5)[0], 'draft row lock timed out'
                assert locker.stdout.readline().strip() == 'locked'
                blocked_id = update_id
                slow = private('/start c1_review_1', 555)
                deadline = time.monotonic() + 6
                while sql('membership', "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                          "AND wait_event_type='Lock' AND query LIKE 'INSERT INTO cpbot.drafts%'") != '1':
                    assert time.monotonic() < deadline, 'draft did not reach row lock'
                    time.sleep(.05)
                private('/cancel', 555)
                fast_id = update_id
                began = time.monotonic()
                fast = private('/start c1_review_1', 2)
                panel_for(fast, '单集群老师', 2)
                elapsed = time.monotonic() - began
                deadline = time.monotonic() + 5
                while fast_id not in json.loads(sql('membership', "SELECT value FROM cpbot.settings WHERE key='poll_completed'")):
                    assert time.monotonic() < deadline
                    time.sleep(.05)
                assert int(sql('membership', "SELECT value FROM cpbot.settings WHERE key='offset'")) == blocked_id
                assert sql('membership', 'SELECT count(*) FROM cpbot.drafts WHERE user_id=2') == '1'
                assert not any(e['method'] == 'sendMessage' and e['params'].get('chat_id') == 555 for e in events[slow:])
                locker.communicate('ROLLBACK;\n', timeout=5)
                assert locker.returncode == 0
            panel_for(slow, '车评主菜单', 555)
            responses = [e['params']['text'] for e in events[slow:] if e['method'] == 'sendMessage' and e['params'].get('chat_id') == 555]
            assert len(responses) == 2 and '单集群老师' in responses[0] and '车评主菜单' in responses[1]
            wait_for(lambda e: e['method'] == 'getUpdates' and e['params']['offset'] == update_id, slow)
            (base/'concurrency.json').write_text(json.dumps({'blocked_id': blocked_id, 'other_completed_id': fast_id,
                'other_response_seconds': elapsed, 'resumed_offset': update_id}, indent=2))
            home = panel_for(private('/start'), '车评主菜单')
            super_panel = panel_for(click(home, '👑 Superadmin 后台')[0], 'Superadmin 后台')
            warning = panel_for(click(super_panel, '＋ 新建集群')[0], '立即结束原集群的公开访问')
            panel_for(click(warning, '返回')[0], 'Superadmin 后台')
            assert sql('membership', 'SELECT count(*) FROM cpbot.clusters') == '1'
            admin = panel_for(private('/admin'), '管理后台')
            sources = panel_for(click(admin, '成员资格来源')[0], '当前模式：公开访问')
            sources = panel_for(click(sources, '按判定目标核验成员')[0], '已启用成员核验')
            assert '🔒 判定群（自动计入） · 判定群' in labels(sources)
            assert sql('membership', "SELECT value FROM cpbot.settings WHERE key='cluster_member_sources'") == '[]'
            panel_for(private('/start c1_review_1', 555), '请先加入', 555)
            panel_for(private('/start c1_review_1', 2), '单集群老师', 2)
            target = panel_for(click(sources, '🔒 判定群（自动计入） · 判定群')[0], '在群判定目标')
            admin = panel_for(click(target, '取消判定目标')[0], '已取消在群判定目标')
            sources = panel_for(click(admin, '成员资格来源')[0], '当前没有有效来源')
            sources = panel_for(click(sources, '◻️ 直发')[0], '已启用成员核验')
            assert '当前没有有效来源' not in sources['params']['text']
            panel_for(click(sources, '✅ 直发')[0], '当前没有有效来源')
            panel_for(private('/start c1_review_1', 2), '请先加入', 2)

            # Bind an additional thread while sends are paused. Only that
            # binding should receive the live teachers and their accepted reviews.
            sql('membership', """INSERT INTO cpbot.settings VALUES(1,'publishing_paused','1');
                INSERT INTO cpbot.teachers(cluster_id,name,deleted_at) VALUES (1,'乙',NULL),(1,'已删除',extract(epoch FROM now()));
                INSERT INTO cpbot.reviews(cluster_id,author,identity,teacher,data,anonymous,status,created,submission)
                    SELECT 1,2,'{}',i,'{"时间":"2026-11-25"}',1,CASE WHEN i=1 THEN 'withdrawn' ELSE 'accepted' END,1,'bind-'||i
                    FROM generate_series(1,3) i;""")
            admin = panel_for(private('/admin'), '管理后台')
            bindings = panel_for(click(admin, '📣 频道 / 群绑定')[0], '频道 / 群绑定')
            panel_for(click(bindings, '添加老师专帖')[0], '发送目标群或频道')
            panel_for(private('-1000002'), '绑定已保存')
            assert sql('membership', 'SELECT binding,teacher FROM cpbot.posts ORDER BY teacher') == '2|1\n2|2'
            assert sql('membership', 'SELECT binding,kind,teacher,review_date FROM cpbot.jobs ORDER BY kind,teacher') == (
                '2|comment|2|2026-11-25\n2|post|1|\n2|post|2|')
            return ['running_go_bot_with_persisted_offset', 'member_denied_for_deep_link', 'legacy_review_link',
                    'draft_row_lock_parallel_save_and_ordered_checkpoint', 'literal_teacher_search_and_exact_username',
                    'new_thread_seeds_only_active_teachers_and_accepted_reviews',
                    'published_review_button_accepts_enabled_channel_members_and_superadmin',
                    'teacher_rename_duplicate_and_caption_rejected', 'stale_admin_cannot_restore_removed_photos',
                    'withdrawal_supersedes_blocked_send', 'teacher_deletion_includes_retired_text_post',
                    'second_proof_move_failure_restores_files_and_export', 'restart_reconciles_interrupted_proof_purges',
                    'single_cluster_public_activation_fixed_target_and_empty_selection', 'second_cluster_access_warning',
                    'form_photo_and_score_validation', 'stale_submit_button', 'single_photo_caption_in_thread_and_feed',
                    'saved_username_with_empty_identity', 'observed_username_takes_precedence',
                    'overlong_caption_preserves_draft', 'optional_proof_removal_and_plain_publication',
                    'mini_app_entry_and_existing_directory', 'my_reviews_and_teacher_directory',
                    'group_lookup_six_line_card_with_current_or_configured_group',
                    'group_lookup_tag_deep_link_and_cluster_isolation',
                    'single_teacher_name_then_profile_with_validation_and_cancellation',
                    'teacher_profile_edit_and_optional_identity_binding', 'teacher_profile_backup_roundtrip_and_legacy_defaults', 'admin_registers_username_without_rebinding',
                    'default_buttons_on_thread_and_feed_photo_and_text', 'button_config_edits_existing_thread_and_feed_posts',
                    'review_correction_via_admin_menu', 'withdrawal_via_admin_menu_clears_thread_and_feed',
                    'backup_and_restore_preserve_photo_format', 'backup_preserves_admin_policy_and_trash_days',
                    'backup_preserves_text_attempt_generation', 'invalid_backup_settings_do_not_mutate_data',
                    'legacy_backup_preserves_current_settings', 'restore_rechecks_completed_cleanup', 'backup_lists_do_not_grant_telegram_admin',
                    'late_send_confirmation_after_teacher_deletion_via_admin', 'purge_waits_for_uncertain_and_cleanup',
                    'register_new_cluster', 'button_review_correction_and_validation',
                    'long_429_does_not_block_other_users_or_publisher', 'same_user_updates_remain_ordered',
                    'single_api_request_retry_preserves_payload', 'slow_download_does_not_block_other_users',
                    'oversize_local_recovery_backup_and_write_failure', 'task_details_identify_history_and_photo_target',
                    'restart_skips_later_completed_updates']
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            local.shutdown()
            local.server_close()
            thread.join(5)
