# AI Model Atlas（大模型性能图谱）

[在线演示](https://jingqiu2025.github.io/AI-Model-Atlas/)

把 Artificial Analysis 上的模型跑分（Progress Index v1）和公开 API 定价整理成了三张本地交互散点图：四年演进（2022.11 至今）、2026 性能坐标，以及按对数轴展示的价格演进（可切换输出价 / 输入价）。右侧附带实时 Top 10 榜单，右上角可切到表格视图按列排序（每页 50 条）或导出 CSV（带 UTF-8 BOM，Excel 直接打开不乱码）。

整个前端就是一个独立的 `index.html`，不连后端、不引外部 CDN，走 `file://` 协议就能离线跑。下载后直接双击 `index.html`（Windows 下也可以双击 `打开模型图谱.cmd`）就能看。

## 页面交互

### 浏览 / 交互模式

全图视角下点很密，挪鼠标时容易一路触发悬浮卡片。工具栏右侧有「交互 / 浏览」开关，也可以按 `V` 键随时切换（光标在输入框、下拉框内，或当前在表格视图时不触发）：

- 「交互」是默认模式。鼠标移到数据点中心 14px 范围内就会弹出详情卡片，不用专门去瞄小圆点。左键点击可固定卡片，点空白处收起，滚轮缩放、拖拽平移和双击复位都正常生效。
- 切到「浏览」模式会立刻收起已打开的卡片，并关掉悬停和点击选点，画布上不再出现手型光标，鼠标只管拖拽平移和滚轮缩放，看密集区域时不会有卡片跳出来挡视线。右侧 Top 10 和表格行的点击定位照常可用，定位后只标出圆环，不弹卡片。切回「交互」时，如果鼠标还停在图内，会按当前位置直接恢复悬停卡片。

当前模式保存在 `localStorage` 的 `atlas-pointer-mode-v1` 中，刷新页面或切 Tab 都会保持。切到表格视图时该开关自动隐藏，切回图表后恢复。

### 基准线与同日对比

跑分图默认画「全部厂商 · 最强基准」，价格图默认画「DeepSeek · 最低基准」，在工具栏下拉框里可以随时改成全部厂商或任意指定厂商。

选全部厂商时，跑分按月取全场最高并一路向上累计，价格按月取全场最低并一路向下累计。选具体厂商时，跑分取这家厂商每次刷新自身最高分的模型连成阶梯（比如 DeepSeek 从 161.3 升到 321.1）；价格则取它每个自然月的最低有效价，代表当期能拿到的底价，因此阶梯有降也有升。

图表上方会统计当前筛选（含搜索）下的对比结果，跑分记「高于 / 低于 / 持平」，价格记「便宜 / 更贵 / 持平」。比较时拿每个模型去比它发布当天正在生效的基准值，而不是拿几年前的老模型硬比今天的最新基准。基准厂商发布第一款模型之前的早期数据点没法比，不计入总数。

在右侧图例里点某家厂商进入「单看」模式时，基准线会自动跟过去，退出单看后恢复原状。如果在下拉框里手动选过基准厂商，则以手动选择为准，选择结果会记入 `localStorage`（`file://` 下若浏览器限制本地存储会自动跳过）。

## 本地使用

Windows 推荐双击 `打开模型图谱.cmd`，可自动检查更新；只想离线看图则直接打开 `index.html`。

拉取最新数据需要 Python 3.10+，脚本只用了标准库，不用装第三方包：

```bash
# 日常增量：先看 /trends 和 /models 目录，再按需抓最多 40 个详情页（间隔 1.2 秒）
python scripts/update_data.py

# 单次多抓一些详情页（比如首次集中补齐历史模型的价格）
python scripts/update_data.py --max-fetches 300

# 不联网，只拿本地现有的 data/models.json 重新生成 data.js
python scripts/update_data.py --offline

# 只检查并输出报告，不改写文件
python scripts/update_data.py --check
```

另外，`scripts/seed_from_registry.py` 用于从外部模型清单 JSON（默认 `--registry data/models/registry.json`）一次性初始化数据骨架；仓库本身已内置 `data/models.json`，日常无需运行：

```bash
python scripts/seed_from_registry.py
```

## 自动更新

`.github/workflows/atlas-update.yml` 配好了每日定时同步：每天 UTC 02:15（北京时间 10:15）跑一次，也支持在 GitHub Actions 页面手动触发（`workflow_dispatch`）。单次最多抓 60 个详情页，20 分钟超时，并用 `concurrency` 锁防止任务重叠。只有数据更新任务使用 `contents: write` 权限，只有在 `data/models.json` 或 `data.js` 确实有改动时，才会用 `github-actions[bot]` 账号提交并推送。

### 在线演示的发布方式

仓库使用 GitHub Pages 的 **GitHub Actions** 发布源。向 `main` 推送时只部署，不重复采集；定时或手动更新成功后，在同一次工作流中重新检出 `main` 并部署。这样即使机器人推送不触发新的工作流，站点也能发布更新后的数据。只有 `index.html` 和 `data.js` 进入站点，不发布本地日志、脚本或状态文件。

### 本地与云端相互独立

Windows 启动器立即打开本地快照，并用 `pythonw.exe -B scripts/local_update.py --if-stale` 在后台检查。距上一次成功检查不足 6 小时跳过；失败或部分失败后，下一次启动至少间隔 15 分钟重试。系统文件锁防止启动器与每日任务同时写入。没有 Python 时仍可离线看图。直接打开 HTML 只会重读本地文件，不运行 Python，也不从 GitHub 拉取。

要在 Windows 上每天自动更新，可用任务计划程序设置每日 10:15、当前用户登录时运行，程序选 Python 3.10+ 的 `pythonw.exe`，参数为 `-B "<项目目录>\scripts\local_update.py"`，起始位置为项目目录。勾选错过后尽快运行。此配置只在设定的电脑生效，下载仓库不会自动安装任务。也可用 `python -B scripts/local_update.py` 手动刷新，不必等待下次计划。

右上角区分最近一次检查和实际数据快照日期。状态保存在本地 `local-status.js`，后台日志为 `local-update.log`，不参与 Git 提交。检查失败时继续展示上一次快照；只有部分详情或公告失败时显示提示。网页处于前台时会跟踪后台任务，数据变化后自动重绘。

### 发布与待测评

更新器先解析 `/trends` 和 `/models`。若首屏只返回精选模型，则从近期模型详情页的发布选择器及 `/models/open-source` 对比页补齐发布记录，按 slug 去重，再执行原健康检查：低于 50 条或较本地总数骤减超过 20% 即停止，绝不以本地旧记录填充在线目录。保留历史记录，回看最近发布日期之前 7 天以接收延迟收录。发布后 14 天内的模型每个 UTC 日复查，其他模型按 7 天轮换。

另读取 [DeepSeek 更新日志](https://api-docs.deepseek.com/updates/) 与 [OpenAI 官方 RSS](https://openai.com/news/rss.xml)，仅识别符合发布标题规则的近期 V 系列和 GPT 新版本，不保证覆盖所有公告。未取得对应版本 AA 跑分的发布保存在 `meta.pending` 中；公告断连时沿用缓存。官网已发布但 AA 未收录的条目不计入 AA 模型总数。页面将它们与 AA 已收录但无分的型号一起放在可搜索的「待测评」列表，显示来源链接。只有同一发布 slug 获得有效 Progress Index 才进入跑分图，不借用前一版或厂商自报成绩。

## 数据口径

- 同一个模型如果有多个推理档位（`effort` 变体），统一取 Progress Index v1 最高的那一档，价格也跟着这一档走，不拿低分档的价格去凑高分档的跑分。
- 价格单位统一是 USD / 1M tokens（美元 / 百万 tokens），取自 AA 页面公开展示的标准 API 报价，不含缓存命中、批量调用或包月 / 企业协议折扣。
- AA 页面没给价格的模型（比如 GPT-3.5 Turbo、初版 GPT-4 等老模型）在数据里记为 `null`，页面上标「价格未收录」，不会画进价格演进图。免费模型（`$0.00`）在对数轴上没法直接画 0，统一落到 `$0.01` 的最低绘图位上，悬浮卡片和表格里照常显示 `$0.00`。
- 如果某个模型的跑分跟它前后 120 天内其他模型的中位数相差超过 90，这个分数会被直接丢弃。AA 的 Progress Index 是 IRT 估计值，个别老模型偶尔会出现离谱的异常分，不滤掉会把整张图的纵轴拉变形。
- 当前模型数和报价覆盖数见页面顶部。AA 可能补录模型、重估分数或调整价格，快照日期不代表每条历史记录的抓取日期。

## 目录结构

```
AI-Model-Atlas/
├── index.html                          # 单文件前端页面（三张图表 + 数据表）
├── data.js                             # 自动生成，挂载 window.__MODEL_ATLAS__
├── data/
│   └── models.json                     # 规范数据源（meta + models）
├── scripts/
│   ├── local_update.py                 # 本地自动检查、互斥与运行状态
│   ├── update_data.py                  # 数据更新脚本（纯标准库，抓 AA 并生成 data.js）
│   └── seed_from_registry.py           # 从外部种子 JSON 初始化数据骨架（只读，一次性）
├── tests/
│   └── test_update_data.py             # 离线单元测试
├── .github/workflows/atlas-update.yml  # 每日自动更新工作流
├── .gitignore
├── README.md
└── LICENSE
```

## 数据格式

`data/models.json` 结构示例：

```json
{
  "meta": {
    "source": "https://artificialanalysis.ai/trends",
    "metric": "Artificial Analysis Progress Index v1",
    "updated": "YYYY-MM-DD",
    "total": 260,
    "priced": 177
  },
  "models": [
    {
      "slug": "gpt-5",
      "name": "GPT-5",
      "creator": "OpenAI",
      "released": "2025-08-07",
      "score": 271.0,
      "input_price": 1.25,
      "output_price": 10.0,
      "blended_price": 1.3375,
      "effort": "high",
      "context_window": 400000,
      "open_weights": false,
      "url": "https://artificialanalysis.ai/models/gpt-5",
      "fetched_at": "2026-12-11T13:51:17Z"
    }
  ]
}
```

其中 `score`、三个价格字段、`context_window` 以及 `open_weights`（页面未标注时）均允许为 `null`；`fetched_at` 记录最后一次成功抓取该模型详情页的 UTC 时间。`data.js` 由脚本根据 `models.json` 自动生成，不要手动编辑。

## 测试

```bash
python -m unittest discover -s tests -v
```

单元测试全部离线运行，不发网络请求，主要验证 HTML 内嵌转义 JSON 解析、多变体择优与空价格处理、种子快照之后的增量导入、120 天邻域异常分过滤、目录骤减保护、失败重试以及原子写入（内容未变时不刷新 mtime）。

## License

MIT License，详见 [LICENSE](LICENSE)。
