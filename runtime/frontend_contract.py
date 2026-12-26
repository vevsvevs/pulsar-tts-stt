"""Versioned application-level stage interface, independent of acoustic models."""
from itertools import product

SCHEMA = 2
PROVIDERS = ('pulsar', 'gigaedge')
STAGES = (
    ('frontend_normalizer', 'n'),
    ('frontend_foreign', 'f'),
    ('frontend_yo', 'y'),
    ('frontend_homographs', 'h'),
    ('frontend_dictionary', 'd'),
    ('frontend_stress', 'u'),
)
KEYS = tuple(k for k, _ in STAGES)
DEFAULTS = dict.fromkeys(KEYS, 'pulsar')
# Keep contextual rules, candidate readings, priorities, classifier(s), their
# vocabulary and class labels together. All other stages use the shared text contract.
GIGA_FILES = {
    'n': {'abbreviations.tsv', 'government.tsv', 'morph.dict', 'nouns.tsv', 'readings.tsv',
          'units.tsv', 'words.tsv', 'stress.dict', 'yo.dict', 'yo_extra.tsv'},
    'f': {'english.dict'},
    'y': {'yo.dict', 'yo_extra.tsv'},
    'h': {'homographs.tsv', 'homographs_priors.tsv', 'homographs.onnx', 'homographs.data',
          'homographs.dict', 'homographs_variants.tsv', 'homographs_vocab.txt',
          'homographs2.onnx', 'homographs2_vocab.txt'},
    'd': {'stress.dict', 'stress_overrides.tsv', 'hyphen.tsv', 'e_to_eh.tsv'},
    'u': {'stress.onnx', 'stress_vocab.txt'},
}
ALL_STAGES = ''.join(code for _, code in STAGES)


def configurations():
    for values in product(PROVIDERS, repeat=len(KEYS)):
        yield dict(zip(KEYS, values))


def native_stages(cfg):
    return ''.join(code for key, code in STAGES if cfg[key] == 'gigaedge')


def needs_fork(cfg):
    return any(cfg[k] == 'pulsar' for k in ('frontend_normalizer','frontend_foreign','frontend_yo','frontend_dictionary'))


def verify_giga_catalog(catalog):
    names = {path.rsplit('/',1)[1] for path in catalog if path.startswith('tts/model/text/')}
    need = set().union(*GIGA_FILES.values())
    missing=need-names
    if missing:
        raise ValueError('Missing GigaEdge frontend resources: '+', '.join(sorted(missing)))
    # New resources need an explicit stage assignment; never drop them silently.
    unknown=names-need-{'no_pause_words.txt'}
    if unknown:
        raise ValueError('Unclassified GigaEdge frontend resources: '+', '.join(sorted(unknown)))
    return need
