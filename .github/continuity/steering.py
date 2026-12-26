"""Post-upgrade service: room admission, running bash, unread input at Stop and controls."""
import json
import time
from time import monotonic as now

import wire


def trial(d, k):
    d.say(k)
    start = d.wait(lambda: d.job(k, 'start'), k, 20)
    d.PROCS[k] = start['pid'], start['birth']
    assert d.live(k)
    return start['at']


def settled(d, sid):
    return not d.rows(f"""select id from session_turns where session_id='{sid}' and state!='terminal'
       union all select id from message_deliveries where session_id='{sid}' and state in ('queued','reserved','claimed')""")


def minute(d, death):
    human = trial(d, 'L1')
    other = trial(d, 'D1')
    d.wait(d.accepted, 'both admitted', 8)
    time.sleep(max(0, 10 + human-now()))
    d.say('L2')
    time.sleep(max(0, 10 + other-now()))
    d.say('A1')  # Another partner will write to Cedar with a real inter-Session send.
    before = d.delivery_rows()
    assert before['L2']['state'] == 'accepted' and before['L2']['turn_id'] == d.TURNS['L1']
    d.TURNS['L2'] = before['L2']['turn_id']
    assert 9.8 <= d.SENT['L2']-human < 12 and d.live('L1') and d.live('D1')
    print('human steer at s', round(d.SENT['L2']-human, 3), 'letter sender asked s', round(d.SENT['A1']-other, 3))
    d.wait(lambda: any(d.text(m) == d.expected('L2') for m in d.page('L2')), 'L2 receipt', 25)
    shown = now()-d.SENT['L2']
    assert d.live('L1') and d.live('D1')
    print('L2 visible s', round(shown, 3), 'both original processes live', d.PROCS)
    letter = d.rows("""select id,state,turn_id from message_deliveries where session_id='ses_cedar'""")
    print('cedar at L2:', [(r['state'], r['turn_id']) for r in letter])
    assert len(letter) == 2 and not any('D2' in w['new'] for w in wire.WIRE)
    assert shown <= 15
    for k in ('L1', 'D1'):
        d.wait(lambda: d.expected(k) and any(d.text(m) == d.expected(k) for m in d.page(k)), k+' final answer', 88, .4)
        d.wait(lambda: settled(d, d.room(k)), k+' quiet', 30, 1)
    pages = {d.room(k): d.page(k) for k in ('L1', 'D1', 'A1')}
    after = d.delivery_rows()
    for k in ('L1', 'L2', 'D1'):
        tid = d.audit(k, pages, after, death)
        if k != 'L2':
            d.score(k, tid, death)
    first = d.one([w for w in wire.WIRE if 'D2' in w['new']])
    assert first['at'] >= d.job('D1', 'finish')['at']
    d.one([w for w in wire.WIRE if w['action'] == 'post-letter'])
    print('4b pass; Session letter first read s', round(first['at']-other, 3), 'after foreground command')


def stop(d):
    d.say('S1')
    d.wait(lambda: any(w['action'] == 'anchor' for w in wire.WIRE), 'anchor')
    time.sleep(.5)
    d.say('S2')  # read control: in the request the model actually starts answering.
    assert wire.HELD.wait(25)
    time.sleep(.5)
    d.say('S3')  # unread: admitted while the S2 response is still streaming.
    data = d.delivery_rows()
    old = data['S1']['turn_id']
    assert old and all(data[k]['state'] == 'accepted' and data[k]['turn_id'] == old and data[k]['phase'] != 'terminal'
                       for k in ('S1', 'S2', 'S3'))
    assert not any(w['copies']['S3'] for w in wire.WIRE)
    assert d.one([w for w in wire.WIRE if 'S2' in w['new']])['at'] < d.SENT['S3']
    assert not any(w['handoffs'] for w in wire.WIRE if w['copies']['S1'])
    print('S2 read, S3 absent from wire; accepted in', old, 'no handoff')
    cut = now()
    d.http('/api/sessions/ses_spruce/cancel', {})
    d.wait(lambda: d.delivery_rows()['S1']['phase'] == 'terminal', 'Stop', 35)
    wire.RELEASE.set()
    d.wait(lambda: any(d.text(m) == d.expected('S3') for m in d.page('S3')), 'S3 receipt', 40)
    shown = now() - cut
    d.wait(lambda: settled(d, 'ses_spruce'), 'Stop settlement', 30)
    time.sleep(3)
    turns = d.rows("select id,state,terminal_outcome as outcome from session_turns where session_id='ses_spruce'")
    delivery = d.rows("select id,state,turn_id,message_id from message_deliveries where session_id='ses_spruce'")
    print('Stop s to receipt', round(shown, 3), 'Turns', turns, 'delivery', delivery)
    assert len(turns) == 2 and all(t['state'] == 'terminal' for t in turns)
    assert d.one([t for t in turns if t['id'] == old])['outcome'] == 'canceled'
    new = d.one([t['id'] for t in turns if t['id'] != old and t['outcome'] == 'completed'])
    assert len(delivery) == 4 and all(v['state'] == 'accepted' for v in delivery)
    carry = d.one([v for v in delivery if v['turn_id'] == new])
    original = d.one([v for v in delivery if v['id'] == data['S3']['id']])
    assert carry['message_id'] == original['message_id'] + '~carry'
    assert all(v['turn_id'] == old for v in delivery if v != carry)
    assert not any(w['handoffs'] for w in wire.WIRE if w['copies']['S1'])
    messages = d.page('S3')
    d.one([m for m in messages if d.text(m) == d.expected('S3')])
    assert not any(d.text(m).startswith(('receipt S1', 'receipt S2')) for m in messages)
    replies = d.rows("""select json_extract(metadata_json,'$.turn_id') as tid from messages
                      where session_id='ses_spruce' and author='agent' and content_text='receipt S3'""")
    assert d.one(replies)['tid'] == new
    raw = json.dumps(messages).lower()
    assert 'partial-spruce-before-stop' not in raw
    assert not any(x in raw for x in ('not delivered', 'delivery_failed', 'was not delivered', 'not_delivered', 'undeliverable'))
    assert all(not w['copies']['S3'] for w in wire.WIRE if w['at'] < cut)
    assert d.one([w for w in wire.WIRE if 'S3' in w['new']])['at'] > cut
    d.one([w for w in wire.WIRE if w['action'] == 'S3'])
    print('4c pass; read control not requeued, only S3 carried into its own completed Turn, no failure notice')


def run(d, death):
    d.IDS.clear()
    bot = wire.BOT['S1']
    created = d.http('/api/bots', dict(display_name=bot.title(), handle=bot, model=d.model_route.MODEL, role='Looks after the stock.'))
    assert created['bot']['session_id'] == d.room('S1')
    stop(d)
