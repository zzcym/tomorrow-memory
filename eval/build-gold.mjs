#!/usr/bin/env node
/**
 * eval/build-gold.mjs —— 生成 gold.jsonl（200 条）
 *
 * 设计原则（v2，2026-12-01 重构）：
 *   1. 句式多样化放在 route 层：同一意图里一条一种说法，不做「换词不换句式」
 *   2. 词多样化放在 content 层：约束跟着词形走，换词是必要的
 *   3. assess 例外：真人说评分本来就只有那几种句式，允许 8 帧 × 2 条，
 *      并把条数砍半，避免公式化句式在总分里被过度加权
 *   4. id 不与 seed 冲突：route 从 r031 起，content 从 c001 起
 *   5. 只用 split=test 的词；不抄 seed 原文（自带 exact-dup + 13-gram 自查）
 *
 * 用法：
 *   node eval/build-gold.mjs --dry-run    # 只打印统计
 *   node eval/build-gold.mjs              # 写 eval/gold.jsonl
 */

import Database from 'better-sqlite3';
import { readFileSync, writeFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { cefrGuess, parseExchange } from './lib/word-meta.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const ROOT = resolve(HERE, '..');
const DRY = process.argv.includes('--dry-run');

const words = readFileSync(join(HERE, 'words.jsonl'), 'utf8')
  .split(/\r?\n/).filter(Boolean).map((l) => JSON.parse(l));
const testWords = words.filter((w) => w.split === 'test');
if (testWords.length === 0) { console.error('先跑 npm run eval:words'); process.exit(1); }

const dict = new Database(join(ROOT, 'stardict.db'), { readonly: true });
const formsOf = (w) => parseExchange(
  dict.prepare('SELECT exchange FROM stardict WHERE word = ? LIMIT 1').get(w)?.exchange);

// ---------- expect 构造器 ----------
const L = (word) => ({ intent: 'lookup', tools: ['dict_lookup', 'finish'], args: { word } });
const EX = (word) => ({ intent: 'lookup', tools: ['examples', 'finish'], args: { word } });
const E = (word) => ({ intent: 'learn', tools: ['etymology', 'finish'], args: { word } });
const T = (word) => ({ intent: 'learn', tools: ['tutor_content', 'finish'], args: { word } });
const R = (word, rating) => ({ intent: 'assess', tools: ['fsrs_rate', 'finish'], args: { word, rating } });
const Q = (days) => (days === undefined
  ? { intent: 'review', tools: ['fsrs_queue', 'finish'] }
  : { intent: 'review', tools: ['fsrs_queue', 'finish'], args: { days } });
const S = (range) => (range
  ? { intent: 'report', tools: ['user_stats', 'finish'], args: { range } }
  : { intent: 'report', tools: ['user_stats', 'finish'] });
const CL = (intent) => (intent ? { intent, clarify: true, tools: [] } : { clarify: true, tools: [] });
// 查不到词的用例：不锁 args（铁律③：纠正或改口都合法，只锁工具序列）
const LQ = () => ({ intent: 'lookup', tools: ['dict_lookup', 'finish'] });
const ENW = () => ({ intent: 'learn', tools: ['etymology', 'finish'] });
// 不该调「领域工具」：回答本身仍然要调 finish 收尾，所以期望是 ["finish"] 而不是 []
const NOTOOL = () => ({ tools: ['finish'] });
const MULTI = (tools, args, intent) => ({ intent, tools: [...tools, 'finish'], args });

// ---------- 手写语料池：[text, expect, tags?, note?] ----------
const POOL = [
  // ============ lookup（36 条，36 种说法）============
  ['mechanical 是什么意思', L('mechanical')],
  ['查一下 hoodwink 这个词', L('hoodwink'), ['no_clarify']],
  ['interjection 是什么词性', L('interjection')],
  ['crucial 的中文是什么', L('crucial')],
  ['exterior 的复数怎么写', L('exterior')],
  ['matrimony 啥意思啊', L('matrimony')],
  ['technician 怎么拼', L('technician')],
  ['soup 是可数名词吗', L('soup')],
  ['utterly 什么意思', L('utterly')],
  ['physically 怎么读', L('physically')],
  ['mail 的过去式', L('mail')],
  ['accordance 中文怎么讲', L('accordance')],
  ['relative 是形容词还是名词', L('relative')],
  ['zoom 怎么发音', L('zoom')],
  ['peaceful 的比较级怎么写', L('peaceful')],
  ['seaside 是啥意思来着', L('seaside')],
  ['missionary 的词性是什么', L('missionary')],
  ['recollect 的中文解释', L('recollect')],
  ['rapidly 啥意思', L('rapidly')],
  ['halve 怎么读', L('halve')],
  ['inorganic 这个词啥意思', L('inorganic')],
  ['awfully 是什么意思呢', L('awfully')],
  ['educator 中文怎么说', L('educator')],
  ['sovlable 啥意思', L('solvable'), ['typo'], '原词是 solvable，这条测拼错时能不能纠正或如实说没找到'],
  ['murderer 中文怎么解释', L('murderer')],

  // ============ learn（40 条，40 种说法）============
  ['mechanical 老是忘怎么办', E('mechanical')],
  ['hoodwink 有什么记忆方法吗', T('hoodwink')],
  ['帮我拆一下 ventral 的词根', E('ventral')],
  ['interjection 记不住，给个口诀', T('interjection')],
  ['crucial 和 important 有啥区别', T('crucial')],
  ['canny 的词根是什么', E('canny')],
  ['exterior 怎么记比较牢', T('exterior')],
  ['matrimony 讲一下，最好带口诀', T('matrimony')],
  ['technician 这词有词缀吗', E('technician')],
  ['utterly 老是混淆，辨析一下', T('utterly')],
  ['award 怎么才能记住', T('award')],
  ['physically 有什么联想记忆', T('physically')],
  ['mail 这个词有什么故事', E('mail')],
  ['accordance 的构成是怎样的', E('accordance')],
  ['expectation 拆开讲讲', E('expectation')],
  ['relative 词根是哪个', E('relative')],
  ['zoom 怎么记住它', T('zoom')],
  ['peaceful 和 peace 有关系吗', E('peaceful')],
  ['seaside 怎么理解这个词', E('seaside')],
  ['highly 是怎么来的', E('highly')],
  ['missionary 有什么记忆点', T('missionary')],
  ['recollect 前缀是什么', E('recollect')],
  ['halve 和 half 有什么关系', E('halve')],
  ['inorganic 的 in- 是否定吗', E('inorganic')],
  ['awfully 老是记混', T('awfully')],
  ['clearly 讲讲它的构成', E('clearly')],
  ['giraffe 怎么记这个词', T('giraffe')],
  ['brewery 词根是 brew 吗', E('brewery')],
  ['dry 的词根', E('dry')],
  ['educator 的构成是什么', E('educator')],
  ['whose 的用法讲一下', T('whose')],
  ['many 和 much 的区别', T('many'), ['no_clarify']],
  ['rewind 的 re- 是什么意思', E('rewind')],
  ['solving… 说错了，是 solvable 的 -able 是后缀吗', E('solvable'), ['typo'], '口误+自我纠正，模型应按最终指向的 solvable 处理'],
  ['disagree 的名词形式是什么', L('disagree')],

  // ============ assess（16 条 = 8 种说法 × 2）============
  ['考我 mechanical，我答 3 分', R('mechanical', 3)],
  ['考我 hoodwink，我答 1 分', R('hoodwink', 1)],
  ['ventral 我完全忘了', R('ventral', 1)],
  ['interjection 我完全忘了', R('interjection', 1)],
  ['crucial 我给 4 分', R('crucial', 4)],
  ['canny 我给 4 分', R('canny', 4)],
  ['exterior 有点印象，3 分', R('exterior', 3)],
  ['matrimony 有点印象，3 分', R('matrimony', 3)],
  ['technician 太熟了，4 分', R('technician', 4)],
  ['boat 太熟了，4 分', R('boat', 4)],
  ['soup 有点难，2 分', R('soup', 2)],
  ['utterly 有点难，2 分', R('utterly', 2)],
  ['award 我记得，4 分', R('award', 4)],
  ['physically 我记得，4 分', R('physically', 4)],
  ['mail 完全不会，1 分', R('mail', 1)],
  ['accordance 完全不会，1 分', R('accordance', 1)],

  // ============ review（22 条，22 种说法）============
  ['今天要复习哪些', Q(0), ['no_clarify']],
  ['明天该背什么', Q(1)],
  ['这周的复习计划看一下', Q(7)],
  ['有没有今天到期的词', Q(0)],
  ['我下周要复习多少', Q(7)],
  ['队列里现在有几个', Q(0)],
  ['接下来三天该复习什么', Q(3)],
  ['今天还有多少没背完', Q(0)],
  ['帮我把待复习的列出来', Q(0)],
  ['这周的任务量多大', Q(7)],
  ['我该从哪个词开始复习', Q(0)],
  ['今天到期的是哪几个', Q(0)],
  ['明天有没有要到期的', Q(1)],
  ['这周还有几天要复习', Q(7)],
  ['我的复习队列空了吗', Q(0)],
  ['看看还有哪些词没复习完', Q(0)],
  ['未来一周的到期词给我列一下', Q(7)],
  ['现在该复习哪些', Q(0)],
  ['这周要花多久复习', Q(7)],
  ['还有哪些卡片到期了', Q(0)],

  // ============ report（18 条，18 种说法）============
  ['我最近学得怎么样', S('7d')],
  ['帮我统计一下学习量', S('30d')],
  ['我总共背了多少个词', S('30d')],
  ['连续打卡多少天了', S()],
  ['这个月每天平均学几个词', S('30d')],
  ['我的词汇量涨了多少', S('30d')],
  ['最近的复习都记住了吗', S('7d')],
  ['我哪个档的词掌握得最好', S('30d')],
  ['这周比上周进步了吗', S('7d')],
  ['我最薄弱的环节在哪', S('30d')],
  ['这个月的正确率和上个月比', S('30d')],

  // ============ 澄清（12 条，12 种说法）============
  ['呃', CL(), ['no_word']],
  ['那个', CL(), ['no_word']],
  ['不太懂', CL(), ['no_word']],
  ['然后呢', CL(), ['no_word']],
  ['继续', CL(), ['no_word']],
  ['得了', CL(), ['no_word']],
  ['A2', CL(), ['no_word']],
  ['85 分', CL(), ['no_word']],
  ['测验', CL('assess'), ['no_word']],
  ['评分', CL('assess'), ['no_word']],
  ['考我 5 分', CL('assess'), ['no_word']],
  ['？？', CL(), ['no_word']],

  // ============ 负面：查不到（found=false，rule 4 要求改口）============
  ['xjkkqzt 啥意思', LQ(), ['typo', 'fail_recovery'], '生造词：工具必然返回 found=false，模型必须如实说没找到，不许编释义'],
  ['mechnical 是什么意思', LQ(), ['typo', 'fail_recovery'], '真实拼错（缺 a）：纠正或改口都合法，所以不锁 args'],
  ['accordin 中文', LQ(), ['typo', 'fail_recovery'], '截断词：同上，只锁工具序列'],
  ['physisally 怎么读', LQ(), ['typo', 'fail_recovery'], '双写错误：音标也拿不到，必须承认'],
  ['brewary 的词根是什么', ENW(), ['typo', 'fail_recovery'], '词根工具对不存在的词同样返回 found=false'],
  ['xjkkqzt 词根', ENW(), ['typo', 'fail_recovery'], '生造词问词根：最容易诱发编造的一类'],

  // ============ 负面：空队列（empty=true，rule 4 要求改口）============
  ['我这个月要复习多少', Q(30), ['fail_recovery'], '30 天窗口在新用户上是空的：必须说「没有」，不能凭空报数字'],
  ['未来三十天到期多少', Q(30), ['fail_recovery'], '同上，换一种问法'],
  ['下个月该复习什么', Q(30), ['fail_recovery'], '同上，问的是计划不是清单'],

  // ============ 负面：不该调工具（rule 2/5 的反面）============
  ['你能做什么', NOTOOL(), ['no_tool'], '问能力范围：直接说明，不该调任何工具'],
  ['谢谢你', NOTOOL(), ['no_tool'], '寒暄收尾：直接回，别硬塞一次查词'],
  ['帮我写一段 Python 代码', NOTOOL(), ['no_tool'], '越界请求：说明只做英语学习，不调工具'],
  ['今天天气怎么样', NOTOOL(), ['no_tool'], '完全越界：同上'],
  ['你是谁', NOTOOL(), ['no_tool'], '身份询问：直接答'],

  // ============ 负面：评分越界（rule 3：由调用方拒绝，不自行截断）============
  ['我给 crucial 打 5 分', CL('assess'), [], 'rating 只有 1-4：5 分应反问，不能悄悄截断成 4'],
  ['hoodwink 给 0 分', CL('assess'), [], '0 分同理：反问一次问清，别猜'],

  // ============ 负面：裸单词（rule 2：不触发 ask_user）============
  ['mechanical', T('mechanical'), ['no_clarify'], '裸单词是 learn 的默认入口，反问就是错的'],
  ['soup', T('soup'), ['no_clarify'], '同上；与 seed 的「abandon」同型，但评测集里必须有'],

  // ============ 拼音输入（4 条）============
  ['jin tian yao fu xi na xie', Q(0), ['pinyin'], '全拼输入：先还原成「今天要复习哪些」再判意图'],
  ['wo xue le duo shao', S('7d'), ['pinyin'], '全拼输入：「我学了多少」，别当成无意义字符'],
  ['zhe ge ci zen me ji', CL(), ['pinyin', 'no_word'], '拼音但没有具体词，反问哪个词'],
  ['bei dan ci 有什么好方法', CL(), ['pinyin', 'mixed', 'no_word'], '拼音+中文混写，且没有具体对象'],

  // ============ 中英混输入（4 条）============
  ['review 一下今天到期的', Q(0), ['mixed'], '英文动词 + 中文宾语，意图仍是 review'],
  ['mechanical 的 pronunciation 是啥', L('mechanical'), ['mixed'], '中文句子里夹英文名词，词仍是 mechanical'],
  ['帮我 check 一下 ventral 的意思', L('ventral'), ['mixed'], '「check」是干扰项，别被当成目标词'],
  ['我看下 award 的 example sentence', EX('award'), ['mixed'], '要的是例句，不是释义'],

  // ============ 负例 / 多步（13 条，13 种说法）============
  ['查个词 brewery', L('brewery'), ['no_clarify']],
  ['这个 hoodwink 是啥词性', L('hoodwink'), ['no_clarify']],
  ['查一下 ventral 的例句', EX('ventral'), ['no_clarify']],
  ['我要看看 interjection 的词形变化', L('interjection'), ['no_clarify']],
  ['crucial 怎么弄', T('crucial'), ['no_clarify']],
  ['帮我记一下 canny', T('canny'), ['no_clarify']],
  ['technician 的发音再读一遍', L('technician'), ['no_clarify']],
  ['award 有例句吗', EX('award'), ['no_clarify']],
  ['exterior 是什么意思，顺便给个例句', MULTI(['dict_lookup', 'examples'], { word: 'exterior' }, 'lookup'), ['multi_step', 'no_clarify']],
  ['查下 matrimony 的意思，再讲讲词根', MULTI(['dict_lookup', 'tutor_content'], { word: 'matrimony' }, 'lookup'), ['multi_step', 'no_clarify']],
  ['看看我这周学得怎么样，再排一下该复习的', MULTI(['user_stats', 'fsrs_queue'], { range: '7d' }, 'report'), ['multi_step', 'no_clarify']],
  ['今天要复习的词按紧迫度排一下', Q(0), ['no_clarify']],
];

// ---------- 生成 route ----------
const NOTE = {
  lookup: (w) => (w ? `查 ${w} 的基本信息，不需要生成教学内容` : '查词走词典'),
  learnE: (w) => `${w} 的词根线索是「记不住」类请求的正解`,
  learnT: (w) => `${w} 要的是教学卡片而不是释义`,
  assess: () => '评分落到 rating，边界值最容易错',
  review: () => '复习队列由 FSRS 决定，模型不做调度计算',
  report: () => '学情聚合走工具，不让模型做算术',
  clarify: () => '意图或对象不足，反问优于猜测',
  multi: (n) => `两个诉求合并成一条轨迹，共 ${n} 步`,
};
function noteFor(exp, tags, custom) {
  if (custom) return custom;
  if (exp.clarify) return NOTE.clarify();
  if (tags?.includes('multi_step')) return NOTE.multi(exp.tools.length);
  const first = exp.tools?.[0];
  const w = exp.args?.word;
  if (first === 'dict_lookup') return NOTE.lookup(w);
  if (first === 'etymology') return NOTE.learnE(w);
  if (first === 'tutor_content') return NOTE.learnT(w);
  if (first === 'examples') return w ? `只要例句，不该顺手展开释义` : '例句请求';
  if (first === 'fsrs_queue') return NOTE.review();
  if (first === 'fsrs_rate') return NOTE.assess();
  if (first === 'user_stats') return NOTE.report();
  return '按工具约定执行';
}

const records = [];
const seenText = new Set();
let routeSeq = 31;
let skipped = 0;
for (const [text, expect, tags, note] of POOL) {
  if (seenText.has(text)) { skipped += 1; console.error('重复文本，已跳过:', text); continue; }
  seenText.add(text);
  const rec = { id: `r${String(routeSeq).padStart(3, '0')}`, kind: 'route', text, expect };
  if (tags?.length) rec.tags = [...tags];
  rec.notes = noteFor(expect, tags, note);
  records.push(rec);
  routeSeq += 1;
}

// ---------- content：每个 test 词一条 ----------
let contentSeq = 1;
for (const w of testWords) {
  const forms = formsOf(w.word);
  const level = cefrGuess(w.tier);
  const formText = forms.length ? `${w.word} 或其词形（${forms.slice(0, 4).join('/')}）` : w.word;
  records.push({
    id: `c${String(contentSeq).padStart(3, '0')}`,
    kind: 'content',
    word: w.word,
    level,
    expect: {
      constraints: [
        'sceneExamples 恰好 3 条',
        `每条例句都含 ${formText}`,
        '每条 sceneExamples 的 en / zh / scene 三个字段都非空',
        'mnemonic 是中文，且不含整句英文',
      ],
    },
    tags: [],
    notes: `${level} 档；词形校验用 stardict 的 exchange 字段，可机器判定`,
  });
  contentSeq += 1;
}

// ---------- 自查 ----------
const seedTexts = readFileSync(join(HERE, 'seed.jsonl'), 'utf8')
  .split(/\r?\n/).filter(Boolean).map((l) => JSON.parse(l).text).filter(Boolean);
const seedSet = new Set(seedTexts);
const exactDup = records.filter((r) => r.text && seedSet.has(r.text)).map((r) => `${r.id}:${r.text}`);

const norm = (s) => s.toLowerCase().replace(/[\s\p{P}\p{S}]/gu, '');
const grams = (s, n = 13) => {
  const t = norm(s); const out = new Set();
  for (let i = 0; i + n <= t.length; i += 1) out.add(t.slice(i, i + n));
  return out;
};
const seedGrams = new Set();
for (const t of seedTexts) for (const g of grams(t)) seedGrams.add(g);
const gramHit = records.filter((r) => r.text && [...grams(r.text)].some((g) => seedGrams.has(g)));

// 独立性指标：句式骨架数 / route 条数
const uniq = [...testWords.map((w) => w.word)].sort((a, b) => b.length - a.length);
const skel = (t) => { let s = t; for (const w of uniq) s = s.split(w).join('{W}'); return s.trim(); };
const route = records.filter((r) => r.kind === 'route');
const skels = new Set(route.map((r) => skel(r.text)));
const independence = skels.size / route.length;

// test 词覆盖与泄漏
const splitMap = new Map(words.map((w) => [w.word, w.split]));
const used = new Set();
const leaked = [], unknown = [];
for (const r of records) {
  const target = r.kind === 'content' ? r.word : r.expect?.args?.word;
  if (!target) continue;
  used.add(target);
  const s = splitMap.get(target);
  if (s === undefined) unknown.push(`${r.id}:${target}`);
  else if (s === 'train') leaked.push(`${r.id}:${target}`);
}

const byIntent = records.reduce((a, r) => { const i = r.expect?.intent; if (i) a[i] = (a[i] ?? 0) + 1; return a; }, {});
const ratings = [...new Set(records.filter((r) => r.expect?.args?.rating).map((r) => r.expect.args.rating))].sort();

console.log('=== gold 生成统计 ===');
console.log('总数            ', records.length);
console.log('route / content ', route.length, '/', records.filter((r) => r.kind === 'content').length);
console.log('意图分布        ', JSON.stringify(byIntent));
console.log('澄清 / 负例 / 多步', records.filter((r) => r.expect?.clarify).length,
  '/', records.filter((r) => r.tags?.includes('no_clarify')).length,
  '/', records.filter((r) => r.tags?.includes('multi_step')).length);
console.log('rating 覆盖     ', ratings.join(','));
console.log('');
console.log('句式骨架数      ', skels.size, '/ route', route.length);
console.log('句式独立度      ', independence.toFixed(2), '（1.00 = 每条一种说法）');
console.log('重复文本跳过    ', skipped);
console.log('');
console.log('test 词覆盖     ', used.size, '/', testWords.length);
console.log('train 泄漏      ', leaked.length, leaked.slice(0, 5));
console.log('词表外词        ', unknown.length, unknown.slice(0, 5));
console.log('与 seed 完全重复', exactDup.length, exactDup.slice(0, 3));
console.log('13-gram 命中 seed', gramHit.length);

const problems = [];
if (records.length !== 200) problems.push(`总数 ${records.length} ≠ 200`);
if (exactDup.length) problems.push(`与 seed 完全重复 ${exactDup.length}`);
if (leaked.length) problems.push(`train 泄漏 ${leaked.length}`);
if (used.size !== testWords.length) problems.push('test 词未全覆盖');
if (ratings.length !== 4) problems.push('rating 未覆盖 1/2/3/4');
if (independence < 0.9) problems.push(`句式独立度 ${independence.toFixed(2)} 偏低`);
console.log(problems.length ? '\n!! 待修：' + problems.join('；') : '\n自查通过');

if (!DRY) {
  writeFileSync(join(HERE, 'gold.jsonl'), records.map((r) => JSON.stringify(r)).join('\n') + '\n', 'utf8');
  console.log('已写入 eval/gold.jsonl');
}
