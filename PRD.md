# PRD · Safco Dental 产品目录 Agent 原型

**版本** v1.11（2026-11-28）　**状态** 规划与验收基线

**依据** [题目 PDF](Take%20Home%20Test%20for%20AI%20team%20(final).pdf) · [实施计划](plan.md) · [架构决策](ADR.md) · [P0 实测报告](p0_check.md)

v1.11 补充 15 项审查反馈及发布验收，具体工作顺序见 [实施计划](plan.md) §6–§7。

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

时间上限 24 小时。范围包括全站扩展证明、部署路径、价格库存观测时间和实际 LLM 包装补齐证据。普通评审复跑默认无密钥；项目的增强交付须通过 AC-13。JSON、Excel 与额外 SQLite 转储为选做；容器镜像自 v1.13 起转为承诺交付（FR-35 / NFR-13）。

## 2. 功能需求

FR-16 定义无密钥基础路径，FR-23 定义由操作者显式启用的 LLM 包装补齐能力。AC-01～AC-12 验证基础原型，AC-13 独立验证真实增强交付。

| ID | 需求与可观察行为 |
| --- | --- |
| FR-01 | 配置管理目标分类、请求预算、超时、重试、最大页数、数据库和导出目录。每次开始生成 `run_id` 并保存有效配置。续跑复用同一运行及其配置快照。 |
| FR-02 | 通过公开 sitemap 发现分类，以 URL 匹配两个目标。记录发现数、目标匹配和可获得的子分类线索，保留目标父分类的列表范围。 |
| FR-03 | **合规枚举**：只访问无查询参数的分类与子分类**第 1 页**；**禁止点击 Next**（P0 证伪：Next 是导航到 `?page=N`，命中 robots `Disallow: /*?page=`）。每页读取公布总数（如有）与商品集合，记录"合规可达集合"；空分类与网格未加载分别记录。可选的全量补齐走 `products.xml` + PDP `category` 反查（来源标 `sitemap_scan`）。子分类需第 2 页时以 `pagination_disallowed` 记入 `partial`。 |
| FR-04 | **以服务端 JSON-LD `#itemlist` 为权威商品集**（P0 实测恰 12 条且不含推广卡），DOM 锚点仅作渲染核对（P0 实测 13 = 12 + `/product/clearance-item`）。保留原始 URL、页范围、位置及去重前计数，分别计数推广卡、无效链接和重复商品引用。 |
| FR-05 | 页面分类依据 HTTP 状态和主结构，区分列表、详情、拒绝访问和未知。挑战页优先识别；列表内嵌商品数据不改变页面类型。 |
| FR-06 | 按字段依次使用详情结构化数据、已有 HTML 和按预算补齐的动态内容，记录来源与缺失原因。**P0 实测：推荐区两分类均 `found`（13 条链接，≈7–8 秒/PDP）；抽样页面未见规格块（`<table>`=0、规格文案=0）**。快速复现和全站任务可抽样，双分类正式交付全量尝试（FR-25），未尝试项记录具体原因；只保留已观察到的链接和来源，不递归。 |
| FR-07 | 商品组与变体分别记录。多变体条目保留可核对的变体 SKU、包装、公开价格和库存。单商品可使用 `Product.sku`。 |
| FR-08 | 归一化 URL、分类、包装、价格、库存和图片，保留可回溯原文。明确的 `N-pack` 和 `N pairs/box` 由确定性规则处理，按 SKU 保留数量和包装单位。商品组仅在整组有独立包装证据或相关变体包装均已知且一致时汇总。字段和缺失约定见 §3。 |
| FR-09 | 校验名称、商品 URL 和分类关联。跨分类同一商品合并为一条主记录，保留各列表归属。校验失败与 canonical 合并在报告中有记录。 |
| FR-10 | SQLite 支持查询商品、变体、分类及运行进度。业务记录、关系和任务终态一致提交。完整观测可更新相应子集合；失败或未尝试的补齐在已有历史值时保留该值及其原观测时间。 |
| FR-11 | 按 `run_id` 查询与重导 3 个 UTF-8 CSV、运行报告及对应站点计划。CSV 从指定运行快照生成，报告从同一运行的持久证据读取。旧报告无法完整恢复时，仅使用指定运行的事实并标明缺失。后续运行不修改已保存的历史快照。文本防公式转义，原值可在数据库查询。 |
| FR-12 | 按分类报告**合规可达覆盖**（`compliant_coverage`）、`total_published`、去重、合并和详情处理结果，按 §4 判定 `complete` 或 `partial`；受分页约束时 `pagination_disallowed` 必须在 `partial` 原因集合中。 |
| FR-13 | 支持中断后以同一 `run_id` 继续。在固定输入下，重试和重复运行不产生重复业务记录；中断、截断及失败不触发全局删除。 |
| FR-14 | 在 HTTP 和浏览器发送前检查初始 URL 与每一跳重定向的实际目的地，应用目的主机 robots、分页禁令和请求预算。规则无法获取或目的地无法可靠检查时停止该路径。允许、拦截和实际发送分别记录，禁止目标的发送计数为 0。 |
| FR-15 | 重试只对**可重试集**生效：408、425、**无 `Retry-After` 的 429**、500/502/503/504，以及**临时性**网络与握手失败（连接超时/重置、临时 DNS 失败、可重试的 TLS 握手失败）。**不重试**：证书校验失败、400/401/403/404/410/501/505、挑战页与 robots 拒绝。**429 排他规则**：带 `Retry-After` → 直接记 `deferred`（`retry_at` = 该值，封顶至 `run_deadline`），**不再走重试**、不计入熔断失败；无 `Retry-After` → 走统一退避重试。**参数**：最多 3 次尝试（首次 + 2 次重试）；`delay = min(8s, base × 2^(attempt−1) × U[0.75, 1.25])`，base = 1s。404 标为 `gone`；403 或挑战页标为 `blocked` 并**立即同时 open 分类与主机**。每次尝试记录序号、阶段、脱敏 URL、原因和终态。 |
| FR-16 | 默认使用确定性的分类、采集和归一化，基础闭环无需密钥。可显式启用 FR-23。两种模式沿用相同的访问策略、字段校验和导出流程。 |
| FR-17 | 结构化日志可按 `run_id`、分类、阶段、URL、耗时和结果追踪。报告定义指标分母并区分新观测与沿用历史值。 |
| FR-18 | CLI 提供 `crawl --config`、`resume --run-id` 和 `export --run-id`。`crawl` 默认生成样例与报告。README 提供安装、离线测试及真实复跑命令。 |
| FR-19 | 对 sitemap 发现结果生成可查看的全站分类任务计划。通过同一配置入口加入一条额外分类夹具并进入同一调度路径。README 说明增量刷新、重放和按分类重试如何接入。 |
| FR-20 | **计数式熔断与恢复探测**。作用域为主机与分类两级，状态 `closed / open / half-open`；**主机门禁优先**（主机 `open` 时禁止任何分类发送与探测）。**计数单位 = 逻辑请求终态**：一次 URL 的全部重试完成后，失败计 1 次、成功清零；**不计入也不清零**：`gone`/400/401/404/410/robots 拒绝。分类连续失败 5 次、主机连续失败 10 次，或 403/挑战页时**立即同时 open 分类与主机**。`open` 期间**不发送**并记 `circuit_open`，该分类按 `partial` 报告，运行继续其他分类。**冷却** 5 分钟（分类）/ 10 分钟（主机），重复 `open` 翻倍、**上限 30 分钟且倍数 ≤16（取先到）**；触顶后维持上限继续探测，不转人工。**half-open**：单进程内互斥（探测租约写入 checkpoint）、只放 **1 个探测且禁用重试**；**成功判据 = 完成一次有效往返且状态码 ∉ {403, 429, 5xx}、内容非挑战页**（4xx 非阻断状态视为链路恢复，与普通请求 `gone` 不清零不矛盾：普通请求不改变计数，探测是熔断器发起的健康检查）→ `close` 并清零计数与冷却倍数；失败 → 重新 `open` 并翻倍冷却，**不累加普通计数**。**嵌套作用域**：主机 `half-open` 成功 → 主机 `close`，并连带关闭因该主机 `open` 而打开的分类；分类探测只能关闭自身，不能关闭主机。请求带单调 `epoch`（随 checkpoint 持久化），旧代结果不回写。阈值与冷却可配置并随配置快照固化。**挑战页判定**：HTTP 403/429 且响应命中特征集（重定向至挑战路由、或 body 含约定特征串）；无法判定时退化为"403/429 即视为阻断"，特征集列入夹具。 |
| FR-21 | **运行级降级阶梯**。`D0` 完整 → `D1` 关闭富集 → `D2` 仅列表 → `D3` 最小收尾。**度量定义**：`剩余预算` = (run_deadline − now) / 初始总预算（wall-clock，见 NFR-02）；`完成率` = 已完成终态的计划条目数 / **初始计划条目数**（后加发现的 URL 另计，不改变分母）。**进入条件**：`D1` = 剩余预算 <50% **且** 完成率 <40%（**仅资源类，不使用主机 open**）；`D2` = 详情失败率 ≥50% 且详情逻辑请求 ≥10（**分母** = 本轮已终结的详情逻辑请求，排除 400/401/404/410/robots；**分子** = 重试耗尽/5xx/网络失败 + 403/挑战页；**聚合键** = 主机，单主机站点即全局；窗口 = 本轮累计），或详情作用域 `open`；`D3` = 全部剩余可执行工作均不可执行，或剩余预算 <20%。由**唯一归约器**在每次事件后取满足条件的最高级别（`D3 > D2 > D1`），允许跳级并记 `skipped_levels`。**回升规则（消除瞬时固化）**：**预算类**降级在同一运行内不可回升（sticky）；**失败率/熔断类**降级在触发条件消失后可按归约器回升（带滞回：需连续 3 次评估均不满足）；`resume` 时按当次预算与完成率**重估**（sticky 下限仅约束预算类）。**主机 `open` 进入暂停态**（写 checkpoint、发送计数 0），探测成功后按重估级别恢复。**仅列表作用域 `open` 且详情可用时不降级**：保留详情路径，列表部分标 `partial`（`circuit_open`）。降级不得删除已成功记录。 |
| FR-22 | **日志与可观测性**。日志分四层并明确权威性：① `request_attempts`（每次尝试：`run_id`/`item_id`/`category_id`/`phase`/`url_scrubbed`/`attempt`/`status_code`/`outcome`/`reason`/`delay_ms`/**`duration_ms`**/`created_at`）；② `run_events`（`kind`/`category_id`/`scope`/`url_scrubbed`/`status`/`reason`/`payload_json`）；③ `run_report.json`（对外汇总）；④ 控制台/文本（**辅助、非权威**）。`outcome` 与 `phase` 使用固定枚举；`duration_ms` = 逻辑请求实际耗时（含重试与退避），与 `delay_ms`（仅退避）不得混用。级别 `error`/`warn`/`info`/`debug`，默认 `info`。统一脱敏（仅 `scheme+host+path`，敏感 query 替换，不记头/Cookie/body）。提供按 `run_id`+`phase` 的 SQL 查询，并**新增**只读子命令 **`logs --run-id [--phase] [--outcome]`**（JSONL 输出）与 **`report --run-id`**（摘要）。保留与上限：`retention_days`（默认 30）、`max_attempt_rows_per_run`（默认 200000，超出采样并置 `truncated`）；若启用文本日志则为 JSONL 按 10 MB × 5 轮转，且 **`runs/<run>/logs/crawl.log` 明确为控制台捕获、非权威、可为空或缺失**（权威记录在 `runs/<run>/safco.db`），README 须写明。 |
| FR-23 | 对已确认且通过校验的 PDP，包装字段经修正后的确定性规则处理仍为空、有可追溯原文且预算允许时，调用 OpenAI 或 DeepSeek 选择包装证据。候选必须能绑定到相同商品或 SKU，输出经本地校验后进正常 SQLite 和 CSV。已得到的值保持原样；无证据、冲突、弃权及 provider 失败保持缺失并可继续运行。时限、预算、来源和故障回退约定见 NFR-12 与 ADR-0020。 |

## 3. 数据与导出契约（PDF 第 2–3 页）

| # | 字段 | 要求与缺失处理 |
| --- | --- | --- |
| 1 | 商品名称 | 详情结构化名称或页面主标题，交付必填。 |
| 2 | 品牌 / 制造商 | 使用结构化数据或明确标注，缺失留空。 |
| 3 | SKU / 货号 | 组级与变体级分列，按字符串保留。商品组 SKU 可缺失；可交付的变体行须有可验证 SKU，无法识别的变体在报告中说明。 |
| 4 | 分类层级 | PDP 分类或面包屑保留站点主路径。以 PLP 独立记录本次所属目标分类，导出商品须有可追溯的列表关联。 |
| 5 | 商品 URL | 保存原始链接与已验证的 canonical URL，保留影响身份的公开参数。 |
| 6 | 公开价格 | 带币种和来源，精确解析。可验证的变体价格用于汇总；只有 “As low as” 时仅保留已知下界。 |
| 7 | 单位 / 包装 | 保存有证据的值及来源，如 `300/box`、`5/pack`、`50 pairs/box`。变体以相同 SKU 的证据为准，商品组汇总遵守 FR-08。遗漏可按 FR-23 补齐，无证据时保持缺失。 |
| 8 | 库存 | 分别保留商品组与变体的 `in_stock`、`out_of_stock` 或 `unknown`。 |
| 9 | 描述 | 保留正文和有意义的换行，缺失留空。 |
| 10 | 规格 / 属性 | 保留已观察到的键值、标签和单位。确认无数据时导出空集合。 |
| 11 | 图片 URL | 组级、变体级分开保存为绝对 URL。仅移除确认不改变图片的参数。 |
| 12 | 替代商品 | 保留公开链接及来源标签。推荐采集记录 `found`、`not_present`、`failed` 或 `not_attempted`。 |

`products.csv` 每商品一行，保留主分类路径、集合字段及 `scraped_at`。`variants.csv` 和 `product_categories.csv` 用 `product_id` 连接商品，后者保留目标分类的 URL、名称和层级。用定点十进制表示导出价格，并保留币种。可选标量缺失用空值，已确认为空的集合用 `[]`。失败、未尝试和沿用旧值分别通过状态及观测时间解释。README 说明字段、连接键、来源和 CSV 读取约定。

## 4. 覆盖对账与完成状态

| 指标 | 报告口径 |
| --- | --- |
| 列表覆盖 | 每类记录**合规可达集合**（父分类 + 子分类第 1 页）、`compliant_coverage`（已入库或验证合并数 / 可达数）及 `total_published`（公布总数，如有）。公布总数可用时另列可达数 / 公布总数。分页受限时记录 `pagination_disallowed` 与"需要第 2 页的子分类"；**不把"到达末页"作为前提**。 |
| 卡片计数 | 原始候选卡片按出现次数计数，扣除推广和无效链接后为有效商品卡片出现次数；再扣除重复引用为详情前唯一候选引用数。canonical 合并另外对账。疑似有效商品但无法解析链接时保留异常证据。 |
| 详情与去重 | 每个唯一候选引用关联入库、经验证的 canonical 合并或失败终态。各分类保留自己的商品集合，全局商品数取当次 canonical 并集。 |
| 质量与新鲜度 | 给出适用商品或变体行数，以及各字段的有值、确认缺失、失败或未尝试计数。沿用历史值单独计入新鲜度。报告同时给出变体数、推荐尝试及关系数、HTTP 错误、重试、请求检查结果，以及**熔断 open 次数与累计时长、half-open 探测结果、降级级别切换记录**。无适用分母或可比基线时注明原因。 |

分类仅在所需范围有覆盖证据、商品全部入库或验证合并且对账无未解决差异时标 `complete`。已知缺页、分页受限、抓取失败、熔断或差异未解决均标 `partial`，记录原因集合 `pagination_disallowed`、`circuit_open`、`degraded`、`blocked`、`deferred`、`pending_backfill`、`page_missing`、`failed` 及影响范围。`compliant_coverage` 与 `total_published` 分别反映可达集合处理比例和公布目录总数。日志保留降级级别、切换点与 `skipped_levels`。历史数量仅作漂移提示。

两个分类都要有真实记录，样例交付方可通过。`partial` 可与 `compliant_coverage=1.0` 并存，当分页受限时如实说明仍有公布目录未覆盖。某类完全受阻时交付已有证据，并明确双分类样例验收未通过。推荐或规格的补齐失败记录在字段质量报告中。

## 5. 运行与生产化约束（PDF 第 4 页）

| ID | 约束 |
| --- | --- |
| NFR-01 | 主动抓取共享每主机预算，初始每秒一次，单浏览器串行。浏览器子请求记录在案并通过请求检查；根据站点响应逐步降速。 |
| NFR-02 | 失败按三层处理：FR-15 重试 → FR-20 熔断 → FR-21 降级。**本行与 FR-15/FR-20/FR-21 的阈值为唯一数值规范源**，plan.md 与 ADR.md 只引用、不另立数值。**常量全集**：尝试上限 3；分类/主机连续失败 5/10；冷却 5/10 分钟（上限 30 分钟、倍数 ≤16）；退避 base 1s、上限 8s；`Retry-After` 封顶 60s；D1 预算 50% / 完成率 40%；D2 样本 10 与失败率 50%；D3 预算 20%；回填单轮 50；滞回 3 次评估。**时钟域**：`open_until` 与 `retry_at` 以 **UTC wall-clock** 持久化；`run_deadline` 以进程内**单调时钟**计量；`resume` 时换算比较。保留实际尝试次数、退避、熔断状态与时长、`open→close` 回填数量与 `pending_backfill`、降级级别（含 `skipped_levels`）及终态。 |
| NFR-03 | 按 FR-17 与 FR-22 生成可查询日志（分层与权威性、级别映射、脱敏、保留与查询接口见 FR-22），并在报告中记录覆盖、缺失、重复、变体、推荐、请求和错误。使用最近可比的成功运行观察漂移。 |
| NFR-04 | 默认运行无需密钥。可选调用的密钥从环境变量读取。日志、报告、样例和最小化夹具不含密钥或完整请求；公开 URL 的身份信息与需脱敏的参数分别处理。LLM 兜底的运行与安全约束见 NFR-12。 |
| NFR-05 | README 给出从本地 CLI 到带 Chromium 的定时容器任务的部署路径，以及持久队列、共享存储与集中监控的演进方式。可执行工件与运行边界见 NFR-13。 |
| NFR-06 | 离线夹具验证分页、字段、故障和恢复，**含熔断状态机（可控时钟）、D0–D3 归约器与跳级、`open→close` 回填、checkpoint 原子写，以及 `resume` 后熔断冷却延续与降级级别重估**。真实运行验证站点数据及覆盖。两类证据分别记录。 |
| NFR-07 | Agent 分工、输入输出契约与配置集中管理。通过配置增改分类和预算。 |
| NFR-08 | 使用实际验证的依赖组合，README 给出 Chromium 安装步骤。 |
| NFR-09 | 与 [plan.md](plan.md) §6 一致，P0–P4 分别为 2、4、5、4、5 小时，P5 使用原 4 小时机动额度，总计 24 小时。 |
| NFR-10 | 按列表、HTTP 详情和浏览器补齐三段给出全站耗时和成本估算。记录样本页数、耗时、唯一商品与分类关联比例、限流和重试。外推注明区间与假设，成本写明资源用量与假设单价。可选 LLM 路径另列激活比例、用量和估算费用。 |
| NFR-11 | **实现范围与持久化边界**。原型为**单进程单调度器**；探测租约与 `epoch` 随 checkpoint 持久化，跨进程并发与分布式一致性**不在原型范围**（README 明示）。checkpoint 以**单一 SQLite 事务**提交熔断状态 / `epoch` / manifest 索引 / `pending_backfill` 队列；manifest 文件由该事务快照导出，写入采用临时文件 + `fsync` + 重命名。**新 `run_id` 重置**：熔断状态、连续失败计数、冷却倍数、`epoch`、降级级别。**跨运行保留**：`pending_backfill` 队列（`item_id`、`target_ref`、`attempts`、`retry_at`），由下一次运行消费，消费时按 `item_id` 去重并继承原 `attempts`。manifest 字段为 `reasons[]`（去重、稳定排序）+ `status` + `target_ref`；`target_ref` 为不含秘密的 opaque 句柄，可确定性重建原始 URL，展示值始终脱敏。同一 `item_id` 在本运行时最多回填 2 次，超出记 `failed` 并停止回填，避免无界循环。 |
| NFR-12 | LLM 无工具访问权，输入限于最小化、脱敏后的公开包装证据。仅向配置允许的官方端点发送，密钥来自 `OPENAI_API_KEY` / `DEEPSEEK_API_KEY`。独立预算按 ADR-0020 执行，默认最多 20 次 HTTP 尝试、累计 60 秒、单次至多 10 秒、每次至多 200 输出 token；运行降至 D1 及以上停止调用。`run_events kind='llm'` 记录尝试、采纳、拒绝或跳过，报告从事件复算，站点 HTTP 及熔断统计独立。敏感凭据、提示和原始响应正文不得落盘。 |

## 6. 验收与证据

| ID | 通过条件 | 证据 |
| --- | --- | --- |
| AC-01 | 按 README 在干净环境完成两类真实样例闭环。 | 离线端到端夹具和一次真实运行；两个分类各抽一条，从列表核对到详情、SQLite 和导出。FR-01、FR-02、FR-05、FR-18。 |
| AC-02 | 两类按 §4 报告**合规可达覆盖**与 `total_published`；推广卡未进入导出；受分页约束的分类必须以 `pagination_disallowed` 标 `partial` 并给出可达上限。 | 空列表、重复网格、推广卡夹具；真实父分类与子分类第 1 页、对账、`compliant_coverage` 与 `complete`/`partial` 结果；**断言未发出 `?page=` / `?p=` 请求**。FR-03、FR-04、FR-12、FR-14、FR-17。 |
| AC-03 | 12 个字段有输出落点、来源与缺失状态，公开价格和变体可追溯。关闭 LLM 时，OraSoothe SKU `5690102` 为 `5/pack`，`5690106` 为 `25/pack`，`5106359` 的 `3.4 oz` 不填包装，商品组无独立证据时留空。`50 pairs/box` 保留 `pairs`；尺寸、浓度和配件容量维持原含义。规格继续报告缺失率，推荐报告四态与耗时。 | 以源片段夹具核对 SQLite 和 CSV，覆盖上述正反例及既有明确包装值回归；复核真实多变体和推荐样本。FR-06 至 FR-09。 |
| AC-04 | 中断恢复与同输入的无中断运行一致。重导 A 时，商品、变体、分类、报告 `run_id`、字段统计和派生站点计划都属于 A。重导无需重新抓取或调用模型。 | 同一输出目录依次生成 A、B，固定商品、关联和报告指标均有差异，再重导 A 和 B 并分别对照各自快照；共享目录只剩 B 的报告时仍从 A 的持久快照恢复完整报告。另测无报告快照的旧运行，确认缺失、损坏或串轮的文件不会被采用，且缺项与可恢复事实可核对。FR-10、FR-11、FR-13。 |
| AC-05 | HTTP 和浏览器路径的初始请求与每一跳重定向均受目的地检查。被禁止分页或 robots 拒绝的目标端收到的请求数为 0。允许的跳转成功，循环、坏位置和检查不可靠的路径有界结束；保留既有限速、退避和错误终态。 | 受控传输及浏览器接收日志，覆盖直接禁止、允许的相对或绝对地址、多跳、跨主机规则差异、循环及缺失 `Location`。以接收端记录证明零发送，允许与拦截分别对账。继续验证子分类、Next 拦截、429 和失败恢复。FR-14、FR-15、NFR-01。 |
| AC-06 | §1 的 A、B、C 逐项齐备，四个默认样例文件可解析且来自同一次运行。 | 核对仓库、README 九项、三份 CSV 的连接键和报告中的两类记录。分类是否完整单独参照 AC-02。 |
| AC-07 | 同输入重复运行时，业务行、变体和关系无重复，失败不会引发全局删除。 | 固定夹具对比业务字段及关联集合。线上变化单独报告。FR-09、FR-13。 |
| AC-08 | 有基线、实施边界、回归结果及完整变更审查证据。日志、夹具和样例排除密钥与完整请求。 | 变更记录、离线与线上证据，以及脱敏抽查。NFR-04、NFR-06、NFR-09。 |
| AC-09 | 同一发现与调度入口可扩至额外分类，并给出可信的全站运行估算。 | 仅改配置加入额外分类夹具，检查全站任务计划、三段估算和 README 的生产演进。FR-19、NFR-05、NFR-10。 |
| AC-10 | 连续失败达阈值时作用域熔断，`open` 期间**发送计数为 0**；冷却后 `half-open` 只放 **1 个且禁用重试**，成功关闭、失败重新 `open` 并翻倍冷却（**倍数 ≤16、冷却 ≤30 分钟**）；403/挑战页**同时 open 分类与主机**；**嵌套作用域**：主机探测成功连带关闭因该主机 open 的分类，分类探测不关闭主机；熔断分类按 `partial` 报告且运行继续。**计数语义**：一次 URL 终态计 1 次、成功清零、`gone`/400/401/404/410 不清零；探测失败不累加普通计数。 | 受控夹具：连续失败序列（含 4/5 与 5/5、9/10 与 10/10 边界）、可控时钟推进冷却、探测成功/失败/`404` 往返、探测期间断言「恰好一次 HTTP 尝试」、`epoch` 旧结果不回写、403 双作用域断言、主机探测连带关闭分类、冷却触顶行为、挑战页特征集命中与退化为 403/429；断言 `open` 期间网络发送计数为 0 且终态为 `circuit_open`。FR-20、NFR-02。 |
| AC-11 | 触发条件下运行按 `D1→D2→D3` 降级，报告记录级别、触发点、时间与 `skipped_levels`；`D3` 关闭 admission、有界等待在途、原子写 checkpoint 并保留已采集样例；降级不删除已成功记录，字段保留来源标记；**主机 `open` 进入暂停态而非降级**；**仅列表 `open` 且详情可用时不降级**；**预算类降级不回**升、**失败率/熔断类可带滞回回升**；manifest 以 `reasons[]` 记录多原因。 | 五类夹具：预算耗尽（D1/D3，验证度量定义：预算 = 剩余 wall-clock / 初始总预算，完成率 = 已终结计划条目 / 初始计划条目）、详情高失败率（D2，含 9 次与 10 次边界、分母排除 400/401/404/410/robots）、`D0→D2` 跳级、主机 `open`→暂停→探测成功恢复（含 4xx 非阻断）、失败率类回升（连续 3 次评估不满足才回升）；核对 `degradation_level` 序列、`skipped_levels`、`reasons[]`、降级前后导出记录的并集关系、`open→close` 回填，以及**新 `run_id` 消费上轮 `pending_backfill` 且熔断计数已清零**。FR-21、FR-13、FR-10、NFR-11。 |
| AC-12 | **日志可诊断性与权威性**。单条失败可在一次查询定位 `phase/attempt/outcome/reason/status_code/duration_ms`；熔断与降级可在 `run_events` 按时间重建；报告中的 HTTP/错误计数可由 `request_attempts` 复算一致；日志不含密钥、请求头与页面正文；`crawl.log` 的非权威语义在 README 有说明。 | 夹具注入 success/retry/circuit_open/degraded/失败终态，断言两表字段、枚举与 `duration_ms` 存在性；对同一 `run_id` 从 `request_attempts` 复算 http 计数并与 `run_report.json` 比对；脱敏抽查（敏感 query 被替换、无 header/body）；`logs --run-id` 输出可解析 JSONL。FR-22、FR-17、NFR-03、NFR-04。 |
| AC-13 | **实际调用与数据增益分别验收。** 对同一批公开详情片段，用 AC-03 通过后的同一版纯规则做基线，启用组只改变 LLM 开关。至少 1 项原文可核对的正确净增量由真实响应产生并进入 SQLite 与 CSV，样本内误填、覆盖已有值和跨 SKU 均为 0。规则能解的 `N-pack` / `N pairs/box` 不计入增益。缺凭据记受阻，发生真实调用但无正确增量记未通过。 | 双分类合计至少 12 个商品组或变体正反例，由原文独立标注；两类均包含可核对的规则命中和反例，整组覆盖需要语义判别、应弃权及 SKU 冲突。正反例均通过正常抽取、校验、写入和导出。报告按类别及商品组/变体给出尝试、正确净增量、误填、时延和 token，保存脱敏 provider、模型、`run_id`、原文定位与哈希。Mock 验证双 provider 切备、预算、降级、缺密钥、伪造候选、弃权及双失败；有可用凭据时分别记录各 provider 实际结果。历史 run5 单独保留为真实调用证据。FR-23、NFR-12、ADR-0020。 |

P0 已有记录，见 [实施计划 §2](plan.md#2-站点证据与开工检查) 与 [P0 复核](p0_check.md)。执行顺序和复现命令集中在 [实施计划 §6](plan.md#6-排期与验收)。

## 7. 审查补充需求与验收

`run5` 保留为真实基线，两个分类的目录覆盖仍为 `partial`。v1.11 的代码与离线夹具已实现：反查逐 URL 对账与提前停止的 `partial` 终态、全量富集模式与标题三级回退、实体单次解码与 12 键契约、`--max-pages` 槽位、两层库存/共享 SKU 提示、按 `run_id` 持久化的报告快照与重导隔离。离线验证的 v1.11 基线为 116 passed + 1 skipped（当次实测为 117 + 1；当前计数见 README）。历史反查证据（2026-11-29 前，非当前交付）：`20261128T120928Z-a03b77` 尝试 3,980 个 sitemap URL，判定 3,979、未判定 1（`/product/plaque-zapper` 重定向循环），非成员 3,831，成员 148（Gloves 92/92、Sutures 56/56），810 个变体，`pagination_requests = 0`；因该不可判定 URL 两分类保持 `partial`（`reverse_scan_undetermined`）。`run5` 固定输入重放与正式 `--enrich-all` 全量富集运行仍待产物证据。Git 已包含 `run5` 和运行索引，本地工具路径已忽略。

**暂缓验收（2026-11-28，提交 a65e13c）**：AC-13 的真实 LLM 对照与 AC-15 的正式 `--enrich-all` 全量运行暂缓，当前 `data/output` 的反查运行使用 `sample` 富集（4 个商品尝试、52 条关系、37 条非空标题）。二者不作为 v1.11 已通过证据；恢复时须以新 `run_id` 重新产出报告、CSV、站点计划、manifest 与脱敏日志。

### 7.1 补充需求

| ID | 需求 |
| --- | --- |
| FR-24 | **解释两个覆盖分母。** README 首屏和报告摘要给出本次已入库数、合规可达数、公布总数、缺口和原因。说明默认首屏遵循站点分页限制、对其他 PDP 归属缺少直接列表证据，以及 `--reverse-scan` 的成本和验证状态。反查独立对账 sitemap URL、有效成员、非成员、无法判定、失败与未扫描；商品数与分类关联数分列。 |
| FR-25 | **双分类交付富集。** 在预算允许时尝试所有合规取得的唯一 PDP，快速复现及全站任务保留抽样。每商品留四态和原因；有效关系有同卡文字或属性证据时保留标题与来源，找不到标题时保留 URL 并记缺失。 |
| FR-26 | **展示文本及数据契约。** 对来源中的展示文本进行单次解码后归一化；对外记录的 `field_states_json` 恰含 12 个题目字段。保留 `product_categories.csv` 的 `page` 与 `position`，文档明确其枚举语义。报告跨商品 SKU 提示和分层库存分布。 |
| FR-27 | **CLI 与运行证据。** `--max-pages` 是每目标分类对父、子分类首屏的读取上限；默认策略仍仅支持 `auto`、`playwright`、`server`。README 的测试数带提交和命令，运行与估算各引证实际产物。历史记录保留当时策略。 |
| FR-28 | **提交清单与质量证据。** 干净签出能打开发布样例、报告与运行索引。候选提交排除本地工具配置、密钥及无用历史产物。记录可复现的 Ruff 基线、pytest 实测及待清项；依据调用面清理未用实现。 |

### 7.2 补充验收

| ID | 通过条件 | 证据 |
| --- | --- | --- |
| AC-14 | README 开头能直接解释 `39/92`、`50/56`、差额 53/6 与可达集合 `100%`。默认仍标 `partial`、`pagination_disallowed`，不发禁止分页请求。反查状态根据实际证据标记；只有 URL 全部处理、无未解释失败与归属差异、非成员排除、成员和公布口径重新核对后，才可称目标目录完整。提前收尾或归属缺证保持 `partial`。 | 基准摘要、AC-05 发送记录、独立反查 `run_id` 的计数与终态；覆盖预算截断、跨分类链接及 PDP 分类缺失。可达模式的 92/56 为该证据当时的公布值，其他运行据实填写。 |
| AC-15 | 固定 `run5` 集合的正式富集目标是为 89/89 个商品尝试。若受控预算、降级或站点错误导致未达，按 `found`、`not_present`、`failed`、`not_attempted` 对账，并明确尝试覆盖缺口。有效关系的标题覆盖率分母为去重后的关系数，≥95% 为交付质量目标；夹具中有可信标题的关系应全部填充，无来源的标题保持空值。 | 卡片、`img alt`、`aria-label` 和缺证据夹具；新报告给出商品尝试数、关系数、非空标题数、缺失原因、耗时及降级。 |
| AC-16 | 固定输入重放后，`run5` 基线 154 条变体名和 1 条描述里的已知实体残留清零，正确文字贯穿 SQLite、CSV，URL 和身份键一致。新输出恰有 12 个字段状态键。`page` 和 `position` 的槽位语义及允许缺号有实例。共享 SKU 只提示，不删不并；`out_of_stock` / `unknown` 可在归一化和导出中核对。 | 源片段及快照对照，含实体已解码、字面文本和 SKU 不变用例；对 `4180087` 复算报告；复用缺货夹具、补未知值并核对两层库存分布。 |
| AC-17 | 两种列表策略对 `--max-pages` 的 1、2 和默认值行为一致，截断显示原因。现行策略无 `api` 分支；历史索引无误导。README 引用的测试数和估算可复算。删减代码后保留原有行为断言。 | 受控请求和 `--help`、pytest 命令及关联提交、两份估算来源表、`git diff --check`。 |
| AC-18 | 干净签出有同一运行的三个 CSV、报告、站点计划及索引，manifest 可对账。`.ax-code/`、`ax-code.json`、`ax-code.json.lock.guard` 未跟踪且被忽略，旧启动脚本未包含在包内。候选发布物无可用凭据；Ruff 与 pytest 记录可重现，未清 lint 按范围说明。 | `git ls-files` / `git check-ignore -v`、候选包清单、仅记录路径与结论的脱敏扫描、真实测试结果及规则配置。 |

发布门槛与执行排序统一引用 [实施计划](plan.md) §6–§7。本节验收不改写历史运行快照。

## 8. v1.12 修复需求与验收（2026-11-29；代码已实施，WP-06 运行 deferred）

本节把只读复核发现的问题转为可验收需求；**不改变 v1.11 的历史结论**，AC-13/AC-15 仍为暂缓。代码修复待批准后执行，工作包见 [实施计划](plan.md) §8，架构决策见 [ADR-0025](ADR.md)。

### 8.1 修复需求

| ID | 需求 |
| --- | --- |
| FR-29 | **字段值-状态一致性。** 导出商品/变体的非空标量必须有 `observed` 或 `inherited` 状态；空值必须对应 `missing`/`not_present`；`unit_pack` 在校验阶段由“全部变体非空且一致”聚合或重新解析得到时，必须同步回写 `observed` 与来源（`jsonld_variants` / `variant_aggregate`）。报告字段覆盖必须从同一 run 快照计算，并与 CSV 非空值一致；同时新增变体级字段覆盖（price/currency/availability/pack_size/image）。已知缺陷是 unit_pack；WP-01 同时加全字段审计测试，已合规字段只登记不改写。 |
| FR-30 | **单一交付证据与可复现。** `47d3c9` 是不可变基线；v1.12 修正交付使用新 run（`20261128T193826Z-dc0c57`，实现时生成），`a03b77` 仅作历史。README 给出复现当前反查运行的精确命令（`crawl --reverse-scan --budget 10800`），`config/crawl.yaml` 默认不变；`20261128T193826Z-dc0c57` 已产出并验证，文档“当前”指针为 `20261128T193826Z-dc0c57`，`47d3c9` 仅作不可变基线。测试计数绑定 release 提交与命令（117+1 仅为基线）。`data/output/` 只含当前 run 产物或 `manifest_index.json` 索引；报告不写绝对/盘符/UNC 路径。 |
| FR-31 | **反查覆盖口径。** 报告分开 `members_found`、`compliant_reachable`、`published_total`、`coverage_basis`、`scan_yield`。listing 模式 `compliant_coverage = stored/compliant_reachable`；反查模式没有独立公布分母时 `compliant_coverage=null` 并给 `scan_yield=members_found/sitemap_urls`，不得以成员数自指；`published_total=null` 必须说明原因。README 不得在没有独立分母时使用“exact published totals”。合成 listing 计数标 `source=sitemap_scan` / `synthetic=true`；站点计划分别报告 scan 与 detail 实际次数并与 `request_attempts` 对账。 |
| FR-32 | **类目归属导出。** `product_categories.csv` 必须包含 `category_path` 与 `source`（`listing` / `sitemap_scan`）；反查行的 `page`/`position` 允许为空或标 `synthetic`；README schema 必须与实际列一致；反查行不得被表述为 PLP 页码证据。 |
| FR-33 | **全量富化交付证据。** v1.12 用新 run 对当前 148 个成员 PDP 执行 `--enrich-all`（固定 89 集仅作历史/可选对照，不与 148 混用）；`products_attempted` 定义为该 run 唯一成员 PDP 数（目标 148/148）；`title_coverage=relations_with_title/relations`（目标 ≥0.95）；四态固定为 `found/not_present/failed/not_attempted`；误填/覆盖已有值/跨 SKU 均为 0。通过 AC-23 不自动关闭 AC-15；若使用固定 89 集且满足 AC-15 条件，可作为 AC-15 证据单独登记。 |
| FR-34 | **文档一致性门禁。** 新增 `tests/test_docs_consistency.py`，检查当前 run 指针（基线 `47d3c9` / v1.12 `20261128T193826Z-dc0c57`）、docs 计数与 release 提交实测 pytest 计数一致（关系式，不写死 117）、`data/output/` 的 `manifest_index.json` 覆盖全部产物、报告无绝对/盘符/UNC 路径；失败时指出具体字段。 |

### 8.2 补充验收

| ID | 通过条件 | 证据 |
| --- | --- | --- |
| AC-19 | 当前样本 0 行“`pack_size` 非空但 `unit_pack` 为 `missing`”；报告 `unit_pack observed=114 / missing=34`（或按新样本重算）与 CSV 非空数一致；新增回归 `test_group_pack_state_is_observed_after_variant_aggregation` 与 `test_report_unit_pack_observed_equals_csv_non_empty` 通过。 | 目标测试 + 全量 `pytest` + `ruff`；CSV/报告交叉统计。 |
| AC-20 | `47d3c9` 仅作为基线，`20261128T193826Z-dc0c57` 为 v1.12 当前交付；`a03b77` 只出现在明确历史段落（ADR-0021/0022/0024 的既有文本按“2026-11-29 前历史证据”白名单，不要求改写）。README 有复现 `47d3c9` 的精确命令；docs 计数等于 release 提交实测 pytest 计数（基线 117+1，新增测试后同步更新）；`data/output/` 只含当前 run 或 `manifest_index.json`，索引无未覆盖文件；报告无绝对/盘符/UNC 路径。 | `rg` 清单、`pytest` 输出、`git ls-files data/output`、索引校验、报告路径扫描。 |
| AC-21 | 报告含 `coverage_basis`、`members_found`、`compliant_reachable`、`published_total`、`scan_yield`；listing 模式 `compliant_coverage` 分母是命名独立集合且 ≠ members_found；反查模式无独立公布分母时 `compliant_coverage=null` 并给原因，`scan_yield` 另行报告；合成 listing 计数带 `source=sitemap_scan` / `synthetic=true`；`site_plan` 分别给出 scan/detail 次数并与 `request_attempts` 对账；`members_found` 为 Gloves 92 / Sutures 56；I-08 重复成员 PDP 请求=0，或显式记 deferred 并记录 148 次成本。 | `run_report.json` 字段断言 + 离线夹具 + README 口径复核。 |
| AC-22 | 当前 148 反查样本 148/148 `category_path` 非空（Gloves / Sutures 目标路径）且 `source=sitemap_scan`；未来 listing 行 `source=listing`；无法解析 path 的行失败并列出；README schema 与实际列一致；反查行不被表述为 PLP 证据。 | CSV 列检查 + README diff + 导出测试。 |
| AC-23 | 新 148 集 `--enrich-all` run 的 `products_attempted=148/148`；`title_coverage=relations_with_title/relations ≥0.95`；四态 `found/not_present/failed/not_attempted` 可核对；误填/覆盖/跨 SKU=0；新 run 的 CSV/报告/计划/manifest 同源；AC-15 状态另列，不因 AC-23 自动关闭。 | 新 `run_id` 产物 + 报告 + 交叉核对；若未执行则明确记 deferred，不得声称通过。 |
| AC-24 | `tests/test_docs_consistency.py` 在本地与 CI 通过；过期 run ID/计数/绝对路径/未索引 manifest 使其失败并指出字段；历史运行快照未被改写。 | 门禁命令输出 + 失败夹具（临时文件模拟过期值）。 |

### 8.3 发布门槛

- **P0（FR-29、FR-30 / AC-19、AC-20）**：在任何新的“当前交付”声明前必须通过；否则只能引用历史证据并标注缺口。
- **P1（FR-31、FR-32 / AC-21、AC-22）**：v1.12 交付必须通过；否则 `data/output/` 不得作为完整交付样本。
- **P2（FR-33、FR-34 / AC-23、AC-24）**：完整提交必须通过；AC-23 若因预算/凭据未执行，必须显式记 deferred，不得计入已通过证据。
- **AC-15/AC-23 关系：** AC-23 是 v1.12 的 148 集验收，不自动关闭 v1.11 的固定 89 集 AC-15；若用固定 89 集且满足 AC-15 条件，可作为 AC-15 证据单独登记，否则 AC-15 保持 deferred。
- **历史结论**：v1.11 的 AC-13（真实 LLM 对照）与 AC-15（正式 `--enrich-all`）仍为暂缓，不因本节新增需求而改写。

## 9. v1.13 部署工件需求与验收（2026-11-29）

本节闭合唯一实质性缺口：此前“部署路径”只存在于 README 文字中，容器镜像被列为选做（§1、NFR-05、ADR-0006），评审无法构建或运行。**范围仅限一个最小可执行容器工件**；CI 流水线、compose、K8s 清单与镜像仓库发布明确不在本节范围。工作包见 [实施计划](plan.md) §9，架构决策见 [ADR-0026](ADR.md)。

### 9.1 部署需求

| ID | 需求 |
| --- | --- |
| FR-35 | **可执行部署工件。** 仓库根目录提供 `Dockerfile` 与 `.dockerignore`：`FROM python:3.11-slim-bookworm`；`pip install --no-cache-dir .` 安装 `safco-agent`；`playwright install --with-deps chromium` 预装浏览器与系统依赖（`PLAYWRIGHT_BROWSERS_PATH=/ms-playwright`）；以非 root 用户 `uid 10001` 运行；入口 `ENTRYPOINT ["python","-m","safco_agent"]`，默认命令 `crawl --config config/crawl.yaml`；`/app/data`、`/app/runs` 为卷挂载点并在镜像内预建为该用户可写。README §4 给出 build/run/resume/`--reverse-scan --budget 10800`/`--llm` 的容器命令，§7 说明其生产演进。 |

### 9.2 补充运行约束

| ID | 约束 |
| --- | --- |
| NFR-13 | **容器运行边界。** 镜像内不得出现 `OPENAI_API_KEY` / `DEEPSEEK_API_KEY` 等凭据值，只能运行时通过 `-e` 注入（衔接 NFR-04 / NFR-12）；`ENV`/`ARG` 不得声明 `*_API_KEY`，Dockerfile 不得含密钥形状字面量。构建上下文排除 `.git`、`.venv`、`data/`、`runs/`、`tests/` 与工具缓存，只保留 `safco_agent/`、`config/`、`pyproject.toml`、`README.md`。容器化不改变 NFR-11 的单进程语义，也不引入新的并发模型；镜像规模以 Chromium 必需依赖为界。 |

### 9.3 补充验收

| ID | 通过条件 | 证据 |
| --- | --- | --- |
| AC-25 | 离线：`tests/test_deployment_artifact.py` 断言 Dockerfile 基镜像、Chromium 安装、非 root `USER`、`python -m safco_agent` 入口、无 `ENV/ARG` 密钥与密钥形状字面量；`.dockerignore` 排除本地状态且保留运行输入；README 含 build/run/卷/uid/运行时密钥命令。运行：`docker build` 成功，`docker run --rm IMAGE --help` 退出 0，镜像内 `playwright --version` 可用且 `id -u` = 10001；挂载卷后可写出导出目录。真实构建在无 Docker daemon 的主机上记 **deferred + 原因**，不得声称通过。 | 目标 pytest 输出、`docker build`/`docker run` 日志、`git grep` 密钥扫描（只报位置与结论）、README diff。 |

### 9.4 发布门槛

- FR-35 / NFR-13 / AC-25 与既有 AC-01–AC-24 并行生效；本节不降低任何既有验收。
- 离线门禁必须常绿；AC-25 的**运行**部分可因环境缺 Docker daemon 记 deferred，但离线部分不得 deferred。
- 历史运行快照、`config/crawl.yaml` 默认值、CSV 列与 SQLite schema 不因本节改变。
