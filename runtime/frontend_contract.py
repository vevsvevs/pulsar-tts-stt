"""Versioned application-level stage interface, independent of acoustic models."""
from itertools import product

SCHEMA = 3
PROVIDERS = {
    'frontend_normalizer': ('pulsar', 'gigaedge'),
    'frontend_foreign': ('pulsar', 'gigaedge'),
    'frontend_accent': ('silero', 'gigaedge', 'ruaccent'),
}
STAGES = (('frontend_normalizer', 'n'), ('frontend_foreign', 'f'), ('frontend_accent', 's'))
KEYS = tuple(PROVIDERS)
DEFAULTS = {k: choices[0] for k, choices in PROVIDERS.items()}
# Keep contextual rules, candidate readings, priorities, classifier(s), their
# vocabulary and class labels together. All other stages use the shared text contract.
GIGA_FILES = {
    'n': {'abbreviations.tsv', 'government.tsv', 'morph.dict', 'nouns.tsv', 'readings.tsv',
          'units.tsv', 'words.tsv', 'stress.dict', 'yo.dict', 'yo_extra.tsv'},
    'f': {'english.dict'},
    's': {'yo.dict', 'yo_extra.tsv', 'homographs.tsv', 'homographs_priors.tsv', 'homographs.onnx', 'homographs.data',
          'homographs.dict', 'homographs_variants.tsv', 'homographs_vocab.txt',
          'homographs2.onnx', 'homographs2_vocab.txt',
          'stress.dict', 'stress_overrides.tsv', 'hyphen.tsv',
          'stress.onnx', 'stress_vocab.txt'},
}
# Speech-specific tables live in the same pinned package, with no second
# copy of the hyphen rules when text and voice use them together.
VOICE_FILES = {'e_to_eh.tsv', 'no_pause_words.txt', 'hyphen.tsv'}
ALL_STAGES = ''.join(code for _, code in STAGES)


def configurations():
    for values in product(*PROVIDERS.values()):
        yield dict(zip(KEYS, values))


def native_stages(cfg):
    return ''.join(code for key, code in STAGES if cfg[key] == 'gigaedge')


def needs_pulsar(cfg):
    return cfg['frontend_accent'] == 'silero' or 'pulsar' in (cfg['frontend_normalizer'], cfg['frontend_foreign'])


def verify_giga_catalog(catalog):
    names = {path.rsplit('/',1)[1] for path in catalog if path.startswith('tts/model/text/')}
    need = VOICE_FILES.union(*GIGA_FILES.values())
    missing=need-names
    if missing:
        raise ValueError('Missing GigaEdge frontend resources: '+', '.join(sorted(missing)))
    # New resources need an explicit stage assignment; never drop them silently.
    unknown=names-need
    if unknown:
        raise ValueError('Unclassified GigaEdge frontend resources: '+', '.join(sorted(unknown)))
    return need
