"""Static adapter input checks, run on initial build and each updater scan."""
import ast
import json
import re
import sys
import tarfile
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'runtime'))
from frontend_contract import verify_giga_catalog
from bake_conversation import verify_manifest
from install_profiles import FOLDER, SILERO_REV

REQUIRED={
 'russian_normalizer.py':('RussianNormalizer',{'normalize','_process_abbreviations','_process_adverbs','_process_plus_signs',
    '_process_initials_wrapper','_process_roman_centuries','_process_numeric_blocks','_process_introductory_vowels',
    '_load_stress_dictionary','_load_yo_dictionary','_apply_fix_match','_restore_case'}),
 'english_normalizer.py':('EnglishNormalizer',{'normalize'}),
 'sentence_boundary.py':('SentenceBoundaryDetector',{'add_chunk','finish'}),
 'vse_yoficator.py':('VseYoficator',{'process'}),
 'handler.py':('PiperEventHandler',{'handle_event','_handle_synthesize','_process_and_synthesize','_flush_buffer'}),
}


def profile_files():
    import prepare
    files = prepare.language_files()
    # install_language uses the Pulsar Voices dictionary, but install_profiles also
    # installs the original user.txt from this revision for Mitrokun RUAccent.
    files[FOLDER + 'user.txt'] = 'wyoming_piper/user.txt'
    return files


def validate_dictionary(data):
    n=0
    for line in data.decode('utf-8-sig').splitlines():
        word=line.split('#',1)[0].strip()
        if not word:continue
        # The pinned legacy dictionary contains this one post-vowel typo.
        # Its adapter maps it to the common pre-vowel representation.
        if word=='О+рдена': word='+Ордена'
        if not re.fullmatch(r'[а-яА-ЯёЁ+\-]+',word) or re.search(r'\+(?![аеёиоуыэюяАЕЁИОУЫЭЮЯ])',word):
            raise ValueError('Incompatible Pulsar Voices user dictionary entry')
        if '+' not in word and 'ё' not in word.lower():
            raise ValueError('Unmarked Pulsar Voices user dictionary entry')
        n+=1
    if not n:raise ValueError('Empty Pulsar Voices user dictionary')
    return n


def validate_fork(archive,rev):
    with tarfile.open(archive,'r:gz') as tar:
        for name,(cls,methods) in REQUIRED.items():
            member='espeak-ng-data-'+rev+'/'+FOLDER+name
            node=ast.parse(tar.extractfile(member).read())
            target=next((x for x in node.body if isinstance(x,ast.ClassDef) and x.name==cls),None)
            found={x.name for x in target.body if isinstance(x,(ast.FunctionDef,ast.AsyncFunctionDef))} if target else set()
            if methods-found:raise ValueError(f'Incompatible {name}: {sorted(methods-found)}')
            if name == 'handler.py':
                exports = {x.name for x in ast.walk(node) if isinstance(x, ast.FunctionDef)}
                exports.update(x.asname or x.name for x in ast.walk(node) if isinstance(x, ast.alias))
                if 'preprocess_text_for_stress' not in exports:
                    raise ValueError('Missing Mitrokun preprocess_text_for_stress')
    return True


def verify_edge(repo, files):
    if repo == 'ai-sage/GigaEdge-Models':
        verify_giga_catalog(files)
    elif repo == 'ai-sage/GigaEdge-LLM':
        verify_manifest({name.removeprefix('function_calling/') for name in files
                         if name.startswith('function_calling/')})
    else:
        raise ValueError(f'Unknown GigaEdge repository {repo}')


def catalog_report(pins=None):
    lock=json.loads((ROOT/'runtime/gigaedge_models.json').read_text())
    giga=lock['ai-sage/GigaEdge-Models']
    llm=lock['ai-sage/GigaEdge-LLM']
    for repo, item in lock.items():
        verify_edge(repo, item['files'])
    if pins is None: pins=json.loads((ROOT/'lite/sources.json').read_text())
    from ruaccent_models import validate
    small,_=validate(json.loads((ROOT/'runtime/ruaccent_models.json').read_text()))
    sdk=json.loads((ROOT/'lite/update_sources.json').read_text())['sdk']['revision']
    n=validate_dictionary((ROOT/'voices/alisa/user.txt').read_bytes())
    return (f'GigaEdge SDK {sdk[:12]}, TTS {giga["revision"][:12]}, Conversation {llm["revision"][:12]}. '
            f'Конвейеры Alisa и GigaEdge — GigaEdge, Mitrokun {pins["normalizer"]["rev"][:12]} с RUAccent Small {small[:12]}, '
            f'Mitrokun {SILERO_REV[:12]} с Silero Stress. Словарь Pulsar Voices — {n} записей.')


if __name__=='__main__':
    print(catalog_report())
    if len(sys.argv)>1: validate_fork(sys.argv[1],sys.argv[2])
