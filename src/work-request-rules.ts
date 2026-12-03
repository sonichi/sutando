/**
 * The relay agent's default check on a `work` request: local rules, no model call. The same three
 * decisions as the opt-in Gemini judge, from the same criteria: a duplicate of an open task, a
 * question when the request names a kind of thing but not which one, or submit with a lane.
 * What the rules cannot decide is submitted without a lane, as with no check at all.
 */

import { createGeminiTurnClassifier, createGeminiWorkCheck } from './work-request-check.js';
import type { TurnClassifier, WorkCheck, WorkCheckInput, WorkLane, WorkRequestCheck } from './work-request-check.js';
import type { RelayCheckChoice } from './voice-config.js';

const CJK = /[㐀-鿿豈-﫿]/;

/** Kinds of thing a request is about, singular, longest first; with the word asked about in Chinese. */
const EN_TYPES: ReadonlyArray<[string, string]> = [
	['pull request', 'PR'], ['pr', 'PR'], ['issue', 'issue'], ['ticket', 'ticket'], ['commit', 'commit'], ['branch', '分支'],
	['repository', '仓库'], ['repo', '仓库'], ['file', '文件'], ['document', '文档'], ['doc', '文档'], ['spreadsheet', '表格'],
	['deck', '幻灯片'], ['presentation', '幻灯片'], ['report', '报告'], ['notes', '纪要'], ['minutes', '纪要'], ['email', '邮件'],
	['meeting', '会议'], ['appointment', '约会'], ['person', '人'], ['contact', '人'], ['restaurant', '餐馆'],
];
const ZH_TYPES = ['PR', 'pr', 'issue', '拉取请求', '会议纪要', '会议', '纪要', '文件', '文档', '邮件', '餐馆', '餐厅', '报告', '分支', '仓库', '项目', '人(?![工类生物口民才气员])', '表格'];
const ZH_THE = new RegExp(`(?:那个|这个|那份|这份|那篇|这篇|那场|这场|那封|这封|那次|这次|那家|这家|那位|这位)\\s*(${ZH_TYPES.join('|')})`);
const EN_THE = /\b(?:the|that|this)\s+/gi;
/** Words after the noun that go on to say which one: "the PR from Susan", "the file I sent". */
const EN_WHICH = /^(?:from|by|with|about|on|for|in|at|called|named|titled|regarding|that|which|who|where|i|you|we|he|she|they)\b/i;
/** A selector picks one by itself: "the latest PR", "the first issue". */
const EN_SELECTOR = /\b(?:the|that|this)\s+(?:latest|last|newest|most recent|previous|first|next|oldest|current|only|same)\b/i;
const TYPE_WORDS = new Set(EN_TYPES.flatMap(([t]) => t.split(' ')));

/** A number, a quoted title, a path, file name or repo slug, or a proper name. */
export function hasIdentifier(text: string): boolean {
	if (/\d/.test(text)) return true;
	if (/["“”「」『』《》]|(?:^|\s)'[^'\s][^']*'/.test(text)) return true;
	if (/[A-Za-z0-9][._/][A-Za-z0-9]/.test(text)) return true;
	// A capitalised word that does not start a sentence and is not the kind of thing itself.
	for (const m of text.matchAll(/(?:[^.!?。！？\s]\s+|[㐀-鿿])([A-Z][a-z]+)/g)) {
		if (!TYPE_WORDS.has(m[1].toLowerCase()) && m[1] !== 'I') return true;
	}
	return false;
}

/** The kind of thing the request names without saying which one, or null. */
function unidentified(task: string): { en: string; zh: string } | null {
	if (hasIdentifier(task) || EN_SELECTOR.test(task)) return null;
	const z = ZH_THE.exec(task);
	if (z) { const w = z[1].toLowerCase() === 'pr' ? 'PR' : z[1]; return { en: w, zh: w }; }
	for (const d of task.matchAll(EN_THE)) {
		const rest = task.slice((d.index ?? 0) + d[0].length);
		for (const [t, zh] of EN_TYPES) {
			const m = new RegExp(`^${t.replace(' ', '\\s+')}(?:'s)?(?:\\s+(?:notes|minutes|status|summary|diff))?\\b`, 'i').exec(rest);
			if (!m) continue;
			if (EN_WHICH.test(rest.slice(m[0].length).trimStart())) return null;
			return { en: t === 'pr' || t === 'pull request' ? 'PR' : t, zh };
		}
	}
	return null;
}

function question(kind: { en: string; zh: string }, lang: string): string {
	if (CJK.test(lang)) return kind.zh === '人' ? '你说的是谁？' : /^[A-Za-z]/.test(kind.zh) ? `你说的是哪个 ${kind.zh}？` : `你说的是哪个${kind.zh}？`;
	return kind.en === 'person' || kind.en === 'contact' ? 'Who do you mean?' : `Which ${kind.en} do you mean?`;
}

const FILLER = new Set(['the', 'a', 'an', 'of', 'to', 'for', 'please', 'can', 'could', 'you', 'me', 'my', 'i', 'it', 'is', 'whats', 'on', 'in', 'and', 'up', 'just', 'again', '帮', '我', '一', '下', '的', '了', '吗', '请', '个']);
/** Latin words and numbers, single CJK characters, without filler, in the order spoken. */
function words(text: string): string[] {
	const out: string[] = [];
	for (const m of text.toLowerCase().replace(/['’]/g, '').matchAll(/[a-z0-9]+|[㐀-鿿豈-﫿]/g)) {
		if (!FILLER.has(m[0])) out.push(m[0]);
	}
	return out;
}
const numbersOf = (w: Set<string>) => [...w].filter((x) => /^\d+$/.test(x)).sort().join(',');

/** The same request again: the same numbers, nearly the same words, and the shared words in the same order. Anything less is a new request. */
export function sameRequest(a: string, b: string): boolean {
	const la = words(a); const lb = words(b);
	const wa = new Set(la); const wb = new Set(lb);
	if (!wa.size || !wb.size || numbersOf(wa) !== numbersOf(wb)) return false;
	let shared = 0;
	for (const x of wa) if (wb.has(x)) shared++;
	if (shared / (wa.size + wb.size - shared) < 0.85) return false;
	// "from Drafts to Archive" and "from Archive to Drafts" share every word; order tells them apart.
	const oa = la.filter((x) => wb.has(x)); const ob = lb.filter((x) => wa.has(x));
	return oa.length === ob.length && oa.every((x, k) => x === ob[k]);
}

const ARTIFACT = '(?:app|application|website|site|page|document|doc|report|article|essay|paper|code|script|program|tool|game|tracker|dashboard|proposal|spec|plan|deck|slides|presentation|picture|image|illustration|video|logo)s?';
const LONG_EN = new RegExp(`\\b(?:build|develop|implement|design|draw|paint|generate|research|investigate|analy[sz]e|compare|comparing|refactor|translate)\\b|\\b(?:create|make|write|draft)\\s+(?:[\\w-]+\\s+){0,5}?${ARTIFACT}\\b`, 'i');
const LONG_ZH = /做一个|写一[份篇个]|生成|画|研究|调研|分析|对比|开发|实现|设计|重构|翻译/;
const QUICK_EN = /\b(?:check|look\s*up|find|count|list|show|tell|get|status|open|send|reply|remind|schedule|cancel|close|merge|approve|search|read|summari[sz]e|email|message|what|when|where|who|which|how many)\b/i;
const QUICK_ZH = /查|看|找|数|列出|多少|状态|打开|发|回复|提醒|安排|取消|关闭|合并|搜索|读|总结/;

/** long when the request builds, writes, researches or draws; quick when it looks up, counts or sends; else none. */
export function ruleLane(task: string): WorkLane | undefined {
	if (LONG_EN.test(task) || LONG_ZH.test(task)) return 'long';
	if (QUICK_EN.test(task) || QUICK_ZH.test(task)) return 'quick';
	return undefined;
}

export function ruleWorkCheck(i: WorkCheckInput): WorkCheck {
	const task = i.task.trim();
	if (!task) return { action: 'submit' };
	for (const t of [...(i.openTasks ?? []), ...(i.answeredTasks ?? [])]) {
		if (sameRequest(task, t.text)) return { action: 'duplicate', of: t.id };
	}
	const kind = unidentified(task);
	const lastUser = i.recentConversation.split('\n').filter((l) => l.startsWith('user:')).map((l) => l.slice(5).trim()).at(-1) ?? '';
	// Not when the user's own last words name it: their answer to "which one?", or a name the request dropped.
	if (kind && !hasIdentifier(lastUser)) return { action: 'ask', question: question(kind, lastUser || task) };
	const lane = ruleLane(task);
	return lane ? { action: 'submit', lane } : { action: 'submit' };
}

export function createRuleWorkCheck(opts: { log?: (m: string) => void } = {}): WorkRequestCheck {
	return async (input) => {
		const v = ruleWorkCheck(input);
		opts.log?.(`[RelayAgent] work check (rules): ${v.action}${v.action === 'ask' ? ` (${v.question})` : v.action === 'duplicate' ? ` of ${v.of}` : v.lane ? ` ${v.lane}` : ''}`);
		return v;
	};
}

/** The relay's checks for a `relayCheck` choice: the rules on the work call by default; Gemini on both only when chosen. */
export function relayChecksFor(
	choice: RelayCheckChoice | null,
	opts: { apiKey: () => string | undefined; log?: (m: string) => void; extraRules?: readonly string[] },
): { check?: WorkRequestCheck; classify?: TurnClassifier } {
	if (!choice) return {};
	if (choice.judge === 'rules') return { check: createRuleWorkCheck({ log: opts.log }) };
	return {
		check: createGeminiWorkCheck({ apiKey: opts.apiKey, model: choice.model, log: opts.log }),
		classify: createGeminiTurnClassifier({ apiKey: opts.apiKey, model: choice.model, log: opts.log, extraRules: opts.extraRules }),
	};
}
