import asyncio
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import okx_ad_worker as worker
ORIGINAL_BASELINE = worker.replacement.baseline
from app.models import OKXSlot, OKXAuditLog, OKXPricePreferences, OKXPricingSwitch, OKXManualCost


@pytest.fixture
def db():
    engine = create_engine('sqlite://')
    from app.pricing_recheck import PricingRecheck
    PricingRecheck.__table__.create(engine)
    from app.nickname_target import NicknameTarget, NicknamePriceBound
    from app.nickname_offers import OfferSelection, OfferPicker, OfferNotice
    for model in (OfferSelection, OfferPicker, OfferNotice): model.__table__.create(engine)
    NicknameTarget.__table__.create(engine)
    NicknamePriceBound.__table__.create(engine)
    worker.replacement.OKXReplacementIntent.__table__.create(engine)
    worker.OKXPricingInterruption.__table__.create(engine)
    for table in (OKXSlot.__table__, OKXAuditLog.__table__, OKXPricePreferences.__table__, OKXPricingSwitch.__table__, OKXManualCost.__table__, worker.OKXAdPriceAttempt.__table__, worker.OKXAutoLimits.__table__, worker.OKXPendingLimits.__table__, worker.OKXPendingSellQuantity.__table__, *(t.__table__ for t in (worker.buy_budget.OKXBuyBudget, worker.buy_budget.OKXBuyBudgetAd, worker.buy_budget.OKXBuyBudgetOrder, worker.buy_budget.OKXPendingBuyBudget))): table.create(engine)
    with Session(engine) as session: yield session
    engine.dispose()


@pytest.fixture
def setup(monkeypatch, db):
    monkeypatch.setattr(worker.replacement, 'baseline', AsyncMock(side_effect=lambda client, slot: [slot.adv_id]))
    monkeypatch.setattr(worker.buy_budget, 'read_buy_quantum', AsyncMock(return_value=Decimal('.01')))
    monkeypatch.setattr(worker.buy_budget, 'read_order_page', AsyncMock(return_value=[]))
    monkeypatch.setattr(worker.settings, 'okx_ad_pricing_enabled', True)
    monkeypatch.setattr(worker.settings, 'database_schema', 'public')
    monkeypatch.setattr(worker.settings, 'discord_webhook_pricing_alerts', 'test')
    monkeypatch.setattr(worker, 'valid_webhook', lambda _: True)
    monkeypatch.setattr(worker, 'send_discord_message', AsyncMock(return_value=True))
    monkeypatch.setattr(worker, 'read_last_buy_cost', AsyncMock(return_value={'unit_price':'26050', 'order_id':'9'}))
    from app.okx_cost import save_cost
    save_cost(db,Decimal('26050'),'test')
    slot = OKXSlot(side='SELL', slot_number=1, auto_enabled=True, adv_id='123')
    db.add(slot); db.commit()
    return slot


def ad(code='123', price='26080', hidden=False, side='sell'):
    return dict(adId=code, side=side, type='limit', status='new', isHidden=hidden, unitPrice=price,
        availableAmount='1000',completedOrderCryptoAmount='0',completedOrderFiatAmount='0',onHoldAmount='0',minOrderSize='1000000',maxOrderSize=str(1000*int(price)-1))


def plan(action='UPDATE_PRICE', price='26070'):
    return dict(action=action, proposed_price=price, cost_basis='26050', minimum_sell_price='26060', reason='test')


def run(db): asyncio.run(worker.process_ad_pricing(db, None))


@pytest.mark.parametrize('cause',['timeout','absent','duplicate','incomplete'])
def test_baseline_failure_stops_before_any_price_post(db,setup,monkeypatch,cause):
    monkeypatch.setattr(worker.replacement,'baseline',ORIGINAL_BASELINE)
    batch=[{'adId':'123'}]
    if cause=='absent':batch=[]
    if cause=='duplicate':batch*=2
    if cause=='incomplete':batch=[{'adId':str(i)} for i in range(100)]
    listing=AsyncMock(side_effect=TimeoutError()) if cause=='timeout' else AsyncMock(return_value=(batch,False))
    monkeypatch.setattr(worker.replacement,'owned_list',listing)
    monkeypatch.setattr(worker,'read_ad',AsyncMock(return_value=ad()))
    monkeypatch.setattr(worker,'read_rank_plan',AsyncMock(return_value=plan()))
    write=AsyncMock();monkeypatch.setattr(worker,'request',write)
    run(db)
    write.assert_not_awaited()
    assert db.get(worker.OKXAdPriceAttempt,setup.id).state=='IDLE'


@pytest.mark.parametrize('autoflush',[False,True])
@pytest.mark.parametrize('background',[False,True])
def test_accepted_replacement_lost_as_504_is_recoverable_from_persisted_prewrite_evidence(db,setup,monkeypatch,autoflush,background):
    db.autoflush=autoflush
    from datetime import datetime,timezone,timedelta
    from app import okx_slot_recovery as recovery
    from app.okx_release import OKXRequestError
    monkeypatch.setattr(worker.replacement,'baseline',ORIGINAL_BASELINE)
    monkeypatch.setattr(worker.replacement,'owned_list',AsyncMock(return_value=([{'adId':'123'}],False)))
    monkeypatch.setattr(worker,'read_ad',AsyncMock(return_value=ad()))
    monkeypatch.setattr(worker,'read_rank_plan',AsyncMock(return_value=plan()))
    proof_at_post=[]
    async def lost_reply(*args):
        proof_at_post.append(worker.replacement.snapshot(db,setup.id))
        assert proof_at_post[-1] is not None
        assert db.get(worker.OKXPendingSellQuantity,setup.id).quantity==1000
        raise OKXRequestError('OKX HTTP 504; phản hồi không phải JSON.')
    write=AsyncMock(side_effect=lost_reply);monkeypatch.setattr(worker,'request',write)
    run(db);db.expire_all()
    attempt=db.get(worker.OKXAdPriceAttempt,setup.id)
    assert attempt.state=='UNKNOWN' and attempt.result_ad_id is None
    candidate={**ad('456','26070'),'isOwner':True,'cryptoCurrency':'USDT','fiatCurrency':'VND',
        'createdTimestamp':int(datetime.fromisoformat(worker.replacement.stamp(attempt.last_action_at)).timestamp()*1000+1000)}
    async def read(client,code):
        if code=='123':raise OKXRequestError('OKX HTTP 400; mã API: 55651.')
        return candidate
    monkeypatch.setattr(worker.replacement,'read_ad',AsyncMock(side_effect=read))
    monkeypatch.setattr(worker.replacement,'owned_list',AsyncMock(return_value=([{'adId':'456'}],False)))
    class Later(datetime):
        @classmethod
        def now(cls,tz=None):return datetime.now(tz)+timedelta(seconds=121)
    monkeypatch.setattr(recovery,'datetime',Later)
    if background:
        monkeypatch.setattr(worker,'datetime',Later)
        run(db)
    else:
        result=asyncio.run(recovery.recover_slot(db,'owner','SELL',1))
        assert 'sau lỗi 504' in result
    assert setup.adv_id=='456'
    assert attempt.state=='IDLE' and setup.auto_enabled is background
    assert worker.replacement.snapshot(db,setup.id)==proof_at_post[0]
    assert write.await_count==1  # Recovery must never send another price edit.


def test_controlled_evidence_error_is_specific_without_exposing_arbitrary_api_text():
    message='Thiếu hồ sơ ngân sách mua trước khi gửi; chưa đổi giá.'
    assert worker.safe_failure(worker.replacement.ReplacementEvidenceError(message))==message
    assert 'private-secret' not in worker.safe_failure(ValueError('private-secret'))


def test_verified_unchanged_price_clears_resolved_idle_error_without_a_write(db,setup,monkeypatch):
    attempt=worker.OKXAdPriceAttempt(slot_id=setup.id,state='IDLE',reason='Old pre-send error',notified_key='old')
    db.add(attempt);db.commit()
    monkeypatch.setattr(worker,'read_ad',AsyncMock(return_value=ad()))
    monkeypatch.setattr(worker,'read_rank_plan',AsyncMock(return_value=plan(price='26080')))
    write=AsyncMock();monkeypatch.setattr(worker,'request',write)
    run(db)
    assert attempt.state=='IDLE' and attempt.reason is None and attempt.notified_key is None
    assert setup.adv_id=='123' and setup.auto_enabled
    write.assert_not_awaited()


@pytest.mark.parametrize('guard', ['disabled', 'friend', 'missing_hook'])
def test_disabled_or_wrong_account_never_calls_exchange(db, setup, monkeypatch, guard):
    if guard == 'disabled': monkeypatch.setattr(worker.settings, 'okx_ad_pricing_enabled', False)
    if guard == 'friend': monkeypatch.setattr(worker.settings, 'database_schema', 'kayhap')
    if guard == 'missing_hook': monkeypatch.setattr(worker, 'valid_webhook', lambda _: False)
    reader=AsyncMock(); monkeypatch.setattr(worker,'read_ad',reader)
    run(db); reader.assert_not_awaited()


def test_replacement_id_verified_and_saved(db, setup, monkeypatch):
    monkeypatch.setattr(worker,'read_ad',AsyncMock(side_effect=[ad(),ad(),ad('456','26070')]))
    monkeypatch.setattr(worker,'read_rank_plan',AsyncMock(return_value=plan()))
    write=AsyncMock(return_value={'oldAdId':'123','newAdId':'456'}); monkeypatch.setattr(worker,'request',write)
    run(db)
    assert setup.adv_id=='456' and setup.current_price==Decimal('26070')
    assert db.get(worker.OKXAdPriceAttempt,setup.id).state=='IDLE'
    assert write.call_args.args[3]=={'adId':'123','unitPrice':'26070','minOrderLimit':'1000000','maxOrderLimit':'26069999','cryptoAmount':'1000'}


@pytest.mark.parametrize('wrong_quantity',[False,True])
def test_sell_replacement_excludes_old_held_and_completed_stock(db,setup,monkeypatch,wrong_quantity):
    old=ad();old.update(availableAmount='2000',completedOrderCryptoAmount='1000',onHoldAmount='500')
    final=ad('456','26070');final.update(availableAmount='1900' if wrong_quantity else '2000',maxOrderSize='52139999')
    monkeypatch.setattr(worker,'read_ad',AsyncMock(side_effect=[old,old,final]))
    monkeypatch.setattr(worker,'read_rank_plan',AsyncMock(return_value=plan()))
    write=AsyncMock(return_value={'oldAdId':'123','newAdId':'456'});monkeypatch.setattr(worker,'request',write)
    run(db)
    assert write.call_args.args[3]['cryptoAmount']=='2000'
    assert write.call_args.args[3]['maxOrderLimit']=='52139999'
    attempt=db.get(worker.OKXAdPriceAttempt,setup.id)
    if wrong_quantity:
        assert attempt.state=='CONFIRMING' and setup.adv_id=='123'
        assert db.get(worker.OKXPendingSellQuantity,setup.id).quantity==2000
    else:
        assert attempt.state=='IDLE' and setup.adv_id=='456'
        assert db.get(worker.OKXPendingSellQuantity,setup.id) is None


@pytest.mark.parametrize('field,value',[('availableAmount','900'),('onHoldAmount','100'),('isHidden',True),('minOrderSize','2000000'),('unitPrice','26079')])
def test_sell_changes_during_planning_abandon_before_write(db,setup,monkeypatch,field,value):
    changed=ad();changed[field]=value
    monkeypatch.setattr(worker,'read_ad',AsyncMock(side_effect=[ad(),changed]))
    monkeypatch.setattr(worker,'read_rank_plan',AsyncMock(return_value=plan()))
    write=AsyncMock();monkeypatch.setattr(worker,'request',write)
    run(db)
    write.assert_not_awaited()
    assert db.get(worker.OKXAdPriceAttempt,setup.id).state=='IDLE'
    assert db.get(worker.OKXPendingLimits,setup.id) is None


def test_sell_config_changed_during_final_read_abandons_before_write(db,setup,monkeypatch):
    calls=0
    async def read(*args):
        nonlocal calls
        calls+=1
        if calls==2:
            db.add(worker.OKXAutoLimits(slot_id=setup.id,ad_id='123',minimum=2000000,maximum=26000000));db.commit()
        return ad()
    monkeypatch.setattr(worker,'read_ad',read)
    monkeypatch.setattr(worker,'read_rank_plan',AsyncMock(return_value=plan()))
    write=AsyncMock();monkeypatch.setattr(worker,'request',write)
    run(db);write.assert_not_awaited()
    assert db.get(worker.OKXAdPriceAttempt,setup.id).state=='IDLE'


def test_visibility_lock_appearing_during_final_read_does_not_create_unknown_write(db,setup,monkeypatch):
    monkeypatch.setattr(worker,'read_ad',AsyncMock(return_value=ad()))
    monkeypatch.setattr(worker,'read_rank_plan',AsyncMock(return_value=plan()))
    calls=0
    def guard(*args,**kwargs):
        nonlocal calls
        calls+=1
        if calls==2:raise ValueError('Visibility pending')
    from app import ad_visibility
    monkeypatch.setattr(ad_visibility,'assert_clear',guard)
    write=AsyncMock();monkeypatch.setattr(worker,'request',write)
    run(db);write.assert_not_awaited()
    assert db.get(worker.OKXAdPriceAttempt,setup.id).state=='IDLE'


def test_hide_then_resume_only_bot_paused_ad(db, setup, monkeypatch):
    reader=AsyncMock(side_effect=[ad(),ad(),ad(hidden=True),ad(hidden=True),ad(hidden=True),ad('456','26070')])
    monkeypatch.setattr(worker,'read_ad',reader)
    rank=AsyncMock(side_effect=[plan('HIDE_AD','26059'),plan()]); monkeypatch.setattr(worker,'read_rank_plan',rank)
    write=AsyncMock(side_effect=[{'adId':'123'},{'oldAdId':'123','newAdId':'456'}]); monkeypatch.setattr(worker,'request',write)
    run(db)
    attempt=db.get(worker.OKXAdPriceAttempt,setup.id)
    assert attempt.paused_by_floor is True
    attempt.last_action_at=None; db.commit(); run(db)
    assert attempt.paused_by_floor is False
    assert write.call_args.args[3]['online']=='true'


def test_manually_hidden_ad_stays_hidden(db, setup, monkeypatch):
    monkeypatch.setattr(worker,'read_ad',AsyncMock(side_effect=[ad(hidden=True),ad(hidden=True),ad('456','26070',True)]))
    monkeypatch.setattr(worker,'read_rank_plan',AsyncMock(return_value=plan()))
    write=AsyncMock(return_value={'oldAdId':'123','newAdId':'456'}); monkeypatch.setattr(worker,'request',write)
    run(db); assert 'online' not in write.call_args.args[3]


def test_timeout_never_resubmits_after_restart(db, setup, monkeypatch):
    monkeypatch.setattr(worker,'read_ad',AsyncMock(return_value=ad()))
    monkeypatch.setattr(worker,'read_rank_plan',AsyncMock(return_value=plan()))
    write=AsyncMock(side_effect=TimeoutError()); monkeypatch.setattr(worker,'request',write)
    run(db); run(db)
    assert write.await_count==1 and db.get(worker.OKXAdPriceAttempt,setup.id).state=='UNKNOWN'


def test_okx_error_keeps_one_detailed_alert_after_poll_and_restart(db, setup, monkeypatch):
    from app.okx_release import OKXRequestError
    monkeypatch.setattr(worker,'read_ad',AsyncMock(return_value=ad()))
    monkeypatch.setattr(worker,'read_rank_plan',AsyncMock(return_value=plan()))
    write=AsyncMock(side_effect=OKXRequestError('OKX HTTP 400; mã API: 55723.'))
    monkeypatch.setattr(worker,'request',write)
    run(db)
    db.expire_all()
    run(db); run(db)
    assert write.await_count==1
    worker.send_discord_message.assert_not_awaited()  # Allow automatic reconciliation first.
    assert db.get(worker.OKXAdPriceAttempt,setup.id).state=='UNKNOWN'


def test_crash_without_diagnostic_sends_only_one_unknown_notice(db, setup, monkeypatch):
    db.add(worker.OKXAdPriceAttempt(slot_id=setup.id,state='UNKNOWN',old_ad_id='123'))
    db.commit()
    write=AsyncMock(); monkeypatch.setattr(worker,'request',write)
    run(db); db.expire_all(); run(db)
    write.assert_not_awaited()
    worker.send_discord_message.assert_awaited_once()


def test_manual_slot_change_does_not_get_overwritten(db, setup, monkeypatch):
    attempt=worker.OKXAdPriceAttempt(slot_id=setup.id,state='CONFIRMING',old_ad_id='999',result_ad_id='456',price=26070,hidden=False)
    db.add(attempt); db.commit()
    reader=AsyncMock(); monkeypatch.setattr(worker,'read_ad',reader)
    run(db); assert setup.adv_id=='123'; reader.assert_not_awaited()


def test_cost_failure_never_hides_or_writes(db, setup, monkeypatch):
    db.get(OKXManualCost,1).enabled=False;db.commit()
    monkeypatch.setattr(worker,'read_ad',AsyncMock(return_value=ad()))
    monkeypatch.setattr(worker,'read_last_buy_cost',AsyncMock(side_effect=ValueError('private payload')))
    write=AsyncMock(); monkeypatch.setattr(worker,'request',write)
    run(db); write.assert_not_awaited()
    worker.send_discord_message.assert_not_awaited()
    assert 'private payload' not in db.get(worker.OKXAdPriceAttempt,setup.id).reason


def test_new_slot_ad_does_not_inherit_resume_permission(db, setup, monkeypatch):
    attempt=worker.OKXAdPriceAttempt(slot_id=setup.id,state='IDLE',old_ad_id='999',result_ad_id='999',paused_by_floor=True)
    db.add(attempt); db.commit()
    monkeypatch.setattr(worker,'read_ad',AsyncMock(side_effect=[ad(hidden=True),ad(hidden=True),ad('456','26070',True)]))
    monkeypatch.setattr(worker,'read_rank_plan',AsyncMock(return_value=plan()))
    write=AsyncMock(return_value={'oldAdId':'123','newAdId':'456'}); monkeypatch.setattr(worker,'request',write)
    run(db); assert 'online' not in write.call_args.args[3]


def test_replacement_collision_does_not_overwrite(db, setup, monkeypatch):
    db.add(OKXSlot(side='BUY',slot_number=1,auto_enabled=True,adv_id='456'))
    attempt=worker.OKXAdPriceAttempt(slot_id=setup.id,state='CONFIRMING',old_ad_id='123',result_ad_id='456',price=26070,hidden=False)
    db.add(attempt); db.commit()
    monkeypatch.setattr(worker,'read_ad',AsyncMock(return_value=ad('456','26070')))
    assert asyncio.run(worker.confirm(db,None,attempt,setup)) is False
    assert setup.adv_id=='123'


def test_worker_uses_persisted_side_rank(db,setup,monkeypatch):
    from app.okx_price_controls import save_ranks
    save_ranks(db,{'sell_rank':6})
    monkeypatch.setattr(worker,'read_ad',AsyncMock(side_effect=[ad(),ad(),ad('456','26070')]))
    source=AsyncMock(return_value=plan());monkeypatch.setattr(worker,'read_rank_plan',source)
    monkeypatch.setattr(worker,'request',AsyncMock(return_value={'oldAdId':'123','newAdId':'456'}))
    run(db);assert source.call_args.kwargs['target_rank']==6


def test_rank_changed_while_reading_cancels_stale_write(db,setup,monkeypatch):
    from app.okx_price_controls import save_ranks
    async def changed(*args,**kwargs):
        save_ranks(db,{'sell_rank':7})
        return plan()
    monkeypatch.setattr(worker,'read_ad',AsyncMock(return_value=ad()))
    monkeypatch.setattr(worker,'read_rank_plan',changed)
    write=AsyncMock();monkeypatch.setattr(worker,'request',write)
    run(db);write.assert_not_awaited()


def test_worker_uses_manual_cost_instead_of_okx_history(db,setup,monkeypatch):
    from app.okx_cost import save_cost
    save_cost(db,Decimal('26050'),'test')
    reader=AsyncMock(side_effect=AssertionError('must not read OKX cost'))
    monkeypatch.setattr(worker,'read_last_buy_cost',reader)
    monkeypatch.setattr(worker,'read_ad',AsyncMock(side_effect=[ad(),ad(),ad('456','26070')]))
    source=AsyncMock(return_value=plan());monkeypatch.setattr(worker,'read_rank_plan',source)
    monkeypatch.setattr(worker,'request',AsyncMock(return_value={'oldAdId':'123','newAdId':'456'}))
    run(db)
    assert source.call_args.args[2]==Decimal('26050')
    reader.assert_not_awaited()


def test_cost_change_during_plan_blocks_old_floor_write(db,setup,monkeypatch):
    from app.okx_cost import save_cost
    save_cost(db,Decimal('26050'),'test')
    monkeypatch.setattr(worker,'read_ad',AsyncMock(return_value=ad()))
    async def changed(*args,**kwargs):
        save_cost(db,Decimal('27000'),'test')
        return plan()
    monkeypatch.setattr(worker,'read_rank_plan',changed)
    write=AsyncMock();monkeypatch.setattr(worker,'request',write)
    run(db)
    write.assert_not_awaited()
    assert db.get(worker.OKXAdPriceAttempt,setup.id).state=='IDLE'


def test_thirty_second_write_interval_keeps_five_second_scans(db,setup,monkeypatch):
    from datetime import datetime,timedelta,timezone
    monkeypatch.setattr(worker.settings,'okx_ad_pricing_seconds',5)
    attempt=worker.OKXAdPriceAttempt(slot_id=setup.id,state='IDLE',last_action_at=datetime.now(timezone.utc)-timedelta(seconds=6))
    db.add(attempt);db.commit()
    monkeypatch.setattr(worker,'read_ad',AsyncMock(return_value=ad()))
    monkeypatch.setattr(worker,'read_rank_plan',AsyncMock(return_value=plan()))
    write=AsyncMock(return_value={'oldAdId':'123','newAdId':'456'});monkeypatch.setattr(worker,'request',write)
    run(db)
    write.assert_not_awaited()
    attempt.last_action_at=datetime.now(timezone.utc)-timedelta(seconds=31)
    db.commit()
    monkeypatch.setattr(worker,'read_ad',AsyncMock(side_effect=[ad(),ad(),ad('456','26070')]))
    run(db)
    assert write.await_count==1
    assert setup.adv_id=='456'


def test_recent_other_slot_blocks_price_update_after_restart(db,setup,monkeypatch):
    from datetime import datetime,timedelta,timezone
    other=OKXSlot(side='BUY',slot_number=1,auto_enabled=False,adv_id='789')
    db.add(other);db.commit()
    db.add(worker.OKXAdPriceAttempt(slot_id=other.id,state='UNKNOWN',
        last_action_at=datetime.now(timezone.utc)-timedelta(seconds=15)))
    db.commit();db.expire_all()
    monkeypatch.setattr(worker.settings,'okx_ad_min_update_seconds',1)
    monkeypatch.setattr(worker,'read_ad',AsyncMock(return_value=ad()))
    monkeypatch.setattr(worker,'read_rank_plan',AsyncMock(return_value=plan()))
    write=AsyncMock();monkeypatch.setattr(worker,'request',write)
    run(db)
    write.assert_not_awaited()
    assert db.get(worker.OKXAdPriceAttempt,other.id).state=='UNKNOWN'


def test_protective_hide_not_delayed_by_other_slot_price_update(db,setup,monkeypatch):
    from datetime import datetime,timezone
    other=OKXSlot(side='BUY',slot_number=1,auto_enabled=False,adv_id='789')
    db.add(other);db.commit()
    db.add(worker.OKXAdPriceAttempt(slot_id=other.id,state='IDLE',last_action_at=datetime.now(timezone.utc)))
    db.commit()
    monkeypatch.setattr(worker,'read_ad',AsyncMock(side_effect=[ad(),ad(),ad(hidden=True)]))
    monkeypatch.setattr(worker,'read_rank_plan',AsyncMock(return_value=plan('HIDE_AD','26059')))
    write=AsyncMock(return_value={'adId':'123'});monkeypatch.setattr(worker,'request',write)
    run(db)
    write.assert_awaited_once()
    assert write.call_args.args[2]=='/api/v5/p2p/ad/update-active-status'


def test_five_second_cooldown_blocks_immediate_second_write(db,setup,monkeypatch):
    from datetime import datetime,timezone
    monkeypatch.setattr(worker.settings,'okx_ad_pricing_seconds',5)
    attempt=worker.OKXAdPriceAttempt(slot_id=setup.id,state='IDLE',last_action_at=datetime.now(timezone.utc))
    db.add(attempt);db.commit()
    monkeypatch.setattr(worker,'read_ad',AsyncMock(return_value=ad()))
    monkeypatch.setattr(worker,'read_rank_plan',AsyncMock(return_value=plan()))
    write=AsyncMock();monkeypatch.setattr(worker,'request',write)
    run(db)
    write.assert_not_awaited()


def test_worker_waits_five_seconds_not_sixty(monkeypatch):
    from contextlib import nullcontext
    monkeypatch.setattr(worker.settings,'okx_ad_pricing_seconds',5)
    monkeypatch.setattr(worker,'SessionLocal',lambda:nullcontext(None))
    client=AsyncMock()
    monkeypatch.setattr(worker.httpx,'AsyncClient',lambda **kw:client)
    process=AsyncMock();monkeypatch.setattr(worker,'process_ad_pricing',process)
    delays=[]
    async def stop_after_first_cycle(delay):
        delays.append(delay)
        raise asyncio.CancelledError()
    monkeypatch.setattr(worker.asyncio,'sleep',stop_after_first_cycle)
    with pytest.raises(asyncio.CancelledError):asyncio.run(worker.pricing_loop())
    assert len(delays)==1 and 4<=delays[0]<=5
    process.assert_awaited_once()


def test_auto_sends_limits_caps_sell_capacity_and_verifies(db, setup, monkeypatch):
    db.add(worker.OKXAutoLimits(slot_id=setup.id,ad_id='123',minimum=20000000,maximum=196444319)); db.commit()
    original=ad(price='27586'); original.update(availableAmount='7121.16',minOrderSize='20000000',maxOrderSize='196444319')
    final=ad('456','26400'); final.update(minOrderSize='20000000',maxOrderSize='187998623',availableAmount='7121.16')
    monkeypatch.setattr(worker,'read_ad',AsyncMock(side_effect=[original,original,final]))
    monkeypatch.setattr(worker,'read_rank_plan',AsyncMock(return_value=plan(price='26400')))
    write=AsyncMock(return_value={'oldAdId':'123','newAdId':'456'});monkeypatch.setattr(worker,'request',write)
    run(db)
    assert write.call_args.args[3]=={'adId':'123','unitPrice':'26400','minOrderLimit':'20000000','maxOrderLimit':'187998623','cryptoAmount':'7121.16'}
    assert db.get(worker.OKXAdPriceAttempt,setup.id).state=='IDLE'
    assert setup.max_amount==187998623
    assert db.get(worker.OKXAutoLimits,setup.id).maximum==196444319
    assert db.get(worker.OKXAutoLimits,setup.id).ad_id=='456'


@pytest.mark.parametrize('same_price',[False,True])
def test_buy_ignores_legacy_limits_and_preserves_budget(db,setup,monkeypatch,same_price):
    setup.side='BUY'
    db.add(worker.OKXAutoLimits(slot_id=setup.id,ad_id='123',minimum=20000000,maximum=180000000));db.commit()
    original=ad(side='buy',price='26070' if same_price else '26080')
    original.update(minOrderSize='1000000',maxOrderSize='5000000')
    final=ad('456','26070',side='buy');final.update(availableAmount='191.80',minOrderSize='1000000',maxOrderSize='5000000')
    monkeypatch.setattr(worker,'read_ad',AsyncMock(side_effect=[original,original,final]))
    monkeypatch.setattr(worker,'read_rank_plan',AsyncMock(return_value=plan()))
    write=AsyncMock(return_value={'oldAdId':'123','newAdId':'456'});monkeypatch.setattr(worker,'request',write)
    run(db)
    assert write.call_args.args[3]=={'adId':'123','unitPrice':'26070','cryptoAmount':'191.80','minOrderLimit':'1000000','maxOrderLimit':'5000000'}
    assert db.get(worker.OKXAdPriceAttempt,setup.id).state=='IDLE'
    assert db.get(worker.OKXPendingLimits,setup.id) is None


@pytest.mark.parametrize('capacity,final_max',[('1','180000000'),('7121.16','190000000')])
def test_insufficient_or_unconfirmed_limits_never_succeed(db, setup, monkeypatch,capacity,final_max):
    db.add(worker.OKXAutoLimits(slot_id=setup.id,ad_id='123',minimum=20000000,maximum=180000000));db.commit()
    original=ad(price='27586');original.update(availableAmount=capacity,minOrderSize='20000000',maxOrderSize='196444319')
    final=ad('456','26400');final.update(minOrderSize='20000000',maxOrderSize=final_max)
    monkeypatch.setattr(worker,'read_ad',AsyncMock(side_effect=[original,original,final]))
    monkeypatch.setattr(worker,'read_rank_plan',AsyncMock(return_value=plan(price='26400')))
    write=AsyncMock(return_value={'oldAdId':'123','newAdId':'456'});monkeypatch.setattr(worker,'request',write)
    run(db)
    if capacity=='1': write.assert_not_awaited()
    else:
        assert db.get(worker.OKXAdPriceAttempt,setup.id).state=='CONFIRMING'
        assert setup.adv_id=='123'


def test_nickname_target_reaches_okx_worker(db,setup,monkeypatch):
    from app.nickname_target import save
    save(db,'OKX','SELL',{'slot':'1','target':'other','offset':'-1'},'owner')
    monkeypatch.setattr(worker,'read_ad',AsyncMock(side_effect=[ad(),ad(),ad('456','26070')]))
    planner=AsyncMock(return_value=plan());monkeypatch.setattr(worker,'read_rank_plan',planner)
    write=AsyncMock(return_value={'oldAdId':'123','newAdId':'456'});monkeypatch.setattr(worker,'request',write)
    run(db)
    assert planner.call_args.kwargs['target_nickname']=='other'
    assert planner.call_args.kwargs['price_offset']==-1
    assert write.await_count==1


def test_changed_nickname_before_submit_drops_old_plan(db,setup,monkeypatch):
    from app.nickname_target import save
    save(db,'OKX','SELL',{'slot':'1','target':'other','offset':'-1'},'owner')
    monkeypatch.setattr(worker,'read_ad',AsyncMock(return_value=ad()))
    async def planner(*a,**kw):
        save(db,'OKX','SELL',{'slot':'1','target':'different','offset':'2'},'owner')
        return plan()
    monkeypatch.setattr(worker,'read_rank_plan',planner)
    write=AsyncMock();monkeypatch.setattr(worker,'request',write)
    run(db)
    write.assert_not_awaited()
    assert db.get(worker.OKXAdPriceAttempt,setup.id).state=='IDLE'


@pytest.mark.parametrize('available', [900, 20, 0])
@pytest.mark.parametrize('side', ['sell', 'buy'])
def test_known_result_sell_cap_uses_remaining_stock_without_relaxing_buy(db, setup, monkeypatch, side, available):
    setup.side = side.upper()
    attempt = worker.OKXAdPriceAttempt(slot_id=setup.id, state='CONFIRMING', action='UPDATE_PRICE',
        old_ad_id='123', result_ad_id='456', price=26070, hidden=False)
    db.add(attempt)
    db.add(worker.OKXPendingLimits(slot_id=setup.id, ad_id='123', minimum=1000000, maximum=26069999))
    db.add(worker.OKXPendingSellQuantity(slot_id=setup.id, ad_id='123', quantity=1000))
    db.commit()
    row = ad('456', '26070', side=side)
    cap = max(1000000, available * 26070)
    row.update(availableAmount=str(available), onHoldAmount=str(1000-available), maxOrderSize=str(cap))
    monkeypatch.setattr(worker, 'read_ad', AsyncMock(return_value=row))
    write = AsyncMock(); monkeypatch.setattr(worker, 'request', write)
    result = asyncio.run(worker.confirm(db, None, attempt, setup))
    if side == 'sell':
        assert result and attempt.state == 'IDLE' and setup.adv_id == '456'
        assert setup.max_amount == cap and setup.min_amount == 1000000
    else:
        assert not result and setup.adv_id == '123' and attempt.state == 'CONFIRMING'
    write.assert_not_awaited()


@pytest.mark.parametrize('case', ['no_taken', 'different_requested_max', 'buy', 'max_above_cap', 'max_below_cap'])
def test_effective_sell_max_is_not_a_general_limit_tolerance(case):
    from app.okx_ad_limits import maximum_matches
    row = ad('456', '26070')
    row.update(availableAmount='900', onHoldAmount='100', maxOrderSize='23463000')
    expected = Decimal('26069999')
    if case == 'no_taken': row.update(availableAmount='1000', onHoldAmount='0')
    if case == 'different_requested_max': expected = Decimal('25000000')
    if case == 'buy': row['side'] = 'buy'
    if case == 'max_above_cap': row['maxOrderSize'] = '23463001'
    if case == 'max_below_cap': row['maxOrderSize'] = '23462999'
    assert not maximum_matches(row, expected)


@pytest.mark.parametrize('broken', [None, 'missing_root', 'wrong_link', 'quantity'])
def test_known_buy_result_effective_max_requires_saved_budget_lineage(db, setup, monkeypatch, broken):
    b = worker.buy_budget
    setup.side = 'BUY'
    attempt = worker.OKXAdPriceAttempt(slot_id=setup.id, state='CONFIRMING', action='UPDATE_PRICE',
        old_ad_id='123', result_ad_id='456', price=26200, hidden=False)
    db.add(attempt)
    db.add(worker.OKXPendingLimits(slot_id=setup.id, ad_id='123', minimum=50000000, maximum=509827500))
    root = b.OKXBuyBudget(root_ad_id='123', slot_id=setup.id, total_vnd=509827500, total_crypto=Decimal('19459.07'))
    if broken != 'missing_root': db.add(root)
    db.add(b.OKXBuyBudgetAd(ad_id='123', root_ad_id='987' if broken == 'wrong_link' else '123'))
    db.add(b.OKXPendingBuyBudget(slot_id=setup.id, root_ad_id='123', old_ad_id='123',
        quantity=Decimal('19459.06' if broken == 'quantity' else '19459.07')))
    db.commit()
    row = ad('456', '26200', side='buy')
    row.update(availableAmount='9459.07', onHoldAmount='0', completedOrderCryptoAmount='10000',
        completedOrderFiatAmount='262000000', minOrderSize='50000000', maxOrderSize='247827634')
    monkeypatch.setattr(worker, 'read_ad', AsyncMock(return_value=row))
    write = AsyncMock(); monkeypatch.setattr(worker, 'request', write)
    result = asyncio.run(worker.confirm(db, None, attempt, setup))
    if broken:
        assert not result and setup.adv_id == '123' and attempt.state == 'CONFIRMING'
    else:
        assert result and setup.adv_id == '456' and attempt.state == 'IDLE'
        assert db.get(b.OKXBuyBudget, '123').total_vnd == 509827500
        assert db.get(b.OKXBuyBudgetAd, '456').root_ad_id == '123'
        monkeypatch.setattr(b, 'read_buy_quantum', AsyncMock(return_value=Decimal('.01')))
        monkeypatch.setattr(b, 'read_order_page', AsyncMock(return_value=[dict(orderId='900', adId='456',
            side='buy', orderStatus='completed', paymentStatus='confirmed', cryptoCurrency='USDT',
            fiatCurrency='VND', cryptoAmount='10000', fiatAmount='262000000', createdTimestamp='1795087000000')]))
        next_plan = asyncio.run(b.prepare_buy(db, None, setup, row, Decimal('26200')))
        assert next_plan['terms']['maxOrderLimit'] == '247827500'  # Not displayed cap 247827634.
        assert next_plan['terms']['cryptoAmount'] == '9459.07'
    write.assert_not_awaited()


def test_locked_alert_is_one_per_request_even_when_reason_changes_and_session_reloads(db, setup):
    from datetime import datetime, timezone, timedelta
    a = worker.OKXAdPriceAttempt(slot_id=setup.id, state='UNKNOWN', action='UPDATE_PRICE',
        old_ad_id='123', last_action_at=datetime.now(timezone.utc)-timedelta(minutes=4))
    db.add(a); db.commit()
    asyncio.run(worker.notice(db, a, setup, 'UNKNOWN', 'OKX HTTP 504'))
    db.expire_all()
    asyncio.run(worker.notice(db, a, setup, 'REVIEW_REQUIRED', 'OKX HTTP 429'))
    worker.send_discord_message.assert_awaited_once()
    message = worker.send_discord_message.call_args.args[1]
    assert 'giá cũ' in message and 'Không cần bấm khôi phục' in message


def test_retry_alert_waits_for_continuous_interruption_and_deduplicates_changed_errors(db, setup, monkeypatch):
    from datetime import datetime, timezone, timedelta
    start = datetime(2026, 11, 19, tzinfo=timezone.utc)
    clock = [start]
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None): return clock[0]
    monkeypatch.setattr(worker, 'datetime', Clock)
    a = worker.OKXAdPriceAttempt(slot_id=setup.id, state='IDLE')
    db.add(a); db.commit()
    for seconds in (0, 30, 60, 90, 120, 150, 179):
        clock[0] = start + timedelta(seconds=seconds)
        asyncio.run(worker.notice(db, a, setup, 'ERROR', 'temporary read error'))
    worker.send_discord_message.assert_not_awaited()
    for seconds in (180, 210, 240):
        clock[0] = start + timedelta(seconds=seconds)
        db.expire_all()
        asyncio.run(worker.notice(db, a, setup, 'BLOCKED', 'source unavailable ' + str(seconds)))
    worker.send_discord_message.assert_awaited_once()
    assert '3 phút' in worker.send_discord_message.call_args.args[1]
    # A later uncertain write gets its own automatic reconciliation grace period.
    a.state='UNKNOWN'; a.old_ad_id='123'; a.action='UPDATE_PRICE'; a.last_action_at=clock[0]; db.commit()
    asyncio.run(worker.notice(db, a, setup, 'UNKNOWN', '504'))
    assert worker.send_discord_message.await_count == 1
    clock[0] += timedelta(seconds=180)
    asyncio.run(worker.notice(db, a, setup, 'UNKNOWN', '504'))
    assert worker.send_discord_message.await_count == 2


@pytest.mark.parametrize('kind', ['RESUMED', 'HIDDEN', 'ALREADY_HIDDEN', 'BUDGET_EXHAUSTED', 'CONFIG_CHANGED'])
def test_expected_pricing_status_never_sends_error_alert(db, setup, kind):
    a=worker.OKXAdPriceAttempt(slot_id=setup.id, state='IDLE'); db.add(a); db.commit()
    asyncio.run(worker.notice(db, a, setup, kind, 'expected status'))
    worker.send_discord_message.assert_not_awaited()


def test_successful_cycle_resets_interruption_and_pending_buy_is_not_an_error(db, setup, monkeypatch):
    from datetime import datetime, timezone, timedelta
    now=datetime.now(timezone.utc)
    db.add(worker.OKXPricingInterruption(slot_id=setup.id, ad_id='123',
        started_at=now-timedelta(minutes=10), last_seen_at=now)); db.commit()
    monkeypatch.setattr(worker,'read_ad',AsyncMock(return_value=ad()))
    monkeypatch.setattr(worker,'read_rank_plan',AsyncMock(return_value=plan(price='26080')))
    run(db)
    assert db.get(worker.OKXPricingInterruption,setup.id) is None
    worker.send_discord_message.assert_not_awaited()
    setup.side='BUY'; db.commit()
    monkeypatch.setattr(worker,'read_ad',AsyncMock(return_value=ad(side='buy')))
    monkeypatch.setattr(worker.buy_budget,'prepare_buy',AsyncMock(side_effect=worker.buy_budget.BuyBudgetError(
        'Có lệnh mua đang chờ xử lý; giữ nguyên quảng cáo đến khi lệnh hoàn tất hoặc hủy.')))
    run(db)
    assert db.get(worker.OKXPricingInterruption,setup.id) is None
    worker.send_discord_message.assert_not_awaited()


@pytest.mark.parametrize('reset', ['gap', 'ad_change'])
def test_retry_window_does_not_count_a_pause_or_new_ad(db, setup, reset):
    from datetime import datetime, timezone, timedelta
    now=datetime.now(timezone.utc)
    a=worker.OKXAdPriceAttempt(slot_id=setup.id, state='IDLE'); db.add(a)
    db.add(worker.OKXPricingInterruption(slot_id=setup.id,
        ad_id='999' if reset=='ad_change' else '123',
        started_at=now-timedelta(minutes=10),
        last_seen_at=now-timedelta(minutes=2) if reset=='gap' else now)); db.commit()
    asyncio.run(worker.notice(db,a,setup,'ERROR','temporary'))
    worker.send_discord_message.assert_not_awaited()
    assert (now-worker.utc(db.get(worker.OKXPricingInterruption,setup.id).started_at)).total_seconds()<1


def test_failed_discord_delivery_does_not_mark_incident_notified(db, setup, monkeypatch):
    a=worker.OKXAdPriceAttempt(slot_id=setup.id,state='UNKNOWN',old_ad_id='123');db.add(a);db.commit()
    sender=AsyncMock(side_effect=[False,True]);monkeypatch.setattr(worker,'send_discord_message',sender)
    asyncio.run(worker.notice(db,a,setup,'UNKNOWN','504'))
    assert a.notified_key is None
    asyncio.run(worker.notice(db,a,setup,'UNKNOWN','504'))
    assert a.notified_key and sender.await_count==2


def test_market_mode_worker_waits_without_falling_back_to_rank(db,setup,monkeypatch):
    from app.okx_market_follow import save_mode
    save_mode(db,'SELL',1,'test')
    monkeypatch.setattr(worker,'read_ad',AsyncMock(return_value=ad()))
    from app import okx_market_follow as market
    reader=AsyncMock(return_value={'action':'WAIT_MARKET','proposed_price':None,'reason':'waiting'})
    monkeypatch.setattr(market,'read_plan',reader)
    rank=AsyncMock();monkeypatch.setattr(worker,'read_rank_plan',rank)
    post=AsyncMock();monkeypatch.setattr(worker,'request',post)
    run(db)
    reader.assert_awaited_once();rank.assert_not_awaited();post.assert_not_awaited()
    assert setup.auto_enabled


def test_explicit_rate_cooldown_blocks_price_post(db,setup,monkeypatch):
    from app.pricing_recheck import rate_cooldown
    rate_cooldown(db);db.commit()
    monkeypatch.setattr(worker,'read_ad',AsyncMock(return_value=ad()))
    monkeypatch.setattr(worker,'read_rank_plan',AsyncMock(return_value=plan()))
    post=AsyncMock();monkeypatch.setattr(worker,'request',post)
    run(db)
    post.assert_not_awaited()
