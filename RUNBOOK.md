# 单股预测操作手册

> 以 **600183 生益科技** 为贯穿实例。换任何代码都一样，把 `600183` 替换掉即可。
> 本手册里每一条命令都在 2026-12-09 22:40（Asia/Shanghai）实跑验证过，
> 引用的数值是当时真实接口的返回值，不是示例占位。

---

## 零、最短路径（已经很熟的话看这一段就够）

```bash
# 1. 免费先体检：不花钱，确认数据可用、复权口径正常
curl -s "localhost:8000/api/snapshot/600183" \
  | jq '.snapshot | {name:.identity.name, tradable:.status.tradable,
                     missing:.meta.missing, unavailable:.meta.unavailable,
                     复权自检:{kline:.technical.ret_1d_pct, quote:.price.pct_chg}}'

# 2. 生成观点：花钱（约 4 分钱）、约 31 秒
#    直接出人话版纯文本（想看原始 JSON 就把 -r '.plain_text' 换成 '.prediction'）
curl -s -X POST localhost:8000/api/analyze -H 'Content-Type: application/json' \
     -d '{"code":"600183","horizon":5}' | jq -r '.plain_text'

# 3. 五个交易日后结算，然后看统计
curl -s -X POST localhost:8000/api/evaluate | jq '.result'
curl -s localhost:8000/api/stats | jq '.stats | {counts, model, criteria}'
```

> **jq 的两个中文坑**（都实测踩过，一次能刷出几十行报错）：
>
> 1. **构造对象时，中文键必须加引号**：写 `"名称": .identity.name`，
>    不能写 `名称: .identity.name`，否则报
>    `May need parentheses around object key expression`。
>    纯 ASCII 键（`pred_id`、`cached`）可以不加引号。
> 2. **读取中文键必须用方括号**：人话版 `.plain` 的键全是中文，
>    要写 `.plain["一句话结论"]`，**不能**写 `.plain.一句话结论`，
>    否则报 `try .["field"] instead of .field for unusually named fields`。
>
> ```bash
> # ✅ 对
> curl -s localhost:8000/api/prediction/32 | jq -r '.plain["一句话结论"]'
> # ❌ 错
> curl -s localhost:8000/api/prediction/32 | jq -r '.plain.一句话结论'
> ```
>
> 嫌麻烦就直接用纯文本端点，完全绕开 jq：`curl -s localhost:8000/api/prediction/32/plain`

下面是每一步为什么这么做。

---

## 一、前置条件（每次开机检查一次）

```bash
docker compose ps                                   # 应为 Up (healthy)
curl -s localhost:8000/health | jq '{llm_ready, data_source, counts, warnings}'
```

`llm_ready` 必须是 `true`。判定逻辑在 `app/config.py:81`：**key 非空且不以 `sk-xxx` 开头**。

> ⚠️ **改了 `.env` 必须重建容器才生效。**
> `docker compose` 只在**创建容器时**注入 `env_file`，改完 `.env` 光重启进程没用。
> 本项目踩过一次：`.env` 比容器启动时间晚 7 分钟，`llm_ready` 一直是 false。
>
> ```bash
> docker compose up -d --force-recreate     # 镜像没变时用这个，秒级
> docker compose up -d --build              # 改了 app/ 下的代码时用这个（pip 层有缓存，也快）
> ```
>
> 两种方式都**不会**丢数据：`./data` 是持久卷，SQLite 和因子缓存都在里面。

---

## 二、第 1 步：免费取因子快照（强烈建议先做）

`/api/snapshot/{code}` **不调用 LLM，不花钱**，但会把 28 类因子全抓一遍。
先跑它有三个好处：确认标的可分析、提前发现数据问题、给 LLM 调用预热缓存（快照 TTL 6 小时，
第 2 步会直接命中，省掉 15 秒抓取时间）。

```bash
curl -s "localhost:8000/api/snapshot/600183" | jq '.snapshot.meta'
```

600183 实测返回：

| 字段 | 值 | 怎么读 |
|---|---|---|
| `symbol` | `600183.SH` | 沪市主板 |
| `as_of_date` | `2026-12-09` | 因子基准日，**结算就从这天往后数** |
| `data_source` | `tencent` | 当前走降级源（境外网络东财被封） |
| `missing` | `[]` | ✅ 该有的因子都拿到了 |
| `unavailable` | 6 项 | 结构性缺失，见下表 |

### `missing` 与 `unavailable` 的区别（容易看错）

- **`missing`** = 本应有但这次没取到 → **异常**，要查
- **`unavailable`** = 当前数据源根本不提供 → **预期行为**，不是故障

600183 的 6 项 `unavailable`（腾讯源固有，境内网络切回 akshare 后会自动消失）：

| 缺失项 | 后果 |
|---|---|
| `fund_flow` | 无主力/超大单净流入，看不到资金面 |
| `financial` | 无 ROE/营收净利同比/毛利率，只有 PE/PB 估值 |
| `industry_perf` | 无板块行情，**无法剥离板块 beta**（个股涨跌分不清是自己强还是跟着板块涨） |
| `events` | 无公告列表，**看不到业绩预告/减持/立案等硬事件** |
| `news` | 无新闻舆情 |
| `market.breadth` | 无涨跌家数，市场情绪只能靠指数和成交额推断 |

> 对 600183 来说 `events` 缺失尤其可惜：它 5 日跌 16.92%，
> **这种跌法很可能有具体事件驱动**（减持/业绩预警/板块杀跌），而当前数据源看不到公告。
> LLM 会在 `data_gaps` 里声明这个盲区——一定要读那一段，别只看结论。

### 两个必做的自检

```bash
# 自检 A：复权口径。这两个数必须相等，不等说明 hfq/qfq 出了问题（见 status.md §三.2）
curl -s "localhost:8000/api/snapshot/600183" \
  | jq '.snapshot | {kline:.technical.ret_1d_pct, quote:.price.pct_chg}'
# 600183 实测：-3.03 / -3.03  ✅

# 自检 B：交易状态硬门槛。tradable=false 时不要浪费钱去分析
curl -s "localhost:8000/api/snapshot/600183" | jq '.snapshot.status'
```

600183 的 `status` 实测：

```
is_st: false          is_delisting_risk: false    is_suspended: false
is_new_listing: false limit_up_today: false       limit_down_today: false
limit_pct: 0.1        limit_up_price: 73.37       limit_down_price: 60.03
kline_stale_days: 0   tradable: true              warnings: []
```

`limit_pct: 0.1` 确认是 10% 板（主板）。`66.7 × 1.1 = 73.37`、`× 0.9 = 60.03`，
涨跌停价对得上昨收，说明板别判定正确。创业板/科创板（300xxx / 688xxx）这里是 `0.2`。

`kline_stale_days: 0` 表示 K 线是最新的。**停牌判定不是用固定天数阈值**，
而是拿个股最后交易日和大盘指数比（见 status.md §三.5 缺陷 1），所以春节国庆长假不会误判。

---

## 三、第 2 步：生成预测（这一步花钱）

```bash
curl -s -X POST localhost:8000/api/analyze -H 'Content-Type: application/json' \
     -d '{"code":"600183","horizon":5}' | jq '.'
```

请求体只有三个字段：

| 字段 | 必填 | 说明 |
|---|---|---|
| `code` | ✅ | 也接受 `symbol`。`600183` / `600183.SH` / `sh600183` 都能识别 |
| `horizon` | ❌ | 交易日数，**1~20**，缺省取配置值 5。传 `0` 会明确报 400，不会被静默换成默认值 |
| `force` | ❌ | `true` = 忽略当日缓存强制重跑，见第五步 |

### 成本与耗时（600519 实测，600183 同量级）

| 项 | 值 |
|---|---|
| prompt tokens | 6817（快照约 5k + system 约 2k） |
| completion tokens | 656 |
| 快照抓取 | 15.3 秒（**若第 1 步已跑过则接近 0，命中缓存**） |
| LLM 调用 | 15.8 秒 |
| 合计 | 约 31 秒 / 约 4 分人民币 |

`horizon` 不影响 token 量（快照是同一份），所以 1 日/5 日/10 日预测**成本相同**。

### 什么时候跑最准

`/api/snapshot` 返回的 `session.phase` 会告诉你在哪个时段：

| phase | 含义 | 适不适合预测 |
|---|---|---|
| 盘前 | 用的是上一交易日数据 | 可以，但 `as_of_date` 是昨天 |
| 盘中 | 实时快照，**可能延迟 15 分钟以上**，非交易所直连 | 不建议，因子还在变，且当天哈希不稳定 |
| **盘后** | 已收盘，**当日数据为最终值** | ✅ **最佳** |
| 休市 | 最近交易日收盘数据 | 可以，但 `as_of_date` 不会前进 |

现在是 22:40，600183 的 `session` 实测：`phase: "盘后"`、`desc: "已收盘，当日数据为最终值"`、
`intraday_data: false`。**这是最理想的预测时点**——数据定型，当天再跑多少次哈希都一样。

---

## 三·五、给人看的结果：人话版（推荐先看这个）

原始 JSON 是写给程序的：字段路径、百分比区间、Brier、置信度，普通用户读不下去。
`app/plain.py` 提供一层**确定性翻译**，三个入口都能拿到：

```bash
# ① 纯文本，可直接粘到微信/终端（最省事）
curl -s localhost:8000/api/prediction/32/plain

# ② JSON 里同时带结构化人话版 + 纯文本
curl -s localhost:8000/api/prediction/32 | jq '.plain'
curl -s localhost:8000/api/prediction/32 | jq -r '.plain_text'

# ③ /api/analyze 的返回里也直接带，不用二次请求
curl -s -X POST localhost:8000/api/analyze -H 'Content-Type: application/json' \
     -d '{"code":"600183","horizon":5}' | jq -r '.plain_text'

# ④ 网页：模型观点面板右上角「人话版 / 专业版」切换，默认人话版
```

输出长这样（600183 实测节选）：

```
【结论】未来 1 个交易日方向不明、以震荡为主，模型估计上涨可能性约 52%，把握很小，基本等于猜。
【价格可能落在】63.84 ~ 66.44 元
【支持这个判断的理由】
  1. 最近60日涨跌：最近60天（约一个季度）大幅跌了 55.78%
  2. 偏离60日均线：低于均线 35.13%，严重偏离，回归均线的压力较大
  3. RSI强弱指标：54.9，多空力量接近均衡
【当前看不到的重要信息】
  1. 看不到主力资金进出 …
【上面这些指标是什么意思】
  1. RSI强弱指标：0~100，衡量最近14天涨跌力度，越高越接近「涨过头」 …
```

它做了五件原始 JSON 不做的事：

| 原始 JSON | 人话版 |
|---|---|
| `expected_range_pct: [-2.4, 2.8]` | `63.84 ~ 66.44 元`（按现价换算成钱） |
| `technical.bias_ma60_pct = -35.13` | `偏离60日均线：低于均线 35.13%，严重偏离，回归均线的压力较大` |
| `prob_up: 0.52` + `confidence: 低` | `把握很小，基本等于猜` |
| `unavailable: ["fund_flow", ...]` | `看不到主力资金进出` / `看不到公司公告（业绩预告、股东减持…）` |
| `outcome: {hit:1, brier:0.1}` | `猜对了` + 一句"方向对≠能赚钱"的提醒 |
| `MA5`、`RSI14`、`DIF/DEA`、`beta`、`PE_TTM` | 全部译成中文；末尾附**只解释本次用到的**指标小词典 |

### 为什么不再调一次 LLM 来"写人话"

三个理由，都是硬理由：

1. **不额外花钱**，也不多等 15 秒
2. **不引入新的编造风险**——再问一次模型，它可能把数字改写错
3. **可复现**：同一条预测永远翻成同一句话

更关键的是第 4 点：**字段解释一律以 `app/factors/*.py` 的真实算法为准，不照抄模型自己的解说。**
实测模型会解说错——它写 `vol_ratio_5d = 0.74，成交热度略低于**20日**均值`，
而 `quote.py:180-183` 的算法是「今日成交量 ÷ **前 5 日**均量」，跟 20 日毫无关系。
人话版会丢弃这类错误解说，只保留我们按代码算出来的读法。

### 已知取舍

- 翻译按**叶子字段名**归一化，不看前缀。这是刻意的：实测 30 条预测里同一个字段
  被写成 60 种路径（见 §四），按完整路径查会漏掉 14.3%。
- 模型写错前缀时，人话版会**悄悄修正**（按叶子名找到真身），所以人话版看起来比
  专业版更"干净"。要审计模型到底写了什么路径，得看专业版或 `key_drivers` 原文。
- 词典外的字段不编造译名，退回「中文标签：原始值」；连标签都没有就原样保留。

---

## 四、第 3 步：读懂返回结果（专业版）

返回体顶层关键字段：

```
ok, cached, pred_id, symbol, as_of_date, horizon_days,
prediction, llm_meta, timing_ms, warnings, missing, snapshot, disclaimer
```

`prediction` 内部：

| 字段 | 600519 实测样例 | 怎么读 |
|---|---|---|
| `direction` | `看涨` | 三值：`看涨` / `看跌` / `震荡` |
| `prob_up` | `0.68` | 窗口内收涨概率。**与 direction 强绑定**，见下 |
| `confidence` | `中` | 高/中/低 |
| `expected_range_pct` | `[-0.5, 4.2]` | 涨跌幅区间（%），乘 `base_close` 得绝对价位 |
| `summary` | 126 字 | 一段话结论 |
| `key_drivers` | 8 条 | **核心**：每条都带字段名，可逐条回查快照 |
| `risks` | 3 条 | 反向因素 |
| `invalidation` | 跌破 MA5(1511.176) 且 RSI14 下穿 55… | **证伪条件**，最有价值的一段 |
| `scenario_bull` / `scenario_bear` | 突破 52 周高 1539.98… / 放量跌破 MA20(1472.259)… | 两种情形 |
| `data_gaps` | 无资金流/财务/行业/公告/新闻… | **盲区声明，必读** |

### `direction` 与 `prob_up` 的硬约束（`app/llm.py:88-94`）

模型不能自相矛盾，schema 层就会拦：

- `看涨` → 必须 `prob_up ≥ 0.55`
- `看跌` → 必须 `prob_up ≤ 0.45`
- `震荡` → 必须 `0.45 ≤ prob_up ≤ 0.55`

所以看到 `prob_up=0.68` 就知道方向必然是看涨，不存在"看涨但概率 0.51"这种模糊输出。
`prob_up` 还有上下限（`PROB_FLOOR` / `PROB_CEIL`），防止模型给出 0.99 这种过度自信的值。

### 一定要自己抽查 `key_drivers`

`key_drivers` 带字段名只是**形式合规**。程序内置的那道可追溯校验（`app/llm.py`，
要求一半以上依据含字段名特征）**只检查"有没有像字段名的东西"，不检查路径能否解析**——
2026-12-09 实测 30 只股票、29 次调用 `attempts` 全为 1，即内置校验**一次都没拦住**
下面这些真实存在的引用瑕疵。所以必须自己抽查。

#### 30 只股票 × 217 条引证的实测基线（2026-12-09）

| 口径 | 结果 |
|---|---|
| 凭空捏造字段 | **0** |
| 编造数值 | **0** |
| 数值为真 | **217/217 = 100%** |
| 路径写法精确 | 185/217 = **85.3%** |
| 路径写错或未限定（但值对得上） | 31/217 = 14.3% |

**结论：模型不编数字，但会写错字段路径。** 31 条里 16 条是裸字段名（无前缀，搜索仍可定位，
属轻微），15 条是真写错前缀，且错得很有规律：

```
price.*     -> technical.*   ×8      price.*     -> valuation.*   ×4
technical.* -> valuation.*   ×2      technical.* -> status.*      ×1
```

模型把 `price.*` 当成"一切价格类指标"的万能前缀，而实际 schema 是：
**收益率/均线/RSI/量比在 `technical.*`，52周区间与 PE/PB 在 `valuation.*`，
交易状态在 `status.*`；`price.*` 只放实时行情快照字段**
（`price` `pct_chg` `open` `high` `low` `pre_close` `amount_yi` `vol_ratio` `turnover_pct` 等）。

还有个**同名陷阱**：`ret_60d_pct` 在快照里有两个——`price.ret_60d_pct`（腾讯源不提供，
恒为 `null`）和 `technical.ret_60d_pct`（从 K 线算出，有真值）。601688 那次模型写
`price.ret_60d_pct = -9.95`，路径指向 null 字段但**数值取自 technical 的真值，是对的**。
所以遇到"路径存在但值为 null"的指控，先去别的因子块找同名字段，再下造假的结论。

抽查方法（把 `analyze` 的完整响应存成文件后跑）：

```bash
curl -s -X POST localhost:8000/api/analyze -H 'Content-Type: application/json' \
     -d '{"code":"600183","horizon":5}' > /tmp/p183.json

python3 - <<'PY'
import json, re
d = json.load(open('/tmp/p183.json')); snap, pred = d['snapshot'], d['prediction']
RE = re.compile(r'\b([a-z_][a-z0-9_]*(?:\.[a-z0-9_]+)*)\s*=\s*'
                r'(-?[\d.]+|"[^"]*"|\'[^\']*\'|[^\s，,、）]+)')
NULLISH = {'null', 'none', 'n/a', 'nan', ''}

def flatten(o, p=''):
    if isinstance(o, dict):
        for k, v in o.items(): yield from flatten(v, f'{p}.{k}' if p else k)
    elif isinstance(o, list):
        for i, v in enumerate(o): yield from flatten(v, f'{p}[{i}]')
    else: yield p, o
flat = dict(flatten(snap))
by_leaf = {}
for p, v in flat.items(): by_leaf.setdefault(p.split('.')[-1].split('[')[0], []).append((p, v))

def eq(claimed, actual):
    if claimed is None or actual is None:
        return str(claimed).strip().lower() in NULLISH and (
            actual is None or str(actual).strip().lower() in NULLISH)
    try: return abs(float(claimed) - float(actual)) <= max(0.011, abs(float(actual)) * 0.005)
    except (TypeError, ValueError):
        return str(claimed).strip().strip('"\'') == str(actual).strip().strip('"\'')

def unq(s):
    s = str(s).strip()
    return s[1:-1] if len(s) >= 2 and s[0] == s[-1] and s[0] in '"\'' else s

stats = {'通过': 0, '路径瑕疵': 0, '造假': 0, '散文': 0}
for text in pred['key_drivers'] + pred['risks']:
    m = RE.search(text)
    if not m: stats['散文'] += 1; continue
    path, claimed = m.group(1), unq(m.group(2))
    if path in flat:                                  # 路径精确命中
        real, val = path, flat[path]
    else:                                             # 裸名或写错前缀：按末段搜索
        cands = by_leaf.get(path.split('.')[-1], [])
        hit = next(((p, v) for p, v in cands if eq(claimed, v)), cands[0] if cands else None)
        if not hit:
            stats['造假'] += 1; print(f'  造假  {path}: 快照中无此字段'); continue
        real, val = hit
    if not eq(claimed, val):
        stats['造假'] += 1; print(f'  造假  {path}: 声称={claimed!r} 实际={val!r}'); continue
    if real != path:
        stats['路径瑕疵'] += 1; print(f'  路径  {path}  应为 {real}  值={val!r} 对')
    else:
        stats['通过'] += 1; print(f'  通过  {path} = {val!r}')
print(f"\n  {stats}")
PY
```

三种结果的严重程度完全不同，处理方式也不同：

| 标记 | 含义 | 怎么办 |
|---|---|---|
| **`造假`** | 字段不存在，或字段存在但值对不上 | 这次输出不可信，`force=true` 重跑 |
| **`路径`** | 值正确但路径写错/未限定 | 结论可用，但**别照抄它的字段名去查**，按"应为 xxx"查 |
| **`通过`** | 路径与值都精确 | — |

> 判等口径的两个坑，都是实测踩出来的：
> 1. **`null` 要与 `None` 视为相等** —— 模型常把 JSON 的 `null` 写成字符串，
>    直接 `str(actual) == claimed` 会误判（`"None" != "null"`）。
> 2. **数值容差要带相对项** —— 固定 `0.011` 对 `macd_hist=1.8532` 够用，
>    对 `ma60=1511.176` 这种大数会把四舍五入差当成不符。取 `max(0.011, 实际值×0.5%)`。
>
> 早期版本的校验脚本用固定容差 + 不剥引号 + 只认两段路径，
> 在同样这 217 条上误判率高达 **22%**（把 47 条正确引用报成不符）。
> **校验器本身也要先被验证**，否则它给出的"造假率"比模型的还高。

### 600183 的解读陷阱（实例，务必看一眼）

当前快照里有一组**互相打架**的信号：

| 字段 | 值 | 单独看像什么 |
|---|---|---|
| `ret_5d_pct` | **-16.92** | 5 日暴跌 |
| `bias_ma60_pct` | **-35.13** | 价格比 60 日均线低 35%，深度偏离 |
| `pos_in_range_pct` | **10.2** | 位于近期区间最低 10% 分位 |
| `ma_alignment` | `纠缠` | 均线没有方向 |
| `macd_hist` | **+3.8083** | ⚠️ **红柱，看着像转强** |
| `rsi14` | 54.9 | 中性偏强，完全不像超卖 |
| `vol_ratio_5d` | 0.54 | 量能只有 5 日均值一半，**缩量** |

`macd_hist` 为正 + `rsi14` 中性，字面上是"跌势放缓、有企稳迹象"；
但 -35% 的 60 日偏离和 10% 分位说明这是一只**已经腰斩式下杀的票**，
而 `vol_ratio_5d=0.54` 的缩量意味着**没有资金在这个位置接盘**。

这类组合最容易让模型（和人）讲出"超跌反弹在即"的故事。**判断要点**：
缩量下跌中的 MACD 红柱只是二阶导数转正，不代表趋势反转；
而 `industry_perf` 缺失意味着你**分不清这是个股问题还是整个板块在杀**——
生益科技属覆铜板/PCB 材料，如果是板块性下杀，个股技术面再"企稳"也没用。

所以拿到 600183 的预测后，重点不是看它说涨还是跌，而是看：
1. `data_gaps` 有没有承认看不到公告和板块
2. `invalidation` 给的证伪条件是否**可观测、可执行**（有具体价位，而不是"若情绪恶化"）
3. `key_drivers` 有没有**只挑对自己结论有利的因子**（比如只提 macd_hist 不提 bias_ma60_pct）

第 3 点是这套方法最难防的失效模式：字段名全都真实存在、数值全都对得上，
但**选择性引用**依然能拼出一个误导性结论。可追溯校验拦不住这个，只有人能拦。

---

## 五、第 4 步：重复调用与强制重跑

### 同一天再跑一次：免费

去重键是 **`symbol` + `as_of_date` + `horizon_days` + `snapshot_hash`** 四元组
（`app/main.py:176`，在调用 LLM **之前**就短路返回）。

```bash
curl -s -X POST localhost:8000/api/analyze -H 'Content-Type: application/json' \
     -d '{"code":"600183","horizon":5}' | jq '{cached, pred_id, llm:.timing_ms.llm}'
# 命中时：cached=true，timing_ms.llm=0，不产生任何 DashScope 请求
```

`snapshot_hash` 是**白名单式**的（`app/snapshot.py:239`）：只取 `as_of` + 7 个因子块
（technical / valuation / fund_flow / financial / relative / industry_perf），
**刻意排除 `generated_at` / `session` / `kline_recent`** 这些每次都变但不影响判断的字段。
所以盘后反复调用一定命中缓存；盘中则可能因为因子变化而重新计费——这也是盘后跑更划算的另一个原因。

> **实测印证**：2026-12-10 09:23:09 与 09:24:20 对 600183 连点两次（相隔 71 秒），
> 生成了 **pred_id 31 和 32 两条**，没有命中去重——因为那是盘前集合竞价时段，
> 行情在动、哈希随之变化。**盘中/盘前每点一次就花一次钱**，要省钱就等收盘后再跑。

想换 `horizon` 得到不同观点（比如同时看 5 日和 10 日）会各自生成一条，因为 horizon 在去重键里。

### `force=true`：覆盖旧记录

```bash
curl -s -X POST localhost:8000/api/analyze -H 'Content-Type: application/json' \
     -d '{"code":"600183","horizon":5,"force":true}' | jq '{cached, pred_id}'
```

`force=true` 会**重新花钱调 LLM**，然后（`app/db.py:179-195`）：
1. UPDATE 覆盖同一条 `pred_id`（不会新增记录）
2. **DELETE 该 pred_id 的旧 outcome**

第 2 点是关键：方向和概率都变了，原来的命中判定和 Brier 已经不对应新 payload，
留着会污染统计。删掉后由结算任务按新 payload 重新打分。
所以 `pred_id` 不变但 `created_at` 会更新，历史版本**不保留**。

> 什么时候需要 force：抽查发现 `key_drivers` 有 ❌、或你改了提示词、
> 或快照里某个因子明显取错了想重抓。日常不需要。

---

## 六、第 5 步：结算与统计

### 结算什么时候发生

- **自动**：`evaluate_due` 定时任务，**每个交易日 15:45**（Asia/Shanghai，周一至周五）
- **手动**：`curl -s -X POST localhost:8000/api/evaluate | jq '.result'`
- **落库即试**：`/api/analyze` 写库后会立刻试结算一次（`app/main.py:222-227`），
  这样补录历史预测时当场就能出结果

`horizon=5` 意味着**至少要等 5 个交易日**。没到期时 `forward_return()` 返回 None，
`evaluate_one` 直接跳过、**不写脏结果**（`app/evaluate.py:55-56`）。
提前手动结算不会出错，只会得到 `{"scanned":N,"settled":0,"pending":N}`。

### 结算口径（重要，别误读结果）

`forward_return(kline, as_of, horizon)`（`app/factors/quote.py:256`）：
从 `as_of_date` 当天（若当天非交易日则取 ≤ as_of 的最后一根）**往后数 horizon 根 K 线**，
用两端的 close 算收益率。

- 起点和终点取自**同一次抓取的同一序列**，所以前复权的重新锚定自然抵消——
  **即使预测和结算之间发生了分红除权，验证结果依然正确**（status.md §三.2 已论证）
- 数的是**交易日**不是自然日，停牌会自动跨过

命中判定（`app/evaluate.py:34-39`）：

| direction | 命中条件 |
|---|---|
| `看涨` | 实际收益 > 0 |
| `看跌` | 实际收益 < 0 |
| `震荡` | \|实际收益\| ≤ 2.0%（`FLAT_BAND_PCT`） |

⚠️ **注意这三个标签的判定基准不一致**：涨跌用 0 阈值，震荡用 ±2% 区间。
所以混合方向的总命中率与基线（基线只用 0 阈值）**并非严格同口径**，
读 `/api/stats` 时要知道这一点，尤其在低波动行情里。

### 看结果

```bash
# 单条（含结算结果）
curl -s localhost:8000/api/prediction/{pred_id} | jq '{prediction:.prediction.payload, outcome}'

# 列表（可按代码过滤）
curl -s "localhost:8000/api/predictions?limit=50&symbol=600183" | jq '.items'

# 统计与达标判定
curl -s localhost:8000/api/stats | jq '.stats | {counts, model, baselines, calibration, criteria}'
```

`/api/predictions` 参数：`limit`（1~500，默认 50）、`symbol`（可选，会先 normalize）。

### 达标线在哪里看

`stats.criteria` 里有两条硬指标：

- `hit_beats_baseline` — 命中率是否跑赢三条基线中最好的那条
  （基线：永远猜涨 / 永远 50% / 纯动量即"预测时 5 日涨则看涨"）
- `brier_below_random` — Brier 是否 < 0.25（**且要求 n ≥ 20 才给判定**，样本太少返回 null）

`n < 20` 时 `pass` 是 `null` 而不是 `false`——**这是故意的**，避免用小样本下结论。
所以别指望跑 3 只股票就能看出模型有没有用。

---

## 七、前端 UI（不想敲命令行的话）

浏览器打开 <http://localhost:8000/>

界面上一行控件（`app/templates/index.html:117-133`）：

| 控件 | 对应 API |
|---|---|
| 代码输入框（占位符"股票代码，如 600519"） | — |
| 窗口下拉：**1 / 5 / 10 个交易日**（默认 5） | `horizon`。注意 API 支持 1~20，UI 只给了三档 |
| **生成观点（调用 LLM）** | `POST /api/analyze` ← 花钱的按钮 |
| **只取因子（不花钱）** | `GET /api/snapshot/{code}` ← 先点这个 |
| 立即结算到期预测 | `POST /api/evaluate` |
| 刷新统计 | `GET /api/stats` |
| ☐ 强制重跑（忽略当日缓存） | `force: true` |
| **人话版 / 专业版**（「模型观点」面板右上角） | 切换 `plain` 与 `prediction` 两种渲染，**默认人话版** |

推荐操作顺序：填 `600183` → 点**只取因子**确认数据正常 → 再点**生成观点** →
默认看到的就是人话版；要核对模型到底引用了哪个字段，再点**专业版**。

> ECharts 走 jsdelivr CDN。如果容器出不了外网，K 线区域会显示降级提示，
> 但**不影响**预测生成（因子抓取走的是服务端，不依赖浏览器）。

---

## 八、故障排查

| 现象 | 原因 | 处理 |
|---|---|---|
| `llm_ready: false` | key 未配置/仍是 `sk-xxx`，**或改了 .env 没重建容器** | `docker compose up -d --force-recreate` |
| `/api/analyze` → **502** | LLM 调用失败（key 无效、余额不足、超时、JSON 校验重试耗尽） | 看 `docker compose logs app --tail 50`，detail 里有具体原因 |
| `/api/analyze` → **422** | `reason: data_insufficient`，K 线取不到就**短路了，没花 token** | 检查代码是否正确、是否长期停牌 |
| `/api/analyze` → **400** | 代码无法识别，或 `horizon` 不在 1~20 | 看 detail |
| `/api/prediction/{id}` → **404** | pred_id 不存在 | `GET /api/predictions` 查真实 id |
| `outcome` 恒为 null | 还没到期（正常），或结算任务没跑 | `POST /api/evaluate` 手动触发 |
| 指标看着不对 | **可能是缓存里的旧口径数据** | 见下方清缓存 |
| 快照很慢（15 秒+） | 缓存冷启动，正常 | 第二次起 6~9 秒 |

### 清缓存（改了任何影响取数口径的代码后**必须**做）

```bash
docker compose exec app python -c "from app import db;db.init_db();print(db.cache_purge())"
```

踩过的坑：把 `hfq→qfq` 映射写在被 `@cached` 装饰的函数**内部**，
缓存键里的 `adjust` 仍是 `"hfq"`，于是修好的代码直接命中了修复前抓的坏数据。
TTL 6 小时 + `./data` 是持久卷 + 重建镜像不清缓存 → **静默错误持续 6 小时**（status.md §三.3）。

### 换网络后强制重探数据源

```bash
curl -s -X POST localhost:8000/api/source/reset
```

`DATA_SOURCE=auto` 启动时探测东财连通性并**缓存 30 分钟**。
从境外切到境内网络后，不 reset 就会继续用降级的腾讯源，拿不到满血 28 因子。

---

## 九、600183 完整流程（照抄即可）

```bash
# ① 服务确认
curl -s localhost:8000/health | jq '{llm_ready, data_source}'

# ② 免费体检 + 两项自检
curl -s "localhost:8000/api/snapshot/600183" | jq '.snapshot | {
  "名称": .identity.name,
  "可交易": .status.tradable,
  "板别": .status.limit_pct,
  "基准日": .meta.as_of_date,
  "时段": .session.phase,
  "缺失": .meta.missing,
  "结构性不可用": (.meta.unavailable | length),
  "复权自检": {"kline": .technical.ret_1d_pct, "quote": .price.pct_chg},
  "关键因子": {"五日涨跌": .technical.ret_5d_pct, "六十日偏离": .technical.bias_ma60_pct,
            "区间分位": .technical.pos_in_range_pct, "均线": .technical.ma_alignment,
            "RSI": .technical.rsi14, "MACD柱": .technical.macd_hist,
            "量比": .technical.vol_ratio_5d}
}'

# ③ 生成观点（约 4 分钱 / 31 秒；若 ② 已跑过则快照命中缓存，更快）
curl -s -X POST localhost:8000/api/analyze -H 'Content-Type: application/json' \
     -d '{"code":"600183","horizon":5}' > /tmp/p183.json
jq -r '.plain_text' /tmp/p183.json          # ← 人话版，普通用户看这个

# ④ 要审计模型原始输出时才看这些
jq '{pred_id, cached, as_of_date, direction:.prediction.direction,
     prob_up:.prediction.prob_up, confidence:.prediction.confidence,
     "区间":.prediction.expected_range_pct, attempts:.llm_meta.attempts,
     tokens:.llm_meta.prompt_tokens}' /tmp/p183.json
jq '.prediction.key_drivers' /tmp/p183.json

# 事后随时回看（32 是 pred_id，从 ③ 的输出里拿）
curl -s localhost:8000/api/prediction/32/plain

# ⑤ 抽查引证真伪（脚本见第四步）

# ⑥ 五个交易日后
curl -s -X POST localhost:8000/api/evaluate | jq '.result'
curl -s "localhost:8000/api/predictions?symbol=600183" | jq '.items[].outcome'
```

---

## 十、最后：这套东西的定位

**LLM 预测股价方向的能力没有被证实。** 这个项目的合理目标是
**结构化归因 + 概率化观点 + 可验证的记录**，不是赚钱机器。

所以这份手册的重点不在"怎么让它给个答案"，而在：

1. **先体检再花钱**（第 1 步免费，能挡掉大部分无效调用）
2. **抽查引证**（可追溯是这套方法唯一的护城河，形式合规不等于真）
3. **警惕选择性引用**（字段全真、数值全对，依然能拼出误导性结论——只有人能拦）
4. **必读 `data_gaps`**（当前 6 项结构性缺失意味着基本面和事件面是盲区）
5. **靠 `/api/stats` 的命中率和 Brier 与三条基线对比来判断有没有用**，
   不是靠"听起来很有道理"。达不到达标线就迭代**因子和提示词**，不是换更大的模型。

`n < 20` 时统计不给判定，这是设计如此。**不要用小样本说服自己。**
