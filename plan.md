# Frontier Dental · Safco 产品目录 Agent 原型实施计划

**目标**　24 小时内交付可复跑的 Python 原型。发现 Safco 分类，遍历两个指定分类的列表页（PLP）与详情页（PDP），提取商品和变体，归一化写入 SQLite，并导出供评审打开的样例。

**版本** v1.8（2026-11-28）。v1.8 记录可选 LLM 分类兜底（FR-23 / ADR-0020），默认关闭；主线验收与样例复跑不依赖密钥。

**状态**　规划与实施基线。本次评审依据为 [Take Home Test for AI team (final).pdf](Take%20Home%20Test%20for%20AI%20team%20(final).pdf)。P0 已完成，证据见 [`p0_check.md`](p0_check.md)。

**目标分类**

- [Dental Exam Gloves](https://www.safcodental.com/catalog/gloves)
- [Sutures & Surgical Products](https://www.safcodental.com/catalog/sutures-surgical-products)

## 1. 交付范围

| 题目依据 | 本计划的交付与证据 |
| --- | --- |
| 第 1–2 页，运行原型并证明全站扩展路径 | 从站点发现分类，在同一次运行中遍历两个指定分类的**合规可达页面**（父分类 + 子分类第 1 页；P0 已确认禁止翻页）。交付报告分别记录每个分类的枚举范围、`compliant_coverage` / `total_published` 与失败。用发现结果验证可生成全站任务队列，在 README 给出部署、耗时和数据质量监控方案。 |
| 第 2–3 页，尽可能覆盖商品字段并文档化结构 | 逐字段定义数据源和缺失处理。SQLite 支持查询，CSV 作为默认提交样例。 |
| 第 3–4 页，Agent 分工与生产化思路 | 编排器组合导航、页面分类、抽取、校验及恢复模块。用事件、断点和测试展示各模块在真实流程中的作用。 |
| 第 4–6 页，可运行项目、README 和双分类样例 | A 为完整 Git 仓库，B 为英文 README，C 为两个分类的输出文件或数据库转储。样例保留分类归属和商品变体。 |

默认交付 CSV、运行报告和可生成 SQLite 的流程。题目的结构化格式举例包含 CSV、JSON、Excel，样例允许使用输出文件或数据库转储。JSON、Excel、SQLite 转储、容器镜像和真实 LLM 调用均为可选增强。LLM 兜底按 FR-23 / ADR-0020 实现，默认关闭，核心流程可在无 API Key 的环境复现；默认验收（AC-01～AC-12）不依赖 LLM，启用后才适用 AC-13。题目要求尽量提取可得字段，并将成功处理变体、动态内容和分页列为强提交表现。

## 2. 站点证据与开工检查

**P0 已完成**（采样 2026-11-28 10:15–10:40 +08:00；完整证据见 [`p0_check.md`](p0_check.md)）。下表左列是旧版观察，右列是当次实测结论。

| 旧版观察 | P0 实测结论 |
| --- | --- |
| Magento 2 / Hyvä，PLP 由 Algolia 渲染。Gloves 约 92 个、8 页，Sutures 约 56 个、5 页。翻页集合有重叠，另有清仓推广卡。 | **成立**。`1-12 of 92`（8 页）、`1-12 of 56`（5 页）；点击 Next 后为 `13-24`，集合变化。**服务端 HTML 的 `/product/` 锚点为 0**（纯客户端渲染）；浏览器每页 13 个锚点 = 12 商品 + 推广卡 `/product/clearance-item`，该卡在两分类两页均现。**服务端 JSON-LD `#itemlist` 恰为 12 条且不含推广卡**，应作为权威商品集。 |
| sitemap 分类与商品子清单分别约 173、3,980 个 URL；Gloves 页面含子分类结构化数据。 | **成立**。`catalog.xml` = **173**，`products.xml` = **3,980**，两目标均在；Gloves 6 个子分类、Sutures 8 个；`#subcategory-list` 存在（数组形式，解析需兼容）。 |
| PDP 含 `ProductGroup`、`BreadcrumbList` 与变体 `offers`；规格块未见于抽样；存在动态推荐组件。 | **成立**。4/4 抽样均有；变体 5/5/2/3，含独立 SKU、价格、库存；pack size 在变体名内（`300/box`、`250/box`）；`<table>`=0、「Specifications/Additional Information」=0 → **无规格块**；推荐区两分类均 `found`（13 条链接，约 **7–8 秒/PDP**，需滚动触发）。 |
| robots 限制部分分页查询参数；查询参数分页不稳定；直连搜索后端失败。 | **成立且更严重**：Next 是 `<a href="?page=2">`，点击产生**整页导航** `GET …?page=2`，命中 `Disallow: /*?page=`；`/catalog/gloves/page/2` 与 `/p/2` 均 **404**；`?page=2` 服务端仍返回第 1 页那 12 条；`?p=2` 与 `?product_list_limit=all` 返回**同一组不可靠的 15 条**。**判定：不存在合规且有效的翻页路径**。 |

**P0 结论（据此调整后续设计）**

1. **禁止点击 Next**：该操作等于导航到 robots 禁止的 `?page=N`。导航器只允许无查询参数的分类/子分类 URL。
2. **合规枚举集**＝目标父分类第 1 页 + 各子分类第 1 页（均无查询参数）。据此可达上限：**Gloves ≈39/92（≈42%）**、**Sutures ≈50/56（≈89%）**。需要第 2 页的子分类：nitrile 61→6 页、latex 16→2 页、bone-grafting 14→2 页、surgical-blades 15→2 页。
3. **全量补齐的合规路径只有一条**（可选）：`products.xml` 全量 PDP + PDP `category` 反查（大小写不敏感；Sutures 写作 `Sutures & surgical products`）。代价 ≈**66 分钟**（3,980 请求 @1 rps），且不提供 PLP 遍历证据。
4. **`complete` 需重新定义**：在合规前提下无法"到达末页"，故 `complete` 指"**合规可达集合已全部入库或合并**"，并另记 `compliant_coverage` 与 `total_published` 两个数；受分页约束时必须以 `pagination_disallowed` 出现在 `partial` 原因集合中。
5. **规格字段**维持机会性抽取，不承诺覆盖；报告中给出 `specifications_null_rate`。

> 已否决：直接查询 Algolia 索引（触及"不直连搜索后端"）；驱动 Algolia 组件 `refine()` 绕过导航（边界不清，暂不采用）。

## 3. 工作流与职责

```text
配置 → Orchestrator → Navigator → ProductRef 队列
                         ↓
                Classifier → Extractor → Validator → SQLite → CSV / RunReport
                                     ↑
                               Retry / Recovery
```

| 模块 | 输入 → 输出 | 关键行为 |
| --- | --- | --- |
| Orchestrator | `CrawlConfig` → `RunReport` | 生成 `run_id`，调度分类发现、枚举、抽取和导出，记录各阶段状态并协调恢复。 |
| Navigator | 公开 sitemap / 分类页 → `Category`、`ProductRef` | 使用 Playwright 枚举动态列表，在商品网格内采集商品卡，保留 `source_category`、页范围、位置和原始 URL。 |
| Classifier | HTTP 状态和页面证据 → `PageType` | 优先识别拒绝访问和挑战页面，再依据该页主结构判定列表或详情，证据不足记 `unknown`；启用可选 LLM 兜底时，仅对详情页 `unknown` 调用模型裁定（P5，见本节「可选 LLM 分类兜底」）。列表里的嵌套商品数据不能覆盖列表页判定。 |
| Extractor | `ProductRef` / HTML → `RawProduct` | `httpx` 获取 PDP，优先解析 JSON-LD，再解析已有 HTML。将仍需动态渲染的字段交给 Playwright，有界尝试并记录结果。 |
| Validator | `RawProduct` → `Product`、`Variant` 与校验结果 | 归一化价格、库存、分类和 URL，验证来源和必填字段。重复商品写为一条主记录，保留所有列表分类关联。 |
| Retry / Recovery | 错误或中断 → 重试、熔断、降级或恢复决定 | 统一管理指数退避与抖动、熔断状态机（含半开探测）、运行级降级阶梯、**人工**分类停止（与自动熔断区分：人工停止不被 half-open 探测恢复）和续跑。存储层原子提交商品、关联与处理状态。 |

以 Python、Playwright、`httpx`、HTML 解析库、Pydantic、SQLite、标准库 CSV 和 `pytest` 为工作栈。配置集中管理目标分类、请求预算、超时、重试次数、最大页数、数据库和导出目录。优先固定实际验证过的依赖组合，并在 README 给出 Chromium 安装步骤。

### 分类枚举与覆盖

1. 读取公开 sitemap 的分类条目，以目标 URL 选择两类任务。PLP 提供子分类线索时记录发现关系，保持目标父分类的列表语义。
2. 等待商品网格和可用的结果范围就绪，读取分页控件（如有）。站点明确显示空分类时记录零结果；加载超时和空白网格单独报告。过滤推广容器后收集商品卡，保留原始链接及去重前计数。
3. **禁止点击 Next**（P0 证伪：Next 导航到 `?page=N`，命中 robots）。枚举范围限定为**目标父分类第 1 页 + 各子分类第 1 页**（均无查询参数）；对每页读取公布总数（如有）、记录范围与集合，并记录"合规可达集合"规模。若启用全量补齐，则在同一次运行内追加 `products.xml` + PDP `category` 反查（见 P0 结论 3），并单独标注来源为 `sitemap_scan`。子分类需要第 2 页时**到此为止**，以 `pagination_disallowed` 记入 `partial` 原因并保留可用样例。
4. 对账时分别记录页面公布总数（如有）、实际访问范围、有效卡片出现次数、分类内唯一商品数、推广卡、重复链接、已确认的 canonical 合并、详情成功数和失败 URL。公布总数与实际覆盖有差异时要解释成因；同一商品跨两个分类归入各自列表，商品主表按全局 canonical 并集计数。
5. 历史 `92`、`56`、`148` 只用于提示漂移。覆盖依据改为两套数：**`compliant_coverage`**（合规可达集合内已入库/合并的唯一商品数 / 合规可达集合大小）与 **`total_published`**（站点公布总数，如有）。两者不一致时必须在报告中解释（P0 已确认 Gloves ≈39/92、Sutures ≈50/56）。站点未显示总数时，以可复核的页面集合与商品终态作为证据，并注明"未提供总数"。

### 抽取与可选 LLM 兜底

- 一级使用 PDP 的 `ProductGroup` 或 `Product`，处理 `hasVariant`、`offers`、图像和 `BreadcrumbList`。二级按字段检查已有 HTML 的标题、规格、变体表及包装文字。动态字段使用 Playwright 补齐，即使基础字段已经抽取成功。
- 推荐关系在两个分类都尝试。**P0 实测 ≈7–8 秒/PDP**（含滚动触发），全量 148 个约 18–20 分钟。默认只对**抽样或 Top-N** 补齐，其余记 `not_attempted` 并在报告注明原因（`budget` / `degraded`）；记录 `found`、`not_present`、`failed` 或 `not_attempted` 及尝试数、关系数与失败原因；检测到推荐区却抽到零条时抽样复核。范围外推荐只保留已观察到的链接，不递归抓取。
- 字段抽取仍以规则和 JSON-LD 为主；LLM 不参与字段值生成。可选 LLM 兜底仅用于页面类型判定，需求见 PRD FR-23 / AC-13，决策见 ADR-0020。

### 可选 LLM 分类兜底（P5，机动时间）

**定位**：只在**详情页规则分类返回 `UNKNOWN`** 时调用 LLM 裁定页面类型；默认 `llm.enabled: false`，主线验收与样例复跑不依赖密钥。LLM 不参与 URL 发现、导航、robots、分页、请求授权、熔断阈值或字段值生成。

**接入点**：`orchestrator._process_detail` 在 `extract.classify()` 返回 `UNKNOWN` 后调用；`CHALLENGE` / `BLOCKED` 永不调用。仅接受 `detail`；`listing` / `unknown` 保持原 `unexpected_page_type:unknown` 失败路径。抽取后仍走现有 `validate_product()`，LLM 不能绕过字段校验。**Shadow audit 是唯一例外**：只对规则已成功分类的首个详情页做评估，不改变 page_type、抽取或入库。

**双 provider**：OpenAI 主、DeepSeek 备，均走 OpenAI-compatible `POST /chat/completions`，复用 `httpx`，不新增依赖。密钥只从 `OPENAI_API_KEY` / `DEEPSEEK_API_KEY` 读取，不写入配置快照、日志、报告或样例。主 provider 401/403/400 → 本 run 禁用；429 → 按 `Retry-After` 冷却（≤60s）；5xx/timeout/connect → 连续 3 次失败本 run 禁用；两家都失败 → 保持 `UNKNOWN`，run 继续。

**输入/输出**：evidence 仅含 HTTP 状态、URL path、title、h1、去 `script/style` 后的可见文本（≤ `max_prompt_chars`，默认 6000 字符）；不传 header、cookie、query、整页 HTML。输出 `LlmVerdict`（`label ∈ {detail, listing, unknown}`、`confidence`、`evidence_quote`、`reason`），本地 Pydantic 校验；`evidence_quote` 必须能在输入中定位，`confidence < min_confidence`（默认 0.8）拒绝。JSON mode + `temperature: 0`；解析/校验失败最多 repair 1 次，仍失败切备。

**预算与降级**：`max_calls_per_run`（默认 20）、`max_total_seconds`（默认 60）、单次 `timeout_seconds`（默认 10）、`max_output_tokens`（默认 200）；降级级别 > `max_degradation_level`（默认 1）或 `max_calls_per_run` / `max_total_seconds` 任一剩余 ≤20% 时跳过。审计样本计入调用数与总时长；审计失败只记录，不触发 provider 禁用。LLM 调用只写 `run_events kind='llm'`，**不写 `request_attempts`**，保持 FR-22 / AC-12 的 HTTP 计数可复算；`run_report.json.llm` 从这些事件派生。

**Shadow audit**：规则成功分类为 `detail` / `listing` 后，在 D0 取第 1 个详情页，把同样 evidence 发给 LLM；独立 outcome 为 `audit_agree` / `audit_disagree` / `audit_invalid` / `audit_error` / `audit_skipped`，只有合法且达到阈值的 verdict 才产生 agree/disagree。审计不改变 page_type、抽取或入库；`audit_sample_per_run` 仅接受 0 或 1（默认 1，>1 拒绝或钳制），设 0 关闭。审计的 provider / repair / fallback HTTP 尝试计入 `max_calls_per_run` / `max_total_seconds`，但审计失败不触发 provider 禁用。用途是每轮最多 1 个逻辑审计样本，验证链路并积累规则/LLM 一致率。

**改动文件**：`config.py`（新增 `LlmProviderSettings`、扩展 `LlmSettings`、旧快照兼容）；`llm.py`（新增 evidence / provider / router / `should_consult_llm()` / `quote_is_grounded()`）；`orchestrator.py`（`_execute` 构建 router、`_process_detail` rescue、入库后 audit、`finally` 关闭）；`storage.py`（`llm_event_stats(run_id)`）；`cli.py`（`crawl/resume --llm`、`llm-check`）；`config/crawl.yaml`（扩展 `llm` 块，默认关闭）；`tests/test_llm.py`、`tests/test_llm_live.py`、`tests/fixtures/unknown_page.html`；README 与 ADR-0020 增补。

**测试**：离线 mock 覆盖默认关闭零调用与零 `llm` 事件、规则命中 / challenge / blocked 零调用、UNKNOWN + 合法 detail 恢复、合法 listing/unknown 不进入抽取、低置信度 / quote 不成立 / 非法 JSON 拒绝、primary 429 切备、两家失败保持 UNKNOWN、repair ≤1、预算 / 降级 / 20% 门禁、provider 401/403/400/429/连续失败状态机、审计失败不触发禁用、密钥不出现在快照 / 事件 / JSONL / 报告、旧快照可加载、`audit_sample_per_run > 1` 拒绝或钳制、注入指令页面仍只能输出 allowlisted label、`httpx.MockTransport` 请求形状。真实调用仅 `RUN_LLM_LIVE=1` 时执行；`llm-check` 作为可选 smoke。

## 4. 字段与输出契约

| PDF 字段 | 抽取与归一化 |
| --- | --- |
| 商品名 | `ProductGroup.name` 或 `Product.name`，用 PDP 主标题补齐。 |
| 品牌 / 制造商 | 优先保存其结构化字段，在页面有明确标注时补齐，避免从商品名猜测。 |
| SKU / 货号 | 区分组 SKU 和变体 SKU，全部按字符串保存。单商品可使用 `Product.sku`；缺失时记录对应行的缺失原因。 |
| 分类层级 | 用 PDP 分类或面包屑记录站点主路径，以 PLP 独立记录商品出现的目标分类。 |
| 商品 URL | 保存原始链接与 `canonical_url`。验证站内商品路径后采用有效 canonical，剔除已知追踪参数，保留会改变商品身份的参数。 |
| 公开价格 | 保存币种、精确金额及来源。有公开变体价格时汇总最低与最高价，展示 “As low as” 时只填已知下界。 |
| 单位 / 包装 | 保存页面包装字段或明确的名称证据，例如 `300/box`。保留原文并记录未解析项。 |
| 库存 | 从 `offers.availability` 或可见库存文本取值，归一为 `in_stock`、`out_of_stock` 或 `unknown`。变体和商品组分别记录。 |
| 描述 | 保存家族或单商品的 PDP 描述，清理多余标记，保留文本与换行信息。 |
| 规格 / 属性 | 从规格区、变体结构或与商品对应的内嵌属性提取键和值，保留原始标签与单位。 |
| 图片 URL | 组级、变体级分开保存，使用解析后的绝对 URL；只移除已确认不改变图片的参数。 |
| 替代商品 | 保存站点公开推荐中的替代或相关链接及来源标签，保留推荐区块的原始语义。 |

身份规则采用 `products.canonical_url` 唯一、`variants(product_id, variant_sku)` 唯一、`product_categories(product_id, category_id)` 唯一。每条商品交付记录至少有可验证的名称、canonical URL 和分类关联。缺少可选数据时用 SQL `NULL` 或 CSV 空值，集合经检查后无元素时用 `[]`；未处理或处理失败用审计状态表示，禁止用推测值填补。价格用 `Decimal` 解析，原型用整数最小货币单位与币种存入 SQLite，CSV 输出十进制定点字符串。

SQLite 保存 `categories`、`products`、`variants`、`product_categories` 及运行状态。多值属性、图片和推荐关系可在商品行中用校验过的 JSON 列保存。写入商品和子记录时一并提交，成功抓取到完整子集合时更新该集合；失败或未尝试的可选补齐保留此前观测并记当前状态。导出按当前运行选取记录和关联，并保留可选字段值的观测时间或状态。

默认样例文件如下。所有 CSV 以 UTF-8 输出，README 说明字段、连接键、币种、集合列和缺失语义。

| 文件 | 内容 |
| --- | --- |
| `data/output/products.csv` | 商品唯一行，包括商品字段、序列化的规格 / 图片 / 推荐集合及 `scraped_at`。 |
| `data/output/variants.csv` | 以 `product_id` 关联商品，保留 SKU、变体名称、价格、包装、库存和图像。 |
| `data/output/product_categories.csv` | `product_id`、分类 URL 与名称、分类层级，保留双分类归属。 |
| `data/output/run_report.json` | 运行状态、每类覆盖、字段覆盖、来源、失败及重试汇总。 |

## 5. 可靠性与全站扩展

| 议题 | 原型实现与生产演进 |
| --- | --- |
| 请求控制 | 统一检查计划访问的 URL。实际验证 Playwright 能拦截相关导航、重定向和数据请求，并使用受控传输测试核验禁止 URL 无网络发送记录。每次启动重新读取 robots，规则无法可靠确定时停止受影响路径。以每主机每秒 1 次主动抓取、单浏览器串行作为初始配置，记录浏览器子请求，按站点响应逐步降速。 |
| 重试与失败 | **可重试集**：408、425、**无 `Retry-After` 的 429**、500/502/503/504，以及**临时性**网络与握手失败（连接超时/重置、临时 DNS 失败、可重试的 TLS 握手失败）。**不重试**：证书校验失败、400/401/403/404/410/501/505、挑战页、robots 拒绝。**429 排他规则**：带 `Retry-After` → 记 `deferred`（`retry_at` 封顶至 `run_deadline`），**不走重试**、不计入熔断失败；无 `Retry-After` → 走统一退避重试。**参数**：最多 3 次尝试（首次 + 2 次重试）；`delay = min(8s, base × 2^(attempt−1) × U[0.75, 1.25])`，base = 1s。404 记 `gone`；403 或挑战页记 `blocked` 并**立即同时 open 分类与主机**。每次尝试记录序号、阶段、脱敏 URL、原因和终态（脱敏规则见 NFR-04）。 |
| 熔断与恢复探测 | 作用域为**主机**与**分类**两级，状态机 `closed → open → half-open → closed`；**主机门禁优先**（主机 open 时禁止任何分类发送与探测）。**触发**：分类连续失败 5 次、主机连续失败 10 次，或 403/挑战页立即 open。**计数单位 = 逻辑请求终态**：一次 URL 的全部重试完成后，失败计 1 次、成功清零；`gone`/400/401/**404**/410/robots 拒绝不计入也不清零。**open 期间不发送请求**，记 `circuit_open`，该分类按 `partial` 报告，运行继续其他分类。**冷却**：分类 5 分钟、主机 10 分钟；重复 open 翻倍、上限 30 分钟且**倍数 ≤16**（取先到），触顶后维持上限继续探测。**half-open**：单进程内互斥、**探测租约写入 checkpoint**、只放 **1 个探测且禁用重试**；**成功判据 = 完成一次有效往返且状态码 ∉ {403, 429, 5xx}、内容非挑战页** → `close` 并清零计数与冷却倍数；失败 → 重新 `open` 并翻倍冷却，**不再累加普通计数**。**嵌套作用域**：主机探测成功连带关闭因该主机 open 的分类；分类探测不关闭主机。`epoch` 随 checkpoint 持久化，旧代结果不回写。**挑战页判定**：403/429 且命中特征集（挑战路由或约定 body 特征）；无法判定时退化为"403/429 即阻断"。 |
| 运行级降级 | 四级阶梯 `D0 → D1 → D2 → D3`，由**唯一归约器**在每次事件后计算满足条件的**最高**目标级别（`D3 > D2 > D1`），允许跳级并记 `skipped_levels`。**度量**：`剩余预算` = (run_deadline − now) / 初始总预算；`完成率` = 已终结计划条目 / **初始计划条目**。**D0** 完整。**D1** 关闭富集：剩余预算 <50% **且** 完成率 <40%（纯资源条件，**不使用主机 open**）；停用动态补齐与推荐，记 `not_attempted`/`degraded`。**D2** 仅列表：详情失败率 ≥50% 且详情逻辑请求 ≥10（分母排除 400/401/404/410/robots；分子含重试耗尽/5xx/网络失败 + 403/挑战页；聚合键 = 主机；窗口 = 本轮累计），或详情作用域 open；字段标 `source=listing`。**D3** 最小收尾：全部剩余可执行工作均不可执行，或剩余预算 <20%；关闭 admission、有界等待在途、原子写 checkpoint。**回升规则（消除瞬时固化）**：**预算类**降级同一运行内不可回升（sticky）；**失败率/熔断类**在条件消失后可带滞回回升（连续 3 次评估不满足才回升）；`resume` 按当次预算与完成率重估。**仅列表 open 且详情可用时不降级**：保留详情路径，列表标 `partial`（`circuit_open`）。降级不得删除已成功记录。 |
| 断点恢复 | SQLite 同时保存业务数据和运行进度。分类翻页时先提交商品任务及当页状态；详情阶段在同一事务内提交商品、子记录及任务完成状态。续跑复用 `run_id` 与配置快照，从头重走需要恢复的 PLP，跳过已保存的详情任务。 |
| 幂等与去重 | 稳定键和 `UPSERT` 保证重复运行不增重复行。在固定夹具上比较归一化业务字段与子集合。线上价格、库存或分类变化单独记录；截断与失败不触发全局删除。 |
| 日志与数据质量 | 日志分四层并明确权威性（详见下方「日志与可观测性（设计）」）：`request_attempts`（每次尝试）、`run_events`（阶段与状态变迁）、`run_report.json`（对外汇总）、控制台/文本（辅助、非权威）。报告以尝试数和有效行数明确计算分母，跟踪覆盖率、重复率、变体数、字段缺失率、推荐采集状态、HTTP 错误与实际请求控制结果。跨运行对比突变时保留例子和可复核 URL。 |
| 配置和密钥 | 默认运行无需密钥。可选 LLM 兜底（FR-23）只从 `OPENAI_API_KEY` / `DEEPSEEK_API_KEY` 读取，不写入配置快照、日志、报告、夹具或样例；evidence 只发公开页面可见文本片段，不含 header、Cookie、query 或整页 HTML。LLM 失败回退到原确定性路径，不阻断运行。 |
| 部署路径 | README 说明从本地 CLI 迁移到带 Chromium 的定时容器任务。先维持按主机限流，再拆分发现、富集和导出；较大运行可迁移到持久队列、共享存储和集中监控。 |

### 失败兜底顺序（单一策略来源）

三层机制解决不同尺度的问题，按下列顺序生效，**数值以 PRD FR-15 / FR-20 / FR-21 为规范源**，本节只定结构与顺序：

1. **重试（单次请求内）**：仅对可重试集生效；最多 3 次尝试；`delay = min(8s, base × 2^(attempt−1) × U[0.75, 1.25])`；超上限或不可重试错误立即进入下一层。
2. **熔断（单作用域内）**：以**逻辑请求终态**计数；分类 5 次 / 主机 10 次连续失败，或 403/挑战页立即 open；open 期间不发送；half-open 单探测（禁重试）。
3. **降级（整轮运行内）**：由**唯一归约器**按预算与运行级聚合失败决定，**不由单次请求失败直接触发**；预算类降级 sticky、失败率/熔断类可带滞回回升；允许跳级并记 `skipped_levels`。

**回填（避免临时故障造成永久 partial）**：作用域从 `open` 恢复到 `close` 后，把该作用域内终态为 `circuit_open` 与 `deferred` 的 URL **重新入队**；回填受四项约束——剩余预算、当前降级级别（仅 D0/D1 允许回填）、单轮回填上限（默认 50 条）、同一 `item_id` 本轮最多回填 2 次（超出记 `failed` 并停止，避免无界循环）。**回填优先于同层新发现队列**（先补已知缺口再扩展）。回填请求按正常规则计数与重试；D2/D3 下不回填，但记 `pending_backfill` 与其 `retry_at`。**暂停态**（主机 open）同样受 `run_deadline` 硬约束，探测请求计入单请求时限，暂停不延长截止。

**时间预算与收尾**：`run_deadline` 以**进程内单调时钟**确定；持久化时间字段（`open_until`、`retry_at`）用 **UTC wall-clock**，`resume` 时换算比较。每个逻辑请求有总时限（连接 + 读取 + 全部重试与退避）；每次退避与熔断等待前检查截止时间。D3 先**关闭 admission**（不再接受新任务）→ 传播取消 → 有界等待在途（≤ 单请求时限，且不超过硬截止）→ 在**单一 SQLite 事务**中提交熔断状态、`epoch`、manifest 索引与 `pending_backfill` 队列，再由该事务快照导出 manifest 文件（临时文件 + `fsync` + 重命名）。manifest 覆盖全部计划项：`item_id`、**`target_ref`**（不含秘密的 opaque 句柄，可确定性重建原始 URL）、脱敏 URL、`status`、`reasons[]`、尝试数、`retry_at`、`source`、降级级别。**人工分类停止写入 checkpoint 并跨 `resume` 持久，仅可人工解除**（区别于自动熔断）。

**跨运行恢复**：checkpoint 持久化各作用域的 `open_until`（wall-clock）、连续失败计数、冷却倍数、`epoch`、探测租约、最近降级级别与原因。**新 `run_id` 重置**：熔断状态、计数、冷却倍数、`epoch`、降级级别。**跨运行保留**：`pending_backfill` 队列（`item_id`、`target_ref`、`attempts`、`retry_at`），由下一次运行消费（`item_id` 去重、继承原 `attempts`），不随新 `run_id` 清空。`resume` 时**熔断冷却延续**（不重置计数），**降级级别按归约器重估**（sticky 下限仅约束预算类）。原型为**单进程单调度器**；跨进程并发与分布式一致性不在原型范围。

**不变式（任何一层都适用）**

- **不删除**：已成功入库的商品、变体与分类关联不因失败、熔断或降级被删除；
- **不伪造**：失败或未尝试的字段保留先前观测值及其时间，当前状态另记，不用推测值填补；
- **可解释**：每个失败的 URL 都有可解释终态（`gone` / `blocked` / `circuit_open` / `deferred` / `failed`），分类完成度按证据标 `complete` 或 `partial`，`partial` 允许**多个原因并存**并分别计数；
- **可恢复**：任何时刻中断后，`resume` 复用 `run_id` 与配置快照继续，不重做已提交任务；
- **不泄露**：所有日志、checkpoint、报告与探测记录中的 URL 按 NFR-04 脱敏，不写请求/响应头与完整页面。

**P3 最小可行子集（排期兜底）**：若 P3 的 4 小时不足，先交付**主机级熔断 + D1/D3 两级**（探测复用既有重试路径的禁用重试分支），把分类级熔断与 D2 移入机动 4 小时。**里程碑完成 ≠ 发布验收通过**：任何被省略的能力都必须使**发布门禁（AC 全集）保持失败**，并在报告与 README 标注"部分实现"，不得声称完整。

### 日志与可观测性（设计）

**分层与权威性**：日志有四个观测面，前三者同库、可与业务数据直接对账。

| 层 | 载体 | 内容 | 权威性 |
| --- | --- | --- | --- |
| L1 请求尝试 | `request_attempts` 表 | 每次 HTTP 尝试一行：`run_id`、`item_id`、`category_id`、`phase`、`url_scrubbed`、`attempt`、`status_code`、`outcome`、`reason`、`delay_ms`、**`duration_ms`**、`created_at` | 权威 |
| L2 运行事件 | `run_events` 表 | 阶段与状态变迁：`kind`（`phase` / `circuit` / `degradation` / `backfill` / `llm`）、`category_id`、`scope`、`url_scrubbed`、`status`、`reason`、`payload_json`、`created_at` | 权威 |
| L3 运行报告 | `run_report.json` | 对外汇总：覆盖、字段质量、HTTP、熔断、降级、robots、原因集合、回填、全站计划、局限 | 权威（交付物） |
| L4 控制台/文本 | stdout JSON（`cli._print`）；可选 JSONL tee 到 `runs/<run>/logs/crawl.log` | 人读与外部采集 | **辅助，非权威** |

**字段与枚举**

- `request_attempts.outcome`：`success`、`retry`、`backoff`、`deferred`、`robots_denied`、`circuit_open`、`blocked`、`gone`、`failed`、`skipped`。
- `phase`：`discovery`、`listing`、`detail`、`enrichment`、`export`。
- `duration_ms` = 该次**逻辑请求**的实际耗时（含其重试与退避）；`delay_ms` 只记退避等待时长。两者不得混用。
- `payload_json` 仅存结构化小对象：单条 ≤4 KB、键名小写、不得放页面正文。

**级别映射（默认 `info`）**

| 级别 | 触发 | 说明 |
| --- | --- | --- |
| `error` | 逻辑请求终态为 `failed` / `blocked` / `gone`，或运行中止 | 必带 `reason` 与终态 |
| `warn` | `retry`、`backoff`、`circuit_open`、`deferred`、降级切换 | 用于定位劣化趋势 |
| `info` | `success` 终态、阶段边界、运行开始与结束 | 默认级别 |
| `debug` | 单次尝试的中间细节 | 默认关闭，经配置开启 |

**脱敏（与 NFR-04 同一实现点）**：所有层只记录 `scrub_url(url)` 的结果（`scheme + host + path`，敏感 query 参数替换为 `***`）；不记录请求/响应头、Cookie、body 或整页 HTML；异常只记类型 + 错误码 + 截断原因（≤200 字符）。

**查询接口**

- SQL：按 `run_id` + `phase` 统计 outcome；按 `outcome` 聚合失败原因 Top-N；按 `created_at` 从 `run_events` 拉熔断/降级时间线。
- CLI：**现有**子命令为 `crawl` / `resume` / `export` / `plan`，`crawl` 结束时输出运行摘要（含 `run_id`、状态、商品/变体数与产物路径）。**待实现**：`report --run-id`（摘要）与 `logs --run-id [--phase] [--outcome]`（只读 JSONL 查询）。

**保留、轮转与上限**

- 日志与业务数据同库，按 `run_id` 保留；配置 `retention_days`（默认 30；原型可不启用但须写明）。
- 单 run 的 `request_attempts` 行数上限 `max_attempt_rows_per_run`（默认 200000）；超出后采样并在报告置 `truncated` 标记，防止日志膨胀拖垮磁盘。
- 若启用文本日志：JSONL，按大小轮转（10 MB × 5 份），仅作辅助。

**文本日志语义（消除歧义）**：`runs/<run>/logs/crawl.log` 定义为**控制台捕获**（stdout/stderr 的 tee），**非权威、允许为空或缺失**；权威记录始终在 `runs/<run>/safco.db`。README 须写明，避免把报告片段误当日志。

**可诊断性判据（对应 AC-12）**

1. 任一失败 URL 可在一次查询中取到 `phase / attempt / outcome / reason / status_code / duration_ms`；
2. 熔断与降级可在 `run_events` 中按时间重建（含 `scope` 与 `status`）；
3. 报告中的 HTTP 与错误计数可由 `request_attempts` 复算并保持一致。

**与本设计的实施差距（待补，不得在报告中声称已完成）**：当前代码未使用标准库 `logging`（无级别过滤与文件输出）；`request_attempts` 尚无 `duration_ms`；CLI 尚无 `logs` / `report` 子命令；`runs/*/logs/crawl.log` 系外部重定向产生（内容为 JSON 摘要或空文件）。补齐后需同步更新 README 的日志说明。

全站证明采用同一发现与调度路径。对 sitemap 发现的分类生成可检查的任务计划，使用两类实测的页数、页面耗时、唯一商品 / 分类关联比例、限流和重试估算，分别报告列表、HTTP 详情和浏览器补齐的运行时间与成本。尚未测得的参数给区间及假设。测试配置还能通过同一入口加入一条额外分类夹具。README 说明增量刷新、重放和按分类重试如何接入。

## 6. 排期与验收

| 阶段 | 小时 | 完成条件 |
| --- | ---: | --- |
| P0 · 复核站点与确定基线 | 2 | **已完成**（证据见 §2 与 [`p0_check.md`](p0_check.md)）：发现 173/3,980、两分类 92/56、推广卡、PDP/变体/推荐耗时、robots。**确认 Next 翻页违规且无合规替代**，据此限定枚举范围并重定义 `complete`。 |
| P1 · 跑通最小闭环 | 4 | CLI 对每类至少一页跑通发现、分类、详情、校验、入库及导出，并通过离线闭环验收。 |
| P2 · 合规枚举与变体 | 5 | 完成双分类**合规枚举**（父分类 + 子分类第 1 页；**禁用 Next**）与推广卡剔除，保留 `compliant_coverage` / `total_published` 对账。覆盖变体、包装和其他 PDF 字段。 |
| P3 · 恢复、数据质量与动态补齐 | 4 | 断点恢复、请求控制、并集对账、重复运行、**熔断状态机与 D1–D3 降级**通过离线验收（含 `open` 期间零发送、half-open 单探测、`open→close` 回填、checkpoint 原子写与续跑冷却延续）。若 4 小时内不足，按 §5「P3 最小可行子集」降级交付并在报告中标注。双分类完成规格与推荐抽样和有界补齐。 |
| P4 · 样例运行与交付 | 5 | 按 README 在干净环境执行，生成双分类样例和报告，逐项核对交付和完整变更。 |
| 机动 | 4 | 优先处理站点变化、重跑和交付修正。主线验收完成后，在本机动内按「可选 LLM 分类兜底」实施 P5；未完成不影响主线验收。 |
| **总计** | **24** | 20 小时计划工作加 4 小时机动。 |

### P5 排期（占用机动 4 小时，不改变 24 小时总量）

| 任务 | 小时 | 完成条件 |
| --- | ---: | --- |
| 配置与兼容 | 0.5 | `LlmSettings` / `LlmProviderSettings`、旧快照加载、`llm.enabled` 默认 false。 |
| Provider 与校验 | 1.0 | `llm.py`：OpenAI-compatible 双 provider、JSON mode、Pydantic 校验、quote grounding、连续失败禁用。 |
| 编排接入与审计 | 1.0 | `UNKNOWN` rescue、shadow audit、`run_events kind='llm'`、`finally` 关闭。 |
| 报告与 CLI | 0.5 | `llm_event_stats`、`run_report.json.llm`、`--llm`、`llm-check`。 |
| 离线测试与文档 | 1.0 | `tests/test_llm.py`、fixture、可选 live smoke、README / ADR 更新。 |
| **合计** | **≤4** | 占用机动时间；未完成时 AC-13 记 `not_applicable`，不影响 AC-01～AC-12。 |

### 验收证据

| 检查 | 通过条件 |
| --- | --- |
| 运行闭环 | 从干净环境按 README 安装并启动，两个分类各有可核对的真实商品、分类关联、运行报告与可打开的 CSV。抽样从列表页追到详情、SQLite、导出。 |
| 分页与覆盖 | 每类记录**合规可达集合**与 `total_published`；所有有效商品引用都有可解释的终态。**`complete` = 合规可达集合已全部入库或合并且差异已解释**（不再要求"到达末页"）；受分页约束时 `pagination_disallowed` 必须出现在 `partial` 原因集合中。推广卡没有进入导出。 |
| 字段与变体 | 商品必填列完整，公开价格可解析，变体 SKU 可回溯原页。对人工挑选的多变体样本核对可见 SKU 集合、包装和价格。12 个字段均在输出结构或关联记录中体现，抽样比较有来源值与输出，并统计缺失原因。 |
| 数据一致性与恢复 | 固定夹具下重复运行，业务行、分类关联和变体一致。模拟中断后恢复，同一运行的最终结果与无中断运行一致。检查唯一约束和外键，并将导出与当前运行的 SQLite 查询结果对照。 |
| 请求与故障 | 验证 robots 禁止的 URL 不到达实际发送边界，覆盖分页和重定向场景；夹具覆盖超时后恢复、429、提前终止和推广卡。夹具另需覆盖：连续失败触发 `open`、`open` 期间发送计数为 0、half-open 单探测（禁重试）成功与失败、`open→close` 后的**回填**、D1/D2/D3 各自触发与跳级记录、D3 的 admission 关闭与原子 checkpoint、以及 `resume` 后熔断冷却延续与降级级别重估。保留真实运行的允许、拦截和错误汇总。 |
| LLM 兜底（可选） | **仅在 `llm.enabled: true` 时验收；默认关闭记 `not_applicable`，不影响 AC-01～AC-12。** 默认关闭时 LLM 调用数与 `run_events kind='llm'` 均为 0；UNKNOWN + 合法 detail verdict 进入抽取；合法 listing/unknown 不进入抽取；CHALLENGE / BLOCKED / robots 拒绝时 LLM 调用数为 0；主 provider 失败切备，两家失败保持 UNKNOWN 且 run 正常结束；低置信度 / quote 不成立 / 非法 JSON 被拒绝；shadow audit 只记录一致率、不改变 page_type 或已入库商品；审计失败态（`audit_invalid` / `audit_error` / `audit_skipped`）可区分且不触发 provider 禁用；密钥不出现在快照、`run_events`、JSONL 与报告；`request_attempts` HTTP 计数不变；`llm-check` 有 key 返回合法 verdict、无 key 返回 2。 |
| 交付审查 | Git 仓库包含全部运行代码与配置样例；README 覆盖下列九点；样例文件和报告均可解析，报告能解释双分类的完成度及局限。 |

实施时先记录现有行为或空仓起点，对准目标行为建立失败验收，再运行对应回归和完整变更审查。离线用受控夹具验分页、字段与恢复，线上运行验真实站点覆盖；报告分别记录两类结果。

### 计划中的复现命令

```powershell
python -m pip install -e '.[dev]'
python -m playwright install chromium
python -m pytest -q
python -m safco_agent crawl --config config/crawl.yaml
python -m safco_agent resume --run-id RUN_ID
python -m safco_agent export --run-id RUN_ID
```

`RUN_ID` 由抓取命令输出。`crawl` 默认产出报告和样例，`export` 用于同一运行的重新导出，`resume` 用于被中断的运行。

可选 LLM 兜底（默认关闭；P5 完成后可用）：

```powershell
$env:OPENAI_API_KEY = "..."
$env:DEEPSEEK_API_KEY = "..."
python -m safco_agent llm-check --config config/crawl.yaml --fixture tests/fixtures/pdp_simple.html
python -m safco_agent crawl --config config/crawl.yaml --llm --max-items 4
```

### 英文 README 检查项

1. Architecture overview
2. Why this approach
3. Agent responsibilities
4. Setup and execution
5. Sample output schema
6. Current limitations
7. Failure handling
8. Scaling to full-site crawling
9. Data quality monitoring
