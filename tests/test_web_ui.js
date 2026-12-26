// Offline DOM smoke test: no browser or network dependency in CI.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = name => fs.readFileSync(path.join(__dirname, '..', 'runtime', name), 'utf8');
const script = html => html.match(/<script>([\s\S]*)<\/script>/)[1];
const settings = source('settings.html');
const expected = ['frontend_normalizer','frontend_foreign','frontend_yo','frontend_homographs','frontend_dictionary','frontend_stress'];
const selectors = [...settings.matchAll(/<select name="(frontend_[^"]+)"[^>]*>(.*?)<\/select>/g)];
assert.deepEqual(selectors.map(m=>m[1]), expected);
for (const [,name,html] of selectors) {
  assert.deepEqual([...html.matchAll(/<option value="([^"]+)"/g)].map(m=>m[1]), ['pulsar','gigaedge'], name);
}
assert(!settings.includes('id="preset"'));
assert(!settings.includes('frontend_homograph_rules'));
assert(!settings.includes('frontend_homograph_model'));
assert(settings.includes('name="frontend_pulsar_rules"'));
for(const name of ['TextNormalizer','EnglishReader','HomoSolver','HomographModel','StressDict','Accentor','StressModel']) assert(settings.includes(name),name);
new vm.Script(script(settings));

class Element {
  constructor(tag){this.tagName=tag;this.children=[];this.style={};this.textContent='';}
  append(...items){this.children.push(...items);}
  replaceChildren(...items){this.children=items;}
  words(){return [this.textContent,...this.children.map(x=>typeof x==='string'?x:x.words())].join(' ');}
}
async function check(pss) {
  const ids = new Map(['summary','models','updated'].map(id=>[id,new Element('section')]));
  const MiB = 1048576;
  const row = (name, model_family) => ({name, model_family, state:'unloaded', pss_bytes:0, rss_bytes:0, idle_seconds:1});
  const data = {timestamp:0, uptime_seconds:1,
    container:{usage_bytes:100*MiB,limit_bytes:200*MiB}, gateway:{pss_bytes:MiB,rss_bytes:MiB},
    engines:{pss_bytes:pss==null?null:pss*MiB,rss_bytes:43*MiB},
    components:[{name:'tts',models:[row('tts','Alisa'),row('tts','GigaEdge')]},row('stt'),row('conversation'),
      {name:'frontend',state:'idle',pid:42,pss_bytes:pss==null?null:pss*MiB,rss_bytes:43*MiB,idle_seconds:0}]};
  vm.runInNewContext(script(source('monitor.html')), {
    document:{createElement:tag=>new Element(tag),getElementById:id=>ids.get(id)},
    fetch:async()=>({ok:true,json:async()=>data}),setTimeout:()=>0
  });
  await new Promise(resolve=>setImmediate(resolve));
  const summary=ids.get('summary').words();
  assert(summary.includes(`Текстовый конвейер · ${pss==null?'RSS':'PSS'}`));
  assert(summary.includes(`${pss==null?'43.0':pss.toFixed(1)} МиБ`));
  assert(summary.includes('без автовыгрузки'));
  assert.equal(ids.get('models').children.length,4);
  assert(!ids.get('models').words().includes('текстовый конвейер'));
  assert(!summary.includes('До выгрузки'));
  assert(ids.get('updated').textContent.includes('Обновлено'));
}
(async()=>{await check(32);await check(null);console.log('WEB_UI_SIX_GROUPS_OK');})().catch(err=>{console.error(err);process.exit(1);});
