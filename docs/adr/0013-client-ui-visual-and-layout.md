# ADR 0013: 桌面客户端的视觉系统与布局选型

> Migration notice (2026-11-06): desktop ownership moved from the [Core source at cc5743d](https://github.com/My-Denia/WuwaTerm/tree/cc5743df0e807c42e4b669564fd8b4d0a465b79c/client) to [WuwaTerm-Windows](https://github.com/My-Denia/WuwaTerm-Windows), released as [v0.3.0](https://github.com/My-Denia/WuwaTerm-Windows/releases/tag/v0.3.0). The [Windows source provenance](https://github.com/My-Denia/WuwaTerm-Windows/blob/cda93f01bf7803efe66ca695701cae678b320ef1/provenance/client-source.json) maps the original files. This record preserves the original design rationale.

> 历史决定。2026-11-06 的 [ADR 0016](0016-desktop-resonance-workbench.md) 更新了布局、图标资源与诊断位置；本页保留原先要解决的问题和当时的选择依据。2026 年 8 月的截图签收不代表新稿件工作台的视觉验收。

- Status: **Accepted**(owner 于 2026-08-14 依 14 个界面状态的实机截图逐项签收)
- Date: 2026-08-13(提出);2026-08-14(签收)
- 关联:[ADR 0011](0011-pc-client-stack.md)(客户端技术栈与传输策略)、
  [ADR 0006](0006-dictionary-first-before-llm.md)(词典优先于模型)、
  设计方案原载于已退场的 `docs/client-ui-redesign.md`（桌面端已迁至 [WuwaTerm-Windows](https://github.com/My-Denia/WuwaTerm-Windows)）

## Context

客户端(`client/`)自建成起就是无样式的原生 PySide6 控件堆叠:`QTabWidget`
三 tab、纯文本状态行、`QMessageBox` 阻断弹窗、全英文界面。它能用,但三处
与它的实际使用方式不匹配:

1. **界面语言与用户不匹配。** 唯一用户读中文;`strings.py` 全英文。
2. **翻译来源不可辨。** 服务端返回 `kind`(`exact`/`fuzzy`/`llm`/`noop`)与
   `dictionary_miss`,这是"这条答案可不可信、花没花钱"的唯一信号,却被拼进
   一行 `A | B | C` 纯文本。ADR 0006 把词典优先定为产品哲学,而界面没有体现
   这个区分。
3. **错误用弹窗打断。** 7 处阻断式对话框,其中多数是"这次请求失败了"这类不
   需要决策的信息。

改版需在四道既有机器门(client 套件、transport policy、documentation
claims、strings-source)与凭据/传输/取消行为零回归的前提下进行。

## Decision

### 1. 布局:保留三区,容器换为垂直导航

**不合并**为搜索优先的单一主界面。保留翻译 / 查词 / 状态三个功能区的硬区隔,
把 `QTabWidget` 换成左侧固定宽度垂直导航栏(168px)+ `QStackedWidget`;三个
view 的构造、信号、asyncio 任务字段不动,只换父容器与切换控件。区内顺序调整为
术语查词(默认落地)→ 文本翻译 → 服务状态。

三个候选方案(搜索优先单窗 / 三区精修 / 词典优先混合台)经三镜头独立评审,
2:1 判本方案胜出——可用性镜头判合并方案更优(8 vs 5.5),工程落地(8 vs 4.5)
与契约验收覆盖(8.5 vs 6)两个镜头判本方案更优。

采纳理由:

- **三个功能区的使用节奏相差一到两个数量级**,合并等于假设它们节奏相同。
- **成本结构不该被一个输入框抹平。** 词典命中免费、模型分支花钱(README 已就
  此钉死一句英文断言),一个输入框同时承载两者会让花钱的动作依赖隐性键位约定。
- **合并会击穿承载安全不变式的验收面**(约 15+ / 10+ 条断言,涉及「拒绝可见」
  「零半应用」「换址清屏」),而这些正是契约要求零回归的部分。
- **首启页面化会动到 `--self-check`**,即打包产物唯一的自动构造排练路径。

对可用性镜头异议的吸收(不改骨架):查词空结果提供「用模型翻译」直达桥、
`Ctrl+1/2/3` 与 `Ctrl+K` 键盘跳区、未配置态三步引导清单、句子短路直达翻译区。

> 本行原先还列了「请求刹车与 LRU 缓存」。它们连同输入即搜整体**未实现**——
> 在本 PR 的中间提交里存在过,合并前撤掉,查词维持提交驱动。撤掉的理由与
> 重新实现前必须先解决的判定点见配套 issue;交付行为见
> `docs/client-ui-redesign.md` §4.1。此处保留记录而不删行,是因为这条吸收
> 承诺是当初判定「保留三区」胜出的论据之一,读者有权看到它后来只兑现了一部分。

### 2. 视觉:令牌化 QSS,亮暗双套,零外部资源

统一设计令牌(配色 / 间距 / 字号 / 圆角)落为两份 QSS 主题文件(亮 / 暗),
内容是同一模板的两次取值,令牌名一一对位。

- **QSS 无变量机制**(官方样式表参考文档无任何变量/自定义属性),因此令牌以
  Python 端字典定义 + 模板占位符替换后整串 `setStyleSheet` 下发;切主题即重新
  渲染重新下发。
- **间距用 px、字号用 pt。** Qt6 应用坐标系是设备无关像素,px 随
  devicePixelRatio 缩放;pt 额外锚定物理尺寸,对"跟随 Windows 文本缩放"语义
  更稳。不设 `HighDpiScaleFactorRoundingPolicy`(Qt6 默认 PassThrough 即可)。
- **控件尺寸一律 `min-height + padding`,不用定高**,否则 150%/200% 缩放裁字。
- **字体只用 Windows 本地自带字体**(`Microsoft YaHei UI` → `Microsoft YaHei`
  → `Segoe UI` → `SimSun` → `sans-serif`),不引入任何需下载的字体,客户端保持
  本地自足。
- **零位图、零图标字体。** 来源标识等图形一律 QSS 纯几何绘制(实心圆 / 空心环
  / 圆角方 / 横杠),避免新增二进制资源与字形覆盖风险。
- **暗色默认跟随系统:** `QStyleHints.colorScheme` 与 `colorSchemeChanged`
  自 Qt 6.5 可用;`setColorScheme`(应用内强制)要 Qt 6.8+,超出
  `PySide6>=6.7,<7` 的保证范围,故应用内切换靠切换自家 QSS 实现,不依赖该 API。
- **显式 `setStyle('Fusion')`。** Qt 6.7 起 Windows 11 默认使用 windows11
  style;样式表虽然在所有 style 上都生效,但未被 QSS 覆盖的部件会呈现平台原生
  外观,造成混搭。统一基底可消除这一变量。

### 3. 交互:来源三重编码、错误内联、查词即搜

- **来源标识用形状 + 色相 + 文字三重编码**,任一维度失效仍可分辨(色觉障碍、
  灰度截图);`dictionary_miss` 是**追加**的第二枚徽章,永不替换来源徽章。
- **请求 ID 独占一行,成败两条路径用同一控件同一位置**——"出事了拿什么去问"
  不因成败而换地方。
- **错误分三面呈现**:区域 banner(请求失败)、字段级错误(因在用户手里那一格)、
  全局 banner(未配置 / 地址不安全 / 设置未写盘);`cancelled` 属确认类,进状态条
  且绝不着红。**不引入 toast**——浮层要自管生命周期,而每类反馈都已有归属区域。
- **全应用仅保留两个模态:** 遗忘令牌确认(破坏性、不可撤销、需要真决策)与
  「关于」(非错误、非流程阻断)。
- **查词输入即搜:** 220ms 防抖 + 四道触发闸(空串 / 去重 / 未配置 / 超长)。
  取消语义必须处理一个既有事实:`ApiClient._request` 把 `CancelledError`
  消化成 `ClientError('cancelled')`,被取消的旧任务会**正常返回**并覆盖新任务
  的界面状态。因此引入单调递增的 generation 守卫,协程每个出口在写 UI 前比对
  代号,落后代的结果/错误/取消一律静默丢弃。
- **取消的文案边界:** 终态措辞必须与 README 钉死的英文语义一致(取消的是等待
  不是工作,已产生的开销不退回),中文化时逐条对照,不得引入相矛盾的中文承诺。

### 4. 中文化:只改值,不改结构

`strings.py` 保持平铺 `NAME = "中文"` 形式(静态门按 AST 计数模块级字符串常量,
需 ≥20),保留 `{base_url}` / `{request_id}` 占位符,15 个错误码逐条中文映射且
两两互异。常量名一个不改——测试按常量身份而非英文字面断言。

`client/README.md` **不做全量中文化**:仓库级门钉死了 5 句英文取消语义句与
1 句 operations note,改动其中任何一个字都会让仓库套件变红。采用"中文正文 +
原样保留英文钉死块"结构。

## Consequences

- 正面:界面语言与唯一用户一致;"这条答案从哪来、可不可信"从一行拼接文本变成
  一眼可辨的编码;失败不再打断操作;结构改动被限制在容器层,三个 view 的并发与
  取消逻辑原样存活。
- 正面:顺带补两道现在没有的机器门——资源链条(spec datas 覆盖检查 + 产物
  `.qss` 存在性)与错误分派完整性(15 码表驱动),把两个已知盲区变成 CI 红灯。
- 负面:四组既有断言必须迁移(在跑即忽略 / QMessageBox 捕获 / `tabs.count` /
  英文子串)。这是替换保护而非删除保护,每条须写明由哪条新断言承接哪个不变式;
  「拒绝可见」「零半应用」「换址清屏」「防乱序」四条不变式一条都不许弱化。
- 负面:HiDPI、中文字体、暗色三项契约验收标准**没有机器门**,CI 在 offscreen
  上无法证明,只能靠真机截图取证。测试全绿不构成这三项的完成证据。
- 约束:主题偏好若持久化,`config.json` 的键集合被两处测试钉死为恰好三键,须在
  同一提交内同步扩展并保留"配置文件不含凭据"断言与原子写语义。**该项待 owner
  裁决**(见设计方案 §7.2),另一选项是仅跟随系统、不持久化。
- 约束:动态 property 切换必须配 `unpolish`/`polish`,否则样式不刷新;此为本
  方案最易踩的实现陷阱,已在实现清单点名。

## Evidence

- 设计方案全文与线框:`docs/client-ui-redesign.md`
- 现状:`client/src/wuwaterm_client/ui/`(6 文件)、`strings.py`、`errors.py`、
  `app.py`
- 门:`client/tests/`、`.github/workflows/windows-client.yml`
- 取消语义既有事实:`client/src/wuwaterm_client/api.py`(`_request` 的
  `CancelledError` 分支)、`client/README.md`(取消语义英文钉死句)
- Qt 能力事实:样式表参考文档(无变量机制、可定制控件清单)、`QStyleHints`
  (`colorScheme` since 6.5,`setColorScheme` since 6.8)、High DPI 文档
  (设备无关像素、PassThrough 默认)、Qt 6.7 发布说明(windows11 style 默认)
