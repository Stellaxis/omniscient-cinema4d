"""Summarize raw smoke counters without treating probes as stream frames."""
import json
import math
from pathlib import Path

OUT = Path(__file__).resolve().parent
runs = json.loads((OUT / 'sweep-commands.json').read_text())
def timing(values):
    values = sorted(v / 1e6 for v in values if v is not None)
    return dict(p50_ms=values[max(0, math.ceil(.5*len(values))-1)],
                p95_ms=values[max(0, math.ceil(.95*len(values))-1)], samples=len(values)) if values else None

rows = []
for run in runs:
    report = json.loads((OUT.parents[1] / run['summary']).read_text())
    frames = [row['frame_measurement'] for row in report.get('preflight_capture_attempts', [])
              if row.get('frame_measurement')]
    reasons = {}
    for frame in frames:
        for key, value in frame.get('fallbacks', {}).items():
            if value:
                name = key.removeprefix('post_draw_skip_')
                reasons[name] = reasons.get(name, 0) + value
    native = report.get('preflight_native_counters', {})
    split = report.get('split_read_time', {})
    point = 'prior' if run['mode'] == 'off' else 'post'
    hits = sum(frame.get('hits', 0) for frame in frames)
    assert report['package_sha256'] == json.loads((OUT / 'build-evidence.json').read_text())['archive_sha256']
    row = dict(mode=run['mode'], motion=run['motion'], status=report['status'],
        exit_code=run['exit_code'], frames=len(frames), hits=hits,
        hit_rate=hits / len(frames) if frames and run['mode'] != 'off' else None,
        fallbacks=len(frames)-hits if run['mode'] != 'off' else None,
        refusal_reasons=reasons,
        reason_scope='Per-frame native attempts; unarmed includes build35 refusal retries. Extra comparator probes excluded.',
        get=split.get(point + '_get'), conversion=split.get(point + '_conversion'),
        double_get=split.get('double_get'), double_conversion=split.get('double_conversion'),
        render_to_publish=report.get('render_to_publish_time'),
        accepted_render_to_publish=timing([f.get('render_to_publish_ns') for f in frames if f.get('hits')]),
        fallback_get=split.get('prior_get') if point == 'post' else None,
        fallback_conversion=split.get('prior_conversion') if point == 'post' else None,
        redraw_cancellations=sum('Redraw failed: OperationCancelledError' in line for line in
            (OUT.parents[1] / run['summary']).with_name('c4d.log').read_text(errors='replace').splitlines()),
        metal_assertions=len(report.get('metal_assertions', [])),
        native_read_count=native.get('read_' + point + '_reads'),
        byte_equal=native.get('post_draw_verify_equal') if run['mode'] != 'off' else None,
        byte_mismatch=native.get('post_draw_verify_mismatch') if run['mode'] != 'off' else None,
        execute_skips=native.get('post_draw_execute_skips') if run['mode'] != 'off' else None,
        loaded=report.get('loaded'), load_at_launch=report.get('load_average_1m_at_launch'),
        load_range=[min([r.get('load_average_1m', 0) for r in frames]),
                    max([r.get('load_average_1m', 0) for r in frames])] if frames else None,
        cleanup_errors=report.get('cleanup_errors'), summary=run['summary'])
    rows.append(row)
for row in rows:
    if row['mode'] not in ('delta0', 'delta6', 'delta10', 'delta14'):
        continue
    baseline = next(r for r in rows if r['mode'] == 'off' and r['motion'] == row['motion'])
    row['qualification_checks'] = dict(
        matched_off_get_p95_ms=baseline['get']['p95_ms'] if baseline['get'] else None,
        get_p95_within_plus_2_ms=bool(row['get'] and baseline['get'] and
            row['get']['p95_ms'] <= baseline['get']['p95_ms'] + 2),
        render_to_publish_p50_at_most_20_ms=bool(row['render_to_publish'] and
            row['render_to_publish']['p50_ms'] <= 20),
        hits_at_least_90_percent=bool(row['hit_rate'] is not None and row['hit_rate'] >= .9),
        zero_assertions=row['metal_assertions'] == 0,
        zero_byte_mismatches=row['byte_mismatch'] == 0)
    row['qualifies'] = all(value for key, value in row['qualification_checks'].items()
                           if key != 'matched_off_get_p95_ms')
qualified = [mode for mode in ('delta0', 'delta6', 'delta10', 'delta14')
             if all(r.get('qualifies', False) for r in rows if r['mode'] == mode)
             and sum(r['mode'] == mode for r in rows) == 2]
evidence = dict(rows=rows, qualified_modes=qualified,
    complete_sweep=len(rows) == 16 and all(r['frames'] >= 30 for r in rows),
    decision='D1 qualifies for a physical phone test' if qualified else 'D1 does not qualify for a physical phone test',
    defaults='unchanged; both experiments OFF',
    caveats=['Explicit GUI commands, not a 30 fps video-clock or phone presentation test.',
             'Loaded when any recorded one-minute load >8; unmatched time/load is a confounder.',
             'Last call per native read point per tick; subsequent comparator probes are excluded from latency samples.',
             'Byte equal/mismatch counters include back-to-back comparisons in double0.',
             'Stationary runs may have zero sampled comparisons; zero mismatches alone is not pixel-equivalence evidence.',
             'SDK draw-thread quiescence and generation detection do not provide a GPU fence.'])
(OUT / 'sweep-evidence.json').write_text(json.dumps(evidence, indent=2) + '\n')
print(evidence['decision'])
for row in rows:
    print(row['mode'], row['motion'], row['hits'], '/', row['frames'], row['get'], row['conversion'], row['render_to_publish'])
