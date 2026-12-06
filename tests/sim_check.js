const fs = require('fs');
const html = fs.readFileSync(__dirname + '/../sim.html', 'utf8');
const m = html.match(/<script>([\s\S]*?)<\/script>/);
let script = m[1];
const stub = 'const document={getElementById:()=>({innerHTML:"",appendChild:()=>{},children:[],querySelector:()=>({style:{}}),classList:{toggle:()=>{}}}),createElement:()=>({innerHTML:"",appendChild:()=>{},querySelector:()=>({style:{}}),classList:{toggle:()=>{}}})};';
script = script.split('requestAnimationFrame(tick);').join('void 0;');
script = stub + script;
// прогон в глобальной области — через new Function с возвратом state
const run = new Function(script + '\nreturn {state, resumeDoneSegs, addWorker, tick, TOTAL};');
const api = run();
// скрипт сам зовёт addWorker()×2 и ставит resumeBytes=46%
let t = performance.now();
for (let k = 0; k < 30; k++) { t += 1000 / 60; api.tick(t); }
const n = api.state.workers.length;
const doneSegs = api.resumeDoneSegs(n);
const segUnit = api.TOTAL / n;
const remaining = api.TOTAL - doneSegs * segUnit;
const segCap = remaining / n;
console.log('потоков:', n);
console.log('resumeBytes:', (api.state.resumeBytes / api.TOTAL * 100).toFixed(1) + '%');
console.log('doneSegs (готовых сегментов от докачки):', doneSegs);
console.log('segCap:', (segCap / 1e9).toFixed(1) + ' GB');
api.state.workers.forEach((w, i) =>
  console.log('  сегмент', i, '=', (w.segBytes / segCap * 100).toFixed(0) + '%'));
