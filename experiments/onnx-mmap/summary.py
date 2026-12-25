import json
from pathlib import Path
import statistics
root=Path('/results')
rows={}
for suite in ('alisa','stt'):
    rows[suite]=[json.loads(x) for x in (root/(suite+'.jsonl')).read_text().splitlines()]
    rows[suite]=[r for r in rows[suite] if r.get('onnx_mode')]
sessions=[json.loads(x) for x in (root/'external-sessions.jsonl').read_text().splitlines()]
assert sessions
for suite,group in rows.items():
    print('\n##',suite)
    for r in group:
        if r['error']:
            print(r['variant'],r['onnx_mode'],'ERROR',r['error'])
            raise SystemExit(1)
        med=lambda ts,k: statistics.median(t[k] for t in ts)
        print(r['variant'],r['onnx_mode'],r.get('repeat'),'ready',r['ready']['process']['Pss'],
              'warm',r['warm']['process']['Pss'],'anon',r['warm']['process']['Pss_Anon'],
              'after_trim',r['after_trim']['process']['Pss'],
              'mapped',r['after_trim']['mapped_derived_mib'],
              'load',r.get('start_seconds'),'median latency',med(r['turns'],'seconds'))
        if r['onnx_mode']=='external-load':
            baseline=next(b for b in group if b['onnx_mode']=='baseline' and
                          (suite=='alisa' or b['variant']==r['variant']))
            if suite=='alisa':
                assert r['normalizer']==baseline['normalizer']
            else:
                assert [t['text'] for t in r['turns']]==[t['text'] for t in baseline['turns']]
    assert any(r['onnx_mode']=='external-load' for r in group)
print('\nSessions serialized and reloaded by installed ONNX Runtime:',len(sessions))
for s in sessions: print(s)
