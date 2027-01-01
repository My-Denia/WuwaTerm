// Route-only copy for /limits (kept out of lib/messages.ts so the workbench home bundle does not ship it).
import { pickLang, type Bi, type Localized } from '../../lib/bilingual.ts';
import type { UiLanguage } from '../../lib/ui-language';
import { isSelfHosted } from '../../lib/ui-runtime.ts';

const dailyCeiling: Bi = ['{n} 次 / UTC 日', '{n} admissions / UTC day'];
const inputLimitsCore: Bi = [
  '术语输入最多 200 字符；长稿分段翻译，每段不超过 2,000 字符，检查时原文和译文各最多 2,000 字符。',
  'Term input is capped at 200 characters. Long manuscripts are translated in parts of at most 2,000 characters, and a check takes at most 2,000 characters of source and of translation.',
];

const publicLimits = {
  title: ['共享额度 · WuwaTerm', 'Shared quota · WuwaTerm'],
  description: ['全站共用、先到先用：了解 WuwaTerm 公测额度、重置和故障处理。', 'One pool for everyone, first come first served: how the WuwaTerm beta quota, resets and failures work.'],
  eyebrow: ['SHARED BETA POOL', 'SHARED BETA POOL'],
  h1: ['大家共用一份额度。', 'One quota, shared by everyone.'],
  lead: ['一个访客可能用完整个共享池。我们限制总使用量，不保证每个人都能分到额度。', 'A single visitor can exhaust the whole shared pool. We cap total usage; we do not guarantee anyone a share.'],
  s1h: ['当前公测额度', 'Current beta ceilings'],
  tableFeature: ['功能', 'Feature'],
  tableCeiling: ['全站上限', 'Site-wide ceiling'],
  rowTerms: ['术语查询', 'Term lookup'],
  rowTermsCeiling: dailyCeiling,
  rowTranslation: ['翻译', 'Translation'],
  rowTranslationCeiling: ['{n} 次，且输入合计 {chars} 字符 / UTC 日', '{n} admissions and {chars} input characters combined / UTC day'],
  rowReview: ['术语检查', 'Term check'],
  rowReviewCeiling: dailyCeiling,
  rowAll: ['所有服务请求', 'All service requests'],
  rowAllCeiling: ['每自然分钟 {n} 次，每秒最多 1 次', '{n} per calendar minute, at most 1 per second'],
  rowWindow: ['翻译短窗口', 'Translation short window'],
  rowWindowCeiling: ['每自然分钟 {n} 次', '{n} per calendar minute'],
  s1p: [
    `每日额度于 UTC 00:00（北京时间 08:00）重置。${inputLimitsCore[0]}翻译可能暂未开放，以首页状态为准。`,
    `Daily quotas reset at 00:00 UTC (08:00 Beijing time). ${inputLimitsCore[1]} Translation may be paused; the home page status is authoritative.`,
  ],
  s2h: ['翻译用完了，仍可查术语', 'Translation used up? Terms still work'],
  s2p: [
    '查询池与翻译池相互独立。翻译关闭或日额度用尽，不会扣减或关闭查询池。查询仍受自身日额度、全站短窗口和服务可用性限制。检查另有独立的每日次数。首页共享额度显示的是剩余快照。检查用尽不会关闭术语查询或翻译，翻译用尽也不会扣减检查。',
    'The lookup pool and the translation pool are independent. Pausing translation or exhausting its daily quota never reduces or closes the lookup pool. Lookups still obey their own daily quota, the site-wide short window and service availability. Checks have their own daily count. The home page shows that remaining amount as a snapshot. Using up checks does not close term lookup or translation, and using up translation does not reduce checks.',
  ],
  s3h: ['换设备或稍后继续', 'Continue later or on another device'],
  s3p1: [
    '选「保存稿件」下载 wuwaterm-manuscript.json。导入后，核对待确认处，再点「继续翻译」。新版稿件会保留段落配对、翻译进度和手改标记。纯译文不保留完整进度，请另存原稿。文件上限为 44 MiB，早期的 v1 和 v2 文件上限为 1 MiB。',
    'Choose “Save manuscript” to download wuwaterm-manuscript.json. Import it, check any uncertain pairs and choose “Continue translation”. Current files retain your pairs, progress and manual edits. Plain text omits progress, so keep the original file too. The limit is 44 MiB, or 1 MiB for early v1 and v2 files.',
  ],
  s3p2: [
    '编辑、配对、保存和导出都在本地完成。主动检查术语或获取新依据会使用检查次数。长稿按段计，有术语选择的段可能多用一次。导入后需要重新核实依据，依据没变时，未修改的段可以复用上次检查结果。',
    'Editing, pairing, saving and exporting happen locally. Checking terms or requesting fresh evidence uses review quota. Long texts use one check per passage and may need another for your chosen terms. After import, fresh evidence is required. Unedited passages can reuse checks if the evidence still matches.',
  ],
  s4h: ['断线后怎样计数', 'What counts after a disconnection'],
  s4p1: [
    '新翻译请求获准时计一次，命中词典也算。每段译好、准备发出时才按原文字数扣减字符额度。未完成的段和预览草稿不扣字符。额度记录不代表译文已存到你的设备。',
    'A new translation counts when accepted, including a dictionary hit. Source characters count when each finished passage is ready to send. Previews and unfinished passages use no character quota. A charge does not confirm the text reached your device.',
  ],
  s4p2: [
    '断线后尽量在同一浏览器、当天继续原任务。服务认出已计过的段时，每段最多重发三次，不再扣字符。整次都是重发时可使用重发额度。跨日、改动原文或另起任务可能重新计数。主动重译按新请求计。模型服务可能另行收费。',
    'Resume the same job that day in the same browser if possible. Each recognized passage can be resent up to three times without another character charge. A request made up entirely of resends can use the resend allowance. A new UTC day, a source edit or a new job can count again. Retranslating starts a new request. Model providers may bill separately.',
  ],
  s5h: ['这些限制能做到什么', 'What these limits do and do not do'],
  s5p1: [
    '它们限制本站向翻译服务发出的请求次数及翻译输入总量，帮助约束服务负载与模型调用成本。费用还取决于服务端处理和定价，这不是固定金额的账单保证。',
    'They cap how many requests this site sends to the translation service and the total translation input, helping bound load and model-call cost. Actual cost also depends on server-side processing and pricing; this is not a fixed bill.',
  ],
  s5p2: [
    '它们不能保证访客公平、随时可用或抵御所有滥用，也不能限制到达网站的请求量、托管及额度存储成本。没有单访客、单 IP 或个人公平限额。',
    'They cannot guarantee fairness, availability or resistance to every abuse, and they cannot limit traffic reaching the site or hosting and quota-storage costs. There is no per-visitor, per-IP or personal fairness allowance.',
  ],
  footerPrivacy: ['隐私说明', 'Privacy'],
  footerUpdated: ['说明更新于 2026-12-29', 'Guide updated on 2026-12-29'],
} as const;

const selfhostLimits = {
  ...publicLimits,
  title: ['实例额度 · WuwaTerm', 'Instance quota · WuwaTerm'],
  description: ['此自托管实例的额度、重置和故障处理。', 'Quota, resets and outages for this self-hosted instance.'],
  eyebrow: ['SELF-HOSTED', 'SELF-HOSTED'],
  h1: ['本实例的使用额度。', 'This instance’s usage quota.'],
  lead: ['管理员可配置实例额度；所有通过此实例的请求共同计数。后端还可能设置独立限制。', 'The administrator configures aggregate limits for this instance. The backend may impose additional limits.'],
  s1h: ['当前实例额度', 'Current instance limits'],
  tableCeiling: ['实例上限', 'Instance limit'],
  rowWindowCeiling: ['由实例管理员配置', 'Configured by the instance administrator'],
  s1p: [
    `每日额度于 UTC 00:00 重置。${inputLimitsCore[0]}翻译是否开放以首页状态为准。AI 检查是实验性功能，默认关闭；本实例开启时，它与翻译共用额度，每次按一次翻译计，字符数取原文与译文中较长的一侧。`,
    `Daily quotas reset at 00:00 UTC. ${inputLimitsCore[1]} The home page shows whether translation is enabled. AI check is experimental and off by default; when this instance turns it on, it shares the translation allowance, each check counting as one translation with the longer of source and translation as its character count.`,
  ],
  s2p: [
    '查询、翻译和检查各有每日额度，也受本实例的共同短窗口和后端可用性限制。首页显示的是快照，提交时重新检查。',
    'Lookups, translations and checks have separate daily counts, and also share this instance’s short request window and backend availability. The home page is a snapshot, rechecked on submission.',
  ],
  s5p2: [
    '实例额度不限制到达反向代理的流量，也不能保证服务可用或控制后端全部费用。它不是单用户或单 IP 的公平配额。',
    'Instance limits do not cap traffic reaching the reverse proxy, guarantee availability, or control all backend costs. They are not per-user or per-IP fairness quotas.',
  ],
  footerUpdated: ['自托管实例', 'Self-hosted instance'],
} as const;

export type LimitsMessages = Localized<typeof publicLimits>;

const cache: Partial<Record<'pub-zh' | 'pub-en' | 'sh-zh' | 'sh-en', LimitsMessages>> = {};

export function limitsMsg(lang: UiLanguage, selfHosted = isSelfHosted()): LimitsMessages {
  const en = lang === 'en';
  const key = `${selfHosted ? 'sh' : 'pub'}-${en ? 'en' : 'zh'}` as const;
  return (cache[key] ??= pickLang(selfHosted ? selfhostLimits : publicLimits, en ? 'en' : 'zh'));
}
