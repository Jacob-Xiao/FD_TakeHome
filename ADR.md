# ADR · Safco 产品目录 Agent 原型架构决策

**版本** v1.11（2026-11-28）　**状态** 规划阶段

**依据** [题目 PDF](Take%20Home%20Test%20for%20AI%20team%20(final).pdf) · [实施计划](plan.md) · [产品需求与验收](PRD.md) · [P0 实测报告](p0_check.md)

v1.11 细化覆盖、动态关系、文本与契约、CLI 和交付证据，沿用 ADR 编号及 [实施计划](plan.md) §6 的发布前验收。每项实现状态与证据见对应决策。

## ADR-0001 · 在一个进程内编排分工明确的 Agent

让 Orchestrator 调度 Navigator、Classifier、Extractor、Validator 与 Retry / Recovery。Navigator 产出分类与 `ProductRef`，Classifier 根据 HTTP 状态和页面主结构识别页面类型，Extractor 产出原始字段及来源，Validator 归一化并验证，存储层负责事务与导出。列表和详情均可调用分类器；恢复策略由编排器统一应用。

用 Pydantic 模型定义各阶段输入输出，使分页、分类和字段可以独立测试。分布式任务框架需要额外部署与故障处理，留作生产演进。验收使用离线闭环及可定位阶段的运行证据。关联 FR-01 至 FR-10、FR-18，AC-01、AC-03。

## ADR-0002 · 按字段优先使用 JSON-LD

优先解析 `ProductGroup` / `Product`、`hasVariant`、`offers` 和 `BreadcrumbList`，再用同一响应的 HTML 补齐相应字段。结构化值与可见内容冲突时记录差异，采用能从页面复核的证据；未经证实的值留空。需要动态渲染的字段走 ADR-0004。结构化抽取成功后仍可补齐规格、图片或推荐等单独字段。

完全依赖 CSS 选择器会让所有字段随主题变更；按字段使用结构化来源可缩小维护面。**P0 复核**每类至少两个详情页，覆盖多变体及普通商品（如存在）。记录页面可见字段与 JSON-LD 是否相符。某一模板或字段不可用时改以 HTML 或可验证的动态证据为主，并保留来源。关联 FR-06 至 FR-08，AC-03。

## ADR-0003 · 只枚举合规可达的列表页（禁止翻页）

从公开 sitemap 发现分类；枚举范围限定为**目标父分类第 1 页 + 各子分类第 1 页**（均无查询参数）。**商品集以服务端 JSON-LD `#itemlist` 为准**（P0 实测恰 12 条、不含推广卡），DOM 锚点仅作渲染核对（P0 实测 13 = 12 + `/product/clearance-item`）。**禁止点击 Next**：P0 实测 Next 是 `<a href="?page=2">`，点击产生**整页导航**到 `?page=2`，命中 `Disallow: /*?page=`。同样不使用 `?p=`、`?page=`、`?product_list_limit=`（前两者被 robots 禁止；`?p=` 返回不可靠的 15 条，`?product_list_limit=all` 与 `?p=2` 同集合，均非全量）。如需扩大覆盖，可通过 `products.xml` 和 PDP `category` 反查，单列 `sitemap_scan` 来源。约 66 分钟是以 3,980 个 URL 和每秒一次请求估算的下限，验收见 ADR-0021。

P0 实测：`/catalog/gloves/page/2` 与 `/p/2` 均 **404**；`?page=2` 服务端仍返回第 1 页那 12 条——即**不存在合规且有效的翻页路径**，合规可达上限为 Gloves ≈**39/92（≈42%）**、Sutures ≈**50/56（≈89%）**。因此接受"以合规集合为口径 + 标 `partial`"，换取**零违规请求**与可复核证据。代价是覆盖率下降、PLP 遍历证据变弱。备选：启用全量 PDP 扫描（用覆盖换工时）、驱动 Algolia 组件 `refine()` 绕过导航（边界不清，暂不采用）、直接查询索引后端（已否决）。关联 FR-02 至 FR-04、FR-12、FR-14，NFR-01，AC-02、AC-05、AC-09。

## ADR-0004 · 列表与定向动态补齐用浏览器，详情默认用 HTTP

列表枚举使用单个串行 Playwright 工作流；详情优先用 `httpx` 获取结构化数据和已有 HTML。按字段将仍需渲染的项交给浏览器，设置超时和总预算。HTTP 与主动浏览器操作共用主机预算，实际发送路径均按 ADR-0009 检查。

全量浏览器方案成本由渲染与站点等待决定；纯 HTTP 无法覆盖已观察到的客户端列表和推荐。**P0 复核**分别记录 HTTP 详情可用性与动态补齐耗时，再决定两类的补齐预算。静态路径失效时优先验证有界的可访问详情方案。关联 FR-03、FR-06、FR-14，NFR-01、NFR-10。

## ADR-0005 · 先核实站点假设再锁定实现

按 `plan.md` §2 和 §6，P0 用 2 小时核对分类发现、首两页、推广卡、详情模板、变体证据、动态组件和 robots。记录采样时间、URL、可观察信号及失败原因。历史数量保留在实施计划，用于发现漂移；覆盖判断使用本次运行证据。

尽早验证分页和请求控制可减少后续返工。证据不足时先处理受影响路径，明确无法确认的范围。交付时将相关结果归入运行报告与 README 局限。关联 FR-02、FR-03、FR-06、FR-14，AC-02、AC-05、AC-08。

## ADR-0006 · SQLite 保存查询数据，CSV 提交样例

SQLite 用于本地持久化、SQL 查询和断点恢复。默认提交 `products.csv`、`variants.csv`、`product_categories.csv` 与 `run_report.json`，同一 `run_id` 下的内容可互相核对。CSV 面向表格工具的文本转义在 README 说明，SQLite 保留原值。JSON、Excel 与库转储为机动时间内的可选交付；容器镜像自 v1.13 起为承诺交付（ADR-0026）。

相较于引入数据库服务和多格式适配，这一组合能优先保障干净环境复跑与透明验收。部署说明给出本地 CLI 到定时 Chromium 容器任务的路径。依据 PDF 第 3、5–6 页。关联 FR-10、FR-11、FR-18，NFR-05，AC-04、AC-06。

**v1.10 待修**　发布当前输出和执行历史重导均使用同一 `run_id` 的报告与 CSV 快照。共享输出路径是本次导出的写入位置。旧报告的选择及缺失处理见 ADR-0010。

## ADR-0007 · 保留稳定身份、精确金额和缺失语义

商品使用唯一的 `canonical_url`。验证站内商品路径后只剔除已确认的追踪参数，保留改变商品身份的参数。变体使用 `(product_id, variant_sku)`，接纳的变体行使用非空的可验证 SKU；无法识别的变体写入抽取证据与质量报告。分类关联使用 `(product_id, category_id)`。商品名、URL 与本次列表关联是交付必填项。

原设想允许在缺少 SKU 时派生 `variant_key`。本期沿用 `plan.md` §4 的 SKU 唯一约束，避免将易变的展示属性当成身份。若 P0 发现缺 SKU 属于常见模板，再基于稳定的站点标识评估该备选。金额以 `Decimal` 解析，在 SQLite 以整数最小货币单位和币种保存。`NULL`、已确认的空集合、失败及未尝试分别有明确语义。关联 FR-07 至 FR-11，AC-03、AC-04、AC-07。

**v1.10 待修**　固定写法在 `parse_pack_size()` 归一化。`N-pack` 输出 `N/pack`，`N pairs/box` 保留 `pairs`，容量、尺寸和浓度维持原字段语义。变体仅用本 SKU 证据。商品组采用明确的组级包装，或在相关变体包装均已知且一致时汇总。按源片段修正 OraSoothe 标注并验证混合包装、原值保护和空值。关联 FR-08、AC-03。

## ADR-0008 · 基础路径采用确定性规则

运行默认无需密钥。页面分类、访问和数据校验由确定性规则控制。操作者可启用单一 LLM 任务补齐包装字段，采用已有的源证据及本地校验。实现决策与真实调用验收见 ADR-0020 与 PRD AC-13。依据 PDF 第 3–4 页。关联 FR-05、FR-16、FR-23，NFR-04，AC-01、AC-13。

## ADR-0009 · 每条访问路径在发送前接受请求检查

启动或续跑时重新取得适用的 robots 规则，在发送前检查 HTTP、浏览器导航和分页数据请求，并逐跳检查重定向目的地。适用规则无法确定，或当前技术无法可靠覆盖某条发送路径时，停止受影响路径。受控验证须能确认禁止端点没有收到请求，并能看到允许、拦截和错误计数。

将主动 HTTP 获取、浏览器顶层导航及触发网络的主动分页操作纳入共享的每主机预算，初始每秒一次；站点自动发出的子请求单独观测，仍经过请求检查。robots 获取作为规则引导，其他控制请求也记录并说明限流口径。**P0 已复核**：Next 的分页动作是导航到 `?page=2`，命中规则，故该入口**永久禁用**；导航器只允许无查询参数的分类/子分类 URL，并在发送边界断言 `?page=` / `?p=` 的发送计数为 0。关联 FR-14、FR-15，NFR-01，AC-05。

**实现状态**　本次核对确认 `FetchClient` 和浏览器路径已有逐跳检查代码及测试，未重跑当前回归。规定内容请求显式处理重定向，对 `Location` 解析出的实际 URL 逐跳应用目标主机 robots、分页门禁与限流，再发送。循环、跳数上限、缺失或非法地址明确终止；失败统计保持原逻辑请求粒度。robots 获取继续作为独立规则引导，重定向须有界，无法确认规则时停止内容访问。浏览器以受控接收端验证其重定向检查，无法安全审查的路径停止访问。报告分别记录允许、拦截和实际发送，AC-05 以受控目标端未收到禁止请求为证。

## ADR-0010 · 事务提交进度，并保留运行级导出数据

SQLite 同时保存进度和业务记录。列表阶段在一个事务中提交该页商品任务及页状态，详情阶段在一个事务中提交商品、变体、分类关联及任务终态。恢复时复用 `run_id`，重走需要恢复的列表，并跳过已提交的详情任务。可重试集为 408、425、**无 `Retry-After` 的 429**、500/502/503/504 与临时性网络/握手失败；退避公式为 `delay = min(8s, base × 2^(attempt−1) × U[0.75, 1.25])`（base = 1s）；**429 排他**：带 `Retry-After` → 记 `deferred`（`retry_at` 封顶至 `run_deadline`）不走重试、不计入熔断；404 记 `gone`，403 或挑战页记 `blocked` 并**立即同时 open 分类与主机**（ADR-0017）；失败扩散进一步由运行级降级限制（ADR-0018）。checkpoint 在**单一 SQLite 事务**中提交熔断状态/`epoch`/manifest 索引/`pending_backfill`；持久化时间字段用 UTC wall-clock、`run_deadline` 用单调时钟（PRD NFR-11）。**具体数值以 PRD FR-15 / NFR-02 为准**。

全局表通过稳定键和 `UPSERT` 维护查询数据。运行中保存候选引用、分类归属及结果；结束时保留该运行用于导出的商品、变体、分类和字段观测数据，可采用同库内按 `run_id` 保存的导出快照。仅保存 `run_id` 到商品 ID 的映射会让后续更新混入旧运行。固定夹具验证恢复及重导，并用第二次运行修改数据模拟线上变化。关联 FR-10、FR-11、FR-13、FR-15、FR-20，AC-04、AC-05、AC-07、AC-10。

**v1.10 待修**　使用已有 SQLite `checkpoint_meta` 按 `run_id` 保存完成时的报告快照，站点计划从该报告派生。重导优先读取该快照；旧运行可使用 `run_id` 匹配且可解析的原报告。证据缺失时只从指定运行的数据库记录生成明确标有不完整状态的报告。文件写入前核对身份。验收覆盖 A、B 共用目录时的 A→B→重导 A，以及共享文件缺失或损坏，分别验证有持久报告时完整恢复、旧运行证据不足时显式标注缺项。关联 FR-11、AC-04。

## ADR-0011 · 用覆盖证据判定 `complete` 与 `partial`

先按卡片出现次数对账推广、无效链接与重复引用，再按唯一候选 URL 处理详情与已验证的 canonical 合并。比较站点公布总数时使用同一统计口径，站点未给出总数时记录首尾页和逐页进展。跨分类商品在各自列表计入，主表按当次 canonical 并集计数。

`complete` 需要所需分类范围的覆盖证据，以及所有有效引用的入库或验证合并。已知分页受限、缺页或差异未解决时标 `partial`，记录 `pagination_disallowed` 等原因。`compliant_coverage` 衡量已处理的合规可达集合，与 `total_published` 独立。双分类样例及目录覆盖分别按 PRD §4 判断。关联 FR-03、FR-04、FR-12、FR-17，AC-02、AC-06。

## ADR-0012 · 推荐关系有界尝试，按字段处理新旧观测

在两个分类尝试推荐采集。状态为 `found`（已验证取得关系）、`not_present`（确认无关系）、`failed`（尝试失败或结果无法确认）、`not_attempted`（未尝试）。检测到推荐区却得到零条时抽样复核，暂归无法确认。范围外推荐保留已观察到的链接和来源，范围到链接为止。

规格、图片与推荐各自以观测完整性决定更新。确认完整时可替换相应集合，确认无元素时可写 `[]`；未完成的补齐保留此前有效值及其时间，当前状态另记。这样本次失败不会误清空旧值或抬高本次覆盖。**P0 已复核**：两分类推荐区均 `found`（各 13 条链接），含滚动触发约 **7–8 秒/PDP**。快速和全站运行可采用抽样，双分类交付范围与耗时估算见 ADR-0024。关联 FR-06、FR-10、FR-17，AC-03、AC-04。

## ADR-0013 · PDP 主路径与 PLP 分类归属分别保存

在商品记录保存 PDP 分类或面包屑作为站点主路径，在分类关联中保存 PLP 观测到的目标分类。主路径可辅助理解目录，只有列表证据计入本次分类覆盖。跨分类仍复用同一 canonical 商品，导出用 `product_id` 保留各目标分类关联。

单类标签或从 URL 推导会丢失真实归属及分页证据。验证跨类商品和主路径不同于列表分类的样本。关联 FR-02、FR-08、FR-09、FR-11、FR-12，AC-02、AC-03、AC-06。

## ADR-0014 · 全站计划复用同一发现和调度入口

同一发现模块可生成全部已发现分类的任务计划，同一配置入口可接入额外分类夹具。基于可核查的页数、候选重复、限速、重试及补齐采样，分列表、HTTP 详情、浏览器补齐估算时间与成本，注明未测参数的区间及假设。评审可以检查计划与有限样本。

全站实跑会挤占双分类验证时间。README 说明如何从定时容器任务过渡到持久队列、共享存储与集中监控，以及增量刷新、重放和按分类重试。关联 FR-19，NFR-05、NFR-10，AC-09。

## ADR-0015 · 报告展示覆盖及数据质量，日志支撑追查

结构化日志按 `run_id`、分类、阶段、URL、耗时和结果定位，错误保留原因与终态。`run_report.json` 汇总分类覆盖、字段缺失、变体、推荐、错误、重试及请求检查，指标口径见 PRD §4。区分本次观测与沿用值；对比最近可比的成功运行，无基线时说明。异常保留经过脱敏的可核查示例。

只有日志时评审需自行重建对账；完整监控平台适合生产阶段。日志、报告、样例和夹具不保存密钥或完整请求。可回溯的公开 URL 保留身份参数，敏感参数值脱敏。**日志的载体、权威性、级别、保留与查询接口见 ADR-0019。** 关联 FR-12、FR-17、FR-22，NFR-03、NFR-04，AC-02、AC-05、AC-08、AC-12。

## ADR-0016 · 用有效配置快照恢复运行

集中读取分类、主机请求预算、并发、超时、重试上限、最大页数、数据库及导出目录。新运行把实际生效的配置随 `run_id` 存入 SQLite。默认命令使用默认配置定位数据库；若运行使用非默认库，README 说明如何指定定位信息。找到原运行后，续跑使用其快照，当前配置差异报告给操作者，新的抓取参数在新运行生效。站点规则按 ADR-0009 重新获取；密钥处理见 ADR-0008。

只保存配置文件路径会使恢复受文件修改影响。对配置变更和同一快照续跑使用受控夹具验证。关联 FR-01、FR-13、FR-18，NFR-04、NFR-07，AC-01、AC-04。

## ADR-0017 · 用计数式熔断与半开探测限制失败扩散

主机与分类两个作用域各自维护 `closed / open / half-open` 状态机，**主机门禁优先**：主机 `open` 时禁止任何分类发送与探测。**计数单位是逻辑请求终态**——一次 URL 的全部重试完成后，失败计 1 次、成功清零；`gone`、400/401/**404**/410、robots 拒绝**不计入也不清零**；`deferred`（429 带 `Retry-After`）计入待回填、不计入熔断。分类连续失败 5 次、主机连续失败 10 次时进入 `open`；收到 403 或挑战页时**立即同时 open 分类与主机**，不再等待计数。`open` 期间该作用域的请求不发送，直接记 `circuit_open`，来源分类标 `partial` 而运行继续处理其他分类。冷却为分类 5 分钟、主机 10 分钟；重复 `open` 时冷却翻倍，上限 30 分钟且**倍数 ≤16**（取先到），触顶后维持上限继续探测。冷却结束进入 `half-open`：**单进程内互斥、探测租约写入 checkpoint、只放 1 个探测且禁用重试**；**成功判据为完成一次有效往返且状态码 ∉ {403, 429, 5xx}、内容非挑战页** → 回到 `closed` 并清零计数与冷却倍数；失败 → 重新 `open` 并翻倍冷却，**不累加普通连续失败计数**。**嵌套作用域**：主机探测成功连带关闭因该主机 `open` 的分类；分类探测不关闭主机。请求携带单调 `epoch`（随 checkpoint 持久化），旧代结果不回写。**挑战页判定**：403/429 且命中特征集（挑战路由或约定 body 特征）；无法判定时退化为"403/429 即阻断"，特征集列入夹具。阈值与冷却由配置提供并随配置快照固化（ADR-0016）；**具体数值以 PRD FR-20 / NFR-02 为准**。

只有「停止受影响路径」时，停止由单次 403 触发且没有恢复条件，等于无期限放弃；主机级 5xx 风暴又会让每条 URL 各自重试，直接烧穿 24 小时预算。计数式熔断把「放弃」变成有时限、可探测、可解释的状态，并把影响面限制在单个作用域。代价是需保存状态、计时与计数，离线夹具要能推进时钟。备选：不做熔断（预算风险不可控）、按失败率百分比做**作用域熔断**（作用域内样本量小，窗口不足易误判——百分比仅用于运行级 D2 聚合，且要求最小样本）、固定冷却不翻倍（持续故障时反复探测，浪费预算）。关联 FR-15、FR-20，NFR-01、NFR-02，AC-05、AC-10。

## ADR-0018 · 运行级降级阶梯与已采集数据保留

运行按 `D0 → D1 → D2 → D3` 下调，由**唯一归约器**在每次事件（请求终态、熔断事件、计时器、预算更新）后计算满足条件的**最高**目标级别（`D3 > D2 > D1`），允许跳级并记录 `skipped_levels`。度量定义：`剩余预算` = (run_deadline − now) / 初始总预算；`完成率` = 已终结计划条目 / **初始计划条目**（后加发现的 URL 另计，不改变分母）：

| 级别 | 行为 | 进入条件 |
| --- | --- | --- |
| D0 完整 | 列表 + 详情 + 动态补齐 + 推荐 | 默认 |
| D1 关闭富集 | 停用动态补齐与推荐（记 `not_attempted`/`degraded`），保留列表与详情核心字段 | 剩余预算 <50% **且** 完成率 <40%（纯资源条件；**不以熔断为触发**） |
| D2 仅列表 | 仅用列表可见字段并标 `source=listing`，详情相关字段记 `failed` | 详情失败率 ≥50% 且详情逻辑请求 ≥10（分母排除 400/401/404/410/robots；分子含重试耗尽/5xx/网络失败 + 403/挑战页；聚合键 = 主机；窗口 = 本轮累计），或**详情**作用域 `open` |
| D3 最小收尾 | 关闭 admission、有界等待在途、停止新请求、原子写 checkpoint、输出已有样例与报告 | 全部剩余可执行工作均不可执行，或剩余预算 <20% |

每次切换记录 `degradation_level`、`trigger`、`changed_at`、`skipped_levels`。**回升规则（消除瞬时固化）**：**预算类**降级在同一运行内不可回升（sticky）；**失败率/熔断类**降级在触发条件消失后可带滞回回升（连续 3 次评估均不满足）；`resume` 时按当次预算与完成率重估（sticky 下限仅约束预算类）。降级不影响已成功入库的记录。

**主机 `open` 不等于降级**：主机作用域熔断时进入**暂停态**（写 checkpoint、发送计数 0），等待 half-open 探测；探测成功后按**当前**降级级别恢复，不额外下调级别。**仅列表作用域 `open` 且详情可用时也不降级**：保留详情路径，列表部分标 `partial`（`circuit_open`）。作用域从 `open` 恢复为 `close` 后，把该作用域内 `circuit_open` 与 `deferred` 的 URL **回填重试**（受剩余预算、当前级别仅 D0/D1、单轮上限、同 `item_id` 本轮 ≤2 次约束；回填优先于同层新发现）。D2/D3 下不回填，记 `pending_backfill` 与其 `retry_at`；**`pending_backfill` 队列跨运行保留**（新 `run_id` 不清空，按 `item_id` 去重并继承原 `attempts`，同 `item_id` 本轮最多回填 2 次），而熔断状态、计数、冷却倍数、`epoch`、降级级别在新 `run_id` 下重置。`resume` 时熔断冷却延续、降级级别按归约器重估。manifest 与 checkpoint 在**单一 SQLite 事务**内提交，字段含 `item_id`、**`target_ref`**（不含秘密的 opaque 句柄，可确定性重建原始 URL）、脱敏 URL、`status`、**`reasons[]`**（去重、稳定排序）、尝试数、`retry_at`、`source`、降级级别；持久化时间字段用 UTC wall-clock，`run_deadline` 用单调时钟。

重试解决单次请求，熔断解决单作用域，两者都不回答「整轮还做不做、先砍什么」。缺少明确阶梯时，压力下的收缩顺序取决于临场判断，容易先砍掉交付必需步骤（如样例导出）。固定的下调阶梯让行为可预测、可断言，并保证任何路径都能产出可交付样例与 checkpoint。代价是降级后字段覆盖下降，须在报告与 README 中解释来源标记。备选：跑满直到超时（可能无样例产出）、只跑一个分类（不满足双分类交付）、失败即整体中止（浪费已采集数据）、**以主机/列表作用域熔断直接驱动运行级降级**（单主机站点下会导致「关闭富集但仍要列表」的自相矛盾状态；注意：**详情**作用域 `open` → D2 是本决策明确接受的例外，因为详情与列表路径相互独立）。关联 FR-13、FR-21，NFR-02、NFR-06、NFR-11，AC-04、AC-11；**阈值数值以 PRD FR-21 / NFR-02 为准**。

## ADR-0019 · 结构化表为权威日志，文本日志仅作辅助

日志写入同库的两张表：`request_attempts`（每次尝试一行——`run_id`、`item_id`、`category_id`、`phase`、`url_scrubbed`、`attempt`、`status_code`、`outcome`、`reason`、`delay_ms`、`duration_ms`、`created_at`）与 `run_events`（阶段与状态变迁——`kind` 取 `phase`/`circuit`/`degradation`/`backfill`/`llm`，另有 `scope`、`status`、`reason`、有界 `payload_json`）。`run_report.json` 由同一 `run_id` 的数据聚合导出，是交付物中的对外汇总。控制台只输出 JSON 摘要；`runs/<run>/logs/crawl.log` 若存在，仅作控制台捕获的 tee，**非权威、允许为空或缺失**。级别由 `outcome`/`status` 映射为 `error`/`warn`/`info`/`debug`（默认 `info`，`debug` 需配置开启）；所有层统一走 `scrub_url` 脱敏，不记录请求/响应头、Cookie、body 或整页 HTML。保留与查询由配置驱动：`retention_days`（默认 30）、`max_attempt_rows_per_run`（默认 200000，超出采样并置 `truncated`）。现有 CLI 为 `crawl` / `resume` / `export` / `plan`，另有只读子命令 `logs --run-id [--phase] [--outcome]`（JSONL）与 `report --run-id`（摘要）；两者自 v1.9 起已在提交基线实现（`HEAD:safco_agent/cli.py`，`tests/test_logging.py`）。

选择表而非文件，是因为日志必须能与业务数据**在同一事务内对账**——失败计数、熔断阈值复核、报告中的 HTTP 与错误计数都要能从 `request_attempts` 复算一致；文件日志无法事务一致，且需额外解析与轮转才能关联到 `item_id`。SQLite 单文件也便于随 run 交付与离线评审。代价是库体积增长与默认没有开箱可读的文本日志，故设保留期与行数上限，并把文本日志降级为可选辅助。备选：仅用标准库 `logging` 写文件（不可对账、易与数据不一致、轮转与解析成本高）、引入 OTel/Prometheus 等可观测平台（24h 原型属过度工程）、只保留 `run_report.json`（无法定位单条失败）。关联 FR-17、FR-22，NFR-03、NFR-04，AC-02、AC-08、AC-12；字段与枚举以 PRD FR-22 为准。

## ADR-0020 · LLM 只在有原文证据时补齐包装字段

**状态** 包装兜底已实施，`run5` 已证明真实写入。修正规则和标注后的增量验证待完成。

**动机与取舍**　当前运行的 89 个商品有 26 个缺少包装字段，其中包括页面文字含包装信息的商品。将模型用于规则之后的语义选择，可直接增加题目字段的覆盖。简单且无歧义的词序和缩写由规则处理。v1.8 计划的页面分类与影子审计能检验连通性，但已分类成功的样本不会改善输出。规格缺失或动态推荐容器空白时没有可用证据，继续按现有机制记录。依据 [合规运行报告](data/output/run_report.json)。

**输入与输出约定**

- 接在已通过商品校验的详情流程上，提交事务之前执行。只针对空的 `pack_size`、D0、存在相关包装证据时调用。每个请求最多处理一个 PDP，输入最多八个待补字段及合计 2,500 字符的公开文案/上下文。由本地程序给证据、商品组和变体分配短 ID，保留 SKU 关联和原文位置于本地。
- 输出为严格的 `{"selections":["c1"]}` 对象，空列表表示弃权。候选必须属本批、对应同一商品组或 SKU、含可定位的显式正整数与允许单位、无互斥或冲突；本地按原文构造值，拒绝额外字段、未知 ID、尺寸/浓度、容量描述、配件容纳数量或跨 SKU 归并。合法的包装层级保留其原单位，禁止无证据换算和把外箱内容当作已确认的销售包装。仅填空值，并记录 `llm_grounded` 和证据 ID / 哈希。商品字段沿用字段来源记录，变体通过 SKU 关联运行事件。组和变体一致性按计划 §3 处理。
- 页面文案作为不可信数据，模型无工具权限。发送内容不含整页 HTML、Cookie、请求头、URL 参数或凭据。模型无法改变导航、robots、分页、原价格/SKU 或重试熔断。规则命中、不可获取的页面及未启用时跳过外部调用。

**供应商与限额**

| Provider | 默认可配置模型 | 官方端点与请求参数 |
| --- | --- | --- |
| OpenAI（主） | `gpt-4.1-mini` | `https://api.openai.com/v1/chat/completions`，`max_completion_tokens`。 |
| DeepSeek（备或独立） | `deepseek-flash` | `https://api.deepseek.com/chat/completions`，`max_tokens`，`thinking.type=disabled`。 |

复用 `httpx` 的非流式 JSON mode（`response_format.type=json_object`），提示显式要求 JSON 并提供最短示例，本地再做严格校验。只允许各自官方 HTTPS 端点，关闭重定向，从 `OPENAI_API_KEY` / `DEEPSEEK_API_KEY` 分别取密钥。模型名可配置，实施时验证实际账户可用性并记录返回模型。接口依据 [OpenAI Chat Completions](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)、[GPT-4.1 mini](https://developers.openai.com/api/docs/models/gpt-4.1-mini)、[DeepSeek Chat Completions](https://api-docs.deepseek.com/api/create-chat-completion/) 与 [DeepSeek JSON Output](https://api-docs.deepseek.com/guides/json_mode/)。

OpenAI 无凭据时直接启用已配置的 DeepSeek；两家无凭据时继续规则流程并标 `skipped_no_key`。鉴权或配置错误时在本轮禁用该 provider；429 遵守 `Retry-After`，当前任务可直接切备，避免阻塞等待。网络错误、超时、5xx、截断、空白或无效响应可切备一次。结构有效的弃权为正常结果，无需二次询问。每任务每 provider 至多一次 HTTP 尝试。每个 `run_id` 最多 20 次 HTTP 尝试，累计 provider 等待最多 60 秒，单次端到端超时取 10 秒、模型剩余预算和运行截止时间的最小值；每次至多 200 输出 token。启用状态和非敏感配置入快照，续跑继承已计入的尝试；旧快照默认关闭。

**可观测性与上线证据**　`run_events kind='llm'` 记录尝试、结果、provider/模型、候选数、已采纳或拒绝的原因、哈希、时延及 token（可得时）。尝试在发送前记账，确保续跑预算可复算。采纳统计只计已提交并可在运行快照中对账的字段。`run_report.json.llm` 从事件聚合，站点请求和熔断计数独立。日志、快照、报告无密钥、请求或响应正文。验收使用固定的双分类公开详情片段。先修正 AC-03 的规则和标注，两组复用同一抽取、校验、写入和导出链路，记录正确净增量与误填。模型只在规则后仍缺失、原文明确且需要判别时参与。简单词形的识别归规则，避免把同一写法的正例当成模型独有收益。参见 FR-16、FR-23、NFR-12、AC-13。

## ADR-0021 · 覆盖口径前置，sitemap 反查单独验收

**状态** 默认首屏策略已有样例。`--reverse-scan` 已实现逐 URL 对账（attempted/judged/undetermined/non_members/members/category_links/unscanned）、跨分类关联与提前停止的 `partial` 终态，并有离线夹具。历史运行（2026-11-29 前）`20261128T120928Z-a03b77` 完成 3,980 次尝试、3,979 次判定、1 次未判定（`/product/plaque-zapper` 重定向循环）、3,831 个非成员，归集 148 个成员（Gloves 92/92、Sutures 56/56，与公布总数一致）；因该未判定 URL 两分类保持 `partial`（`reverse_scan_undetermined`），未声称目录完整。对账不变量为 `sitemap_urls = attempted + unscanned`、`attempted = judged + undetermined`、`judged = members + non_members`；`category_links` 是信息性归属计数，跨分类商品可使它大于 `members`。

- README 开头先说明两个目录差额。已入库的 39/39 和 50/50 是合规可达集合的处理比例；与当次公布 92/56 相比，还差 53/6。Next 的目的 URL 受 robots 规则限制，默认只处理父、子分类首屏，交付 `partial` 及具体原因。
- `--reverse-scan` 默认关闭，单列 `sitemap_scan` 来源。使用公开 `products.xml` 的 PDP 分类路径按完整分段核对成员，保留各归属证据。3,980 个 URL 在 1 请求/秒下约 66 分钟为请求下限；实际还受重试、页面延迟、成员重取、D3 收尾及导出影响。
- 当前扫描有预算提前退出分支，`scanned` 以发起操作计，`matched` 以分类关联计，且反查分类结果的公布总数缺省。需将已尝试、已判定、未判定、非成员、未扫描以及入库成员分别对账，单个 URL 跨类时保留多条关系。使用同一观察窗口的公布总数及成员样例复核。预算或熔断提前停止须反映在最终类目状态；有结果的扫描也可能 `partial`。

关联 FR-24、AC-14。反查价值在于覆盖验证；归属来源始终可回查到 PDP 或列表的各自证据。

## ADR-0022 · 展示文本归一化和现有输出契约

**状态** 代码与夹具已实现。历史运行（2026-11-29 前）`20261128T120928Z-a03b77` 的 148 个商品/810 个变体中：展示文本无 `&quot;`/`&reg;`/`&trade;`/`&nbsp;` 残留，`field_states_json` 全部恰为 12 键且无 `name`，OraSoothe SKU `5690102`=`5/pack`、`5690106`=`25/pack`、`5106359` 的 `3.4 oz` 留空，共享 SKU `4180087` 作为提示保留两条记录，商品/变体库存分布分列。AC-16 的 `run5` 固定输入重放仍待执行。

- 仅在人类可读的结构化文本入口解码一次，再调用通用空白清理。`_text()` 和 `normalize_space()` 也被标识符或其他已解码数据使用，改动面只限明确的展示字段。实体回归覆盖变体名 `&quot;` / `&reg;` / `&trade;` 与描述 `&nbsp;`；保留合法的字面文本、原始证据和身份键。
- 以同一对外字段集生成 `field_states_json`，包含 `product_name`，不补回内部 `name`。额外来源说明在已有元数据中记录。
- 保留历史 `page` 和 `position` 列，文档明确它们是列表来源序号。父分类槽位为 1，子分类从 2 编号；每个槽位都访问对应分类的首屏。去重后部分槽位可能无导出行。`position` 是该槽位内卡片顺序；sitemap 反查的关联仅反映扫描来源，不能用于证明 PLP 页码。
- 共享 SKU 仍按 `(product_id, variant_sku)` 存储。报告附跨组示例与可比字段是否冲突。`4180087` 在本次样例两组的价格、包装和库存相同，保留两条记录。库存分别统计商品与变体；复用现有缺货夹具确认端到端输出，并加入未知状态验证。

保留导出 schema 使已交付脚本可继续读。新修复生成新运行，旧快照保留原证据。关联 FR-26、AC-16。

## ADR-0023 · CLI、文档证据与提交清单

**状态** `run5`、应用日志和 `runs/README.md` 已被 Git 跟踪，本地工具文件和旧启动脚本已忽略且未跟踪。CLI 契约（`--max-pages` 槽位、移除 `api` 分支）、Ruff `E4,E7,E9,F` 基线与 README 指标引用已落地；发布包与凭据扫描仍待执行。

- **首屏上限**　保留 `--max-pages` / `max_pages_per_category` 兼容现有调用。两种列表策略复用每目标分类的首屏配额，含父分类；设置上限导致未枚举全部子分类时报告明确原因。反查走独立配置和预算。现行策略仅保留 `auto`、`playwright`、`server`；移除无调用的 `api` 运行分支，旧日志仅在历史引用中保留原策略。
- **证据归属**　测试数以提交和命令绑定，注明 live skip。覆盖、推荐和全站估算按各自 `run_id` 引证。README 可同时列历史估计与交付运行估计，各自写明假设。早期运行已从当前 `runs/README.md` 移出。
- **精简与质量检查**　`request_json`、`is_neutral` 导入和 `allow_retry` 清理前执行调用面核查；`parse_listing_cards` 目前承载测试断言，改用现行枚举入口验证相同行为后再决定删除。记录 Ruff 版本与规则、告警基线、已清类别和剩余量；pytest 回归独立。全仓重排和强制引入 pyright 不属于发布依赖。
- **提交档案**　交付清单以托管样例与索引为准，验证三个 CSV、报告、计划和 manifest 同源。SQLite 和应用日志已随 `run5` 跟踪，是否继续保留以证据价值、体积和脱敏结果判定。检查候选提交中的报告、日志、SQLite 和相关脚本；旧启动脚本只做静态审查，核对无凭据值输出，凭据注入逻辑不进评审包。隐私扫描只记录文件位置和结论。

关联 FR-27、FR-28、AC-17、AC-18。

## ADR-0024 · 双分类正式交付全量尝试推荐与标题

**状态** 已实现 `enrichment.mode=full` / `--enrich-all`（覆盖全部合规唯一 PDP）与标题三级回退（可见文本 → `img alt` → `aria-label`），报告区分商品尝试覆盖与关系级标题覆盖，并有离线夹具。当前 `data/output/` 的反查运行 `20261128T193826Z-dc0c57` 使用默认抽样：4 个商品尝试、52 条关系、37 条非空标题（`title_coverage = 0.7115`）。正式 `--enrich-all` 全量尝试与 ≥95% 标题率仍待新 `run_id` 产物证明。

- 正式交付运行显式启用全量模式，覆盖两类合规取得的唯一 PDP；快速复现和全站任务仍可抽样。按 `run5` 约 8.5 秒/PDP 测算，串行扫 89 个约 **12–13 分钟**，单列浏览器耗时。按实际等待和剩余预算提前停止新增任务，保留已采集结果和每项未尝试原因。
- 优先取同一卡片或链接的可见标题，空时回退同链接 `img alt` 与 `aria-label`。去重按商品和推荐 URL，保留能与链接归属核对的标题。无可信证据时保留 URL 和空标题。`found`、`not_present`、`failed`、`not_attempted` 分别统计，单独报告非空标题率，避免用标题数量替代尝试覆盖。
- 浏览器继续遵守 ADR-0009；不递归抓取推荐商品。验收以商品级尝试覆盖和关系级标题覆盖分别衡量，见 FR-25、AC-15。

## ADR-0025 · 交付证据一致性与字段状态回写（v1.12 计划）

**状态** 代码已实施（2026-11-29）：WP-01–WP-05 与 WP-07 的代码、离线夹具和文档门禁已落地，全量 `pytest`（139 passed, 1 skipped）与 Ruff `E4,E7,E9,F` 通过。WP-06 的 v1.12 `--enrich-all` 新 run 与 AC-13 真实 LLM 对照仍为 **deferred**（未执行，不计入已通过证据）；当前数据指针为 v1.12 新 run `20261128T193826Z-dc0c57`，`20261128T154736Z-47d3c9` 仅作不可变基线保留在 archive。需求与验收见 [PRD.md](PRD.md) §8（FR-29–FR-34 / AC-19–AC-24）。

**背景** 只读复核当时的基线 run `20261128T154736Z-47d3c9`（148 产品 / 810 变体）发现：文档仍引用历史 `a03b77`；35/148 产品 `pack_size` 非空但 `unit_pack` 状态为 `missing`；`product_categories.csv` 的 `category_path` 全空且缺少文档声称的 `source` 列；反查覆盖率以扫描自身成员数为分母；`data/output/` 混放四个 run 的 manifest；报告含本机绝对路径；交付样本 specs 0/148、alternatives 4/148。这些问题不改变请求政策或抽取主链，但会削弱“可验证交付”的结论。

**决策**

1. **基线 + 新 run。** `47d3c9` 是不可变基线；v1.12 修正交付使用新 run（`20261128T193826Z-dc0c57`，实现时生成）。`a03b77` 及更早 run 只在明确历史段落出现；历史证据不删除、不改写；ADR-0021/0022/0024 中的 `a03b77` 记录保留为历史，当前口径以本 ADR 与 README 顶部为准。
2. **字段状态以最终校验结果为准。** `unit_pack` 等字段在 `validate_product` 完成后若由后置聚合/重新解析得到非空值，必须同步写 `observed` 与来源；禁止出现“值非空但状态 missing”。报告字段覆盖从同一 run 快照读取，并与 CSV 非空值一致；新增变体级覆盖统计。
3. **反查覆盖口径分离。** `members_found`（扫描找到的成员）、`compliant_reachable`（明确的合规可达集合）、`published_total`（站点公布总数，可为 `null`）、`scan_yield` 分列；listing 模式 `compliant_coverage=stored/compliant_reachable`；反查模式没有独立公布分母时 `compliant_coverage=null` 并给 `scan_yield=members_found/sitemap_urls`，禁止 `members/compliant_total` 自指；缺少公布总数时不得声称 published 100%。
4. **导出契约补齐。** `product_categories.csv` 增加 `category_path` 与 `source`（`listing` / `sitemap_scan`）；反查行的 `page`/`position` 可为空或标 `synthetic`；README schema 与实际列一致。只新增列，不重命名/删除现有列。
5. **样本目录与路径卫生。** `data/output/` 只放当前 run 或 `manifest_index.json`（run_id/path/sha256/item_count/generated_at/type）；非当前 run 的 manifest 移入 `data/output/archive/`，不得写入历史 run 目录；报告日志路径用相对路径/文件名，不写绝对/盘符/UNC 路径。
6. **全量富化单独验收。** v1.12 用新 run 对当前 148 个成员 PDP 执行 `--enrich-all`，不覆盖 `47d3c9`；报告 `products_attempted=148/148`、`title_coverage=relations_with_title/relations`（目标 ≥0.95）与 specs/alternatives 四态；LLM 保持可选，不把 P5 历史证据混入当前 run；AC-23 不自动关闭 AC-15。
7. **文档一致性门禁（已实现）。** 新增 `tests/test_docs_consistency.py` 检查当前 run 指针（基线 `47d3c9` / v1.12 `20261128T193826Z-dc0c57`）、docs 计数与 release 实测 pytest 计数一致（关系式，不写死 117）、`data/output/` 的 `manifest_index.json` 覆盖全部产物、报告无绝对/盘符/UNC 路径；过期值使门禁失败并指出字段。

**后果** 代码改动限于 `validator.py`、`orchestrator.py`、`export.py`、`navigator.py`、`cli.py`、README/runs README 与测试；`config/crawl.yaml` 默认值保持不变，不需要 SQLite schema migration，不改变公共 CLI 命令与请求/熔断/降级语义；CSV 只做增量列，旧脚本仍可读。代价是报告/README 已在 `20261128T193826Z-dc0c57` 下重新生成，且 `--enrich-all` 会增加一次运行时间。

**拒绝的方案** ①只重写样例输出、不修字段状态（掩盖 bug）；②保留自指覆盖率（会误导“已覆盖公布目录”）；③删除 specs/alternatives 字段（不诚实，且题目要求尽可能覆盖）；④全量重构或迁移数据库（超出 24h 原型范围）。

**实施边界** 先 P0（字段状态、run 证据），再 P1（反查口径、类目导出、目录卫生），最后 P2（全量富化、文档门禁）；每个 WP 先红后绿、独立提交；历史 run 快照只读保留。

**关联** [plan.md](plan.md) §8；[PRD.md](PRD.md) §8 / FR-29–FR-34 / AC-19–AC-24。

## ADR-0026 · 用容器镜像固化部署路径（v1.13）

**状态** 已实施并验证（2026-11-29）：新增 `Dockerfile`、`.dockerignore`、`tests/test_deployment_artifact.py` 与 README §4/§7 容器命令；离线门禁通过。真实构建在本机 Docker 29.4.3 通过——`docker build -t safco-agent:0.1.0 .` 退出 0（镜像 `dba5834c4b2f`，2 GB）；`docker run --rm IMAGE --help` 退出 0；`id -u` 与 `id -g` 均为 10001；`playwright --version` = 1.65.2 且 headless Chromium 实际启动成功（`159.0.8154.6`）；默认命令能解析 `config/crawl.yaml`；以非 root 向挂载卷写入成功，而向 `/app/pyproject.toml` 写入被拒（源码 root 只读）。离线门禁另扫描 COPY 进镜像的 `safco_agent/`、`config/`、`README.md` 与 `pyproject.toml`，无密钥形状字面量；`.dockerignore` 以 `**/` 覆盖嵌套 `.env`、`__pycache__`、字节码与缓存目录。首次构建在 `python:3.11-slim-bookworm` 上因 Playwright 内置 Node 缺 `libatomic1` 失败（exit 127），已在同一层安装该库后重建通过。无 Docker daemon 的环境仍按 deferred 记录。需求与验收见 [PRD.md](PRD.md) §9（FR-35 / NFR-13 / AC-25）。

**背景** 此前“部署路径”只有 README §7 的文字，PRD §1、NFR-05 与 ADR-0006 都把容器镜像列为“机动时间内的可选交付”，评审无法直接构建或运行。这是题目 Expected scope“production-minded design → deployment path”下唯一的实质性缺口；其余字段弱项已由站点事实（无规格表）或采样策略（推荐 2/类目）解释。

**决策**

1. **单一 Dockerfile 即部署单元。** 不引入 compose 或 K8s 清单：原型是单进程批处理 CLI（NFR-11），编排层不增加可验证价值，只会扩大交付面。
2. **基镜像与浏览器。** `python:3.11-slim-bookworm` 对齐 `requires-python >=3.11`；`playwright install --with-deps chromium` 只装 Chromium 及必需系统库，浏览器固定在 `PLAYWRIGHT_BROWSERS_PATH=/ms-playwright`，便于非 root 读取。
3. **非 root 运行。** 以 `uid 10001` 运行；预建 `/app/data`、`/app/runs` 并**只对这两个卷挂载点 chown**，应用代码与配置保持 root 只读（最小权限）；README 说明 Linux 挂载目录的 ownership 处理。
4. **不可变包安装。** `pip install --no-cache-dir .`（非 editable），入口 `python -m safco_agent`，默认命令 `crawl --config config/crawl.yaml`。
5. **数据与密钥边界。** 数据、日志、导出只写挂载卷；凭据只在运行时 `-e` 注入，镜像的 `ENV`/`ARG` 不含 `*_API_KEY`（NFR-04 / NFR-12）。
6. **构建上下文收敛。** `.dockerignore` 排除 `.git`、`.env`、`.venv`、`data/`、`runs/`、`tests/`、缓存与本地工具配置，保留 `safco_agent/`、`config/`、`pyproject.toml`、`README.md`；镜像不携带本机证据或凭据。
7. **离线门禁 + 可选运行证据。** `tests/test_deployment_artifact.py` 断言上述不变量；`docker build`/`docker run` 作为 AC-25 的运行证据单独记录，缺 daemon 时显式 deferred。

**后果** 新增约 2 GB 镜像（实测 `safco-agent:0.1.0`，含 Chromium 199 MB、headless shell 126 MB 与约 325 MB 系统库）与首次构建的下载；不改变 CLI 命令、CSV 列、SQLite schema、请求/熔断/降级语义与历史快照。README 的 pytest 计数需随新增测试同步（当前 `139 passed, 1 skipped`），否则 `tests/test_docs_consistency.py` 直接失败。

**拒绝的方案** ①维持“只有 README 文字”的部署路径（评审无法执行，缺口不闭合）；②compose + K8s CronJob（原型无多服务，属过度设计）；③distroless/scratch（Chromium 动态依赖成本高，调试困难）；④把配置或密钥烘焙进镜像（违反 NFR-04 / NFR-12）。

**实施边界** 新增 `Dockerfile`、`.dockerignore`、`tests/test_deployment_artifact.py`；修改 `README.md`、`PRD.md`、`ADR.md`、`plan.md`。`safco_agent/*.py`、`config/crawl.yaml` 默认值、CSV 列、SQLite schema 与 `data/output/` 历史快照冻结。

**关联** [plan.md](plan.md) §9；[PRD.md](PRD.md) §9 / FR-35 / NFR-13 / AC-25；ADR-0006（交付组合）、ADR-0019（日志权威层）、ADR-0025（v1.12 证据一致性）。

## 审查反馈索引

| 实施项 | 问题 | 决策 | 需求与验收 |
| --- | --- | --- | --- |
| OBS-01 覆盖与反查 | #1 | ADR-0021 | FR-24 / AC-14 |
| OBS-02 关系与标题 | #2 | ADR-0024 | FR-25 / AC-15 |
| OBS-03 实体解码 | #3 | ADR-0022 | FR-26 / AC-16 |
| OBS-04 首屏上限与策略 | #4、#7 | ADR-0023 | FR-27 / AC-17 |
| OBS-05 文档证据 | #5、#7、#8 | ADR-0023 | FR-27 / AC-17 |
| OBS-06 来源槽位说明 | #6 | ADR-0022 | FR-26 / AC-16 |
| OBS-07 字段状态键 | #9 | ADR-0022 | FR-26 / AC-16 |
| OBS-12 未用代码 | #10 | ADR-0023 | FR-28 / AC-17 |
| OBS-08 Ruff 基线 | #11 | ADR-0023 | FR-28 / AC-18 |
| OBS-09 共享 SKU | #12 | ADR-0022 | FR-26 / AC-16 |
| OBS-10 库存验收 | #13 | ADR-0022 | FR-26 / AC-16 |
| OBS-11 提交卫生 | #14、#15 | ADR-0023 | FR-28 / AC-18 |
| OBS-13 交付一致性 | v1.12 复核 | ADR-0025 | FR-29–FR-34 / AC-19–AC-24 |
| OBS-14 部署工件 | v1.13 缺口 | ADR-0026 | FR-35 / NFR-13 / AC-25 |

## 复核记录

**开工时的 P0 站点探查已完成**（2026-11-28 10:15–10:40 +08:00，证据见 [`p0_check.md`](p0_check.md)）。结论：ADR-0002（JSON-LD 一级）、ADR-0004（HTTP 详情可用）、ADR-0009（请求检查）**成立**；**ADR-0003 的"UI 点击翻页"被证伪**，已改写为"只枚举合规可达列表页"；ADR-0011 区分可达集合处理比例与目录状态；ADR-0012 已取得推荐耗时实测（≈7–8 秒/PDP）。**ADR-0017/0018 的阈值未校准**——本次 P0 未观测到失败样本，保留默认值，待有真实失败分布再调。站点事实触发变更时，记录受影响的决策与验收项，并保留原判断的背景。

**v1.9 历史证据（2026-11-28）**　[P5 网关对照](runs/p5_comparison.json)相对当时的纯规则增加 3 个商品字段和 21 个变体字段。随后 [run5](runs/run5_full_enrichment_llm/output/run_report.json) 以官方端点复跑，OpenAI 返回 HTTP 429，DeepSeek 完成相同的补齐。所有新增变体值都是原名称中的 `50 pairs/box`，OraSoothe 的 `5-pack` / `25-pack` 仍未覆盖。[v1.10 验收](PRD.md) 将真实调用证据保留，按修正后规则和标注重新判断净增益。
