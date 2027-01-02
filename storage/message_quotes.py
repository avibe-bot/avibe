"""Chat-local quotes. Keep offsets, never a second SQL-visible copy of revisable words."""
from contextlib import contextmanager
import json
import logging
import re

from sqlalchemy import func, select, true

from storage import archive_reads, context_visibility, message_revisions, room_numbers, session_archive
from storage.models import messages
from storage.sender_identity import attach_sender_labels
from storage.shown_words import shown_words

KEY = '_chat_quote'
#: What he put into his own text with 「引用」: where it stands there, and where it comes from.
PASSAGES = '_chat_passages'
#: So a letter is named that he wants to talk about: it hangs above the box as a whole message does, and is none of the chat's.
LETTER = 'letter:'
_MARKS = (('「', '」'), ('“', '”'))
#: Marks inside the words stand there in their other form, so that the end is always the end (``ui/src/lib/passages.ts``).
_ALIKE = str.maketrans(dict.fromkeys('「」『』“”‘’', '"'))
_MOST = 40


@contextmanager
def _optional(conn):
    # Reads and single-statement writes only. Never acknowledge a lost outer write.
    lost = message_revisions.rollback_guard(conn)
    try:
        yield
    except Exception as exc:
        if lost() or isinstance(exc, session_archive.ArchiveUnavailable):
            raise
        logging.getLogger(__name__).warning('Chat quote unavailable: %s', type(exc).__name__)


@contextmanager
def _sources(conn, targets, *, apps=False, gone=False):
    """``apps``: also what stands in a chat app. Only a button pressed there quotes it. ``gone``: also what was taken out of the
    chat since: what somebody has marked or kept he still finds on his list."""
    if not targets:
        yield {}
        return
    # A source's selected words may come from an earlier revision. Keep
    # both inputs in the same snapshot through selection and rendering.
    with archive_reads.projection(conn, {sid for sid, _ in targets}, kinds={'messages', 'agent_events', 'message_revisions'}):
        yield _projected_sources(conn, targets, apps, gone)


def _projected_sources(conn, targets, apps, gone):
    from storage.messages_service import _history_by_id, _in_chat

    page = _history_by_id().columns(*messages.c).subquery()
    m = page.c
    stmt = select(m.id, m.session_id, m.scope_id, m.type, m.context_seq, m.author, m.author_id, m.created_at,
                  m.content_text, m.content_json, func.json_extract(m.metadata_json, '$.topic_unsent').label('unsent')).where(
        _in_chat(page), true() if apps else m.platform == 'avibe', func.json_extract(m.metadata_json, '$.delivery_suppressed').is_not(1),
        ((m.author == 'user') & (m.type == 'user')) | ((m.author == 'agent') & m.type.in_(['output', 'result', 'interim'])))
    mask = context_visibility.Membership(conn.connection.driver_connection)
    try:
        rows = conn.execute(stmt, {'ids': list({mid for _, mid in targets})})
        return {(r.session_id, r.id): dict(r._mapping) for r in rows
                if (r.session_id, r.id) in targets
                and not (r.unsent == 1 and r.author == 'user')
                and (gone or mask.message(r.session_id, r.id, r.context_seq))}
    finally:
        mask.close()


def _display(row, body, *, old=False):
    from storage.messages_service import _FIND_PROXY_IMG_RE, _strip_find_result_footer, normalize_transcript_text

    # Never substitute persisted display names: access to the referenced room can change.
    text = row['content_text'] or body.get('text') or ''
    # Places saved before the page's own words were counted are counted the old way (``_quoted``).
    shown = (normalize_transcript_text(text, {**body, 'references': []}, render_link_labels=True) if old
             else shown_words(_strip_find_result_footer(text, body), asks=row.get('author') == 'agent')).strip()
    attachments = body.get('attachments') or []
    if not shown and not attachments and _FIND_PROXY_IMG_RE.search(text):
        attachments = [{'kind': 'image'}]
    return shown, attachments


def source(conn, sid, mid, *, gone=False):
    """A message of this chat that can be pointed at, or None."""
    with _sources(conn, {(sid, mid)}, gone=gone) as sources:
        return sources.get((sid, mid))


def shown(row):
    """Its words as the page shows them."""
    return _display(row, json.loads(row['content_json'] or '{}'))[0]


def _fold(text):
    return ' '.join(text.split())


def request_key(value):
    if isinstance(value, dict) and isinstance(value.get('message_id'), str):
        selection = value.get('text')
        if selection is None or isinstance(selection, str):
            return value['message_id'], _fold(selection or '')
    return None


#: A mention is one word however it is spelled: ``@<agent:name>``, ``@<Name>`` and ``@name``, ``#<session>`` and ``#session``.
_MENTION = re.compile(r'(?<=[@#])<(?:(?:agent|bot|mail):)?([^<>\n]+)>')


_NAME = frozenset('abcdefghijklmnopqrstuvwxyz0123456789_-')


def _letters(text):
    """The letters of the words, and where each stands. The page knows an Agent by its name, not by how it was written."""
    at, found = 0, []
    for mention in (*_MENTION.finditer(text), None):
        found += [(text[i], i) for i in range(at, mention.start() if mention else len(text)) if text[i] not in ' |']
        if mention:
            found += [(name if (name := text[i].lower()) in _NAME else '-', i) for i in range(*mention.span(1))]
            at = mention.end()
    return ''.join(letter for letter, _ in found), [i for _, i in found]


def letters(words):
    """These words for comparing, however spaces, cells and mentions are written."""
    return _letters(_fold(words))[0]


def _place(text, selection):
    """Where exactly these words stand: (start, how many).

    What is no letter of a word may differ: between two cells or two lines of a list the browser hands over a tab,
    or nothing at all.
    """
    if not selection:
        return None
    start = text.find(selection)
    if start < 0:
        letters, places = _letters(text)
        bare = _letters(selection)[0].translate(_ALIKE)
        first = letters.translate(_ALIKE).find(bare) if bare else -1
        if first < 0:
            return None
        start, end = places[first], places[first + len(bare) - 1] + 1
        end = next((mention.end() for mention in _MENTION.finditer(text) if mention.start() < end <= mention.end()), end)
        selection = text[start:end]
    return [start, min(len(selection), 501)]


def places(text):
    """Where words stand in a shown text: asked with some, it tells each place in its order, (start, end). Letter by letter,
    as ``_place``; the text is gone through once."""
    text = _fold(text)
    letters, at = _letters(text)
    ends = {i: mention.end() for mention in _MENTION.finditer(text) for i in range(*mention.span(1))}

    def standing(words):
        bare, found = _letters(_fold(words))[0], []
        first = letters.find(bare) if bare else -1
        while first >= 0:
            last = at[first + len(bare) - 1]
            found.append((at[first], ends.get(last, last + 1)))
            first = letters.find(bare, first + 1)
        return found
    return standing


#: How much is told at most of what stands beside some words, to say which of several places is meant.
_BESIDE = 15


def which(text, start, end, nth, of):
    """Which of several places where the same words stand in a shown text, for the partner: `` (2nd of 2, after "…")``. The
    figure decides; what stands beside the words in their own line or row lets him check it: before them, or else after."""
    if of < 2:
        return ''
    words, at, before, behind = _fold(text)[start:end], 0, '', ''
    for line in filter(None, map(_fold, text.split('\n'))):
        if start <= at + len(line):
            # Up to the same words: just these must not be taken for one another.
            before = line[:start - at].rpartition(words)[2].rstrip(' |').lstrip(',;.，、；。 |')
            behind = line[end - at:].partition(words)[0].rstrip(' |').lstrip(',;.，、；。 |:：')
            break
        at += len(line) + 1
    side, beside = ('after', before) if any(map(str.isalnum, before)) else ('before', behind)
    if len(beside) > _BESIDE:
        # Cut from the far end, and no word in two.
        near = (lambda told: told[::-1]) if side == 'after' else str
        far = near(beside)
        cut, rest = far[:_BESIDE], far[_BESIDE]
        if rest.isalnum() and cut[-1].isascii() and cut[-1].isalnum() and ' ' in cut:
            cut = cut.rpartition(' ')[0]
        beside = near(cut.rstrip() + '…')
    n = nth + 1
    told = f"{n}{'th' if n % 100 in (11, 12, 13) else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')} of {of}"
    return f" ({told}, {side} \"{beside.replace(chr(34), chr(39))}\")" if any(map(str.isalnum, beside)) else f' ({told})'


def letter_named(value):
    """The id of the letter this quote is of, or None."""
    mid = (request_key(value) or ('', ''))[0]
    return mid[len(LETTER):] or None if mid.startswith(LETTER) else None


def capture(conn, sid, value, *, previous=None, letter=None):
    """False persists the negative outcome for idempotent retries. ``letter``: what the pages of letters found under the
    id that is named here (``vibe.mail_friends.quotable``), for whoever may read it. Nobody else's word for one counts."""
    if value is None:
        return None
    if uid := letter_named(value):
        return dict(message_id=LETTER + uid, author='letter', at=letter['at'], version=None, span=None, form=2,
                    letter=letter) if letter and letter['id'] == uid else False
    mid, selection = request_key(value) or ('', '')
    with _optional(conn), _sources(conn, {(sid, mid)}) as sources:
        row = sources.get((sid, mid))
        if not row:
            return False
        body = json.loads(row['content_json'] or '{}')
        text, attachments = _display(row, body)
        if not body.get('withdrawn') and (text or attachments):
            if row['author'] == 'agent' and body.get('revision'):
                # Sending a restored draft, or saving its text again, must not move
                # the selection onto a newer revision. Never accept a client version.
                with _optional(conn):
                    raw = conn.exec_driver_sql('''SELECT payload_json FROM runtime_records WHERE id=? AND
                        updated_at=coalesce(?,(SELECT composer_draft_updated_at FROM agent_sessions WHERE id=?))''',
                        ('draft-quote:' + sid, previous, sid)).scalar()
                    old = json.loads(raw) if raw else None
                    if old and old.get('message_id') == mid and old['version'] != body.get('revision'):
                        quoted = _render(conn, sid, old, row, None, True)
                        if (quoted.get('selection') or '') == selection:
                            return old
            version, span, _ = _found(conn, sid, row, body, selection)
            return dict(message_id=mid, author=row['author'], at=row['created_at'], version=version, span=span, form=2)
    return False


def pressed(conn, sid, mid, held=None):
    """A button he pressed quotes the message it stands on, whole, as he had it before him: in version ``held`` where the page
    says so. Every surface sends the message alone, so the quote is made here (owner, 2026-12-29)."""
    with _optional(conn), _sources(conn, {(sid, mid)}, apps=True) as sources:
        if row := sources.get((sid, mid)):
            row, body = _as_of(conn, sid, row, json.loads(row['content_json'] or '{}'), held) or (row, {'withdrawn': True})
            if not body.get('withdrawn') and any(_display(row, body)):
                return dict(message_id=mid, author=row['author'], at=row['created_at'], version=body.get('revision'), span=None, form=2)
    return None


#: How many of a Session's answers in a chat app are looked through for the one a button stands on.
_ANSWERS = 200


def pressed_in_app(conn, sid, app, app_message):
    """The same in a chat app. That names its own message, whose id was kept with ours when it went out (``carried_ids``)."""
    with _optional(conn):
        # One look for each kind keeps to the index by kind, and the unary plus out of the others: the writer's lock is held.
        answers = ' UNION ALL '.join(f'''SELECT * FROM (SELECT id, metadata_json FROM messages WHERE session_id=? AND type='{kind}'
            AND +platform=? AND +author='agent' ORDER BY created_at DESC LIMIT {_ANSWERS})''' for kind in ('result', 'output'))
        mid = conn.exec_driver_sql(f'''SELECT id FROM ({answers}) WHERE CASE WHEN json_valid(metadata_json) THEN
            EXISTS (SELECT 1 FROM json_each(metadata_json,'$.carried_ids') WHERE value=?) END LIMIT 1''', (sid, app, sid, app, app_message)).scalar()
        return pressed(conn, sid, mid) if mid else None
    return None


def _as_of(conn, sid, row, body, version):
    """The message as it stood in this version, (row, body). None where that is not kept."""
    if not version or body.get('revision') == version:
        return row, body
    saved = conn.exec_driver_sql('''SELECT display_json FROM message_revisions
        WHERE message_id=? AND revision=? AND author_session_id=?''', (row['id'], version, sid)).scalar()
    return (dict(row, content_text=None), json.loads(saved)) if saved else None


def _found(conn, sid, row, body, selection, held=None):
    """(version, span, its text) of these words: in the version he had before him where the page says which, else in what
    stands there now, else in an earlier one."""
    version = body.get('revision') if row['author'] == 'agent' else None
    if held and version and held < version and (then := _as_of(conn, sid, row, body, held)) and not then[1].get('withdrawn'):
        text = _display(*then)[0]
        if span := _place(_fold(text), selection):
            return held, span, text
    text = _display(row, body)[0]
    span = _place(_fold(text), selection)
    if version and selection and not span:
        version, span, text = _earlier(conn, sid, row, version, selection) or (version, None, text)
    return version, span, text


def targets(value):
    """(message, words, spelling, place, version) of each passage: as it stands between the marks, and as the message
    writes it where that differs. A mention is a name to him, and in the message it is whom it names. The place says which
    one he picked where the message has the same words more than once, as with an emoji on words, and the version which
    one he had before him."""
    if not isinstance(value, list):
        return []
    return [(each['message_id'], each['text'], source if isinstance(source := each.get('source'), str) and source.strip() else None,
             *(value if type(value := each.get(key)) is int and value >= least else None for key, least in (('nth', 0), ('revision', 1))))
            for each in value[:_MOST] if isinstance(each, dict)
            and isinstance(each.get('message_id'), str) and isinstance(each.get('text'), str) and each['text'].strip()]


def _read(words):
    """Words as they are read, for comparing: a name with or without its sign, a mark in either form."""
    return re.sub(r'[\s|@#]+', '', words).translate(_ALIKE)


def passages(conn, sid, text, value, context=None):
    """The passages of ``text`` that are certain: put in with 「引用」, unchanged there, and standing in their message.

    Every other one is his own text, and nothing is said about it: also where the words between his marks and those of
    the message are not the same but for names, as ``context``, who writes, is shown them. The same words from two
    messages are told apart by the order in which he put them in. Placed as on the page (``ui/src/lib/passages.ts``): the
    longest first, and none within another.
    """
    from core.mention_resolution import render_plain_mentions_in_conn

    found, taken, standing = [], [], {}
    wished = targets(value)
    with _optional(conn), _sources(conn, {(sid, mid) for mid, *_ in wished}) as rows:
        for mid, words, source, nth, held in sorted(wished, key=lambda one: -len(one[1])):
            row = rows.get((sid, mid))
            body = json.loads(row['content_json'] or '{}') if row else {'withdrawn': True}
            size, standing_there = len(words) + 2, sorted(at for before, after in _MARKS for at in _all(text, before + words + after))
            place = next(((at, at + size) for at in standing_there if all(at + size <= start or at >= stop for start, stop in taken)), None)
            if not place:
                continue
            taken.append(place)  # Also where nothing certain can be said of it: it is not another one's.
            if body.get('withdrawn') or source and _read(render_plain_mentions_in_conn(conn, source, authorization_context=context)) != _read(words):
                continue
            version, span, shown = _found(conn, sid, row, body, _fold(source or words), held)
            if span:
                told = {}
                if nth is not None and version == held:  # Counted in just these words of the message.
                    spots = (standing.get((mid, version)) or standing.setdefault((mid, version), places(shown)))(source or words)
                    if len(spots) > 1 and nth < len(spots):
                        start, end = spots[nth]
                        span, told = [start, min(end - start, 501)], dict(nth=nth)
                found.append(dict(place=place, message_id=mid, author=row['author'], at=row['created_at'],
                                  version=version, span=span, form=2, **told))
    return sorted(found, key=lambda each: each['place'])


def _all(text, words):
    at = text.find(words)
    while at >= 0:
        yield at
        at = text.find(words, at + 1)


def _earlier(conn, sid, row, version, selection):
    """The newest version before this one that has these words: he picked them while the partner changed the message.

    For a page that does not say which one it showed. Nothing before a withdrawal is looked at.
    """
    saved = conn.exec_driver_sql('''SELECT revision, display_json FROM message_revisions
        WHERE message_id=? AND author_session_id=? AND revision<? ORDER BY revision DESC LIMIT ?''', (row['id'], sid, version, _NEAR)).all()
    for number, raw in saved:
        body = json.loads(raw)
        if body.get('withdrawn'):
            break
        text = _display(dict(row, content_text=None), body)[0]
        if span := _place(_fold(text), selection):
            return number, span, text
    return None


def _cut(text):
    return text if len(text) <= 500 else text[:499] + '…'


def _quoted(conn, sid, ref, row):
    """The quoted words, whether a sentence was picked and whether they are all there is. None once taken back."""
    body = json.loads(row['content_json'] or '{}') if row else {'withdrawn': True}
    if body.get('withdrawn'):
        return None
    span = ref['span']
    if then := _as_of(conn, sid, row, body, ref['version']):
        row, body = then
    else:
        span = None
    shown, attachments = _display(row, body, old=bool(span) and ref.get('form') != 2)
    if span:
        start, size = span
        text = _fold(shown)[start:start + size]
    else:
        text = _fold(shown.split('\n', 1)[0])
    return text, attachments, bool(span), len(text) <= 500 and (bool(span) or text == _fold(shown))


def _render(conn, sid, ref, row, subject, editable):
    mid = ref['message_id']
    result = dict(message_id=mid, number=row.get('number') if row else None, author=ref['author'], at=ref['at'],
                  author_name=None, state='withdrawn')
    if not (quoted := _quoted(conn, sid, ref, row)):
        return result
    text, attachments, picked, whole = quoted
    if not text and attachments:
        item = attachments[0]
        if item.get('kind') == 'image':
            result['kind'] = 'image'
        else:
            result.update(kind='file', name=item.get('name'))
    if row['author'] == 'user' and row['author_id'] != f'remote:{subject}':
        result['author_name'] = row.get('sender_label')
    result.update(state='ok', text=_cut(text))
    if picked:
        result['picked'] = True
    if not whole:
        result['more'] = True
    if editable:
        result['selection'] = text if picked else None
    return result


def line(sid, quote):
    """What an Agent reads of a quote: ``> `` and the words, on one line, above those of the message.

    Where they are not the whole message, or there are none, its number says where the rest stands.
    """
    from core.bots import bot_handle_for_session_id

    if quote.get('kind') == 'letter':
        return '> [a letter]' if quote['state'] == 'ok' else '> [a letter that is no longer there]'
    where = f"{bot_handle_for_session_id(sid) or sid}/{quote['number']}" if quote.get('number') else None
    if quote['state'] == 'ok' and quote['text']:
        words = '> ' + quote['text']
        if not quote.get('more'):
            return words
        return words.removesuffix('…') + '…' + (f' [{where}]' if where else '')
    if quote['state'] != 'ok':
        what = 'a message taken back since'
    elif quote.get('kind') == 'image':
        what = 'a picture'
    else:
        what = f"the file {_fold(str(quote.get('name') or ''))}".strip()
    return f"> [{', '.join(filter(None, (what, where)))}]"


def named(conn, sid, content):
    """What the header of an input says after ``quotes``: the numbers in the order of the passages, one for each, or one
    alone when all come from the same message. Where that has the same words more than once, also which he quoted, as
    with an emoji on words. Of a whole message its first words. None when nothing is quoted."""
    from core.first_prompt import first_words

    content = content or {}
    whole, inside = content.get(KEY), content.get(PASSAGES) or []
    said = []
    with _optional(conn):
        if whole and whole.get('letter'):
            said.append(_letter_told(conn, whole))
        elif whole and not whole['span']:
            row, = project(conn, [{'session_id': sid, 'content': {KEY: whole}}])
            quote = row['quote']
            words = first_words(quote.get('text')) if quote['state'] == 'ok' else ''
            words += '…' if words and quote.get('more') and not words.endswith('…') else ''
            other = 'taken back since' if quote['state'] != 'ok' else f"a {'picture' if quote['kind'] == 'image' else 'file'}" if 'kind' in quote else ''
            said.append(' '.join(filter(None, (f"all of {quote['number'] or room_numbers.number_for(conn, sid, quote['message_id']) or quote['message_id']}",
                                               f'"{words}"' if words else other and f'({other})'))))
        with _sources(conn, {(sid, each['message_id']) for each in inside if 'nth' in each}) as rows:
            numbers = [f"{room_numbers.number_for(conn, sid, each['message_id']) or each['message_id']}"
                       f"{_which_of(conn, sid, each, rows.get((sid, each['message_id'])))}" for each in inside]
        said += numbers if len(set(numbers)) > 1 else numbers[:1]
    return ', '.join(said) or None


def _which_of(conn, sid, ref, row):
    """Which of the doubled words a passage is, read from the message itself. Nothing once that is taken back."""
    body = json.loads(row['content_json'] or '{}') if row and 'nth' in ref else {'withdrawn': True}
    then = None if body.get('withdrawn') else _as_of(conn, sid, row, body, ref['version'])
    if not then:
        return ''
    shown, (start, size), nth = _display(*then)[0], ref['span'], ref['nth']
    spots = places(shown)(_fold(shown)[start:start + size])
    return which(shown, *spots[nth], nth, len(spots)) if nth < len(spots) else ''


def heard(conn, sid, content):
    """The line above an input that quotes a message, from the server's own reference and never from a sender's."""
    from storage.agent_session_rows import bot_handle_for_session

    row, = project(conn, [{'session_id': sid, 'content': content}])
    return line(bot_handle_for_session(conn, sid) or sid, row['quote']) if 'quote' in row else None


def _answered(author, metadata):
    """The message a partner's word answers: it named it by its number. A client cannot claim one for a person's."""
    mid = metadata.get('answer_to') if author == 'agent' and isinstance(metadata, dict) else None
    return mid if isinstance(mid, str) else None


#: How far back a sentence quoted from another message than the answered one, or from an earlier version, is looked for.
_NEAR = 20
_FENCE = re.compile(r' {0,3}(`{3,}|~{3,})')


def _blocks(text):
    """The ``> `` lines at the left edge, outside of code: (first line, how many, the words folded)."""
    fence, block = None, None
    for at, line in enumerate(text.split('\n')):
        mark = _FENCE.match(line)
        if fence:
            if mark and mark[1].startswith(fence) and not line.strip(' `~'):
                fence = None
        elif line.startswith('>'):
            block = block or [at, 0, []]
            block[1] += 1
            block[2].append(line[1:])
            continue
        elif mark:
            fence = mark[1]
        if block:
            yield block[0], block[1], _fold(' '.join(block[2]))
            block = None
    if block:
        yield block[0], block[1], _fold(' '.join(block[2]))


def _stands_in(words, row):
    """Exactly these words, as they were written or as the page shows them. A row is read once for all of them."""
    if 'said' not in row:
        body = json.loads(row['content_json'] or '{}')
        row['said'] = () if body.get('withdrawn') else tuple(
            _fold(text) for text in (row['content_text'] or body.get('text') or '', _display(row, body)[0]))
    return any(words in said for said in row['said'])


def _sentences(conn, sid, answer, answered):
    """Which ``> `` lines of an answer are words of the person's, and of which message.

    They stand exactly in the message it answers, or in exactly one of his last before the answer: who wrote three
    times gets one answer, and it names one number. Anything else is ordinary Markdown: nothing is guessed.
    """
    text = answer.get('text')
    if not answered or answered['author'] != 'user' or '>' not in (text or ''):
        return []
    near, found = None, []
    for at, lines, words in _blocks(text):
        if not words:
            continue
        source = answered if _stands_in(words, answered) else None
        if not source:
            if near is None:
                ids = conn.exec_driver_sql('''SELECT id FROM messages WHERE session_id=? AND type='user' AND author='user'
                    AND created_at <= ? AND id != ? ORDER BY created_at DESC, id DESC LIMIT ?''',
                    (sid, answer['created_at'], answered['id'], _NEAR)).scalars().all()
                with _sources(conn, {(sid, mid) for mid in ids}) as sources:
                    near = list(sources.values())
            holders = [row for row in near if _stands_in(words, row)]
            source = holders[0] if len(holders) == 1 else None
        if source:
            found.append(dict(line=at, lines=lines, text=_cut(words), message_id=source['id']))
    return found


def project(conn, rows, context=None, *, editable=False):
    """Remove private fields before fallible reads. Resolve only within the parent chat."""
    pending, inside, of_letters = [], [], []
    for row in rows:
        content = row.get('content') or {}
        if isinstance(content, dict) and PASSAGES in content:
            row['content'] = content = dict(content)
            inside.append((row, content.pop(PASSAGES)))
        if isinstance(content, dict) and KEY in content:
            row['content'] = dict(content)
            ref = row['content'].pop(KEY)
            if ref is False:
                row['quote_dropped'] = True
            elif isinstance(ref, dict) and isinstance(ref.get('letter'), dict):
                of_letters.append((row, ref))
            elif isinstance(ref, dict) and isinstance(ref.get('message_id'), str):
                pending.append((row, ref, (row.get('session_id'), ref['message_id'])))
        elif mid := _answered(row.get('author'), row.get('metadata')):
            pending.append((row, None, (row.get('session_id'), mid)))
    if pending and conn is not None:
        with _optional(conn), _sources(conn, {key for _, _, key in pending}, apps=True) as sources:
            room_numbers.attach(conn, list(sources.values()))
            with _optional(conn):
                attach_sender_labels(conn, list(sources.values()))
            for row, ref, key in pending:
                with _optional(conn):
                    source = sources.get(key)
                    answers = ref is None
                    if answers:
                        if not source:
                            continue  # Nobody chose to show it, so its absence is not told either.
                        ref = dict(message_id=key[1], author=source['author'], at=source['created_at'], version=None, span=None)
                    row['quote'] = _render(conn, key[0], ref, source, getattr(context, 'subject', None), editable)
                    if answers:
                        row['quote']['answers'] = True
                        if sentences := _sentences(conn, key[0], row, source):
                            row['quote']['sentences'] = sentences
                    if context is not None:
                        _name(conn, row['quote'], context)
    if of_letters and conn is not None:
        _letters_shown(conn, of_letters, context)
    if inside and conn is not None:
        with _optional(conn), _sources(conn, {(row.get('session_id'), each['message_id'])
                                             for row, refs in inside for each in refs}) as sources:
            for row, refs in inside:
                row['passages'] = [found for each in refs if (source := sources.get((row.get('session_id'), each['message_id'])))
                                   and (found := _shown_place(conn, row['session_id'], row.get('text') or '', each, source))]
    return rows


def _letters_shown(conn, quotes, context):
    """A quoted letter as the list of letters has it now, for one who may open that list. Anybody else who reads the chat
    is told that a letter hangs there, and nothing of it."""
    for row, ref in quotes:
        row['quote'] = dict(message_id=ref['message_id'], number=None, author='letter', at=ref['at'], author_name=None, kind='letter',
                            state='withdrawn')
    with _optional(conn):
        from core.mail_list import quoted
        from vibe import mailboxes

        there = quoted(conn, [ref['letter'] for _, ref in quotes], context)
        may = mailboxes.can_read_letters(context)
        for row, ref in quotes:
            if letter := there.get(ref['letter']['id']):
                row['quote'].update(state='ok', **({'letter': letter} if may else {}))


def _letter_told(conn, ref):
    """What the partner hears of it: which one, and how to read it. Title and words of one it got are its writer's, and stay
    in the letter. An address stands here only where it is proven; what a mail merely calls itself is said when it is read."""
    from core.first_prompt import first_words
    from core.mail import _SUFFIX
    from core.mail_comes_down import way
    from core.mail_enclosed import beginning
    from core.mail_list import quoted
    from storage.models import mail_letters as letters, mail_numbers

    if ref['letter']['id'] not in quoted(conn, [ref['letter']]):
        return 'a letter that is no longer there'
    c = letters.c
    row = conn.execute(select(c.route, c.from_addr, c.to_addr, c.subject, func.substr(c.body, 1, 600).label('body'), c.enclosed, mail_numbers.c.number,
                              func.json_extract(c.outside, '$.proof').label('proof'), c.outside.is_not(None).label('ordinary')).select_from(letters).outerjoin(
        mail_numbers, mail_numbers.c.row_id == c.id).where(c.id == ref['letter']['id'])).one()
    mine, number = row.route == 'outgoing', row.number
    address = (row.to_addr if mine else row.from_addr).removesuffix(_SUFFIX)
    if row.ordinary and row.proof != 'domain' or len(address) > 80 or not re.fullmatch(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+", address):
        address = None
    which = '/'.join(str(each) for each in (address, number) if each)
    if mine:  # It can look this one up nowhere once it has forgotten it. These words are its own.
        words = first_words(row.subject or beginning(row.body, row.enclosed))
        up = way(conn, ref['letter']['id']).get('up')
        return ' '.join(filter(None, ('your letter', which, words and f'"{words}"', up and (
            '(not sent: `vibe outbox --all` says why)' if up.get('ended') else '(not sent yet: `vibe outbox` says how far its files are, and why if they stopped)'))))
    return ' '.join(filter(None, ('the letter', which, number and f'(`vibe inbox read {number}`)')))


def _shown_place(conn, sid, text, ref, row):
    """Where the page finds the passage: it counts in units of UTF-16. None when his text says something else there now.
    With it what the page said of it (``targets``), so that it can say it again when the message comes back into the box."""
    start, end = ref['place']
    if (text[start:start + 1], text[end - 1:end]) not in _MARKS:
        return None
    before, words = len(text[:start].encode('utf-16-le')) // 2, text[start + 1:end - 1]
    # Only names and marks are written otherwise there.
    written = _quoted(conn, sid, ref, row) if re.search('[@#「」『』“”‘’]', words) else None
    source = written[0] if written and written[0] != _fold(words) else None
    return dict(start=before, end=before + len(text[start:end].encode('utf-16-le')) // 2, message_id=ref['message_id'],
                **({'nth': ref['nth']} if 'nth' in ref else {}), **({'revision': ref['version']} if ref['version'] else {}),
                **({'source': source} if source else {}))


def _name(conn, quote, context):
    """What a person reads of a mention: the name it has for this reader. The words themselves keep whom it means."""
    from core.mention_resolution import render_plain_mentions_in_conn

    for each in (quote, *quote.get('sentences', ())):
        text = each.get('text')
        shown = render_plain_mentions_in_conn(conn, text, authorization_context=context) if text else text
        if shown != text:
            each['shown'] = shown


def saved(conn, pairs, context=None):
    """Search hits and buffered SSE frames must not replay stale quote text."""
    from storage.messages_service import _history_by_id, _parse_json_dict

    hits = {(sid, r.get('id')): r for sid, r in pairs}
    if hits:
        with _optional(conn), archive_reads.projection(conn, {sid for sid, _ in hits}, ids={mid for _, mid in hits}):
            m = _history_by_id().columns(*messages.c).subquery().c
            sources = conn.execute(select(m.session_id, m.id, m.author, m.created_at, m.content_text, m.content_json, m.metadata_json),
                                   {'ids': [mid for _, mid in hits]})
            refs = []
            for sid, mid, author, at, text, raw, meta in sources:
                if (sid, mid) not in hits:
                    continue
                content = _parse_json_dict(raw) if raw and (KEY in raw or PASSAGES in raw) else {}
                if private := {key: content[key] for key in (KEY, PASSAGES) if content.get(key)}:
                    refs.append({'session_id': sid, 'id': mid, 'text': text, 'content': private})
                elif meta and 'answer_to' in meta:
                    refs.append({'session_id': sid, 'id': mid, 'author': author, 'created_at': at, 'text': text,
                                 'metadata': _parse_json_dict(meta)})
            for entry in project(conn, refs, context):
                hits[entry['session_id'], entry['id']].update({key: entry[key] for key in ('quote', 'passages') if key in entry})


def save_draft(conn, sid, stamp, value, previous, inside=None, letter=None):
    """``inside``: which passages of the text he put in with 「引用」, kept as he sent them. They are looked up when it goes out."""
    key = 'draft-quote:' + sid
    with _optional(conn):
        if value is ...:
            conn.exec_driver_sql('UPDATE runtime_records SET updated_at=? WHERE id=? AND updated_at=?',
                                 (stamp, key, previous))
        elif ref := {**(capture(conn, sid, value, previous=previous, letter=letter) or {}),
                     **({'passages': kept} if (kept := [dict(message_id=mid, text=text,
                                                         **{key: said for key, said in (('source', source), ('nth', nth), ('revision', held)) if said is not None})
                                                    for mid, text, source, nth, held in targets(inside)]) else {})}:
            conn.exec_driver_sql('''INSERT INTO runtime_records(id,record_type,record_key,payload_json,created_at,updated_at)
                VALUES (?,'draft_quote',?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                payload_json=excluded.payload_json, updated_at=excluded.updated_at''',
                (key, sid, json.dumps(ref), stamp, stamp))
        else:
            conn.exec_driver_sql('DELETE FROM runtime_records WHERE id=?', (key,))


def draft(conn, sid, stamp, context):
    with _optional(conn):
        raw = stamp and conn.exec_driver_sql('SELECT payload_json FROM runtime_records WHERE id=? AND updated_at=?',
                                             ('draft-quote:' + sid, stamp)).scalar()
        if raw:
            ref = json.loads(raw)
            kept = {'passages': inside} if (inside := ref.pop('passages', None)) else {}
            row = {'session_id': sid, 'content': {KEY: ref} if ref else {}}
            project(conn, [row], context, editable=True)
            return {**kept, **({'quote': row['quote']} if 'quote' in row else {})}
    return {}
