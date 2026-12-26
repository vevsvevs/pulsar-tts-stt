"""Real native/Pulsar stage interoperability using verified offline resources."""
import json,re
from boot import install_frontend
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
    install_frontend()
    # Deliberately load every provider once in the test harness; production
    # creates only the resources selected in a particular user's config.
    p=PulsarText(DEFAULTS)
    native=Frontend(prepare('tts',text_only=True,text_stages=ALL_STAGES)/'model',stages=ALL_STAGES)
    count=0
    try:
        for selections in configurations():
            pipeline=Pipeline(dict(DEFAULTS,**selections),pulsar=p,native=native)
            prepared=[]
            for phrase in CASES:
                result=pipeline.prepare(phrase)
                assert result.strip() and len(result)<1000,(selections,phrase,result)
                assert not re.search(r'[0-9A-Za-z+]',result),(selections,phrase,result)
                if 'з+амок' in phrase:
                    assert 'за́мок' in result and 'замо́к' in result,(selections,result)
                if phrase.startswith('Все уже дома.'):
                    assert 'до́ма' in result,(selections,result)
                prepared.append(result)
            count+=1
            print('FRONTEND_MATRIX', ''.join(selections[k][0] for k in KEYS), json.dumps(prepared,ensure_ascii=False),flush=True)
    finally:
        native.close()
    assert count==2**len(KEYS)==64
    print('FRONTEND_MATRIX_OK',count,len(CASES),flush=True)


if __name__=='__main__':main()
