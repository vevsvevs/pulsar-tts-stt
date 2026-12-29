// Offline DOM smoke test: no browser or network dependency in CI.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = name => fs.readFileSync(path.join(__dirname, '..', 'runtime', name), 'utf8');
const script = html => html.match(/<script>([\s\S]*)<\/script>/)[1];
const settings = source('settings.html');
const expected = ['frontend_profile'];
const selectors = [...settings.matchAll(/<select name="(frontend_[^"]+)"[^>]*>(.*?)<\/select>/g)].filter(m=>m[1]!=='frontend_threads');
assert.deepEqual(selectors.map(m=>m[1]), expected);
for (const [,name,html] of selectors) {
  assert.deepEqual([...html.matchAll(/<option value="([^"]+)"/g)].map(m=>m[1]), ['gigaedge','ruaccent','silero'], name);
}
for (const name of ['diagnostics', 'log_dialogues', 'log_tts_text']) {
  assert(settings.includes('<input id="'+name+'" name="'+name+'" type="checkbox">'));
}
assert(!settings.includes('id="preset"'));
assert(!settings.includes('frontend_homograph_rules'));
assert(!settings.includes('frontend_homograph_model'));
assert(!settings.includes('frontend_pulsar_rules'));
assert(!settings.includes('clearToken'));
assert(!settings.includes('tokenHint'));
assert.equal([...settings.matchAll(/Выгрузка при простое, мин/g)].length,3);
for (const name of ['tts','stt','conversation']) assert(settings.includes('name="'+name+'" aria-label='));
assert(settings.includes('name="frontend_threads"'));
assert(!settings.includes('frontend_unload_with_tts'));
assert(settings.includes('Текстовый конвейер Alisa'));
assert(!settings.includes('Включён</label>'));
for(const name of ['GigaEdge','Mitrokun · Silero Stress','Mitrokun · RUAccent Small']) assert(settings.includes(name),name);
for(const field of ['frontend_normalizer','frontend_foreign','frontend_accent']) assert(!settings.includes(field),field);
assert(settings.slice(settings.indexOf('<h2>Синтез речи</h2>')).split('</section>')[0].includes('name="frontend_profile"'));
new vm.Script(script(settings));

class Element {
  constructor(tag){this.tagName=tag;this.children=[];this.style={};this.textContent='';}
  append(...items){this.children.push(...items);}
  replaceChildren(...items){this.children=items;}
  words(){return [this.textContent,...this.children.map(x=>typeof x==='string'?x:x.words())].join(' ');}
}
async function check(pss, shared=false) {
  const ids = new Map(['summary','models','updated'].map(id=>[id,new Element('section')]));
  const MiB = 1048576;
  const row = (name, model_family) => ({name, model_family, state:'unloaded', pss_bytes:0, rss_bytes:0, idle_seconds:1});
  const data = {timestamp:0, uptime_seconds:1,
    container:{usage_bytes:100*MiB,limit_bytes:200*MiB,kernel_bytes:2*MiB,working_set_bytes:80*MiB}, gateway:{pss_bytes:MiB,rss_bytes:MiB},
    engines:{pss_bytes:pss==null?null:(pss+21)*MiB,rss_bytes:73*MiB},
    model_engines:{pss_bytes:21*MiB,rss_bytes:30*MiB},
    components:[{name:'tts',models:[row('tts','Alisa'),row('tts','GigaEdge')]},row('stt'),{...row('conversation'),scene_bytes:5*MiB,scene_count:2,active_room:'Спальня',active_gender:'male',scene_hits:2,scene_saves:3,default_room:'Кухня',warmup:{state:'complete',done:2,total:2,seconds:10.1}},
      {name:'frontend',state:'idle',pid:42,pss_bytes:pss==null?null:pss*MiB,rss_bytes:43*MiB,idle_seconds:0,threads:2,
       profile:shared?'gigaedge':'silero',shared,consumers:shared?['Alisa','GigaEdge']:['Alisa'],
       memory_accounted_in:shared?'GigaEdge':undefined}]};
  vm.runInNewContext(script(source('monitor.html')), {
    document:{createElement:tag=>new Element(tag),getElementById:id=>ids.get(id)},
    fetch:async()=>({ok:true,json:async()=>data}),setTimeout:()=>0
  });
  await new Promise(resolve=>setImmediate(resolve));
  const summary=ids.get('summary').words();
  assert(!summary.includes('Текстовый конвейер'));
  assert(!summary.includes('Модельные движки'));
  assert(!summary.includes('Служебный процесс'));
  assert(!summary.includes('Память ядра'));
  assert(summary.includes('Рабочий набор'));
  assert(summary.includes('Неактивный кэш'));
  assert(!summary.includes('Движки и конвейер'));
  assert(!summary.includes('без автовыгрузки'));
  const metrics=ids.get('summary').children[0].children.find(e=>e.className==='summary-facts');
  assert.equal(metrics.children.length,4);
  const cards=ids.get('models').children;
  assert.deepEqual(cards.map(c=>c.children[0].textContent),[
    'Pulsar TTS · Alisa','Pulsar TTS · GigaEdge','Текстовый конвейер','Pulsar STT','Pulsar Conversation']);
  assert(cards[4].words().includes('KV-кэш на диске 5.0 МиБ'));
  assert(cards[4].words().includes('Снимков на диске 2'));
  assert(cards[4].words().includes('Активный контекст Спальня · муж.'));
  assert(cards[4].words().includes('Восстановлений 2'));
  assert(!cards[3].words().includes('KV-кэш'));
  const frontend=cards[2].words();
  if(shared){
    assert(frontend.includes('Память учтена в GigaEdge'));
    assert(!frontend.includes('RSS'));
    assert(!frontend.includes('PSS'));
    assert(frontend.includes('Используют Alisa, GigaEdge'));
    assert(frontend.includes('С последним движком'));
  }else{
    assert(frontend.includes(`Память · ${pss==null?'RSS':'PSS'}`));
    assert(frontend.includes(`${pss==null?'43.0':pss.toFixed(1)} МиБ`));
    assert(frontend.includes('Mitrokun · Silero Stress для Alisa'));
    assert(frontend.includes('Используют Alisa'));
    assert(frontend.includes('Вместе с Alisa'));
  }
  assert(frontend.includes('Потоки CPU 2'));
  assert(!summary.includes('До выгрузки'));
  assert(ids.get('models').words().includes('Завершён'));
  assert(ids.get('models').words().includes('Кухня'));
  assert(ids.get('updated').textContent.includes('Обновлено'));
}
async function checkToken() {
  const ids=new Map(['form','conversation','conversation_area_id','areaHint','profileHint','textThreadsHint','frontend_profile','reloadAreas','status','saveStatus','cacheSize','progress','rows','ha_token','ha_url','login','bootError','haHint','loginForm','adminKey','addRow','reset','save','tts_model','stt_model','mode'].map(id=>[id,new Element('input')]));
  const token=ids.get('ha_token'), url=ids.get('ha_url'), form=ids.get('form');
  token.name='ha_token'; token.type='password'; token.select=()=>{};
  url.name='ha_url';url.type='url';
  const keys=['threads','frontend_threads','stt_threads','conversation_threads'];
  const controls=keys.map(name=>{
    assert(settings.includes('<select name="'+name+'" id="'+name+'" required></select>'));
    const field=Object.assign(new Element('select'),{name,type:'select-one'});
    ids.set(name,field);
    return field;
  });
  const enabled=Object.assign(ids.get('conversation'),{name:'conversation',type:'checkbox',checked:false});
  const profile=Object.assign(ids.get('frontend_profile'),{name:'frontend_profile',type:'select-one'});
  form.elements=[token,url,enabled,profile,...controls];form.elements.namedItem=k=>form.elements.find(e=>e.name===k);
  const responses=[],view={csrf:'test',choices:{voices:[],stt_models:[],modes:[],threads:[1,2]},settings:{...Object.fromEntries(keys.map(name=>[name,2])),frontend_profile:'gigaedge',ha_token_set:true,ha_url:'https://ha.example',stt_replacements:[]},supervised:true};
  const context={
    document:{createElement:tag=>new Element(tag),getElementById:id=>ids.get(id)},
    fetch:async(path,init)=>init.method==='POST'?(responses.push(JSON.parse(init.body)),{ok:true,json:async()=>({state:'unchanged'})}):{ok:true,json:async()=>view},
    confirm:()=>true,setTimeout:()=>0,clearTimeout:()=>{}
  };
  vm.runInNewContext(script(settings),context);
  const review={state:'review',downloads:[
    {name:'GigaAM v4 RNN-T',size:254248532},
    {name:'GigaEdge Conversation',size:90581851}
  ]};
  const normal=context.notice(review);
  const partial=context.notice({...review,warnings:[{name:'GigaEdge Conversation',field:'conversation',source:'Hugging Face'}]});
  assert(partial.endsWith(normal));
  assert.equal(normal, [
    'Для применения настроек потребуется загрузить около 345 МБ.', '',
    '• GigaAM v4 RNN-T — 254 МБ', '• GigaEdge Conversation — 91 МБ'
  ].join('\n'));
  assert(partial.includes('файлы модели недоступны'));
  const interrupted=context.notice({warnings:[{name:'GigaAM',interrupted:true,source:'GitHub Packages'}]});
  assert(interrupted.includes('загрузка не завершена'));
  assert(!/GitHub|Hugging Face|undefined/.test(partial+interrupted));
  assert(context.notice({downloads:[{name:'Словарь',size:843}]}).endsWith('• Словарь — менее 1 МБ'));
  assert(settings.includes('name="keep_models" type="checkbox" checked'));
  assert(!settings.includes('перезапуст'));
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(token.value,'••••••••');
  async function submit(){await form.onsubmit({preventDefault(){}});return responses.at(-1).settings}
  for(const field of controls){
    assert.deepEqual(field.children.map(o=>o.value),[1,2]);
    assert.equal(field.disabled,false);
    field.value='2';
  }
  assert.equal(profile.value,'gigaedge');
  assert(ids.get('textThreadsHint').textContent.includes('Alisa и GigaEdge'));
  assert(ids.get('profileHint').textContent.includes('Минимальный расход памяти'));
  profile.value='ruaccent';profile.onchange();
  assert(ids.get('profileHint').textContent.includes('больше памяти'));
  profile.value='silero';profile.onchange();
  assert(ids.get('profileHint').textContent.includes('отдельный обработчик'));
  let payload=await submit();assert(!('ha_token' in payload));
  assert.equal(payload.frontend_profile,'silero');
  assert(ids.get('textThreadsHint').textContent.includes('Только для обработчика Mitrokun'));
  assert(!('frontend_accent' in payload));
  ids.get('reset').onclick();
  assert.equal(profile.value,'gigaedge');
  assert(ids.get('textThreadsHint').textContent.includes('Alisa и GigaEdge'));
  assert(ids.get('profileHint').textContent.includes('Минимальный расход памяти'));
  for(const field of controls)assert.equal(payload[field.name],2);
  view.choices.threads=[1];
  for(const key of keys)view.settings[key]=1;
  context.show(view);
  payload=await submit();
  for(const field of controls){
    assert.deepEqual(field.children.map(o=>o.value),[1]);
    assert.equal(field.disabled,true);
    assert.equal(payload[field.name],1);
  }
  token.value='';token.oninput();payload=await submit();assert.equal(payload.ha_token,'');
  ids.get('reset').onclick();assert.equal(token.value,'••••••••');
  token.value='•••replacement';token.oninput();payload=await submit();assert.equal(payload.ha_token,'replacement');
  assert(responses.every(x=>!('clear_token' in x)));
}
(async()=>{await check(32);await check(null);await check(null,true);await checkToken();console.log('WEB_UI_PROFILES_OK');})().catch(err=>{console.error(err);process.exit(1);});
