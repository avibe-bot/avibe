"""Only an authenticated negative ledger receipt for this removal demotes its item."""
import pytest
from core import device_channel_contract as wire
from core.handlers import devices
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401
from tests.test_device_channel_schedule_flow import create, enrollment, started_flow, paired_store, retained_result  # noqa: F401
from vibe import ui_device_channel_routes as routes


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('code,reason,listed',[('item_not_found','item_not_managed',False),('alarm_cancel_failed','failed',True)])
def test_exact_v1_cancel_not_managed(started_flow, code,reason,listed):
    ctx,_,_,post = started_flow
    original = create(ctx)
    assert post(routes.RESULT_PATH,retained_result(post)).json()=={'device_channel': 1, 'state':'done'}
    cancel = devices.cancel_item(ctx,'alarm',original['id'])['request']
    claim, = post(routes.CLAIM_PATH,dict(wait_seconds=0,allow_create=False,exclude=[])).json()['requests']
    payload = {k:claim[k] for k in ('id','operation','generation','lease_token','item_id')}
    payload['receipt'] = dict(contract=1,state='failed',kind='alarm',operationId=original['id'],requestId=cancel['id'],
                              systemIdentifier=None,fireAt=None,timeZone=None,authorization='authorized',
                              error=dict(code=code,message='Private App detail'))
    assert post(routes.RESULT_PATH,{**payload,'lease_token':'x'*43}).status_code==409
    assert devices.list_items(ctx,'alarm')['items'][0]['id']==original['id']
    for _ in range(2):
        assert post(routes.RESULT_PATH,payload).json()=={'device_channel': 1, 'state':'failed'}
    shown = devices.show_request(ctx,cancel['id'])['request']
    assert wire.callback_facts(shown)==dict(id=cancel['id'],operation='alarm.cancel',state='failed',reason=reason)
    assert bool(devices.list_items(ctx,'alarm')['items']) is listed
    ensured = devices.create_request(ctx,'alarm.create',dict(title=original['title'],at=original['fire_at']))['request']
    assert ensured['id']==original['id'] and ensured['item_state']=='unknown'
    assert devices.show_request(ctx,original['id'])['request']['item_state']=='unknown'
    if not listed:
        from core.handlers.device_schedule_admission import run_with_output
        output = []
        def flushed(value):
            with paired_store().transaction(read_only=True) as private:
                row = private.execute('SELECT waiter,continuation FROM channel_requests WHERE id=?',(original['id'],)).fetchone()
                assert row['waiter'] and row['continuation']=='pending'
            output.append(value['request'])
        run_with_output(flushed, devices.create_request, ctx, 'alarm.create',
                        dict(title=original['title'],at=original['fire_at']), wait=2)
        assert output == [ensured]
        with paired_store().transaction(read_only=True) as private:
            assert tuple(private.execute('SELECT waiter,continuation FROM channel_requests WHERE id=?',
                         (original['id'],)).fetchone())==(None,'consumed')
    retry = devices.cancel_item(ctx,'alarm',original['id'])['request']
    if listed:
        assert retry['id']!=cancel['id']
    else:
        assert (retry['id'],retry['reason'])==(cancel['id'],'item_not_managed')
        assert post(routes.CLAIM_PATH,dict(wait_seconds=0,allow_create=True,exclude=[])).json()=={'device_channel': 1, 'requests':[]}
