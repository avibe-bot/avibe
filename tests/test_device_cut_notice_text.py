"""Product-approved bytes, including the distinction between literal ID and request id."""
from storage.device_cut_notice_text import TEXT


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


def test_approved_templates():
    assert {k: v.encode("utf-8") for k, v in TEXT.items()} == EXPECTED
    for kind in ("alarm", "reminder"):
        line = TEXT["schedule_remove_unissued_last_set"].format(kind=kind, id="ssr_example")
        assert "request ssr_example" in line and f"`vibe device {kind} cancel ID`" in line
