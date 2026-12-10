# A股因子归因 · LLM 概率观点 MVP

把影响一只 A 股的因子聚合成结构化快照，交给 LLM 输出**可事后验证的概率化观点**，
并在 N 个交易日后自动回填实际收益、打分、与朴素基线对比。

> **这个项目不是什么**：不是荐股工具，不是赚钱机器。
> LLM 预测股价方向的能力**没有获得学术或实证支持**。
> 它的合理目标是三件事：**结构化归因 + 概率化表达 + 可验证的记录**。
> 判断它有没有用，靠的是 `GET /api/stats` 里的命中率和 Brier score，
> 不是靠"听起来很有道理"。

---

## 一、快速开始

```bash
# 1. 填 API Key（通义千问：https://bailian.console.aliyun.com/ → API-KEY）
vi .env                      # 已由 .env.example 复制生成，改 LLM_API_KEY 即可

# 2. 起服务（单容器，SQLite 落在 ./data/）
docker compose up -d --build

# 3. 打开
open http://localhost:8000
```

首次 build 的 pip 层耗时取决于网络：本机实测容器内只有 ~80 kB/s，
用阿里云镜像源约 **17 分钟**（直连 pypi.org 要 40 分钟以上）。
之后只要不改 `requirements.txt`，重建是秒级（命中层缓存）。

数据源不用配：`DATA_SOURCE=auto` 会自动探测东财是否可达，
境内网络用满血 akshare，境外自动降级到腾讯（详见第三节）。

命令行验证：

```bash
curl localhost:8000/health     # 看 data_source 探测结果

# 只取因子，不调 LLM（不花钱，调试首选）
curl -s localhost:8000/api/snapshot/600519 | python3 -m json.tool | head -60

# 生成观点（调 LLM，约 10~30 秒）
curl -s -X POST localhost:8000/api/analyze \
     -H 'Content-Type: application/json' \
     -d '{"code":"600519","horizon":5}' | python3 -m json.tool

# 手动结算到期预测 + 看统计
curl -s -X POST localhost:8000/api/evaluate | python3 -m json.tool
curl -s localhost:8000/api/stats | python3 -m json.tool
```

首次调用较慢（akshare 源要抓一次约 5000 行的全市场快照取实时价/量比/市值，
腾讯源则要先探测数据源 + 拉 250 根 K 线），实测 10~16 秒；之后走 SQLite 缓存，
同一标的 6~7 秒。行情缓存 5 分钟、K 线缓存 6 小时。

---

## 二、四步闭环

```
①  因子清单         8 类 ~28 个数值因子 + 公告/新闻标题
        ↓           全部由 Python 计算，LLM 不参与算数
②  AKShare 聚合     并发抓取 + SQLite TTL 缓存 + 单点容错降级
        ↓           任何一路挂掉只进 meta.missing，不整体 500
③  LLM 概率观点     Pydantic 强校验；不合规不入库
        ↓           direction / prob_up / 区间 / 依据 / 风险 / 失效条件
④  落库 + 自动验证  T+N 交易日后回填实际收益
                    命中率 / Brier / 校准分桶 / 三条基线对比
```

**第四步是这个项目的全部意义所在。** 没有它，你无法区分
"模型真的有信息量"和"模型在说漂亮话"。

---

## 三、数据源：自动探测与降级

**东方财富的行情 API（`push2` / `push2his`）对境外和机房 IP 做地域封锁** ——
TCP 能连、TLS 能握手、请求发完，然后直接 `Empty reply from server`。
AKShare 的 A 股数据几乎全部依赖它（乐咕、新浪同样 403），所以在境外网络下整套因子层会全灭。
腾讯的 `qt.gtimg.cn` / `web.ifzq.gtimg.cn` 不封锁。

因此本项目做了**双数据源 + 自动探测**：

| | `DATA_SOURCE=akshare`（境内） | `DATA_SOURCE=tencent`（境外） |
|---|---|---|
| 触发方式 | 东财 API 探测可达 | 探测不可达时自动降级 |
| 价量技术因子 | ✅ | ✅ |
| 估值 PE-TTM/PB/市值 | ✅ | ✅（行情接口自带） |
| 涨跌停判定 | 按板块幅度反推 | ✅ **交易所直接给出涨跌停价** |
| 大盘指数 / 两市成交额 | ✅ | ✅ |
| 隔夜美股 | ✅ | ✅ |
| 市场开闭市状态 | 交易日历 | ✅ `marketStat`（交易所口径） |
| **资金流（主力/超大单）** | ✅ | ❌ 腾讯 `ff_` 接口已下线 |
| **公司公告** | ✅ | ❌ |
| **新闻舆情** | ✅ | ❌ |
| **行业板块 / 超额收益** | ✅ | ❌ |
| **财务质量（ROE/同比/毛利率）** | ✅ | ❌ |
| PE 三年历史分位 | ✅ | ❌ |
| 涨跌家数 / 涨停跌停数 | ✅ | ❌ |

`DATA_SOURCE=auto`（默认）在首次取数时探测一次东财连通性，结果缓存 30 分钟；
换了网络环境可以 `POST /api/source/reset` 立即重新探测。

**两类缺失必须区分开**，提示词对它们的处理也不同：

- `meta.missing` —— 本次抓取失败（网络抖动、接口改名），偶发，模型须逐项在 `data_gaps` 里说明并下调置信度。
- `meta.unavailable` —— 当前数据源结构性不提供，永久如此。模型合并成一条说明即可，
  置信度上限为"中"，但**不逐项扣分** —— 否则腾讯源下永远有 6 项缺失，
  按"缺失>3项则置信度不得高于低"的规则，结论会永远是"低置信度"，反而丢失区分度。

### ⚠️ 为什么腾讯源用 qfq 而不是 hfq

方案原本要求"指标与验证一律用后复权 hfq"。**腾讯的 hfq 不能这么用**，实测证据：

同一交易日（2026-12-08）对比 hfq/raw 的复权比值：

| 标的 | 倒数第二天 → 最后一天 | 当日涨幅偏差 |
|---|---|---|
| sz300750 宁德时代 | 1.9940 → **1.0000** | **48.7%** |
| sh601318 中国平安 | 2.8799 → **2.3504** | **18.5%** |
| sh600519 贵州茅台 | 6.8042 → **6.3941** | 5.9% |
| sz000001 平安银行 | 196.9567 → 196.9186 | 正常 |

宁德时代当天比值**正好 1.0000**，说明当日那根 K 线是拿不复权价直接塞进 hfq 序列的。
而且它**跨请求不稳定**：同一天两次抓取分别得到 9604.01 和 10256.221。
当日 bar 恰恰是 `as_of`、`ret_1d` 和整个 T+N 验证闭环的基准 —— 用它等于指标和打分全错。

`qfq` 经同样 4 只股票验证：当日 bar **恒等于**不复权真实价（前复权以最新价为锚），
70 个交易日内仅 0~1 天与 raw 有偏差，且都落在除权除息日，属正确行为。
`tests/test_tencent.py::test_adjust_choice` 用真实响应夹具固化了这条论证。

方案担心的"前复权历史会随除权整体平移，导致不同日期抓取的指标不一致"在本项目里不成立：
`forward_return()` 的起点和终点取自**同一次**抓取的同一序列，重新锚定会自然抵消，
所以即使预测与结算之间发生分红，验证结果依然正确。

东财源（境内）仍用 hfq，与方案一致。

---

## 四、因子清单

最右列标注**腾讯源（境外）是否可得**。

| 类 | 内容 | akshare 来源 | 腾讯源 |
|---|---|---|---|
| **A 价格/技术** | 1/5/20/60 日收益、20日年化波动、MA5/20/60 及乖离、均线形态、RSI(14)、MACD(DIF/DEA/柱/金叉死叉)、距60日高点回撤、区间位置、量比(5日)、换手率、振幅、连涨连跌天数 | `stock_zh_a_hist`(hfq) | ✅ qfq |
| **B 资金面** | 主力净流入 1/5/10 日、主力占比、超大单/大单/中单/小单、近5日流入天数、5日趋势 | `stock_individual_fund_flow` | ❌ |
| **C 估值** | PE、PE-TTM、**PE-TTM 三年分位**、PB、PS-TTM、股息率、总市值、流通市值 | `stock_a_indicator_lg` | ⚠️ 仅 PE-TTM/PB/市值 |
| **C 财务质量** | ROE、营收/净利同比、毛利率、净利率、资产负债率、EPS、BPS | `stock_financial_abstract`（兜底 `stock_financial_analysis_indicator`） | ❌ |
| **D 公司事件** | 近30日公告标题+类型+链接、类型分布、关键词高亮（业绩预告/减持/立案/重组…） | `stock_notice_report` | ❌ |
| **D/H 交易状态** | **停牌/ST/退市/次新/涨跌停**判定 | 合成（按板块幅度反推） | ✅ **交易所直接给涨跌停价** |
| **E 新闻舆情** | 近7日标题+时间+来源+链接、24h 内条数（**不给正文**，控 token + 避版权） | `stock_news_em` | ❌ |
| **F 行业/板块** | 所属行业、匹配板块、板块 1/5/20 日涨跌、成交额、领涨股、涨跌家数、**个股相对行业/沪深300 超额收益** | `stock_board_industry_name_em`、`..._hist_em` | ❌ |
| **G 大盘** | 沪深300、上证、深证成指、创业板指 1/5/20 日；**沪深两市总成交额** | `index_zh_a_hist`、全市场快照求和 | ✅ 综指成交额相加 |
| **G 情绪** | 涨跌家数/涨停跌停数/涨跌比/情绪档位 | `stock_market_activity_legu` | ❌ |
| **G 外盘** | 隔夜标普500、纳斯达克、道琼斯 | `index_us_stock_sina` | ✅ |
| **H 日历/状态** | 交易时段（盘前/集合竞价/盘中/午休/盘后/休市）、是否交易日 | 合成 + `tool_trade_date_hist_sina` | ✅ + `marketStat` |

**四条设计纪律**

1. 数值全部 Python 算，LLM 只归纳叙述 —— 提示词里明令禁止重算（LLM 算数不可信）。
2. 每个因子带 `as_of`；晚于 `meta.generated_at` 的新闻/公告一律过滤（**未来函数**）。
3. 缺失就 `null` + 记入 `meta.missing`，**绝不填 0** —— 填 0 会让模型把"没数据"读成"资金流入为零"。
4. 指标与验证用**复权价**（东财 hfq / 腾讯 qfq，原因见上一节），展示用**不复权真实价**，
   口径写进 `meta.adjust` 并由 UI 直接读取，不硬编码。

**已刻意排除**：北向资金个股持股明细（2024-08 起停止披露，接了只会得到 NaN）。

---

## 五、验证口径

| 项 | 口径 |
|---|---|
| 实际收益 | 复权收盘价（东财 hfq / 腾讯 qfq），`as_of` 之后第 **N 个交易日**（不是自然日，自动跨节假日）。起点与终点取自**同一次**抓取，所以中途除权除息不影响结果 |
| 命中 · 看涨 | `actual > 0` |
| 命中 · 看跌 | `actual < 0` |
| 命中 · 震荡 | `|actual| <= 2%`（带宽在 `app/llm.py:FLAT_BAND_PCT`，必须给带宽，否则"猜震荡"无法评分） |
| Brier | `(prob_up - up)^2`，`up = 1 if actual > 0 else 0` |
| 未到期 | 返回 `None`，**不写半截结果** |

**三条基线**（不与基线比的命中率毫无意义）

| 基线 | 说明 |
|---|---|
| 永远猜涨 | A 股长期略偏多头，这是最强的朴素基线 |
| 随机 50% | Brier 恒为 0.25 |
| 纯动量 | 预测时 5 日涨则看涨 —— 无 LLM 的规则基线 |

**达标线**：样本 ≥ 100 条时，命中率 ≥ 最优朴素基线，且 Brier < 0.25。
达不到就迭代**因子和提示词**，不是换更大的模型。

`prob_up` 被硬限制在 `0.05~0.95`（`app/llm.py`），提示词进一步要求无信号时贴近 0.5。
过度自信会被 Brier 直接惩罚。

---

## 六、API

| 路由 | 说明 |
|---|---|
| `GET /` | 单页：K线(ECharts) + 8 类因子卡片 + 观点卡片 + 验证统计 + 历史记录 |
| `GET /health` | 服务状态、LLM 是否就绪、**当前数据源与结构性缺失清单**、库路径、预测计数、定时任务 |
| `GET /api/snapshot/{code}` | 只聚合因子，不调 LLM。`?bars=60` 控制返回 K 线根数 |
| `POST /api/analyze` | `{code, horizon, force}` → `{snapshot, prediction, pred_id, timing_ms}` |
| `GET /api/predictions` | 历史预测列表，`?symbol=&limit=` |
| `GET /api/prediction/{id}` | 单条详情（含结算结果与当时的完整快照） |
| `GET /api/stats` | 命中率 / Brier / 校准分桶 / 三基线 / 分层 / 结论 |
| `POST /api/evaluate` | 手动触发结算 |
| `POST /api/source/reset` | 网络环境变了后强制重新探测数据源（否则要等 30 分钟缓存过期） |
| `GET /docs` | OpenAPI 交互文档 |

代码接受 `600519` / `sh600519` / `600519.SH` 等写法，市场后缀冲突会报 400。

**错误码约定**

- `400` 代码非法 / 参数越界
- `422` 标的数据不足（新股、长期停牌、K线<30根）—— **此时不调用 LLM**，响应体仍带完整快照供排查
- `502` LLM 调用或输出校验失败（连续 2 次不合规）

**省钱机制**：同一标的 + 同一交易日 + 同一份因子指纹只调一次 LLM，
指纹由 `snapshot_hash()` 计算，**刻意排除** `generated_at` / `session` / `kline_recent`
这些每次都变但不影响判断的字段。勾选"强制重跑"会重新调模型并覆盖旧记录，
同时删除旧的结算结果（方向变了，原命中判定已不对应）。

---

## 七、目录结构

```
.
├── docker-compose.yml        单容器；./data 挂载持久化 SQLite
├── Dockerfile                python:3.11-slim，非 root 运行，自带健康检查
├── requirements.txt          全部锁版本（AKShare 接口易变，务必锁）
├── requirements-dev.txt      仅本机跑测试用，不进镜像
├── .env.example              配置模板
├── app/
│   ├── main.py               FastAPI 路由（全部同步 def，避免阻塞事件循环）
│   ├── config.py             环境变量集中读取 + DB 路径可写性探测
│   ├── db.py                 SQLite：cache / predictions / outcomes
│   ├── normalize.py          代码归一化、板块识别、涨跌停幅度
│   ├── snapshot.py           并发编排 + 部分降级 + 快照指纹
│   ├── prompts.py            System/User 提示词（12 条硬性规则）
│   ├── llm.py                Prediction Schema + JSON 抽取 + 校验重试
│   ├── evaluate.py           T+N 回填、命中判定、Brier、基线、校准
│   ├── scheduler.py          APScheduler：收盘后结算 + 凌晨清缓存
│   ├── factors/
│   │   ├── base.py           缓存装饰器 / safe 容错重试 / numpy 规整 / 结构性缺失标记
│   │   ├── source.py         数据源探测与选择 + 结构性缺失清单
│   │   ├── tencent.py        腾讯行情客户端（qt.gtimg.cn + ifzq）与解析器
│   │   ├── quote.py          A 类：K线与技术指标（含结算用的 forward_return）
│   │   ├── flow.py           B 类：资金流
│   │   ├── fundamental.py    C 类：实时快照 + 估值 + 财务
│   │   ├── event.py          D 类：公告 + 交易状态硬门槛
│   │   ├── news.py           E 类：新闻标题
│   │   ├── industry.py       F 类：身份 + 板块 + 超额收益
│   │   └── market.py         G/H 类：指数、宽度、成交额、美股、时段
│   └── templates/index.html  单页前端（ECharts CDN，红涨绿跌）
└── tests/
    ├── test_logic.py         198 项：纯计算、存储、降级收集、数据源分派
    ├── test_api.py            93 项：路由、降级、落库去重、force覆盖、结算回填
    ├── test_tencent.py       123 项：腾讯字段下标、K线列序、复权口径论证
    └── fixtures/             真实接口响应快照（腾讯若挪字段位置，测试立刻报警）
```

---

## 八、测试

三套共 **414 项**，全部不联网、不调 LLM（数据源与模型都用桩替换，
腾讯解析器读 `tests/fixtures/` 下的真实响应快照）。akshare 可以不装 —— 因子层是懒导入。

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
python -m tests.test_logic     # 198 项 归一化/技术指标/结算收益/Schema/缓存/降级收集/统计口径
python -m tests.test_api       #  93 项 路由/状态码/降级路径/落库幂等/force覆盖/结算回填
python -m tests.test_tencent   # 123 项 腾讯字段下标/K线列序/qfq-vs-hfq 数据质量论证
```

`test_tencent.py` 是最值得留意的一套：`qt.gtimg.cn` 返回 88 个 `~` 分隔的**裸字段、没有字段名**，
全靠下标取值。腾讯哪天插入一个字段，所有因子会**静默错位**（把 PB 当成 PE 这种），
不报错但结论全废。夹具测试就是那道防线。其中最关键的一条交叉校验：
不复权 K 线最后一根的 open/close/high/low/volume 必须与实时行情逐项相等 ——
若 K 线列序被误读成 `(open, high, low, close)`，这条会立刻失败。

联网验证因子层：

```bash
docker compose up -d
curl -s localhost:8000/health | jq '{data_source, unavailable_factors}'
curl -s "localhost:8000/api/snapshot/600519" | jq '.snapshot.meta | {data_source, adjust, missing}'
# missing 期望是 []。非空说明对应接口变了，看 missing_detail 里的报错定位。
# unavailable 在腾讯源下是 6 项，属预期（结构性缺失，非故障）。

# 一致性自检：复权序列算出的 1 日收益必须等于实时行情的涨跌幅
curl -s "localhost:8000/api/snapshot/600519" | jq '.snapshot | {
  ret_1d_from_kline: .technical.ret_1d_pct, pct_chg_from_quote: .price.pct_chg }'
# 两者应当相等（实测 -2.01 == -2.01）。不等就是复权口径出问题了。
```

---

## 九、排错清单

| 现象 | 原因与处理 |
|---|---|
| `meta.missing` 里有若干项 | AKShare 接口改名或返回列变了。看 `meta.missing_detail` 的具体报错；`app/factors/base.py` 的 `find_col/pick` 已做多候选列名容错，必要时补候选词 |
| `docker build` 卡在 pip 下载 | 直连 pypi.org 实测只有 30~60 kB/s，一次 build 40 分钟起步。`docker-compose.yml` 已默认把 `PIP_INDEX_URL` 设为阿里云镜像（分钟级）；Dockerfile 里它是 ARG，默认仍是官方源，海外/CI 环境把 compose 里那行删掉即可 |
| Apple Silicon 能不能原生跑 | 能。akshare 的 `py-mini-racer` 硬依赖已在 linux/arm64 + py3.11 实测**安装并导入成功**（pip 会回落到 0.6.0 的 sdist），所以**不需要** `platform: linux/amd64`，原生 arm64 更快 |
| `/api/analyze` 报 400 `invalid_parameter_error: response_format` | 该 DashScope 模型不支持 JSON mode。把 `.env` 的 `LLM_JSON_MODE=false`；代码里也已内置自动降级重试 |
| `/api/analyze` 报 502 | 看容器日志。常见为 key 无效、余额不足、超时（调大 `LLM_TIMEOUT`） |
| 长假后全部标的显示"疑似停牌" | 已修：停牌判定用**个股 K 线最后交易日 vs 大盘指数最后交易日**对比，不再用固定自然日阈值。春节/国庆全市场一起滞后属正常 |
| `data_source` 判成了 tencent 但我在境内 | 探测结果缓存 30 分钟。`POST /api/source/reset` 立即重探；或直接 `.env` 里写死 `DATA_SOURCE=akshare` |
| **改了 `DATA_SOURCE`/复权策略后数值没变** | SQLite 缓存 TTL 6 小时，且 `./data` 是持久卷，重建镜像不会清。`POST /api/source/reset` 只重探数据源、不清 K 线缓存，要手动清：`docker compose exec app python -c "from app import db;db.init_db();print(db.cache_purge())"` |
| 腾讯源下 `technical.ret_1d_pct` 与行情涨跌幅不符 | 说明复权口径又出问题了。腾讯 **hfq 的当日 bar 是坏的**（见第三节实测数据），本项目已在 `quote._TENCENT_ADJUST` 里强制映射成 qfq。若你改过这段，先跑 `python -m tests.test_tencent` |
| 页面 K 线空白 | ECharts 走 jsdelivr CDN，容器所在网络需能出网。因子卡片不受影响 |
| 前端价格与看盘软件不一致 | 图表是**不复权**真实价；技术指标基于**复权**序列（东财 hfq / 腾讯 qfq）。两者不可直接比价，具体口径由 `meta.adjust` 给出，页面直接读取不硬编码 |
| 统计一直是 0 条 | T+5 的预测要等 5 个交易日后才结算。可 `POST /api/evaluate` 手动触发 |
| 想换 DeepSeek / OpenAI / Ollama | 只改 `.env` 三行：`LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL`。代码走 OpenAI 兼容协议，无需改动 |

**AKShare 版本**：`requirements.txt` 锁死 `1.16.98`。升级前先 `pip index versions akshare`，
升级后必须回归 `meta.missing` 是否为空 —— 这个库的接口签名和中文列名变动频繁。

---

## 十、已知限制与 v2

**MVP 有意没做**

- 单容器单 worker：APScheduler 跑在 uvicorn 进程内，`--workers N` 会重复触发定时任务
- 无鉴权、无限流：只适合本机/内网跑，别直接暴露公网
- 不做历史回测：只从"现在开始"逐日累积真实预测记录。回测需要严格的时间点数据快照，
  免费源做不到（新闻/公告的历史时点无法还原），做出来只会是自欺欺人
- 未纳入：融资余额、龙虎榜、解禁日历、减持计划、汇率、10Y国债、CPI/PMI、
  跳空缺口、板块内排名、PE 更长周期分位

**腾讯源（境外）的额外限制**

- 因子从 ~28 个降到 ~20 个：B 资金面、D 公告、E 新闻、F 行业整类消失，
  C 只剩估值不含财务质量，G 缺涨跌家数
- 因此 LLM 只能做**价量 + 估值 + 大盘环境**的归因，拿不到事件驱动信息。
  对短期方向而言这是最大的信息损失（公告和资金流往往比技术指标更有解释力）
- 提示词已相应放宽置信度规则：结构性缺失合并说明、confidence 上限为"中"，
  但不逐项扣分，否则结论会永远停在"低置信度"而失去区分度
- 想要满血因子集，在境内网络或境内 VPS 上跑同一份代码即可，无需改动

**v2 候选（按性价比排序）**

1. 龙虎榜与解禁日历 —— 事件驱动，对短期方向影响远大于估值
2. 融资余额变化 —— 杠杆资金情绪
3. 多标的批量跑 + 横截面排序（比单只预测更容易验证）
4. 提示词 A/B：同一份快照喂两套提示词，用 Brier 直接对比
5. 迁移 PostgreSQL + 独立 worker（要横向扩容时再做）

---

## 十一、合规

- 数据来源为第三方免费公开接口，多限个人研究用途，**不得用于商业再分发**
- 新闻/公告**只保留标题、时间、来源、链接**，不存正文
- 模型输出被强制约束：禁止"建议买入/卖出/加仓"等投顾措辞，必须附免责声明
- 所有观点仅供技术研究，**不构成投资建议**，据此操作风险自负
