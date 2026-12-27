"""Pin official GigaEdge SDK model parts and their exact SHA256 at a HF revision.

Run only in build CI; runtime will use the reviewed manifest, not an unpinned hub.
"""
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import urllib.parse
import urllib.request

REPOS = {
    'ai-sage/GigaEdge-Models': ('tts/', 'core/', 'offline_assistant/'),
    'ai-sage/GigaEdge-LLM': ('function_calling/',),
}


def get(url):
    with urllib.request.urlopen(url, timeout=90) as r:
        if not r.url.startswith('https://'):
            raise ValueError('Expected HTTPS')
        return r.read()


def main():
    out = Path('gigaedge-pins')
    out.mkdir(exist_ok=False)
    manifest = {}
    for repo, prefixes in REPOS.items():
        root = 'https://huggingface.co/' + repo
        api = 'https://huggingface.co/api/models/' + repo
        latest = json.loads(get(api + '?blobs=true'))
        rev = latest['sha']
        assert re.fullmatch('[a-f0-9]{40}', rev)
        info = json.loads(get(api + '/revision/' + rev + '?blobs=true'))
        assert info['sha'] == rev
        group = {'revision': rev, 'files': {}}
        for f in info['siblings']:
            name = f['rfilename']
            if not name.startswith(prefixes):
                continue
            path = PurePosixPath(name)
            if path.is_absolute() or '..' in path.parts or not re.fullmatch(r'[A-Za-z0-9_.\-/]+',name):
                raise ValueError('Unexpected asset path')
            size = f['size']
            digest = f.get('lfs', {}).get('sha256') if f.get('lfs') else None
            if digest is None or path.name in ('config.yaml', 'meta.json', 'voice.json', 'NOTICE'):
                if size > 16 * 1024 * 1024:
                    raise ValueError('Large asset lacks an upstream SHA256')
                data = get(root + '/resolve/' + rev + '/' + urllib.parse.quote(name, safe='/'))
                assert len(data) == size
                calculated = hashlib.sha256(data).hexdigest()
                if digest is not None and digest != calculated:
                    raise ValueError('Asset SHA256 mismatch')
                digest = calculated
                if path.name in ('config.yaml', 'meta.json', 'voice.json', 'NOTICE'):
                    target = out / repo.split('/')[-1] / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
                    print(name, data.decode('utf-8'), sep='\n')
            assert re.fullmatch('[a-f0-9]{64}',digest) and type(size) is int and 0 <= size <= 2_000_000_000
            group['files'][name] = {'sha256': digest, 'size': size}
        assert group['files']
        manifest[repo] = group
    (out / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    print('MODEL_LOCK', json.dumps(manifest, separators=(',',':')))

if __name__ == '__main__':
    main()
