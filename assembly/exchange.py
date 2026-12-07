import json

from assembly.joints import check_joints
from assembly.readiness import ReadinessReport, evaluate_readiness
from fit.followup import get_replacement_duty
from fit.store import fit_transaction
from pattern.revisions import get_frozen_revision
from pattern.sets import get_set_configuration
from workshop_http import (BusinessError, PeerUnavailable, fields, identifier, json_text,
                           request_json, sequence)

# 全坊统一公布的口径：race 允许合格原配首签与实换争先；备选口径 reserve 自受理核准起暂缓两套原配首签。
POLICY = 'race'


def validate_participants(value):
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


def load_exchange(db, exchange_id):
    row = db.execute('SELECT exchange_id, policy, signature, participants, state, receipt '
                     'FROM exchanges WHERE exchange_id=?', (exchange_id,)).fetchone()
    if row is None:
        return None
    return {'exchange_id': row[0], 'policy': row[1], 'signature': row[2],
            'participants': row[3], 'state': row[4], 'receipt': row[5]}


def load_exchange_for_set(db, set_id):
    row = db.execute('SELECT exchange_id FROM exchange_sets WHERE set_id=?', (set_id,)).fetchone()
    return None if row is None else load_exchange(db, row[0])


def save_exchange(db, exchange_id, signature, participants):
    db.execute('INSERT INTO exchanges VALUES (?, ?, ?, ?, ?, NULL)',
               (exchange_id, POLICY, signature, json_text(participants), 'pending'))
    for participant in participants:
        db.execute('INSERT INTO exchange_sets VALUES (?, ?)', (participant['set_id'], exchange_id))


def update_exchange(db, exchange_id, state, receipt=None):
    db.execute('UPDATE exchanges SET state=?, receipt=? WHERE exchange_id=?',
               (state, None if receipt is None else json_text(receipt), exchange_id))


def _splice_passed(own_passed, other_passed, own_piece_id, other_piece_id):
    received = next(piece for piece in other_passed if piece['piece_id'] == other_piece_id)
    return [received if piece['piece_id'] == own_piece_id else piece for piece in own_passed]


def validate_new_exchange(db, participants):
    configs = {}
    for participant in participants:
        configs[participant['set_id']] = get_set_configuration(db, participant['set_id'])
    first, second = participants
    revision_id = configs[first['set_id']].revision_id
    if configs[second['set_id']].revision_id != revision_id:
        raise BusinessError(409, 'exchange_revision_mismatch',
                            revisions=sorted({config.revision_id for config in configs.values()}))
    revision = get_frozen_revision(db, revision_id)
    reports = {}
    leaves = {}
    for participant in participants:
        set_id = participant['set_id']
        if db.execute("SELECT 1 FROM release_requests WHERE set_id=? AND state='signed'",
                      (set_id,)).fetchone():
            raise BusinessError(409, 'set_already_signed', set_id=set_id)
        if load_exchange_for_set(db, set_id) is not None:
            raise BusinessError(409, 'set_already_exchanging', set_id=set_id)
        report = evaluate_readiness(db, configs[set_id])
        if not report.ready or len(report.passed) != 2:
            raise BusinessError(409, 'set_not_exchangeable', set_id=set_id, blockers=report.blockers)
        leaf = next((piece for piece in report.passed
                     if piece['piece_id'] == participant['piece_id']), None)
        if leaf is None:
            get_replacement_duty(db, set_id, participant['piece_id'])
            raise BusinessError(409, 'piece_not_terminal_passed',
                                set_id=set_id, piece_id=participant['piece_id'])
        reports[set_id] = report
        leaves[set_id] = leaf
    slot = leaves[first['set_id']]['root_slot']
    if leaves[second['set_id']]['root_slot'] != slot:
        raise BusinessError(409, 'exchange_slot_mismatch',
                            slots=sorted({leaves[first['set_id']]['root_slot'],
                                          leaves[second['set_id']]['root_slot']}))
    if slot not in {rule.right[0] for rule in revision.joints}:
        raise BusinessError(409, 'not_a_joint_right_slot', slot=slot)
    if set(leaves[first['set_id']]['anchors']) != set(leaves[second['set_id']]['anchors']):
        raise BusinessError(409, 'exchange_anchor_mismatch', slot=slot)
    for give, take in ((first, second), (second, first)):
        swapped = _splice_passed(reports[give['set_id']].passed, reports[take['set_id']].passed,
                                 give['piece_id'], take['piece_id'])
        joints = check_joints(swapped, revision.joints)
        if not joints.passed:
            raise BusinessError(409, 'exchange_joint_mismatch', set_id=give['set_id'],
                                joints=joints.joints)


def refresh_exchange(db, cut_url, row):
    if row['state'] in ('original', 'swapped'):
        return row, []
    exchange_id = row['exchange_id']
    try:
        status, result = request_json(cut_url, 'GET', f'/cut-exchanges/{exchange_id}')
        if status == 404:
            status, result = request_json(cut_url, 'POST', '/cut-exchanges',
                                          {'exchange_id': exchange_id, 'policy': row['policy'],
                                           'participants': json.loads(row['participants'])})
    except PeerUnavailable:
        return row, [{'exchange_id': exchange_id, 'reason': 'cut_unreachable'}]
    if status == 409:
        raise BusinessError(409, 'exchange_lodging_conflict', exchange_id=exchange_id)
    if status not in (200, 201):
        raise BusinessError(503, 'exchange_status_unavailable', exchange_id=exchange_id)
    receipt = result.get('receipt')
    if receipt is not None:
        with fit_transaction(db):
            update_exchange(db, exchange_id, 'swapped', receipt)
        return dict(row, state='swapped', receipt=json_text(receipt)), []
    if row['state'] == 'pending':
        with fit_transaction(db):
            update_exchange(db, exchange_id, 'installed')
        row = dict(row, state='installed')
    return row, [{'exchange_id': exchange_id, 'reason': 'outcome_pending'}]


def swapped_readiness(db, config, row):
    participants = json.loads(row['participants'])
    own = next(item for item in participants if item['set_id'] == config.set_id)
    other = next(item for item in participants if item['set_id'] != config.set_id)
    own_report = evaluate_readiness(db, config)
    other_report = evaluate_readiness(db, get_set_configuration(db, other['set_id']))
    if not (own_report.ready and other_report.ready):
        return ReadinessReport(False, own_report.blockers + other_report.blockers, [])
    passed = _splice_passed(own_report.passed, other_report.passed,
                            own['piece_id'], other['piece_id'])
    return ReadinessReport(True, [], passed)


def exchange_payload(row, blockers):
    receipt = None if row['receipt'] is None else json.loads(row['receipt'])
    allocations = {}
    if row['state'] == 'swapped' and receipt is not None:
        for source_set_id, destination in receipt['destinations'].items():
            allocations[destination['received_by']] = {
                'source_set_id': source_set_id,
                'piece_id': destination['piece_id'],
                'handoff_id': destination['handoff_id'],
            }
    return {'exchange_id': row['exchange_id'], 'policy': row['policy'], 'state': row['state'],
            'participants': json.loads(row['participants']), 'allocations': allocations,
            'receipt': receipt, 'blockers': list(blockers)}
