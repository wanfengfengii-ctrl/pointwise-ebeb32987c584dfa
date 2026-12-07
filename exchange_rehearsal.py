import argparse
import json
from contextlib import ExitStack, contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock

from assembly.service import build_workshop_server
from cut.service import build_cut_server
from check_project import main as check_project
from demo import SAMPLE_PATH, serve
from workshop_http import JsonHandler, PeerUnavailable, request_json, server_url


class DroppedReply(Exception):
    pass


class Relay(JsonHandler):
    def _serve(self, method):
        try:
            super()._serve(method)
        except DroppedReply:
            self.close_connection = True

    def route(self, method, path, query, body):
        server = self.server
        if method == 'GET' and path == ('health',) and server.cut_url:
            return 200, {'status': 'ready', 'workshop_url': server.primary, 'cut_url': server.cut_url}
        if server.paused.is_set():
            raise DroppedReply()
        target, forward = server.primary, self.path
        if server.cut_url and forward.startswith('/cut/'):
            target, forward = server.cut_url, forward[4:]
        status, result = request_json(target, method, forward, body)
        key = method, forward
        with server.lock:
            if 200 <= status < 300 and key in server.drop_after:
                server.drop_after.remove(key)
                raise DroppedReply()
        return status, result


def relay(primary, port=0, cut_url=None):
    server = ThreadingHTTPServer(('127.0.0.1', port), Relay)
    server.primary = primary
    server.cut_url = cut_url
    server.paused = Event()
    server.lock = Lock()
    server.drop_after = set()
    return server


class Lab:
    def __init__(self, directory):
        self.directory = Path(directory)

    @contextmanager
    def running(self):
        with ExitStack() as stack:
            self.cut_server = stack.enter_context(serve(build_cut_server(self.directory / 'cut.sqlite')))
            self.cut_url = server_url(self.cut_server)
            self.link = stack.enter_context(serve(relay(self.cut_url)))
            self.workshop = stack.enter_context(ExitStack())
            self.start_workshop()
            yield self

    def start_workshop(self):
        server = build_workshop_server(self.directory / 'workshop.sqlite', server_url(self.link))
        self.fit_url = server_url(self.workshop.enter_context(serve(server)))
        self.cut_server.peer = self.fit_url

    def stop_workshop(self):
        self.workshop.close()


def call(base, path, body=None, expected=(200,)):
    status, result = request_json(base, 'GET' if body is None else 'POST', path, body)
    if status not in expected:
        raise AssertionError((path, expected, status, result))
    return result


def prepare(lab, tolerance, shifts=((0, 1), (1, 0)), extra=False):
    sample = json.loads(SAMPLE_PATH.read_text(encoding='utf-8'))
    revision = sample['revision']
    revision['joints'][0].update(left={'slot': 'A', 'hole': 'hinge'},
                                 right={'slot': 'B', 'hole': 'hinge'}, tolerance=tolerance)
    created = (201,)
    call(lab.fit_url, '/patterns/freeze', revision, created)
    call(lab.fit_url, '/bench/fixtures', sample['fixture'], created)
    call(lab.fit_url, '/bench/calibrations', sample['calibration'], created)
    records = {}
    readings_by_set = dict(zip(('U', 'V'), shifts))
    if extra:
        readings_by_set['W'] = (0, 0)
    for set_id, offsets in readings_by_set.items():
        call(lab.fit_url, '/sets/init', dict(sample['set'], set_id=set_id, roots=['A', 'B']), created)
        for slot, shift in zip(('A', 'B'), offsets):
            tag = f'{set_id}-{slot}'
            identity = {'set_id': set_id, 'piece_id': slot}
            intake = call(lab.cut_url, '/cuts/accept', dict(identity, request_id='cut-' + tag), created)
            handoff = call(lab.cut_url, '/cuts/return', dict(identity, intake_id=intake['intake_id'],
                                                           production=intake['plan']), created)
            trial_id = 'trial-' + tag
            call(lab.fit_url, '/bench/use', dict(identity, trial_id=trial_id, fixture_id='frame'), created)
            spec = next(piece for piece in revision['pieces'] if piece['name'] == slot)
            dx, dy = sample['calibration']['offset']
            readings = {p['name']: [p['point'][0] + dx, p['point'][1] + dy]
                        for p in spec['outline'] + spec['holes']}
            readings['hinge'][0] += shift
            trial = call(lab.fit_url, '/trials', dict(identity, request_id=trial_id,
                                                    revision_id=revision['revision_id'], readings=readings), created)
            if trial['outcome'] != 'passed':
                raise AssertionError(trial)
            records[set_id, slot] = handoff, trial_id
    return records


def request_for(set_id):
    return {'set_id': set_id, 'request_id': 'Q-' + set_id}


def baseline(directory):
    for tolerance in (0, 1):
        folder = directory / str(tolerance)
        folder.mkdir()
        with Lab(folder).running() as lab:
            prepare(lab, tolerance)
            status = 409 if tolerance == 0 else 201
            result = {s: call(lab.fit_url, '/releases', request_for(s), (status,)) for s in ('U', 'V')}
            actual = {s: row['joints'][0]['actual'] for s, row in result.items()}
            if actual != {'U': [11, 0], 'V': [9, 0]}:
                raise AssertionError(result)
        if tolerance == 1:
            with Lab(folder).running() as lab:
                for s, row in result.items():
                    if call(lab.fit_url, '/releases/Q-' + s) != row:
                        raise AssertionError(f'changed release for {s}')
        print(json.dumps({'tolerance': tolerance, 'status': status, 'actual': actual}, ensure_ascii=False))


def feature(directory):
    exchange_id = 'E'
    execute = '/cut-exchanges/E/execute'
    set_ids = ('U', 'V')
    order = {'exchange_id': exchange_id, 'participants': [{'set_id': s, 'piece_id': 'B'} for s in set_ids]}
    with Lab(directory).running() as lab:
        records = prepare(lab, tolerance=0, extra=True)
        installed = call(lab.fit_url, '/exchanges', order, (201,))
        if installed['state'] != 'installed':
            raise AssertionError(installed)
        evidence = {'handoffs': {s: records[s, 'B'][0]['handoff_id'] for s in set_ids}}
        call(lab.cut_url, execute, {'handoffs': {'U': evidence['handoffs']['U']}}, (409,))
        call(lab.cut_url, execute, {'handoffs': {'U': evidence['handoffs']['V'],
                                                'V': evidence['handoffs']['U']}}, (409,))
        lab.stop_workshop()
        with lab.link.lock:
            lab.link.drop_after.add(('POST', execute))
        try:
            request_json(server_url(lab.link), 'POST', execute, evidence)
        except PeerUnavailable:
            pass
        else:
            raise AssertionError('expected the relay to drop the successful response')
        actual_swap = call(lab.cut_url, '/cut-exchanges/E')['receipt']
        if actual_swap is None or actual_swap['exchange_id'] != exchange_id:
            raise AssertionError(actual_swap)
        lab.link.paused.set()
        lab.start_workshop()
        for s in set_ids:
            waiting = call(lab.fit_url, '/releases', request_for(s), (202,))
            if waiting['first_receipt'] is not None or waiting['pieces'] or waiting['exchange_id'] != exchange_id:
                raise AssertionError(waiting)
        unrelated = call(lab.fit_url, '/releases', request_for('W'), (201,))
        if unrelated['joints'][0]['actual'] != [10, 0]:
            raise AssertionError(unrelated)
        lab.link.paused.clear()
        recovered = call(lab.fit_url, '/exchanges/E')
        if recovered['state'] != 'swapped' or recovered['receipt'] != actual_swap:
            raise AssertionError(recovered)
        released = {}
        for s, source in (('U', 'V'), ('V', 'U')):
            expected_right = {'source_set_id': source, 'piece_id': 'B', 'handoff_id': records[source, 'B'][0]['handoff_id']}
            if recovered['allocations'][s] != expected_right:
                raise AssertionError(recovered)
            row = call(lab.fit_url, '/releases', request_for(s), (201,))
            facts = {p['root_slot']: (p['observation']['handoff'], p['trial_id']) for p in row['pieces']}
            if (facts != {'A': records[s, 'A'], 'B': records[source, 'B']}
                    or row['exchange_id'] != exchange_id or not row['first_receipt']
                    or row['joints'][0]['actual'] != [10, 0]):
                raise AssertionError(row)
            released[s] = row
    with Lab(directory).running() as lab:
        if call(lab.cut_url, execute, evidence) != actual_swap:
            raise AssertionError('changed exchange receipt')
        altered = {'exchange_id': 'E', 'participants': [{'set_id': 'U', 'piece_id': 'A'}, order['participants'][1]]}
        call(lab.fit_url, '/exchanges', altered, (409,))
        for s, row in released.items():
            if call(lab.fit_url, '/releases', request_for(s)) != row or call(lab.fit_url, '/releases/Q-' + s) != row:
                raise AssertionError(f'changed release for {s}')
    print(json.dumps({'exchange': actual_swap, 'releases': released}, ensure_ascii=False))


def competition(directory, swap_first):
    directory.mkdir()
    set_ids = ('U', 'V')
    order = {'exchange_id': 'E', 'participants': [{'set_id': s, 'piece_id': 'B'} for s in set_ids]}
    execute = '/cut-exchanges/E/execute'
    with Lab(directory).running() as lab:
        records = prepare(lab, tolerance=1)
        installed = call(lab.fit_url, '/exchanges', order, (201,))
        policy = installed['policy']
        if policy not in ('reserve', 'race'):
            raise AssertionError(installed)
        evidence = {'handoffs': {s: records[s, 'B'][0]['handoff_id'] for s in set_ids}}
        if not swap_first:
            head = call(lab.fit_url, '/releases', request_for('U'), (201,) if policy == 'race' else (202,))
            if policy == 'race':
                call(lab.cut_url, execute, evidence, (409,))
                tail = call(lab.fit_url, '/releases', request_for('V'), (201,))
                actual = [row['joints'][0]['actual'] for row in (head, tail)]
                settled = call(lab.fit_url, '/exchanges/E')
                if actual != [[11, 0], [9, 0]] or settled['state'] != 'original' or settled['receipt'] is not None:
                    raise AssertionError((head, tail, settled))
                print(json.dumps({'policy': policy, 'state': 'original', 'actual': actual}))
                return
            if head['first_receipt'] is not None:
                raise AssertionError(head)
        call(lab.cut_url, execute, evidence, (201,))
        swapped = call(lab.fit_url, '/exchanges/E')
        if swapped['state'] != 'swapped':
            raise AssertionError(swapped)
        actual = [call(lab.fit_url, '/releases', request_for(s), (201,))['joints'][0]['actual'] for s in set_ids]
        if actual != [[10, 0], [10, 0]]:
            raise AssertionError(actual)
        print(json.dumps({'policy': policy, 'state': 'swapped', 'actual': actual}))


def rejected_exchange(directory):
    directory.mkdir()
    with Lab(directory).running() as lab:
        prepare(lab, tolerance=0, shifts=((0, 0), (1, 1)))
        order = {'exchange_id': 'E', 'participants': [{'set_id': s, 'piece_id': 'B'} for s in ('U', 'V')]}
        refused = call(lab.fit_url, '/exchanges', order, (409,))
        for s in ('U', 'V'):
            original = call(lab.fit_url, '/releases', request_for(s), (201,))
            if original['joints'][0]['actual'] != [10, 0] or original.get('exchange_id'):
                raise AssertionError(original)
        print(json.dumps({'rejected': refused, 'original_displacements': [10, 10]}, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description='桥西工坊双套请求演练')
    parser.add_argument('mode', choices=('serve', 'baseline', 'verify', 'feature'))
    parser.add_argument('--host', choices=('127.0.0.1',), default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8060)
    parser.add_argument('--data-dir', type=Path, default=Path('.pointwise-workshop'))
    args = parser.parse_args()
    if args.mode == 'serve':
        args.data_dir.mkdir(parents=True, exist_ok=True)
        with Lab(args.data_dir).running() as lab:
            with relay(lab.fit_url, args.port, lab.cut_url) as gateway:
                print(server_url(gateway), flush=True)
                try:
                    gateway.serve_forever()
                except KeyboardInterrupt:
                    return
    else:
        if args.mode == 'verify' and check_project():
            raise SystemExit(1)
        with TemporaryDirectory(prefix='workshop-exchange-') as directory:
            root = Path(directory)
            if args.mode in ('baseline', 'verify'):
                baseline(root)
            else:
                incident = root / 'incident'
                incident.mkdir()
                feature(incident)
                competition(root / 'release-first', swap_first=False)
                competition(root / 'swap-first', swap_first=True)
                rejected_exchange(root / 'incompatible')


if __name__ == '__main__':
    main()
