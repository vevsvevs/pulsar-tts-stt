"""Check both web pages in Chrome without starting speech services."""
import html
from pathlib import Path
import subprocess
import tempfile


CHECK = """
<script>
window.addEventListener('load', () => {
  try {
    for (const frame of document.querySelectorAll('iframe')) {
      const doc = frame.contentDocument, width = Number(frame.width);
      const {page, mode} = frame.dataset;
      const check = (ok, name) => { if (!ok) throw Error(page + ' ' + mode + ' ' + width + 'px: ' + name); };
      const box = e => e.getBoundingClientRect();
      const heading = doc.querySelector('main > header > h1');
      const back = doc.querySelector('main > header > a.back');
      check(heading?.textContent === 'Pulsar TTS/STT' && back, 'app header');
      const title = box(heading), button = box(back);
      check(title.width > 0 && title.height > 0 && title.bottom <= box(doc.querySelector('nav')).top,
            'title above tabs');
      if (mode === 'ingress') {
        check(back.getAttribute('href') === '/config/app/1234abcd_pulsar_tts_stt_dev/info' &&
              back.target === '_top', 'Home Assistant destination');
        check(!back.hidden && button.width >= 44 && button.height >= 44 &&
              frame.contentWindow.getComputedStyle(back).visibility === 'visible', 'visible back button');
        check(button.left >= 0 && button.right <= title.left &&
              Math.abs(button.top + button.height/2 - title.top - title.height/2) < 1,
              'back button left of title');
      } else {
        check(back.hidden && !back.hasAttribute('href') && !button.width && !button.height,
              'no standalone back button');
      }
      if (page === 'settings') {
        // The form starts hidden. Render it before checking its width.
        const profiles = {
          gigaedge: {label:'GigaEdge',hint:'Штатная обработка текста GigaEdge.'},
          ruaccent: {label:'Mitrokun · RUAccent Small',hint:'Выбирает ударения по контексту.'},
          silero: {label:'Mitrokun · Silero Stress',hint:'Требует меньше памяти, чем RUAccent Small.'}
        };
        frame.contentWindow.show({
          choices:{frontend_profiles:profiles,threads:[1],voices:['Alisa'],modes:[],stt_models:[]},
          settings:{frontend_profile:'silero',gigaedge_frontend_profile:'ruaccent',stt_replacements:[]}
        });
        const alisa = doc.getElementById('frontend_profile');
        const giga = doc.getElementById('gigaedge_frontend_profile');
        check(alisa.value === 'silero' && giga.value === 'ruaccent', 'separate text profiles');
        check(box(alisa).width > 0 && box(giga).top >= box(alisa).bottom, 'stacked text profiles');
        check(doc.getElementById('gigaProfileHint').textContent.includes('два конвейера'), 'separate workers');
        check(doc.documentElement.scrollWidth <= width, 'horizontal overflow');
        alisa.value = giga.value;
        alisa.onchange();
        check(doc.getElementById('gigaProfileHint').textContent.includes('один раз'), 'shared worker');
        continue;
      }
      frame.contentWindow.render({components:[
        {name:'tts', label:'GigaEdge · мужской · Обработка текста', state:'idle'},
        {name:'stt', label:'GigaAM v4 E2E RNN-T', state:'unloaded'},
        {name:'conversation', state:'disabled'}
      ]});
      const cells = Array.from(doc.querySelectorAll('.summary-facts > div'), box);
      const cols = width > 770 ? 4 : 2;
      check(cells.length === 6, 'summary metrics');
      cells.forEach((cell, i) => {
        check(cell.x === cells[i % cols].x && cell.y === cells[i - i % cols].y, 'cell ' + i);
        if (i % cols) check(cell.left >= cells[i-1].right, 'column ' + i);
        if (i >= cols) check(cell.top >= cells[i-cols].bottom, 'row ' + i);
      });
      const headers = doc.querySelectorAll('.model-header');
      check(headers.length === 3, 'model cards');
      headers.forEach((header, i) => {
        const title = box(header.querySelector('h2')), model = box(header.querySelector('.muted'));
        const state = box(header.querySelector('.state'));
        if (i < 2) check(model.height && model.top >= title.bottom, 'model below title');
        else check(!model.height, 'empty model name');
        const center = (title.top + (model.height ? model.bottom : title.bottom)) / 2;
        check(state.left >= title.right && Math.abs(state.top + state.height/2 - center) < 1,
              'status position ' + i);
      });
      check(doc.documentElement.scrollWidth <= width, 'horizontal overflow');
    }
    document.body.textContent = 'MONITOR_LAYOUT_OK';
  } catch (error) {
    document.body.textContent = String(error);
  }
});
</script>
"""


def main():
    runtime = Path(__file__).resolve().parents[1] / 'runtime'
    # Frame widths also work when headless Chrome enforces a minimum window width.
    frames = []
    for name in ('monitor', 'settings'):
        source = (runtime / f'{name}.html').read_text(encoding='utf-8')
        source = source.replace('<head>', '<head><script>window.fetch=()=>new Promise(()=>{})</script>', 1)
        # Match AppLink.render for a repository-prefixed Dev installation.
        ingress = source.replace('data-ha-back hidden', 'href="/config/app/1234abcd_pulsar_tts_stt_dev/info"', 1)
        for mode, markup in (('standalone', source), ('ingress', ingress)):
            for width in (1024, 375):
                frames.append(f'<iframe width="{width}" height="850" data-page="{name}" data-mode="{mode}" '
                              f'srcdoc="{html.escape(markup)}"></iframe>')
    with tempfile.TemporaryDirectory() as tmp:
        page = Path(tmp) / 'layout.html'
        page.write_text('<!doctype html><meta charset="utf-8"><body>' + ''.join(frames) + CHECK, encoding='utf-8')
        result = subprocess.run([
            'google-chrome', '--headless', '--disable-gpu', '--disable-background-networking',
            '--no-first-run', '--no-default-browser-check', f'--user-data-dir={tmp}/profile',
            '--dump-dom', page.as_uri()
        ], capture_output=True, text=True, timeout=40)
        if result.returncode or '<body>MONITOR_LAYOUT_OK</body>' not in result.stdout:
            raise RuntimeError(result.stdout[-500:] + result.stderr[-500:])
    print('MONITOR_LAYOUT_OK')


if __name__ == '__main__':
    main()
