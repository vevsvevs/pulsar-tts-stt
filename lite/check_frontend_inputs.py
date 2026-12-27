"""Static adapter input checks, run on initial build and each updater scan."""
import ast
import json
import re
import sys
import tarfile
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'runtime'))
from frontend_contract import SCHEMA,STAGES,verify_giga_catalog

REQUIRED={
 'russian_normalizer.py':('RussianNormalizer',{'_process_abbreviations','_process_adverbs','_process_plus_signs',
    '_process_initials_wrapper','_process_roman_centuries','_process_numeric_blocks','_process_introductory_vowels',
    '_load_stress_dictionary','_load_yo_dictionary','_apply_fix_match','_restore_case'}),
 'english_normalizer.py':('EnglishNormalizer',{'normalize'}),
 'vse_yoficator.py':('VseYoficator',{'process'}),
 'handler.py':('PiperEventHandler',{'handle_event','_process_and_synthesize','_flush_buffer'}),
}


def validate_dictionary(data):
    n=0
    for line in data.decode('utf-8-sig').splitlines():
        word=line.split('#',1)[0].strip()
        if not word:continue
        # The pinned legacy dictionary contains this one post-vowel typo.
        # Its adapter maps it to the common pre-vowel representation.
        if word=='О+рдена': word='+Ордена'
        if not re.fullmatch(r'[а-яА-ЯёЁ+\-]+',word) or re.search(r'\+(?![аеёиоуыэюяАЕЁИОУЫЭЮЯ])',word):
            raise ValueError('Incompatible Pulsar user dictionary entry')
        if '+' not in word and 'ё' not in word.lower():
            raise ValueError('Unmarked Pulsar user dictionary entry')
        n+=1
    if not n:raise ValueError('Empty Pulsar user dictionary')
    return n


def validate_fork(archive,rev):
    with tarfile.open(archive,'r:gz') as tar:
        for name,(cls,methods) in REQUIRED.items():
            member='espeak-ng-data-'+rev+'/wyoming_piper_accent/2.0+/'+name
            node=ast.parse(tar.extractfile(member).read())
            target=next((x for x in node.body if isinstance(x,ast.ClassDef) and x.name==cls),None)
            found={x.name for x in target.body if isinstance(x,(ast.FunctionDef,ast.AsyncFunctionDef))} if target else set()
            if methods-found:raise ValueError(f'Incompatible {name}: {sorted(methods-found)}')
    return True


def catalog_report(pins=None):
    lock=json.loads((ROOT/'runtime/gigaedge_models.json').read_text())
    giga=lock['ai-sage/GigaEdge-Models']
    verify_giga_catalog(giga['files'])
    if pins is None: pins=json.loads((ROOT/'lite/sources.json').read_text())
    from ruaccent_models import validate
    small,_=validate(json.loads((ROOT/'runtime/ruaccent_models.json').read_text()))
    sdk=json.loads((ROOT/'lite/update_sources.json').read_text())['sdk']['revision']
    n=validate_dictionary((ROOT/'voices/alisa/user.txt').read_bytes())
    return f'Frontend v{SCHEMA}: {len(STAGES)} blocks; RUAccent Small {small[:12]}; Alisa/Mitrokun {pins["normalizer"]["rev"][:12]}, {n} user entries; GigaEdge SDK {sdk[:12]}, resources {giga["revision"][:12]}'


if __name__=='__main__':
    print(catalog_report())
    if len(sys.argv)>1: validate_fork(sys.argv[1],sys.argv[2])
