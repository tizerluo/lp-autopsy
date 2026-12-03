# 看板文案标准（UI-T7，2026-10-23；第 3 轮补规则类术语与部署核对；UI-T8 补英文，§10）

业主的要求：「尽量用大白话说清楚。现在做好了，标准定好了，后面真的产品化也方便。」
这份标准适用于：看板五个页面、弹出层、告警翻译（`dashboard/humanize.py` / `dashboard/messages.py`）、擂台结果（`data/tournament.json`），以及由运维者维护的待决事项（`data/decisions.json`）。§1–§9 写中文；英文版的标准见 §10，结构见 `docs/design.md` §7。

## 1. 页面上不出现的东西

- **内部代号**：任务号（P1-T4、UI-T6）、提交号、待决编号（C100、D1、N11）。待决编号只放在鼠标悬停提示里，方便排查定位。
- **字段名、文件名、程序名**：`total_pct`、`net`、`hodl`、`no_remint`、`exit_slot`、`budget_usd`、`lifetime`、`status.json`、`owner reset-halt` 等，一律换成中文。
  - 例外 1：放行命令本身（等宽字体的命令块）保留原文：确认后在本机命令行执行，看板没有按钮。
  - 例外 2：读取失败的故障提示可以带文件名（例如「缺少文件 status.json」），方便排查。正常数据下不应出现。
- **必须保留原词的代号**（规模 k1000 / dust，策略臂 primary / k0.5 / k2 / strict）：写成「中文名（原词）」，例如「标准规模（k1000）」「窄区间（k0.5）」，并且旁边要有「i」解释。不允许单独出现原词。
- **英文槽名**（main / satellite / stock）：一律写主槽 / 卫星槽 / 股票槽。
- **池名、币名、链名**保留原文（FXIon/USDT、GOOGL/USDG、BSC）。
- **业内词**：「口径」「推算」「反推」「无常损失」「超额」「bp」「RPC」「引擎」不出现在正文里。要讲的概念放进术语弹窗，用大白话解释（「区间损益」的弹窗里可以提一句行话叫「无常损失」）。

测试 `tests/test_ui7.py` 会渲染四个页面，检查上面这些代号和字段名都不出现，并检查原词只以「（原词）」的形式出现。

## 2. 一个概念只用一个名字

页面上的名字以 `dashboard/static/js/glossary.js` 为准，下表从它生成（测试检查两者一致）。写新文案时先查这张表，没有的先加进术语表，再用。

| key | 页面上用的名字 | 一句话 |
| --- | --- | --- |
| `slot` | 槽 | 一笔单独记账的资金 |
| `main` | 主槽 | 稳的币对，主要赚手续费 |
| `satellite` | 卫星槽 | 小仓位追 meme 币的高手续费 |
| `stock` | 股票槽 | 代币化美股，纸面观察 |
| `paper` | 纸面 | 按真实行情模拟，不真下单 |
| `live` | 真钱 | 真实钱包里的仓位 |
| `k1000` | 标准规模（k1000） | 按每槽约 $1000 模拟 |
| `dust` | 小额规模（dust） | 按真钱同样的小金额模拟 |
| `arm` | 策略臂 | 同一批池子的几套参数方案 |
| `primary` | 在用（primary） | 正式采用的方案 |
| `k0.5` | 窄区间（k0.5） | 目标宽度是在用方案的一半 |
| `k2` | 宽区间（k2） | 目标宽度是在用方案的 2 倍 |
| `strict` | 天天重铺（strict） | 每次检查都按现价重铺 |
| `range` | 区间 | 做市生效的价格范围 |
| `remint` | 重铺 | 撤掉旧区间，按现价铺新的 |
| `principal` | 本金 | 投进去的钱 |
| `equity` | 当前价值 | 现在值多少钱 |
| `pnl` | 至今赚了 | 当前价值减去本金 |
| `pct` | 利润率 | 赚了多少占本金的比例 |
| `annual` | 年化 | 按这个速度一年能赚多少 |
| `projection` | 预计 30 天 | 照最近的速度估 30 天 |
| `net` | 相对拿着不动 | 比拿着币不动多赚了多少 |
| `hodl` | 币价变化 | 拿着不动也会有的涨跌 |
| `range_pnl` | 区间损益 | 价格移动时被动换币的损失 |
| `fees` | 手续费 | 做市收到的交易手续费 |
| `costs` | 成本 | 花掉的 gas 和换币滑点 |
| `fee_apr` | 手续费年化 | 只算手续费的年化 |
| `gas` | gas | 链上交易手续费 |
| `no_remint` | 暂停重铺 | 仓位留着，但不再重铺 |
| `exit_slot` | 退出槽位 | 撤出这个池，冷却期不再进 |
| `freeze` | 冻结操作 | 暂停常规的新操作 |
| `halt_all` | 全局停机 | 全部撤出并停止，等你确认 |
| `cooldown` | 冷却 | 风控撤出后 72 小时不再选它 |
| `week_loss` | 组合周亏止损 | 本周整体亏超 8% 就停卫星槽 |
| `usd_stop` | 美元止损 | 单个池亏到线就撤 |
| `slot_line` | 槽级总账线 | 槽累计亏 20% 就停住 |
| `live_drawdown` | 真钱跟随槽回撤止损 | 回撤 12% 就撤出并停住主槽 |
| `drawdown_alert` | 组合回撤提醒 | 合计回撤 12% 只提醒，等你确认 |
| `oor_wait` | 出区间等待 | 出区间后先等一会儿再决定 |
| `payback` | 回本门槛 | 预计能及时回本才重铺 |
| `backup` | 备选池 | 候选名单里没在用的池 |
| `release` | 放行 | 你确认后，让停下的槽 / 池恢复 |
| `arena` | 擂台 | 同一段历史比谁赚得多 |
| `control` | 对照组 | 擂台里的旧规则 |
| `recommended` | 推荐组 | 我们建议采用的参数 |
| `best` | 37 组里最佳 | 事后看成绩最好的一组 |
| `max_drawdown` | 最大回撤 | 期间从最高点最多跌了多少 |
| `stability` | 稳定性 | 是不是多数日子都赢 |
| `overfit` | 样本内 / 过拟合 | 挑出的参数可能只适合这段 |
| `deviation` | 与纸面偏差 | 真钱和纸面主槽差了多少 |
| `uncollected` | 未领手续费 | 已赚到、还没领出来的手续费 |
| `recon` | 每日对账 | 每天把真钱和纸面对一次账 |
| `slot_equity` | 槽权益 | 这个槽现在值多少 |
| `engine_lag` | 纸面程序落后 | 纸面处理到的时间比现在晚多少 |
| `feed_slow` | 数据源变慢 | 连续出错，但还不算中断 |
| `feed_unknown` | 数据源状态未知 | 拿不到可靠的数据源状态 |
| `feed_down` | 数据源中断 | 某条链的最新数据一直拿不到 |
| `observe` | 候选池观察 | 不花钱的候选池纸面跟踪 |
| `ultra` | 超窄区间 | ±0.05% 或 ±0.01% 的区间 |

常见的旧说法 → 现在的说法：超额 / 相对持币 / net → 相对拿着不动；hodl / 拿着不动的涨跌 → 币价变化；重新铺仓 / 重铸 / remint → 重铺；暂停加仓 / 暂停重铸 / no_remint → 暂停重铺；已退出 / exit_slot → 退出槽位；全部撤出并停机 / halt_all → 全局停机；组合回撤全停（10-24 UTC 11:20 起） → 组合回撤提醒；主槽回撤硬闸 / live_slot_drawdown_exit → 真钱跟随槽回撤止损；单池美元止损 → 美元止损；槽总账线 → 槽级总账线；引擎 → 纸面程序；Gas → gas（小写，和正文统一）。

## 3. 句子怎么写

- **先说结论，再说原因**：「卫星槽暂停中 · 组合周亏止损」，后面再写「到 10/25 20:00 自动恢复，不用操作」。
- **句子短**：一句只说一件事；超过两行就拆开，或者把解释放进弹窗。
- **直接告诉读者要不要做事**：「需要确认放行」「不用操作」。放行通过本机命令行执行，看板只读、没有操作按钮。
- **页面不替任何人声称在做事**：看板核实不了谁正在处理，不写「正在自动修复」这类话；需要排查时写「请检查程序运行状态与日志」。
- **说清是不是真钱**：涉及钱的地方写明「纸面」还是「真钱」。
- **估计的东西要说是估计**：「按近 7 天速度估算，不是承诺」。
- **缺数据时说缺什么**：写「等待数据：纸面每天的记录还没开始导出」，不要只写「—」，也不要编一个数。

## 4. 数字和时间

- **金额**：一律带 `$`，保留两位小数，千分位用逗号（$2,409.77）。
- **正负**：盈亏一律带正负号；负号用「−」（U+2212），不用连字符。涨跌除了颜色还带 ▲▼ 箭头，读屏会读出「盈利 / 亏损」。
- **百分比**：带正负号，两位小数（+5.00%、−1.30%）。利润率、年化、手续费年化旁边要能看到算法（弹窗或注释）。
- **天数**：保留一位小数（7.6 天）。
- **时间**：按设备时区显示（10/25 20:00），接口只给 ISO 时间。规则里的固定时间点写成「UTC 0 点」，因为规则本身按 UTC 运行；不写「北京时间」，也不写「（UTC）」后缀的显示时间。
- **单位**：小时、分钟、天写中文（30 分钟、6 小时）；不用 h、min、bp。

## 5. 解释放在哪里：三种弹出层

所有解释都来自术语表，页面里不各写一份。

| 用法 | 函数 | 什么时候用 |
| --- | --- | --- |
| 名词后面的「i」 | `term(key)` / `termLabel(key, 文字)` | 页面上出现一个需要解释的词：规模、策略臂、风控级别、相对拿着不动、最大回撤…… |
| 一组名词合在一个「i」里 | `termsPopover(标题, [keys])` | 几个相关的词一起解释：四个策略臂、三种规模和槽、风控名词、三组（对照 / 推荐 / 最佳） |
| 「明细」 | `moneyPopover(...)` | 金额的完整明细（本金、当前价值、年化、预计、手续费、成本……），见 `docs/design.md` §3a |

- 弹出层在桌面上鼠标移入就打开，手机上点按打开；可以用键盘打开，Esc 关闭。内容只用 `createElement` / `textContent` 生成。
- 必须带「i」的词（`MUST_EXPLAIN`，见 `tests/test_ui7.py`）：只要它出现在某一页，这一页就必须有它的解释。
- 解释怎么写：`short` 不超过 20 个字，一句话说「它是什么」；`body` 写 2–4 句大白话，最好带一个具体例子（比如「本金 $1000 的槽亏到 $800 就会停」）；规则类另加 `applies`（见 §5a）。

## 5a. 规则类术语：写清「哪个槽、从哪天起」，以 lpbot 源码为准

- 规则会因槽而不同，也会随部署变化（例：股票槽每天 UTC 0 点检查；卫星槽 10-17 起只在出区间时重铺，10-23 起由管仓规则接管；主槽 11-04 UTC 14:00 起也由管仓规则接管，但等待和回本的数字和卫星槽不同——出区间等 2 小时、24 小时内能回本才重铺）。所以凡是讲规则的术语（重铺条件、区间宽度、止损、总账线、冷却、轮换、回本门槛…），术语表里必须有 `applies` 字段，写明适用哪个槽、从哪天起；弹窗里显示为「适用：…」。
- 含义以 lpbot 的源码和配置为准（`lpbot/config/strategy.yaml`、`risk.yaml`、`strategy/daily_reset.py`、`ranges.py`、`paper/engine.py`、`management.py`、`risk/killswitch.py`、`ops/lifetime.py`、`rotation/universe.py`），不以口头说明为准。拿不准就查源码核实，不猜。
- 讲规则时尽量带一个具体例子，并让例子能被测试复算：`tests/test_ui7_r3.py` 用写测试时 lpbot 规则的本地拷贝重新计算术语表里的例子（例如区间 [-100, 100]、偏离 60 → 会重铺；手续费每小时 $1、成本 $5，但预计区间损耗（按正数计）更大 → 不铺；入池价值 $1000、最高点 $1200 → 美元止损线 $960；当前池收益衰退时可以提前换池）。文案和这些规则矛盾时测试会失败；但 lpbot 上游改了规则，测试不会自动知道——那要靠 §8 的「核对术语表」。
- 区分三件事：基础规则（在用方案本身）、某个槽的覆盖规则（比如卫星槽的管仓）、实验里的基准（擂台的对照组是做实验时的旧规则，不一定是现在用的）。
- 不写过头的话：「互不影响」「一律」「所有槽都启用」「可以直接比较」这类说法，要先对着代码确认范围。

## 6. 告警文案（`dashboard/humanize.py`）

- **标题**：「对象：发生了什么」，例如「卫星槽：组合周亏止损」「HMM / WETH 1%：撤出成本太高·暂停重铺」。对象用池名或槽名，全局事件写「全局」。
- **正文**：「数字（线）。结果」，例如「24 小时下跌 8.1%（警戒线 8%）。已撤出这个池」。线和实际值都带单位；成本用百分比，不用 bp。
- **结果**：用术语表里风控级别的说法（暂停重铺 / 退出槽位 / 冻结操作 / 全局停机），并写明要不要业主操作。
- **最近决定**（槽卡）：runner 的 `reason` 原文（如 `lazy remint: |tick-centre|=94 > 0.5*155`）不上页面；在 `humanize.REASONS` / `REFUSALS` 里加一条大白话（中英各一），没加的显示「详情见日志」。
- **备选池**：备选池的事件加「备选池」前缀，正文写「（纸面）」，说明不动钱。

## 7. 数据文件里的文字

- **`data/tournament.json`**：标签、说明、结论、局限都按本标准写。槽名用中文；参数写成「出区间等 30 分钟、6 小时内能回本才重铺、美元止损 10%」这样的完整说法，不写「w1800 / p6」「Z 20%」这类代号。
- **`data/decisions.json`**：由运维者维护。标题和说明也按本标准写，编号（C100）不出现在页面上，只做悬停提示。
- **双语写法**（UI-T8）：两个文件里的文字字段都可以写成 `{"zh": "…", "en": "…"}`；只写字符串等于只有中文，英文界面照样显示中文，并在后面标一个小字「Chinese only」。`decisions.json` 里的 `kind` / `title` / `note` 和 `tournament.json` 的全部说明文字都适用；`id` 不翻译。

## 8. 部署清单里的一项：核对术语表

每次改 lpbot 的规则配置（`config/strategy.yaml`、`config/risk.yaml`）或相关代码并部署时，部署清单里加一项「核对术语表」：对照改动检查 `glossary.js` 里相关术语的 `body` 和 `applies`（哪个槽、从哪天起）——**中文 `GLOSSARY` 和英文 `GLOSSARY_EN` 两份一起改**——、`data/tournament.json` 的说明文字（`zh` 和 `en`），以及 `tests/test_ui7_r3.py` 里复算的例子；有变化就一起改，并跑 `uv run pytest -q`（`tests/test_ui8.py` 会检查英文条目里的数字、日期和中文一一对应）。

## 9. 新增一个术语

1. 在 `glossary.js` 的 `GLOSSARY` 加一条 `{ name, short, body }`（规则类再加 `applies`），名字不能和已有的重复。
2. 在 `GLOSSARY_EN` 加同一个 key、同样字段的英文（§10）。
3. 在本文 §2 和 §10 的表里各加一行（测试会检查与术语表一致）。
4. 页面上用 `term()` / `termLabel()` / `termsPopover()` 放「i」；如果它属于必须解释的词，加进 `tests/test_ui7.py` 的 `MUST_EXPLAIN` 和 `tests/test_ui8.py` 的 `MUST_EXPLAIN_EN`。

## 9a. 新增一句界面文案（UI-T8）

页面代码里不写成句的中文或英文：在 `static/js/i18n/zh.js` 和 `en.js` 里加同一个 key，代码里用 `t("key", {参数})`（参数里有 DOM 节点时用 `tn()`）。服务端生成的话（告警、最近决定、数据不可用的原因）加在 `dashboard/messages.py` 的 `ZH`，同时在 `zh.js`（逐字相同）和 `en.js` 加同一个 key。测试会检查两份字典的 key 一样、没有空值、占位符一样。

## 10. English（UI-T8）

The English interface is for overseas users once this becomes a product. It follows the same rules as the Chinese one
(§1–§9), in plain English. The Chinese text is the reference: it was checked against lpbot's code, so the English
must mean exactly the same — same rule, numbers, slots and dates. When unsure, translate the Chinese literally.

**Never on the page** (as §1): task / commit / decision codes (P1-T4, C100, D1), field names, file names and program
names (`total_pct`, `no_remint`, `status.json`…), except in release commands and in read-failure messages. Code words
that must stay are written "English name (code)": "Standard size (k1000)", "Narrow range (k0.5)", always with an
「i」. Slot names are "Main slot", "Satellite slot", "Stock slot" (capitalized). Pool, coin and chain names stay as
they are. Jargon stays out of visible text: "impermanent loss" only inside the explanation of Range P&L; no "bps",
"RPC", "engine" (say "paper program"), "IL".

**Sentences**: conclusion first, then the reason ("Satellite slot paused · Weekly loss stop", then "Resumes
automatically at …; nothing to do"). Short sentences; talk to the owner as "you" and say whether they need to act.
Say whether money is paper or real. Call estimates estimates ("not a promise"). When data is missing, say what is
missing ("Waiting for data: …").

**Numbers and time**: dollars always with `$`, two decimals, comma thousands ($2,409.77); gains and losses always
signed, minus is "−" (U+2212), with ▲▼; percentages signed with two decimals; days with one decimal ("7.6 days").
Times are shown in the device's time zone, formatted by the browser for `en-US` ("10/25, 20:00"); fixed times in
rules are "00:00 UTC". Spell units out ("30 minutes", "6 hours", "2 days"); plurals use `{n|one|other}` in the
dictionary.

**Glossary** (`GLOSSARY_EN` in `glossary.js`): same keys and fields as the Chinese entry; `short` at most 60
characters, `body` 2–4 sentences without abbreviations like "e.g." (the test counts sentences), and exactly the
Chinese entry's numbers and dates (the test compares them; 「UTC 0 点」 is "00:00 UTC").

**Data files**: write `{"zh": "…", "en": "…"}`; a plain string means Chinese only, shown with a small "Chinese only"
mark in the English interface.

One concept, one name (generated from the glossary; the test checks it matches):

| key | 中文名 | English name | One line |
| --- | --- | --- | --- |
| `slot` | 槽 | Slot | A pot of money with its own books |
| `main` | 主槽 | Main slot | Steady pairs, mainly earns fees |
| `satellite` | 卫星槽 | Satellite slot | Small stake chasing meme-coin fees |
| `stock` | 股票槽 | Stock slot | Tokenized US stocks, watched on paper |
| `paper` | 纸面 | Paper | Simulated on real prices, no real orders |
| `live` | 真钱 | Real money | The position in a real wallet |
| `k1000` | 标准规模（k1000） | Standard size (k1000) | Simulated at about $1000 per slot |
| `dust` | 小额规模（dust） | Small size (dust) | Simulated at real money's small size |
| `arm` | 策略臂 | Strategy arm | Parameter sets run on the same pools |
| `primary` | 在用（primary） | In use (primary) | The plan actually adopted |
| `k0.5` | 窄区间（k0.5） | Narrow range (k0.5) | Target width half the in-use plan's |
| `k2` | 宽区间（k2） | Wide range (k2) | Target width 2x the in-use plan's |
| `strict` | 天天重铺（strict） | Reset every check (strict) | Resets to the current price every check |
| `range` | 区间 | Range | The price band where market making works |
| `remint` | 重铺 | Range reset | Remove the old range, set a new one |
| `principal` | 本金 | Principal | The money put in |
| `equity` | 当前价值 | Current value | What it is worth now |
| `pnl` | 至今赚了 | Profit so far | Current value minus principal |
| `pct` | 利润率 | Return | Profit as a share of principal |
| `annual` | 年化 | Annualized | What a year at this pace would make |
| `projection` | 预计 30 天 | 30-day estimate | 30 days at the recent pace |
| `net` | 相对拿着不动 | Vs. just holding | Made vs. just holding the coins |
| `hodl` | 币价变化 | Price change | Gains or losses from just holding |
| `range_pnl` | 区间损益 | Range P&L | Loss from swaps as the price moves |
| `fees` | 手续费 | Fees | Trading fees earned by market making |
| `costs` | 成本 | Costs | Gas and swap slippage spent |
| `fee_apr` | 手续费年化 | Fee APR | Annualized from fees only |
| `gas` | gas | gas | Blockchain transaction fee |
| `no_remint` | 暂停重铺 | Range resets paused | Position kept, no more range resets |
| `exit_slot` | 退出槽位 | Pool exit | Leave the pool; not re-entered in cooldown |
| `freeze` | 冻结操作 | Freeze | Routine new actions paused |
| `halt_all` | 全局停机 | Full halt | Everything exits and stops until you confirm |
| `cooldown` | 冷却 | Cooldown | Not picked for 72 hours after a risk exit |
| `week_loss` | 组合周亏止损 | Weekly loss stop | Stops the Satellite slot past an 8% weekly loss |
| `usd_stop` | 美元止损 | Dollar stop-loss | Exit a pool when its loss hits the line |
| `slot_line` | 槽级总账线 | Slot loss line | A slot stops at a 20% total loss |
| `live_drawdown` | 真钱跟随槽回撤止损 | Real-money slot drawdown stop | Exits and stops the Main slot at a 12% drawdown |
| `drawdown_alert` | 组合回撤提醒 | Portfolio drawdown alert | Alerts at a 12% combined drawdown; needs your OK |
| `oor_wait` | 出区间等待 | Out-of-range wait | Wait a while after leaving the range, then decide |
| `payback` | 回本门槛 | Payback rule | Reset only if it is expected to pay back in time |
| `backup` | 备选池 | Backup pool | A candidate pool not in use |
| `release` | 放行 | Release | Lets a stopped slot / pool resume once you confirm |
| `arena` | 擂台 | Tournament | Which parameters did best on the same history |
| `control` | 对照组 | Control group | The old rule in the tournament |
| `recommended` | 推荐组 | Recommended group | The parameters we suggest adopting |
| `best` | 37 组里最佳 | Best of 37 | The best result, in hindsight |
| `max_drawdown` | 最大回撤 | Max drawdown | The biggest fall from a peak |
| `stability` | 稳定性 | Consistency | Did it win on most days? |
| `overfit` | 样本内 / 过拟合 | In-sample / overfitting | The picked parameters may only suit this stretch |
| `deviation` | 与纸面偏差 | Gap vs. paper | How far real money is from paper Main slot |
| `uncollected` | 未领手续费 | Uncollected fees | Fees earned but not yet collected |
| `recon` | 每日对账 | Daily reconciliation | Checking real money against paper daily |
| `slot_equity` | 槽权益 | Slot value | What a slot is worth now |
| `engine_lag` | 纸面程序落后 | Paper program lag | How far behind the present the paper program is |
| `feed_slow` | 数据源变慢 | Data feed slow | Errors in a row, but not yet counted as down |
| `feed_unknown` | 数据源状态未知 | Data feed status unknown | No reliable status for a chain's data feed |
| `feed_down` | 数据源中断 | Data feed down | A chain's latest data can't be fetched |
| `observe` | 候选池观察 | Candidate pool watch | Paper tracking of candidate pools, spending nothing |
| `ultra` | 超窄区间 | Ultra-narrow range | A range of ±0.05% or ±0.01% |
