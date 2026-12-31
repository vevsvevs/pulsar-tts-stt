// Offline dashboard tests. Fake the clock and transport, keep the page script intact.
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const source=fs.readFileSync(path.join(__dirname,'..','runtime','monitor.html'),'utf8');
const script=source.match(/<script>([\s\S]*)<\/script>/)[1];
assert.deepEqual(source.match(/<h1>.*?<\/h1>/g),['<h1>Pulsar TTS/STT</h1>']);
assert(source.includes('data-ha-back hidden target="_top"'));
assert(!/history\.(back|go)/.test(source));
assert(!/id="updated"|Обновлено|uptime_seconds|data\.timestamp/.test(source));
assert(source.includes('id="connectionError"'));
assert.match(source, /<a href="\.\/" aria-current="page">Мониторинг<\/a>\s*<a href="\.\/settings">Настройки<\/a>/);
assert.match(source,/\.model-header\{[^}]*align-items:center/);
assert(!/\.summary-facts[^{]*\{[^}]*grid-column:span/.test(source));
const MiB=1048576;
class Element {
  constructor(tag){this.tagName=tag;this.children=[];this.style={};this.textContent='';}
  append(...items){this.children.push(...items);}
  replaceChildren(...items){this.children=items;}
  words(){return [this.textContent,...this.children.map(x=>x.words())].join(' ').trim();}
  facts(){return this.children.filter(n=>n.tagName==='dl').flatMap(dl=>dl.children).map(n=>n.textContent);}
}
const settle=()=>new Promise(resolve=>setImmediate(resolve));
async function checkMonitor(){
  const ids=new Map(['summary','models','connectionError'].map(id=>[id,new Element('section')]));
  const row=(name,model_family)=>({name,model_family,state:'idle',pid:4,pss_bytes:10*MiB,
    rss_bytes:12*MiB,active:0,requests:12,failures:1,idle_seconds:60,unload_in:40});
  const alisa={...row('tts','Alisa'),label:'Alisa',idle_seconds:0,unload_in:10,pss_shmem_bytes:4096,
    display:{weights_bytes:150*MiB,pss_bytes:30*MiB,rss_bytes:45*MiB}};
  const giga={...row('tts','GigaEdge'),label:'GigaEdge · мужской',idle_seconds:0,unload_in:null,display:{weights_bytes:230*MiB}};
  const unloaded={state:'unloaded',pid:null,unload_in:null,pss_bytes:0,rss_bytes:0,
    pss_anon_bytes:0,pss_file_bytes:0,pss_shmem_bytes:0};
  const stt={...row('stt'),label:'GigaAM v4 E2E RNN-T',...unloaded,weights_bytes:90*MiB};
  const agent={...row('conversation'),label:'GigaEdge LLM',scene_bytes:5*MiB,scene_count:2,active_room:'Спальня',
    active_gender:'male',scene_hits:2,scene_saves:3,default_room:'Кухня',voice_fallbacks:2,
    warmup:{state:'complete',done:2,total:2,seconds:10.1}};
  const data={timestamp:0,uptime_seconds:1,
    container:{usage_bytes:500*MiB,limit_bytes:1024*MiB,working_set_bytes:80*MiB,
      file_bytes:430*MiB,inactive_file_bytes:420*MiB,anonymous_bytes:60*MiB},
    gateway:{pss_bytes:24*MiB,rss_bytes:30*MiB},engines:{pss_bytes:50*MiB,rss_bytes:69*MiB},
    components:[{name:'tts',models:[alisa,giga]},stt,agent,
      {name:'frontend',profile:'silero',state:'idle',pid:42,pss_bytes:20*MiB,rss_bytes:33*MiB}]};
  const events={},timeouts=new Map(),intervals=new Set();
  const document={hidden:true,createElement:tag=>new Element(tag),getElementById:id=>ids.get(id),
    addEventListener:(event,fn)=>events[event]=fn};
  let now=0,calls=0,mode='ok',respond,signal;
  vm.runInNewContext(script,{
    document,AbortController,performance:{now:()=>now},
    fetch:async(url,params)=>{
      assert.equal(url,'./api/status');
      ++calls;
      signal=params.signal;
      if(mode==='pending')await new Promise(r=>respond=r);
      return {ok:mode!=='failure',json:async()=>data};
    },
    setTimeout:(f,ms)=>{timeouts.set(f,ms);return f;},clearTimeout:f=>timeouts.delete(f),
    setInterval:(f,ms)=>{assert.equal(ms,1000);intervals.add(f);return f;},clearInterval:f=>intervals.delete(f)
  });
  async function visibility(hidden){
    document.hidden=hidden;
    events.visibilitychange();
    await settle();
  }
  async function poll(){
    assert.deepEqual([...timeouts.values()],[1000]);
    const [f]=timeouts.keys();
    timeouts.delete(f);
    f();
    await settle();
  }
  assert.equal(calls,0);
  assert.equal(intervals.size,0);
  await visibility(false);
  assert.equal(calls,1);
  const summary=ids.get('summary').children[0];
  const cards=ids.get('models').children;
  const heading=card=>{
    const [group,status]=card.children[0].children;
    const [title,model]=group.children;
    return [title.textContent,status.textContent,model.textContent];
  };
  assert.deepEqual(cards.map(heading),[
    ['Pulsar TTS','Готов / ожидание','Alisa'],
    ['Pulsar TTS','Готов / ожидание','GigaEdge · мужской'],
    ['Pulsar STT','Выгружен','GigaAM v4 E2E RNN-T'],
    ['Pulsar Conversation','Готов / ожидание','GigaEdge LLM']]);
  assert(!/PSS|RSS|оценка|Движки/.test(summary.words()));
  assert(summary.words().includes('Рабочий набор'));
  assert(summary.words().includes('Неактивный кэш'));
  const metrics=summary.children.find(e=>e.className==='summary-facts').children;
  assert.deepEqual(metrics.map(m=>m.children[1].textContent),[
    'Рабочий набор','Файловая память','Неактивный кэш','Анонимная память','Основной процесс','Рабочие процессы']);
  assert(summary.words().includes('24.0 МиБ Основной процесс'));
  assert(summary.words().includes('50.0 МиБ Рабочие процессы'));
  assert(!/Потоки CPU|Резервный род|Снимков на диске|Активный контекст|Восстановлений|Новых снимков|Текстовый конвейер|Память учтена|Кухня|Спальня|Silero/.test(ids.get('models').words()));
  assert(!/Движки и конвейер|Модельные движки|Служебный процесс|До выгрузки|Текстовый конвейер/.test(summary.words()));
  for(const card of cards){
    assert.deepEqual(card.children.map(n=>n.tagName),['header','dl']);
    const header=card.children[0];
    assert.deepEqual(header.children.map(n=>n.tagName),['div','span']);
    assert.equal(header.children[0].className,'model-heading');
    assert.deepEqual(header.children[0].children.map(n=>n.tagName),['h2','div']);
    assert.equal(header.children[0].children[1].className,'muted');
    assert.equal(header.children[1].className,'state');
    assert(!/Alisa|GigaEdge|GigaAM|Память ·/.test(card.children[1].words()));
    assert.equal(card.facts()[0],'PSS');
    assert.equal(card.facts()[2],'RSS');
    assert.equal(card.facts().at(-2),'До выгрузки');
    assert.deepEqual(card.facts().slice(-4,-2),['Последняя загрузка','—']);
  }
  assert.deepEqual(cards[3].facts().slice(-14),['Веса на диске','нет данных','KV-кэш на диске','5.0 МиБ',
    'Первичный прогрев','10,1 с','Активные запросы','0','Всего / ошибки','12 / 1',
    'Последняя загрузка','—','До выгрузки','40 с']);
  assert(!cards[2].words().includes('KV-кэш'));
  assert.equal(cards[2].facts().at(-1),'—');
  assert.deepEqual(cards[2].facts().slice(0,12),['PSS','0 МиБ','RSS','0 МиБ','PSS · анонимная','0 МиБ',
    'PSS · файловая','0 МиБ','PSS · shmem','0 МиБ','Веса на диске','90.0 МиБ']);
  assert.deepEqual(cards[0].facts().slice(0,4),['PSS','30.0 МиБ','RSS','45.0 МиБ']);
  assert(cards[0].words().includes('PSS · shmem 4.0 КиБ'));
  assert(cards[0].words().includes('Веса на диске 150.0 МиБ'));
  assert(cards[1].words().includes('Веса на диске 230.0 МиБ'));
  assert.equal(cards[0].facts().at(-1),'10 с'); // tentative prefetch with no regular timeout
  assert.equal(cards[1].facts().at(-1),'Не выгружается');
  assert.equal(ids.get('connectionError').textContent,'');
  now=3000;
  intervals.forEach(f=>f());
  assert.equal(cards[0].facts().at(-1),'7 с');
  assert.equal(cards[3].facts().at(-1),'37 с');
  agent.warmup.state='running';
  agent.state='active';
  alisa.display.pss_bytes=null;
  data.engines.pss_bytes=null;
  data.gateway.pss_bytes=null;
  stt.startup_seconds=2.43;
  giga.label='GigaEdge · женский';
  alisa.display.frontend_accounted_in='GigaEdge';
  stt.label='GigaAM v3 CTC';
  await poll();
  assert.equal(ids.get('models').children,cards);
  assert.equal(ids.get('summary').children[0],summary);
  assert.deepEqual(heading(cards[1]),['Pulsar TTS','Готов / ожидание','GigaEdge · женский']);
  assert(heading(cards[0])[2].includes('Память общего конвейера учтена в карточке GigaEdge'));
  assert.deepEqual(heading(cards[2]),['Pulsar STT','Выгружен','GigaAM v3 CTC']);
  assert.equal(heading(cards[3])[1],'Обработка');
  assert.deepEqual(cards[0].facts().slice(0,4),['PSS','нет данных','RSS','45.0 МиБ']);
  assert(!/PSS|RSS/.test(summary.words()));
  assert(summary.words().includes('69.0 МиБ Рабочие процессы'));
  assert(summary.words().includes('30.0 МиБ Основной процесс'));
  assert(cards[0].words().includes('PSS · анонимная нет данных'));
  assert(cards[2].words().includes('Последняя загрузка 2,43 с'));
  // Later refreshes cannot replace the first successful result, even if they fail.
  assert(cards[3].words().includes('Первичный прогрев 10,1 с Активные запросы'));
  agent.warmup.state='partial';
  await poll();
  assert(cards[3].words().includes('Первичный прогрев 10,1 с Активные запросы'));
  agent.warmup.seconds=null;
  await poll();
  assert(cards[3].words().includes('Первичный прогрев Частично Активные запросы'));
  agent.warmup.state='running';
  await poll();
  assert(cards[3].words().includes('Первичный прогрев Выполняется Активные запросы'));
  agent.warmup={state:'complete',done:1,total:1,seconds:0};
  await poll();
  assert(cards[3].words().includes('Первичный прогрев 0 с Активные запросы'));
  assert.equal(cards[3].facts().at(-1),'—');
  // The text worker can still own memory after the acoustic processes exit.
  for(const model of [alisa,giga,agent])Object.assign(model,unloaded);
  alisa.display={weights_bytes:150*MiB,frontend_only:true,pss_bytes:20*MiB,rss_bytes:33*MiB};
  data.engines={pss_bytes:20*MiB,rss_bytes:33*MiB};
  await poll();
  assert(cards[0].words().includes('Выгружен'));
  assert.equal(heading(cards[0])[2],'Alisa · Обработка текста');
  assert.deepEqual(cards[0].facts().slice(0,4),['PSS','20.0 МиБ','RSS','33.0 МиБ']);
  assert(cards[1].words().includes('PSS 0 МиБ'));
  assert(summary.words().includes('20.0 МиБ Рабочие процессы'));
  alisa.display={weights_bytes:150*MiB};
  Object.assign(data.components[3],unloaded);
  data.engines={pss_bytes:0,rss_bytes:0};
  await poll();
  assert(cards.every(card=>card.words().includes('PSS 0 МиБ')));
  assert(cards[3].words().includes('KV-кэш на диске 5.0 МиБ'));
  assert(summary.words().includes('500.0 МиБ Контейнер · всего'));
  assert(summary.words().includes('0 МиБ Рабочие процессы'));
  assert(summary.words().includes('30.0 МиБ Основной процесс'));
  mode='pending';
  await poll();
  assert.equal(timeouts.size,1);
  assert(![...timeouts.values()].includes(1000),'No overlapping requests');
  await visibility(true);
  assert(signal.aborted);
  assert.equal(timeouts.size,1); // only timeout for the pending mock, settled below
  assert.equal(intervals.size,0);
  respond();
  await settle();
  assert.equal(timeouts.size,0);
  mode='failure';
  await visibility(false);
  assert(ids.get('connectionError').textContent.includes('Нет связи'));
  assert(cards.every(card=>!card.words().includes('МиБ')));
  assert(!summary.words().includes('МиБ'));
  assert(summary.words().includes('нет данных Основной процесс'));
  mode='ok';
  await poll();
  assert.equal(ids.get('connectionError').textContent,'');
  assert(cards.every(card=>card.words().includes('PSS 0 МиБ')));
  assert.equal(heading(cards[0])[2],'Alisa');
  data.components=[{name:'tts',state:'disabled'},stt,agent];
  await poll();
  assert.deepEqual(heading(ids.get('models').children[0]),['Pulsar TTS','Выключен','']);
  await visibility(true);
  assert.equal(timeouts.size+intervals.size,0);
}
module.exports=checkMonitor;
if(require.main===module)checkMonitor().then(()=>console.log('MONITOR_UI_OK')).catch(err=>{console.error(err);process.exit(1);});
