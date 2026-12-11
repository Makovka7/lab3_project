// Запасной прогон коллекции без Postman (Node 18+):  node postman/run_without_postman.js [путь к коллекции]
// Выполняет запросы по порядку, подставляет {{переменные}}, исполняет pre-request и test-скрипты с минимальной реализацией pm.*
// Это упрощённая замена Newman: основной способ - импортировать коллекцию в Postman.
const fs = require('fs');
const vm = require('vm');
const path = process.argv[2] || __dirname + '/group-buying.postman_collection.json';
const coll = JSON.parse(fs.readFileSync(path, 'utf8'));
const vars = {};
coll.variable.forEach(v => vars[v.key] = v.value);

const guid = () => require('crypto').randomUUID();
const sub = s => String(s).replace(/\{\{([^}]+)\}\}/g, (m, k) => k === '$guid' ? guid() : (k in vars ? vars[k] : m));

function flatten(items, trail = []) {
  return items.flatMap(i => i.item ? flatten(i.item, trail.concat(i.name)) : [{ ...i, folder: trail.join(' / ') }]);
}

function expect(val) {
  const fail = m => { throw new Error(m); };
  const o = {
    get to() { return o; }, get be() { return o; }, get have() { return o; }, get been() { return o; },
    equal: x => val === x || fail(`ожидалось ${JSON.stringify(x)}, получено ${JSON.stringify(val)}`),
    eql: x => JSON.stringify(val) === JSON.stringify(x) || fail(`ожидалось ${JSON.stringify(x)}, получено ${JSON.stringify(val)}`),
    above: x => val > x || fail(`${val} должно быть больше ${x}`),
    include: x => (typeof val === 'string' || Array.isArray(val)) && val.includes(x) || fail(`${JSON.stringify(val)} не содержит ${JSON.stringify(x)}`),
    a: t => (t === 'string' ? typeof val === 'string' : typeof val === t) || fail(`ожидался тип ${t}, получено ${typeof val}`),
    lengthOf: n => val.length === n || fail(`длина ${val.length}, ожидалась ${n}`),
    property: k => (val !== null && k in Object(val)) || fail(`нет свойства ${k}`),
    get true() { return val === true || fail(`ожидалось true, получено ${val}`); },
    get false() { return val === false || fail(`ожидалось false, получено ${val}`); },
    get ok() { return !!val || fail(`ожидалось истинное значение`); },
  };
  return o;
}

(async () => {
  let total = 0, failed = 0, requests = 0;
  const token = { value: null };
  for (const item of flatten(coll.item)) {
    requests++;
    const timers = [];
    const store = {
      get: k => vars[k], set: (k, v) => { vars[k] = v; }, unset: k => { delete vars[k]; },
      replaceIn: s => sub(s),
    };
    const base = {
      collectionVariables: store, variables: store, environment: store,
      test: () => {}, expect,
    };
    const run = (code, extra) => {
      const ctx = vm.createContext({ pm: { ...base, ...extra }, setTimeout: (fn, ms) => { timers.push(new Promise(r => setTimeout(() => { fn(); r(); }, ms))); }, console });
      vm.runInContext(code, ctx);
    };
    const pre = (item.event || []).find(e => e.listen === 'prerequest');
    if (pre) { run(pre.script.exec.join('\n'), {}); await Promise.all(timers); }
    const r = item.request;
    const headers = {};
    (r.header || []).forEach(h => headers[h.key] = sub(h.value));
    if (r.auth && r.auth.type === 'bearer') headers['Authorization'] = 'Bearer ' + sub(r.auth.bearer[0].value);
    const init = { method: r.method, headers };
    if (r.body && r.body.raw) init.body = sub(r.body.raw);
    const url = sub(r.url);
    let res, text;
    try { res = await fetch(url, init); text = await res.text(); }
    catch (e) { console.log(`✗ ${item.name}\n    запрос не выполнен: ${e.message}`); failed++; total++; continue; }
    const response = {
      code: res.status, status: res.statusText, headers: { get: n => res.headers.get(n) }, text: () => text,
      json: () => JSON.parse(text),
    };
    const results = [];
    const test = (name, fn) => { total++; try { fn(); results.push([true, name]); } catch (e) { failed++; results.push([false, name + ' - ' + e.message]); } };
    const tst = (item.event || []).find(e => e.listen === 'test');
    if (tst) {
      try { run(tst.script.exec.join('\n'), { response, test }); }
      catch (e) { total++; failed++; results.push([false, 'ошибка скрипта: ' + e.message]); }
    }
    const bad = results.filter(x => !x[0]);
    console.log(`${bad.length ? '✗' : '✓'} ${item.name}  [${res.status}]`);
    bad.forEach(x => console.log('    ' + x[1] + (res.status >= 400 ? '\n      ответ: ' + text.slice(0, 300) : '')));
  }
  console.log(`\nЗапросов: ${requests}, проверок: ${total}, не пройдено: ${failed}`);
  process.exit(failed ? 1 : 0);
})();
