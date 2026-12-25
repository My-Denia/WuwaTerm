# WuwaTerm Web

WuwaTerm 公共工作台：查词、术语锁定翻译、检查已有译文的术语，以及保存和继续处理本地稿件。
浏览器仅调用同源 BFF；术语与翻译的权威实现保留在 [Python 主仓](https://github.com/My-Denia/WuwaTerm)。

公测入口：<https://wuwaterm.denia-official.chatgpt.site>。额度共享，尽力服务，没有 SLA。

同一工作台也支持在自己的服务器上私有运行，需配置 Core API 和带认证的 HTTPS 反向代理。
独立运行与 Docker 的配置步骤见[自托管指南](docs/self-hosting.md)。

本地版运行 `npm run build:local` 后生成独立静态目录 `dist-local/`。用支持本地工作台的
Core 从根路径提供该目录，打开终端打印的一次性链接。Core 设置 HttpOnly 会话并跳转到
`/`，工作台同源访问 `/v1`，无需 Web 代理或公共额度。首次使用时初始化固定来源的词典。
模型设置只保留到 Core 退出。关闭页面前请保存 `.wuwaterm` 稿件，另行导出已确认的翻译
记忆。静态构建不包含 Core。

页面不能确认这次下载已写入磁盘。默认不将稿件写入浏览器持久存储，刷新或关闭页面会清空；
通过链接离开工作台时，若无法从本次导入的稿件恢复工作，会先询问，后退、前进和刷新依靠浏览器
离开提示；取消离开会保留当前稿件、决定和报告。你可以主动在稿件翻译中开启**本机自动暂存草稿**（默认关闭），
将与「保存稿件」相同的 `.wuwaterm` 内容（含人物卡和已采用译文，不含独立的「我的术语」和
「翻译记忆」）仅保存在当前浏览器的 IndexedDB 中，不上传；关掉开关会立刻清空全部草稿，
点「清除本机草稿」会删本页与未恢复草稿（不删其他开着页的那份），清空稿件会删本页草稿。当前稿件已成功暂存时，离开页面不再弹出未保存提示，但重要稿件仍请下载文件。
详见[隐私边界](docs/privacy-and-llm.md)。

**发送个人参考**默认关闭。后端同时支持翻译上下文和 `user-memory-context-v1` 时，
可开启此项，将每段命中的「我的术语」条目、备注及至多 3 条相似的已确认译文发给当前后端和模型。
本站通过浏览器本地存储记住选择。关闭后从下一次请求起停止发送。文档锚点由稿件上下文开关单独控制。

开发使用 Node 24、npm 11.21.3。测试、构建与浏览器验证由 CI 在每个拉取请求上运行，命令清单见 [README](README.md)。
跨仓契约由 `contracts/backend-ref.txt` 固定后端提交，继续验证真实 API 响应和标签一致性。
服务端代理只转发 Web 读取的响应字段，忽略未知字段；必填字段和类型仍严格校验。跨仓变更使用关联 PR；项目工作沿用现有 WuwaTerm Project，
跨仓入口见[统一 GitHub Project](https://github.com/users/My-Denia/projects/1)，不另建权威待办。

本次从主仓 `3c51ca3` 的 `site/` 导入。
旧历史保留在主仓。建仓不等于部署，现网站点资源绑定保持不变。
主仓负责权威翻译、术语检查、HTTP API、词典构建校验与通用部署恢复；
[Telegram](https://github.com/My-Denia/WuwaTerm-Telegram) 和
[Windows](https://github.com/My-Denia/WuwaTerm-Windows) 独立维护产品源码与交付，
分别复用固定 Core 包和受保护 HTTP API。公开与自托管 Web 共用本仓工作台，Sites 是托管目标。
源码、正式发布和生产采用分别记录。
