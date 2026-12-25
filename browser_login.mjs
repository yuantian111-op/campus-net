/**
 * 用无头 Edge 走一遍真实登录，并通过 CDP 把它发出的每一个请求抓下来。
 *
 * 用法：node browser_login.mjs <门户URL> <账号> <密码>
 * 输出：屏幕上打印 /drcom/ /eportal/ 相关请求，以及最后的登录状态。
 */
import { spawn } from 'node:child_process';
import { mkdtempSync, readFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

const EDGE = 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe';
const PORT = 9223;
const portalUrl = process.argv[2] || 'http://10.168.6.10/a79.htm';
let user = process.argv[3] || '';
let pass = process.argv[4] || '';
const WAIT_MS = Number(process.argv[5] || 25000);
let operatorText = '';   // 运营商下拉要选哪一项（config.json 的 operator_text）

// 没从命令行给账号密码就从 config.json 读（避免密码出现在命令行/日志里）
if (!user || !pass) {
  try {
    const here = dirname(fileURLToPath(import.meta.url));
    const cfg = JSON.parse(readFileSync(join(here, 'config.json'), 'utf8'));
    user = user || cfg.username || '';
    pass = pass || cfg.password || '';
    operatorText = cfg.operator_text || '';
  } catch (e) {
    console.log('读 config.json 失败：' + e.message);
  }
}
if (!user || !pass) { console.log('没有账号密码，退出。'); process.exit(2); }
console.log('账号长度=%d 密码长度=%d', user.length, pass.length);

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const requests = [];

function log(...a) { console.log(...a); }

// ---------------------------------------------------------------- CDP 精简客户端
class CDP {
  constructor(ws) {
    this.ws = ws; this.seq = 0; this.pending = new Map(); this.handlers = new Map();
    ws.addEventListener('message', (ev) => {
      let msg; try { msg = JSON.parse(ev.data); } catch { return; }
      if (msg.id && this.pending.has(msg.id)) {
        const { res, rej } = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        if (msg.error) rej(new Error(JSON.stringify(msg.error))); else res(msg.result);
      } else if (msg.method) {
        for (const h of this.handlers.get(msg.method) || []) h(msg.params);
      }
    });
  }
  send(method, params = {}) {
    const id = ++this.seq;
    return new Promise((res, rej) => {
      this.pending.set(id, { res, rej });
      this.ws.send(JSON.stringify({ id, method, params }));
      setTimeout(() => { if (this.pending.has(id)) { this.pending.delete(id); rej(new Error('cdp timeout: ' + method)); } }, 30000);
    });
  }
  on(m, fn) { if (!this.handlers.has(m)) this.handlers.set(m, []); this.handlers.get(m).push(fn); }
}

async function cdpTargets() {
  for (let i = 0; i < 40; i++) {
    try {
      const r = await fetch(`http://127.0.0.1:${PORT}/json/list`);
      const list = await r.json();
      const page = list.find((t) => t.type === 'page' && t.webSocketDebuggerUrl);
      if (page) return page;
    } catch { /* 还没起来 */ }
    await sleep(300);
  }
  throw new Error('连不上 Edge 的调试端口');
}

const profile = mkdtempSync(join(tmpdir(), 'campusnet-edge-'));
const child = spawn(EDGE, [
  '--headless=new', '--disable-gpu', '--no-first-run', '--no-default-browser-check',
  '--disable-extensions', '--disable-background-networking', '--disable-sync',
  '--disable-features=Translate,MediaRouter', '--mute-audio',
  `--remote-debugging-port=${PORT}`, `--user-data-dir=${profile}`,
  '--window-size=1280,900', 'about:blank',
], { detached: true, stdio: 'ignore' });
child.unref();
log('Edge 已启动（profile=%s）', profile);

let ws;
try {
  const target = await cdpTargets();
  ws = new WebSocket(target.webSocketDebuggerUrl);
  await new Promise((res, rej) => {
    ws.addEventListener('open', res, { once: true });
    ws.addEventListener('error', rej, { once: true });
    setTimeout(() => rej(new Error('WS 连接超时')), 15000);
  });
  const cdp = new CDP(ws);

  cdp.on('Network.requestWillBeSent', (p) => {
    requests.push({ url: p.request.url, method: p.request.method, postData: p.request.postData || '' });
  });

  await cdp.send('Network.enable');
  await cdp.send('Page.enable');
  await cdp.send('Runtime.enable');

  log('导航到门户：%s', portalUrl);
  await cdp.send('Page.navigate', { url: portalUrl });
  await sleep(6000);

  // 看看页面上有哪些输入框 / 按钮
  const probe = `(() => {
    const ins = [...document.querySelectorAll('input')].map(e => ({
      name: e.name, id: e.id, type: e.type, ph: e.placeholder, cls: e.className, vis: !!(e.offsetParent)
    }));
    const btns = [...document.querySelectorAll('button,input[type=submit],a,div')]
      .filter(e => /登录|登陆|认证|连接|login|Login|LOGIN/.test((e.innerText||e.value||'')))
      .slice(0, 12)
      .map(e => ({ tag: e.tagName, txt: (e.innerText||e.value||'').trim().slice(0,20), cls: e.className, id: e.id }));
    return JSON.stringify({ title: document.title, ins, btns, url: location.href }, null, 1);
  })()`;
  const probeRes = await cdp.send('Runtime.evaluate', { expression: probe, returnByValue: true });
  log('--- 页面探测 ---');
  log(probeRes.result.value);

  // 填表并点击。登录按钮是 <input name="0MKKey" type="button" value="登录">，
  // 之前只找 button/a/div/span，漏掉了 input[type=button]，所以点了个空（clicked:""）。
  const fill = `(() => {
    const all = [...document.querySelectorAll('input')];
    const inputs = all.filter(e => e.type !== 'hidden');
    const up = /user|account|name|DDDDD|账号|用户|学号/i;
    let uEl = inputs.find(e => e.type === 'text' && (up.test(e.name||'') || up.test(e.id||'') || up.test(e.placeholder||'')));
    let pEl = inputs.find(e => e.type === 'password');
    if (!uEl) uEl = all.find(e => (e.name||'').toUpperCase() === 'DDDDD') || inputs.find(e => e.type === 'text' || e.type === 'tel');
    const setVal = (el, v) => {
      if (!el) return false;
      const d = Object.getOwnPropertyDescriptor(el.constructor.prototype, 'value');
      d && d.set ? d.set.call(el, v) : (el.value = v);
      el.dispatchEvent(new Event('input', { bubbles: true }));
      el.dispatchEvent(new Event('change', { bubbles: true }));
      return true;
    };
    const okU = setVal(uEl, ${JSON.stringify(user)});
    const okP = setVal(pEl, ${JSON.stringify(pass)});

    // 运营商下拉：拿到所有选项文本，并优先选“不带运营商”的那项
    const sels = [...document.querySelectorAll('select')];
    const allOpts = sels.map(s => [...s.options].map(o => (o.text||'').trim()));
    let opPicked = '';
    const wantOp = ${JSON.stringify(operatorText)};
    for (const s of sels) {
      const opts = [...s.options];
      if (!opts.length) continue;
      let hit = null;
      if (wantOp) hit = opts.find(o => (o.text||'').includes(wantOp));
      if (!hit) hit = opts.find(o => /校园单宽|校园其他|校园用户|单宽|其他/.test(o.text||''));
      if (!hit) hit = opts.find(o => !/@dx|@lt|电信|联通|移动/.test(o.text||''));
      if (hit) {
        s.value = hit.value;
        s.dispatchEvent(new Event('change', { bubbles: true }));
        opPicked = (hit.text||'').trim();
      }
      break;
    }

    // 登录按钮：优先 input[name=0MKKey][type=button]
    let btn = document.querySelector('input[name="0MKKey"][type="button"]')
           || document.querySelector('input[name="0MKKey"]');
    if (!btn || btn.type === 'hidden') {
      const cands = [...document.querySelectorAll('button,input[type=submit],input[type=button],a,div,span')];
      btn = cands.find(e => /^\\s*(登录|登陆|认证|连接|Login|LOGIN)\\s*$/.test(((e.innerText||e.value||'')+'').trim()));
    }
    let clicked = '';
    if (btn) {
      btn.click();
      clicked = ((btn.value || btn.innerText || btn.tagName) + '').trim().slice(0, 20);
    }
    return JSON.stringify({
      uEl: uEl && (uEl.name||uEl.id||uEl.type), pEl: !!pEl, okU, okP,
      selectCount: sels.length, allOpts, opPicked, clicked
    });
  })()`;
  const fillRes = await cdp.send('Runtime.evaluate', { expression: fill, returnByValue: true, awaitPromise: false });
  log('--- 填表结果 ---');
  log(fillRes.result.value);

  await sleep(WAIT_MS);
} catch (e) {
  log('!! 出错：' + e.message);
} finally {
  log('');
  log('=== 抓到的请求（只看认证相关的） ===');
  const seen = new Set();
  for (const r of requests) {
    const hit = /drcom\/|eportal\/|login|Login|DDDDD|upass|userId|ACSetting/.test(r.url) ||
      /DDDDD|upass|userId|password/i.test(r.postData);
    if (!hit) continue;
    const key = r.method + ' ' + r.url;
    if (seen.has(key)) continue;
    seen.add(key);
    log('[%s] %s', r.method, r.url.slice(0, 400));
    if (r.postData) log('      POST: %s', r.postData.slice(0, 400));
  }
  log('（共抓到 %d 个请求）', requests.length);
  try { ws && ws.close(); } catch {}
  try { process.kill(child.pid); } catch {}
  await sleep(500);
  process.exitCode = 0;
}
