# WuwaTerm 产品入口

查《鸣潮》官方译名，直接打开[公共工作台](https://wuwaterm.denia-official.chatgpt.site)。公共站共用额度。要在本机查词、管理稿件或自己配置模型，选 Windows 便携包或独立 Core 工作台。

## 版本与兼容

| 产品 | 发布提交 | 下载与校验 | 当前使用情况 |
| --- | --- | --- | --- |
| Core / API | `5feebb26` | [v1.0.20](https://github.com/My-Denia/WuwaTerm/releases/tag/v1.0.20) | 生产 API 已运行 1.0.20，4.0.0 双库已用同版构建器重建。回退时一起恢复 1.0.19 镜像和升级前双库。内置本地 Web 1.1.14。用 wheel 安装或回退时，请配套使用同次发布的 Core 和原生内核 0.4.25。 |
| Web | `883733fe` | [web-v1.1.14](https://github.com/My-Denia/WuwaTerm/releases/tag/web-v1.1.14) | 独立安装 Web 1.1.14 后，从 Core 1.0.17 起可在启动时检查缺失或截断的脚本与样式，失败时使用内置版。公共站未随本次发布更新，仍使用 1.1.11（Sites 第 81 版），源码与 `097ba9ca:web` 一致。可回退到第 80 版（1.1.10），无需回退数据库。自托管最低支持 Core 0.43.0。长稿断点续译建议搭配 Core 1.0.16 或更高版本。保存稿件失败后，原先的选择仍可继续使用。公共站先核对回包顺序与正文范围，再结算已交付的段落。可识别当日相同的额度扣除记录。如果无法确定模型是否已执行上次请求，或者 Core 重启、缓存失效，续译仍可能产生服务商费用。 |
| Windows | `5b8d7962` | [v1.1.11](https://github.com/My-Denia/WuwaTerm-Windows/releases/tag/v1.1.11) | 未签名便携包内置编辑器内核 0.4.25、Core 1.0.19 和本地 Web 1.1.13。`Ctrl+Shift+C` 只复制当前打开页面的译文；局部编辑和单段检查增量同步，不再整表重置段落列表。翻译记忆写入改为单事务提交，写前校验 8 MiB 可导出 JSON 上限。本地网页不使用公共站共享额度。远程连接与查词需要 Core 0.32.0 或更高版本，翻译需要 0.39.0 或更高版本。 |
| Telegram | `5d183343` | [v0.20.9](https://github.com/My-Denia/WuwaTerm-Telegram/releases/tag/v0.20.9) | 生产机器人已运行 0.20.9，通过 HTTP 连接 Core 1.0.20。频道队列已无损迁移至 SQLite。长帖和带格式的帖需要 Core 0.39.0 或更高版本，断点续译建议使用 1.0.16 或更高版本。[回退到 0.20.8](https://github.com/My-Denia/WuwaTerm-Telegram/blob/v0.20.9/README.md) 前，先停机并将当前队列导出为 JSON，移出 SQLite 数据库及其 WAL、SHM 文件，再启动单个轮询进程。 |

**稿件互通**　Web 和 Windows 1.1.0 可打开 v1–v8 稿件。两端往返校订时，请都使用 1.1.0 或更高版本。新版 v8 保存的配对、跳过和人工保护记录可能无法在旧版中完整恢复。回退应用前请保留原文件，需要给旧版使用时选择「另存兼容副本」。

## 安装与升级

- 从上表下载 **Windows** 的 ZIP 和 `SHA256SUMS`，核对后解压到新目录，运行 `WuwaTerm.exe`。首次在「查词」页点击「下载并准备词库」。在「设置 → 本地词库与 Core」查看桌面编辑器的内核、正在运行的 Core，以及重启后所选 Core 随附的网页版本。整包升级保留独立 Core 的选择。如需回退，选择「恢复内置」后重启。要更新桌面编辑器和它的内核，请保存稿件、退出并下载新版 Windows 整包。
- **独立 Core**：下载对应系统的 `wuwaterm-core` 归档，按[本地工作台指南](standalone-core.md#start-the-local-workbench)启动并准备词库。查词和术语检查无需模型。整句翻译和 AI 检查需配置模型。
- **只更新本地网页** 在独立 Core 目录运行 `./wuwaterm-core web update`，或在 Windows 便携包目录用 PowerShell 运行 `.\core\wuwaterm-core.exe web update`。下次启动本地网页生效。用同一命令把 `update` 换成 `status` 查看实际选择，换成 `restore` 恢复内置版。此操作不更新桌面编辑器、词库或公共站。
- **自托管 API 和 Web** 在当前源码目录运行 `./deploy/setup.sh --with-web --web-origin https://wuwaterm.example`，替换为自己的 HTTPS 地址并配置认证反向代理。首次安装默认使用 Web 1.1.14。重装时会优先沿用匹配的本地包。详见[自托管指南](self-hosting.md)和[网页安装说明](../web/docs/self-hosting.md)。
- **Telegram** 准备自己的 bot token，在当前源码目录运行 `./deploy/setup.sh --with-telegram`，默认使用 Telegram 0.20.9。单独安装时按[机器人指南](https://github.com/My-Denia/WuwaTerm-Telegram#readme)设置可访问的 Core API 地址及具有 `meta` 和 `translate` 权限的设备令牌。
- **已有词库** 无需删除。先核对正在运行的 Core。如果词库由 1.0.14 或更早版本生成，请升级后在本地网页点「更新数据」，或在 Windows 点「更新本地词库」。即使用的是 4.0.0 数据也请更新一次，获取角色、技能和残象资料修正。已用 1.0.15 更新过的词库可直接沿用。
- **自托管升级** 请按[升级步骤](self-hosting.md#upgrade)先备份再完整重建词库和知识库。只更新运行程序无法修正旧库中的资料。
- **换设备或回退前** 保存可继续编辑的稿件。导出的 Markdown 报告不能用于续作。

## 查找旧版本

[机器可读清单](../contracts/products.json)记录当前发布和资产 SHA-256。旧版摘要看对应 GitHub Release，旧安装默认值看该 Core 标签下的 `contracts/products.json` 和 `deploy/setup.sh`。Web 0.17.x 及更早的包在[原 Web 仓库](https://github.com/My-Denia/WuwaTerm-Web/releases)。生产实测、故障和回退记录见[发布历史](release-history.md)。
