"""Read-only WS36 phone/host event join; retain original one-based log lines."""
import hashlib
import json
from collections import Counter
from pathlib import Path

MAYA = Path('/Users/raphael/Documents/GitHub/Omniscient/omniscient-maya')
BENCH = MAYA / 'output/acceptance/latency-bench-24/session-e10c-any-1/002-c4d-b42-robustness-attempt1'
SESSION = MAYA / 'output/helper-rc-04h/isolated/session-e10c-any-1/session-002'
OUT = Path(__file__).resolve().parents[1] / 'output/ws36/phone-evidence.json'


def rows(path, wrapped=False):
    return [(line, json.loads(text).get('row', {}) if wrapped else json.loads(text))
            for line, text in enumerate(path.read_text().splitlines(), 1)]


def key(row):
    payload = row.get('payload', {})
    return row.get('event'), payload.get('type'), payload.get('clientSendEpochNs')


def main():
    paths = [BENCH / 'live-measurements.jsonl', SESSION / 'fault-controls-dispatched.jsonl',
             SESSION / 'fault-controls-applied.jsonl', SESSION / 'helper.log',
             SESSION / 'c4d-state.json', BENCH / 'overflow-barrier-order-fault.json']
    sends = [(line, row) for line, row in rows(paths[0], True)
             if row.get('kind') == 'fault_control_send']
    dispatch = rows(paths[1])
    applied = rows(paths[2])
    identities = {key(row): row['identity'] for _, row in sends}
    joined_dispatch = [(line, row) for line, row in dispatch if key(row) in identities]
    joined_applied = [(line, row) for line, row in applied if key(row) in identities]
    events = []
    for stamp, identity in sorted(identities.items(), key=lambda item: item[1]):
        if identity < 1101:
            continue
        event_sends = [(line, row) for line, row in sends if key(row) == stamp]
        event_dispatch = [(line, row) for line, row in dispatch if key(row) == stamp]
        event_applied = [(line, row) for line, row in applied if key(row) == stamp]
        events.append(dict(identity=identity, event=stamp[0], type=stamp[1], send_epoch_ns=stamp[2],
            send_lines=[line for line, _ in event_sends], payload=event_sends[0][1]['payload'],
            dispatch=[dict(line=line, stage=row['stage'], success=row['success'], message=row['message'])
                      for line, row in event_dispatch],
            applications=[dict(line=line, success=row['success'], applied_at=row['applied_at'])
                          for line, row in event_applied],
            other_same_numeric_event_applications=[dict(line=line, stamp=key(row))
                for line, row in applied if row.get('event') == stamp[0] and key(row) != stamp]))
    result = dict(sources=[dict(path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())
                           for path in paths],
        join_key=['controlEventId', 'type', 'clientSendEpochNs'],
        session_dispatch_stages=dict(Counter(row['stage'] for _, row in dispatch)),
        script_dispatch_stages=dict(Counter(row['stage'] for _, row in joined_dispatch)),
        script_application_count=len(joined_applied), events=events,
        exceptions=[dict(line=line, **row) for line, row in dispatch
                    if row['stage'] == 'dispatch_exception'])
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(dict(output=str(OUT),
        authoritative=[dict(identity=e['identity'], event=e['event'],
            received=sum(r['stage'] == 'received' for r in e['dispatch']),
            success_applications=sum(r['success'] for r in e['applications']))
            for e in events if e['type'] != 'cam_fps'],
        exceptions=[r['line'] for r in result['exceptions']]), indent=2))


if __name__ == '__main__':
    main()
