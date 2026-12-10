# 项目状态

> 最后更新：2026-12-10 10:05（Asia/Shanghai）
> 阶段：MVP 代码完成，**LLM 环节已跑通并完成 32 只股票实测**，**已加人话版输出层**；
> 仅余 akshare 因子路径待境内网络验证

---

## 一句话现状

LLM 阻塞项已解除：**481 项**离线测试通过，容器 `healthy`，32 只股票全部成功生成预测
（0 失败、0 重试、复权自检全通过），**217 条引证无一编造**。
新增 `app/plain.py` 人话版翻译层，普通用户不再需要读 JSON（详见 RUNBOOK.md §三·五）。
库里 32 条 pending，等 2026-12-16 前后结算。
**只剩 akshare 因子路径没验证（境外网络够不到东财）。**

⚠️ **但结算结果先别急着下结论**——见 §二.2：当前 `prob_up` 全部挤在 [0.32, 0.68]、均值 0.506，
Brier 会天然贴近 0.25 的随机基线，达标判定几乎不可能有意义。

---

## 一、已完成且已验证

| 项 | 状态 | 证据 |
|---|---|---|
| Docker 构建 | ✅ | `BUILD_EXIT=0`，镜像 `stock_forecast2-app:latest` 753MB |
| 容器运行 | ✅ | `docker compose ps` → `Up (healthy)`，`/health` 200 |
| 定时任务注册 | ✅ | `evaluate_due` 15:45、`purge_cache` 03:30，时区 +08:00 正确 |
| SQLite 持久化 | ✅ | `./data/app.db` 已生成，`DB_PATH` 可写性探测无告警 |
| 离线测试 | ✅ **481 项** | `test_logic` 265 + `test_tencent` 123 + `test_api` 93，全绿 |
| 测试结果可复现 | ✅ | `test_api` 连跑 3 次均 93/0（曾是随机红绿，见 §三.5 缺陷 10） |
| 真实行情抓取 | ✅ | 600519 / 300750 / 000001，各 250 根 K 线，`meta.missing` 为空 |
| 复权口径一致性 | ✅ | 三只股票 `technical.ret_1d_pct` 与 `price.pct_chg` **完全相等** |
| 涨跌停判定 | ✅ | 宁德时代 246.96/164.64 = 昨收 205.80 ×1.2/×0.8（20% 板正确） |
| 降级机制 | ✅ | 数据源全挂时仍返回 200 + 完整 `missing` 清单，不 500 |
| 前端 JS 语法 | ✅ | `node --check` 通过 |
| Dockerfile 静态检查 | ✅ | `docker build --check` 无警告 |
| **LLM 调用链路** | ✅ | 2026-12-09 实测，详见下表 |
| **32 只跨板块批量** | ✅ | 32/32 成功、0 失败、0 重试，含创业板与科创板 |
| **人话版输出层** | ✅ | `app/plain.py`；32 条预测全量扫描 **0 条残留术语** |
| **引证数值真伪** | ✅ | 217 条引证 **0 编造字段、0 编造数值** |
| 去重不重复计费 | ✅ | 600519 盘后二次调用命中缓存，DashScope 请求数 0 |
| `horizon=0` 报错 | ✅ | 400 + "horizon 需在 1~20 个交易日之间" |
| `/api/prediction/{id}` 含 outcome 键 | ✅ | 未结算时为 null，键存在即缺陷#2 修复生效 |

### LLM 环节实测明细（2026-12-09，qwen-plus）

| 项 | 实测值 | 说明 |
|---|---|---|
| `response_format={"type":"json_object"}` | ✅ **被直接接受** | 29 次调用 `attempts` 全为 1，日志仅各一次 POST，**内置降级重试从未触发** |
| `key_drivers` 可追溯校验重试率 | 0% | 门槛"一半以上依据含字段名特征"，实测 8/8~11/11 条都带字段名，轻松通过 |
| prompt / completion tokens | 6817 / 656（单只）<br>192524 / 22062（29 只合计） | 与"约 7k input"的预估吻合 |
| 单只耗时 | 快照 15.3s + LLM 15.8s ≈ 31s | 批量平均 25.7s（快照部分命中缓存） |
| 方向/概率自洽 | 30/30 通过 | schema 硬约束（看涨≥0.55、看跌≤0.45、震荡∈[0.45,0.55]）无违反 |
| 复权口径自检 | 30/30 相等 | `technical.ret_1d_pct` == `price.pct_chg` |

**引证真伪的三层结论**（30 只 × 217 条含字段声明的依据，另有 68 条纯散文不计入）：

| 口径 | 结果 |
|---|---|
| 凭空捏造字段 | **0** |
| 编造数值 | **0** |
| 数值为真 | **217/217 = 100%** |
| 路径写法精确 | 185/217 = **85.3%** |
| 路径写错或未限定（值仍正确） | 31/217 = 14.3% |

**独立交叉验证**：腾讯行情自带的"5日涨跌"字段 = `1.41`，本项目从 K 线算出的
`ret_5d_pct` 也 = `1.41`，完全吻合 —— 说明 K 线列序 `(date,open,close,high,low,volume)`
没有读错。

**另一条独立验证**：600519 的 `invalidation` / `scenario_bull` / `scenario_bear` 散文里
硬编码了 MA5=1511.176、MA20=1472.259、52周高=1539.98，三个数与快照**逐位相符** ——
说明模型不只是从结构化字段里抄数，散文中的价位也是真实计算结果而非编造。

---

## 二、未验证 / 未完成

### 🔴 阻塞项

1. **akshare 因子路径的列名解析从未实测**（唯一剩余的阻塞项）
   - 境外网络下东财全线封锁，8 个 akshare fetcher 一个都没跑通过
   - 代码里用 `find_col` 多候选列名做了抗变动设计，但**只是设计，没有证据**
   - 这是交付前最大的未知项。境内网络下跑一次 `/api/snapshot/600519`
     看 `meta.missing` 是否为 `[]` 即可确认

### 🟡 非阻塞（其中第 2、3 条会直接影响"达标与否"怎么读）

2. **⚠️ 当前数据条件下，达标判定几乎不可能有意义**（结算前必读）

   30 条预测的 `prob_up` 分布：**min 0.32 / max 0.68 / 均值 0.506**；
   置信度 **中 22 / 低 8 / 高 0**；方向 **震荡 20 / 看涨 6 / 看跌 4**。

   `PROB_FLOOR/PROB_CEIL = 0.05/0.95`，**模型没有被限幅夹住**——它本可以说 0.9，
   却主动把全部 30 条压在 0.5 附近。这是真实的回避行为，原因几乎肯定是
   28 类因子里有 6 类结构性缺失（资金流/财务/行业/公告/新闻/市场宽度），
   模型正确地识别出"证据太薄"。

   两个直接后果：

   - **Brier 会天然贴近 0.25**：`prob_up≈0.5` 时，无论涨跌，单条 Brier 都是
     `(0.5-0)²=0.25` 或 `(0.5-1)²=0.25`。而 `brier_below_random` 的阈值正是 0.25。
     **这条判定会落在临界点上，过了不代表模型好，没过也不代表模型差。**
   - **命中率会被"震荡"拖累**：20/30 是震荡，命中要求 `|实际收益| ≤ 2%`。
     A 股 5 日波动超过 2% 是常态，所以这 20 条的命中率很可能显著低于 50%，
     把总命中率压到"永远猜涨"基线之下。**而这反映的是判定基准不一致
     （涨跌用 0 阈值、震荡用 ±2% 区间），不是预测能力差。**

   > 结论：**2026-12-16 前后那次结算，不能用来判断"LLM 有没有用"。**
   > 它的价值只在于验证结算链路本身能跑通。要得到有意义的统计，
   > 必须先在境内网络下拿回满血 28 因子，让模型有据可依、敢给出有区分度的概率。

3. **内置可追溯校验太松，实测一条都拦不住**

   `app/llm.py` 的校验只要求"一半以上依据含字段名特征"，**只检查像不像字段名，
   不检查路径能否解析**。证据：31 条路径写错/未限定的引证，
   **29 次调用 `attempts` 全为 1**，全部一次通过。

   原担心是"校验太严导致频繁重试"，实测**恰恰相反**。
   若要让它真正起作用，应改为解析 `a.b` 路径并对照快照校验存在性与数值，
   不符则触发重试。这能同时解决第 4 条。

4. **14.3% 的引证路径写错，且错得有规律**

   31/217 条路径写错或未限定（值都是对的）。其中 16 条是裸字段名（搜索仍可定位，轻微），
   15 条是真写错前缀：

   ```
   price.*     -> technical.*   ×8      price.*     -> valuation.*   ×4
   technical.* -> valuation.*   ×2      technical.* -> status.*      ×1
   ```

   模型把 `price.*` 当成"一切价格类指标"的万能前缀。
   实际 schema：收益率/均线/RSI/量比在 `technical.*`，52周区间与 PE/PB 在 `valuation.*`，
   交易状态在 `status.*`，`price.*` 只放实时行情快照字段。
   **修法**：提示词里显式列出各字段所属的块，或按第 3 条改成真校验。

5. **快照存在同名 null 字段，会主动诱导上述错误**

   `price.ret_60d_pct` 与 `price.ret_ytd_pct` 在腾讯源下**恒为 null**（腾讯不提供），
   而 `technical.ret_60d_pct` 有从 K 线算出的真值。601688 那次模型写了
   `price.ret_60d_pct = -9.95`——**路径指向 null 字段，数值取自 technical 的真值**。
   两个同名同义字段并存、一个恒空，对 LLM 是明确的误导源。
   建议：腾讯源下不要把这两个恒 null 的字段放进 `price` 块，或直接标记为 unavailable。

6. **验证闭环仍无真实结算数据**
   - `predictions` 32 条 / `outcomes` **0 条**，全部 pending。其中 30 条 `as_of_date` 为
     2026-12-09（同一横截面，同一天结算），2 条为 12-10 的 600183（horizon=1）
   - 30 条属**同一横截面**，会在 2026-12-16 前后**同一天结算**——
     样本量够算命中率和 Brier，但**没有时间维度上的独立性**，不能当成 30 个独立样本
   - 结算逻辑用合成 K 线测过（含 force 覆盖后重算 Brier），仍缺真实 T+5 记录
   - 统计判定要求 n ≥ 20 才给 `pass`（否则返回 null），30 条刚好过线，
     但结合第 2 条，过线也不等于结论可用

7. **`build-essential` 可以从镜像里删掉**
   - 实测 `py-mini-racer` 在没有编译器的容器里也能装成功
   - 删掉可省约 340MB，但会失效 pip 层缓存 → 需重下约 17 分钟
   - 待定，看是否在意镜像体积

8. **前端只做了 JS 语法检查，没有真机渲染验证**
   - 有**间接证据**表明页面能跑：容器日志出现过 `GET / 200` 紧接
     `/api/predictions?limit=50 200`、`/api/stats 200`，说明页面加载后 JS 成功执行并调通了接口；
     用户也已在 2026-12-10 09:23/09:24 通过界面成功生成过 600183 的两条预测
   - 新增的人话版切换（`renderPlain` / `setView`）只过了 `node --check`，
     **仍未截图确认排版**；`<details>` 折叠区在各浏览器的默认样式可能有差异
   - K 线区域是否正常渲染仍未确认（`/favicon.ico` 404，无害）
   - ECharts 走 jsdelivr CDN，若容器网络出不了外网，K 线区域会显示降级提示

9. **`snapshot.py:258` 的 docstring 已过时**（纯注释，无行为影响）
   - `base_close_from` 写"预测时点的**后复权**收盘价"，但腾讯源下
     `_TENCENT_ADJUST` 已把 hfq 映射成 qfq，该字段实际装的是前复权值
   - 不影响正确性：`base_close` 只用于展示，结算走 `forward_return`（起终点同一序列）
   - 但本项目最容易踩的就是复权口径，留一句误导性注释有风险

---

## 三、关键决策与踩坑记录

前四条都是**不报错但会让结论全错**的问题，务必保留记录。
第 1、2、3 条关乎复权口径与数据源（错了则指标和打分全错），
第 4 条关乎统计口径（错了则"达标/不达标"的结论本身不可信）。

### 1. 东财 API 对境外/机房 IP 地域封锁

- 现象：TCP 能连、TLS 握手完成、HTTP 请求发完 → **`Empty reply from server`**
- 本机出口 IP：`104.243.26.176`（洛杉矶，AS25820 IT7 Networks，机房 ASN）
- 实测连通性：

  | 源 | 结果 |
  |---|---|
  | `push2his.eastmoney.com`（AKShare K线/指数主力） | ❌ 空响应 |
  | `push2.eastmoney.com`（实时快照/资金流/个股信息） | ❌ 502 |
  | `legulegu.com`（PE-TTM/估值分位） | ❌ 403 |
  | `legu.com`（涨跌家数） | ❌ 超时 |
  | `hq.sinajs.cn`（带 Referer 也一样） | ❌ 403 |
  | `qt.gtimg.cn` / `web.ifzq.gtimg.cn`（腾讯） | ✅ 200 |

- 应对：新增 `app/factors/tencent.py` + `app/factors/source.py`，
  `DATA_SOURCE=auto` 启动时探测东财连通性（结果缓存 30 分钟），不可达自动降级腾讯。
  **同一份代码在境内是满血 akshare，在境外自动降级，无需改动。**

### 2. 腾讯 hfq 后复权的当日 bar 是坏的 → 改用 qfq

实测 hfq/raw 复权比值（2026-12-08）：

| 标的 | 倒数第二天 → 当天 | 当日涨幅偏差 |
|---|---|---|
| sz300750 宁德时代 | 1.9940 → **1.0000** | **48.7%** |
| sh601318 中国平安 | 2.8799 → 2.3504 | 18.5% |
| sh600519 贵州茅台 | 6.8042 → 6.3941 | 5.9% |
| sz000001 平安银行 | 196.9567 → 196.9186 | 正常 |

- 宁德时代当天比值**正好 1.0000** → 当日那根 K 线是拿不复权价直接塞进 hfq 序列的
- 而且**跨请求不稳定**：同一天两次抓取分别得到 `9604.01` 和 `10256.221`
- 当日 bar 是 `as_of`、`ret_1d` 和整个 T+N 验证闭环的基准 → 用它则指标和打分全错

**论证链**（已固化进 `tests/test_tencent.py::test_adjust_choice`）：

1. qfq/raw 比值在 40 天窗口内恒定 1.0000，每日涨幅与 raw 完全一致
   → 窗口内**没有除权除息事件**
2. 既然没有除权除息，hfq/raw 比值也**必须恒定**（后复权只在除权日跳变）
3. 实测 hfq/raw 漂移 6.8042~7.0300（极差 3.3%）→ **hfq 序列不可信**
4. qfq 经 4 只股票验证：当日 bar 恒等于不复权真实价（前复权以最新价为锚），
   70 个交易日内仅 0~1 天与 raw 有偏差，且都落在除权除息日 → 正确行为

原方案担心的"前复权历史随除权平移导致指标不一致"在本项目**不成立**：
`forward_return()` 的起点与终点取自**同一次**抓取的同一序列，重新锚定自然抵消，
所以即使预测与结算之间发生分红，验证结果依然正确。

实现：`quote._TENCENT_ADJUST = {"hfq": "qfq", ...}`。东财源仍用 hfq，与原方案一致。

### 3. 复权映射必须放在缓存键之外（踩过）

把 `hfq→qfq` 的映射写在被 `@cached` 装饰的函数**内部**时，缓存键里的 `adjust`
仍是 `"hfq"`，于是修好的代码直接命中了修复前抓到的坏数据。
TTL 6 小时 + `./data` 是持久卷 + 重建镜像不清缓存 → 静默错误持续 6 小时。

已修：映射移到 `get_kline()`，`_get_kline()` 收到的是**生效口径**。

> 操作性教训：改任何影响取数口径的逻辑后，必须手动清缓存
> `docker compose exec app python -c "from app import db;db.init_db();print(db.cache_purge())"`

### 4. Brier 缺失值被记成"满分"，且分桶均值分子分母不同源（已修）

两处耦合缺陷，位于结算与统计层。**当前不可达**（`prob_up` 在 `llm.py:42` 是必填带上下界的
pydantic 字段，`save_outcome` 也只在拿到有效数据时才调用），但属于同一类静默错误：

1. `evaluate.py` 曾写 `brier=brier if brier is not None else 0.0`
   —— Brier 的 **0.0 恰好是"完美预测"**。`prob_up` 为 NULL 的预测（历史数据、回填、
   将来放宽 schema 都会出现）会被当成满分计入均值，**统计只会朝好看的方向偏**。
   正确兜底是 NULL，让下游的 `is not None` 过滤把它排除。
2. `group_by()` 的 `avg_brier` / `avg_actual_ret_pct` 曾在**分子过滤 None、分母用整组条数**。
   组内每缺一条，均值就被系统性拉低一档（等价于给缺失那条记了 0）。

**耦合点**：缺陷 1 的 `else 0.0` 恰好掩盖了缺陷 2 ——因为 brier 永远非 NULL，分母永远不缺。
谁要是只修 1（改成写 NULL），2 立刻从死代码变成活 bug。**必须一起改。**

已修：`evaluate.py` 写 NULL；`group_by()` 内提取 `mean()` 辅助函数，分子分母同源，
无可用值时返回 None（前端 `plain()`/`num()`/`hitPct()` 三个 helper 都已处理 null → 渲染 "—"）。
`db.save_outcome` 的 `brier` 形参类型放宽为 `float | None`。

回归测试 `tests/test_logic.py::test_brier_missing_handling`（8 项检查，独占一个
`confidence="回归桶"` 标签避免混入其它用例的样本）。**已实测该测试能咬住旧代码**——
把两处改回旧写法后 3 项失败：

```
✗ NULL Brier 已如实落库   →  'prob_up': None, ..., 'brier': 0.0   ← 铁证：缺失=满分
✗ 分桶 Brier 均值只对有效值求平均   0.1333 vs 期望 0.2            ← 除以 3 而非 2
✗ 缺失值未被当成 0.0 拉低均值   0.1333
```

> 操作性教训：新增回归测试后，要**把 bug 改回去跑一次**确认它真的会失败。
> 在旧代码上也通过的回归测试等于没写。本用例 8 项检查里有 3 项能区分新旧，
> 其余 5 项锁的是行为契约（如"缺 prob_up 仍能正常结算"），不用于区分。
>
> 另：该用例必须注册在 `test_db_and_stats` **之后**——它会写入一条 `prob_up` 为 NULL 的
> 样本，而 `test_db_and_stats:344` 对全表做 `(prob_up - up)**2` 重算，遇 NULL 会 TypeError。

**跑测试不用重建 venv**：`/tmp/sf-venv` 会被系统清理，而重建要重下 17 分钟。
镜像里已含全部运行依赖，把仓库挂进去覆盖 `/app` 即可跑当前代码（Dockerfile 只 `COPY app`，
tests 不在镜像里，所以必须挂载）：

```bash
docker compose run --rm --no-deps -v "$PWD:/app" app python -m tests.test_logic
```

### 5. 其他已修的真实缺陷

| # | 缺陷 | 影响 |
|---|---|---|
| 1 | 停牌判定用"K线距今 >7 天"固定阈值 | 春节/国庆全市场滞后 8~9 天 → **所有股票误判停牌**。改为对比个股与大盘指数的最后交易日 |
| 2 | `get_prediction` 漏 join `outcomes` | `/api/prediction/{id}` 的结算结果**恒为 null** |
| 3 | 财务绝对额模糊匹配会命中"净利润同比增长率" | 量级差几个数量级，喂给 LLM 是灾难性误导。加排除词表 + 回归测试 |
| 4 | `force=true` 重跑 LLM 但结果被去重逻辑丢弃 | 改为覆盖旧记录**并删除旧 outcome**（方向变了原命中判定已失效） |
| 5 | `horizon=0` 被 `or` 静默换成默认值 | 改为显式判 None，正确报 400 |
| 6 | `@cached` 会把嵌套 `__error__` 钉住 30 分钟 | 错误一律抛异常，由 `safe()` 在外层转降级 |
| 7 | `total_mv` 单位在不同 akshare 版本是万元/元 | 加量级自动判别（阈值 1e11） |
| 8 | akshare `stock_zh_index_daily_tx` 翻页拉全量历史 | 实测 65~92 秒；改为直连 ifzq 带 count 参数，**2.4 秒** |
| 9 | akshare 把 K 线成交量列命名为 `amount` | 实际是成交量(手)不是成交额，照抄会让量比因子失真 |
| 10 | `test_snapshot_degrades` 依赖"环境里东财正好被封" | 东财对境外机房 IP 的封锁是**间歇性**的（根路径能返回 404，实际 API 却 RemoteDisconnected）。2026-12-10 实测同一份代码连跑两次得到 93/0 与 89/2 —— 取数偶尔成功，测试就随机变红。已改为用 `sys.modules["akshare"]=None` 屏蔽，让 fetcher 在 import 处确定性失败：测试真正离线（与文件头"不联网"的承诺一致），且走的仍是真实的 `safe()` 降级链路。连跑 3 次均 93/0 |
| 11 | `evaluate.py` Brier 缺失值兜成 `0.0` | 0.0 在 Brier 里等于"完美预测"，缺失值被当满分计入均值 → 统计只会朝好看的方向偏。与分桶均值"分子过滤 None、分母用全组条数"耦合，必须一起修，详见 §三.4 |

---

## 四、当前运行环境事实

| 项 | 值 |
|---|---|
| 平台 | macOS Darwin 24.0.0，Apple Silicon（linux/arm64 原生，**无需** `platform: linux/amd64`） |
| Docker | 28.1.1 / Compose v2.36.0，网络模式 `gvisor`（吞吐偏低） |
| 容器网络吞吐 | **~80 kB/s**（阿里云镜像源）/ 30~60 kB/s（直连 pypi.org） |
| 首次 build pip 层 | **1052 秒 ≈ 17.5 分钟** |
| 出口 IP | `104.243.26.176`（洛杉矶，机房 ASN）→ 东财封锁 |
| 当前数据源 | `tencent`（`DATA_SOURCE=auto` 自动探测结果） |
| 结构性缺失 | 7 项：`fund_flow` `financial` `industry_perf` `news` `events` `market.breadth` `valuation.pe_ttm_percentile_3y` |
| 单次快照耗时 | 首次 14~17 秒，缓存后 6~9 秒 |
| 单只 analyze 耗时 | 快照 15.3s + LLM 15.8s ≈ 31s；批量平均 25.7s（快照部分命中缓存） |
| LLM | `llm_ready: true`，`qwen-plus`，DashScope compatible-mode |
| 库内数据 | `predictions` 32 / `outcomes` 0 / pending 32；其中 30 条为 12-09 批量，2 条为用户 12-10 09:23/09:24 通过界面生成的 600183（horizon=1） |
| 本机 python3 | `/Users/chikwongyip/anaconda3`，**pydantic/fastapi 组合是坏的**（`list_schema() got unexpected keyword 'fail_fast'`）。但 `jq` 在 anaconda 里可用（1.7.1） |
| 跑测试的方式 | **不要再用 `/tmp/sf-venv`**（会被系统清理，重建要重下 17 分钟）。改用现成镜像挂载仓库，秒级：`docker compose run --rm --no-deps -v "$PWD:/app" app python -m tests.test_logic`。注意 Dockerfile 只 `COPY app`，tests 不在镜像里，所以必须挂载 |

---

## 五、下一步

~~1. 填 `LLM_API_KEY` 跑通 `/api/analyze`~~ —— **2026-12-09 已完成**，
`response_format` 未触发降级、可追溯校验重试率 0%、单次 6817 input token。

按新优先级：

1. **境内网络下验证 akshare 路径** ← 现在是唯一阻塞项，也是让统计有意义的前提
   - 如果有境内 VPS，直接 `docker compose up` 即可，代码不用改，
     会自动探测到 akshare 并恢复满血 28 因子
   - 换网络后记得 `POST /api/source/reset`（探测结果缓存 30 分钟）
   - **为什么这是第一优先**：§二.2 已论证，缺 6 类因子时模型把 `prob_up`
     全压在 0.5 附近，Brier 必然贴近 0.25 的随机基线。
     数据不补齐，跑再多股票也得不到能下结论的统计。

2. **把可追溯校验从"形式检查"改成"真校验"**
   - 现状：只检查依据里有没有像字段名的东西，**不解析路径**，31 条错路径全部放行
   - 改法：解析 `a.b` 路径 → 对照快照校验存在性 → 再校验数值是否在容差内，
     不符则触发重试（重试机制已存在且从未被触发过，正好用上）
   - 参考实现：`RUNBOOK.md` §四 的抽查脚本已在 217 条引证上验证过，可直接搬进 `llm.py`
   - 这一条能同时把第 3 条的 14.3% 路径瑕疵压下去

3. **消除诱导模型写错路径的两个源头**
   - 提示词里显式列出各字段所属的块（`technical.* / valuation.* / status.* / price.*`），
     别让模型猜；现在它把 `price.*` 当万能前缀用了 12 次
   - 腾讯源下 `price.ret_60d_pct` / `price.ret_ytd_pct` 恒为 null，
     与 `technical.ret_60d_pct` 同名冲突 → 建议不放进 `price` 块或标记为 unavailable

4. **攒跨交易日的验证数据，别只靠同一天的横截面**
   - 现有 30 条全是 2026-12-09，同一天结算，缺时间维度独立性
   - 连续跑 5+ 个交易日，`POST /api/evaluate` 结算
   - 目标：`/api/stats` 命中率跑赢三条基线、Brier < 0.25 —— 但**必须在第 1 条完成后**再看

5. **2026-12-16 前后那次结算：只验链路，不下结论**
   - 看 `evaluate_due` 是否正常回填 `outcomes`、`settle_date` 是否为 5 个交易日后、
     `forward_return` 的起终点对不对
   - **不要**用这次的命中率/Brier 判断模型好坏，理由见 §二.2

6. 可选：删 `build-essential` 省 340MB；前端真机渲染截图；
   修 `snapshot.py:258` 过时的"后复权" docstring（§二.9）

---

## 六、常用命令

```bash
# 起停
docker compose up -d --build
docker compose down

# 健康与数据源
curl -s localhost:8000/health | jq '{data_source, llm_ready, unavailable_factors, counts}'
curl -s -X POST localhost:8000/api/source/reset    # 换网络后强制重探数据源

# 取因子（不调 LLM，不花钱）
curl -s "localhost:8000/api/snapshot/600519" | jq '.snapshot.meta | {data_source, adjust, missing, unavailable}'

# 一致性自检：这两个数必须相等，不等就是复权口径出问题
curl -s "localhost:8000/api/snapshot/600519" | jq '.snapshot | {
  ret_1d_from_kline: .technical.ret_1d_pct, pct_chg_from_quote: .price.pct_chg }'

# 生成观点
curl -s -X POST localhost:8000/api/analyze -H 'Content-Type: application/json' \
     -d '{"code":"600519","horizon":5}' | jq '.prediction'

# 结算 + 统计
curl -s -X POST localhost:8000/api/evaluate | jq '.result'
curl -s localhost:8000/api/stats | jq '.stats.criteria'

# 清缓存（改了取数口径后必须做）
docker compose exec app python -c "from app import db;db.init_db();print(db.cache_purge())"

# 跑测试（推荐：用现成镜像挂载仓库，秒级，不需要 venv）
# Dockerfile 只 COPY app，tests 不在镜像里，所以必须挂载 $PWD:/app
for t in test_logic test_api test_tencent; do
  docker compose run --rm --no-deps -v "$PWD:/app" app python -m tests.$t
done

# 备用：隔离 venv（/tmp 会被系统清理，重建要重下约 17 分钟，能不用就不用）
# python3 -m venv /tmp/sf-venv
# /tmp/sf-venv/bin/pip install -r requirements.txt -r requirements-dev.txt

# 改了 .env 后必须重建容器才生效（compose 只在创建容器时注入 env_file）
docker compose up -d --force-recreate     # 镜像没变时，秒级
docker compose up -d --build              # 改了 app/ 下的代码时（pip 层有缓存，也快）

# 抽查 LLM 引证的数值真伪（脚本见 RUNBOOK.md §四，已在 217 条引证上验证）
```

> **jq 的坑**：对象键用中文时**必须加引号**（`"名称": .identity.name`）。
> 写成 `名称: .identity.name` 会报 `syntax error, unexpected INVALID_CHARACTER`
> 并一次刷出几十行错误。纯 ASCII 键（`pred_id`、`cached`）可以不加引号。

---

## 七、代码规模

实测行数（不含本文件）：

```
8752 行

app/                     5796 行
├── factors/             2415   8 类因子 + 数据源探测层 + 腾讯客户端
│   ├── fundamental.py    445     C 类：实时快照 + 估值 + 财务（双源）
│   ├── market.py         442     G/H 类：指数、宽度、成交额、美股、时段
│   ├── tencent.py        312     腾讯行情客户端与解析器
│   ├── quote.py          282     A 类：K线、技术指标、forward_return
│   ├── industry.py       232     F 类：身份 + 板块 + 超额收益
│   ├── base.py           203     缓存 / safe 容错 / numpy 规整 / 结构性缺失标记
│   ├── event.py          205     D 类：公告 + 交易状态硬门槛
│   ├── source.py         114     数据源探测与选择
│   └── flow.py / news.py 175     B 类资金流 / E 类新闻
├── plain.py              633     **人话版翻译层**：字段词典 + 数值解读 + 去术语 + 文本渲染
├── db.py                 343     SQLite 三张表
├── main.py               402     FastAPI 路由（含 /api/prediction/{id}/plain）
├── llm.py                280     Prediction Schema + JSON 抽取 + 校验重试
├── snapshot.py           260     并发编排 + 降级收集
├── evaluate.py           261     T+N 结算 + Brier + 三基线 + 校准分桶
├── templates/index.html  772     单页前端（ECharts + 人话版/专业版切换）
└── 其余 4 个模块         430     config / normalize / prompts / scheduler

tests/                   1819 行   481 项检查
├── test_logic.py         989     265 项   （含 Brier 缺失值回归 8 项、人话版翻译 59 项）
├── test_api.py           491      93 项
└── test_tencent.py       338     123 项
tests/fixtures/            10 行 / 18 KB   真实接口响应快照

README.md                 364 行
RUNBOOK.md                641 行   单股预测操作手册（含人话版用法、已验证的引证抽查脚本）
构建与配置                 132 行   Dockerfile / compose / requirements ×2 / .env.example
```

---

## 八、定位提醒

LLM 预测股价方向的能力**没有被证实**。这个项目的合理目标是
**结构化归因 + 概率化观点 + 可验证的记录**，不是赚钱机器。

判断它有没有用，靠的是 `/api/stats` 里的命中率和 Brier score 与三条朴素基线的对比，
不是靠"听起来很有道理"。达不到达标线就迭代**因子和提示词**，不是换更大的模型。

2026-12-09 的 30 只实测给了两个必须记住的限定：

1. **好消息是它不编数字**——217 条引证 0 捏造字段、0 编造数值，散文里硬编码的
   MA5/MA20/52周高也逐位相符。"结构化归因"这一半立得住。
2. **但当前它不敢给有区分度的判断**——6 类因子结构性缺失下，`prob_up` 全部落在
   [0.32, 0.68]、均值 0.506、无一例"高"置信度、20/30 选"震荡"。
   这是模型**正确**地承认证据不足，代价是 Brier 必然贴近 0.25 的随机基线，
   命中率也会被"震荡"的 ±2% 判定基准拖低。

所以现阶段的 `/api/stats` **无法回答"LLM 有没有用"**，它只能回答"结算链路通不通"。
要真正回答前者，前提是补齐因子（§五.1），而不是换模型、也不是多跑股票。

还有一条方法论教训值得留在这里：本次最初用一只股票抽查得到"13/13 全部为真"，
放大到 30 只后暴露出 14.3% 的路径引用瑕疵——**而第一版校验脚本自己的误判率高达 22%**，
比它要抓的模型缺陷还多。校验器本身也要先被验证，否则会得到一个比真相更糟的假结论。
