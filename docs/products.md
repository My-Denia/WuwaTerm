# WuwaTerm 产品入口

查《鸣潮》官方译名，直接打开[公共工作台](https://wuwaterm.denia-official.chatgpt.site)。公共站共用额度。要在本机查词、管理稿件或自己配置模型，选 Windows 便携包或独立 Core 工作台。

## 版本与兼容

| 产品 | 发布提交 | 下载与校验 | 当前使用情况 |
| --- | --- | --- | --- |
| Core / API | `4478e470` | [v1.0.12](https://github.com/My-Denia/WuwaTerm/releases/tag/v1.0.12) | 1.0.12 已发布，生产 API 上次确认部署的是 1.0.0。内置本地 Web 1.1.6，沿用 4.0.0 数据。使用 wheel 时，请同时安装同次发布的 Core 1.0.12 和原生内核 0.4.20。回退时一起换回 1.0.11 发布包里的两个 wheel。 |
| Web | `046c8504` | [web-v1.1.7](https://github.com/My-Denia/WuwaTerm/releases/tag/web-v1.1.7) | 公共站已部署 Sites 第 77 版，源码与 `046c8504:web` 一致。保留原有 D1 绑定。可回退到第 76 版（1.1.6），无需回退数据库。自托管最低支持 Core 0.43.0。长稿断点续译建议搭配 Core 1.0.12 或更高版本。公共站先核对回包顺序与正文范围，再结算已交付的段落。可识别当日相同的额度扣除记录。Core 重启或缓存失效后，模型服务商可能再次计费。 |
| Windows | `25e772e3` | [v1.1.6](https://github.com/My-Denia/WuwaTerm-Windows/releases/tag/v1.1.6) | 未签名便携包内置编辑器内核 0.4.20、Core 1.0.12 和本地 Web 1.1.6。本地网页不使用公共站共享额度。远程连接与查词需要 Core 0.32.0 或更高版本，翻译需要 0.39.0 或更高版本。 |
| Telegram | `6a1b227d` | [v0.20.7](https://github.com/My-Denia/WuwaTerm-Telegram/releases/tag/v0.20.7) | 0.20.7 已发布，生产切换尚未核实。长帖和带格式的帖需要 Core 0.39.0 或更高版本。建议配合 Core 1.0.12 续译中断的长帖。回退到 0.20.6 时保留配置和状态，只运行一个轮询进程。 |

**稿件互通**　Web 和 Windows 1.1.0 可打开 v1–v8 稿件。两端往返校订时，请都使用 1.1.0 或更高版本。新版 v8 保存的配对、跳过和人工保护记录可能无法在旧版中完整恢复。回退应用前请保留原文件，需要给旧版使用时选择「另存兼容副本」。

## 安装与升级

- 从上表下载 **Windows** 的 ZIP 和 `SHA256SUMS`，核对后解压到新目录，运行 `WuwaTerm.exe`。首次在「查词」页点击「下载并准备词库」。在「设置 → 本地词库与 Core」查看桌面编辑器的内核、正在运行的 Core，以及重启后所选 Core 随附的网页版本。整包升级保留独立 Core 的选择。如需回退，选择「恢复内置」后重启。要更新桌面编辑器和它的内核，请保存稿件、退出并下载新版 Windows 整包。
- **独立 Core**：下载对应系统的 `wuwaterm-core` 归档，按[本地工作台指南](standalone-core.md#start-the-local-workbench)启动并准备词库。查词和术语检查无需模型。整句翻译和 AI 检查需配置模型。
- **自托管 API 和 Web** 在发布标签的检出目录运行 `./deploy/setup.sh`。Core 1.0.12 内置 Web 1.1.6，但该标签的自托管安装器首次安装独立 Web 默认仍为 1.1.5。要选用已发布的独立 Web 1.1.6，运行 `WUWATERM_WEB_VERSION=web-v1.1.6 ./deploy/setup.sh --with-web --web-origin https://wuwaterm.example`。请换成自己的 HTTPS 地址并配置认证反向代理。主线清单已更新为 1.1.6，但不改变已发布标签的默认值；不显式指定版本时，Web 重新安装会优先沿用匹配的本地包。根路径与路径前缀分别选用对应的发布包。详见[自托管指南](self-hosting.md)和[网页安装说明](../web/docs/self-hosting.md)。
- **Telegram**：准备自己的 bot token，在 Core 1.0.12 标签下运行 `WUWATERM_TELEGRAM_VERSION=v0.20.7 ./deploy/setup.sh --with-telegram` 以选用已发布的 0.20.7；不指定版本时该标签仍选择 0.20.6，主线清单已更新为 0.20.7。只有选择安装相应组件时才需设置其版本。单独安装时按[机器人指南](https://github.com/My-Denia/WuwaTerm-Telegram#readme)设置可访问的 Core API 地址及具有 `meta` 和 `translate` 权限的设备令牌。
- **已有词库**：从 3.8 升到 4.0 或从 0.41.0 及更早版本升级 Core 到 0.42.0 或更高版本，本地网页状态栏出现提示时点击「更新数据」，Windows 0.28.0／0.29.0 首次启动或单独更新 Core 0.42.0 或更高版本后按顶部提示点击「更新本地词库」；若没有提示且运行的是更旧的独立 Core，先在「设置 → 本地词库与 Core」点「恢复内置」并重启（0.27.0 单独安装 Core 0.42.0 或更高版本并重启后到「设置 → 本地词库与 Core」点击「更新本地词库」），自托管按[升级步骤](self-hosting.md#upgrade)先备份再完整重建双库（旧 4.0 双库仍可启动，但 `deploy/vps-update.sh --runtime-only` 会拒绝旧 `knowledge.db`）；已是 0.42.0／0.43.0 建好的 4.0 双库升级到 1.0.0 无需重建。更换客户端前请先保存稿件，导出的 Markdown 报告不能用于续作。

## 查找旧版本

[机器可读清单](../contracts/products.json)记录当前发布和资产 SHA-256。旧版摘要看对应 GitHub Release，旧安装默认值看该 Core 标签下的 `contracts/products.json` 和 `deploy/setup.sh`。Web 0.17.x 及更早的包在[原 Web 仓库](https://github.com/My-Denia/WuwaTerm-Web/releases)。生产实测、故障和回退记录见[发布历史](release-history.md)。
