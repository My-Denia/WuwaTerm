<p align="center">
  <a href="https://wuwaterm.denia-official.chatgpt.site"><img src="docs/assets/readme/hero.png" alt="WuwaTerm：《鸣潮》中英官方术语查询与保留术语的整句翻译"></a>
</p>

<p align="center">
  查询《鸣潮》中英官方术语，整句翻译时保留官方译名，并用词典核对已有译文。
</p>

<p align="center">
  <a href="https://wuwaterm.denia-official.chatgpt.site"><b>立即试用公测站</b></a>&nbsp;·
  <a href="#自建部署"><b>自建部署</b></a>&nbsp;·
  <a href="#windows-客户端">Windows&nbsp;客户端</a>&nbsp;·
  <a href="#http-api">HTTP&nbsp;API</a>&nbsp;·
  <a href="docs/README.md">文档</a>
  <br>
  <a href="README.md">English</a> · <b>简体中文</b>
</p>

<p align="center">
  <a href="https://github.com/My-Denia/WuwaTerm/releases/latest"><img alt="最新发布" src="https://img.shields.io/github/v/release/My-Denia/WuwaTerm?style=flat-square&label=release&labelColor=30363d&color=b1e8c6"></a>
  <a href="https://github.com/My-Denia/WuwaTerm/actions/workflows/ci.yml"><img alt="CI" src="https://img.shields.io/github/actions/workflow/status/My-Denia/WuwaTerm/ci.yml?branch=main&style=flat-square&label=CI&labelColor=30363d"></a>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-b1e8c6?style=flat-square&labelColor=30363d">
  <a href="LICENSE"><img alt="MIT 许可证" src="https://img.shields.io/badge/license-MIT-b1e8c6?style=flat-square&labelColor=30363d"></a>
</p>

> [!NOTE]
> WuwaTerm 是非官方、独立的玩家自制开源项目，与 Kuro Games 无隶属、授权或背书关系，也不使用任何官方游戏美术素材。《鸣潮》游戏数据与游戏内术语的版权归 Kuro Games 所有。

## 为什么需要 WuwaTerm

WuwaTerm 面向需要在中英文之间阅读或书写《鸣潮》内容的人：同人译者、攻略与 wiki 作者，以及社群管理员。

通用翻译工具把游戏专有名词当作普通词语，官方译名可能被意译，同一个名字在不同句子里也可能译法不一。WuwaTerm 会先查一遍词典（由游戏自身的文本数据构建）：整条输入就是术语时，逐字节返回词典中的官方写法，不经过模型；输入是整句时，把匹配到的官方术语连同官方译法作为参考提供给模型（英译中默认软参考，译后由确定性复核检查；发现偏离且预算允许时至多再请模型纠偏一次，只有缺陷严格减少才采用；只有真正硬锁定的名称与结构占位符被改动时才失败关闭）。

在 48 条冻结中英对照样本的同模型实测中（模型 `deepseek-v4.1-flash`，Core `v0.22.0` + 3.8.0 `terms.db`/`knowledge.db`，两组使用相同的 `temperature=0` 与推理配置，见[完整评测报告](docs/eval/same-model-deepseek-v4.1-flash-20261213.md)）：

| 指标（48 条冻结双语样本） | 同模型直译 `deepseek-v4.1-flash` | WuwaTerm 默认流水线 |
| --- | ---: | ---: |
| 官方术语命中率（全量 48 条 / 仅成功样本） | `81.67%`（`98/120`） | `95.83%`（`115/120`）/ `100.0%`（`115/115`，`46/48` 条成功） |
| `review-v2` 术语准确率 | `81.48%`（`110/135`） | `96.15%`（`125/130`，仅覆盖 46 条成功样本） |
| 负样本 / 通用句误锁率 | `0%`（`0/14`） | `0%`（`0/14`） |
| 结构保真率 / 失败样本数 | `100%`（`48/48`）/ `0` | `95.83%`（`46/48`）/ `2`（`en->zh` 占位符丢失熔断） |
| 总 Token / 端到端延迟 p50 与 p95 | `10,773` / `1.99 s` 与 `4.83 s` | `32,575`（`3.02×`）/ `1.95 s` 与 `10.87 s` |

成对结果：WuwaTerm 胜 12、负 2（均为 `en->zh` 占位符丢失触发 fail-closed 报错）、平 34。其中中译英（24 条，关闭思考）官方术语命中率 `100%`（`63/63`）、0 失败，延迟持平（p50 `1.41 s` 对比 `1.51 s`）；英译中（24 条，思考 `omit`）端到端 p95 从 `5.73 s` 升至 `21.36 s`。

<p align="center">
  <a href="https://wuwaterm.denia-official.chatgpt.site"><img src="docs/assets/readme/screenshot-workbench.png" alt="WuwaTerm 公测站：查询“声骸”返回官方英文 Echo，翻译“今汐装备了声骸”时保留两个官方译名"></a>
  <br>
  <sub>公测站界面，截于 2026-09-13。“声骸”出现两次，是因为游戏在两个类别中使用了这个术语。</sub>
</p>

## 能做什么

- **双向查术语**：输入中文或英文，得到官方中英对照；也支持 `shenghai` 这样的简短拼音查询。
- **带官方术语参考的整句翻译**：自动判断中译英或英译中，也可以手动指定。官方术语连同译法一起提供给模型作参考：英译中默认软参考，译后确定性复核发现偏离且预算允许时至多尝试一次模型纠偏重试，只有缺陷严格减少才采用，不保证纠偏成功；仍硬锁定的名称与结构占位符如果丢失或被改动，仍会失败关闭，不会静默给出错误名称。
- **审校已有译文**：粘贴原文和你的译文，WuwaTerm 标出哪些术语约束已核、哪些需要核对，并给出每处对应的官方词对。它只检查术语，不评判整句含义，也不调用模型。
- **查名称背后的世界**：约 15 MiB 的轻量伴生知识库（自建安装默认构建）按实体回答问题，给出来源溯源、双语上下文与一跳关系；文件缺失或过期时，API 会明说并继续用词典回答。
- **在本地保存稿件**：双语稿件工作台把稿件下载到你的电脑，下次导入即可继续。页面不能确认这次下载已写入磁盘。普通离开或刷新时，若当前工作还不能由这次导入的稿件还原，页面会先询问。崩溃或强制结束浏览器时，页面内容仍会消失。没有账户，也没有云端稿件。

<p align="center">
  <img src="docs/assets/readme/screenshot-review.png" alt="双语稿件工作台：今汐对应 Jinhsi，术语约束已核；声骸需要核对，并给出官方词对 Echo">
  <br>
  <sub>公测站上的双语稿件工作台：“Jinhsi”术语约束已核；译文中找不到“声骸”的官方译法，于是给出“Echo”。候选列表被截短时，报告会明确标出，不当作完整核对。图片有裁剪。</sub>
</p>

### 各入口支持的功能

| 入口 | 能做什么 | 需要准备 |
| --- | --- | --- |
| 公测站 | 查术语、整句翻译、审校、稿件文件 | 浏览器 |
| [Windows 便携客户端](https://github.com/My-Denia/WuwaTerm-Windows/releases/tag/v0.23.2)（`v0.23.2`） | 查术语、整句翻译、审校、稿件文件，默认单机运行 | 下载便携包，首次运行下载并准备词库；词库准备好后，查词与术语审校无需服务端、设备令牌或模型 Key，自由文本翻译与可选的 AI 语义审校需要在设置里配置模型，远程服务器模式可选 |
| [独立 Core 工作台](https://github.com/My-Denia/WuwaTerm/releases/tag/v0.32.5)（`v0.32.5`） | 同一浏览器工作台与本地 `/v1` API，在本机运行 | 下载对应平台的 Core 归档后，按[启动本地工作台](docs/standalone-core.md#start-the-local-workbench)首次启动并初始化词库；之后查词与术语审校无需模型，自由文本翻译与可选的 AI 语义审校需要自行配置模型 |
| Telegram bot（[WuwaTerm-Telegram](https://github.com/My-Denia/WuwaTerm-Telegram)） | 查术语、整句翻译、关联频道自动翻译 | 独立仓库；自己的服务器、bot token 与 Core HTTP API（或本地 `terms.db`） |
| 自托管服务器 | HTTP API、Web 工作台、可选 Telegram | 自己的服务器；从 `./deploy/setup.sh` 开始（见下文） |

<sub>公测站以外的自由文本翻译与可选的 AI 语义审校需要模型（Windows 与独立 Core 工作台在本地设置里配置，服务器模式在服务端配置）；查词与术语审校不依赖模型。</sub>

## 工作原理

<img src="docs/assets/readme/how-it-works-zh.png" alt="WuwaTerm 工作原理：命中词典时不调用模型、直接返回官方译名；自由文本先匹配官方术语参考，再交给 OpenAI 兼容模型翻译；词典在本地由固定版本的公开游戏文本数据构建">

HTTP API 暴露词典优先的应用层，供公测站、Windows 客户端以及纯 HTTP 模式下的独立仓库 [WuwaTerm-Telegram](https://github.com/My-Denia/WuwaTerm-Telegram) 访问（`WuwaTerm-Telegram` 也可直接使用其固定版本的 Core wheel 与本地 `terms.db`）；关联频道自动翻译在独立 bot 中编排，但使用同一套词典查询与术语参考。术语数据库是一份本地 SQLite 文件，由你用固定版本的公开游戏文本数据自行构建，不随任何发布包或容器镜像分发。模型是可选的：没有模型时，词典查询照常可用。模块划分、信任边界与请求流程见[架构文档](docs/architecture.md)。

## 开始使用

### 马上试用

打开[公测站](https://wuwaterm.denia-official.chatgpt.site)，无需注册。术语查询、整句翻译和审校的每日额度分别计数，由所有人共用、先到先用，每天 UTC 00:00（北京时间 08:00）重置；可能繁忙或当天用完，不保证随时可用。请不要粘贴个人或敏感信息。详见站内的[共享额度](https://wuwaterm.denia-official.chatgpt.site/limits)与[隐私说明](https://wuwaterm.denia-official.chatgpt.site/privacy)，运营细节见[公测站说明](docs/sites.md)。

### 自建部署

[自建部署指南](docs/self-hosting.md)（英文）从检出发布 tag 一直讲到第一次查词。在终端运行 `./deploy/setup.sh` 时，若 `.env` 的模型设置为空，会有一个简短向导：选服务商（推荐 DeepSeek）、以隐藏输入填写 API Key（写入权限 0600 的 `.env`，不打印），或选择只启用查词与审校；脚本场景加 `--non-interactive`，缺必填值仍立即失败。安装默认同时构建轻量知识库 `data/knowledge.db`，在 `.env` 设 `WUWATERM_API_KNOWLEDGE_DB_PATH=off` 可关闭。每个 Core tag 记录的 Telegram/Web 版本见[支持矩阵](docs/support-matrix.md#historical-tag-compatibility)。需要 Linux 上的 Docker Compose（或从源码运行 Python 3.11+）、约 2 GB 磁盘存放上游数据；如需 bot 或整句翻译，还要准备自己的 Telegram bot token 和 OpenAI 兼容接口。Telegram bot 是独立产品，有自己的仓库、发布与 Compose 文件：`--with-telegram` 直接编排独立的 Telegram 产品，不再启动本检出里的旧 bot。

### Windows 客户端

从 [WuwaTerm-Windows v0.23.2 发布页](https://github.com/My-Denia/WuwaTerm-Windows/releases/tag/v0.23.2)下载 Windows 便携包，使用和构建说明见[独立 Windows 仓库](https://github.com/My-Denia/WuwaTerm-Windows)。客户端未签名，Windows SmartScreen 可能提示。默认单机运行：首次运行下载并准备词库后，查词与术语审校即可在本机完成，无需服务端、设备令牌或模型 Key，随包 Core 只在本机回环提供服务；需要自由文本翻译或 AI 语义审校时在设置里配置模型，也可以切换到远程模式连接自己的 Core 服务器。Windows 的问题与功能请求也请提交至该仓库。

### Telegram bot

目前没有公开可用的 bot。bot 是独立产品 [WuwaTerm-Telegram](https://github.com/My-Denia/WuwaTerm-Telegram)：它用自己的 BotFather token 在自己的服务器上运行，按该仓库的校验制品安装，并读取本仓库构建的术语数据库。安装以该仓库的 README 为准；看两者如何配合、`--with-telegram` 会准备什么，见[自建部署指南](docs/self-hosting.md)。再授权它可以服务的群组。

| 发送 | bot 回复 |
| --- | --- |
| `/tr 声骸` | `Echo` |
| `/tr Echo` | `声骸` |
| `/tr --to en 今汐装备了声骸` | 英文整句，带官方术语参考 |

命令、群组授权与关联频道自动翻译见 [Telegram 行为](docs/telegram-behavior.md)。

### HTTP API

版本化的 `/v1` 路由覆盖术语、翻译（支持按需 `include_prompt_references: true` 返回 `prompt_references` 提示词参考记录）、审校、结构检查以及伴生知识库查询（`/v1/knowledge/query`，默认启用，返回来源溯源、命中原因、双语上下文与 1-hop 关系；文件缺失或过期时安全降级为纯词典模式），统一使用可吊销的设备令牌认证。仓库内的接口契约文件是 [`docs/api/openapi.json`](docs/api/openapi.json)，自建部署指南里有[第一次查词与翻译](docs/self-hosting.md#first-lookup-first-translation)的完整示例。

## 文档

以下文档目前以英文为主；客户端说明和少数设计、审计记录是中文。

| 使用者 | 自建部署者 | 贡献者 |
| --- | --- | --- |
| [公测站说明](docs/sites.md) | [自建部署](docs/self-hosting.md) | [贡献指南](CONTRIBUTING.md) |
| [Windows 客户端](https://github.com/My-Denia/WuwaTerm-Windows) | [支持矩阵](docs/support-matrix.md) | [架构](docs/architecture.md) |
| [Telegram 行为](docs/telegram-behavior.md) | [数据刷新](docs/data-refresh.md) | [架构决策记录](docs/adr/README.md) |
| [隐私与 LLM](docs/privacy-and-llm.md) | [HTTP API 契约](docs/api/openapi.json) | [校验](docs/validation.md) |

全部指南都列在[文档索引](docs/README.md)中。

## 技术实现

公共与自托管 Web 源码现位于本仓 `web/`，Web CI 也从本仓根工作流运行；[WuwaTerm-Web](https://github.com/My-Denia/WuwaTerm-Web) 保留已发布 Web 历史、0.17.0 时期链接与应急发行；0.18.0 起由本仓 `web-v*` 线发布，安装器默认和 `contracts/web-ref.txt` 现指向 `web-v0.18.6`。本仓维护 Python 核心、HTTP API、词库构建与部署工具；Telegram Bot 由 [WuwaTerm-Telegram](https://github.com/My-Denia/WuwaTerm-Telegram) 独立维护（Core 旧内置 Bot 与旧内置 Python Web 已退役，回退请使用 `v0.16.0`）；Windows 客户端由 [WuwaTerm-Windows](https://github.com/My-Denia/WuwaTerm-Windows) 独立维护；跨仓任务仍统一在现有 Linear WuwaTerm Project。

- **Python 3.11+**，使用 FastAPI，服务容器以只读方式挂载 SQLite 词典。
- **由 CI 强制的架构约束**：应用层不导入任何表示层代码；CI 会比对 API 契约与仓库中的 OpenAPI 快照，检查是否漂移（[ADR 0009](docs/adr/0009-http-api-adapter.md)）。
- **可吊销的设备凭据**：API 凭据只以加盐 scrypt 校验值保存（[ADR 0010](docs/adr/0010-device-principal-authentication.md)）。
- **事务式更新**：维护者自用的部署工具先校验新镜像（数据更新时还有候选数据库），通过后才动运行中的服务；常规失败会恢复之前的镜像、数据库与提交指针（[ADR 0008](docs/adr/0008-candidate-verification-and-transactional-deployment.md)）。
- **Windows 客户端**用 PySide6 实现，自身不含翻译逻辑（[ADR 0011](docs/adr/0011-pc-client-stack.md)）；**公测站**以 Cloudflare Worker 形式构建，代理访问同一套 API。

## 项目状态

WuwaTerm 是个人业余项目，按尽力而为的方式维护。最新正式版本见 [Releases 页面](https://github.com/My-Denia/WuwaTerm/releases)；`main` 分支会领先于正式版本，未发布的变更记录在 [CHANGELOG.md](CHANGELOG.md)。公测站不承诺固定可用性或响应时间。提问渠道与响应预期见 [SUPPORT.md](SUPPORT.md)。

## 参与贡献

- **查询结果不对**：请[提交问题报告（Bug report）](https://github.com/My-Denia/WuwaTerm/issues/new/choose)，写明查询内容、WuwaTerm 的返回和游戏内的写法。游戏数据本身有误的术语需要在上游修正（见 [SUPPORT.md](SUPPORT.md)）。
- **想改代码或文档**：先读 [CONTRIBUTING.md](CONTRIBUTING.md)。校验只有一个入口：`python scripts/validate.py`，由 CI 在每个拉取请求上运行。
- **发现安全问题**：请按 [SECURITY.md](SECURITY.md) 的方式私下报告。

## 许可与数据

源代码以 [MIT 许可证](LICENSE)发布，© 2026 My-Denia。该许可只覆盖本项目的代码。《鸣潮》游戏数据与游戏内术语的版权归 Kuro Games 所有，本仓库不做再分发：词典按[数据刷新](docs/data-refresh.md)中的说明，在你自己的机器上由固定版本的公开数据源构建。WuwaTerm 标志与本 README 中的图片均为本项目原创或其自身界面的截图，不含任何游戏美术素材（[素材说明](docs/assets/README.md)）。
