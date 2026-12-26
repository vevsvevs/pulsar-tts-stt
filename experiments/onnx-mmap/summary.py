"""Validate all rows, never count a failed inference as an optimization."""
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
failed=False
for suite,group in rows.items():
    print('\n##',suite)
    for r in group:
        if r['error']:
            print(r['variant'],r['onnx_mode'],'ERROR',r['error'])
            failed=True
            continue
        med=lambda ts,k: statistics.median(t[k] for t in ts)
        print(r['variant'],r['onnx_mode'],r['run_repeat'],'pressure',r['pressure_mib'],
              'ready',r['ready']['process']['Pss'],'warm',r['warm']['process']['Pss'],
              'anon after trim',r['after_trim']['process']['Pss_Anon'],
              'PSS after trim',r['after_trim']['process']['Pss'],
              'mapped',r['after_trim']['mapped_derived_mib'],
              'cgroup working set after trim', r['after_trim']['cgroup_mib']['working_set_bytes'],
              'cgroup total after trim',r['after_trim']['cgroup_mib']['usage_bytes'],
              'load',r.get('start_seconds'),'median latency',med(r['turns'],'seconds'),
              'events',r['after_trim'].get('events'))
        if r['onnx_mode']=='external-load':
            baseline=next((b for b in group if b['onnx_mode']=='baseline' and not b['error']
                          and b['pressure_mib']==r['pressure_mib'] and b['run_repeat']==r['run_repeat']
                          and (suite=='alisa' or b['variant']==r['variant'])),None)
            assert baseline is not None
            if suite=='alisa':
                equal=r['normalizer']==baseline['normalizer']
                hashes=sum(t['audio_sha256']==bt['audio_sha256'] for t,bt in zip(r['turns'],baseline['turns']))
                print('normalization identical',equal,'waveforms exact',hashes,'/',len(r['turns']))
            else:
                equal=[t['text'] for t in r['turns']]==[t['text'] for t in baseline['turns']]
                equal=equal and r['transcripts_equal'] and baseline['transcripts_equal']
                print('transcripts identical',equal)
            if not equal or not r['after_trim']['mapped_derived_mib']>=1:
                failed=True
        events=r['after_trim'].get('events',{})
        if events.get('oom_kill',0)>0:
            failed=True
    assert any(r['onnx_mode']=='external-load' for r in group)
print('\nSessions serialized and reloaded by installed ONNX Runtime:',len(sessions))
for s in sessions: print(s)
raise SystemExit(int(failed))
