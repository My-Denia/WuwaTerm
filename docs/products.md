# WuwaTerm 产品入口

查《鸣潮》官方译名，直接打开[公共工作台](https://wuwaterm.denia-official.chatgpt.site)。公共站共用额度。要在本机查词、管理稿件或自己配置模型，选 Windows 便携包或独立 Core 工作台。

## 版本与兼容

| 产品 | 发布提交 | 下载与校验 | 当前使用情况 |
| --- | --- | --- | --- |
| Core / API | `3ef57531` | [v1.0.23](https://github.com/My-Denia/WuwaTerm/releases/tag/v1.0.23) | 生产 API 已升至 1.0.23，沿用 4.0.0 词库和知识库，无需重建。回退只需切回 1.0.22 镜像。独立包内置本地 Web 1.1.17，生成翻译提示时跳过不必要的 FTS5 查询。用 wheel 安装或回退时，请配套使用同次发布的 Core 和原生内核 0.4.27。 |
| Web | `7e583caf` | [web-v1.1.19](https://github.com/My-Denia/WuwaTerm/releases/tag/web-v1.1.19) | Web 1.1.19 在稿件超过 44 MiB 时保留上次成功暂存的草稿，并提醒你有未保存的改动。连续输入时，字幕和译文一致性检查会等到输入暂停后再运行。Core 1.0.17 起会在启动时检查独立安装的脚本与样式，缺失或截断时使用内置版。自托管 SQLite 中的翻译记忆若不符合可移植格式，读取接口会返回 HTTP 503，请先在数据库副本上检查记录。公共站未随本次发布更新，仍使用 1.1.11（Sites 第 81 版），源码与 `097ba9ca:web` 一致。可回退到第 80 版（1.1.10），无需回退数据库。自托管最低支持 Core 0.43.0。长稿断点续译建议搭配 Core 1.0.16 或更高版本。保存稿件失败后，原先的选择仍可继续使用。公共站先核对回包顺序与正文范围，再结算已交付的段落。可识别当日相同的额度扣除记录。如果无法确定模型是否已执行上次请求，或者 Core 重启、缓存失效，续译仍可能产生服务商费用。 |
| Windows | `1a215729` | [v1.1.14](https://github.com/My-Denia/WuwaTerm-Windows/releases/tag/v1.1.14) | 未签名便携包内置 Core 1.0.23、本地 Web 1.1.17 和原生编辑内核 0.4.27。长稿编辑和审校共用 `ManuscriptSession` 增量会话，工作台只保留一条底栏。本地网页不使用公共站共享额度。远程连接与查词需要 Core 0.32.0 或更高版本，翻译需要 0.39.0 或更高版本。 |
| Telegram | `92342aa4` | [v0.20.10](https://github.com/My-Denia/WuwaTerm-Telegram/releases/tag/v0.20.10) | 生产机器人已运行 0.20.10，通过 HTTP 连接 Core 1.0.23。频道队列已从 WAL 无损迁移到单文件 SQLite。长帖和带格式的帖需要 Core 0.39.0 或更高版本，断点续译建议使用 1.0.16 或更高版本。回退时先停机，保留配置和队列数据库，切回 0.20.9 后只启动一个轮询进程。 |

**Core 1.0.25 发布准备**　独立包内置本地 Web 1.1.19，沿用原生内核 0.4.28。从 1.0.22、1.0.23 或 1.0.24 升级可沿用已验证的 4.0.0 词库和知识库，无需重建。

**稿件互通**　Web 和 Windows 1.1.0 可打开 v1–v8 稿件。两端往返校订时，请都使用 1.1.0 或更高版本。新版 v8 保存的配对、跳过和人工保护记录可能无法在旧版中完整恢复。Web 1.1.19 和 Windows 1.1.14 只保存 [v8 稿件](../web/contracts/manuscript-v8/SPEC.md)。如需回退到不支持 v8 的版本，请保留原文件。

## 安装与升级

- 从上表下载 **Windows** 的 ZIP 和 `SHA256SUMS`，核对后解压到新目录，运行 `WuwaTerm.exe`。首次在「查词」页点击「下载并准备词库」。在「设置 → 本地词库与 Core」查看桌面编辑器的内核、正在运行的 Core，以及重启后所选 Core 随附的网页版本。整包升级保留独立 Core 的选择。如需回退，选择「恢复内置」后重启。要更新桌面编辑器和它的内核，请保存稿件、退出并下载新版 Windows 整包。
- **独立 Core**：下载对应系统的 `wuwaterm-core` 归档，按[本地工作台指南](standalone-core.md#start-the-local-workbench)启动并准备词库。查词和术语检查无需模型。整句翻译和 AI 检查需配置模型。
- **只更新本地网页** 在独立 Core 目录运行 `./wuwaterm-core web update`，或在 Windows 便携包目录用 PowerShell 运行 `.\core\wuwaterm-core.exe web update`。下次启动本地网页生效。用同一命令把 `update` 换成 `status` 查看实际选择，换成 `restore` 恢复内置版。此操作不更新桌面编辑器、词库或公共站。
- **自托管 API 和 Web** 在当前源码目录运行 `./deploy/setup.sh --with-web --web-origin https://wuwaterm.example`，替换为自己的 HTTPS 地址并配置认证反向代理。首次安装默认使用 Web 1.1.19。重装时会优先沿用匹配的本地包。详见[自托管指南](self-hosting.md)和[网页安装说明](../web/docs/self-hosting.md)。
- **Telegram** 准备自己的 bot token，在当前源码目录运行 `./deploy/setup.sh --with-telegram`，默认使用 Telegram 0.20.10。单独安装时按[机器人指南](https://github.com/My-Denia/WuwaTerm-Telegram#readme)设置可访问的 Core API 地址及具有 `meta` 和 `translate` 权限的设备令牌。
- **已有词库** 无需删除。从 Core 1.0.21 或更早版本升级到 1.0.22 及以上时，即使用的是 4.0.0 数据，也请在本地网页点「更新数据」或在 Windows 点「更新本地词库」。已用 1.0.22 更新过的 4.0.0 双库可直接沿用，升级到 1.0.23 只需更新运行时。
- **自托管升级** 从 1.0.22 升至 1.0.23 无需重建已更新的 4.0.0 双库。从 1.0.21 升级到 1.0.22 及以上时，先备份双库，可沿用验证通过的 4.0.0 `terms.db`，须用目标版本构建器重建 `knowledge.db`。从更早版本升级请按[升级步骤](self-hosting.md#upgrade)先备份再完整重建词库和知识库。
- **换设备或回退前** 保存可继续编辑的稿件。导出的 Markdown 报告不能用于续作。

## 查找旧版本

[机器可读清单](../contracts/products.json)记录当前发布和资产 SHA-256。旧版摘要看对应 GitHub Release，旧安装默认值看该 Core 标签下的 `contracts/products.json` 和 `deploy/setup.sh`。Web 0.17.x 及更早的包在[原 Web 仓库](https://github.com/My-Denia/WuwaTerm-Web/releases)。生产实测、故障和回退记录见[发布历史](release-history.md)。
