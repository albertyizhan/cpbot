"""Loopback Bot API scenarios driven by the actual Go publisher and PostgreSQL."""

from collections import deque
from datetime import datetime, timedelta
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread


def exercise(base, source, command, sql, dsn):
    requests = []
    planned = deque()
    log = base / 'bot-api.jsonl'

    class BotAPI(BaseHTTPRequestHandler):
        def do_POST(self):
            method = self.path.rsplit('/', 1)[-1]
            data = self.rfile.read(int(self.headers['Content-Length']))
            content_type = self.headers['Content-Type']
            if content_type.startswith('multipart/'):
                message = BytesParser(policy=policy.default).parsebytes(
                    f'Content-Type: {content_type}\r\n\r\n'.encode() + data)
                params = {}
                for part in message.iter_parts():
                    name = part.get_param('name', header='Content-Disposition')
                    value = part.get_payload(decode=True)
                    if name == 'photo':
                        params[name] = {'bytes': len(value), 'head': value[:8].hex()}
                    else:
                        try:
                            params[name] = json.loads(value)
                        except ValueError:
                            params[name] = value.decode()
            else:
                params = json.loads(data)
            expected, status, reply = planned.popleft() if planned else ('no request expected', 500, {'ok': False})
            value = {'method': method, 'params': params, 'expected': expected}
            requests.append(value)
            with log.open('a', encoding='utf-8') as output:
                output.write(json.dumps(value, ensure_ascii=False) + '\n')
            self.send_response(status if expected == method else 500)
            self.send_header('Content-Type', 'application/json')
            if isinstance(reply, str) and status == 429:
                self.send_header('Retry-After', '11')
            self.end_headers()
            self.wfile.write(reply.encode() if isinstance(reply, str) else json.dumps(reply).encode())

        def log_message(self, *_):
            pass

    def success(method, result):
        return method, 200, {'ok': True, 'result': result}

    def failure(method, code, description, **params):
        return method, code, {'ok': False, 'error_code': code, 'description': description, 'parameters': params}

    server = ThreadingHTTPServer(('127.0.0.1', 0), BotAPI)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def drive(*steps, expected=()):
        assert not planned
        start = len(requests)
        planned.extend(expected)
        response = command([base / 'publish-driver'], env_overrides={
            'DATABASE_URL': dsn, 'CPBOT_TEST_SOURCE': str(source),
            'CPBOT_TEST_API': f'http://127.0.0.1:{server.server_port}/bot-test',
        }, input=json.dumps(steps))
        actual = requests[start:]
        assert not planned and [r['method'] for r in actual] == [e[0] for e in expected], actual
        return json.loads(response.stdout), actual

    def timed(op, offset=0):
        stamp = datetime.fromisoformat('2026-11-25T02:30:00+08:00') + timedelta(seconds=offset)
        return {'operation': op, 'now': stamp.isoformat()}

    def q(query):
        return sql('publish', query)

    try:
        # Upgrade the common installed schema: photos already exist, cleanup
        # target metadata does not. Re-running startup remains safe.
        q('DROP INDEX cpbot.teachers_name_chars, cpbot.teachers_lower_name, cpbot.teachers_name_order, '
          'cpbot.reviews_accepted_feed, cpbot.reviews_accepted_teacher_time, cpbot.jobs_pending_review; '
          'DROP TRIGGER set_job_date ON cpbot.jobs; DROP TRIGGER refresh_job_dates ON cpbot.reviews; '
          'ALTER TABLE cpbot.jobs DROP COLUMN review_date; '
          "UPDATE cpbot.jobs SET state='pending' WHERE (cluster_id,kind)=(1,'proof'); "
          'ALTER TABLE cpbot.jobs DROP COLUMN target_message; ALTER TABLE cpbot.posts DROP COLUMN history_from; '
          'ALTER TABLE cpbot.publications DROP COLUMN missing')
        drive({'operation': 'upgrade'}, {'operation': 'upgrade'})
        assert q("SELECT count(*) FROM information_schema.columns WHERE table_schema='cpbot' AND table_name='jobs' AND column_name='target_message'") == '1'
        assert q("SELECT count(*) FROM pg_indexes WHERE schemaname='cpbot' AND indexname IN "
                 "('teachers_name_chars','teachers_lower_name','teachers_name_order','reviews_accepted_feed',"
                 "'reviews_accepted_teacher_time','jobs_pending_pick','jobs_pending_review')") == '7'
        assert q("SELECT review_date FROM cpbot.jobs WHERE (cluster_id,kind)=(1,'proof')") == '2026-11-22'
        proof_id = int(q("SELECT id FROM cpbot.jobs WHERE cluster_id=1 AND kind='proof'"))
        q("UPDATE cpbot.jobs SET state='done' WHERE kind='summary'")
        q("UPDATE cpbot.jobs SET state='sending' WHERE cluster_id=1 AND kind='proof'")
        q("INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,review,generation) VALUES(1,'proof',1,1,1,20261125)")
        result, _ = drive({'operation': 'recover'}, timed('tick'), {'operation': 'poll-timeout'})
        assert result[-1] == 1
        assert q(f'SELECT state FROM cpbot.jobs WHERE cluster_id=1 AND id={proof_id}') == 'uncertain'
        assert q("SELECT error FROM cpbot.jobs WHERE cluster_id=1 AND kind='proof' AND generation=20261125") == '等待管理员核对上一次发送结果'
        assert q('SELECT count(*) FROM cpbot.proof_publications WHERE cluster_id=1') == '0'
        _, calls = drive({'operation': 'confirm', 'cluster': 1, 'job': proof_id, 'remote_id': 77}, timed('tick', 12),
                         expected=[success('editMessageCaption', {'message_id': 77})])
        assert calls[0]['params']['message_id'] == 77
        assert q('SELECT message FROM cpbot.proof_publications WHERE cluster_id=1') == '77'

        q("INSERT INTO cpbot.chat_ownership VALUES (-1004001,1); "
          "INSERT INTO cpbot.bindings(cluster_id,id,mode,chat_id,title) VALUES (1,100,'feed',-1004001,'旧版直发'); "
          "INSERT INTO cpbot.publications(cluster_id,binding,review,generation,message,chat_id) VALUES (1,100,1,1,78,-1004001); "
          "INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,review) VALUES (1,'proof',100,1,1)")
        drive(timed('tick', 13))
        assert q("SELECT state,error FROM cpbot.jobs WHERE (cluster_id,binding,kind)=(1,100,'proof')") == (
            'done|独立证明补发已取消')

        q("UPDATE cpbot.teachers SET region='香港 <九龙>',contact='https://example.invalid/a;b?x=1&y=2',"
          "bidirectional='是',price='1000' WHERE (cluster_id,id)=(1,1)")
        q("UPDATE cpbot.teachers SET profile_photos='{private}' WHERE (cluster_id,id)=(1,1)")
        drive({'operation': 'recover'})
        assert q("SELECT count(*) FROM cpbot.jobs WHERE kind='gallery'") == '0'
        q("UPDATE cpbot.teachers SET profile_photos='{one,two,three,four,five}',publish_profile_photos=true WHERE (cluster_id,id)=(1,1)")
        q("""UPDATE cpbot.posts SET profile_album='{"photos":["one","two"],"messages":[401,402]}'
            WHERE (cluster_id,binding,teacher)=(1,1,1)""")
        drive({'operation': 'recover'})
        for message in (402, 401):
            _, calls = drive(timed('tick', 14), expected=[success('deleteMessage', True)])
            assert calls[0]['params']['message_id'] == message
        _, calls = drive(timed('tick', 14), expected=[failure('deleteMessage', 400, "Bad Request: message can't be deleted")])
        assert calls[0]['params']['message_id'] == 20
        assert q("SELECT state FROM cpbot.jobs WHERE kind='gallery'") == 'blocked'
        assert 'https://t.me/c/1/20' in q("SELECT error FROM cpbot.jobs WHERE kind='gallery'")
        drive({'operation': 'recover'}, timed('tick', 14))
        assert q('SELECT message,root FROM cpbot.posts WHERE cluster_id=1') == '20|30'
        # The administrator removed the old post in Telegram, then retried the job.
        q("UPDATE cpbot.jobs SET state='pending',due=0 WHERE kind='gallery'")
        _, calls = drive(timed('tick', 14), expected=[failure('deleteMessage', 400, 'Bad Request: message to delete not found')])
        assert calls[0]['params']['message_id'] == 20
        assert q('SELECT message,root FROM cpbot.posts WHERE cluster_id=1') == '|'
        _, calls = drive(timed('tick', 14), expected=[success('sendMediaGroup', [{'message_id': i, 'media_group_id': 'album-501'} for i in range(501, 506)])])
        assert calls[0]['params']['chat_id'] == -1000001
        assert [p['media'] for p in calls[0]['params']['media']] == ['one', 'two', 'three', 'four', 'five']
        caption = calls[0]['params']['media'][0]['caption']
        assert '👱‍♀️艺名：老师1' in caption and '香港 &lt;九龙&gt;' in caption
        assert '【综合评分】8.0 / 10' in caption and 'start=c1_review_1' in caption
        assert all('caption' not in item for item in calls[0]['params']['media'][1:])
        assert q('SELECT message,root,generation FROM cpbot.posts WHERE cluster_id=1') == '501||3'
        drive({'operation': 'recover'})
        assert q("SELECT state FROM cpbot.jobs WHERE kind='gallery'") == 'done'

        drive({'operation': 'forward', 'message': {'is_automatic_forward': True, 'chat': {'id': -1000101},
               'message_id': 530, 'forward_origin': {'chat': {'id': -1000001}, 'message_id': 501}}})
        assert q('SELECT message,root FROM cpbot.posts WHERE cluster_id=1') == '501|530'
        q("UPDATE cpbot.teachers SET price='1200' WHERE (cluster_id,id)=(1,1); "
          "INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,generation) VALUES(1,'summary',1,1,9010)")
        _, calls = drive(timed('tick', 14), expected=[success('editMessageCaption', {'message_id': 501})])
        assert '💲价格：1200' in calls[0]['params']['caption'] and calls[0]['params']['message_id'] == 501
        q("UPDATE cpbot.teachers SET profile_photos=ARRAY(SELECT 'new-'||i FROM generate_series(1,11) i) WHERE (cluster_id,id)=(1,1)")
        drive({'operation': 'recover'})
        for message in range(505, 500, -1):
            _, calls = drive(timed('tick', 14), expected=[success('deleteMessage', True)])
            assert calls[0]['params']['message_id'] == message
        for first, last in ((1, 9), (10, 11)):
            _, calls = drive(timed('tick', 14), expected=[success('sendMediaGroup', [{'message_id': 600+i, 'media_group_id': f'album-{first}'} for i in range(first,last+1)])])
            assert [m['media'] for m in calls[0]['params']['media']] == [f'new-{i}' for i in range(first,last+1)]
            assert '💲价格：1200' in calls[0]['params']['media'][0]['caption']
        assert q('SELECT message,root FROM cpbot.posts WHERE cluster_id=1') == '601|'

        # The 9+2 covers are separate paced requests, including after a no-op.
        q("INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,generation) VALUES(1,'summary',1,1,9011)")
        _, calls = drive(timed('tick', 14), timed('tick', 15), expected=[
            failure('editMessageCaption', 400, 'Bad Request: message is not modified')])
        assert calls[0]['params']['message_id'] == 601
        assert q("SELECT state,target_message FROM cpbot.jobs WHERE kind='caption'") == 'pending|610'
        _, calls = drive(timed('tick', 16), expected=[success('editMessageCaption', True)])
        assert calls[0]['params']['message_id'] == 610
        q("INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,generation) VALUES(1,'summary',1,1,9012)")
        _, calls = drive(timed('tick', 18), timed('tick', 20), expected=[
            failure('editMessageCaption', 502, 'Bad Gateway'), success('editMessageCaption', True)])
        assert [c['params']['message_id'] for c in calls] == [601, 610]
        first_cover = int(q("SELECT id FROM cpbot.jobs WHERE kind='summary' AND generation=9012 AND state='uncertain'"))
        drive({'operation': 'confirm', 'cluster': 1, 'job': first_cover, 'remote_id': 601})

        q("UPDATE cpbot.teachers SET profile_photos=NULL WHERE (cluster_id,id)=(1,1)")
        drive({'operation': 'recover'})
        _, calls = drive(timed('tick', 14), expected=[
            failure('deleteMessage', 400, "Bad Request: message can't be deleted"),
            success('editMessageMedia', {'message_id': 611})])
        assert calls[-1]['params']['message_id'] == 611
        # Interleave a higher-priority inspection with the partially deleted album.
        q("INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,generation) VALUES(1,'checkpost',1,1,20261124)")
        drive(timed('tick', 14))
        assert q("SELECT state FROM cpbot.jobs WHERE cluster_id=1 AND kind='checkpost'") == 'done'
        assert q("SELECT jsonb_array_length(profile_album->'messages') FROM cpbot.posts WHERE cluster_id=1") == '10'
        for _ in range(10):
            drive(timed('tick', 14), expected=[success('deleteMessage', True)])
        _, calls = drive(timed('tick', 14), expected=[success('sendMessage', {'message_id': 700})])
        assert '💲价格：1200' in calls[0]['params']['text']
        assert q('SELECT message,root FROM cpbot.posts WHERE cluster_id=1') == '700|'

        # The independent missing-post/rebuild scenario starts from its original fixture.
        q("UPDATE cpbot.posts SET message=20,root=30,generation=1,history_from=NULL WHERE cluster_id=1; "
          "UPDATE cpbot.teachers SET price='1000' WHERE (cluster_id,id)=(1,1)")
        q("INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,generation) VALUES(1,'checkpost',1,1,20261125)")
        drive(timed('tick', 16), expected=[failure('editMessageText', 400, 'Bad Request: message to edit not found')])
        assert q('SELECT message,root,generation FROM cpbot.posts ORDER BY cluster_id') == '||2\n20|30|1'
        assert q("SELECT state FROM cpbot.jobs WHERE cluster_id=1 AND kind='checkpost' AND generation=20261125") == 'superseded'
        _, calls = drive(timed('tick', 18), timed('tick', 20), expected=[success('sendMessage', {'message_id': 101})])
        assert calls[0]['params']['chat_id'] == -1000001 and 'start=c1_review_1' in calls[0]['params']['text']
        summary = calls[0]['params']
        assert summary['parse_mode'] == 'HTML'
        assert summary['text'] == ('👱‍♀️艺名：老师1\n\n📫地区：香港 &lt;九龙&gt;\n\n'
            '💌联系：https://example.invalid/a;b?x=1&amp;y=2\n\n🪅双向；是\n\n💲价格：1000\n\n'
            '【综合评分】8.0 / 10\n✍️ <a href="https://t.me/review_bot?start=c1_review_1">给这位老师写评价</a>')
        assert summary['reply_markup'] == {'inline_keyboard': []}

        assert q('SELECT count(*) FROM cpbot.publications WHERE cluster_id=1 AND generation=2') == '0'
        assert q("SELECT error FROM cpbot.jobs WHERE cluster_id=1 AND kind='comment' AND generation=2") == '等待频道自动转发到讨论组'

        fwd = {'operation': 'forward', 'message': {'is_automatic_forward': True, 'chat': {'id': -1000101}, 'message_id': 102,
                'forward_origin': {'chat': {'id': -1000001}, 'message_id': 101}}}
        q("INSERT INTO cpbot.settings VALUES (1,'comment_buttons','{" +
          '"rows":2,"columns":2,"buttons":{"1:1":{"text":"评价当前老师","content":"review_current_teacher","style":null},' +
          '"2:1":{"text":"链接","content":"https://example.invalid/{cluster_id}/{teacher_id}/{review_id}","style":"success"}}}' + "')")
        _, calls = drive(fwd, timed('tick', 32), timed('tick', 33), timed('tick', 38),
                         expected=[failure('sendPhoto', 429, 'Too Many Requests', retry_after=7)])
        photo = calls[0]['params']
        assert photo['reply_parameters'] == {'message_id': 102, 'allow_sending_without_reply': False}
        assert '【作者】' not in photo['caption'] and '【综合】：8.0' in photo['caption']
        assert photo['reply_markup']['inline_keyboard'][1][0] == {'text': '链接', 'url': 'https://example.invalid/1/1/1', 'style': 'success'}
        assert photo['photo']['head'].startswith('ffd8')
        assert q("SELECT state,error FROM cpbot.jobs WHERE cluster_id=1 AND kind='comment' AND generation=2") == 'pending|Telegram 限流'
        drive(timed('tick', 39), expected=[failure('sendPhoto', 502, 'Bad Gateway')])
        assert q("SELECT state,attempt_photo FROM cpbot.jobs WHERE cluster_id=1 AND kind='comment' AND generation=2") == 'uncertain|t'
        q("INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,review,generation) VALUES(1,'check',1,1,1,20261126)")
        drive(timed('tick', 50))
        uncertain_id = int(q("SELECT id FROM cpbot.jobs WHERE cluster_id=1 AND kind='comment' AND generation=2"))
        _, calls = drive({'operation': 'confirm', 'cluster': 1, 'job': uncertain_id, 'remote_id': 104}, timed('tick', 61),
                         expected=[success('editMessageCaption', {'message_id': 104})])
        assert calls[0]['params']['message_id'] == 104
        assert q("SELECT photo,message FROM cpbot.publications WHERE (cluster_id,generation)=(1,2)") == 't|104'
        assert q('SELECT cluster_id,generation,message FROM cpbot.proof_publications ORDER BY 1,2') == '1|1|77\n2|1|32'
        recorded = q("SELECT detail FROM cpbot.audit WHERE action='登记发送结果' ORDER BY id")
        assert recorded.splitlines() == [str(proof_id), str(first_cover), str(uncertain_id)]

        drive(timed('nightly', -1))
        assert q("SELECT count(*) FROM cpbot.settings WHERE key='last_check' AND value='2026-11-25'") == '1'
        drive(timed('nightly'), timed('nightly', 3601))
        assert q("SELECT count(*) FROM cpbot.jobs WHERE cluster_id=2 AND kind='health' AND generation=20261125") == '1'
        assert q("SELECT count(*) FROM cpbot.jobs WHERE cluster_id=3") == '0'
        assert q("SELECT count(*) FROM cpbot.settings WHERE key='last_check' AND value='2026-11-25'") == '2'
        assert drive({'operation': 'poll-timeout'})[0] == [20]  # Only the paused cluster has jobs left.

        q("UPDATE cpbot.reviews SET status='withdrawn' WHERE cluster_id=1 AND id=1")
        q("INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,review,generation) VALUES(1,'check',1,1,1,20261127)")
        _, calls = drive(timed('tick', 70), expected=[success('editMessageMedia', {'message_id': 104})])
        assert calls[0]['params']['media']['caption'] == '此评价已由管理员撤下。'
        assert calls[0]['params']['photo']['head'] == '89504e470d0a1a0a'
        assert q('SELECT status FROM cpbot.reviews WHERE cluster_id=1 AND id=1') == 'withdrawn'

        q("INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,generation) VALUES(1,'health',1,0,20261127)")
        drive(timed('tick', 80), expected=[success('getChat', {'id': -1000001, 'type': 'group'})])
        assert q("SELECT state,error FROM cpbot.jobs WHERE cluster_id=1 AND kind='health' AND generation=20261127") == (
            'blocked|目标类型不符合绑定模式')
        assert q('SELECT active,error FROM cpbot.bindings WHERE (cluster_id,id)=(1,1)') == '0|目标类型不符合绑定模式'

        # Replay a review that fit before a username was observed. The later
        # short review must still publish while the overlong review is corrected.
        base_caption = photo['caption']
        process_size = 1020 - (len(base_caption) - len('车评1'))
        q("UPDATE cpbot.bindings SET active=1,error='' WHERE (cluster_id,id)=(1,1); "
          "INSERT INTO cpbot.people(cluster_id,user_id,username) VALUES (1,42,'teacher_live'); "
          "INSERT INTO cpbot.reviews(cluster_id,id,author,identity,teacher,data,anonymous,status,created,submission) "
          "SELECT 1,v.id,r.author,r.identity,1,r.data || jsonb_build_object('过程', v.body, '时间', v.date),1,'accepted',r.created,'audit-'||v.id "
          "FROM cpbot.reviews r CROSS JOIN (VALUES "
          f"(2,repeat('长',{process_size}),'2026-11-24'),(3,'短评','2026-11-25')) AS v(id,body,date) WHERE (r.cluster_id,r.id)=(1,1); "
          "INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,review,generation) VALUES (1,'comment',1,1,2,2),(1,'comment',1,1,3,2)")
        _, calls = drive(timed('tick', 90), timed('tick', 94), expected=[success('sendPhoto', {'message_id': 105})])
        assert '【老师】：老师1\n@teacher_live\n' in calls[0]['params']['caption']
        assert '【过程】：短评' in calls[0]['params']['caption']
        assert q("SELECT state,error FROM cpbot.jobs WHERE (cluster_id,review,kind)=(1,2,'comment')").startswith(
            'blocked|图片说明最多 1024 字')
        assert q("SELECT count(*) FROM cpbot.publications WHERE (cluster_id,review)=(1,2)") == '0'
        assert q("SELECT count(*) FROM cpbot.jobs WHERE (cluster_id,review,kind)=(1,2,'proof')") == '0'

        # Recover an installation that already contains withdrawn historical copies.
        # Keep the overlong review blocked and its summary out of these cleanup steps.
        q("UPDATE cpbot.jobs SET state='done' WHERE state='pending'; "
          "UPDATE cpbot.bindings SET active=0 WHERE cluster_id=1")
        drive({'operation': 'recover'}, {'operation': 'recover'}, timed('tick', 100))
        assert q("SELECT kind,generation FROM cpbot.jobs WHERE cluster_id=1 AND kind IN ('withdraw','withdrawproof') ORDER BY kind,binding,generation") == (
            'withdraw|1\nwithdraw|2\nwithdraw|1\nwithdrawproof|1')
        assert q("SELECT count(*) FROM cpbot.jobs WHERE cluster_id=1 AND kind IN ('withdraw','withdrawproof') AND state='pending'") == '4'
        q("UPDATE cpbot.bindings SET active=1 WHERE cluster_id=1")
        formats = q("SELECT j.kind,coalesce(p.photo,false) FROM cpbot.jobs j LEFT JOIN cpbot.publications p "
                    "ON (p.cluster_id,p.binding,p.review,p.generation)=(j.cluster_id,j.binding,j.review,j.generation) "
                    "WHERE j.cluster_id=1 AND j.kind IN ('withdraw','withdrawproof') ORDER BY j.id")
        withdrawal_edits = [success('editMessageMedia' if row.endswith('|t') or row.startswith('withdrawproof|') else 'editMessageText', True)
                            for row in formats.splitlines()]
        _, calls = drive(*(timed('tick', offset) for offset in (110, 114, 118, 122)), expected=withdrawal_edits)
        assert {(c['params']['chat_id'], c['params']['message_id']) for c in calls} == {
            (-1000101, 31), (-1000101, 104), (-1004001, 78), (-1000101, 77),
        }
        assert all((c['params'].get('text') or c['params'].get('media', {}).get('caption')) == '此评价已由管理员撤下。' for c in calls)
        drive({'operation': 'recover'}, timed('tick', 126))
        assert q("SELECT count(*) FROM cpbot.jobs WHERE kind IN ('withdraw','withdrawproof') AND state<>'done'") == '0'

        # A text send belongs to generation 1 even after the post has rebuilt to 2.
        q("INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,review,generation,state,attempt_generation) "
          "VALUES(1,'check',1,1,1,20261128,'uncertain',1)")
        old_text = int(q("SELECT id FROM cpbot.jobs WHERE (cluster_id,kind,generation)=(1,'check',20261128)"))
        _, calls = drive({'operation': 'confirm', 'cluster': 1, 'job': old_text, 'remote_id': 131}, timed('tick', 130),
                         expected=[failure('editMessageText', 400, 'Bad Request: message to edit not found')])
        assert calls[0]['params']['message_id'] == 131
        assert q('SELECT generation FROM cpbot.posts WHERE cluster_id=1') == '2'
        assert q("SELECT state FROM cpbot.jobs WHERE (cluster_id,kind,binding,generation)=(1,'withdraw',1,1)") == 'done'

        # Feed sendPhoto was successful remotely before withdrawal but had no location.
        q("DELETE FROM cpbot.publications WHERE (cluster_id,binding,review)=(1,100,1); "
          "INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,review,generation,state,attempt_generation,attempt_photo) "
          "VALUES(1,'feed',100,1,1,20261128,'uncertain',1,true)")
        late_photo = int(q("SELECT id FROM cpbot.jobs WHERE (cluster_id,kind,generation)=(1,'feed',20261128)"))
        _, calls = drive({'operation': 'confirm', 'cluster': 1, 'job': late_photo, 'remote_id': 132}, timed('tick', 134),
                         expected=[success('editMessageMedia', True)])
        assert calls[0]['params']['message_id'] == 132
        assert q("SELECT photo FROM cpbot.publications WHERE (cluster_id,binding,review)=(1,100,1)") == 't'
        # Confirmation of a timed-out cleanup edit must finish without requeueing itself.
        q("UPDATE cpbot.jobs SET state='uncertain' WHERE (cluster_id,kind,binding,generation)=(1,'withdraw',100,1)")
        cleanup_id = int(q("SELECT id FROM cpbot.jobs WHERE (cluster_id,kind,binding,generation)=(1,'withdraw',100,1)"))
        drive({'operation': 'confirm', 'cluster': 1, 'job': cleanup_id, 'remote_id': 132}, timed('tick', 138))
        assert q(f'SELECT state FROM cpbot.jobs WHERE id={cleanup_id}') == 'done'

        # Deletion happened while the main post and a legacy proof were uncertain.
        q("UPDATE cpbot.teachers SET deleted_at=123 WHERE (cluster_id,id)=(1,1); "
          "UPDATE cpbot.reviews SET status='trashed' WHERE cluster_id=1; "
          "UPDATE cpbot.jobs SET state='superseded' WHERE cluster_id=1 AND state IN ('pending','blocked'); "
          "UPDATE cpbot.posts SET message=NULL WHERE cluster_id=1; "
          "INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,review,generation,state,attempt_generation) VALUES "
          "(1,'post',1,1,0,3,'uncertain',2),(1,'proof',1,1,1,20261128,'uncertain',1)")
        late_post = int(q("SELECT id FROM cpbot.jobs WHERE (cluster_id,kind,generation)=(1,'post',3)"))
        late_proof = int(q("SELECT id FROM cpbot.jobs WHERE (cluster_id,kind,generation)=(1,'proof',20261128)"))
        drive({'operation': 'confirm', 'cluster': 1, 'job': late_post, 'remote_id': 140},
              {'operation': 'confirm', 'cluster': 1, 'job': late_proof, 'remote_id': 141})
        assert q("SELECT count(*) FROM cpbot.jobs WHERE cluster_id=1 AND kind IN ('redact','redactproof','redactpost') AND state='pending'") == '6'
        # With publishing paused, cleanup remains queued and no remote call is made.
        q("INSERT INTO cpbot.settings VALUES(1,'publishing_paused','1')")
        drive(timed('tick', 142))
        q("UPDATE cpbot.settings SET value='0' WHERE (cluster_id,key)=(1,'publishing_paused')")
        cleanup = q("SELECT j.kind,coalesce(p.message,proof.message,j.target_message) FROM cpbot.jobs j "
                    "LEFT JOIN cpbot.reviews r ON (r.cluster_id,r.id)=(j.cluster_id,j.review) "
                    "LEFT JOIN cpbot.publications p ON (p.cluster_id,p.binding,p.review,p.generation)=(j.cluster_id,j.binding,j.review,j.generation) AND j.kind='redact' "
                    "LEFT JOIN cpbot.proof_publications proof ON (proof.cluster_id,proof.binding,proof.review,proof.generation)=(j.cluster_id,j.binding,j.review,j.generation) AND j.kind='redactproof' "
                    "WHERE j.cluster_id=1 AND j.state='pending' ORDER BY coalesce(r.data->>'时间',''),j.review,j.id")
        expected_cleanup = []
        for row in cleanup.splitlines():
            kind, message = row.split('|')
            if kind == 'redactpost':
                expected_cleanup.append(success('editMessageText', True))
            elif int(message) in (132, 141):
                expected_cleanup.extend([failure('deleteMessage', 400, "Bad Request: message can't be deleted"),
                                         success('editMessageMedia', True)])
            else:
                expected_cleanup.append(success('deleteMessage', True))
        _, calls = drive(*(timed('tick', offset) for offset in range(150, 190, 4)), expected=expected_cleanup)
        assert any(c['method'] == 'editMessageText' and c['params']['message_id'] == 140 for c in calls)
        assert any(c['method'] == 'editMessageMedia' and c['params']['message_id'] == 141 for c in calls)
        assert q("SELECT count(*) FROM cpbot.jobs WHERE cluster_id=1 AND kind IN ('redact','redactproof','redactpost') AND state<>'done'") == '0'
        # Retrying an old creation after deletion must not publish a live teacher card.
        q("INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,generation) VALUES(1,'post',1,1,4)")
        drive(timed('tick', 200), expected=[success('editMessageText', True)])
        # A deleted teacher's old main post can be reconciled after a rebuild,
        # without replacing the current post's recorded location.
        q("INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,generation,state,attempt_generation) "
          "VALUES(1,'summary',1,1,20261129,'uncertain',1)")
        old_post = int(q("SELECT id FROM cpbot.jobs WHERE (cluster_id,kind,generation)=(1,'summary',20261129)"))
        _, calls = drive({'operation': 'confirm', 'cluster': 1, 'job': old_post, 'remote_id': 143}, timed('tick', 204),
                         expected=[success('editMessageText', True)])
        assert calls[0]['params']['message_id'] == 143
        assert q('SELECT message FROM cpbot.posts WHERE cluster_id=1') == '140'
        assert q("SELECT state,target_message FROM cpbot.jobs WHERE (cluster_id,kind,generation)=(1,'redactpost',1)") == 'done|143'

        # Older code could mark cleanup done, then register a different remote
        # message for the same replica. Reconcile once on first upgraded start.
        q("UPDATE cpbot.publications SET message=144 WHERE (cluster_id,binding,review)=(1,100,1); "
          "DELETE FROM cpbot.settings WHERE (cluster_id,key)=(1,'public_cleanup_v1')")
        drive({'operation': 'recover'}, {'operation': 'recover'})
        assert q("SELECT state FROM cpbot.jobs WHERE (cluster_id,kind,binding,generation)=(1,'redact',100,1)") == 'pending'
        assert q("SELECT count(*) FROM cpbot.jobs WHERE cluster_id=1 AND kind IN ('redact','redactproof','redactpost') AND state='pending'") == '6'
        _, calls = drive(*(timed('tick', offset) for offset in range(210, 234, 4)), expected=[
            success('editMessageText', True), *(success('deleteMessage', True) for _ in range(5)),
        ])
        assert any(c['params']['message_id'] == 144 for c in calls)
        drive({'operation': 'recover'}, timed('tick', 240))
        assert q("SELECT count(*) FROM cpbot.jobs WHERE cluster_id=1 AND kind IN ('redact','redactproof','redactpost') AND state<>'done'") == '0'

        # Daily inspection history is compacted, while send keys, unknown
        # results and cleanup markers retain their recovery meaning.
        q("UPDATE cpbot.jobs SET state='done' WHERE cluster_id=2; "
          "INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,review,generation,state) VALUES "
          "(2,'check',1,1,1,20261124,'uncertain'),(2,'withdraw',1,1,1,1,'done'),"
          "(2,'comment',1,1,1,1,'done') ON CONFLICT DO NOTHING")
        for day in range(1, 16):
            q("UPDATE cpbot.jobs SET state='done' WHERE cluster_id=2 AND state='pending'")
            drive(timed('nightly', 86400 * day))
        assert q("SELECT count(*) FROM cpbot.jobs WHERE cluster_id=2 AND kind='health'") == '1'
        assert q("SELECT count(*) FROM cpbot.jobs WHERE cluster_id=2 AND kind='check' AND state='uncertain'") == '1'
        assert q("SELECT count(*) FROM cpbot.jobs WHERE cluster_id=2 AND kind='check' AND state<>'uncertain'") == '1'
        assert q("SELECT count(*) FROM cpbot.jobs WHERE cluster_id=2 AND kind='comment' AND generation=1") == '1'
        assert q("SELECT count(*) FROM cpbot.jobs WHERE cluster_id=2 AND kind='withdraw'") == '1'
        assert int(q("SELECT value FROM cpbot.settings WHERE (cluster_id,key)=(2,'jobs_archived')")) >= 40
        assert q('SELECT count(*) FROM cpbot.publications WHERE cluster_id=2') == '1'

        q("UPDATE cpbot.settings SET value='0' WHERE (cluster_id,key)=(2,'publishing_paused'); "
          "UPDATE cpbot.jobs SET due=1000000000000 WHERE state='pending'; "
          "INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,generation) VALUES(2,'checkpost',1,1,20261231)")
        drive(timed('tick', 16 * 86400), expected=[('editMessageText', 429, 'upstream rate limit')])
        assert q("SELECT state,error FROM cpbot.jobs WHERE (cluster_id,kind,generation)=(2,'checkpost',20261231)") == 'pending|Telegram 限流'
        drive(timed('tick', 16 * 86400 + 10))
        drive(timed('tick', 16 * 86400 + 12), expected=[success('editMessageText', True)])
        assert q("SELECT state FROM cpbot.jobs WHERE (cluster_id,kind,generation)=(2,'checkpost',20261231)") == 'done'

        # Switch an established thread to an album, retaining 100 published
        # reviews. Nightly must still backfill an actually unpublished one.
        q("UPDATE cpbot.bindings SET active=0 WHERE cluster_id=1; "
          "INSERT INTO cpbot.reviews(cluster_id,id,author,identity,teacher,data,anonymous,status,created,submission) "
          "SELECT 2,i,author,identity,1,data-'出击证明',anonymous,'accepted',created,'switch-'||i "
          "FROM cpbot.reviews CROSS JOIN generate_series(2,101) i WHERE (cluster_id,id)=(2,1); "
          "INSERT INTO cpbot.publications(cluster_id,binding,review,generation,message,chat_id) "
          "SELECT 2,1,i,1,100+i,-1000102 FROM generate_series(2,100) i; "
          "UPDATE cpbot.teachers SET profile_photos='{portrait}',publish_profile_photos=true WHERE cluster_id=2")
        later = 17 * 86400
        _, calls = drive({'operation': 'recover'}, timed('tick', later), timed('tick', later+2), expected=[
            success('deleteMessage', True), success('sendPhoto', {'message_id': 900})])
        assert calls[0]['params']['message_id'] == 20
        assert q('SELECT history_from,generation,message FROM cpbot.posts WHERE cluster_id=2') == '1|3|900'
        drive(timed('nightly', later))
        assert q("SELECT kind,review FROM cpbot.jobs WHERE cluster_id=2 AND state='pending' AND due=0 "
                 "AND review>0 ORDER BY kind") == 'check|101\ncomment|101'
        # A queued correction must use the old message, even before the new
        # root arrives. A missing old message must not rebuild a different post.
        q("UPDATE cpbot.jobs SET due=1000000000000 WHERE state='pending' AND kind IN ('health','checkpost'); "
          "INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,review,generation) VALUES "
          "(2,'check',1,1,2,880001),(2,'check',1,1,3,880002)")
        _, calls = drive(timed('tick', later+4), timed('tick', later+8), expected=[
            success('editMessageText', True), failure('editMessageText', 400, 'message to edit not found')])
        assert [c['params']['message_id'] for c in calls] == [102, 103]
        assert q('SELECT generation FROM cpbot.posts WHERE cluster_id=2') == '3'
        assert q('SELECT review,missing FROM cpbot.publications WHERE cluster_id=2 AND review IN (2,3) ORDER BY review') == '2|f\n3|t'
        forward = {'operation': 'forward', 'message': {'is_automatic_forward': True, 'chat': {'id': -1000102},
                   'message_id': 901, 'forward_origin': {'chat': {'id': -1000002}, 'message_id': 900}}}
        _, calls = drive(forward, timed('tick', later+12), expected=[success('sendMessage', {'message_id': 902})])
        assert calls[0]['params']['reply_parameters']['message_id'] == 901
        assert q('SELECT review FROM cpbot.publications WHERE cluster_id=2 AND generation=3') == '101'
        drive(timed('nightly', later + 86400))
        assert q("SELECT count(*) FROM cpbot.jobs WHERE cluster_id=2 AND review=3 AND state='pending'") == '0'

        # Button changes use the original cover or the new one as appropriate.
        # A missing button target should hide that link, not reset the thread.
        later += 86400
        q("UPDATE cpbot.jobs SET due=1000000000000 WHERE state='pending'; "
          "INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,review,generation) VALUES "
          "(2,'commentbuttons',1,1,2,1),(2,'commentbuttons',1,1,101,3)")
        _, calls = drive(timed('tick', later), timed('tick', later+4), expected=[
            success('editMessageReplyMarkup', True), failure('editMessageReplyMarkup', 400, 'message to edit not found')])
        assert [c['params']['message_id'] for c in calls] == [102, 902]
        assert q('SELECT generation FROM cpbot.posts WHERE cluster_id=2') == '3'
        assert q('SELECT missing FROM cpbot.publications WHERE (cluster_id,review)=(2,101)') == 't'
        q("UPDATE cpbot.jobs SET state='pending',due=0 WHERE cluster_id=2 AND kind='check' AND generation=880002; "
          "INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,review,generation) VALUES (2,'check',1,1,101,880004)")
        _, calls = drive(timed('tick', later+8), timed('tick', later+12), expected=[
            failure('editMessageText', 400, 'message is not modified'), success('editMessageText', True)])
        assert [c['params']['message_id'] for c in calls] == [103, 902]
        assert q('SELECT count(*) FROM cpbot.publications WHERE cluster_id=2 AND missing') == '0'

        # A blocked, unpublished comment must stop a later comment only while
        # accepted, including when the first job predates the album switch.
        q("UPDATE cpbot.jobs SET due=1000000000000 WHERE state='pending'; "
          "INSERT INTO cpbot.reviews(cluster_id,id,author,identity,teacher,data,anonymous,status,created,submission) "
          "SELECT 2,i,author,identity,1,data,anonymous,'accepted',created,'blocked-'||i "
          "FROM cpbot.reviews CROSS JOIN generate_series(102,103) i WHERE (cluster_id,id)=(2,101); "
          "INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,review,generation,state) VALUES "
          "(2,'comment',1,1,102,1,'blocked'),(2,'comment',1,1,103,3,'pending'),(2,'check',1,1,102,888,'uncertain')")
        drive(timed('tick', later+16))
        assert q("SELECT error FROM cpbot.jobs WHERE review=103") == '等待较早评价发布完成'
        q("UPDATE cpbot.reviews SET status='withdrawn' WHERE (cluster_id,id)=(2,102)")
        drive({'operation': 'recover'}, timed('tick', later+28), expected=[success('sendMessage', {'message_id': 903})])
        assert q("SELECT kind,state FROM cpbot.jobs WHERE review=102 ORDER BY kind") == 'check|uncertain\ncomment|superseded'
        assert q('SELECT message FROM cpbot.publications WHERE cluster_id=2 AND review=103') == '903'
        unknown = int(q("SELECT id FROM cpbot.jobs WHERE review=102 AND state='uncertain'"))
        drive({'operation': 'retry', 'cluster': 2, 'job': unknown})
        assert q(f'SELECT state FROM cpbot.jobs WHERE id={unknown}') == 'superseded'

        # Losing one reply must retire the surviving text post, keep its target
        # across a restart, and restore normal historical replay on a real rebuild.
        q("UPDATE cpbot.jobs SET due=1000000000000 WHERE state='pending'; "
          "UPDATE cpbot.teachers SET profile_photos=NULL WHERE cluster_id=2")
        drive({'operation': 'recover'}, timed('tick', later+32), timed('tick', later+34),
              expected=[success('deleteMessage', True), success('sendMessage', {'message_id': 910})])
        q("UPDATE cpbot.posts SET root=911 WHERE cluster_id=2; "
          "INSERT INTO cpbot.publications(cluster_id,binding,review,generation,message,chat_id) VALUES (2,1,101,4,912,-1000102); "
          "INSERT INTO cpbot.jobs(cluster_id,kind,binding,teacher,review,generation) VALUES(2,'check',1,1,101,880003)")
        drive(timed('tick', later+36), expected=[failure('editMessageText', 400, 'message to edit not found')])
        assert q('SELECT generation,history_from FROM cpbot.posts WHERE cluster_id=2') == '5|'
        assert q("SELECT count(*) FROM cpbot.jobs WHERE cluster_id=2 AND kind='comment' AND generation=5 AND state='pending'") == '102'
        _, calls = drive({'operation': 'recover'}, timed('tick', later+38), timed('tick', later+40), expected=[
            success('sendMessage', {'message_id': 920}), success('editMessageText', True)])
        assert calls[1]['params']['message_id'] == 910 and '已失效' in calls[1]['params']['text']
        assert calls[1]['params']['reply_markup'] == {'inline_keyboard': []}

        # Only one head per binding should be needed to preserve the global order.
        q("""UPDATE cpbot.jobs SET due=1000000000000 WHERE state='pending';
            INSERT INTO cpbot.chat_ownership VALUES(-1009001,1),(-1009002,2),(-1009003,1),(-1009004,1);
            INSERT INTO cpbot.bindings(cluster_id,id,mode,chat_id,title,active) VALUES
                (1,501,'feed',-1009001,'甲',1),(2,501,'feed',-1009002,'乙',1),
                (1,502,'feed',-1009003,'丙',1),(1,503,'feed',-1009004,'停用',0);
            INSERT INTO cpbot.teachers(cluster_id,id,name) VALUES(1,900,'甲老师'),(2,900,'乙老师');
            INSERT INTO cpbot.reviews(cluster_id,id,author,identity,teacher,data,anonymous,status,created,submission)
                SELECT c,i,author,identity,900,data-'出击证明',anonymous,'accepted',created,'order-'||i
                FROM cpbot.reviews CROSS JOIN generate_series(900,904) i CROSS JOIN generate_series(1,2) c
                WHERE (cluster_id,id)=(2,101);
            INSERT INTO cpbot.jobs(cluster_id,binding,kind,teacher,review,due) VALUES
                (1,503,'feed',900,900,0),(1,501,'feed',900,901,1000000000000),
                (1,501,'feed',900,903,0),(1,501,'feed',900,902,0),(1,502,'feed',900,904,0),
                (2,501,'feed',900,903,0),(2,501,'feed',900,904,0);
            UPDATE cpbot.jobs SET state='blocked' WHERE (cluster_id,review)=(2,904);
            UPDATE cpbot.reviews SET data=data||'{"时间":"2020-01-01"}' WHERE id=904;
            UPDATE cpbot.jobs SET state='pending' WHERE (cluster_id,review)=(2,904);""")
        drive(*(timed('tick', later+50+i*2) for i in range(5)),
              expected=[success('sendMessage', {'message_id': 10000+i}) for i in range(5)])
        assert q('SELECT cluster_id,binding,review FROM cpbot.publications WHERE binding>=501 ORDER BY message') == (
            '1|502|904\n2|501|904\n1|501|902\n2|501|903\n1|501|903')
        # A reversed pair must rebuild just that thread. A lower message number
        # in a different teacher's thread is not a reversal.
        q("""INSERT INTO cpbot.clusters(id,name) VALUES(4,'巡检');
            INSERT INTO cpbot.cluster_authorizations VALUES(4);
            INSERT INTO cpbot.chat_ownership SELECT -1009200-i,4 FROM generate_series(1,6) i;
            INSERT INTO cpbot.bindings(cluster_id,id,mode,chat_id,discussion,title,active) VALUES
                (4,1,'thread',-1009201,-1009202,'甲',1),(4,2,'thread',-1009203,-1009204,'乙',1),
                (4,3,'thread',-1009205,-1009206,'丙',0);
            INSERT INTO cpbot.teachers(cluster_id,id,name,deleted_at) VALUES(4,1,'甲',NULL),(4,2,'乙',NULL),(4,3,'已删除',1);
            INSERT INTO cpbot.posts(cluster_id,binding,teacher,message,root) VALUES
                (4,1,1,110,111),(4,2,1,100,101),(4,2,2,50,51),(4,2,3,10,11),(4,3,1,60,61);
            INSERT INTO cpbot.reviews(cluster_id,id,author,identity,teacher,data,anonymous,status,created,submission)
                SELECT 4,i,1,'{}',(i+1)/2,jsonb_build_object('时间','2026-11-0'||i),1,'accepted',i,'batch-'||i
                FROM generate_series(1,5) i;
            INSERT INTO cpbot.publications(cluster_id,binding,review,generation,message,chat_id) VALUES
                (4,1,1,1,121,-1009202),(4,1,2,1,120,-1009202),
                (4,2,1,1,102,-1009204),(4,2,2,1,103,-1009204),(4,2,3,1,55,-1009204);
            INSERT INTO cpbot.proof_publications VALUES(4,1,1,1,122,-1009202),(4,2,3,1,56,-1009204);""")
        drive(timed('nightly', later+86400))
        assert q('SELECT binding,teacher,generation,message FROM cpbot.posts WHERE cluster_id=4 ORDER BY 1,2') == (
            '1|1|2|\n1|2|1|\n2|1|1|100\n2|2|1|50\n2|3|1|10\n3|1|1|60')
        assert q("SELECT kind,count(*) FROM cpbot.jobs WHERE cluster_id=4 AND kind IN ('check','checkpost','health','proof') "
                 "GROUP BY kind ORDER BY kind") == 'check|8\ncheckpost|4\nhealth|2\nproof|1'
        assert q("SELECT binding,review,review_date FROM cpbot.jobs WHERE cluster_id=4 AND kind='proof'") == '2|3|2026-11-03'
        assert q("SELECT count(*) FROM cpbot.jobs WHERE cluster_id=4 AND (binding=3 OR teacher=3)") == '0'
        assert q("SELECT target_message FROM cpbot.jobs WHERE cluster_id=4 AND kind='redactpost'") == '110'
        return ['nightly_batch_rebuilds_only_misordered_live_replica', 'round_robin_binding_heads_corrected_dates_and_retries',
                'delete_legacy_post_before_captioned_album_and_retry_after_manual_delete', 'teacher_profile_summary_format_html_escape_and_inline_review_link', 'pending_proof_no_blind_retry', 'admin_remote_id_registration', 'replica_rebuild',
                'automatic_forward_wait_and_mapping', 'thread_photo_comment_markup', 'single_multipart_photo_and_caption',
                'telegram_429_and_global_pacing', 'telegram_502_uncertain', 'admin_confirmation_preserves_photo_type',
                'nightly_once_per_day', 'paused_cluster_excluded', 'withdrawn_proof_replaced', 'invalid_binding_blocked',
                'no_new_legacy_proof_reply', 'overlong_caption_blocks_only_affected_review',
                'startup_catches_historical_withdrawals_once', 'withdrawal_covers_all_generations_and_targets',
                'late_text_confirmation_keeps_attempt_generation', 'missing_withdrawn_copy_does_not_rebuild',
                'late_photo_confirmation_requeues_cleanup', 'cleanup_confirmation_does_not_requeue_itself',
                'late_post_and_legacy_proof_confirmation_after_deletion', 'cleanup_obeys_pause_and_binding_state',
                'old_deletion_uses_neutral_image_fallback', 'deleted_teacher_never_republished',
                'late_historical_post_cleanup_keeps_current_location',
                'existing_photo_schema_upgrades_cleanup_metadata', 'old_completed_cleanup_reconciled_once',
                'multi_day_inspection_compaction_preserves_send_cleanup_and_uncertain_records',
                'http_429_header_preserves_durable_retry_delay', 'paced_caption_edits_after_no_change_or_timeout',
                'inspection_between_album_deletions', 'format_switch_keeps_100_reviews_and_backfills_one',
                'correct_retained_comment_without_reposting', 'lost_retained_copy_stays_out_of_replay',
                'button_edits_target_original_message_and_hide_missing_link', 'confirmed_existing_copy_restores_link',
                'withdrawal_releases_order_without_losing_uncertain', 'withdrawn_retry_retires_unconfirmed_send',
                'missing_reply_retires_surviving_text_post_and_rebuilds']
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
