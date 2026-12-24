# WuwaTerm-Web Workbench Performance & Bundle Benchmark

> 基准脚本已退役：`web/scripts/benchmark-web-perf.mjs` 已在提交 `2012e15a` 之后移除，下文复现命令只能从该提交运行。

本文件有两份记录：2026-12-07 在当前主干（`e57dee3` + 分支 `perf/long-doc-scaling-and-drift`）上采集的长稿扩展性、长时编辑内存与高亮/多轮编辑一致性实测；以及 2026-11-28 的 `df0a4d0` → `ede8b06` 重构对照（历史基线，原样保留）。

## 2026-12-07 长稿扩展性与一致性复核（`e57dee3` + `perf/long-doc-scaling-and-drift`）

### 环境与口径

- Node.js `v22.22.0`，CPU `Intel(R) Core(TM) i9-14900HX`（32 cores），内存 `11.68 GiB`，Playwright Chromium（`headless: true`）驱动 `dist/` 生产构建产物（`tests/helpers/built-harness.mjs`，合成 `/api/*`，零 LLM/网络调用），视口 `1440×900`。
- 输入帧延迟 = 一次增量编辑 `view.dispatch` 后等到双 `requestAnimationFrame` 提交的耗时，与历史基线同一 `view.dispatch` + 双 `requestAnimationFrame` 口径，只有采样数从 5 提到 24，因此 P50 可与旧中位数直接比较。
- 稿件为 `scripts/benchmark-web-perf.mjs` 的确定性双语 fixture（CRLF 分隔），**段数指 fixture 段落**；工作台按自己的分段规则把它们配成 review 段，500/1000/2000 段分别得到 **84 / 167 / 334 个 review 段**（原文 `46,780 / 93,782 / 189,782` scalars，译文 `130,280 / 260,782 / 523,782` scalars，workfile `253,201 / 506,705 / 1,017,705 B`）。
- 高亮来自 layer 1 结构核查结果（合成应答，每段一个 `number_missing`，源/译两侧都有 span）。装饰集覆盖全部 84/167/334 个段；CM6 只把视口内的装饰渲染进 DOM，所以在 `1440×900` 视口里能数到的 `.cm-wt-hl` 只有 2 / 1 / 1 个，**逐键的装饰映射成本仍按整集计算**（`mapHighlightsThroughLocalChanges` 遍历全部标记）。
- 复现：`npm run build` 后 `node scripts/benchmark-web-perf.mjs --browser --json`；一致性用 `WUWATERM_BROWSER_BUILT=1 npx playwright test tests/browser/long-doc-consistency.spec.mjs` 与 `node --test --test-name-pattern='source and target revisions' tests/cm6-and-worker.test.mjs`。

### 1. 500 / 1000 / 2000 段输入帧延迟（24 次采样，ms）

| 段数 | review 段 | 导入并挂载 | 末尾编辑 P50 / P95 / Max | 段中编辑 P50 / P95 / Max | 高亮 + 结构结果 P50 / P95 / Max | 切到其它检视栏后 P50 / P95 / Max | 同位置无结果对照 P50 / P95 / Max |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 500 | 84 | 187.4 | 32.0 / 35.4 / 60.1 | 32.0 / 32.2 / 36.3 | 38.5 / 43.9 / 48.3 | 35.4 / 40.2 / 41.1 | 32.1 / 35.6 / 37.1 |
| 1000 | 167 | 306.4 | 52.6 / 77.0 / 81.3 | 51.0 / 55.1 / 81.0 | 64.1 / 79.2 / 81.6 | 63.0 / 69.1 / 70.6 | 49.6 / 61.8 / 76.0 |
| 2000 | 334 | 507.2 | 105.0 / 122.6 / 136.2 | 101.7 / 133.3 / 134.5 | 108.5 / 117.7 / 128.3 | 106.2 / 112.0 / 112.6 | 100.9 / 124.5 / 137.3 |

- 双 rAF 口径本身就含着约 `32 ms`（两个 `16.7 ms` 帧间隔），所以 500 段的 P50 `32.0 ms` 等于只有帧等待、几乎没有额外工作；1000 段多出约 `20 ms`，2000 段多出约 `73 ms`。末尾与段中编辑没有差别（2000 段 `105.0` vs `101.7`），随稿长近似线性增长（逐键走全稿：分段、结构视图与审校栏渲染），不是某个位置特有的退化。同一配置相邻两次运行的波动可达约 `9%`（例如 2000 段末尾编辑 P50 在 `96.7–105.0 ms` 之间）。
- 有结果、有高亮时比同位置无结果对照高 `6.4 / 14.5 / 7.6 ms`（P50，两次运行在 `5–15 ms` 之间），2000 段那次差值已落在运行间波动内：修复后装饰映射与审校栏不再是逐键成本的主要来源；“切到其它检视栏”只省 `2–3 ms`，因为检视栏面板用 `hidden` 保留挂载，逐键重算照旧。

### 2. 结构核查结果存在时的逐键成本（本次修复）

同一 harness、同一 24 次采样口径，修复前后对比（编辑位置相同：文本起点，视口内高亮可见；修复前取自长时编辑段为 120 轮的那次运行）：

| 段数 | 修复前 P50 / P95 / Max | 修复后 P50 / P95 / Max | 变化 |
| ---: | ---: | ---: | ---: |
| 500 | 102.2 / 110.6 / 112.5 | 38.5 / 43.9 / 48.3 | -62% |
| 1000 | 169.8 / 185.6 / 186.2 | 64.1 / 79.2 / 81.6 | -62% |
| 2000 | 361.5 / 383.1 / 403.1 | 108.5 / 117.7 / 128.3 | -70% |

根因：审校栏每个 finding 的上下文片段（`review-layers.tsx`/`semantic-workbench.tsx` 的 `compactScalarContext`）在渲染时把**整篇稿子**转成 scalar 数组（`Array.from(text)`，2000 段译文本约 52 万 scalars，一屏最多 60 条 finding ⇒ 每键千万级数组分配），`scalarToUtf16` 也同样整篇数组化。修复只改这两处：`scalarToUtf16` 改为逐码点前向计数（不分配整篇数组），`compactScalarContext` 只把命中前后各 48 scalars 的窗口切片（新增 `tailScalars`/`headScalars`，不切断代理对）。函数语义不变，等价性由 `review-navigation` 与 `cm6-and-worker` 的既有用例覆盖；另外一次性（未入库）用 4,000 组随机串（含 emoji、孤立代理、CR/LF）对旧实现做了逐字段对比，未发现差异。

### 3. 长时编辑内存（240 轮：每轮 1 次段内核编辑，每 3 轮 1 次撤销，每 6 轮 1 次重做，每 5 轮 1 次切段；强制 GC 后采样）

| 段数 | JS heap 起始 → 结束 → 峰值 (MiB) | 增长率 | 每轮 | 首个 40 轮窗口 / 末个 40 轮窗口 | DOM 节点 | 文档 | 监听器 |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 500 | 11.98 → 18.30 → 18.30 | +6.32 MiB (+52.77%) | 27.0 KiB | +1.56 / +0.72 MiB | 1519 → 1512 | 1 → 1 | 596 → 595 |
| 1000 | 16.10 → 27.12 → 27.12 | +11.02 MiB (+68.40%) | 47.0 KiB | +2.46 / +1.40 MiB | 2266 → 2255 | 1 → 1 | 845 → 844 |
| 2000 | 22.26 → 42.85 → 42.85 | +20.59 MiB (+92.50%) | 87.9 KiB | +4.78 / +2.76 MiB | 3769 → 3758 | 1 → 1 | 1346 → 1345 |

- DOM 侧没有增长：节点数在三个尺寸上都小幅下降（`-7`/`-11`/`-11`，视口渲染的行数波动），文档数恒为 1，事件监听器 `-1`。这不是 DOM 或监听器泄漏。
- 强制 GC 后的 JS heap 持续上升，但增速在减速（末个窗口只有首个窗口的 46%/57%/58%），增长量与稿长同向放大（约 0.13–0.16 B/字/轮）。240 轮内没有收敛到 0，本次**没有**证明它是有界还是缓慢泄漏：增长量低于 `MAX_UNDO = 50` 的整稿快照上限（2000 段约 `71 MiB`），与其中一部分是撤销历史里的整稿字符串相容，但缺少堆快照差分证据，作为后续项记录，不在本 PR 下猜修。

### 4. 高亮与多轮编辑一致性（回归保护）

`tests/browser/long-doc-consistency.spec.mjs`（4 段长稿，合成结构应答）逐项验证并通过：

- **高亮与编辑范围一致**：段间空白编辑（在所有 core 之外）不失效任何结果，标记随插入位移并保持不变；段内编辑丢弃该段结果、其余段的标记按位移后偏移保留；跨段替换（同一事务里跨过分段边界再补回分隔符）只丢被触及的两段；单事务双段改动同时丢两段。前四种局部编辑撤销回到原文时按原偏移重建；整体替换先清空标记，重新核查后按新文本落位，再撤销回到原文时结果与标记归零，属于另一文本的旧结果不会回落到本文。“当前结果”文档级计数用 layer 1 行数（`.layer-structure .structure-segment`）判定，标记偏移用 `view.posAtDOM` 读真实装饰位置。
- **多轮编辑不漂移**：6 轮“切段 → 段内编辑 → 撤销 → 重做 → 撤销”。每轮只有被编辑段转为 `pending`（其余保持 `current`，编辑后源文本变化使该段结果不再可复用，所以是“待重查”而不是“过期”），结果行 `4 → 3`，保存稿 `segments[].source_start` 与当前段落偏移一一对应（无段错位），`progress.current` 跟随所选段；一次撤销后段落文本、四段结果、标记位置，以及保存稿的 `source`/`target`/`segments` 与基线完全相等（无残留脏状态、无脏高亮）。
- **修订号不漂移**：`tests/cm6-and-worker.test.mjs` 新增用例跑 25 轮 edit / no-op / undo / redo / 再撤销，断言 `sourceRevision`/`targetRevision` 只在各自文本真正变化时 +1（no-op 不涨、撤销与重做都涨）。这正是编辑器 `EditRangeHint.beforeRevision` 的前提：少了这一涨，为旧文本算出的 hint 会匹配到实时修订号上。

### 5. 与历史基线 40.40 ms（`ede8b06`）的口径差异

历史基线的 `500 段输入帧耗时 Median = 40.40 ms` 与本次数据不可直接相减，原因：

1. **采样**：历史值是 5 次采样的中位数；本次主表是 24 次采样的 P50 并给出 P95/Max。同一脚本仍保留旧口径（5 次、文末、双 rAF）：本次 `50 / 200 / 500` 段分别为 `31.7 / 31.9 / 31.5 ms`，修复后三次运行 500 段为 `31.5–34.4 ms`。按 `31.5 ms` 计比 `40.40 ms` 低 `22.0%`，按最慢一次 `34.4 ms` 也低 `14.9%`；差异量级与运行间噪声相当，不是回归。
2. **构建**：历史值来自重构分支 `ede8b06` 的构建产物（`cm6-editor` chunk 284,572 B raw），本次是 `e57dee3` 主干加本分支修复（286,702 B raw / 91,745 B gzip）。
3. **场景**：历史值只测“文末编辑、无高亮、审校栏没有结果”；本次另外给出段中编辑与“审校栏 + 全部结构结果”两档，后者在 2000 段是 `108.5 ms` P50，与文末 `105.0 ms` 同量级，说明扩展性瓶颈在逐键全稿重算本身，而不是某个 UI 面板。

## 历史基线：2026-11-28 `df0a4d0` → `ede8b06`

以下 1–3 节为当时的重构对照记录，原样保留。

### 测试环境与测量方法

- **对比基线（Before）**：`df0a4d0`（`v0.7.0`，通过 `git archive df0a4d0` 导出至独立临时目录 `/tmp/web-bench-before`，独立执行 `npm ci --no-audit --prefer-offline && npm run build`）
- **当前分支（After）**：`refactor/split-document-workspace-and-perf-bench`（基于 `e75dd4e` 完成 `document-workspace.tsx` 拆分、基准无偏修正与 `npm run build`）
- **运行环境**：
  - Node.js `v22.22.0`（`linux x64`）
  - CPU：`Intel(R) Core(TM) i9-14900HX`（32 cores）
  - 内存：`11.68 GiB`
  - 浏览器引擎：Playwright Chromium（`headless: true`），通过 `tests/helpers/built-harness.mjs` 驱动真实 `dist/` 生产构建产物（合成 `/api/capabilities` 与 `/api/pool`，零 LLM/网络调用）
- **可复现命令**：
  ```bash
  mkdir -p /tmp/web-bench-before
  git archive df0a4d0 | tar -x -C /tmp/web-bench-before
  (cd /tmp/web-bench-before && npm ci --no-audit --prefer-offline && npm run build)
  npm run build
  node scripts/benchmark-web-perf.mjs --before /tmp/web-bench-before --after . --browser --markdown
  rm -rf /tmp/web-bench-before
  ```
- **工作负载定义**：`scripts/benchmark-web-perf.mjs` 使用确定性双语测试稿（含 `\r\n\r\n` CRLF 换行与 `今汐`/`Jinhsi`、`声骸`/`Echo` 等术语）：
  - `50` 段：原文 `4,578` Unicode scalars / 译文 `12,928` scalars（workfile `25,247 B`）
  - `200` 段：原文 `18,580` Unicode scalars / 译文 `51,980` scalars（workfile `101,101 B`）
  - `500` 段：原文 `46,780` Unicode scalars / 译文 `130,280` scalars（workfile `253,201 B`）

---

### 1. 源码规模与产物 Chunk 体积（Raw & Gzip-9，二进制 `KiB = B / 1024`）

> 注：在 `e75dd4e`（拆分前）时，`app/components/document-workspace.tsx` 已膨胀至 `1,560` 行 / `91,121 B`（`88.99 KiB`）；本次拆分将其收敛为 `373` 行 / `23,962 B`（`23.40 KiB`），较 `df0a4d0` 降低 `67.5%`，较 `e75dd4e` 降低 `73.7%`。

| 指标 | Before (`df0a4d0`) | After（当前分支） | 变化 |
| --- | ---: | ---: | ---: |
| `document-workspace.tsx` 行数 | 1,187 | 373 | -814 (-68.6%) |
| `document-workspace.tsx` 源码体积 | 73,692 B (71.96 KiB) | 23,962 B (23.40 KiB) | -49,730 B (-67.5%) |
| `document-workspace` chunk (raw) | 395,015 B (385.76 KiB) | 419,434 B (409.60 KiB) | +24,419 B (+6.2%) |
| `document-workspace` chunk (gzip-9) | 113,753 B (111.09 KiB) | 122,337 B (119.47 KiB) | +8,584 B (+7.5%) |
| `index` 主入口 chunk (raw / gzip-9) | 106,557 B / 31,804 B | 106,557 B / 31,804 B | 0 B (0.0%) |
| `framework` 公共 chunk (raw / gzip-9) | 219,274 B / 67,510 B | 219,274 B / 67,510 B | 0 B (0.0%) |
| `vinext` 运行时 chunk (raw / gzip-9) | 149,635 B / 45,046 B | 149,635 B / 45,046 B | 0 B (0.0%) |
| `messages` 语言包 chunk (raw / gzip-9) | 119,958 B / 41,112 B | 120,909 B / 41,485 B | +373 B gzip (+0.9%) |
| Quick 模式首屏静态 JS 闭包 (raw / gzip-9) | 1,029,161 B / 313,430 B (306.08 KiB) | 1,055,245 B / 322,553 B (314.99 KiB) | +9,123 B gzip (+8.91 KiB / +2.9%) |
| 懒加载 `cm6-editor` chunk (raw / gzip-9) | N/A | 284,572 B (277.90 KiB) / 91,068 B (88.93 KiB) | 仅文稿模式按需加载 |
| 独立 `canonical.worker` 产物 (raw / gzip-9) | N/A | 154,238 B (150.62 KiB) / 51,684 B (50.47 KiB) | 仅大稿件 Worker 线程加载 |
| 全部客户端 JS chunks 总和 (raw / gzip-9) | 1,045,500 B / 319,328 B | 1,356,156 B / 419,511 B | +100,183 B gzip (+31.4%) |
| 客户端 CSS 总和 (raw / gzip-9) | 53,339 B / 10,906 B | 59,863 B / 12,020 B | +1,114 B gzip (+10.2%) |

**体积结论**：CodeMirror 6（`88.93 KiB` gzip）与 Web Worker 序列化内核（`50.47 KiB` gzip）已完整从 Quick 首屏静态依赖中隔离；Quick 模式首屏静态 JS 仅比 `df0a4d0` 增加 `8.91 KiB` gzip（`306.08 KiB` → `314.99 KiB`，`+2.9%`），同时承载了统一检视栏、坐标转换与 Worker 客户端调度逻辑。

---

### 2. 大型稿件计算与状态更新（50 / 200 / 500 段，Node 实测）

- `normalizeLineBreaks`：15 次采样（2 次预热）
- `Incremental edit coord/normalize`：`df0a4d0` 对整段文本执行正则换行规范化；当前分支通过 `applyDomChangesToRaw` 只修改局部脏区（15 次采样，2 次预热）
- `pairSegments` 与 `canonicalOf`：9 次采样（2 次预热）；`canonicalWorkerDispatch` / `EndToEnd` 通过 `node:worker_threads` 实测 `createCanonicalComputer`（7 次采样，1 次预热）
- `Controller 20-edit burst`：导入指定段数稿件后连续执行 20 次 `editText('target', ...)`；`df0a4d0` 基线按旧版 `DocumentWorkspace` 的 `useMemo(() => canonicalOf(...))` 在每次编辑后同步计算 `canonicalOf`，当前分支由去抖动 Worker 异步计算（5 次采样，1 次预热）

| 段数 | 指标 | Before Median | After Median | 变化 |
| ---: | --- | ---: | ---: | ---: |
| 50 | `normalizeLineBreaks` | 0.00 ms | 0.00 ms | 0.00 ms (0.0%) |
| 50 | 增量编辑坐标/换行规范化 | 0.00 ms | 0.08 ms | +0.08 ms |
| 50 | `pairSegments` 分段计算 | 0.51 ms | 0.47 ms | -0.04 ms (-7.8%) |
| 50 | `canonicalOf` 主线程同步 vs Worker 派发 | 0.35 ms | 0.06 ms (e2e 1.37 ms) | 主线程 -82.9% |
| 50 | 控制器 20 次连续编辑突发 | 23.77 ms | 16.43 ms | -7.34 ms (-30.9%) |
| 200 | `normalizeLineBreaks` | 0.02 ms | 0.02 ms | 0.00 ms (0.0%) |
| 200 | 增量编辑坐标/换行规范化 | 0.02 ms | 0.02 ms | 0.00 ms (0.0%) |
| 200 | `pairSegments` 分段计算 | 1.46 ms | 1.29 ms | -0.17 ms (-11.6%) |
| 200 | `canonicalOf` 主线程同步 vs Worker 派发 | 1.07 ms | 0.08 ms (e2e 4.50 ms) | 主线程 -92.5% |
| 200 | 控制器 20 次连续编辑突发 | 97.58 ms | 71.79 ms | -25.79 ms (-26.4%) |
| 500 | `normalizeLineBreaks` | 0.03 ms | 0.03 ms | 0.00 ms (0.0%) |
| 500 | 增量编辑坐标/换行规范化 | 0.02 ms | 0.06 ms | +0.04 ms (+200.0%) |
| 500 | `pairSegments` 分段计算 | 2.89 ms | 3.18 ms | +0.29 ms (+10.0%) |
| 500 | `canonicalOf` 主线程同步 vs Worker 派发 | 2.26 ms | 0.15 ms (e2e 12.12 ms) | 主线程 -93.4% |
| 500 | 控制器 20 次连续编辑突发 | 230.13 ms | 196.77 ms | -33.36 ms (-14.5%) |

---

### 3. 真实 Chromium 浏览器渲染与交互耗时（生产 `dist/`）

在 Playwright Chromium 中实测 Quick 模式网络传输、无偏模式切换（在计时窗外由构建产物清单预判 `hasCm6`，双方均待目标编辑器可见并完成双 `requestAnimationFrame` 渲染帧提交）、50/200/500 段 workfile 导入挂载，以及在编辑器末尾连续输入字符直至双 `requestAnimationFrame` 提交的真实帧耗时（5 次采样）：

| 指标 | Before (`df0a4d0`) | After（当前分支） | 变化 |
| --- | ---: | ---: | ---: |
| Quick 模式 JS 网络传输（实际请求数） | 1,028,026 B (1,003.93 KiB, 15 reqs) | 1,054,097 B (1,029.39 KiB, 16 reqs) | +26,071 B (+2.5%) |
| Quick 模式发起 Worker 请求数 | 0 | 0 | 保持 0 请求 |
| 切换至文稿模式（含懒加载 CM6 挂载） | 83.82 ms | 130.78 ms | +46.96 ms (+56.0%) |
| 切换至文稿模式增量 JS 传输 | 0 B（原生 textarea） | 284,572 B (`cm6-editor`) | 按需加载 |
| 50 段导入并挂载 | 68.33 ms | 129.33 ms | +61.00 ms (+89.3%) |
| 50 段输入帧耗时 Median | 32.00 ms | 31.60 ms | -0.40 ms (-1.3%) |
| 200 段导入并挂载 | 98.83 ms | 184.42 ms | +85.59 ms (+86.6%) |
| 200 段输入帧耗时 Median | 31.90 ms | 31.40 ms | -0.50 ms (-1.6%) |
| 500 段导入并挂载 | 150.73 ms | 231.65 ms | +80.92 ms (+53.7%) |
| 500 段输入帧耗时 Median | 54.90 ms | 40.40 ms | -14.50 ms (-26.4%) |

**交互与内核结论**：
1. **Quick 模式零冗余加载**：`cm6-editor` 与 `canonical.worker` 均未在 Quick 模式首屏触发任何网络请求；Quick 冷启动网络传输仅增 `+2.5%`。
2. **大型稿件按键延迟显著下降**：在 500 段（约 177k chars 双语合计）场景下，尽管当前分支使用功能更完整的 CodeMirror 6 编辑器，但凭借去抖动 + Web Worker 卸载 `canonicalOf`，主线程单次输入帧延迟从 `54.90 ms` 降至 `40.40 ms`（**-26.4%**）；控制器 20 次连续编辑突发耗时从 `230.13 ms` 降至 `196.77 ms`（**-14.5%**）。
3. **文稿模式切换与导入挂载权衡**：从 Quick 切换至文稿模式并首次初始化懒加载 `cm6-editor` 带来 `+46.96 ms` 的首次切换耗时（`83.82 ms` → `130.78 ms`），首次导入 50–500 段稿件初始化 CM6 视图带来 `+61.00 ms` 至 `+85.59 ms` 的一次性挂载开销，换取了稳态编辑期间显著更低的主线程帧延迟与完整的内联高亮/CRLF 保真能力。
