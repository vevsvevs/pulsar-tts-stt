"""Measure the actual dashboard in Chrome, without starting speech services."""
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
      const check = (ok, name) => { if (!ok) throw Error(width + 'px: ' + name); };
      frame.contentWindow.render({components:[
        {name:'tts', label:'GigaEdge · мужской · Обработка текста', state:'idle'},
        {name:'stt', label:'GigaAM v4 E2E RNN-T', state:'unloaded'},
        {name:'conversation', state:'disabled'}
      ]});
      const box = e => e.getBoundingClientRect();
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
    source = (Path(__file__).resolve().parents[1] / 'runtime/monitor.html').read_text(encoding='utf-8')
    source = source.replace('<head>', '<head><script>window.fetch=()=>new Promise(()=>{})</script>', 1)
    # Frame widths also work when headless Chrome enforces a minimum window width.
    frames = ''.join(f'<iframe width="{w}" height="850" srcdoc="{html.escape(source)}"></iframe>'
                     for w in (1024, 375))
    with tempfile.TemporaryDirectory() as tmp:
        page = Path(tmp) / 'layout.html'
        page.write_text('<!doctype html><meta charset="utf-8"><body>' + frames + CHECK, encoding='utf-8')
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
