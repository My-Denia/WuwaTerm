// Route-only copy for /privacy (kept out of lib/messages.ts so the workbench home bundle does not ship it).
import { pickLang, type Bi, type Localized } from '../../lib/bilingual.ts';
import type { UiLanguage } from '../../lib/ui-language';
import { isSelfHosted } from '../../lib/ui-runtime.ts';

const storageTail: Bi = [
  '清除网站数据会一并删除浏览器保存的三类信息。（1）「发送个人参考」开关（默认关闭，开启后在本地存储记住选择，不含输入内容；支持此功能时，翻译会将「我的术语」里命中的条目、备注和相似的已确认译文发给当前后端和模型）；（2）未收完的翻译。在浏览器和当前标签页暂存随机编号、稿件标识或校验摘要，用于找回同一份稿件或选段，避免重复计字。重试标识只发送随机编号，收齐后删除，UTC 当天有效。这里不保存原文或译文。（3）「本机自动暂存草稿」（默认关闭，刷新或关闭页面会清空内容；开启后在本地存储记录开关状态，并在当前浏览器 IndexedDB 中暂存稿件翻译里的稿件内容——含人物卡和已采用译文，不含独立的「我的术语」和「翻译记忆」，不上传、不进任何请求——停笔约 1 秒后及连续输入每 5 秒暂存一次，刷新或重开时可点一下恢复，被换掉的稿件会留作可恢复草稿；突然关闭或崩溃最多可能丢失最近约 5 秒的改动；点「清除本机草稿」删本页与未恢复的草稿，不删其他开着的标签页正在编辑的那份；清空稿件删本页草稿；关闭开关立刻清空全部草稿与开关记录）。',
  'Clearing site data removes three kinds of saved information. (1) the “Send personal references” toggle (off by default; when enabled, local storage remembers that choice without any user text so supported services can receive matching entries from My terms, notes and similar confirmed translations); (2) For unfinished translations, tab and browser storage keep a random number and a manuscript identifier or digest, with no source or translation text. The random number identifies the retry to avoid counting the same delivery twice. It expires at midnight UTC and is removed on completion. (3) “Auto-save draft in this browser” (off by default, so refreshing or closing clears the page; when enabled, local storage remembers the toggle and IndexedDB stores manuscripts edited in manuscript mode — the same payload as “Save manuscript”, including character profiles and adopted translations, never standalone My terms or Translation memory, never uploaded or sent in requests — saving about a second after you pause and every 5 seconds while typing so an abrupt close or crash can still lose up to about 5 seconds of recent edits, letting you restore them with one click after reload, and keeping replaced manuscripts as recoverable drafts; “Clear local draft” removes this tab’s draft and unrecovered drafts without deleting drafts open in other tabs; clearing the manuscript deletes this tab’s draft; turning the toggle off clears all stored drafts and the preference immediately).',
];

const retryDigestTail: Bi = [
  '为避免断线重译重复计字符，它还记着当天已计段落的摘要和剩余免计次数。摘要由原文和页面给这次翻译的随机编号一起算出；原文和编号都不保存，次日第一次请求时清空。',
  'So that a part translated again after a lost connection is not counted twice, it also keeps a digest of each part counted today and how often that part may still be sent without counting. The digest is made from the text and a random number the page gave the translation; neither is stored, and the digests are cleared by the first request of the next day.',
];

const join = (head: Bi, tail: Bi): Bi => [head[0] + tail[0], `${head[1]} ${tail[1]}`];

const publicPrivacy = {
  title: ['隐私说明 · WuwaTerm', 'Privacy · WuwaTerm'],
  description: ['WuwaTerm 共享公测池的输入、隐私和数据保留说明。', 'How the WuwaTerm shared beta pool handles input, privacy and data retention.'],
  eyebrow: ['PRIVACY', 'PRIVACY'],
  h1: ['只为这一次查询与翻译。', 'For this one lookup and translation.'],
  lead: ['没有账户，也不建立你的使用档案。请勿提交个人信息、密码或其他敏感内容。', 'There are no accounts, and no usage profile is built about you. Please do not submit personal information, passwords or other sensitive content.'],
  s1h: ['我们处理什么', 'What we process'],
  s1p: [
    '主动查询、翻译或检查时，相应文本会传送到服务端以生成结果。翻译优先匹配词典，需要翻译时才交由模型处理。翻译稿件时，整篇原文、已有译文和改动前的译文会随请求发送，不保存。术语检查只检查官方术语和对应范围，不调用翻译模型，也不认证句意。AI 检查是实验性功能，公共站未开启；自托管实例开启时，它会把一段原文和它的译文一起交给模型检查，结果是可能有误的疑点。',
    'When you look up, translate or check, the respective text goes to the service side to produce the result. Translation matches the dictionary first and only goes to the model when a full sentence needs it. When a manuscript is translated, the request carries the whole source, the existing translation and the translation as it was before your edits; none of it is stored. Term check checks only official terms and alignment ranges; it calls no translation model and attests no full sentence meaning. AI check is experimental and not enabled on the public site; on a self-hosted instance that turns it on, it sends one source segment together with its translation to the model, and its results are possibly wrong flags.',
  ],
  s2h: ['本地稿件文件与本机草稿', 'Local manuscript files and browser drafts'],
  s2p1: [
    '“保存稿件”将原文、译文、方向、局部选择依据、分段对应、人物卡、已采用到稿件中的译文及最近两份报告交给浏览器下载；按段检查的长稿还包括每段的术语结果与检查依据、逐段术语选择、选择历史和当前位置。“导入稿件”只在当前浏览器解析文件，不会自动上传或发起检查。本页能看出当前工作是否仍与最近一次这样的下载，或与这次导入的文件一致，但不能确认文件已写入磁盘。本站不建立云端稿件历史。',
    '“Save manuscript” hands the source, translation, direction, local choice bases, segment alignments, character profiles, adopted translations in the manuscript, and the two most recent reports to the browser as a download; for a long manuscript checked by segment it also includes each segment’s term result and its basis, the per-segment term choices, the choice history and your position. “Import manuscript” parses the file only in your current browser; it never uploads automatically or starts a check. This page can show whether current work still matches that latest download, or the file imported this visit, but it cannot confirm the file reached disk. This site keeps no cloud manuscript history.',
  ],
  s2p2: [
    '文件包含你保存的文字，请自行妥善保管。导入或从本机草稿恢复的报告和通过标记不构成当前认证，必须重新取得服务端依据；变化或无法可靠恢复的选择需要重新确认。长稿的逐段结果只在下一次检查请求确认服务依据未变、且该段文字和对应方式未改时沿用，否则重新检查。',
    'The file contains the text you saved; please store it safely. Imported or locally restored reports and pass marks are not a current attestation: fresh server-side basis must be obtained again, and changed or unrecoverable choices must be re-confirmed. A long manuscript’s segment results are reused only after the next check request confirms that the service basis is unchanged and while the segment’s text and correspondence are unedited; otherwise the segment is checked again.',
  ],
  s2p3: join(
    ['界面语言保存在 wuwaterm-lang cookie 中（最长一年）。', 'The wuwaterm-lang cookie remembers your language for up to a year.'],
    storageTail,
  ),
  s3h: ['共享额度记录什么', 'What the shared quota records'],
  s3p1: join(
    [
      '额度存储包含全站的时间窗口、已获准请求数和翻译输入字符总数。它不包含输入、译文、请求编号、访客 IP、浏览器标识或个人使用记录。',
      'The quota store contains site-wide time windows, counts of admitted requests and the total translation input characters. It contains no input, translations, request ids, visitor IPs, browser identifiers or personal usage records.',
    ],
    retryDigestTail,
  ),
  s3p2: [
    'WuwaTerm 应用不读取、解析、存储或推断访客 IP，不生成访客代号，不按 IP 或个人分配额度。',
    'The WuwaTerm application does not read, parse, store or infer visitor IPs, does not generate visitor identifiers, and does not allocate quota by IP or person.',
  ],
  s4h: ['历史与技术记录', 'History and technical records'],
  s4p1: [
    '本站不在云端保存查询、翻译或稿件历史。在当前标签中，查询词会暂存于网址参数以支持站内导航返回，不建立个人档案。仅当当前工作既对不上本次导入的稿件、也对不上最新暂存的本机草稿，或有请求在进行、有未导出的「我的术语」与「翻译记忆」时，刷新、关闭标签或打开站内说明才会先询问；浏览器存储仍可能因无痕模式结束或清理网站数据而清除，重要稿件请自行下载保存。问题反馈编号只用于排查单次请求，不用于识别访客。',
    'This site keeps no cloud history of lookups, translations or manuscripts. Within the current tab, lookup queries are carried in URL parameters to support returning from in-site navigation, without building a personal profile. Ordinary navigation or refresh asks only when the current work matches neither the imported manuscript nor the latest browser draft, or when a request is in flight or unexported My terms / Translation memory remain; browser data can still be cleared by private mode or site cleanup, so keep a downloaded file for long-term storage. Feedback references are used only to trace a single request, not to identify visitors.',
  ],
  s4p2: [
    '网站托管、网络传输与翻译服务可能为运行、安全和故障排查处理技术数据。这里的说明不代表所有基础设施均不产生日志，也不承诺模型服务的零保留。',
    'Website hosting, network transport and the translation service may process technical data for operations, security and troubleshooting. These notes do not mean that no infrastructure produces logs, nor promise zero retention by the model service.',
  ],
  s5h: ['无需登录的共享使用', 'Shared access without login'],
  s5p1: [
    '本站当前公开访问，产品不设 WuwaTerm 账户或登录系统。托管平台仍可能实施自身的安全与访问控制；这类平台控制不创建个人额度，也不等于 WuwaTerm 账户。',
    'The site is currently publicly reachable and the product has no WuwaTerm accounts or login. The hosting platform may still enforce its own security and access controls; such platform controls create no personal quota and are not a WuwaTerm account.',
  ],
  s5p2Before: ['关于共享额度、重置与中断，请阅读', 'For the shared quota, resets and outages, read the '],
  s5p2After: ['。', '.'],
  limitsLinkText: ['共享额度说明', 'shared quota page'],
  footerUpdated: ['说明更新：2026-12-25', 'Note updated: 2026-12-25'],
} as const;

const selfhostPrivacy = {
  ...publicPrivacy,
  description: ['此自托管工作台的输入、会话与数据处理说明。', 'How this self-hosted workbench handles input, sessions and data.'],
  lead: ['此实例由管理员自行运行，访问由其反向代理保护。请确认运营方和模型服务的数据处理方式后再提交内容。', 'An administrator runs this instance and protects access through a reverse proxy. Check the operator’s and model provider’s data practices before submitting content.'],
  s2p1: [
    '“保存稿件”将原文、译文、方向、选择依据、分段对应、人物卡、已采用到稿件中的译文及最近两份报告交给浏览器下载；按段检查的长稿还包括每段的术语结果与检查依据、逐段术语选择、选择历史和当前位置。“导入稿件”只在当前浏览器解析，不会自动上传或检查。页面不能确认文件已写入磁盘。工作台不维护云端稿件历史。',
    '“Save manuscript” hands the source, translation, direction, choice bases, segment alignments, character profiles, adopted translations in the manuscript, and two most recent reports to the browser for download; for a long manuscript checked by segment it also includes each segment’s term result and its basis, the per-segment term choices, the choice history and your position. “Import manuscript” parses only in the current browser and never uploads or checks automatically. The page cannot confirm the file reached disk. The workbench keeps no server-side manuscript history.',
  ],
  s2p3: join(
    [
      '界面语言偏好保存在 wuwaterm-lang cookie 中（最长一年）。私有访问还使用一个不透明的安全会话 cookie；它在会话到期或服务重启后失效。两个 cookie 均按实例路径限定。',
      'The wuwaterm-lang cookie stores the interface language for up to one year. Private access also uses an opaque secure session cookie, which expires or becomes invalid when the server restarts. Both cookies are scoped to the instance path.',
    ],
    storageTail,
  ),
  s3h: ['实例额度记录什么', 'What the instance quota records'],
  s3p1: join(
    [
      '本地额度数据库保存时间窗口、获准请求数和翻译输入字符总数，不保存输入或译文。额度针对整个实例，而非个人。',
      'The local quota database keeps time windows, admitted request counts and total translation input characters; it does not store input or translations. Quota is for the whole instance, not a person.',
    ],
    retryDigestTail,
  ),
  s3p2: [
    '反向代理和 Core API 可有各自的认证、限流及技术记录；其配置由实例管理员决定。',
    'The reverse proxy and Core API can have their own authentication, rate limits and technical logs, as configured by the administrator.',
  ],
  s4p1: [
    '工作台不在服务端维护查询、翻译或稿件历史。当前标签中的查询词会出现在网址参数里。仅当当前工作既对不上本次导入的稿件、也对不上最新暂存的本机草稿，或有未导出数据时，普通离开才会先询问；请自行下载保存重要稿件文件。',
    'The workbench keeps no server-side lookup, translation or manuscript history. The current tab carries lookup queries in the URL. Ordinary navigation asks only when the current work matches neither the imported manuscript nor the latest browser draft, or when unexported data remains; keep a downloaded manuscript file for long-term storage.',
  ],
  s4p2: [
    '实例运营方、反向代理、Core API 和模型服务可能处理或记录技术数据及提交内容。请向实例管理员了解实际配置和保留期限。',
    'The instance operator, reverse proxy, Core API and model provider may process or log technical data and submitted content. Ask the administrator about the actual configuration and retention.',
  ],
  s5h: ['私有访问', 'Private access'],
  s5p1: [
    '此工作台依赖管理员配置的受保护反向代理和服务端设备凭据；它不提供独立的账户管理。',
    'This workbench relies on an administrator-configured protected reverse proxy and server-side device credential; it does not provide separate account management.',
  ],
  s5p2Before: ['关于实例额度、重置与中断，请阅读', 'For this instance’s quota, resets and outages, read the '],
  limitsLinkText: ['实例额度说明', 'instance quota page'],
  footerUpdated: ['自托管实例', 'Self-hosted instance'],
} as const;

export type PrivacyMessages = Localized<typeof publicPrivacy>;

const cache: Partial<Record<'pub-zh' | 'pub-en' | 'sh-zh' | 'sh-en', PrivacyMessages>> = {};

export function privacyMsg(lang: UiLanguage, selfHosted = isSelfHosted()): PrivacyMessages {
  const en = lang === 'en';
  const key = `${selfHosted ? 'sh' : 'pub'}-${en ? 'en' : 'zh'}` as const;
  return (cache[key] ??= pickLang(selfHosted ? selfhostPrivacy : publicPrivacy, en ? 'en' : 'zh'));
}
