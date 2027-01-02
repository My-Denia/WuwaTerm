# WuwaTerm 产品入口

查《鸣潮》官方译名，直接打开[公共工作台](https://wuwaterm.denia-official.chatgpt.site)。公共站共用额度。要在本机查词、管理稿件或自己配置模型，选 Windows 便携包或独立 Core 工作台。

## 版本与兼容

| 产品 | 发布提交 | 下载与校验 | 当前使用情况 |
| --- | --- | --- | --- |
| Core / API | `0f2219dd` | [v1.0.30](https://github.com/My-Denia/WuwaTerm/releases/tag/v1.0.30) | Core 1.0.30 已发布，支持分层置信度参考（`<high_confidence_terms>` 与 `<ambiguous_candidates>`）和最高 10,000 字整篇直译。独立包内置本地 Web 1.1.24。用 wheel 安装时，1.0.30 搭配原生内核 0.4.33，回退至 1.0.29 时请一并换回 0.4.32。升级可沿用已在 Core 1.0.22 或更高版本更新过的 4.0.0 词库和知识库。 |
| Web | `83ae71b7` | [web-v1.1.24](https://github.com/My-Denia/WuwaTerm/releases/tag/web-v1.1.24) | 公共站已部署 Web 1.1.24。编辑器改为直接提交 UTF-16 局部编辑并移除后台规范化 Worker，输入长稿时避免整页重渲染和整篇复制，并同步修复 `ReviewTable` 重建与隐藏面板扫描开销。手动清空 CSV 或 TSV 译文后，导出的单元格保持为空，重新导入后可继续翻译。稿件超过 44 MiB 时保留上次成功暂存的草稿，并提醒你有未保存的改动。连续输入时，字幕和译文一致性检查会等到输入暂停后再运行。Core 1.0.17 起会在启动时检查独立安装的脚本与样式，缺失或截断时使用内置版。自托管 SQLite 中的翻译记忆若不符合可移植格式，读取接口会返回 HTTP 503，请先在数据库副本上检查记录。自托管最低支持 Core 0.43.0。长稿断点续译建议搭配 Core 1.0.16 或更高版本。保存稿件失败后，原先的选择仍可继续使用。公共站先核对回包顺序与正文范围，再结算已交付的段落。可识别当日相同的额度扣除记录。如果无法确定模型是否已执行上次请求，或者 Core 重启、缓存失效，续译仍可能产生服务商费用。 |
| Windows | `e08c85ba` | [v1.1.20](https://github.com/My-Denia/WuwaTerm-Windows/releases/tag/v1.1.20) | 未签名便携包内置 Core 1.0.30、本地 Web 1.1.24 和原生编辑内核 0.4.33。编辑器直接调用 `edit_utf16` 提交局部变更并为未保存状态与过期参考增加 O(1) 快速路径；恢复草稿改用单次序列化的 `wuwaterm-recovery-v2`（兼容读取 v1）；翻译记忆管理窗口将写盘移出界面线程并改用折叠列、FTS5 检索与按页惰性加载。本地网页不使用公共站共享额度。远程连接与查词需要 Core 0.32.0 或更高版本，翻译需要 0.39.0 或更高版本。 |
| Telegram | `ff7086e8` | [v0.22.0](https://github.com/My-Denia/WuwaTerm-Telegram/releases/tag/v0.22.0) | Telegram 0.22.0 已发布，通过 HTTP 连接 Core。长帖和带格式的帖需要 Core 0.39.0 或更高版本，断点续译建议使用 1.0.16 或更高版本。状态库升级至 schema 4（WAL 元数据与按需创建的 `<stem>.bodies.db`），可从 schema 2/3 无损迁移；旧版 JSON 或 schema 1 须先经 0.21.0 升级。升级前停机备份完整状态目录，迁至 schema 4 后无法直接回退到 0.21.0。 |

**稿件互通**　Web 和 Windows 1.1.0 可打开 v1–v8 稿件。两端往返校订时，请都使用 1.1.0 或更高版本。新版 v8 保存的配对、跳过和人工保护记录可能无法在旧版中完整恢复。Web 1.1.24 和 Windows 1.1.20 只保存 [v8 稿件](../web/contracts/manuscript-v8/SPEC.md)。如需回退到不支持 v8 的版本，请保留原文件。

## 安装与升级

- 从上表下载 **Windows** 的 ZIP 和 `SHA256SUMS`，核对后解压到新目录，运行 `WuwaTerm.exe`。新装且没有本地词库时，在「查词」页点击「下载并准备词库」。在「设置 → 本地词库与 Core」查看桌面编辑器的内核、正在运行的 Core，以及重启后所选 Core 随附的网页版本。整包升级保留独立 Core 的选择。如需回退，选择「恢复内置」后重启。要更新桌面编辑器和它的内核，请保存稿件、退出并下载新版 Windows 整包。
- **独立 Core**：下载对应系统的 `wuwaterm-core` 归档，按[本地工作台指南](standalone-core.md#start-the-local-workbench)启动并准备词库。查词和术语检查无需模型。整句翻译和 AI 检查需配置模型。
- **只更新本地网页** 在独立 Core 目录运行 `./wuwaterm-core web update`，或在 Windows 便携包目录用 PowerShell 运行 `.\core\wuwaterm-core.exe web update`。下次启动本地网页生效。用同一命令把 `update` 换成 `status` 查看实际选择，换成 `restore` 恢复内置版。此操作不更新桌面编辑器、词库或公共站。
- **自托管 API 和 Web** 在当前源码目录运行 `./deploy/setup.sh --with-web --web-origin https://wuwaterm.example`，替换为自己的 HTTPS 地址并配置认证反向代理。安装器按源码版本选择 Core 镜像，当前源码默认使用 Web 1.1.24。重装时会优先沿用匹配的本地包。详见[自托管指南](self-hosting.md)和[网页安装说明](../web/docs/self-hosting.md)。
- **Telegram** 准备自己的 bot token，在当前源码目录运行 `./deploy/setup.sh --with-telegram`，默认使用 Telegram 0.22.0。单独安装时按[机器人指南](https://github.com/My-Denia/WuwaTerm-Telegram#readme)设置可访问的 Core API 地址及具有 `meta` 和 `translate` 权限的设备令牌。
- **已有词库** 从 Windows 1.1.13–1.1.19 升至 1.1.20，或从独立 Core 1.0.22–1.0.29 升至 1.0.30，可直接沿用已在 Core 1.0.22 或更高版本更新过的 4.0.0 词库和知识库。从 Core 1.0.21 或更早版本升级到 1.0.22 及以上时，即使用的是 4.0.0 数据，也请在本地网页点「更新数据」或在 Windows 点「更新本地词库」。
- **自托管升级** 从 Core 1.0.22–1.0.29 升至 1.0.30 无需重建已更新的 4.0.0 双库。从 1.0.21 升级到 1.0.22 及以上时，先备份双库，可沿用验证通过的 4.0.0 `terms.db`，须用目标版本构建器重建 `knowledge.db`。从更早版本升级请按[升级步骤](self-hosting.md#upgrade)先备份再完整重建词库和知识库。
- **换设备或回退前** 保存可继续编辑的稿件。导出的 Markdown 报告不能用于续作。

## 查找旧版本

[机器可读清单](../contracts/products.json)记录当前发布和资产 SHA-256。旧版摘要看对应 GitHub Release，旧安装默认值看该 Core 标签下的 `contracts/products.json` 和 `deploy/setup.sh`。Web 0.17.x 及更早的包在[原 Web 仓库](https://github.com/My-Denia/WuwaTerm-Web/releases)。生产实测、故障和回退记录见[发布历史](release-history.md)。
