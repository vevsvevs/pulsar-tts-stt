// Offline DOM smoke test: no browser or network dependency in CI.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = name => fs.readFileSync(path.join(__dirname, '..', 'runtime', name), 'utf8');
const script = html => html.match(/<script>([\s\S]*)<\/script>/)[1];
const settings = source('settings.html');
assert.deepEqual(settings.match(/<h1>.*?<\/h1>/g),['<h1>Pulsar TTS/STT</h1>']);
assert(settings.includes('data-ha-back hidden target="_top"'));
assert(!/history\.(back|go)/.test(settings));
assert(!/id="status"/.test(settings));
assert(settings.includes('id="reset">Отменить</button>'));
assert(settings.includes('<a href="./">Мониторинг</a><a href="./settings" aria-current="page">Настройки</a>'));
assert(settings.includes('>Замена в распознанном тексте</strong>'));
assert(settings.includes('id="toggleReplacements" aria-expanded="false" aria-controls="replacements"'));
assert.match(settings,/<div id="replacements"[^>]+ hidden><div id="rows"><\/div><button id="addRow" type="button">Добавить<\/button>/);
function fieldOrder(title,expected){
  const card=settings.split('<h2>'+title+'</h2>')[1].split('</section>')[0];
  const fields=[...card.matchAll(/<label for="([^"]+)"|id="(toggleReplacements)"/g)];
  assert.deepEqual(fields.map(m=>m[1]||m[2]),expected);
}
fieldOrder('Синтез речи',['tts_model','mode','frontend_profile','gigaedge_frontend_profile','threads','tts_idle','tts_keep_processes']);
fieldOrder('Распознавание речи',['stt_model','toggleReplacements','stt_threads','stt_idle','stt_keep_processes','stt_prepack','keep_models']);
fieldOrder('Разговорный агент',['conversation_area_id','conversation_gender','conversation_pronoun','ha_url','ha_token','ha_allowed_ip','conversation_threads','conversation_idle']);
assert(settings.includes('<h3>Подключение к Home Assistant</h3>'));
for(const name of ['ha_url','ha_token']) assert(settings.includes('<div class="row detail"><label for="'+name+'">'));
assert(settings.includes('<div class="row"><label for="ha_allowed_ip">'));
// The only operation status must also be visible while the settings form is hidden.
assert.match(settings, /id="save">Сохранить<\/button><\/div>\s*<\/form>\s*<p id="saveStatus"[^>]*role="status"/);
const profileNames = ['frontend_profile','gigaedge_frontend_profile'];
for(const name of profileNames) assert(settings.includes('<select name="'+name+'" id="'+name+'" required></select>'));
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
assert.equal([...settings.matchAll(/Не выгружать рабочие процессы/g)].length,2);
assert.equal([...settings.matchAll(/Ускоряет повторную загрузку модели, но требует больше памяти\./g)].length,2);
assert(!settings.includes('conversation_keep_processes'));
for (const name of ['tts','stt','conversation']) assert(settings.includes('name="'+name+'" aria-label='));
assert(!settings.includes('frontend_threads'));
assert(!settings.includes('textThreadsHint'));
assert.equal([...settings.matchAll(/<strong>Потоки CPU<\/strong>/g)].length,3);
assert(!settings.includes('frontend_unload_with_tts'));
assert(settings.includes('Текстовый конвейер Alisa'));
assert(settings.includes('Текстовый конвейер GigaEdge'));
assert(!settings.includes('Включён</label>'));
for(const field of ['frontend_normalizer','frontend_foreign','frontend_accent']) assert(!settings.includes(field),field);
assert(settings.slice(settings.indexOf('<h2>Синтез речи</h2>')).split('</section>')[0].includes('name="frontend_profile"'));
const recognition=settings.split('<h2>Распознавание речи</h2>')[1].split('</section>')[0];
assert(recognition.includes('id="stt_prepack" type="checkbox" disabled'));
assert(recognition.includes('Доступно при отключённой выгрузке.'));
assert(recognition.indexOf('id="keep_models"')>recognition.indexOf('id="stt_prepack"'));
assert.equal(settings.split('id="keep_models"').length,2);
assert(recognition.includes('Сохранять модели на диске'));
assert(!settings.includes('KV-кэш'));
new vm.Script(script(settings));

class Element {
  constructor(tag){this.tagName=tag;this.children=[];this.style={};this.textContent='';}
  append(...items){this.children.push(...items);for(const item of items)item.parent=this;}
  remove(){this.parent.children=this.parent.children.filter(item=>item!==this);}
  focus(){this.focused=true;}
  setAttribute(name,value){this[name]=value;}
  replaceChildren(...items){this.children=items;}
  words(){return [this.textContent,...this.children.map(x=>typeof x==='string'?x:x.words())].join(' ');}
}
const checkMonitor=require('./test_monitor_ui.js');
async function checkToken() {
  const ids=new Map(['form','conversation','conversation_area_id','areaHint','profileHint','gigaProfileHint',...profileNames,'reloadAreas','saveStatus','cacheSize','progress','rows','replacements','toggleReplacements','ha_token','ha_url','login','bootError','haHint','loginForm','adminKey','addRow','reset','save','tts_model','stt_model','mode'].map(id=>[id,new Element('input')]));
  const token=ids.get('ha_token'), url=ids.get('ha_url'), form=ids.get('form');
  token.name='ha_token'; token.type='password'; token.select=()=>{};
  url.name='ha_url';url.type='url';
  const keys=['threads','stt_threads','conversation_threads'];
  const controls=keys.map(name=>{
    assert(settings.includes('<select name="'+name+'" id="'+name+'" required></select>'));
    const field=Object.assign(new Element('select'),{name,type:'select-one'});
    ids.set(name,field);
    return field;
  });
  const enabled=Object.assign(ids.get('conversation'),{name:'conversation',type:'checkbox',checked:false});
  const [profile,gigaProfile]=profileNames.map(name=>Object.assign(ids.get(name),{name,type:'select-one'}));
  const profiles={
    gigaedge:{label:'GigaEdge',hint:'Штатная обработка.'},
    ruaccent:{label:'Mitrokun · RUAccent Small',hint:'Ударения по контексту.'},
    silero:{label:'Mitrokun · Silero Stress',hint:'Лёгкий вариант.'}
  };
  const idleControls=[];
  for (const service of ['tts','stt']){
    const timer=service+'_idle', keep=service+'_keep_processes';
    const next=settings.split('id="'+timer+'"')[1].split('\n')[1];
    assert(next.includes('for="'+keep+'"') && next.includes('name="'+keep+'" id="'+keep+'" type="checkbox" disabled'));
    ids.set(timer,Object.assign(new Element('input'),{name:timer,type:'number'}));
    ids.set(keep,Object.assign(new Element('input'),{name:keep,type:'checkbox'}));
    idleControls.push(ids.get(timer),ids.get(keep));
  }
  const prepack=Object.assign(new Element('input'),{name:'stt_prepack',type:'checkbox'});
  ids.set(prepack.name,prepack);
  form.elements=[token,url,enabled,profile,gigaProfile,...controls,...idleControls,prepack];form.elements.namedItem=k=>form.elements.find(e=>e.name===k);
  const responses=[],view={csrf:'test',choices:{voices:[],stt_models:[],modes:[],threads:[1,2],frontend_profiles:profiles},settings:{...Object.fromEntries(keys.map(name=>[name,2])),frontend_profile:'gigaedge',gigaedge_frontend_profile:'gigaedge',ha_token_set:true,ha_url:'https://ha.example',stt_replacements:[]},supervised:true};
  Object.assign(view.settings,{tts_idle:0,stt_idle:2,tts_keep_processes:true,stt_keep_processes:false,stt_prepack:false});
  const context={
    document:{createElement:tag=>new Element(tag),getElementById:id=>ids.get(id)},
    fetch:async(path,init)=>init.method==='POST'?(responses.push(JSON.parse(init.body)),{ok:true,json:async()=>({state:'unchanged'})}):{ok:true,json:async()=>view},
    confirm:()=>true,setTimeout:()=>0,clearTimeout:()=>{}
  };
  vm.runInNewContext(script(settings),context);
  const review={state:'review',downloads:[
    {name:'GigaAM v4 RNN-T',size:254248532}
  ]};
  const normal=context.notice(review);
  const partial=context.notice({...review,warnings:[{name:'GigaAM v4 CTC',field:'stt',source:'Hugging Face'}]});
  assert(partial.endsWith(normal));
  assert.equal(normal, [
    'Для применения настроек потребуется загрузить около 254 МБ.', '',
    '• GigaAM v4 RNN-T — 254 МБ'
  ].join('\n'));
  assert(partial.includes('файлы модели недоступны'));
  const interrupted=context.notice({warnings:[{name:'GigaAM',interrupted:true,source:'GitHub Packages'}]});
  assert(interrupted.includes('загрузка не завершена'));
  assert(!/GitHub|Hugging Face|undefined/.test(partial+interrupted));
  assert(context.notice({downloads:[{name:'Словарь',size:843}]}).endsWith('• Словарь — менее 1 МБ'));
  assert(settings.includes('name="keep_models" type="checkbox" checked'));
  assert(!settings.includes('перезапуст'));
  await new Promise(resolve=>setImmediate(resolve));
  const status=ids.get('saveStatus');
  assert.equal(status.textContent,'Настройки загружены');
  assert.equal(token.value,'••••••••');
  async function submit(){await form.onsubmit({preventDefault(){}});return responses.at(-1).settings}
  const [ttsTimer,ttsKeep,sttTimer,sttKeep]=idleControls;
  assert(ttsKeep.disabled && ttsKeep.checked);
  assert(!sttKeep.disabled && !sttKeep.checked);
  assert(prepack.disabled && !prepack.checked);
  ttsTimer.value='3';ttsTimer.oninput();
  assert(!ttsKeep.disabled && ttsKeep.checked && prepack.disabled);
  ttsKeep.checked=false;
  sttKeep.checked=true;
  sttTimer.value='0';sttTimer.oninput();
  assert(sttKeep.disabled && sttKeep.checked && !ttsKeep.disabled);
  assert(!prepack.disabled && !prepack.checked);
  prepack.checked=true;
  sttTimer.value='';sttTimer.oninput();
  assert(prepack.disabled && prepack.checked);
  sttTimer.value='4';sttTimer.oninput();
  assert(prepack.disabled && prepack.checked && !sttKeep.disabled);
  assert.equal((await submit()).stt_prepack,true);
  sttTimer.value='0';sttTimer.oninput();
  assert(!prepack.disabled && prepack.checked);
  const values=await submit();
  assert.equal(status.textContent,'Изменений нет');
  assert.equal(values.stt_idle,0);
  assert.equal(values.stt_keep_processes,true);
  assert.equal(values.stt_prepack,true);
  assert.equal(values.tts_keep_processes,false);
  ids.get('reset').onclick();
  assert(ttsKeep.disabled && ttsKeep.checked);
  assert(!sttKeep.disabled && !sttKeep.checked);
  assert(prepack.disabled && !prepack.checked);
  context.show({...view,settings:{...view.settings,stt_idle:0}});
  assert(!prepack.disabled && !prepack.checked);
  context.show(view);
  for(const field of controls){
    assert.deepEqual(field.children.map(o=>o.value),[1,2]);
    assert.equal(field.disabled,false);
    field.value='2';
  }
  for(const field of [profile,gigaProfile]){
    assert.equal(field.value,'gigaedge');
    assert.deepEqual(field.children.map(o=>o.value),Object.keys(profiles));
    assert.deepEqual(field.children.map(o=>o.textContent),Object.values(profiles).map(p=>p.label));
  }
  const gigaHint=ids.get('gigaProfileHint');
  assert(gigaHint.textContent.includes('один раз'));
  let payload;
  for(const alisa of Object.keys(profiles)){
    profile.value=alisa;profile.onchange();
    assert.equal(ids.get('profileHint').textContent,profiles[alisa].hint);
    assert(gigaHint.textContent.includes(alisa===gigaProfile.value?'один раз':'два конвейера'));
    for(const giga of Object.keys(profiles)){
      gigaProfile.value=giga;gigaProfile.onchange();
      assert(gigaHint.textContent.includes('обоих голосов'));
      assert(gigaHint.textContent.includes(alisa===giga?'один раз':'два конвейера'));
      if(alisa!==giga)assert(gigaHint.textContent.includes(profiles[giga].hint));
      payload=await submit();
      assert.equal(payload.frontend_profile,alisa);
      assert.equal(payload.gigaedge_frontend_profile,giga);
    }
  }
  assert(!('ha_token' in payload));
  assert.deepEqual(Object.keys(payload).filter(name=>name.endsWith('threads')),keys);
  assert(!('frontend_accent' in payload));
  ids.get('reset').onclick();
  assert.equal(profile.value,'gigaedge');
  assert.equal(gigaProfile.value,'gigaedge');
  assert(gigaHint.textContent.includes('один раз'));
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
  const toggle=ids.get('toggleReplacements'), editor=ids.get('replacements'), rows=ids.get('rows');
  function editorOpen(open){
    assert.equal(editor.hidden,!open);
    assert.equal(toggle['aria-expanded'],String(open));
    assert.equal(toggle.textContent,open?'Скрыть замены':'Показать замены');
  }
  editorOpen(false);
  view.settings.stt_replacements=[{heard:'роба рок',replace_with:'Roborock'}];
  context.show(view);
  editorOpen(false);
  assert.deepEqual((await submit()).stt_replacements,view.settings.stt_replacements);
  toggle.onclick();editorOpen(true);
  ids.get('addRow').onclick();
  const [heard,replacement,remove]=rows.children[1].children;
  assert(heard.focused && heard.required && replacement.required);
  heard.value='эйч эй';
  toggle.onclick();editorOpen(false);
  replacement.oninvalid();editorOpen(true);
  replacement.value='HA';
  toggle.onclick();toggle.onclick();
  assert.equal(rows.children[1].children[1].value,'HA');
  remove.onclick();
  assert.equal(rows.children.length,1);
  rows.children[0].children[0].value='роборок';
  context.fetch=async()=>({ok:false,json:async()=>({error:'Ошибка сохранения'})});
  await form.onsubmit({preventDefault(){}});
  editorOpen(true);
  assert.equal(rows.children[0].children[0].value,'роборок');
  ids.get('reset').onclick();editorOpen(false);
  assert.equal(rows.children[0].children[0].value,'роба рок');
  toggle.onclick();
  rows.children[0].children[0].value='роборок';
  context.fetch=async(path,init)=>{
    if(init.method!=='POST')return {ok:true,json:async()=>view};
    const request=JSON.parse(init.body);
    responses.push(request);
    view.settings.stt_replacements=request.settings.stt_replacements;
    return {ok:true,json:async()=>({state:'done',message:'Настройки применены'})};
  };
  assert.deepEqual((await submit()).stt_replacements,[{heard:'роборок',replace_with:'Roborock'}]);
  editorOpen(false);
  assert.equal(status.textContent,'Настройки применены');
  assert.equal(rows.children[0].children[0].value,'роборок');
  context.fetch=async()=>({status:401});
  await context.load();
  assert(form.hidden && !ids.get('login').hidden);
  assert.equal(status.textContent,'Нужен ключ администратора');
  context.fetch=async()=>({ok:false});
  await context.load();
  assert.equal(status.textContent,'Нет связи с приложением');
  assert.equal(status.className,'err');
  context.show(view);
  assert.equal(status.className,'muted');
  assert.equal(status.textContent,'Настройки загружены');
}
(async()=>{await checkMonitor();await checkToken();console.log('WEB_UI_PROFILES_OK');})().catch(err=>{console.error(err);process.exit(1);});
