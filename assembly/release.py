import json
from dataclasses import asdict, dataclass

from assembly.exchange import (load_exchange_for_set, refresh_exchange, swapped_readiness,
                               update_exchange)
from assembly.joints import check_joints
from assembly.readiness import evaluate_readiness
from fit.store import fit_transaction
from pattern.revisions import get_frozen_revision
from pattern.sets import get_set_configuration
from workshop_http import BusinessError, fields, identifier, json_text


@dataclass(frozen=True)
class ReleaseReceipt:
    request_id: str
    set_id: str
    revision_id: str
    state: str
    first_receipt: str | None
    pieces: list[dict]
    joints: list[dict]
    ready: bool
    blockers: list[dict]
    exchange_id: str | None = None


def get_saved_release_request(db, request_id):
    return db.execute('SELECT set_id, state, payload FROM release_requests WHERE request_id=?', (request_id,)).fetchone()


def save_pending_request(db, request_id, set_id):
    db.execute('INSERT OR IGNORE INTO release_requests VALUES (?, ?, ?, NULL)',
               (request_id, set_id, 'pending'))


def pending_payload(request_id, config, readiness, exchange_id=None):
    return asdict(ReleaseReceipt(request_id, config.set_id, config.revision_id, 'pending', None,
                                 [], [], readiness.ready, readiness.blockers, exchange_id))


def suspended_payload(request_id, config, exchange):
    blockers = [{'exchange_id': exchange['exchange_id'], 'reason': 'exchange_outcome_pending'}]
    return asdict(ReleaseReceipt(request_id, config.set_id, config.revision_id, 'pending', None,
                                 [], [], False, blockers, exchange['exchange_id']))


def pending_release(db, request_id, set_id, cut_unreachable=False):
    config = get_set_configuration(db, set_id)
    exchange = load_exchange_for_set(db, set_id)
    if exchange is not None:
        if exchange['state'] in ('pending', 'installed'):
            if exchange['policy'] == 'reserve' or cut_unreachable:
                return suspended_payload(request_id, config, exchange)
        elif exchange['state'] == 'swapped':
            readiness = swapped_readiness(db, config, exchange)
            return pending_payload(request_id, config, readiness, exchange['exchange_id'])
    return pending_payload(request_id, config, evaluate_readiness(db, config))


def sign_release(db, value, cut_url=None):
    fields(value, ('request_id', 'set_id'))
    request_id = identifier(value['request_id'], 'request_id')
    set_id = identifier(value['set_id'], 'set_id')
    prior = get_saved_release_request(db, request_id)
    if prior is not None:
        if prior[0] != set_id:
            raise BusinessError(409, 'release_request_conflict', request_id=request_id)
        if prior[1] == 'signed':
            return 200, json.loads(prior[2])
    config = get_set_configuration(db, set_id)
    exchange = load_exchange_for_set(db, set_id)
    settle_original = False
    if exchange is not None:
        exchange, blockers = refresh_exchange(db, cut_url, exchange)
        if exchange['state'] in ('pending', 'installed'):
            unreachable = any(item.get('reason') == 'cut_unreachable' for item in blockers)
            if exchange['policy'] == 'reserve' or unreachable:
                with fit_transaction(db):
                    save_pending_request(db, request_id, set_id)
                return 202, suspended_payload(request_id, config, exchange)
            settle_original = True
    if exchange is not None and exchange['state'] == 'swapped':
        readiness = swapped_readiness(db, config, exchange)
        exchange_id = exchange['exchange_id']
    else:
        readiness = evaluate_readiness(db, config)
        exchange_id = None
    if not readiness.ready:
        with fit_transaction(db):
            save_pending_request(db, request_id, set_id)
        return 202, pending_payload(request_id, config, readiness, exchange_id)
    revision = get_frozen_revision(db, config.revision_id)
    joints = check_joints(readiness.passed, revision.joints)
    if not joints.passed:
        raise BusinessError(409, 'joint_mismatch', joints=joints.joints)
    receipt = ReleaseReceipt(request_id, set_id, config.revision_id, 'signed', f'release-{request_id}',
                             readiness.passed, joints.joints, True, [], exchange_id)
    payload = asdict(receipt)
    with fit_transaction(db):
        db.execute('''INSERT INTO release_requests VALUES (?, ?, ?, ?)
                      ON CONFLICT(request_id) DO UPDATE SET state=excluded.state, payload=excluded.payload''',
                   (request_id, set_id, 'signed', json_text(payload)))
        if settle_original:
            update_exchange(db, exchange['exchange_id'], 'original')
    return 201, payload
