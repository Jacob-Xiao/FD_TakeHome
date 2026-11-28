# Frontier Dental · Safco 产品目录 Agent 原型实施计划

**目标**　24 小时内交付可复跑的 Python 原型。发现 Safco 分类，遍历两个指定分类的列表页（PLP）与详情页（PDP），提取商品和变体，归一化写入 SQLite，并导出供评审打开的样例。

**版本** v1.11（2026-11-28）。§6 保留发布前修复，§7 按本次审查的 P0、P1、P2 和提交卫生登记 15 项反馈。§8 为 v1.12 修复计划，§9 为 v1.13 部署工件计划。

**状态**　规划与实施基线。本次评审依据为 [Take Home Test for AI team (final).pdf](Take%20Home%20Test%20for%20AI%20team%20(final).pdf)。开工时的 P0 站点探查已完成，证据见 [`p0_check.md`](p0_check.md)。

**目标分类**

- [Dental Exam Gloves](https://www.safcodental.com/catalog/gloves)
- [Sutures & Surgical Products](https://www.safcodental.com/catalog/sutures-surgical-products)

## 1. 交付范围

| 题目依据 | 本计划的交付与证据 |
| --- | --- |
| 第 1–2 页，运行原型并证明全站扩展路径 | 从站点发现分类，在同一次运行中遍历两个指定分类的**合规可达页面**（父分类 + 子分类第 1 页；P0 已确认禁止翻页）。交付报告分别记录每个分类的枚举范围、`compliant_coverage` / `total_published` 与失败。用发现结果验证可生成全站任务队列，在 README 给出部署、耗时和数据质量监控方案。 |
| 第 2–3 页，尽可能覆盖商品字段并文档化结构 | 逐字段定义来源和缺失处理。SQLite 支持查询，CSV 作为默认提交样例。对规则遗漏的包装字段，用真实 LLM 选择页面已有证据，并量化净增益。 |
| 第 3–4 页，Agent 分工与生产化思路 | 编排器组合导航、页面分类、抽取、校验及恢复模块。用事件、断点和测试展示各模块在真实流程中的作用。 |
| 第 4–6 页，可运行项目、README 和双分类样例 | A 为完整 Git 仓库，B 为英文 README，C 为两个分类的输出文件或数据库转储。样例保留分类归属和商品变体。 |

默认交付 CSV、运行报告和可生成 SQLite 的流程。PDF 第 3、6 页列举了结构化格式，并允许用输出文件或数据库转储提交样例。JSON、Excel 与额外 SQLite 转储按剩余时间选做；容器镜像自 v1.13 起为承诺交付（见 §9）。**基础抓取默认无密钥可复现（AC-01～AC-12）；项目交付还须提供启用 LLM 后的真实调用与数据增益证据（AC-13）**。题目列举的 LLM 使用是选做，真实调用是本项目主动承诺。

## 2. 站点证据与开工检查

**P0 已完成**（采样 2026-11-28 10:15–10:40 +08:00；完整证据见 [`p0_check.md`](p0_check.md)）。下表左列是旧版观察，右列是当次实测结论。

| 旧版观察 | P0 实测结论 |
| --- | --- |
| Magento 2 / Hyvä，PLP 由 Algolia 渲染。Gloves 约 92 个、8 页，Sutures 约 56 个、5 页。翻页集合有重叠，另有清仓推广卡。 | **成立**。`1-12 of 92`（8 页）、`1-12 of 56`（5 页）；点击 Next 后为 `13-24`，集合变化。**服务端 HTML 的 `/product/` 锚点为 0**（纯客户端渲染）；浏览器每页 13 个锚点 = 12 商品 + 推广卡 `/product/clearance-item`，该卡在两分类两页均现。**服务端 JSON-LD `#itemlist` 恰为 12 条且不含推广卡**，应作为权威商品集。 |
| sitemap 分类与商品子清单分别约 173、3,980 个 URL；Gloves 页面含子分类结构化数据。 | **成立**。`catalog.xml` = **173**，`products.xml` = **3,980**，两目标均在；Gloves 6 个子分类、Sutures 8 个；`#subcategory-list` 存在（数组形式，解析需兼容）。 |
| PDP 含 `ProductGroup`、`BreadcrumbList` 与变体 `offers`；规格块未见于抽样；存在动态推荐组件。 | **成立**。4/4 抽样均有；变体 5/5/2/3，含独立 SKU、价格、库存；pack size 在变体名内（`300/box`、`250/box`）；`<table>`=0、「Specifications/Additional Information」=0 → **抽样未见规格块**；推荐区两分类均 `found`（13 条链接，约 **7–8 秒/PDP**，需滚动触发）。 |
| robots 限制部分分页查询参数；查询参数分页不稳定；直连搜索后端失败。 | **成立且更严重**：Next 是 `<a href="?page=2">`，点击产生**整页导航** `GET …?page=2`，命中 `Disallow: /*?page=`；`/catalog/gloves/page/2` 与 `/p/2` 均 **404**；`?page=2` 服务端仍返回第 1 页那 12 条；`?p=2` 与 `?product_list_limit=all` 返回**同一组不可靠的 15 条**。**判定：不存在合规且有效的翻页路径**。 |

**P0 结论（据此调整后续设计）**

1. **禁止点击 Next**：该操作等于导航到 robots 禁止的 `?page=N`。导航器只允许无查询参数的分类/子分类 URL。
2. **合规枚举集**＝目标父分类第 1 页 + 各子分类第 1 页（均无查询参数）。据此可达上限：**Gloves ≈39/92（≈42%）**、**Sutures ≈50/56（≈89%）**。需要第 2 页的子分类：nitrile 61→6 页、latex 16→2 页、bone-grafting 14→2 页、surgical-blades 15→2 页。
3. **可选的目录补齐路径**为 `--reverse-scan`，用公开 `products.xml` 和 PDP `category` 核对归属。以 3,980 个 URL、1 请求/秒估算，约 **66 分钟请求下限**，实际还包含延迟、重试和收尾。反查结果有独立来源，验收见 §7。
4. **分别报告合规可达与公布目录覆盖**。`compliant_coverage` 衡量已入库或验证合并的可达商品比例；`total_published` 保留站点公布总数。已知分页阻止覆盖完整目录时，分类标 `partial` 并记录 `pagination_disallowed`，即使可达集合已处理 100%。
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
| Classifier | HTTP 状态和页面证据 → `PageType` | 优先识别拒绝访问和挑战页面，再根据主结构判定列表或详情。证据不足记 `unknown`。列表里嵌套的商品数据不改变页面类型。 |
| Extractor | `ProductRef` / HTML → `RawProduct` | `httpx` 获取 PDP，优先解析 JSON-LD，再解析已有 HTML。将仍需动态渲染的字段交给 Playwright，有界尝试并记录结果。 |
| Validator | `RawProduct` → `Product`、`Variant` 与校验结果 | 归一化并验证来源和必填字段。启用时，包装兜底只补经本地校验的空字段。重复商品写为一条主记录，保留所有列表分类关联。 |
| Retry / Recovery | 错误或中断 → 重试、熔断、降级或恢复决定 | 统一管理指数退避与抖动、熔断状态机（含半开探测）、运行级降级阶梯、**人工**分类停止（与自动熔断区分：人工停止不被 half-open 探测恢复）和续跑。存储层原子提交商品、关联与处理状态。 |

以 Python、Playwright、`httpx`、HTML 解析库、Pydantic、SQLite、标准库 CSV 和 `pytest` 为工作栈。配置集中管理目标分类、请求预算、超时、重试次数、最大页数、数据库和导出目录。优先固定实际验证过的依赖组合，并在 README 给出 Chromium 安装步骤。

### 分类枚举与覆盖

1. 读取公开 sitemap 的分类条目，以目标 URL 选择两类任务。PLP 提供子分类线索时记录发现关系，保持目标父分类的列表语义。
2. 等待商品网格和可用的结果范围就绪，读取分页控件（如有）。站点明确显示空分类时记录零结果；加载超时和空白网格单独报告。过滤推广容器后收集商品卡，保留原始链接及去重前计数。
3. **禁止点击 Next**（P0 证伪：Next 导航到 `?page=N`，命中 robots）。枚举范围限定为**目标父分类第 1 页 + 各子分类第 1 页**（均无查询参数）；对每页读取公布总数（如有）、记录范围与集合，并记录"合规可达集合"规模。可选 `--reverse-scan` 单独运行，从 `products.xml` 和 PDP `category` 归集，来源标 `sitemap_scan`；同报告中分别保留两类证据。子分类需要第 2 页时**到此为止**，以 `pagination_disallowed` 记入 `partial` 原因并保留可用样例。
4. 对账时分别记录页面公布总数（如有）、实际访问范围、有效卡片出现次数、分类内唯一商品数、推广卡、重复链接、已确认的 canonical 合并、详情成功数和失败 URL。公布总数与实际覆盖有差异时要解释成因；同一商品跨两个分类归入各自列表，商品主表按全局 canonical 并集计数。
5. 历史 `92`、`56`、`148` 只用于提示漂移。覆盖依据改为两套数：**`compliant_coverage`**（合规可达集合内已入库/合并的唯一商品数 / 合规可达集合大小）与 **`total_published`**（站点公布总数，如有）。另以合规可达商品数除以公布总数说明目录可达比例（Gloves 39/92、Sutures 50/56），报告中解释剩余差距。站点未显示总数时，以可复核的页面集合与商品终态作为证据，并注明"未提供总数"。

### 抽取

- 一级使用 PDP 的 `ProductGroup` 或 `Product`，处理 `hasVariant`、`offers`、图像和 `BreadcrumbList`。二级按字段检查已有 HTML 的标题、规格、变体表及包装文字。动态字段使用 Playwright 补齐，即使基础字段已经抽取成功。
- 推荐关系在两个分类都尝试。开工探查实测约 7–8 秒/PDP（含滚动触发）。按 `run5` 实测约 8.5 秒/PDP 估算，89 个合规取得的 PDP 串行富集约 12–13 分钟。快速复现与全站估算沿用抽样，双分类正式交付运行安排全量尝试（§7）。因预算或降级跳过时记 `not_attempted` 并说明原因。记录 `found`、`not_present`、`failed` 或 `not_attempted` 及尝试数、关系数与失败原因；检测到推荐区却抽到零条时抽样复核。范围外推荐只保留已观察到的链接，不递归抓取。
### LLM 包装归一化兜底（P5）

**基线**　P5 前的合规运行 `20261128T040307Z-284238` 有 89 个商品，包装字段为 63/89，缺失 26 个。两类都可找到规则遗漏的原文线索，例如 `50 pairs/box` 与同时出现容量、箱装件数的变体。包装字段的机会来自这些证据；规格与推荐继续走现有抽取。实施前先用同一批样本测出现有规则，并将简单、稳定的缩写和固定词序归入纯规则对照。以同一版确定性规则作为开启和关闭 LLM 两组的共同基线。基线来源见 [本次报告](data/output/run_report.json)。

**接入点**　`orchestrator._process_detail` 在 `classify()` 确认为 `DETAIL`，完成 `extract_product()`、已有动态补齐和 `validate_product()` 后，于 `commit_product()` 前运行兜底。普通包装写法继续由确定性规则处理。启用后只为仍缺 `pack_size` 且有明确包装原文的商品或变体询问模型。未知页、阻断、robots 拒绝、纯列表降级和无可用证据时零调用。导航、分类、请求控制继续由现有规则执行。

**证据与写入**　把同一商品的已裁剪包装文案、候选 ID 和本地分配的变体标签发给模型。模型从候选中选择，或明确弃权。Pydantic 校验输出，再由本地校验候选存在、同商品或同 SKU、原文可定位、单位与正整数匹配且无冲突。最终值从本地证据构造。保留原始包装级别，区分成对数量、单件数量、容积与外箱数量。商品组已有值保留；未填的商品组只有在证据明确适用于整组或全部相关变体一致时才补齐。失败或弃权保持空值，继续入库和导出。详细契约见 [ADR-0020](ADR.md)。

**验收样本**　固定一份来自双分类公开 PDP 的人工标注集。样本包含真实漏抽、有值无需补齐、不同包装层级、容积或尺寸干扰、跨 SKU 冲突和无证据。关闭与启用模式使用相同输入、同一验证和导出链路。以调用记录、正确补齐的 SQLite / CSV 行、误填数和实际耗时交付数据增益，标准见 PRD AC-13。纯 API 连通性检查单独记录。

**实施边界**　预计仅涉及 `safco_agent/config.py`、`llm.py`、`orchestrator.py`、`storage.py`、`cli.py`、`config/crawl.yaml`、README 与针对性测试/最小化夹具。复用 `httpx`、Pydantic、运行事件和现有记录，保留 CSV 列、SQLite 表结构、历史快照和站点请求策略。供应商、预算、降级和脱敏由 ADR-0020 定义。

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
| 请求控制 | 启动和续跑时重新读取 robots。批准每个内容请求及重定向目的地后才发送，受控 HTTP 和浏览器接收日志分别验证，详见 §6 与 ADR-0009。规则无法可靠确定时停止受影响路径。初始每主机每秒 1 次主动抓取，浏览器串行，逐步按站点响应降速。 |
| 重试与失败 | **可重试集**：408、425、**无 `Retry-After` 的 429**、500/502/503/504，以及**临时性**网络与握手失败（连接超时/重置、临时 DNS 失败、可重试的 TLS 握手失败）。**不重试**：证书校验失败、400/401/403/404/410/501/505、挑战页、robots 拒绝。**429 排他规则**：带 `Retry-After` → 记 `deferred`（`retry_at` 封顶至 `run_deadline`），**不走重试**、不计入熔断失败；无 `Retry-After` → 走统一退避重试。**参数**：最多 3 次尝试（首次 + 2 次重试）；`delay = min(8s, base × 2^(attempt−1) × U[0.75, 1.25])`，base = 1s。404 记 `gone`；403 或挑战页记 `blocked` 并**立即同时 open 分类与主机**。每次尝试记录序号、阶段、脱敏 URL、原因和终态（脱敏规则见 NFR-04）。 |
| 熔断与恢复探测 | 作用域为**主机**与**分类**两级，状态机 `closed → open → half-open → closed`；**主机门禁优先**（主机 open 时禁止任何分类发送与探测）。**触发**：分类连续失败 5 次、主机连续失败 10 次，或 403/挑战页立即 open。**计数单位 = 逻辑请求终态**：一次 URL 的全部重试完成后，失败计 1 次、成功清零；`gone`/400/401/**404**/410/robots 拒绝不计入也不清零。**open 期间不发送请求**，记 `circuit_open`，该分类按 `partial` 报告，运行继续其他分类。**冷却**：分类 5 分钟、主机 10 分钟；重复 open 翻倍、上限 30 分钟且**倍数 ≤16**（取先到），触顶后维持上限继续探测。**half-open**：单进程内互斥、**探测租约写入 checkpoint**、只放 **1 个探测且禁用重试**；**成功判据 = 完成一次有效往返且状态码 ∉ {403, 429, 5xx}、内容非挑战页** → `close` 并清零计数与冷却倍数；失败 → 重新 `open` 并翻倍冷却，**不再累加普通计数**。**嵌套作用域**：主机探测成功连带关闭因该主机 open 的分类；分类探测不关闭主机。`epoch` 随 checkpoint 持久化，旧代结果不回写。**挑战页判定**：403/429 且命中特征集（挑战路由或约定 body 特征）；无法判定时退化为"403/429 即阻断"。 |
| 运行级降级 | 四级阶梯 `D0 → D1 → D2 → D3`，由**唯一归约器**在每次事件后计算满足条件的**最高**目标级别（`D3 > D2 > D1`），允许跳级并记 `skipped_levels`。**度量**：`剩余预算` = (run_deadline − now) / 初始总预算；`完成率` = 已终结计划条目 / **初始计划条目**。**D0** 完整。**D1** 关闭富集：剩余预算 <50% **且** 完成率 <40%（纯资源条件，**不使用主机 open**）；停用动态补齐与推荐，记 `not_attempted`/`degraded`。**D2** 仅列表：详情失败率 ≥50% 且详情逻辑请求 ≥10（分母排除 400/401/404/410/robots；分子含重试耗尽/5xx/网络失败 + 403/挑战页；聚合键 = 主机；窗口 = 本轮累计），或详情作用域 open；字段标 `source=listing`。**D3** 最小收尾：全部剩余可执行工作均不可执行，或剩余预算 <20%；关闭 admission、有界等待在途、原子写 checkpoint。**回升规则（消除瞬时固化）**：**预算类**降级同一运行内不可回升（sticky）；**失败率/熔断类**在条件消失后可带滞回回升（连续 3 次评估不满足才回升）；`resume` 按当次预算与完成率重估。**仅列表 open 且详情可用时不降级**：保留详情路径，列表标 `partial`（`circuit_open`）。降级不得删除已成功记录。 |
| 断点恢复 | SQLite 同时保存业务数据和运行进度。分类翻页时先提交商品任务及当页状态；详情阶段在同一事务内提交商品、子记录及任务完成状态。续跑复用 `run_id` 与配置快照，从头重走需要恢复的 PLP，跳过已保存的详情任务。 |
| 幂等与去重 | 稳定键和 `UPSERT` 保证重复运行不增重复行。在固定夹具上比较归一化业务字段与子集合。线上价格、库存或分类变化单独记录；截断与失败不触发全局删除。 |
| 日志与数据质量 | 日志分四层并明确权威性（详见下方「日志与可观测性（设计）」）：`request_attempts`（每次尝试）、`run_events`（阶段与状态变迁）、`run_report.json`（对外汇总）、控制台/文本（辅助、非权威）。报告以尝试数和有效行数明确计算分母，跟踪覆盖率、重复率、变体数、字段缺失率、推荐采集状态、HTTP 错误与实际请求控制结果。跨运行对比突变时保留例子和可复核 URL。 |
| 配置和密钥 | 基础运行无需密钥。启用 FR-23 后只从 `OPENAI_API_KEY` / `DEEPSEEK_API_KEY` 读取凭据。仅发送最小化的公开包装证据，按 ADR-0020 记录脱敏统计。失败时保留规则结果。 |
| 部署路径 | README 说明从本地 CLI 迁移到带 Chromium 的定时容器任务。先维持按主机限流，再拆分发现、富集和导出；较大运行可迁移到持久队列、共享存储和集中监控。v1.13 起提供可执行 `Dockerfile` 与 `.dockerignore`（见 §9 / ADR-0026）。 |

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

**P3 最小可行子集（排期兜底）**：若 P3 的 4 小时不足，先交付**主机级熔断 + D1/D3 两级**（探测复用既有重试路径的禁用重试分支），在 24 小时内按剩余工时重排分类级熔断与 D2，显式记录对 P5 验收的影响。**里程碑完成 ≠ 发布验收通过**：任何被省略的能力都必须使**发布门禁（AC 全集）保持失败**，并在报告与 README 标注"部分实现"，不得声称完整。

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

**与本设计的实施状态（v1.9，2026-11-28）**：标准库 `logging` 文件输出、`request_attempts.duration_ms`、`logs` / `report` 子命令均已实现，并有 `tests/test_logging.py` 覆盖；`runs/*/logs/crawl.log` 为可选 JSONL tee，非权威。v1.11 仍需补齐的项见 §7（文档一致性、CLI 契约、数据清洗等），实现前不得在报告中声称已完成。

全站证明采用同一发现与调度路径。对 sitemap 发现的分类生成可检查的任务计划，使用两类实测的页数、页面耗时、唯一商品 / 分类关联比例、限流和重试估算，分别报告列表、HTTP 详情和浏览器补齐的运行时间与成本。启用 LLM 的产线情景另列合格候选率、调用率、token 与估算费用，不纳入默认无密钥的运行成本。尚未测得的参数给区间及假设。测试配置还能通过同一入口加入一条额外分类夹具。README 说明增量刷新、重放和按分类重试如何接入。

## 6. 排期与验收

| 阶段 | 小时 | 完成条件 |
| --- | ---: | --- |
| P0 · 复核站点与确定基线 | 2 | **已完成**（证据见 §2 与 [`p0_check.md`](p0_check.md)）：发现 173/3,980、两分类 92/56、推广卡、PDP/变体/推荐耗时、robots。**确认 Next 翻页违规且无合规替代**，据此限定枚举范围，分别记录可达集合与目录覆盖。 |
| P1 · 跑通最小闭环 | 4 | CLI 对每类至少一页跑通发现、分类、详情、校验、入库及导出，并通过离线闭环验收。 |
| P2 · 合规枚举与变体 | 5 | 完成双分类**合规枚举**（父分类 + 子分类第 1 页；**禁用 Next**）与推广卡剔除，保留 `compliant_coverage` / `total_published` 对账。覆盖变体、包装和其他 PDF 字段。 |
| P3 · 恢复、数据质量与动态补齐 | 4 | 断点恢复、请求控制、并集对账、重复运行、**熔断状态机与 D1–D3 降级**通过离线验收（含 `open` 期间零发送、half-open 单探测、`open→close` 回填、checkpoint 原子写与续跑冷却延续）。若 4 小时内不足，按 §5「P3 最小可行子集」降级交付并在报告中标注。双分类完成规格与推荐抽样和有界补齐。 |
| P4 · 样例运行与交付 | 5 | 按 README 在干净环境执行，生成双分类样例和报告，逐项核对交付和完整变更。 |
| P5 · LLM 包装兜底 | 4 | 在原机动额度内完成接入、最小回归和真实调用对照，按 AC-13 验收。额外格式与自动分类先让位于主线及该验证；容器自 v1.13 起为承诺交付（§9）。 |
| **总计** | **24** | P0–P4 共 20 小时，P5 使用原先的 4 小时机动额度。 |

### P5 排期（含在 24 小时内）

| 任务 | 小时 | 完成证据 |
| --- | ---: | --- |
| 冻结双分类对照样本 | 0.5 | 人工标注可核对原文、预期包装或预期弃权，锁定纯规则基线。 |
| Provider 适配与故障回退 | 0.75 | 双 provider 的请求、超时、单次切备与配置兼容由 mock 验证。 |
| 接入与可追溯写入 | 1.25 | 已验证详情的候选选择、边界校验、正常提交和日志汇总。 |
| 回归、真实对照与交付说明 | 1.5 | 受控端到端红→绿，相关回归，真实 API 对照与 README 复现说明。 |
| **合计** | **4** | 到时间上限按实际登记 AC-13。缺密钥、调用失败或没有正确补齐时，记录未通过或受阻。 |

**P5 与 `run5` 证据（2026-11-28）**　[P5 对照](runs/p5_comparison.json)记录同一双分类集合和相同请求边界下，商品包装由 71/89 升至 74/89，新增 3 个商品字段和 21 个变体字段，调用经操作者网关。[run5](runs/run5_full_enrichment_llm/output/run_report.json) 使用官方端点，OpenAI 返回 HTTP 429，DeepSeek 成功采纳 3 次，写入同样的 3 个商品字段和 21 个变体字段。新增变体值均为名称中已有的 `50 pairs/box`。这些产物是已有调用与写入的证据。相对修正后规则的增量，以及修正后的标注误填率，按 AC-13 重新验证。

### 审查后修复顺序

前三项是基础发布验收的前置条件。逐跳检查已有实现及测试；重导隔离（按 `run_id` 持久化报告快照）与包装规则（`N-pack`、`N pairs/box`、组包装仅在变体一致时汇总）已实现并有离线红→绿夹具。第四项在包装规则通过后进行，决定 LLM 增强验收；真实调用与数据增益分别登记。真实反查、`run5` 固定输入重放与正式双分类全量富集运行仍待产物。原 24 小时排期作为题目预算基线，后续工作按剩余时间安排。

| 顺序与优先级 | 审查发现及后续改动边界 | 验收条件 |
| --- | --- | --- |
| 1 · 最高 · 重定向检查 | 此前请求汇总依赖初始 URL。当前已有 HTTP 与 Playwright 发送前检查及测试，仍需复跑回归并复核运行报告的逐跳发送证据。FR-14、ADR-0009。 | AC-05。逐跳检查目的 URL 的站点规则、分页限制和可执行性；测试正常相对地址、多跳、跨主机规则差异、禁止分页、缺失 `Location` 和循环。受控 HTTP 与浏览器测试在实际接收端断言禁止目标收到 **0** 次请求；允许、拦截与实际发送可分别复算。 |
| 2 · 高 · 重导报告串轮 | `cli.py` 中 `export` 从共享目录读取现有报告，`export_run()` 的 CSV 则从指定运行快照重建。修复集中在报告按 `run_id` 保存、选取和导出。FR-11、ADR-0006、ADR-0010。 | AC-04。同目录先出 A 再出 B，重导 A 后三份 CSV、报告、站点计划均可对账至 A；B 的运行记录可重导。共享目录只剩 B 的报告时，优先恢复 A 的完整快照；若旧运行 A 没有完整证据，只导出 A 的可恢复事实并显式标记缺项。重导零抓取、零 LLM 调用。 |
| 3 · 高 · 包装漏抽 | `parse_pack_size()` 漏掉 OraSoothe 的 `5-pack` / `25-pack`，旧标注将其当负例。先修 `util.py` 的确定性解析，再核对 `extract.py` 和 `validator.py` 的商品组及变体归属，按源证据改正标注。FR-08、ADR-0007。 | AC-03。关闭 LLM 时，SKU `5690102`、`5690106` 分别写入 `5/pack`、`25/pack`；`5106359` 的 `3.4 oz` 仍是容量，`pack_size` 留空。不同变体数量不得借给彼此或冒充商品组统一包装。明确的 `50 pairs/box` 走规则且保留 `pairs` 单位。 |
| 4 · 中 · LLM 对照验证 | `run5` 新增都是同一简单写法。现有真实用例从部分导出字段重建对象，正例走模型，负例和控制样本只检查候选为空。重新标注并冻结双分类公开详情片段，通过同一正常抽取、校验、写入与导出入口做对照。FR-23、ADR-0020。 | AC-13。关闭和开启使用同一修正后规则、同一输入及配置，只有 LLM 开关不同。至少一项相对新基线的正确净增益来自真实 API，并可在 SQLite 与 CSV 对账；错误填充、覆盖已有值和跨 SKU 归属均为 **0**。无正确净增益记未通过，缺凭据记受阻。 |

后续实施逐项先保存失败证据，再用同一断言验绿。优先运行 `tests/test_fetch.py`、`tests/test_compliant.py`、`tests/test_pipeline.py`、`tests/test_llm.py` 的相关用例，再跑 `python -m pytest -q` 与完整 diff 审查。真实对照按 `RUN_LLM_LIVE=1` 单独执行 `tests/test_llm_live.py`。本次只更新方案，修复和新增验收均未执行。

### 验收证据

| 检查 | 通过条件 |
| --- | --- |
| 运行闭环 | 从干净环境按 README 安装并启动，两个分类各有可核对的真实商品、分类关联、运行报告与可打开的 CSV。抽样从列表页追到详情、SQLite、导出。 |
| 分页与覆盖 | 每类报告合规可达集合已处理比例、`total_published` 和唯一引用终态。已知分页受限的分类即使 `compliant_coverage=1.0` 仍须标 `partial` / `pagination_disallowed`。推广卡未进入导出。 |
| 字段与变体 | 商品必填列完整，公开价格可解析，变体 SKU 可回溯原页。对人工挑选的多变体样本核对可见 SKU 集合、包装和价格。12 个字段均在输出结构或关联记录中体现，抽样比较有来源值与输出，并统计缺失原因。 |
| 数据一致性与恢复 | 固定夹具下重复运行，业务行、分类关联和变体一致。模拟中断后恢复，同一运行的最终结果与无中断运行一致。检查唯一约束和外键，并将导出与当前运行的 SQLite 查询结果对照。 |
| 请求与故障 | 验证 robots 禁止的 URL 不到达实际发送边界，覆盖分页和重定向场景；夹具覆盖超时后恢复、429、提前终止和推广卡。夹具另需覆盖：连续失败触发 `open`、`open` 期间发送计数为 0、half-open 单探测（禁重试）成功与失败、`open→close` 后的**回填**、D1/D2/D3 各自触发与跳级记录、D3 的 admission 关闭与原子 checkpoint、以及 `resume` 后熔断冷却延续与降级级别重估。保留真实运行的允许、拦截和错误汇总。 |
| LLM 包装兜底 | AC-13 要求至少一次真实 API 响应经本地校验后产生可在同一次运行 SQLite 与 CSV 中复核的正确补齐。固定样本比较净增益、误填、耗时与 token。禁用、无密钥及故障路径可稳定回退。 |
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

修正后的纯规则与双分类夹具通过离线验收后，按 README 从环境注入凭据，再执行 AC-13 的真实对照。以下命令是现有入口，测试内容按本节修订：

```powershell
$env:RUN_LLM_LIVE = "1"
python -m pytest tests/test_llm_live.py -q
python -m safco_agent crawl --config config/crawl.yaml --llm
```

验收对照使用同一批固定公开详情片段、真实 provider 与隔离的 SQLite / 导出目录。`crawl --llm` 用于新的线上运行；续跑使用该运行的配置快照。普通离线测试默认不访问 provider。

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

## 7. 审查反馈与实施计划

§6 的发布前验收继续有效。这里的 P0、P1、P2 沿用本次审查优先级。新行为用新 `run_id` 验证，保留既有运行证据。此处时间估算供安排剩余工时，题目总预算仍按 §6 的 24 小时记录。

| ID | 优先级 | 问题 | 实施顺序与改动范围 | 验收 |
| --- | --- | --- | --- | --- |
| OBS-01 | P0 | #1 | 先更新 README 开头与报告摘要。写清 Gloves 缺的 53 个和 Sutures 缺的 6 个属于公布目录差额，说明分页边界及可选 `--reverse-scan`。再补扫描进度、失败和归属对账，涉及 Navigator、Orchestrator 及测试。 | AC-14。反查已有工作区代码与日志，完成状态须看最终归属对账和输出，启动日志只证明开始。 |
| OBS-02 | P0 | #2 | 在按需全量富集的交付运行中覆盖两分类合规取得的商品。扩展推荐卡标题读取，优先卡片可见标题，回退 `img alt`、`aria-label`。先验证已重定向的页面仍遵守 §6 请求控制。 | AC-15。`run5` 基线为 4/89 个商品有关系，52 条关系均无标题。重新核对各商品终态、有效关系数、标题率与耗时。 |
| OBS-03 | P0 | #3 | 在结构化展示文本进入归一化前解码一次，覆盖名称、描述与变体名称。HTML DOM 已解码的内容只做空白整理，保留原始 URL、身份键和旧运行快照。先于包装回归及 LLM 对照。 | AC-16。`run5` 固定输入重放时，基线 154 条变体名、1 条描述的已知实体残留清零，SQLite、CSV 一致。 |
| OBS-04 | P1 | #4、#7 | 保留 `--max-pages` 及配置键，接入 Playwright 和服务端枚举，值表示每个目标分类最多访问多少个首屏，包含父分类。统一 CLI 帮助、配置与说明；移除已无调用面的 `api` 策略分支。 | AC-17。`--max-pages 1` 仅访问父分类，2 再加一个子分类；两种列表策略均受限，提前结束标 `partial`，禁止分页规则继续生效。 |
| OBS-05 | P1 | #5、#7、#8 | README 绑定测试记录的提交、命令与 `passed/skipped`，按产物注明 `data/output` 与 `run5` 独立的估算。旧 `api` 记录沿用历史标签；当前 `runs/README.md` 已移出早期实验的行。 | AC-17。60 与审查时报告的 80+1 都是历史数字；发布时以当次 pytest 为准。1.93/10.09 小时属基础样例，2.46/11.28 小时属 `run5`，如引用则标各自来源和假设。 |
| OBS-06 | P1 | #6 | 保持 SQLite 与 CSV 原列。README、PRD 写清 `page` 和 `position` 的枚举槽位语义，补一个带缺号的实际示例。 | AC-16。父分类槽位 1，子分类自 2 起；`position` 为该槽位内卡位。去重可使 Gloves 的导出缺槽位 5。反查关联单独按其来源解释。 |
| OBS-07 | P2 | #9 | 将归一化记录的字段状态键清单统一至对外契约，通过现有 `extract` / `validator` 收口。 | AC-16。新输出 `field_states_json` 恰有 12 个题目字段，包含 `product_name`，无 `name`。 |
| OBS-08 | P2 | #11 | 固定 Ruff 版本、规则及审查命令后重建基线，优先清可证明的未用项与导入规范。对异常处理改动逐条回归。Type check 可单独评估。 | AC-18。记录 Ruff 与 pytest 实测摘要和未解决项；153 条仅作历史审查基线。 |
| OBS-09 | P2 | #12 | 在报告按 SKU 统计不同商品组复用，附商品 URL 和关键字段是否一致。保持现有商品与变体唯一键。 | AC-16。用 `4180087` 对照两商品组，在回放中出现一条共享 SKU 提示且两条变体均保留。 |
| OBS-10 | P2 | #13 | 复用已有 `OutOfStock` 夹具，从归一化追到 SQLite 和 CSV；补 `unknown` 用例，报告分别给出商品、变体的库存分布。 | AC-16。固定夹具证明两条分支；真实样例按实际分布报告，`run5` 的 89/553 均为 `in_stock`。 |
| OBS-12 | P2 | #10 | 审核 `request_json`、`is_neutral` 导入、`parse_listing_cards` 测试用途和 `allow_retry` 形参/赋值。只清理无调用面或由现行入口承担的部分。 | AC-17。调用点核对后再清理；保留等价推广卡、拒绝路径及半开探测单次发送回归。 |
| OBS-11 | 提交前 | #14、#15 | `runs/README.md` 和 `run5` 已入 Git；本地 `.ax-code/`、`ax-code.json`、`ax-code.json.lock.guard` 及旧启动脚本已忽略并未跟踪。剩余工作是核对发布包引用、候选提交凭据扫描及启动脚本的静态审查。 | AC-18。从干净签出可定位同一次运行的报告、三份 CSV、计划及 manifest。逐项检查候选提交与本地忽略路径，扫描输出只给位置与结论。 |

**执行顺序**　先前置覆盖说明，随即处理实体解码和推荐标题。§6 的重定向回归、重导隔离与对应修复完成后，再出新的双分类全量富集样例。可选反查先验提前停止和非成员排除，再视时间与请求窗口验证完整覆盖。P1 对齐参数与证据，P2 针对性处理，提交前复核清单与脱敏。`run5` 和反查已有日志均作为只读基线。

**复验方式**　后续实施先以同一夹具记录失败，再修复并重跑。相关套件为 `tests/test_compliant.py`、`tests/test_fetch.py`、`tests/test_redirect_checks.py`、`tests/test_reverse_scan.py`、`tests/test_pipeline.py`、`tests/test_v111.py`、`tests/test_export_isolation.py`；最后跑 `python -m pytest`、`python -m ruff check .`、`git diff --check` 与完整变更审查。v1.11 工作区实测：`116 passed, 1 skipped`；Ruff `0.17.5`、规则 `E4,E7,E9,F`，全部通过。报告、README 和 CSV 的验证分别关联对应提交或 `run_id`。真实反查已完成（历史证据，2026-11-29 前；`20261128T120928Z-a03b77`：3,980 尝试 / 3,979 判定 / 1 未判定；148 成员 = 92 + 56；因 `/product/plaque-zapper` 重定向循环保持 `partial`）；`RUN_LLM_LIVE=1` 对照与正式 `--enrich-all` 全量富集仍待执行，且不作为本次 v1.11 已通过证据（2026-11-28 暂缓验收；提交 a65e13c 的 `data/output` 为 sample 模式）。

## 8. v1.12 修复计划：交付一致性与字段状态（2026-11-29；WP-01–WP-05/WP-07 已实施，WP-06 运行 deferred）

> **状态（2026-11-29 更新）：已按用户指示实施 WP-01 → WP-05 与 WP-07。** 新增 `tests/test_v112.py` 与 `tests/test_docs_consistency.py`，全量 `pytest` 为 `139 passed, 1 skipped`、Ruff `E4,E7,E9,F` 全绿。`47d3c9` 的 CSV/报告/快照保持只读；`data/output/` 现仅保留当前 run 产物、`manifest_index.json` 与 `archive/` 下的历史 manifest。**WP-06 的 v1.12 `--enrich-all` 新 run 未执行，记为 deferred**；未执行项不得计入已通过证据。任何修复都不得删除或放宽现有测试。

### 8.1 触发证据

只读复核当时的基线 `data/output/`（run `20261128T154736Z-47d3c9`，148 产品 / 810 变体）与全部功能代码/测试后，确认 14 项问题。历史运行 `20261128T120928Z-a03b77` 仅作为历史证据保留，不再作为“当前交付”引用。

**Run 生命周期：** `47d3c9` 是不可变基线（其快照、CSV、报告、manifest 只读保留）；v1.12 修复后的交付必须使用新 run（记为 `20261128T193826Z-dc0c57`，实现时生成），不得把旧快照的重导结果冒充新 run。`20261128T193826Z-dc0c57` 产物已验证，当前指针为 `20261128T193826Z-dc0c57`；`47d3c9` 仅作不可变基线保留在 archive。

| ID | 问题 | 证据 | 严重度 |
| --- | --- | --- | --- |
| I-01 | 文档 run ID 漂移（历史 ID 未标注） | 实际为 `47d3c9`；README §4/§10、`runs/README.md`、PRD §7、ADR-0021/0022/0024、plan §7 仍写 `a03b77`；README 顶部与正文自相矛盾 | 中高 |
| I-02 | `unit_pack` 值-状态矛盾 | 35/148 产品 `pack_size` 非空但 `field_states_json.unit_pack.status=missing`；35/35 的全部变体包装非空且与产品值一致 | 中 |
| I-03 | `product_categories.csv` 归属字段缺失 | `category_path` 148/148 为空；无 README 声称的 `source=sitemap_scan` 列 | 中低 |
| I-04 | 默认命令不能复现当前样例 | `config/crawl.yaml` 默认 `reverse_scan=false`、`budget=5400`；当前 run 快照为 `true`、`10800`；README 主命令走首屏枚举 | 中 |
| I-05 | 反查覆盖率自指 | `compliant_total` 等于扫描自身找到的成员数，`compliant_coverage=1.0` 循环；报告 `published_total=null` | 中低 |
| I-06 | 输出目录混放多个 run | `data/output/` 同时有 284238 / a53fc6 / a03b77 / 47d3c9 四个历史 run manifest | 低 |
| I-07 | 反查 listing 计数为合成值 | `pages_visited=1`、`listing_pages=1`、`subcategory_pages=1`、`cards_raw=92/56` 非真实列表页观测 | 低 |
| I-08 | 成员 PDP 重复抓取 | 3,980 扫描 + 148 成员详情 = 4,128 detail 请求；扫描阶段已抽取过 | 低 |
| I-09 | 站点计划估算口径不符 | `site_plan.json` 写 173 listing / 3,980 detail；本次实际 0 listing / 4,128 detail | 低 |
| I-10 | 测试计数漂移 | README/PRD 写 116 passed + 1 skipped；实测 117 passed + 1 skipped（118 collected） | 低 |
| I-11 | 报告含本机绝对路径 | `run_report.json.logging.file` 为 `C:\Users\30583\...`，不利于干净环境/隐私 | 低 |
| I-12 | 交付样本字段覆盖薄弱 | specs 0/148、alternatives 4/148；AC-15 的 `--enrich-all` 仍为 deferred | 中低 |
| I-13 | 全部库存均为 in_stock | 148 产品 / 810 变体全 `in_stock`；代码有 `out_of_stock` 夹具但真实样本无区分度 | 观察项 |
| I-14 | 当前输出未体现 LLM | `run_report.json.llm.enabled=false`、tasks=0；P5 证据在 `runs/p5_*`，需评审另开 | 观察项 |

### 8.2 编辑契约

- **本轮允许修改**：`plan.md`、`PRD.md`、`ADR.md`（仅追加/更新计划与验收文本）。
- **后续代码白名单（经用户批准后）**：`safco_agent/validator.py`、`safco_agent/orchestrator.py`、`safco_agent/export.py`、`safco_agent/navigator.py`、`safco_agent/cli.py`、`README.md`、`runs/README.md`、`tests/`（含新增 `tests/test_docs_consistency.py`）与最小夹具。`config/crawl.yaml` 默认值保持不变，因此不在本轮修改白名单内。
- **冻结面**：SQLite schema（本计划不需要 migration）、公共 CLI 命令、`models.py` 公共模型、`fetch.py`/`retry.py`/`circuit.py`/`degradation.py` 的请求与恢复语义、现有 CSV 列（只允许新增列，不重命名/删除）。
- **不做清单**：不重爬全站、不新增 provider、不重构无关模块、不升级依赖、不全量格式化、不改历史运行快照的证据含义。

### 8.3 工作包

- **关联**：需求与验收见 [PRD.md](PRD.md) §8（FR-29–FR-34 / AC-19–AC-24）；架构决策见 [ADR.md](ADR.md) ADR-0025。

| WP | 优先级 | 覆盖 | 根因与最小修复 | 红测 | 验收 |
| --- | --- | --- | --- | --- | --- |
| WP-01 字段状态一致性 | P0 | I-02 | `validator.py` 在 `pack_size` 最终由“全部变体非空且一致”聚合后，未回写 `fields["unit_pack"]`；仅在最终值为空时保持 `missing`，非空时写 `observed` + `source=jsonld_variants`（或 `variant_aggregate`） | 新增 `test_group_pack_state_is_observed_after_variant_aggregation`；新增 `test_report_unit_pack_observed_equals_csv_non_empty` | 当前样本 0 行“值非空但 missing”；报告 observed=114 / missing=34（或按新样本重算），与 CSV 非空数一致 |
| WP-02 交付证据与复现 | P0 | I-01、I-04、I-10 | `47d3c9` 作为不可变基线；v1.12 修正交付使用新 run（`20261128T193826Z-dc0c57`）；历史 `a03b77` 标注为历史；README 增加精确复现命令（`crawl --reverse-scan --budget 10800`），config 默认保持不变；测试计数绑定 release 提交与命令，117+1 仅为基线 | `test_docs_reference_current_run_and_actual_test_count`（可用轻量脚本/测试）；`rg` 清单检查 | README/PRD/ADR/plan/runs README 无未标注的 `a03b77`；测试计数与 release 提交实测一致（关系式，不写死 117）；干净环境可复现 |
| WP-03 输出目录与报告卫生 | P1 | I-06、I-11 | `data/output/` 增加 `manifest_index.json`（run_id/path/sha256/item_count/generated_at/type）；非当前 run 的 manifest 移入 `data/output/archive/`，不得写入历史 run 目录；`logging.file` 改写相对路径/仅文件名；报告保留 `run_id` 归属 | `test_output_manifest_inventory_is_single_run_or_indexed`；`test_report_has_no_absolute_local_path` | `data/output/` 只含当前 run 或 `manifest_index.json` 索引；索引覆盖全部文件且无未索引产物；报告无绝对/盘符/UNC 路径 |
| WP-04 反查覆盖语义 | P1 | I-05、I-07、I-08、I-09 | 报告新增 `coverage_basis`、`members_found`、`compliant_reachable`、`published_total`、`scan_yield`；反查无独立公布分母时 `compliant_coverage=null`，只在 listing 模式用命名分母计算，禁止 `members/compliant_total` 自指；合成 listing 计数标 `source=sitemap_scan` 并标 `synthetic=true`；站点计划分别报告 scan/detail 实际次数；复用扫描阶段已抽取的 PDP，I-08 为二选一：重复请求=0，或显式记 deferred 并记录 148 次成本 | `test_reverse_scan_coverage_basis_is_not_self_referential`；`test_reverse_scan_listing_counters_are_labelled`；`test_site_plan_uses_scan_and_detail_counts` | 报告能解释 92/56（Gloves 92 / Sutures 56 成员）；无 `published_total` 时 `compliant_coverage=null` 并给 `scan_yield`，不得声称 published 100%；`pagination_requests=0` 仍成立；3980 sitemap / 3979 judged / 1 undetermined / 4128 detail attempts 与 `request_attempts` 对账；I-08 重复=0 或显式 deferred |
| WP-05 类目归属导出 | P1 | I-03 | `orchestrator` 在 reverse-scan/listing 两条路径回填目标 `CategoryRef.path`；`export.py` 为 `product_categories.csv` 增加 `source` 列（`listing` / `sitemap_scan`），`category_path` 必须取目标类目路径；无法解析则失败并记录；`page`/`position` 对反查行允许空或标 `synthetic` | `test_product_categories_csv_has_source_and_category_path`；`test_reverse_scan_rows_are_not_plp_evidence` | 当前样本 148/148 `category_path` 非空（目标路径已知）且 `source=sitemap_scan`；README schema 与实际列一致 |
| WP-06 全量富化证据 | P2 | I-12、I-14 | 用新 `run_id` 执行 `--enrich-all`（当前 148 集），报告 `products_attempted`、关系数、标题覆盖率、specs/alternatives 四态（`products_attempted`=该 run 唯一成员 PDP 数；`title_coverage`=`relations_with_title/relations`；四态=`found/not_present/failed/not_attempted`）；LLM 保持可选，不将 P5 证据混入当前 run；AC-23 不自动关闭 AC-15 | 复用 `test_full_enrichment_attempts_every_unique_pdp` / `test_sample_enrichment_stays_bounded`；新增报告字段断言 | `products_attempted=148/148`；`title_coverage ≥ 0.95`（`relations_with_title/relations`）；specs/alternatives 不再以“未尝试”掩盖站点事实；新产物独立；AC-23 与 AC-15 状态分列 |
| WP-07 观察项与门禁 | P2 | I-13、I-14、I-01/I-10 回归 | 在 README 数据质量节说明“全 in_stock 是站点观测而非代码默认”；保留 LLM 可选说明；新增 `tests/test_docs_consistency.py` 把 run ID/测试数/产物清单纳入门禁 | `test_docs_consistency_gate_fails_on_stale_run_id`（用临时文件模拟） | 门禁比较 docs 与 release 实测计数（关系式），可重复；失败时指出具体过期字段；不修改历史快照 |

### 8.4 执行顺序与门禁

1. **Stage 0（本轮）**：仅评审并批准本计划；不改代码。
2. **Stage 1（P0）**：WP-01 → WP-02。先红后绿；每完成一个 WP 跑目标测试 + 全量 `pytest` + `ruff`；更新 README/PRD/ADR 的当前 run 与测试数。
3. **Stage 2（P1）**：WP-03 → WP-04 → WP-05。`47d3c9` 只读保留；WP-03/04/05 的代码变更后用新 run（`20261128T193826Z-dc0c57`）产出修正交付；若仅能从旧快照重导且无法生成新字段，不得把重导结果标为 v1.12，必须新 run。
4. **Stage 3（P2）**：WP-06 新 `--enrich-all` 运行（不得覆盖 `47d3c9`）；WP-07 文档门禁。
5. **每个 WP 的验证命令**：目标测试 → `python -m pytest` → `python -m ruff check safco_agent tests --select E4,E7,E9,F` → `git diff --check`；WP-02/WP-07 另跑文档一致性检查（`rg` 或脚本）。
6. **回退**：代码改动按 WP 独立提交，可单独 revert；文档改动可单独 revert；历史运行快照不删除、不改写。

### 8.5 完成定义（DoD）

- I-02 的 35 行矛盾归零；报告字段覆盖与 CSV 非空值一致。
- 基线 `47d3c9` 与 v1.12 新 run（`20261128T193826Z-dc0c57`）的指针在 README/PRD/ADR/plan/runs README 一致；历史 ID 只出现在明确的历史段落；`manifest_index.json` 覆盖全部产物且无未索引文件。
- `data/output/` 单 run 或带索引；报告无本机绝对路径。
- 反查覆盖分母有名称、有来源；没有 `published_total` 时不得声称 published 100%。
- `product_categories.csv` 的 `category_path`/`source` 与 README schema 一致。
- `--enrich-all` 新运行的尝试覆盖、关系标题覆盖、specs/alternatives 四态可核对。
- 文档一致性门禁通过；全量测试与 Ruff 保持绿。

### 8.6 估算与风险

- 估算：P0 2–3h；P1 4–6h；P2 3–5h；合计约 9–14h（不含重新抓取等待）。
- 风险：报告/CSV 增量字段可能影响下游脚本 → 只做新增列并保留旧列；反查报告口径变化可能影响 README 历史数字 → 历史运行按 `run_id` 保留、当前结论重算；`--enrich-all` 可能触及预算/降级 → 用新 run 并记录未尝试原因。
- 非目标：不追求全站抓取、不引入新数据源、不改请求政策/熔断/降级语义。

## 9. v1.13 部署工件修复计划（2026-11-29；已实施）

> **状态**：已实施并验证（2026-11-29）。新增 `Dockerfile`、`.dockerignore` 与 `tests/test_deployment_artifact.py`，README §4/§7/§10 增加容器命令与工件说明；全量 `pytest` 为 `139 passed, 1 skipped`，Ruff `E4,E7,E9,F` 通过。真实构建通过：`docker build -t safco-agent:0.1.0 .` 退出 0（镜像 `dba5834c4b2f`，2 GB）；`--help` 退出 0、`id -u`/`id -g`=10001、`playwright --version`=1.65.2 且 headless Chromium 启动成功（`159.0.8154.6`）、默认命令可解析 `config/crawl.yaml`、非 root 卷写入成功、`/app` 源码写入被拒（root 只读）；离线门禁扫描全部 COPY 内容（`safco_agent/`、`config/`、README、pyproject），无密钥形状字面量。首次构建因 `python:3.11-slim-bookworm` 缺 `libatomic1` 在 Playwright 驱动处 exit 127；在浏览器层前置安装该库后重建通过。无 Docker daemon 的环境仍记 deferred。

### 9.1 触发证据

对题目 Expected scope 逐项核对后，唯一实质性缺口是 **deployment path 只有文字**：README §7 仅描述“container image + scheduled job”，仓库无 `Dockerfile`/`.dockerignore`/部署工件；而 `PRD.md:24`、`plan.md:23`、ADR-0006 将其明确列为“选做”。其余弱项（specifications 0/148、alternatives 4/148、pack_size 114/148）分别由站点无规格表与采样策略解释，不属于实现缺失。

### 9.2 编辑契约

- **本轮允许修改**：新增 `Dockerfile`、`.dockerignore`、`tests/test_deployment_artifact.py`；修改 `README.md`、`PRD.md`、`ADR.md`、`plan.md`。
- **冻结面**：`safco_agent/*.py` 行为、`config/crawl.yaml` 默认值、公共 CLI 命令、CSV 列、SQLite schema、`data/output/` 历史快照与 `manifest_index.json` 语义。
- **不做清单**：不接 CI 流水线、不加 compose/K8s 清单、不发布镜像仓库、不升级依赖、不改请求/熔断/降级语义。

### 9.3 工作包

- **关联**：需求与验收见 [PRD.md](PRD.md) §9（FR-35 / NFR-13 / AC-25）；架构决策见 [ADR.md](ADR.md) ADR-0026。

| WP | 优先级 | 覆盖 | 根因与最小修复 | 红测 | 验收 |
| --- | --- | --- | --- | --- | --- |
| WP-08 部署工件 | P1 | deployment path 缺口 | 新增 `Dockerfile`（python:3.11-slim-bookworm + `playwright install --with-deps chromium` + 非 root uid 10001 + `python -m safco_agent` 入口）与 `.dockerignore`（排除本地状态）；README §4/§7 给出 build/run/resume/卷挂载命令；PRD/ADR/plan 登记 | `tests/test_deployment_artifact.py` 三用例先红（文件缺失） | AC-25：离线门禁绿；`docker build`/`docker run --help`/`id -u`=10001 可核对；README 命令可执行；docs 计数门禁绿 |

### 9.4 执行顺序与验证

1. 先写 `tests/test_deployment_artifact.py`，保存三条失败输出（缺工件）。
2. 新增 `Dockerfile`、`.dockerignore`；目标用例转绿。
3. 更新 README（§4 容器、§7 部署、§10 布局与计数）→ 全量 `pytest` 与 docs 门禁同步绿。
4. 登记 PRD §9、ADR-0026、plan §9；核对编号唯一。
5. 验证命令：目标测试 → `python -m pytest` → `python -m ruff check safco_agent tests --select E4,E7,E9,F` → `git diff --check` → `rg -n "FR-35|NFR-13|AC-25|ADR-0026"` → `docker build`/`docker run`（可用时）。

### 9.5 完成定义（DoD）

- 离线三用例通过；`docker build` 成功且 `docker run --rm IMAGE --help` 退出 0（或显式 deferred + 原因）。
- 镜像非 root、含 Chromium、无 `ENV/ARG` 密钥与密钥形状字面量。
- README §4/§7/§10 与 PRD §9 / ADR-0026 互相引用一致；`FR-35`/`NFR-13`/`AC-25`/`ADR-0026` 各仅一处定义。
- `pytest` 绿且 README 计数与实际收集数一致；Ruff 与 `git diff --check` 通过。

### 9.6 估算与风险

- 估算：Dockerfile 0.5–1h（含首次构建）、测试 0.5h、文档 0.5h、容器验证 0.5h，合计约 2–3h。
- 风险：新增测试触发 docs 计数门禁 → 同 commit 更新 README 计数；无 Docker daemon → 运行证据 deferred；slim 基镜像缺 `libatomic1` → 浏览器层前置 apt 安装（已固化）；非 root 与挂载目录 ownership → README 说明；镜像体积 2 GB（实测，含 Chromium 199 MB + headless shell 126 MB）与首次构建下载 → 只装 Chromium 并收敛上下文。
- 非目标：CI 流水线、compose/K8s、镜像仓库发布、多 worker 并发。
