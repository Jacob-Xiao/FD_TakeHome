# P0 复核报告 — 站点假设与实测证据

| 项 | 内容 |
| --- | --- |
| 采样时间 | 2026-11-28 10:15–10:40（本地 +08:00）／02:15–02:40 UTC |
| 目标站点 | `https://www.safcodental.com` |
| 环境 | Python 3.13.7、httpx 0.28.1、Playwright（Chromium headless 151）、1440×900 |
| 限速 | HTTP 主动请求间隔 0.8–1.0 s；浏览器仅用于 PLP/PDP 渲染 |
| 依据 | `plan.md` §2（P0 复核项）、§3；`ADR-0002/0003/0004/0009/0012` 的 P0 条目 |
| 性质 | **只读测量**；未修改任何代码或文档；本报告为 P0 产出 |
| 并发说明 | 采样期间仓库代码被**另一进程**并发修改（新增 `safco_agent/logschema.py`、`runlog.py`、`tests/test_logging.py`、`logs`/`report` 子命令与 `duration_ms` 列）。本报告的全部结论只来自站点实测，与这些代码改动无关；本轮未修改任何代码。 |

> 结论速览：**发现层与详情层假设基本成立；翻页层假设被证伪**——站点 Next 是整页导航到 `?page=N`，而 robots.txt 明确 `Disallow: /*?page=`，且不存在合规替代翻页路径。因此"UI 点击翻页合规"不成立，`complete`（到达末页）在合规前提下不可达。

---

## 1. robots.txt（当次）

`GET https://www.safcodental.com/robots.txt` → 200，705 字节。共 27 条 `Disallow`，与本任务相关的关键条目：

| 规则 | 影响 |
| --- | --- |
| `Disallow: /*?p=` | 禁止 `?p=N` 分页 |
| `Disallow: /*?page=` | **禁止 `?page=N` 分页（站点 Next 链接正是此形态）** |
| `Disallow: /*?price*`、`/*?sortBy*`、`/*?manufacturer_name*`、`/*?pageType=*` | 禁止筛选/排序参数 |
| `Disallow: /catalogsearch/`、`/*search?*`、`/*q=__empty` | 禁止站内搜索入口 |
| `Disallow: /catalog/product/view/id/*`、`/catalog/category/view/id/*` | 禁止 ID 型直达 |
| `Sitemap: https://www.safcodental.com/sitemap.xml` | 声明 sitemap |

**判定**：`robots` 假设**成立**（确实限制分页查询参数）；但由此推出的"改用 UI 点击即可合规"**不成立**（见 §3）。

---

## 2. 分类发现（sitemap）

| 检查 | 结果 | 判定 |
| --- | --- | --- |
| `sitemap.xml` 子 sitemap | **11** 个（含 `catalog.xml`、`products.xml`） | 成立 |
| `catalog.xml` 分类 URL 数 | **173** | **成立**（与历史 173 一致） |
| 两个目标分类在 `catalog.xml` | 均在 | 成立 |
| Gloves 子分类 | **6** 个（chloroprene / glove-holder / latex / nitrile / surgical / vinyl） | 成立 |
| Sutures 子分类 | **8** 个（bone-grafting / cold-packs / iv-fluids / periodontal-dressings / surgical-blades / surgical-medicaments / suture-needles / sutures） | 成立 |
| `products.xml` 商品 URL 数 | **3,980** | **成立**（与历史 3,980 一致） |

---

## 3. 分类内翻页（核心发现）

### 3.1 总量与分页（浏览器实测）

| 分类 | 页码文案 | 每页 | 总页数 | 第 2 页文案 | 第 2 页集合 |
| --- | --- | --- | --- | --- | --- |
| Dental Exam Gloves | `1-12 of 92` | 12 | 8 | `13-24 of 92` | 与第 1 页不同 |
| Sutures & Surgical Products | `1-12 of 56` | 12 | 5 | `13-24 of 56` | 与第 1 页不同 |

**判定**：`92 / 56 / 12 条每页 / 8 页 / 5 页` 历史数字**全部成立**。

### 3.2 推广卡

- 浏览器每页渲染 **13** 个 `/product/` 锚点 = **12 个真实商品 + 1 个推广卡 `/product/clearance-item`**；
- 该推广卡在两个分类、两个页码上**都出现**；
- **服务端 JSON-LD `#itemlist` 恰为 12 条且不含 clearance**（`numberOfItems=12`）。

**判定**：推广卡假设**成立**；**过滤应以 JSON-LD ItemList 为权威集合**，DOM 仅作渲染核对。

### 3.3 Next 的真实行为（关键）

点击 Next（`a[aria-label*='Next' i]`）后，实际产生：

| 观测 | 值 |
| --- | --- |
| 页面 URL | `https://www.safcodental.com/catalog/gloves?page=2` |
| 请求记录 | `GET .../catalog/gloves?page=2`（`resource_type=other`，**整页导航**） |
| 同页其他请求 | `POST a5ulkntm8n-dsn.algolia.net/1/indexes/*/queries`（站点自身 Algolia 调用） |
| **robots 命中** | **`\?page=` → 违反 `Disallow: /*?page=`** |

Sutures 同样：`GET .../sutures-surgical-products?page=2`，命中同一规则。

**判定：`ADR-0003/0009` 的"UI 点击分页合规"假设被证伪。**

### 3.4 是否存在合规替代翻页入口

| 入口 | 状态 | JSON-LD 结果 | robots | 可用性 |
| --- | --- | --- | --- | --- |
| `/catalog/gloves/page/2` | **404** | — | 允许 | ✗ 不存在 |
| `/catalog/gloves/p/2` | **404** | — | 允许 | ✗ 不存在 |
| `/catalog/gloves?page=2` | 200 | **仍返回第 1 页 12 条**（canonical 归一为无参 URL） | **禁止** | ✗ 无效且违规 |
| `/catalog/gloves?p=2` | 200 | **15 条**、与第 1 页仅交 2 条 | **禁止** | ✗ 不可靠且违规 |
| `/catalog/gloves?product_list_limit=all` | 200 | **15 条**（与 `?p=2` 同一集合，canonical 归一） | 允许 | ✗ 不等于全量 92 |

补充：`?p=2`、`?p=3`、`?product_list_limit=all` 三者在早期轮次中均返回**同一组 15 条**，且与第 1 页集合不同——说明**任何查询参数都会触发一条不可靠的 15 条列表**，不能作为全量入口。

**判定**：**不存在合规且有效的翻页路径**；服务端对 `?page=` 不生效（返回第 1 页），浏览器仅靠 Algolia 客户端翻页。

### 3.5 合规可达上限（无分页）

以"父分类第 1 页 + 各子分类第 1 页"为合规集合（各页均无查询参数）：

| 分类 | 父分类页1 | 子分类页1 并集（去推广） | 公布总数 | 合规覆盖率 | 仍需第 2 页的子分类 |
| --- | --- | --- | --- | --- | --- |
| Gloves | 12 | **≈39** | 92 | **≈42%** | nitrile 61（6 页）、latex 16（2 页） |
| Sutures | 12 | **≈50** | 56 | **≈89%** | bone-grafting 14（2 页）、blades 15（2 页） |

子分类合计与父分类的关系：Sutures 子分类合计 **56 = 父分类 56**（自洽）；Gloves 子分类合计 **94 ≈ 父分类 92**（存在跨子分类重复）。

**判定：`complete`（"确认到达末页"）在合规前提下不可达**，需调整验收口径。

---

## 4. 商品详情（PDP 抽查）

每个分类抽查 2 个（含多变体）：

| 商品 | 状态 | 变体数 | 图片 | 价格 | 库存 | category（3 级） |
| --- | --- | --- | --- | --- | --- | --- |
| `safco-nitrilex-surpass-trade` | 200 | **5** | 1 | 15.99 | InStock | Dental Supplies > Dental Exam Gloves > Nitrile gloves |
| `lavender-nitrile` | 200 | **5** | 1 | 38.99 | InStock | Dental Supplies > Dental Exam Gloves > Nitrile gloves |
| `surgifoam-reg` | 200 | **2** | 1 | 214.49 | InStock | Dental Supplies > Sutures & surgical products > Surgical medicaments and packing |
| `orasoothe-reg-sockit-gel` | 200 | **3** | 2 | 9.99 | InStock | Dental Supplies > Sutures & surgical products > Surgical medicaments and packing |

- `ProductGroup` 字段：`url/name/description/sku/image/brand/category/aggregateRating/productGroupID/hasVariant` **齐全**；
- `BreadcrumbList` 为 **5 级**（Home > Dental Supplies > 目标分类 > 子分类 > 商品），比 `category` 多一级 Home；
- **注意大小写**：Sutures 的 `category` 写作 `Sutures & surgical products`（小写 s），匹配需忽略大小写。

**判定：PDP 服务端 JSON-LD 假设成立**；`httpx` 直连即可拿到全部核心字段。

---

## 5. 变体与包装

| 检查 | 结果 | 判定 |
| --- | --- | --- |
| 变体数量 | 5 / 5 / 2 / 3（抽样） | 成立 |
| 变体 SKU | 独立（如 `1027990`…`1028001`） | 成立 |
| 变体价格/库存 | 每变体独立 `offers.price` + `availability` | 成立 |
| **pack size 来源** | 变体 **name** 内，如 `x-small 300/box`、`x-large 250/box` | 成立（可从名称解析） |
| 变体控件形态 | **无 `<select>`、无 radio**；页面 59 个 `x-data` 组件，HTML 内 `qty_break`×4、`minQty`×12、`itemQty`×8 | 需按内嵌 JSON/Alpine 处理 |
| **规格表** | `<table>` = **0**、"Specifications"/"Additional Information" = **0** | **成立：无规格块** |

**判定**：变体以 JSON-LD 为准即可；`unit/pack` 从变体名正则提取；**规格（specifications）只能机会性抽取**，与 `plan.md §4`、PRD 字段 10 的既有判断一致。

---

## 6. 推荐区（alternative products）

| 分类 | 商品 | 渲染耗时（含滚动触发） | 推荐块 | 链接数 | 四态 |
| --- | --- | --- | --- | --- | --- |
| Gloves | `safco-nitrilex-surpass-trade` | **8.4 s** | 1（`[id*="recommend"]`） | **13** | `found` |
| Sutures | `surgifoam-reg` | **7.1 s** | 1（`[id*="recommend"]`） | **13** | `found` |

- 推荐区为**JS 渲染**，必须浏览器 + 滚动触发；服务端 HTML 只含 `recommendedProducts` / `relatedProducts` 等标记，无 `/product/` 链接；
- 单 PDP 补齐成本 **≈7–8 s**；若对全部 148 个商品补齐 ≈ **18–20 分钟**（单浏览器串行）。

**判定：推荐区假设成立（JS 渲染、可取得）**；`ADR-0012` 的"先测耗时再排预算"已获得实测值。

---

## 7. 假设逐条判定

| # | 假设（来源） | 判定 | 证据 |
| --- | --- | --- | --- |
| 1 | Magento2 + Hyvä；PLP 客户端渲染 | **成立** | 服务端 HTML `/product/` 锚点 = **0**；浏览器 = 13 |
| 2 | sitemap：173 分类 / 3,980 商品 | **成立** | 实测 173 / 3,980 |
| 3 | Gloves 92（8 页）/ Sutures 56（5 页） | **成立** | `1-12 of 92`、`1-12 of 56` |
| 4 | 每页混入推广卡 | **成立** | `/product/clearance-item` 两分类两页均现；JSON-LD 已剔除 |
| 5 | 分页存在、可用 | **成立**（技术上） | 第 2 页 `13-24`，集合变化 |
| 6 | **UI 点击 Next 合规** | **不成立（证伪）** | Next = `<a href="?page=2">`，整页导航命中 `Disallow: /*?page=` |
| 7 | 服务端可按参数取后续页 | **不成立** | `?page=2` 仍返回第 1 页 12 条；`?p=2` 只有不可靠的 15 条 |
| 8 | PDP 含 `ProductGroup` + `BreadcrumbList` | **成立** | 4/4 抽样均有 |
| 9 | 变体含独立 SKU/价格/库存 | **成立** | 5/5/2/3 变体，字段齐全 |
| 10 | pack size 可从变体名解析 | **成立** | `300/box`、`250/box` |
| 11 | 无规格表 | **成立** | `<table>`=0，规格文案=0 |
| 12 | 推荐区为 JS 渲染但可取得 | **成立** | 两分类各 13 链接，7–8 s |
| 13 | 分类归属可从 PDP `category` 反查 | **成立但代价高** | 20 个随机商品仅 1 个命中目标分类 → 需扫描全部 3,980 个 PDP（≈66 min @1 rps） |
| 14 | `complete` 可达（到末页） | **不成立** | 合规无翻页路径 |

---

## 8. 需要调整的决策（建议，待批准后再改文档/代码）

| # | 调整项 | 建议 | 影响 |
| --- | --- | --- | --- |
| A1 | `ADR-0003` / `ADR-0009`：删除"UI 点击分页合规"的表述 | 改记为"**Next 是导航到 `?page=N`，被 robots 禁止**；禁止点击翻页"；并把该项加入 `plan.md §2` 的 robots 行 | 直接改变枚举策略 |
| A2 | 枚举策略（三选一） | **A2-a（推荐）**：父分类 + 子分类**第 1 页**（合规），覆盖率 Gloves≈42%/Sutures≈89%，标 `partial`；<br>**A2-b**：`products.xml` 全量 PDP + `category` 反查补齐（合规但 ≈66 min，且需 3,980 次请求）；<br>**A2-c**：驱动 Algolia 组件 `refine()` 而不触发 `?page=` 导航（不产生违规请求，但触及"不直连搜索后端"的边界，需单独决策） | 覆盖率与工时 |
| A3 | 完成口径 | 增补"**合规可达**"概念：`complete` 仅对"无分页约束的分类"成立；受 robots 约束的分类标 `partial` 并注明 `pagination_disallowed`（可扩展 PRD 的 partial 原因枚举） | 影响 AC 判定与报告字段 |
| A4 | 推荐区预算 | 采用实测 7–8 s/PDP；若对 148 个商品补齐 ≈18–20 min，建议只对抽样或 Top-N 补齐，其余记 `not_attempted` | 影响 S 阶段工时 |
| A5 | 规格字段 | 维持"机会性抽取"，并在报告 `specifications_null_rate` 中体现；不承诺覆盖 | 与既有判断一致 |

---

## 9. 复现要点

- robots：`GET /robots.txt`（705 B）
- 分页：Playwright 打开目标分类 → 读 `X-Y of N` → 点击 `a[aria-label*='Next' i]` → 记录 `page.url` 与 `request` 事件（关键：出现 `?page=2` 的 document/other 请求）
- 参数对照：分别 `GET` 无参 / `?page=2` / `?p=2` / `?product_list_limit=all`，解析 `#itemlist` 的 `numberOfItems` 与 SKU 集合
- PDP：`GET /product/<slug>`，解析 `ProductGroup` 与 `BreadcrumbList`
- 推荐区：Playwright 打开 PDP → 滚动 6×1200px → 统计 `[id*="recommend"]` 内 `a[href*="/product/"]`

> 本报告只做测量与建议；未改动 `plan.md` / `PRD.md` / `ADR.md` / 代码。上表 A1–A5 需你确认后再落地。
