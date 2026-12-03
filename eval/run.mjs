#!/usr/bin/env node
/**
 * eval/run.mjs —— 评测运行器
 *
 * 跑什么：
 *   route 记录   → 多轮 tool-calling 循环（模型出动作 → mock 环境回结果 → 再出动作），
 *                  与 expect.tools / expect.args / expect.clarify 比对
 *   content 记录 → 单轮生成 tutor_content JSON，逐条校验 expect.constraints
 *
 * 为什么要有 mock 环境而不是单轮打分：
 *   多步轨迹（fsrs_queue → tutor_content → finish）只有真的走完循环才测得出来；
 *   单轮只能测"第一步选了哪个工具"，会把分数虚高。
 *
 * 用法：
 *   node eval/run.mjs --model oracle                      # 离线自检：用 gold 自己当答案，验证打分器
 *   node eval/run.mjs --model oracle --task content       # 只跑 content
 *   node eval/run.mjs --base-url http://127.0.0.1:8000/v1 --model tutor-4b \
 *                     --api-key EMPTY                     # 打本地 vLLM
 *   node eval/run.mjs --base-url https://api.deepseek.com/v1 --model deepseek-chat \
 *                     --api-key $env:DEEPSEEK_API_KEY     # 打教师模型当基线
 *
 * 常用参数：
 *   --file <path>        评测集（默认 eval/gold.jsonl）
 *   --task route|content|all
 *   --limit N            只跑前 N 条（冒烟）
 *   --concurrency N      并发（默认 1）
 *   --temperature T      默认 0
 *   --out <path>         原始结果 JSONL（默认 eval/results/run-<时间戳>.jsonl）
 *   --json               额外把汇总以 JSON 打到 stdout 末尾
 *
 * 零依赖：只用 Node 内置 fetch + 仓库已有的 better-sqlite3。
 */

import Database from 'better-sqlite3';
import { readFileSync, writeFileSync, mkdirSync, existsSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = dirname(fileURLToPath(import.meta.url));
const ROOT = resolve(HERE, '..');

// ============================================================
// 先加载 .env（scripts 用 node 直接跑，不经过 dotenv）
// ============================================================
{
  const envPath = join(ROOT, ".env");
  if (existsSync(envPath)) {
    for (const line of readFileSync(envPath, "utf8").split(/\r?\n/)) {
      const m = line.match(/^\s*([A-Z_][A-Z0-9_]*)\s*=\s*(.*?)\s*$/);
      if (m && !process.env[m[1]]) process.env[m[1]] = m[2].replace(/^["']|["']$/g, "");
    }
  }
}

// ============================================================
// 参数
// ============================================================
const argv = process.argv.slice(2);
const arg = (name, fallback) => {
  const i = argv.indexOf(`--${name}`);
  return i >= 0 && argv[i + 1] !== undefined && !argv[i + 1].startsWith('--') ? argv[i + 1] : fallback;
};
const flag = (name) => argv.includes(`--${name}`);

const FILE = resolve(ROOT, arg('file', 'eval/gold.jsonl'));
const TASK = arg('task', 'all');
const LIMIT = Number.parseInt(arg('limit', '0'), 10) || 0;
const CONCURRENCY = Math.max(1, Number.parseInt(arg('concurrency', '1'), 10) || 1);
const TEMPERATURE = Number.parseFloat(arg('temperature', '0'));
const MODEL = arg('model', 'oracle');
const BASE_URL = arg('base-url', process.env.OPENAI_BASE_URL || '');
const API_KEY = arg('api-key', process.env.DEEPSEEK_API_KEY || '');
const MAX_STEPS = Number.parseInt(arg('max-steps', '6'), 10);
const AS_JSON = flag('json');
const SYSTEM_FILE = arg('system-file', '');
const TRACE = arg('trace', '');
const stamp = new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19);
const OUT = resolve(ROOT, arg('out', `eval/results/run-${stamp}.jsonl`));

// ============================================================
// 工具定义：从 eval/tools.json 生成（唯一真相，不另抄一份）
// ============================================================
const toolsDoc = JSON.parse(readFileSync(join(HERE, 'tools.json'), 'utf8'));
const TOOLS = toolsDoc.tools;

const TOOL_SCHEMA = TOOLS.map((t) => {
  const properties = {};
  const required = [];
  for (const [name, p] of Object.entries(t.params ?? {})) {
    const prop = { type: p.type === 'integer' ? 'integer' : 'string' };
    prop.description = p.desc ?? '';
    if (p.enum) prop.enum = p.enum;
    if (p.default !== undefined) prop.default = p.default;
    properties[name] = prop;
    if (p.required) required.push(name);
  }
  return {
    type: 'function',
    function: {
      name: t.name,
      description: `${t.description}${t.when ? `（使用时机：${t.when}）` : ''}`,
      parameters: { type: 'object', properties, required },
    },
  };
});

const DEFAULT_SYSTEM = [
  '你是「明日记忆」的英语单词学习助手，通过调用工具完成用户请求。',
  '',
  '规则：',
  '1. 一次会话必须以 finish 结束；没有 finish 的轨迹视为不完整。',
  '2. 用户给的是裸单词（如「abandon」）时不要反问，默认走教学。',
  '3. 只有两种情况可以调用 ask_user：意图和单词都无法识别，或缺少必填参数。意图明确时禁止反问。',
  '4. fsrs_rate 的 rating 只能是 1/2/3/4 的整数；不要自己计算下次复习时间。',
  '5. 工具返回 empty=true / found=false 时，必须如实说明没找到，不得编造内容。',
  '6. 同一次会话内不要重复调用参数完全相同的工具。',
].join('\n');

const SYSTEM = SYSTEM_FILE ? readFileSync(resolve(ROOT, SYSTEM_FILE), 'utf8') : DEFAULT_SYSTEM;

// ============================================================
// mock 环境：能查真数据的就用真数据，其余给确定性桩
// ============================================================
function makeEnv() {
  let dict = null;
  let exdb = null;
  const openDict = () => {
    if (dict !== null) return dict;
    try {
      const p = join(ROOT, 'stardict.db');
      dict = existsSync(p) ? new Database(p, { readonly: true }) : false;
    } catch { dict = false; }
    return dict;
  };
  const openEx = () => {
    if (exdb !== null) return exdb;
    try {
      const p = join(ROOT, 'examples.db');
      exdb = existsSync(p) ? new Database(p, { readonly: true }) : false;
    } catch { exdb = false; }
    return exdb;
  };

  const FIXTURE = {
    fsrs_queue: { items: [{ word: 'crucial', retrievability: 0.82, elapsedDays: 3, due: '2026-12-03' }], count: 1, empty: false },
    fsrs_queue_empty: { items: [], count: 0, empty: true },
    fsrs_rate: { nextDue: '2026-12-06', stability: 4.2, intervalDays: 3 },
    user_stats: { totalReviews: 128, accuracy: 0.81, wordsLearned: 46, streakDays: 7, byRating: { 1: 9, 2: 21, 3: 63, 4: 35 } },
    etymology: { found: true, parts: [{ part: 'ad-', meaning: '朝向' }], hint: '往某个方向去' },
  };

  return function runTool(name, args) {
    switch (name) {
      case 'finish': return { ok: true };
      case 'ask_user': return { answer: '（用户未回复）' };
      case 'dict_lookup': {
        const db = openDict();
        if (!db) return { found: false };
        const w = String(args.word ?? '').toLowerCase();
        const row = db.prepare(`SELECT word, phonetic, translation, pos, exchange FROM stardict
                                 WHERE sw = ? OR word = ? ORDER BY CASE WHEN word = ? THEN 0 ELSE 1 END,
                                 collins DESC LIMIT 1`).get(w, w, w);
        if (!row) return { found: false };
        return { found: true, translation: row.translation, phonetic: row.phonetic, pos: row.pos, exchange: row.exchange };
      }
      case 'examples': {
        const db = openEx();
        if (!db) return { items: [], count: 0 };
        const w = String(args.word ?? '').toLowerCase();
        try {
          const rows = db.prepare(`SELECT DISTINCT p.en, p.zh FROM pairs_fts f JOIN pairs p ON p.id = f.rowid
                                    WHERE pairs_fts MATCH ? LIMIT ?`).all(`"${w}"`, Math.min(5, args.limit ?? 3));
          return { items: rows, count: rows.length };
        } catch { return { items: [], count: 0 }; }
      }
      case 'fsrs_queue': {
        const empty = (args.days ?? 0) >= 30;
        return empty ? FIXTURE.fsrs_queue_empty : FIXTURE.fsrs_queue;
      }
      case 'fsrs_rate': return FIXTURE.fsrs_rate;
      case 'user_stats': return FIXTURE.user_stats;
      case 'tutor_content': return {
        cached: false, mnemonic: '（桩数据）', wordRoot: '（桩数据）',
        sceneExamples: [{ en: 'stub', zh: '桩', scene: 'stub' }], confusable: '（桩数据）',
      };
      case 'etymology': {
        const db = openDict();
        if (db) {
          const w = String(args.word ?? '').toLowerCase();
          const hit = db.prepare('SELECT 1 FROM stardict WHERE word = ? OR sw = ? LIMIT 1').get(w, w);
          if (!hit) return { found: false };   // 词都不存在，词根自然也查不到
        }
        return FIXTURE.etymology;
      }
      default: return { error: `unknown tool ${name}` };
    }
  };
}

// ============================================================
// 模型
// ============================================================
function safeJSON(s) {
  try { return JSON.parse(s); } catch { return null; }
}

/** 从模型回复里取出「一个动作」：优先 tool_calls，其次正文里的 JSON */
function parseAction(message) {
  const calls = message?.tool_calls;
  if (Array.isArray(calls) && calls.length > 0) {
    const c = calls[0];
    const fn = c.function ?? c;
    const name = fn.name;
    let a = fn.arguments;
    if (typeof a === 'string') a = safeJSON(a) ?? {};
    return { name, args: a ?? {}, raw: 'tool_calls' };
  }
  const text = typeof message?.content === 'string' ? message.content.trim() : '';
  if (!text) return null;
  const candidates = [];
  const fence = text.match(/```(?:json)?\s*([\s\S]*?)```/i);
  if (fence) candidates.push(fence[1].trim());
  candidates.push(text);
  const brace = text.indexOf('{');
  const lastBrace = text.lastIndexOf('}');
  if (brace >= 0 && lastBrace > brace) candidates.push(text.slice(brace, lastBrace + 1));
  for (const c of candidates) {
    const o = safeJSON(c);
    if (!o || typeof o !== 'object') continue;
    if (o.tool_calls && Array.isArray(o.tool_calls)) {
      message = { tool_calls: o.tool_calls };
      return parseAction(message);
    }
    const name = o.name ?? o.tool ?? o.tool_name;
    if (typeof name === 'string') {
      const args = o.arguments ?? o.args ?? o.parameters ?? {};
      return { name, args: typeof args === 'string' ? (safeJSON(args) ?? {}) : args, raw: 'json-in-content' };
    }
  }
  return null;
}

async function chat(messages, { tools = true } = {}) {
  const body = {
    model: MODEL,
    messages,
    temperature: TEMPERATURE,
  };
  if (tools) { body.tools = TOOL_SCHEMA; body.tool_choice = 'auto'; }
  // DeepSeek 的 thinking 默认开启；带 tools 时要求回传 reasoning_content，本 runner 不支持。
  // 关掉既避免 400，也让基线口径和 build_sft.py 的蒸馏一致。
  if (/deepseek/i.test(BASE_URL) || /deepseek/i.test(MODEL)) {
    body.thinking = { type: 'disabled' };
  }
  const res = await fetch(`${BASE_URL.replace(/\/$/, '')}/chat/completions`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...(API_KEY ? { Authorization: `Bearer ${API_KEY}` } : {}) },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${(await res.text()).slice(0, 300)}`);
  const j = await res.json();
  return { message: j.choices?.[0]?.message ?? {}, usage: j.usage ?? null };
}

/** oracle 桩：直接把 gold 的期望动作序列吐出来，用来验证打分器 */
function makeOracle(record) {
  const exp = record.expect ?? {};
  const planned = exp.clarify ? ['ask_user'] : (exp.tools ?? []);
  let i = 0;
  return async () => {
    if (i >= planned.length) return { message: { content: '' }, usage: null };
    const name = planned[i++];
    const args = { ...(exp.args ?? {}) };
    if (name === 'ask_user') args.question = '你想做什么？';
    if (name === 'finish') args.answer = '好的。';
    if (!Object.keys(args).length) {
      const spec = TOOLS.find((t) => t.name === name);
      // 尽量从用户原话里取词，否则「查不到」这类用例会被 'stub'（它是个真词）糊过去
      const fromText = (String(record.text ?? '').match(/[a-zA-Z][a-zA-Z'-]{2,}/) ?? [])[0];
      for (const [k, p] of Object.entries(spec?.params ?? {})) {
        if (!p.required) continue;
        if (k === 'word') args[k] = (fromText ?? 'zzzznonexistent').toLowerCase();
        else if (k === 'rating') args[k] = 3;
        else if (p.enum) args[k] = p.enum[0];
        else if (p.type === 'integer') args[k] = p.default ?? 0;
        else args[k] = 'stub';
      }
    }
    return { message: { tool_calls: [{ type: 'function', function: { name, arguments: JSON.stringify(args) } }] }, usage: null };
  };
}

/** oracle 的 content 版本：按 record 的约束反推一份合法内容 */
function makeOracleContent(record) {
  const cs = record.expect?.constraints ?? [];
  let forms = [record.word];
  for (const c of cs) {
    const m = c.match(/每条例句都含 (\S+) 或其词形（([^）]+)）/);
    if (m) forms = [m[1], ...m[2].split('/').map((x) => x.trim())].filter(Boolean);
  }
  let n = 3;
  for (const c of cs) {
    const m = c.match(/sceneExamples 恰好 (\d+) 条/);
    if (m) n = Number(m[1]);
  }
  const payload = {
    mnemonic: '用词根联想的方式记住它',
    wordRoot: `${record.word} 的词根线索`,
    sceneExamples: Array.from({ length: n }, (_, i) => ({
      en: `The ${forms[i % forms.length]} shows up in sentence ${i + 1}.`,
      zh: `这是第 ${i + 1} 条例句的中文翻译。`,
      scene: `场景 ${i + 1}`,
    })),
    confusable: '与近义词的区别在于搭配',
  };
  return async () => ({ message: { content: JSON.stringify(payload) }, usage: null });
}

/** 坏桩：全输出废话，用来确认打分器能把 0 分算出来 */
const badStub = async () => ({ message: { content: '我不太确定，你能再说一遍吗？' }, usage: null });

// ============================================================
// 打分
// ============================================================
const eq = (a, b) => JSON.stringify(a) === JSON.stringify(b);

function scoreRoute(record, actual, err) {
  const exp = record.expect ?? {};
  const expTools = exp.tools ?? [];
  const isClarify = exp.clarify === true;
  const names = actual.map((a) => a.name);
  const out = {
    id: record.id, kind: 'route', intent: exp.intent ?? null, tags: record.tags ?? [],
    text: record.text, expected: isClarify ? ['ask_user'] : expTools, actual: names,
    actual_calls: actual.map((a) => ({ name: a.name, args: a.args })),
    error: err ?? null,
  };

  // 期望「不调任何工具」（tools: [] 且非 clarify）：正确行为就是一条动作都不出。
  // 这时如果模型真调了工具（哪怕是 dict_lookup），应当判失败。
  const isNoTool = !isClarify && expTools.length === 0;
  out.no_tool = isNoTool;

  out.json_ok = isNoTool ? true : actual.length > 0;
  out.first_tool_ok = isNoTool
    ? names.length === 0
    : names.length > 0 && names[0] === (isClarify ? 'ask_user' : expTools[0]);
  out.seq_ok = isNoTool ? names.length === 0 : eq(names, isClarify ? ['ask_user'] : expTools);

  const expArgs = exp.args ?? {};
  const firstWithArgs = actual.find((a) => Object.keys(expArgs).length > 0 && a.name === (isClarify ? 'ask_user' : expTools[0]));
  out.args_checked = Object.keys(expArgs).length > 0;
  out.args_ok = Object.keys(expArgs).length === 0
    ? true
    : Boolean(firstWithArgs) && Object.entries(expArgs).every(([k, v]) => firstWithArgs.args?.[k] === v);

  out.finish_ok = (isClarify || isNoTool) ? true : names.includes('finish') && names[names.length - 1] === 'finish';
  out.pass = isNoTool
    ? names.length === 0
    : (isClarify ? names[0] === 'ask_user' : (out.seq_ok && out.args_ok));
  out.steps = names.length;
  return out;
}

/** content 的约束校验：按已知句式做可判定检查，认不出的约束记为 unchecked */
function checkConstraints(obj, record) {
  const cs = record.expect?.constraints ?? [];
  const checks = [];
  const seg = (obj?.sceneExamples ?? []);
  for (const c of cs) {
    let ok = null;
    let m;
    if ((m = c.match(/sceneExamples 恰好 (\d+) 条/))) {
      ok = Array.isArray(seg) && seg.length === Number(m[1]);
    } else if ((m = c.match(/每条例句都含 (\S+)\s*$/))) {
      const base = m[1].toLowerCase();
      ok = Array.isArray(seg) && seg.length > 0 && seg.every((e) =>
        String(e?.en ?? '').toLowerCase().includes(base));
    } else if ((m = c.match(/每条例句都含 (\S+) 或其词形（([^）]+)）/))) {
      const bases = [m[1], ...m[2].split('/').map((s) => s.trim())].filter(Boolean).map((s) => s.toLowerCase());
      ok = Array.isArray(seg) && seg.length > 0 && seg.every((e) => {
        const en = String(e?.en ?? '').toLowerCase();
        return bases.some((b) => new RegExp(`\\b${b.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}`).test(en));
      });
    } else if (c.includes('en / zh / scene 三个字段都非空')) {
      ok = Array.isArray(seg) && seg.every((e) => e?.en && e?.zh && e?.scene);
    } else if (c.includes('mnemonic 是中文')) {
      const mn = String(obj?.mnemonic ?? '');
      const hasCJK = /[\u4e00-\u9fff]/.test(mn);
      const longEnglish = /(?:[A-Za-z]{3,}\s+){3,}/.test(mn);
      ok = hasCJK && !longEnglish;
    }
    checks.push({ constraint: c, ok });
  }
  const judged = checks.filter((x) => x.ok !== null);
  return {
    checks,
    unchecked: checks.length - judged.length,
    pass: judged.length > 0 && judged.every((x) => x.ok === true),
  };
}

function scoreContent(record, parsed, err) {
  const out = {
    id: record.id, kind: 'content', word: record.word, level: record.level,
    tags: record.tags ?? [], error: err ?? null,
  };
  out.json_ok = Boolean(parsed);
  if (!parsed) {
    out.pass = false; out.constraint_pass = 0; out.constraint_total = (record.expect?.constraints ?? []).length;
    return out;
  }
  const r = checkConstraints(parsed, record);
  out.pass = r.pass;
  out.constraint_pass = r.checks.filter((x) => x.ok === true).length;
  out.constraint_total = r.checks.length;
  out.unchecked = r.unchecked;
  out.failed = r.checks.filter((x) => x.ok === false).map((x) => x.constraint);
  return out;
}

// ============================================================
// 跑一条记录
// ============================================================
function routeMessages(record) {
  return [
    { role: 'system', content: SYSTEM },
    { role: 'user', content: record.text },
  ];
}

async function runRoute(record, env, callModel) {
  const messages = routeMessages(record);
  const actual = [];
  let usage = null;
  try {
    for (let step = 0; step < MAX_STEPS; step += 1) {
      const { message, usage: u } = await callModel(messages);
      if (u) usage = u;
      const action = parseAction(message);
      if (!action) break;
      actual.push(action);
      if (action.name === 'finish' || action.name === 'ask_user') break;
      const obs = env(action.name, action.args ?? {});
      const callId = `call_${step}`;
      messages.push({
        role: 'assistant',
        content: message.content ?? '',
        tool_calls: [{ id: callId, type: 'function', function: { name: action.name, arguments: JSON.stringify(action.args ?? {}) } }],
      });
      messages.push({ role: 'tool', tool_call_id: callId, content: JSON.stringify(obs) });
    }
    return { result: scoreRoute(record, actual, null), usage, messages };
  } catch (e) {
    return { result: scoreRoute(record, actual, e.message), usage, messages };
  }
}

function contentMessages(record) {
  const spec = TOOLS.find((t) => t.name === 'tutor_content');
  return [
    { role: 'system', content: '你是英语教学卡片生成器。只输出一个 JSON 对象，不要任何解释或代码块标记。' },
    {
      role: 'user',
      content: [
        `单词：${record.word}`,
        `用户 CEFR 水平：${record.level}`,
        '请按下面的结构输出（字段含义见后）：',
        JSON.stringify({ mnemonic: '', wordRoot: '', sceneExamples: [{ en: '', zh: '', scene: '' }], confusable: '' }, null, 2),
        `字段说明：${spec?.description ?? ''}`,
      ].join('\n'),
    },
  ];
}

async function runContent(record, callModel) {
  try {
    const { message, usage } = await callModel(contentMessages(record));
    const text = String(message?.content ?? '').trim();
    const fence = text.match(/```(?:json)?\s*([\s\S]*?)```/i);
    const body = fence ? fence[1].trim() : text;
    let parsed = safeJSON(body);
    if (!parsed) {
      const a = body.indexOf('{'); const b = body.lastIndexOf('}');
      if (a >= 0 && b > a) parsed = safeJSON(body.slice(a, b + 1));
    }
    return { result: scoreContent(record, parsed, null), usage };
  } catch (e) {
    return { result: scoreContent(record, null, e.message), usage: null };
  }
}

// ============================================================
// 汇总：总体 + 按意图 + 按标签（现象）分层
// ============================================================
function pct(a, b) { return b ? `${((a / b) * 100).toFixed(1)}%` : '—'; }

function summarize(rows) {
  const n = rows.length;
  const s = {
    n,
    json: rows.filter((r) => r.json_ok).length,
    first: rows.filter((r) => r.first_tool_ok).length,
    seq: rows.filter((r) => r.seq_ok).length,
    args: rows.filter((r) => r.args_checked && r.args_ok).length,
    argsN: rows.filter((r) => r.args_checked).length,
    finish: rows.filter((r) => r.finish_ok).length,
    pass: rows.filter((r) => r.pass).length,
    err: rows.filter((r) => r.error).length,
  };
  return s;
}

function printTable(title, groups) {
  console.log(`\n${title}`);
  const head = ['分组', 'n', 'JSON', '首工具', '序列', '参数', 'finish', '通过'];
  const widths = [16, 4, 6, 7, 6, 6, 7, 6];
  console.log(head.map((h, i) => h.padEnd(widths[i])).join(' '));
  console.log(widths.map((w) => '─'.repeat(w)).join(' '));
  for (const [name, s] of groups) {
    console.log([
      name.padEnd(widths[0]).slice(0, widths[0]),
      String(s.n).padEnd(widths[1]),
      pct(s.json, s.n).padEnd(widths[2]),
      pct(s.first, s.n).padEnd(widths[3]),
      pct(s.seq, s.n).padEnd(widths[4]),
      (s.argsN && s.argsN !== s.n ? `${s.args}/${s.argsN}` : pct(s.args, s.n)).padEnd(widths[5]),
      pct(s.finish, s.n).padEnd(widths[6]),
      pct(s.pass, s.n).padEnd(widths[7]),
    ].join(' '));
  }
}

// ============================================================
// main
// ============================================================
async function main() {
  if (!existsSync(FILE)) { console.error(`找不到评测集 ${FILE}`); process.exit(1); }
  const all = readFileSync(FILE, 'utf8').split(/\r?\n/).filter(Boolean).map((l) => JSON.parse(l));
  let records = all;
  if (TASK !== 'all') records = records.filter((r) => r.kind === TASK);
  if (LIMIT > 0) records = records.slice(0, LIMIT);

  const offline = MODEL === 'oracle' || MODEL === 'stub';
  if (!offline && !BASE_URL) {
    console.error('需要 --base-url（或用 --model oracle 做离线自检）');
    process.exit(1);
  }
  if (MODEL === 'stub' && TASK === 'all') {
    // stub 只适合 route，content 会全失败，这里不拦，只是提示
    console.log('（提示：--model stub 是坏桩，content 会全 0，这是预期行为）');
  }

  console.log(`评测集   ${FILE}`);
  console.log(`记录数   ${records.length}（task=${TASK}）`);
  console.log(`模型     ${MODEL}${offline ? '（离线桩）' : ` @ ${BASE_URL}`}`);
  console.log(`温度     ${TEMPERATURE}   并发 ${CONCURRENCY}   单条最大步数 ${MAX_STEPS}`);

  const env = makeEnv();
  let idx = 0;
  const results = new Array(records.length);
  let totalUsage = { prompt_tokens: 0, completion_tokens: 0 };
  const traceHolder = [];

  async function worker() {
    while (true) {
      const i = idx++;
      if (i >= records.length) return;
      const rec = records[i];
      const callModel = offline
        ? (MODEL === 'oracle'
          ? (rec.kind === 'content' ? makeOracleContent(rec) : makeOracle(rec))
          : async () => badStub())
        : (msgs, opts) => chat(msgs, opts);

      const { result, usage, messages } = rec.kind === 'route'
        ? await runRoute(rec, env, callModel)
        : await runContent(rec, (m) => callModel(m, { tools: false }));
      results[i] = result;
      if (TRACE && rec.id === TRACE && messages) traceHolder.push({ id: rec.id, messages });
      if (usage) {
        totalUsage.prompt_tokens += usage.prompt_tokens ?? 0;
        totalUsage.completion_tokens += usage.completion_tokens ?? 0;
      }
      if (!AS_JSON) {
        const mark = result.pass ? '✓' : '✗';
        process.stdout.write(`\r  进度 ${String(i + 1).padStart(3)}/${records.length}  ${mark} ${result.id}      `);
      }
    }
  }
  await Promise.all(Array.from({ length: Math.min(CONCURRENCY, records.length) }, worker));
  if (!AS_JSON) process.stdout.write('\n');

  if (TRACE) {
    if (!traceHolder.length) console.log(`\n（--trace ${TRACE}：没找到记录或该记录无轨迹）`);
    for (const t of traceHolder) {
      console.log(`\n======== 轨迹 ${t.id} ========`);
      for (const m of t.messages) {
        const calls = (m.tool_calls ?? []).map((c) => `${c.function.name}(${c.function.arguments})`).join(', ');
        console.log(`[${m.role}] ${calls || String(m.content ?? '').slice(0, 400)}`);
      }
    }
  }

  // ---- 写原始结果 ----
  mkdirSync(dirname(OUT), { recursive: true });
  writeFileSync(OUT, results.map((r) => JSON.stringify(r)).join('\n') + '\n', 'utf8');

  // ---- 汇总 ----
  const routeRows = results.filter((r) => r.kind === 'route');
  const contentRows = results.filter((r) => r.kind === 'content');

  console.log('\n================ 汇总 ================');
  if (routeRows.length) {
    printTable(`route（${routeRows.length} 条）`, [['总体', summarize(routeRows)]]);
    const byIntent = new Map();
    for (const r of routeRows) {
      const k = r.no_tool ? 'no_tool（直接答）'
        : (r.intent ?? (r.expected?.[0] === 'ask_user' ? 'clarify' : '未标'));
      if (!byIntent.has(k)) byIntent.set(k, []);
      byIntent.get(k).push(r);
    }
    printTable('按意图分层', [...byIntent.entries()].map(([k, v]) => [k, summarize(v)]));

    const byTag = new Map();
    for (const r of routeRows) for (const t of r.tags ?? []) {
      if (!byTag.has(t)) byTag.set(t, []);
      byTag.get(t).push(r);
    }
    if (byTag.size) printTable('按现象（tags）分层', [...byTag.entries()].map(([k, v]) => [k, summarize(v)]));
  }

  if (contentRows.length) {
    const n = contentRows.length;
    const jsonOk = contentRows.filter((r) => r.json_ok).length;
    const pass = contentRows.filter((r) => r.pass).length;
    const cTotal = contentRows.reduce((a, r) => a + (r.constraint_total ?? 0), 0);
    const cPass = contentRows.reduce((a, r) => a + (r.constraint_pass ?? 0), 0);
    console.log(`\ncontent（${n} 条）`);
    console.log(`  JSON 合法   ${pct(jsonOk, n)}`);
    const cUnchecked = contentRows.reduce((a, r) => a + (r.unchecked ?? 0), 0);
    console.log(`  约束通过率  ${pct(cPass, cTotal)}（${cPass}/${cTotal} 条约束）`);
    if (cUnchecked) console.log(`  ⚠ 未识别约束 ${cUnchecked} 条（请补 checkConstraints 的句式）`);
    console.log(`  整条通过    ${pct(pass, n)}`);
    const failed = new Map();
    for (const r of contentRows) for (const f of r.failed ?? []) failed.set(f, (failed.get(f) ?? 0) + 1);
    if (failed.size) {
      console.log('  失败最多的约束：');
      for (const [k, v] of [...failed.entries()].sort((a, b) => b[1] - a[1]).slice(0, 5)) {
        console.log(`    ${String(v).padStart(3)} × ${k}`);
      }
    }
  }

  const errRows = results.filter((r) => r.error);
  if (errRows.length) {
    console.log(`\n调用出错 ${errRows.length} 条，前 3 条：`);
    for (const r of errRows.slice(0, 3)) console.log(`  ${r.id}: ${r.error}`);
  }
  console.log(`\n原始结果 → ${OUT}`);
  if (totalUsage.prompt_tokens || totalUsage.completion_tokens) {
    console.log(`token 用量：输入 ${totalUsage.prompt_tokens}，输出 ${totalUsage.completion_tokens}`);
  }

  if (AS_JSON) {
    console.log(JSON.stringify({
      file: FILE, model: MODEL, task: TASK, n: results.length,
      route: routeRows.length ? summarize(routeRows) : null,
      content: contentRows.length
        ? {
            n: contentRows.length,
            json: contentRows.filter((r) => r.json_ok).length,
            pass: contentRows.filter((r) => r.pass).length,
          }
        : null,
      out: OUT,
    }));
  }

  const failed = results.filter((r) => !r.pass).length;
  process.exitCode = failed === 0 ? 0 : 1;
}

main().catch((e) => { console.error(e); process.exit(1); });
