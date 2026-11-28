# PRD · Safco Dental 产品目录 Agent 原型

**版本** v1.8（2026-11-28）　**状态** 规划与验收基线

**依据** [题目 PDF](Take%20Home%20Test%20for%20AI%20team%20(final).pdf) · [实施计划](plan.md) · [架构决策](ADR.md) · [P0 实测报告](p0_check.md)

v1.8 新增可选 LLM 分类兜底（FR-23 / ADR-0020 / AC-13），默认关闭；只在详情页规则分类返回 `unknown` 时调用，OpenAI 主、DeepSeek 备。默认验收 AC-01～AC-12 不依赖 LLM，启用后才适用 AC-13。v1.7 按 P0 实测调整：**禁止翻页**（Next 导航到 `?page=N`，命中 robots），改为"父分类 + 子分类第 1 页"的合规枚举；`complete` 改为"合规可达集合已全部入库"，新增 `compliant_coverage` 与 `pagination_disallowed`；推广卡以 JSON-LD `#itemlist` 为权威集；推荐补齐改为抽样/Top-N（实测 ≈7–8 秒/PDP）；规格确认无规格块、按机会性抽取。v1.6 及更早口径在未受影响处保留。

## 1. 目标与交付范围

为 Frontier Dental 评审提供可重复运行的目录采集原型。评审可从干净环境按英文 README 运行，打开 CSV，查看每个分类的覆盖报告，并将样例商品及变体追溯到原始页面与 SQLite。

本次运行处理题目指定的两个分类。

- [Dental Exam Gloves](https://www.safcodental.com/catalog/gloves)
- [Sutures & Surgical Products](https://www.safcodental.com/catalog/sutures-surgical-products)

| 交付物（PDF 第 5–6 页） | 本计划的验收证据 |
| --- | --- |
| A · 源码 | Git 仓库包含运行代码、配置样例、离线夹具及测试。评审可安装并启动默认流程。 |
| B · 英文 README | 覆盖架构、方案取舍、Agent 职责、安装执行、样例结构、局限、失败处理、生产全站扩展和数据质量监控。 |
| C · 双分类真实样例 | 同一次运行生成 `data/output/products.csv`、`variants.csv`、`product_categories.csv` 和 `run_report.json`。每类至少有一条可核对的商品关联，至少有一组可回溯的真实变体。题目允许输出文件或数据库转储，本计划采用 CSV 样例和可复现的 SQLite 入库流程。 |

时间上限 24 小时。交付范围包含全站扩展证明、部署路径和价格库存的观测时间。JSON、Excel、随仓库提交的 SQLite 转储、容器镜像和 LLM 兜底都在主线验收后按机动时间选做。LLM 兜底按 FR-23 / ADR-0020 实现，默认关闭；默认验收（AC-01～AC-12）不依赖 LLM，启用后才适用 AC-13。

## 2. 功能需求

FR-23 为可选增强（默认关闭，启用后才适用 AC-13）；FR-16 的「默认无 LLM、无密钥」约束仍属默认交付。其余条目用于默认交付。部署与运行约束见 §5。

| ID | 需求与可观察行为 |
| --- | --- |
| FR-01 | 配置管理目标分类、请求预算、超时、重试、最大页数、数据库和导出目录。每次开始生成 `run_id` 并保存有效配置。续跑复用同一运行及其配置快照。 |
| FR-02 | 通过公开 sitemap 发现分类，以 URL 匹配两个目标。记录发现数、目标匹配和可获得的子分类线索，保留目标父分类的列表范围。 |
| FR-03 | **合规枚举**：只访问无查询参数的分类与子分类**第 1 页**；**禁止点击 Next**（P0 证伪：Next 是导航到 `?page=N`，命中 robots `Disallow: /*?page=`）。每页读取公布总数（如有）与商品集合，记录"合规可达集合"；空分类与网格未加载分别记录。可选的全量补齐走 `products.xml` + PDP `category` 反查（来源标 `sitemap_scan`）。子分类需第 2 页时以 `pagination_disallowed` 记入 `partial`。 |
| FR-04 | **以服务端 JSON-LD `#itemlist` 为权威商品集**（P0 实测恰 12 条且不含推广卡），DOM 锚点仅作渲染核对（P0 实测 13 = 12 + `/product/clearance-item`）。保留原始 URL、页范围、位置及去重前计数，分别计数推广卡、无效链接和重复商品引用。 |
| FR-05 | 页面分类依据 HTTP 状态和主结构，区分列表、详情、拒绝访问和未知。挑战页优先识别；列表内嵌商品数据不改变页面类型。 |
| FR-06 | 按字段依次使用详情结构化数据、已有 HTML 和按预算补齐的动态内容，记录来源与缺失原因。**P0 实测：推荐区两分类均 `found`（13 条链接，≈7–8 秒/PDP）；规格块不存在（`<table>`=0、规格文案=0）**。推荐默认只对抽样/Top-N 补齐，其余记 `not_attempted`（原因 `budget`/`degraded`）；只保留已观察到的链接和来源，不递归。 |
| FR-07 | 商品组与变体分别记录。多变体条目保留可核对的变体 SKU、包装、公开价格和库存。单商品可使用 `Product.sku`。 |
| FR-08 | 归一化 URL、分类、包装、价格、库存和图片，并保留可回溯的原始证据。字段和缺失约定见 §3。 |
| FR-09 | 校验名称、商品 URL 和分类关联。跨分类同一商品合并为一条主记录，保留各列表归属。校验失败与 canonical 合并在报告中有记录。 |
| FR-10 | SQLite 支持查询商品、变体、分类及运行进度。业务记录、关系和任务终态一致提交。完整观测可更新相应子集合；失败或未尝试的补齐在已有历史值时保留该值及其原观测时间。 |
| FR-11 | 默认导出 3 个 UTF-8 CSV 和运行报告，按 `run_id` 查询与重导。后续运行的数据更新不得改写先前已完成运行的导出内容。文本在 CSV 中避免被表格工具当成公式执行，数据库可查原值。 |
| FR-12 | 按分类报告**合规可达覆盖**（`compliant_coverage`）、`total_published`、去重、合并和详情处理结果，按 §4 判定 `complete` 或 `partial`；受分页约束时 `pagination_disallowed` 必须在 `partial` 原因集合中。 |
| FR-13 | 支持中断后以同一 `run_id` 继续。在固定输入下，重试和重复运行不产生重复业务记录；中断、截断及失败不触发全局删除。 |
| FR-14 | 按本次 robots 规则检查访问，覆盖导航、重定向与站点自身发出的数据请求；**分页请求（`?page=` / `?p=`）被永久禁用**，须在发送边界断言其发送计数为 0。规则不明或请求无法可靠检查时停止受影响路径并记录原因。 |
| FR-15 | 重试只对**可重试集**生效：408、425、**无 `Retry-After` 的 429**、500/502/503/504，以及**临时性**网络与握手失败（连接超时/重置、临时 DNS 失败、可重试的 TLS 握手失败）。**不重试**：证书校验失败、400/401/403/404/410/501/505、挑战页与 robots 拒绝。**429 排他规则**：带 `Retry-After` → 直接记 `deferred`（`retry_at` = 该值，封顶至 `run_deadline`），**不再走重试**、不计入熔断失败；无 `Retry-After` → 走统一退避重试。**参数**：最多 3 次尝试（首次 + 2 次重试）；`delay = min(8s, base × 2^(attempt−1) × U[0.75, 1.25])`，base = 1s。404 标为 `gone`；403 或挑战页标为 `blocked` 并**立即同时 open 分类与主机**。每次尝试记录序号、阶段、脱敏 URL、原因和终态。 |
| FR-16 | 核心流程默认无 LLM、无密钥。若增加兜底，限定一个场景，用固定输入和模拟响应验证结构化输出及校验；真实调用可选。导航和请求授权保持确定性。可选兜底的具体实现与验收见 FR-23 / AC-13（默认关闭）；shadow audit 是单一场景内唯一例外，仅评估、不改变行为。 |
| FR-17 | 结构化日志可按 `run_id`、分类、阶段、URL、耗时和结果追踪。报告定义指标分母并区分新观测与沿用历史值。 |
| FR-18 | CLI 提供 `crawl --config`、`resume --run-id` 和 `export --run-id`。`crawl` 默认生成样例与报告。README 提供安装、离线测试及真实复跑命令。 |
| FR-19 | 对 sitemap 发现结果生成可查看的全站分类任务计划。通过同一配置入口加入一条额外分类夹具并进入同一调度路径。README 说明增量刷新、重放和按分类重试如何接入。 |
| FR-20 | **计数式熔断与恢复探测**。作用域为主机与分类两级，状态 `closed / open / half-open`；**主机门禁优先**（主机 `open` 时禁止任何分类发送与探测）。**计数单位 = 逻辑请求终态**：一次 URL 的全部重试完成后，失败计 1 次、成功清零；**不计入也不清零**：`gone`/400/401/404/410/robots 拒绝。分类连续失败 5 次、主机连续失败 10 次，或 403/挑战页时**立即同时 open 分类与主机**。`open` 期间**不发送**并记 `circuit_open`，该分类按 `partial` 报告，运行继续其他分类。**冷却** 5 分钟（分类）/ 10 分钟（主机），重复 `open` 翻倍、**上限 30 分钟且倍数 ≤16（取先到）**；触顶后维持上限继续探测，不转人工。**half-open**：单进程内互斥（探测租约写入 checkpoint）、只放 **1 个探测且禁用重试**；**成功判据 = 完成一次有效往返且状态码 ∉ {403, 429, 5xx}、内容非挑战页**（4xx 非阻断状态视为链路恢复，与普通请求 `gone` 不清零不矛盾：普通请求不改变计数，探测是熔断器发起的健康检查）→ `close` 并清零计数与冷却倍数；失败 → 重新 `open` 并翻倍冷却，**不累加普通计数**。**嵌套作用域**：主机 `half-open` 成功 → 主机 `close`，并连带关闭因该主机 `open` 而打开的分类；分类探测只能关闭自身，不能关闭主机。请求带单调 `epoch`（随 checkpoint 持久化），旧代结果不回写。阈值与冷却可配置并随配置快照固化。**挑战页判定**：HTTP 403/429 且响应命中特征集（重定向至挑战路由、或 body 含约定特征串）；无法判定时退化为"403/429 即视为阻断"，特征集列入夹具。 |
| FR-21 | **运行级降级阶梯**。`D0` 完整 → `D1` 关闭富集 → `D2` 仅列表 → `D3` 最小收尾。**度量定义**：`剩余预算` = (run_deadline − now) / 初始总预算（wall-clock，见 NFR-02）；`完成率` = 已完成终态的计划条目数 / **初始计划条目数**（后加发现的 URL 另计，不改变分母）。**进入条件**：`D1` = 剩余预算 <50% **且** 完成率 <40%（**仅资源类，不使用主机 open**）；`D2` = 详情失败率 ≥50% 且详情逻辑请求 ≥10（**分母** = 本轮已终结的详情逻辑请求，排除 400/401/404/410/robots；**分子** = 重试耗尽/5xx/网络失败 + 403/挑战页；**聚合键** = 主机，单主机站点即全局；窗口 = 本轮累计），或详情作用域 `open`；`D3` = 全部剩余可执行工作均不可执行，或剩余预算 <20%。由**唯一归约器**在每次事件后取满足条件的最高级别（`D3 > D2 > D1`），允许跳级并记 `skipped_levels`。**回升规则（消除瞬时固化）**：**预算类**降级在同一运行内不可回升（sticky）；**失败率/熔断类**降级在触发条件消失后可按归约器回升（带滞回：需连续 3 次评估均不满足）；`resume` 时按当次预算与完成率**重估**（sticky 下限仅约束预算类）。**主机 `open` 进入暂停态**（写 checkpoint、发送计数 0），探测成功后按重估级别恢复。**仅列表作用域 `open` 且详情可用时不降级**：保留详情路径，列表部分标 `partial`（`circuit_open`）。降级不得删除已成功记录。 |
| FR-22 | **日志与可观测性**。日志分四层并明确权威性：① `request_attempts`（每次尝试：`run_id`/`item_id`/`category_id`/`phase`/`url_scrubbed`/`attempt`/`status_code`/`outcome`/`reason`/`delay_ms`/**`duration_ms`**/`created_at`）；② `run_events`（`kind`/`category_id`/`scope`/`url_scrubbed`/`status`/`reason`/`payload_json`）；③ `run_report.json`（对外汇总）；④ 控制台/文本（**辅助、非权威**）。`outcome` 与 `phase` 使用固定枚举；`duration_ms` = 逻辑请求实际耗时（含重试与退避），与 `delay_ms`（仅退避）不得混用。级别 `error`/`warn`/`info`/`debug`，默认 `info`。统一脱敏（仅 `scheme+host+path`，敏感 query 替换，不记头/Cookie/body）。提供按 `run_id`+`phase` 的 SQL 查询，并**新增**只读子命令 **`logs --run-id [--phase] [--outcome]`**（JSONL 输出）与 **`report --run-id`**（摘要）。保留与上限：`retention_days`（默认 30）、`max_attempt_rows_per_run`（默认 200000，超出采样并置 `truncated`）；若启用文本日志则为 JSONL 按 10 MB × 5 轮转，且 **`runs/<run>/logs/crawl.log` 明确为控制台捕获、非权威、可为空或缺失**（权威记录在 `runs/<run>/safco.db`），README 须写明。 |
| FR-23 | **可选 LLM 分类兜底（默认关闭）**。用于恢复判定的 LLM 调用仅在详情页规则分类返回 `unknown` 时发生；`challenge` / `blocked` 永不调用。**shadow audit 是唯一显式例外**：只对规则已成功分类的首个详情页，每轮最多 1 个逻辑审计样本，仅记录一致率，不改变 page_type、抽取或入库。OpenAI 主、DeepSeek 备，均走 OpenAI-compatible Chat Completions；密钥只从 `OPENAI_API_KEY` / `DEEPSEEK_API_KEY` 读取。输入仅限 HTTP 状态、URL path、title、h1 和去脚本后的可见文本（≤ `max_prompt_chars`，默认 6000 字符），不传 header、Cookie、query 或整页 HTML；输出必须通过 Pydantic 校验（`label` / `confidence` / `evidence_quote` / `reason`，`label ∈ {detail, listing, unknown}`），`evidence_quote` 必须能在输入中定位，`confidence` ≥ `min_confidence`（默认 0.8）。仅接受 `detail`；合法但为 `listing` / `unknown` 的输出同样不进入抽取，保持原 `unexpected_page_type:unknown` 失败路径。主 provider 401/403/400 → 本 run 禁用；429 → 按 `Retry-After` 冷却（≤60s）；5xx/timeout/connect → 连续 3 次失败本 run 禁用；解析/校验失败最多 repair 1 次，仍失败切备；rescue 的连续无效输出计入 provider 失败计数，audit 的无效输出不计入、不触发 provider 禁用。调用上限 `max_calls_per_run`（默认 20）、`max_total_seconds`（默认 60）、单次 `timeout_seconds`（默认 10）、`max_output_tokens`（默认 200）；降级级别 > `max_degradation_level`（默认 1）或 `max_calls_per_run` / `max_total_seconds` 任一剩余 ≤20% 时跳过。审计样本计入调用数与总时长；审计事件使用 `audit_agree` / `audit_disagree` / `audit_invalid` / `audit_error` / `audit_skipped`。LLM 调用只写 `run_events kind='llm'`，不写 `request_attempts`；`run_report.json` 的 `llm` 汇总只从这些事件派生。`audit_sample_per_run` 仅接受 0 或 1，>1 拒绝或钳制到 1。 |

## 3. 数据与导出契约（PDF 第 2–3 页）

| # | 字段 | 要求与缺失处理 |
| --- | --- | --- |
| 1 | 商品名称 | 详情结构化名称或页面主标题，交付必填。 |
| 2 | 品牌 / 制造商 | 使用结构化数据或明确标注，缺失留空。 |
| 3 | SKU / 货号 | 组级与变体级分列，按字符串保留。商品组 SKU 可缺失；可交付的变体行须有可验证 SKU，无法识别的变体在报告中说明。 |
| 4 | 分类层级 | PDP 分类或面包屑保留站点主路径。以 PLP 独立记录本次所属目标分类，导出商品须有可追溯的列表关联。 |
| 5 | 商品 URL | 保存原始链接与已验证的 canonical URL，保留影响身份的公开参数。 |
| 6 | 公开价格 | 带币种和来源，精确解析。可验证的变体价格用于汇总；只有 “As low as” 时仅保留已知下界。 |
| 7 | 单位 / 包装 | 保存有证据的值及原文，如 `300/box`。无法解析时记录原因。 |
| 8 | 库存 | 分别保留商品组与变体的 `in_stock`、`out_of_stock` 或 `unknown`。 |
| 9 | 描述 | 保留正文和有意义的换行，缺失留空。 |
| 10 | 规格 / 属性 | 保留已观察到的键值、标签和单位。确认无数据时导出空集合。 |
| 11 | 图片 URL | 组级、变体级分开保存为绝对 URL。仅移除确认不改变图片的参数。 |
| 12 | 替代商品 | 保留公开链接及来源标签。推荐采集记录 `found`、`not_present`、`failed` 或 `not_attempted`。 |

`products.csv` 每商品一行，保留主分类路径、集合字段及 `scraped_at`。`variants.csv` 和 `product_categories.csv` 用 `product_id` 连接商品，后者保留目标分类的 URL、名称和层级。用定点十进制表示导出价格，并保留币种。可选标量缺失用空值，已确认为空的集合用 `[]`。失败、未尝试和沿用旧值分别通过状态及观测时间解释。README 说明字段、连接键、来源和 CSV 读取约定。

## 4. 覆盖对账与完成状态

| 指标 | 报告口径 |
| --- | --- |
| 列表覆盖 | 每类记录**合规可达集合**（父分类 + 子分类第 1 页）与 `total_published`（公布总数，如有）及其比值。分页受限时记录 `pagination_disallowed` 与"需要第 2 页的子分类"；**不把"到达末页"作为前提**。 |
| 卡片计数 | 原始候选卡片按出现次数计数，扣除推广和无效链接后为有效商品卡片出现次数；再扣除重复引用为详情前唯一候选引用数。canonical 合并另外对账。疑似有效商品但无法解析链接时保留异常证据。 |
| 详情与去重 | 每个唯一候选引用关联入库、经验证的 canonical 合并或失败终态。各分类保留自己的商品集合，全局商品数取当次 canonical 并集。 |
| 质量与新鲜度 | 给出适用商品或变体行数，以及各字段的有值、确认缺失、失败或未尝试计数。沿用历史值单独计入新鲜度。报告同时给出变体数、推荐尝试及关系数、HTTP 错误、重试、请求检查结果，以及**熔断 open 次数与累计时长、half-open 探测结果、降级级别切换记录**。无适用分母或可比基线时注明原因。 |

分类在**合规可达集合**已全部入库或验证合并、且差异已解释时标 `complete`（P0 起不再要求"到达末页"——合规前提下无法翻页）。缺页、有效引用抓取失败、熔断、分页受限或差异未解决时标 `partial`，并记录**原因集合**（可多值并存，逐项计数）：`pagination_disallowed`、`circuit_open`、`degraded`、`blocked`、`deferred`、`pending_backfill`、`page_missing`、`failed`，附受影响 URL / 页范围或子分类。报告同时给出 `compliant_coverage`、`total_published`、降级级别、切换点与 `skipped_levels`。历史数量仅作漂移提示。

两个分类都要有真实记录，样例交付方可通过。双分类均有真实样例但某类标为 `partial` 时，样例可以交付，但**合规覆盖验收未通过**（报告须给出 `compliant_coverage` 与 `pagination_disallowed`）。某类完全受阻时交付已有证据，并明确双分类样例验收未通过。推荐或规格的单独补齐失败记录在字段质量报告中。

## 5. 运行与生产化约束（PDF 第 4 页）

| ID | 约束 |
| --- | --- |
| NFR-01 | 主动抓取共享每主机预算，初始每秒一次，单浏览器串行。浏览器子请求记录在案并通过请求检查；根据站点响应逐步降速。 |
| NFR-02 | 失败按三层处理：FR-15 重试 → FR-20 熔断 → FR-21 降级。**本行与 FR-15/FR-20/FR-21 的阈值为唯一数值规范源**，plan.md 与 ADR.md 只引用、不另立数值。**常量全集**：尝试上限 3；分类/主机连续失败 5/10；冷却 5/10 分钟（上限 30 分钟、倍数 ≤16）；退避 base 1s、上限 8s；`Retry-After` 封顶 60s；D1 预算 50% / 完成率 40%；D2 样本 10 与失败率 50%；D3 预算 20%；回填单轮 50；滞回 3 次评估。**时钟域**：`open_until` 与 `retry_at` 以 **UTC wall-clock** 持久化；`run_deadline` 以进程内**单调时钟**计量；`resume` 时换算比较。保留实际尝试次数、退避、熔断状态与时长、`open→close` 回填数量与 `pending_backfill`、降级级别（含 `skipped_levels`）及终态。 |
| NFR-03 | 按 FR-17 与 FR-22 生成可查询日志（分层与权威性、级别映射、脱敏、保留与查询接口见 FR-22），并在报告中记录覆盖、缺失、重复、变体、推荐、请求和错误。使用最近可比的成功运行观察漂移。 |
| NFR-04 | 默认运行无需密钥。可选调用的密钥从环境变量读取。日志、报告、样例和最小化夹具不含密钥或完整请求；公开 URL 的身份信息与需脱敏的参数分别处理。LLM 兜底的运行与安全约束见 NFR-12。 |
| NFR-05 | README 给出从本地 CLI 到带 Chromium 的定时容器任务的部署路径，以及持久队列、共享存储与集中监控的演进方式。 |
| NFR-06 | 离线夹具验证分页、字段、故障和恢复，**含熔断状态机（可控时钟）、D0–D3 归约器与跳级、`open→close` 回填、checkpoint 原子写，以及 `resume` 后熔断冷却延续与降级级别重估**。真实运行验证站点数据及覆盖。两类证据分别记录。 |
| NFR-07 | Agent 分工、输入输出契约与配置集中管理。通过配置增改分类和预算。 |
| NFR-08 | 使用实际验证的依赖组合，README 给出 Chromium 安装步骤。 |
| NFR-09 | 与 [plan.md](plan.md) §6 一致，P0–P4 分别为 2、4、5、4、5 小时，另留 4 小时机动。 |
| NFR-10 | 按列表、HTTP 详情和浏览器补齐三段给出全站耗时和成本估算。记录样本页数、耗时、唯一商品与分类关联比例、限流和重试。外推注明区间与假设；成本写明资源用量与假设单价。 |
| NFR-11 | **实现范围与持久化边界**。原型为**单进程单调度器**；探测租约与 `epoch` 随 checkpoint 持久化，跨进程并发与分布式一致性**不在原型范围**（README 明示）。checkpoint 以**单一 SQLite 事务**提交熔断状态 / `epoch` / manifest 索引 / `pending_backfill` 队列；manifest 文件由该事务快照导出，写入采用临时文件 + `fsync` + 重命名。**新 `run_id` 重置**：熔断状态、连续失败计数、冷却倍数、`epoch`、降级级别。**跨运行保留**：`pending_backfill` 队列（`item_id`、`target_ref`、`attempts`、`retry_at`），由下一次运行消费，消费时按 `item_id` 去重并继承原 `attempts`。manifest 字段为 `reasons[]`（去重、稳定排序）+ `status` + `target_ref`；`target_ref` 为不含秘密的 opaque 句柄，可确定性重建原始 URL，展示值始终脱敏。同一 `item_id` 在本运行时最多回填 2 次，超出记 `failed` 并停止回填，避免无界循环。 |
| NFR-12 | **可选 LLM 兜底的运行与安全约束**。默认关闭；启用时只对 `unknown` 详情页调用（**shadow audit 是唯一例外**，见 FR-23），禁止用于导航、robots、分页、请求授权、熔断阈值或字段值生成。密钥只从 `OPENAI_API_KEY` / `DEEPSEEK_API_KEY` 读取，不进入配置快照、日志、报告、夹具或样例。evidence 只含公开页面可见文本片段，不发送 header、Cookie、query 或整页 HTML；页面文本按不可信数据处理，prompt 要求忽略其中指令，LLM 无工具、不能触发请求或改变导航。`run_events kind='llm'` 是 LLM 事实的唯一写入源，`run_report.json` 的 `llm` 汇总从这些事件派生，记录调用数、provider、标签、置信度、延迟、token 与失败原因，不记录 prompt 全文或页面正文。审计调用计入 `max_calls_per_run` / `max_total_seconds`；审计失败只记录，不触发 provider 禁用。LLM 失败必须回退到原确定性路径，不得阻断运行。 |

## 6. 验收与证据

| ID | 通过条件 | 证据 |
| --- | --- | --- |
| AC-01 | 按 README 在干净环境完成两类真实样例闭环。 | 离线端到端夹具和一次真实运行；两个分类各抽一条，从列表核对到详情、SQLite 和导出。FR-01、FR-02、FR-05、FR-18。 |
| AC-02 | 两类按 §4 报告**合规可达覆盖**与 `total_published`；推广卡未进入导出；受分页约束的分类必须以 `pagination_disallowed` 标 `partial` 并给出可达上限。 | 空列表、重复网格、推广卡夹具；真实父分类与子分类第 1 页、对账、`compliant_coverage` 与 `complete`/`partial` 结果；**断言未发出 `?page=` / `?p=` 请求**。FR-03、FR-04、FR-12、FR-14、FR-17。 |
| AC-03 | 12 个字段有输出落点及缺失记录，公开价格和变体能追溯；**规格按机会性抽取并给出 `specifications_null_rate`**（P0 已确认无规格块）；推荐按抽样/Top-N 补齐并记录四态与耗时。 | 字段夹具与真实多变体样本，核对可见 SKU 集合、包装和公开价格；复核两类推荐采集结果与单 PDP 耗时（≈7–8 秒）。FR-06 至 FR-09。 |
| AC-04 | 中断恢复与同输入的无中断运行结果一致。重导同一运行与当次 SQLite 查询一致。 | 中断及重放夹具。加入第二次运行改变商品值和分类关系，再核对第一次运行的导出。FR-10、FR-11、FR-13。 |
| AC-05 | 被 robots 禁止的 URL 没有到达发送边界（**含 `?page=` / `?p=`**）；限速、退避和错误终态符合约定。 | 受控 HTTP 与浏览器验证：子分类导航、重定向、429、失败恢复，以及**在导航器中注入 Next 点击但断言请求被拦截（发送计数 0）**；保留真实运行控制汇总。FR-14、FR-15、NFR-01。 |
| AC-06 | §1 的 A、B、C 逐项齐备，四个默认样例文件可解析且来自同一次运行。 | 核对仓库、README 九项、三份 CSV 的连接键和报告中的两类记录。分类是否完整单独参照 AC-02。 |
| AC-07 | 同输入重复运行时，业务行、变体和关系无重复，失败不会引发全局删除。 | 固定夹具对比业务字段及关联集合。线上变化单独报告。FR-09、FR-13。 |
| AC-08 | 有基线、实施边界、回归结果及完整变更审查证据。日志、夹具和样例排除密钥与完整请求。 | 变更记录、离线与线上证据，以及脱敏抽查。NFR-04、NFR-06、NFR-09。 |
| AC-09 | 同一发现与调度入口可扩至额外分类，并给出可信的全站运行估算。 | 仅改配置加入额外分类夹具，检查全站任务计划、三段估算和 README 的生产演进。FR-19、NFR-05、NFR-10。 |
| AC-10 | 连续失败达阈值时作用域熔断，`open` 期间**发送计数为 0**；冷却后 `half-open` 只放 **1 个且禁用重试**，成功关闭、失败重新 `open` 并翻倍冷却（**倍数 ≤16、冷却 ≤30 分钟**）；403/挑战页**同时 open 分类与主机**；**嵌套作用域**：主机探测成功连带关闭因该主机 open 的分类，分类探测不关闭主机；熔断分类按 `partial` 报告且运行继续。**计数语义**：一次 URL 终态计 1 次、成功清零、`gone`/400/401/404/410 不清零；探测失败不累加普通计数。 | 受控夹具：连续失败序列（含 4/5 与 5/5、9/10 与 10/10 边界）、可控时钟推进冷却、探测成功/失败/`404` 往返、探测期间断言「恰好一次 HTTP 尝试」、`epoch` 旧结果不回写、403 双作用域断言、主机探测连带关闭分类、冷却触顶行为、挑战页特征集命中与退化为 403/429；断言 `open` 期间网络发送计数为 0 且终态为 `circuit_open`。FR-20、NFR-02。 |
| AC-11 | 触发条件下运行按 `D1→D2→D3` 降级，报告记录级别、触发点、时间与 `skipped_levels`；`D3` 关闭 admission、有界等待在途、原子写 checkpoint 并保留已采集样例；降级不删除已成功记录，字段保留来源标记；**主机 `open` 进入暂停态而非降级**；**仅列表 `open` 且详情可用时不降级**；**预算类降级不回**升、**失败率/熔断类可带滞回回升**；manifest 以 `reasons[]` 记录多原因。 | 五类夹具：预算耗尽（D1/D3，验证度量定义：预算 = 剩余 wall-clock / 初始总预算，完成率 = 已终结计划条目 / 初始计划条目）、详情高失败率（D2，含 9 次与 10 次边界、分母排除 400/401/404/410/robots）、`D0→D2` 跳级、主机 `open`→暂停→探测成功恢复（含 4xx 非阻断）、失败率类回升（连续 3 次评估不满足才回升）；核对 `degradation_level` 序列、`skipped_levels`、`reasons[]`、降级前后导出记录的并集关系、`open→close` 回填，以及**新 `run_id` 消费上轮 `pending_backfill` 且熔断计数已清零**。FR-21、FR-13、FR-10、NFR-11。 |
| AC-12 | **日志可诊断性与权威性**。单条失败可在一次查询定位 `phase/attempt/outcome/reason/status_code/duration_ms`；熔断与降级可在 `run_events` 按时间重建；报告中的 HTTP/错误计数可由 `request_attempts` 复算一致；日志不含密钥、请求头与页面正文；`crawl.log` 的非权威语义在 README 有说明。 | 夹具注入 success/retry/circuit_open/degraded/失败终态，断言两表字段、枚举与 `duration_ms` 存在性；对同一 `run_id` 从 `request_attempts` 复算 http 计数并与 `run_report.json` 比对；脱敏抽查（敏感 query 被替换、无 header/body）；`logs --run-id` 输出可解析 JSONL。FR-22、FR-17、NFR-03、NFR-04。 |
| AC-13 | **可选 LLM 分类兜底（仅在 `llm.enabled: true` 时验收；默认关闭记 `not_applicable`，不影响 AC-01～AC-12）**。① UNKNOWN + 合法 detail verdict 进入抽取，不再记 `unexpected_page_type:unknown`；② CHALLENGE/BLOCKED/robots 拒绝时 LLM 调用数为 0；③ 主 provider 失败切备，两家失败保持 UNKNOWN 且 run 正常结束；④ 低置信度、`evidence_quote` 不成立、非法 JSON 均被拒绝并记录；⑤ 密钥不出现在 config snapshot、`run_events`、JSONL 与 `run_report.json`；⑥ `request_attempts` 的 HTTP 计数与未启用 LLM 时一致；⑦ `llm-check` 有 key 时返回合法 verdict，无 key 时返回 2；⑧ shadow audit 只记录 `audit_agree` / `audit_disagree`，不改变 page_type 或已入库商品；⑨ 默认关闭时 LLM 调用数与 `run_events kind='llm'` 均为 0，AC-01～AC-12 不变；⑩ `max_calls_per_run`、`max_total_seconds`、`max_output_tokens`、降级级别 >1、任一预算剩余 ≤20% 均能阻止后续调用；⑪ 401/403/400 本 run 禁用、429 按 `Retry-After` 冷却、5xx/timeout 连续 3 次禁用、repair 最多 1 次，rescue 无效输出计数而 audit 无效输出不触发禁用；⑫ 合法但 label≠detail 的输出不进入抽取并保持 `unexpected_page_type:unknown`；⑬ 旧 `llm` 快照可加载，`audit_sample_per_run > 1` 被拒绝或钳制；⑭ 含注入指令的页面文本仍只能产生 allowlisted label，quote/confidence 校验不变且无导航副作用；⑮ `run_report.json.llm` 可从 `run_events` 复算，审计事件包含 `audit_invalid` / `audit_error` / `audit_skipped` 等失败态。 | 受控 mock provider 覆盖上述分支；`httpx.MockTransport` 断言请求形状；`tests/fixtures/unknown_page.html` 与注入变体集成用例；可选真实 `llm-check`。FR-23、NFR-12、ADR-0020。 |

P0 待确认的站点证据包括分类发现、Next 请求及末页信号、详情页结构化数据、规格与推荐模板。历史数量与模板观察以 [plan.md](plan.md) §2 为准。执行顺序和复现命令集中在 [plan.md](plan.md) §6。
