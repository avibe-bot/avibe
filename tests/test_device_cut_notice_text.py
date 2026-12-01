"""Product-approved bytes, including the distinction between literal ID and request id."""
import hashlib
import json
from pathlib import Path
import re
from string import Formatter

from storage.device_cut_notice_text import REASONS, render
from vibe import i18n


EXPECTED = {
    'schedule_create_unissued': b'An Avibe update ended request {id} before any phone received it, so it had no effect: no {kind} was set by it. If the user still wants it, create it again with `vibe device {kind} create`, after checking the time is still ahead.',
    'schedule_create_unconfirmed': b'An Avibe update ended request {id} before the phone confirmed it, so the {kind} may or may not be set there, and `vibe device {kind} list` will not show it. Ask the user to look in Clock or Reminders. Create it again only if it is not there, or if they accept a possible duplicate.',
    'schedule_remove_unissued_last_set': b'An Avibe update ended request {id} before any phone received it, so this removal did nothing; the {kind} was last confirmed set, which may be out of date. Run `vibe device {kind} list` and, if it is listed and the user still wants it gone, `vibe device {kind} cancel ID`. If it is not listed, it may still be in Clock or Reminders: Avibe cannot remove it there, so the user deletes it.',
    'schedule_remove_unissued': b'An Avibe update ended request {id} before any phone received it, so this removal did nothing; Avibe has no confirmed state for the {kind}. If the user still wants it gone, look in `vibe device {kind} list` and cancel it with `vibe device {kind} cancel ID`. If it is not listed, it may still be in Clock or Reminders: Avibe cannot remove it there, so the user deletes it.',
    'schedule_remove_unconfirmed': b'An Avibe update ended request {id} before the phone confirmed this removal, so the {kind} may still be there or may be gone. Run `vibe device {kind} list`: if it is listed and the user still wants it gone, cancel it again with `vibe device {kind} cancel ID`. If it is not listed, Avibe cannot tell; ask the user to look in Clock or Reminders and delete it there if it remains.',
    'health_ended_at_upgrade': b'An Avibe update ended Health request {id} before it finished, so Health may or may not be connected: an approval or an upload can have landed just before. Check `vibe device health status`, then repeat the connect (`vibe device health connect`) or the refresh (`vibe device health read --refresh`) only if it is still needed.',
    'health_previously_succeeded': b'Health request {id} had succeeded before an Avibe update; its answer was still owed to this conversation. This says nothing about the current connection or data: run `vibe device health status` for that.',
    'health_previously_failed': b'Health request {id} had failed before an Avibe update; its answer was still owed to this conversation. That is all this says: run `vibe device health status` for where Health stands, and ask again only if it is still needed.',
    'health_previously_expired': b'Health request {id} had expired (it was not completed in time) before an Avibe update; its answer was still owed to this conversation. That is all this says: run `vibe device health status` for where Health stands, and ask again only if it is still needed.',
    'health_previously_canceled': b'Health request {id} had been canceled before an Avibe update; its answer was still owed to this conversation. That is all this says: run `vibe device health status` for where Health stands, and ask again only if it is still needed.',
}


def catalog(language):
    path = Path(i18n.__file__).with_name(language + '.json')
    value = json.loads(path.read_bytes())['mobile']['cutoverNotice']
    return {k:v for k,v in value.items() if k != 'labels'}


def test_approved_templates():
    en = catalog('en')
    assert {key:text.encode('utf-8') for key,text in en.items()} == EXPECTED
    assert REASONS == EXPECTED.keys()
    for key, text in en.items():
        for kind in ('alarm','reminder') if key.startswith('schedule_') else ('health',):
            assert render(key,kind,'req_example','en') == text.format(kind=kind,id='req_example')


def test_chinese_notice_templates_and_commands():
    zh = catalog('zh')
    assert zh.keys() == EXPECTED.keys()
    # Pin the independently approved UTF-8 copy, including punctuation, not its JSON layout.
    canonical = json.dumps(zh,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode('utf-8')
    assert hashlib.sha256(canonical).hexdigest() == '38a27aadfd2ab82bbe08419d65f0b1cc6203d51d1d8384c22bbf3b83326162aa'
    commands = re.compile(r'`([^`]+)`')
    for key,text in zh.items():
        schedule = key.startswith('schedule_')
        fields = {field for _,field,_,_ in Formatter().parse(text) if field is not None}
        assert fields == ({'kind','label','id'} if schedule else {'id'})
        assert commands.findall(text) == commands.findall(EXPECTED[key].decode('utf-8'))
        assert '{kind}' not in commands.sub('',text)
        for kind,label in (('alarm','闹钟'),('reminder','提醒')) if schedule else (('health',None),):
            values = {'kind':kind,'label':label,'id':'req_example'} if schedule else {'id':'req_example'}
            assert render(key,kind,'req_example','zh') == text.format(**values)
