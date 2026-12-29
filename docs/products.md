# WuwaTerm 产品入口

查《鸣潮》官方译名，直接打开[公共工作台](https://wuwaterm.denia-official.chatgpt.site)。公共站共用额度。要在本机查词、管理稿件或自己配置模型，选 Windows 便携包或独立 Core 工作台。

## 版本与兼容

| 产品 | 发布提交 | 下载与校验 | 当前使用情况 |
| --- | --- | --- | --- |
| Core / API | `69b66182` | [v1.0.11](https://github.com/My-Denia/WuwaTerm/releases/tag/v1.0.11) | 1.0.11 已发布，生产 API 上次确认部署的是 1.0.0。内置本地 Web 1.1.5，沿用 4.0.0 数据。使用 wheel 时，请同时安装同次发布的 Core 1.0.11 和原生内核 0.4.19。回退时一起换回 1.0.10 发布包里的两个 wheel。 |
| Web | `69b66182` | [web-v1.1.5](https://github.com/My-Denia/WuwaTerm/releases/tag/web-v1.1.5) | 公共站已部署 Sites 第 75 版，源码与 `69b66182:web` 一致。保留原有 D1 绑定。可回退到第 74 版（1.1.4），无需回退数据库。自托管最低支持 Core 0.43.0。长稿断点续译建议搭配 Core 1.0.11 或更高版本。当天用同一交付记录重取已结算的分段，计入重发次数，不再扣普通请求和字符额度。关闭服务或缓存被清理后，模型服务商可能再次计费。 |
| Windows | `ba4249dd` | [v1.1.5](https://github.com/My-Denia/WuwaTerm-Windows/releases/tag/v1.1.5) | 未签名便携包内置编辑器内核 0.4.19、Core 1.0.11 和本地 Web 1.1.5。本地网页不使用公共站共享额度。远程连接与查词需要 Core 0.32.0 或更高版本，翻译需要 0.39.0 或更高版本。 |
| Telegram | `6d58764d` | [v0.20.6](https://github.com/My-Denia/WuwaTerm-Telegram/releases/tag/v0.20.6) | 0.20.6 已发布，生产切换尚未核实。机器人通过 HTTP 连接 Core。长帖和带格式的帖需要 Core 0.39.0 或更高版本。回退到 0.20.5 时保留配置和状态，只运行一个轮询进程。 |

**稿件互通**　Web 和 Windows 1.1.0 可打开 v1–v8 稿件。两端往返校订时，请都使用 1.1.0 或更高版本。新版 v8 保存的配对、跳过和人工保护记录可能无法在旧版中完整恢复。回退应用前请保留原文件，需要给旧版使用时选择「另存兼容副本」。

## 安装与升级

- 从上表下载 **Windows** 的 ZIP 和 `SHA256SUMS`，核对后解压到新目录，运行 `WuwaTerm.exe`。首次在「查词」页点击「下载并准备词库」。在「设置 → 本地词库与 Core」查看桌面编辑器的内核、正在运行的 Core，以及重启后所选 Core 随附的网页版本。整包升级保留独立 Core 的选择。如需回退，选择「恢复内置」后重启。要更新桌面编辑器和它的内核，请保存稿件、退出并下载新版 Windows 整包。
- **独立 Core**：下载对应系统的 `wuwaterm-core` 归档，按[本地工作台指南](standalone-core.md#start-the-local-workbench)启动并准备词库。查词和术语检查无需模型。整句翻译和 AI 检查需配置模型。
- **自托管 API 和 Web** 在发布标签的检出目录运行 `./deploy/setup.sh`。如需在 Core 1.0.8 的安装包里选用 Web 1.1.2，运行 `WUWATERM_WEB_VERSION=web-v1.1.2 ./deploy/setup.sh --with-web --web-origin https://wuwaterm.example`。请换成自己的 HTTPS 地址并配置认证反向代理。这份安装包默认选择独立 Web 1.1.1，已有安装会优先沿用本地版本。根路径与路径前缀分别选用对应的发布包。详见[自托管指南](self-hosting.md)和[网页安装说明](../web/docs/self-hosting.md)。
- **Telegram**：准备自己的 bot token，运行 `./deploy/setup.sh --with-telegram`。单独安装时按[机器人指南](https://github.com/My-Denia/WuwaTerm-Telegram#readme)设置可访问的 Core API 地址及具有 `meta` 和 `translate` 权限的设备令牌。
- **已有词库**：从 3.8 升到 4.0 或从 0.41.0 及更早版本升级 Core 到 0.42.0 或更高版本，本地网页状态栏出现提示时点击「更新数据」，Windows 0.28.0／0.29.0 首次启动或单独更新 Core 0.42.0 或更高版本后按顶部提示点击「更新本地词库」；若没有提示且运行的是更旧的独立 Core，先在「设置 → 本地词库与 Core」点「恢复内置」并重启（0.27.0 单独安装 Core 0.42.0 或更高版本并重启后到「设置 → 本地词库与 Core」点击「更新本地词库」），自托管按[升级步骤](self-hosting.md#upgrade)先备份再完整重建双库（旧 4.0 双库仍可启动，但 `deploy/vps-update.sh --runtime-only` 会拒绝旧 `knowledge.db`）；已是 0.42.0／0.43.0 建好的 4.0 双库升级到 1.0.0 无需重建。更换客户端前请先保存稿件，导出的 Markdown 报告不能用于续作。

## 查找旧版本

[机器可读清单](../contracts/products.json)记录当前发布和资产 SHA-256。旧版摘要看对应 GitHub Release，旧安装默认值看该 Core 标签下的 `contracts/products.json` 和 `deploy/setup.sh`。Web 0.17.x 及更早的包在[原 Web 仓库](https://github.com/My-Denia/WuwaTerm-Web/releases)。生产实测、故障和回退记录见[发布历史](release-history.md)。
