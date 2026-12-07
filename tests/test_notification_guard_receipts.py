import json
import time
from dataclasses import replace

import pytest

from adaos.services import conversation_delivery as delivery, durable_delivery, max_delivery
from adaos.services.trial_permission_actions import owner_ref
from adaos.services.trial_permission_notifications import publish_notice
from test_notification_delivery import configure
from test_notification_runtime import notification_runtime
from test_pending_actions import pending_action_docs
from test_trial_permission_delivery import trial_request


@pytest.fixture
def admitted_cards(trial_request, notification_runtime, monkeypatch):
    ctx, ticket, action = trial_request
    service, binding, _, clock = notification_runtime
    clock[0] = time.time()
    configure(service, replace(binding, principal_ref=owner_ref(ctx)))

    class Root:
        def request(self, method, path, **kwargs):
            if path.endswith('/capabilities'):
                return {'schema': 'adaos.notifications.relay_capabilities.v1', 'guard_version': 1,
                        'online_source_check': True, 'personal_destinations_only': True,
                        'authority_routing_version': 1, 'trial_permission_buttons': True}
            return {'ok': True, 'accepted': True, 'guard_version': 1}

    monkeypatch.setattr(max_delivery, 'root_client', Root)
    publish_notice(ctx, ticket, action)
    for channel in ('telegram', 'max'):
        assert delivery.dispatch_once(transport=channel)
    return service


def receipt_for(service, channel, error):
    with service.store.connect(read_only=True) as con:
        row = con.execute("""SELECT i.transport_attempt_id,COALESCE(t.operation_key,m.operation_key)
            FROM conversation_output_intents i
            LEFT JOIN telegram_outbound_attempts t ON t.attempt_id=i.transport_attempt_id
            LEFT JOIN max_outbound_attempts m ON m.attempt_id=i.transport_attempt_id WHERE i.route_id=?""", ('route:'+channel,)).fetchone()
    return {'schema': f'adaos.{channel}.delivery_receipt.v1', 'transport': channel, 'receipt_id': 'receipt:guard',
            'delivery_attempt_id': row[0], 'operation_key': row[1], 'delivered': False,
            'external_message_ids': [], 'completed_at': durable_delivery._now(), 'error': error}


def state(service, channel):
    with service.store.connect(read_only=True) as con:
        row = con.execute("""SELECT i.status,i.last_error,a.payload_json FROM conversation_output_intents i
            JOIN conversation_delivery_attempts a ON a.attempt_id=i.attempt_id WHERE i.route_id=?""", ('route:'+channel,)).fetchone()
    return row[0], row[1], json.loads(row[2])


@pytest.mark.parametrize('channel,apply', [('max', max_delivery.complete), ('telegram', delivery.apply_receipt)])
@pytest.mark.parametrize('error', ['notification_suppressed:decision_changed', 'notification_suppressed:permission_denied'])
def test_unsent_single_trial_card_keeps_exact_terminal_refusal(admitted_cards, channel, apply, error):
    service = admitted_cards
    receipt = receipt_for(service, channel, error)
    with pytest.raises(ValueError, match='identity mismatch'):
        apply({**receipt, 'operation_key': 'foreign'})
    apply(receipt)
    apply(receipt)
    status, reason, attempt = state(service, channel)
    assert (status, reason, attempt['status']) == ('suppressed', error, 'failed')
    assert {k: attempt['receipt'][k] for k in receipt} == receipt
    assert not delivery.dispatch_once(transport=channel)
    with service.store.connect(read_only=True) as con:
        if channel == 'telegram':
            stored = json.loads(con.execute('SELECT payload_json FROM telegram_outbound_attempts').fetchone()[0])['receipt']
        else:
            stored = json.loads(con.execute('SELECT receipt_json FROM max_outbound_attempts').fetchone()[0])
        assert stored == receipt


@pytest.mark.parametrize('channel,apply', [('max', max_delivery.complete), ('telegram', delivery.apply_receipt)])
@pytest.mark.parametrize('evidence', ['partial', 'split', 'changed_guard', 'timeout'])
def test_ambiguous_refusal_remains_unresolved(admitted_cards, channel, apply, evidence):
    service = admitted_cards
    receipt = receipt_for(service, channel, 'notification_suppressed:decision_changed')
    if evidence == 'partial':
        receipt['external_message_ids'] = ['775']
    if evidence == 'timeout':
        receipt['error'] = 'max_outcome_unknown' if channel == 'max' else 'telegram_network_timeout'
    with service.store.connect() as con:
        if evidence == 'split' and channel == 'telegram':
            con.execute("""UPDATE telegram_outbound_attempts SET payload_json=json_set(payload_json,'$.message_count',2)""")
        if evidence == 'split' and channel == 'max':
            con.execute("""UPDATE max_outbound_attempts SET request_json=json_insert(request_json,'$.messages[#]',json('{"type":"text","text":"part 2"}'))""")
        if evidence == 'changed_guard':
            con.execute("""UPDATE conversation_response_outbox SET payload_json=json_set(payload_json,'$.payload.data.relay_guard.token','different')""")
        con.commit()
    apply(receipt)
    status, _, attempt = state(service, channel)
    assert status == 'needs_review' and attempt['status'] != 'failed'
    assert not delivery.dispatch_once(transport=channel)


@pytest.mark.parametrize('channel,apply', [('max', max_delivery.complete), ('telegram', delivery.apply_receipt)])
@pytest.mark.parametrize('positive_first', [False, True])
def test_positive_receipt_is_authoritative_in_both_arrival_orders(admitted_cards, channel, apply, positive_first):
    service = admitted_cards
    refusal = receipt_for(service, channel, 'notification_suppressed:permission_denied')
    success = {**refusal, 'delivered': True, 'external_message_ids': ['841'], 'error': None}
    if not positive_first:
        apply(refusal)
        assert state(service, channel)[0] == 'suppressed'
    apply(success)
    apply(refusal)
    status, error, attempt = state(service, channel)
    assert (status, error, attempt['status']) == ('delivered', None, 'delivered')
    assert attempt['receipt']['external_message_ids'] == ['841']


def test_legacy_telegram_recovery_only_queries_its_receipt_and_backs_off(admitted_cards, monkeypatch):
    service = admitted_cards
    proof = receipt_for(service, 'telegram', 'notification_suppressed:permission_denied')
    def due():
        with service.store.connect() as con:
            con.execute("""UPDATE conversation_output_intents SET status='needs_review',last_error=?,next_attempt_at=0
                WHERE route_id='route:telegram'""", (proof['error'],))
            con.commit()
    due()
    results = iter([{'ok': True, 'found': False}, {'receipt': {**proof, 'operation_key': 'unrelated'}}, {'receipt': proof}])
    queries = []
    def read(attempt):
        queries.append(attempt['attempt_id'])
        return next(results)
    monkeypatch.setattr(delivery, 'query_receipt', read)
    for _ in range(2):
        assert delivery.reconcile_once()
        assert not delivery.reconcile_once()
        assert state(service, 'telegram')[0] == 'needs_review'
        due()
    assert delivery.reconcile_once()
    assert not delivery.reconcile_once()
    assert queries == [proof['delivery_attempt_id']] * 3 and state(service, 'telegram')[0] == 'suppressed'


def test_fresh_queries_take_priority_and_expired_legacy_refusals_are_not_polled(admitted_cards, monkeypatch):
    import requests
    from types import SimpleNamespace
    from adaos.services import conversation_publication as publication
    from test_conversation_publication import setup_output

    service = admitted_cards
    proof = receipt_for(service, 'telegram', 'notification_suppressed:decision_changed')
    monkeypatch.setattr(requests, 'post', lambda *args, **kwargs: SimpleNamespace(status_code=202))
    fresh = publication.publish(**setup_output(routes=1))
    assert delivery.dispatch_once(transport='telegram')
    with service.store.connect() as con:
        con.execute("""UPDATE conversation_output_intents SET status='needs_review',last_error=?,next_attempt_at=0
            WHERE route_id='route:telegram'""", (proof['error'],))
        con.execute("""UPDATE conversation_output_intents SET status='reconciling',next_attempt_at=0 WHERE intent_id=?""", (fresh['intent_ids'][0],))
        con.commit()
    queries = []
    def read(attempt):
        queries.append(attempt['attempt_id'])
        return {'ok': True, 'found': False}
    monkeypatch.setattr(delivery, 'query_receipt', read)
    assert delivery.reconcile_once() and queries[0] != proof['delivery_attempt_id']
    with service.store.connect() as con:
        con.execute("UPDATE telegram_outbound_attempts SET claimed_at='2025-01-01T00:00:00Z' WHERE attempt_id=?", (proof['delivery_attempt_id'],))
        con.commit()
    assert not delivery.reconcile_once()
    assert len(queries) == 1


def test_max_repairs_older_classification_without_a_new_send(admitted_cards):
    service = admitted_cards
    proof = receipt_for(service, 'max', 'notification_suppressed:permission_denied')
    max_delivery.complete(proof)
    with service.store.connect() as con:
        con.execute("UPDATE conversation_output_intents SET status='dead_letter' WHERE route_id='route:max'")
        con.commit()
    max_delivery.reconcile_local()
    assert state(service, 'max')[0] == 'suppressed'
    assert not delivery.dispatch_once(transport='max')
