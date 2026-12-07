import json

from cut.store import cut_transaction, load_handoff
from workshop_http import (BusinessError, PeerUnavailable, fields, fingerprint, identifier,
                           json_text, request_json, sequence)


def _validate_participants(value):
    items = sequence(value, 'participants')
    if len(items) != 2:
        raise BusinessError(400, 'invalid_participants', expected=2)
    participants = []
    for item in items:
        fields(item, ('set_id', 'piece_id'))
        participants.append({'set_id': identifier(item['set_id'], 'set_id'),
                             'piece_id': identifier(item['piece_id'], 'piece_id')})
    if participants[0]['set_id'] == participants[1]['set_id']:
        raise BusinessError(400, 'invalid_participants', reason='same_set')
    return sorted(participants, key=lambda item: item['set_id'])


def _row(db, exchange_id):
    row = db.execute('SELECT exchange_id, policy, signature, participants, execute_signature, receipt '
                     'FROM cut_exchanges WHERE exchange_id=?', (exchange_id,)).fetchone()
    if row is None:
        return None
    return {'exchange_id': row[0], 'policy': row[1], 'signature': row[2], 'participants': row[3],
            'execute_signature': row[4], 'receipt': row[5]}


def _payload(row):
    return {'exchange_id': row['exchange_id'], 'policy': row['policy'],
            'participants': json.loads(row['participants']),
            'receipt': None if row['receipt'] is None else json.loads(row['receipt'])}


def lodge_exchange(db, value):
    fields(value, ('exchange_id', 'policy', 'participants'))
    exchange_id = identifier(value['exchange_id'], 'exchange_id')
    policy = value['policy']
    if policy not in ('reserve', 'race'):
        raise BusinessError(400, 'invalid_policy')
    participants = _validate_participants(value['participants'])
    signature = fingerprint({'exchange_id': exchange_id, 'policy': policy, 'participants': participants})
    prior = _row(db, exchange_id)
    if prior is not None:
        if prior['signature'] != signature:
            raise BusinessError(409, 'exchange_request_conflict', exchange_id=exchange_id)
        return 200, _payload(prior)
    with cut_transaction(db):
        db.execute('INSERT INTO cut_exchanges VALUES (?, ?, ?, ?, NULL, NULL)',
                   (exchange_id, policy, signature, json_text(participants)))
    return 201, _payload(_row(db, exchange_id))


def get_exchange(db, exchange_id):
    row = _row(db, exchange_id)
    if row is None:
        raise BusinessError(404, 'unknown_exchange', exchange_id=exchange_id)
    return _payload(row)


def execute_exchange(db, workshop_url, exchange_id, body):
    fields(body, ('handoffs',))
    handoffs = body['handoffs']
    if not isinstance(handoffs, dict) or not handoffs:
        raise BusinessError(400, 'invalid_handoffs')
    for set_id, handoff_id in handoffs.items():
        identifier(set_id, 'set_id')
        identifier(handoff_id, 'handoff_id')
    row = _row(db, exchange_id)
    if row is None:
        raise BusinessError(404, 'unknown_exchange', exchange_id=exchange_id)
    signature = fingerprint({'exchange_id': exchange_id, 'handoffs': handoffs})
    if row['receipt'] is not None:
        if row['execute_signature'] == signature:
            return 200, json.loads(row['receipt'])
        raise BusinessError(409, 'execute_request_conflict', exchange_id=exchange_id)
    participants = json.loads(row['participants'])
    expected = {item['set_id']: item['piece_id'] for item in participants}
    if set(handoffs) != set(expected):
        raise BusinessError(409, 'handoff_set_mismatch', exchange_id=exchange_id)
    for set_id, piece_id in expected.items():
        actual = load_handoff(db, set_id, piece_id)
        if actual is None or actual['handoff_id'] != handoffs[set_id]:
            raise BusinessError(409, 'handoff_mismatch', set_id=set_id, piece_id=piece_id)
    if row['policy'] == 'race' and workshop_url is not None:
        try:
            status, result = request_json(workshop_url, 'GET', f'/exchanges/{exchange_id}')
        except PeerUnavailable:
            pass
        else:
            if status == 200 and result.get('state') == 'original':
                raise BusinessError(409, 'original_release_won', exchange_id=exchange_id)
    destinations = {}
    for item in participants:
        other = next(peer for peer in participants if peer['set_id'] != item['set_id'])
        destinations[item['set_id']] = {'piece_id': item['piece_id'],
                                        'handoff_id': handoffs[item['set_id']],
                                        'received_by': other['set_id']}
    receipt = {'exchange_id': exchange_id, 'execution_id': f'execution-{exchange_id}',
               'destinations': destinations}
    with cut_transaction(db):
        current = _row(db, exchange_id)
        if current['receipt'] is not None:
            if current['execute_signature'] == signature:
                return 200, json.loads(current['receipt'])
            raise BusinessError(409, 'execute_request_conflict', exchange_id=exchange_id)
        db.execute('UPDATE cut_exchanges SET execute_signature=?, receipt=? WHERE exchange_id=?',
                   (signature, json_text(receipt), exchange_id))
    return 201, receipt
