"""Real native/Pulsar stage interoperability using verified offline resources."""
import gc,json,re
from pathlib import Path
from ruaccent_models import load_small
from frontend_contract import KEYS,configurations,ALL_STAGES
from frontend_pipeline import Pipeline,canonical
from pulsar_text import PulsarText
from experiment_frontend import Frontend
from gigaedge_models import prepare
from settings import DEFAULTS

CASES=(
    'Перед нами старинный замок. Закрой замок на двери.',
    'Мы уже дома. Красивые дома стоят у реки.',
    'Всё ещё дома? Елка и ёж. Купи муку.',
    'Включи свет на 25 процентов. Температура 21,5 °C.',
    'Проверь Bluetooth и YouTube.',
    'Проверь з+амок и зам+ок.',
    'Слово метаверсификация.',
    'Все уже дома. Дети будут дома, пока строятся дома.',
    'Съешь ещё мягких французских булок.',
)


def main():
    small=load_small(1)
    # Deliberately load every provider once in the test harness; production
    # creates only the resources selected in a particular user's config.
    p=PulsarText(DEFAULTS)
    native=Frontend(prepare('tts',text_only=True,text_stages=ALL_STAGES)/'model',stages=ALL_STAGES)
    count=0
    expected={}
    original_native_threads=len(list(Path(f'/proc/{native.process.pid}/task').iterdir()))
    try:
        for selections in configurations():
            pipeline=Pipeline(dict(DEFAULTS,**selections),pulsar=p,native=native,ruaccent=small)
            prepared=[]
            for phrase in CASES:
                result=pipeline.prepare(phrase)
                assert result.strip() and len(result)<1000,(selections,phrase,result)
                assert not re.search(r'[0-9A-Za-z+]',result),(selections,phrase,result)
                if 'з+амок' in phrase:
                    assert 'за́мок' in result and 'замо́к' in result,(selections,result)
                if phrase.startswith('Все уже дома.') and selections['frontend_accent']=='silero':
                    assert 'до́ма' in result,(selections,result)
                prepared.append(result)
            count+=1
            print('FRONTEND_MATRIX', ''.join(selections[k][0] for k in KEYS), json.dumps(prepared,ensure_ascii=False),flush=True)
            if selections=={k:DEFAULTS[k] for k in KEYS} or set(selections.values())=={'gigaedge'}:
                expected[selections[KEYS[0]]]=prepared
    finally:
        native.close()
    assert count==12
    print('FRONTEND_MATRIX_OK',count,len(CASES),flush=True)
    # Release the matrix fixtures before allocating new model sessions.
    del pipeline,p,native,small
    gc.collect()
    cfg=dict(DEFAULTS,frontend_threads=2)
    p2=PulsarText(cfg)
    assert p2.a._get_model_preds.net.get_session_options().intra_op_num_threads==2
    assert p2.h.model.net.get_session_options().intra_op_num_threads==2
    pipe=Pipeline(cfg,pulsar=p2)
    assert [pipe.prepare(text) for text in CASES]==expected['pulsar']
    del pipe,p2
    gc.collect()
    cfg=dict(DEFAULTS,**dict.fromkeys(KEYS,'gigaedge'),frontend_threads=2)
    pipe=Pipeline(cfg)
    try:
        threads=len(list(Path(f'/proc/{pipe.native.process.pid}/task').iterdir()))
        assert threads>original_native_threads,(threads,original_native_threads)
        assert [pipe.prepare(text) for text in CASES]==expected['gigaedge']
    finally:
        pipe.close()
    print('FRONTEND_CPU_THREADS_OK',flush=True)


if __name__=='__main__':main()
