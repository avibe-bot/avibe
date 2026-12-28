"""Taking back a message with a file or a picture closes its link for every reader (Product, 2026-12-28).

The file on the disk and the Agent's own memory of it stay. One file has one link in a chat.
"""
import re

import pytest

from modules.agents.vibey.media import MediaSnapshots
from storage import media_service
from tests.test_partner_topic_media import linked_token, post, upload
from tests.test_partner_topic_talk import create, end, send, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_room_revisions import _call
from tests.test_workbench_media import _png_bytes
from tests.two_rooms import begin, step

MAIN = 'ses_main'


@pytest.fixture
def picture(tmp_path):
    path = tmp_path / 'plot.png'
    path.write_bytes(_png_bytes(3, 4))
    return path


def shown(who, sid, ref):
    number = int(ref.partition('/')[2])
    return next(row for row in who('GET', f'/api/sessions/{sid}/messages').get_json()['messages'] if row.get('number') == number)


def opens(who, token):
    """The file, its details and both previews: one answer for all of them."""
    codes = {who('GET', f'/api/media/{token}{more}').status_code for more in ('', '/meta', '/thumb', '/preview')}
    assert len(codes) == 1, codes
    return codes == {200}


async def told(engine, tid, name, words, address=MAIN):
    return (await step(engine, tid, name, address=address, words=words))[1].ref


@pytest.mark.asyncio
async def test_the_link_dies_with_the_message_for_every_reader(talk, management_http, picture):
    engine, owner, wakes = talk
    viewer, link = management_http('viewer'), f'![plot]({picture.as_uri()})'
    send(owner, MAIN, 'Show me the plot')
    tid = await begin(engine, wakes[-1])
    ref = await told(engine, tid, 'a', f'Here: {link}')
    token = linked_token(shown(owner, MAIN, ref)['text'])
    assert opens(owner, token) and opens(viewer, token)
    assert _call(engine, ref, 'No plot')['code'] == 'unsupported_content' and opens(viewer, token)
    owner('POST', f'/api/sessions/{MAIN}/mark-read', payload={})

    answer = _call(engine, ref)
    assert (answer['ok'], answer['changed'], answer['withdrawn']) == (True, True, True)
    gone = shown(owner, MAIN, ref)
    assert gone['withdrawn'] and not gone['text'] and token not in str(owner('GET', f'/api/sessions/{MAIN}/messages').get_json())
    assert not opens(viewer, token) and not opens(owner, token)
    assert _call(engine, ref)['replayed'] and picture.exists()
    # The partner still knows the picture: its memory never asks whether a reader may open it, and opens it for nobody.
    with engine.begin() as conn:
        assert token == media_service.register(conn, scope_id=None, session_id=MAIN, kind='image',
                                               source=media_service.AGENT_CONTEXT_SOURCE, local_path=str(picture.resolve()))
    assert MediaSnapshots(engine, picture.parent)._lookup(token)[0] == picture.resolve() and not opens(viewer, token)

    # It was the right one after all: by the file, or by the link the chat gave it.
    for name, words in (('b', link), ('c', f'![plot](/api/media/{token})')):
        again = await told(engine, tid, name, f'Again: {words}')
        assert linked_token(shown(owner, MAIN, again)['text']) == token and opens(viewer, token)
        assert _call(engine, again)['withdrawn'] and not opens(viewer, token)
    # Written out in another chat it opens nothing.
    await told(engine, tid, 'd', f'![plot](/api/media/{token})', create(owner, 'main'))
    assert not opens(viewer, token) and not opens(owner, token)


@pytest.mark.asyncio
async def test_it_stays_open_while_another_message_of_the_chat_shows_the_file(talk, picture):
    engine, owner, wakes = talk
    topic = create(owner, 'main')
    link = f'[plot]({picture.as_uri()})'
    send(owner, topic, 'Show me the plot')
    tid = await begin(engine, wakes[-1])
    one, two = [await told(engine, tid, name, f'{name}: {link}', topic) for name in 'ab']
    elsewhere = linked_token(shown(owner, MAIN, await told(engine, tid, 'c', link))['text'])
    token = linked_token(shown(owner, topic, one)['text'])
    assert token == linked_token(shown(owner, topic, two)['text']) != elsewhere
    await told(engine, tid, 'd', f'The link is `[plot](/api/media/{token})`, its name {token}', topic)  # This one shows nothing.
    assert _call(engine, one)['withdrawn'] and opens(owner, token)
    assert _call(engine, two)['withdrawn'] and not opens(owner, token)
    assert opens(owner, elsewhere)  # Another chat has a link of its own.


@pytest.mark.asyncio
async def test_a_message_he_went_back_before_does_not_keep_it_open(talk, picture):
    """It is kept, but nobody sees it any more."""
    from core.handlers import restore_points as handler
    from storage import context_return, restore_points

    engine, owner, wakes = talk
    link = f'![plot]({picture.as_uri()})'

    async def turn(name, words):
        send(owner, MAIN, f'Go on, {name}', key=name)
        tid = await begin(engine, wakes[-1], f'turn_{name}')
        return tid, await told(engine, tid, name, words)

    assert end(engine, (await turn('a', 'Words'))[0])
    with engine.begin() as conn:
        restore_points.set_enabled(conn, True)
        point = restore_points.save(conn, MAIN, handler.capture(conn, MAIN), kind='manual', label=None)
    tid, first = await turn('b', link)
    token = linked_token(shown(owner, MAIN, first)['text'])
    assert end(engine, tid)
    context_return.switch(engine, MAIN, point, save_present=False)
    _, again = await turn('c', link)
    assert linked_token(shown(owner, MAIN, again)['text']) == token
    assert _call(engine, again)['withdrawn'] and not opens(owner, token)


@pytest.mark.asyncio
async def test_a_file_of_his_and_what_belongs_to_another_chat_stays_open(talk, picture):
    engine, owner, wakes = talk
    topic = create(owner, 'main')
    sent, waits = [upload(owner, topic, name, 'image/png', _png_bytes(3, 4)) for name in ('photo.png', 'draft.png')]
    assert post(owner, topic, [sent], text='Send it back').status_code == 202
    tid = await begin(engine, wakes[-1])
    for name, his in (('a', sent), ('d', waits)):  # One stands in his message, the other still in his box.
        with engine.connect() as conn:
            path = media_service.get_by_token(conn, his['token'])['local_path']
        ref = await told(engine, tid, name, f'![photo](file://{path})', topic)
        assert linked_token(shown(owner, topic, ref)['text']) == his['token']
        assert _call(engine, ref)['withdrawn'] and opens(owner, his['token'])
    # A link of another chat, written out by hand.
    other = linked_token(shown(owner, MAIN, await told(engine, tid, 'b', f'![plot]({picture.as_uri()})'))['text'])
    assert _call(engine, await told(engine, tid, 'c', f'![plot](/api/media/{other})', topic))['withdrawn'] and opens(owner, other)


@pytest.mark.asyncio
async def test_beside_a_request_for_a_secret_or_in_a_chat_app_it_stays(talk, picture):
    from tests.test_room_revisions import _start

    engine, owner, wakes = talk
    link = f'![plot]({picture.as_uri()})'
    send(owner, MAIN, 'Show me the plot')
    tid = await begin(engine, wakes[-1])
    secret, both = await told(engine, tid, 'a', f'{link} and I need $<KEY>'), await told(engine, tid, 'b', link)
    for text in (None, 'Words'):
        assert _call(engine, secret, text)['code'] == 'holds_a_card'
    # What this Turn said went to a chat app too. A later Turn, which came from the Web alone, cannot take that back.
    assert end(engine, tid)
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE messages SET platform='slack' WHERE id=(SELECT message_id FROM message_deliveries WHERE turn_id=?)", (tid,))
    _start(engine)
    assert _call(engine, both)['code'] == 'in_chat_app'
    assert opens(owner, linked_token(shown(owner, MAIN, both)['text']))


@pytest.mark.asyncio
async def test_an_old_link_is_taken_for_one_an_earlier_message_shows(talk, picture, monkeypatch):
    """Never more than a bounded number of rows is read inside the write."""
    engine, owner, wakes = talk
    monkeypatch.setattr(media_service, '_LOOKED_AT', 2)
    send(owner, MAIN, 'Show me the plot')
    tid = await begin(engine, wakes[-1])
    ref = await told(engine, tid, 'a', f'![plot]({picture.as_uri()})')
    token = linked_token(shown(owner, MAIN, ref)['text'])
    for name in 'bc':
        await told(engine, tid, name, 'More words')
    assert _call(engine, ref)['withdrawn'] and opens(owner, token)
    assert re.fullmatch(r'main/\d+', ref)
