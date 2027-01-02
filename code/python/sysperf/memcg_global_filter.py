"""整机联动跨点网格的派生指标过滤（knowledge/04 第 4.26 节，7.41）。

闭合 7.40 报告遗留 5「跨点视图的筛选只支持轴取值（`subset` / `slice_grid`），不支持对派生指标（如
`lmkd_kills >= 1`、`lmkd_blocked_steps >= 2`、`first_under_min_step == None`）直接过滤」：
调参时常见问法是「只看 LMKD 兜底真的杀了进程的点」「只看缺口 ≥ n 步的点，再看它们的阻断原因透视」——
这些条件既不是轴取值也不是行字段，而是 `values()` 口径的派生指标。

本模块是纯标准库只读层（不 import whatif / slice，避免循环依赖）：`metric_getter` 由调用方传入
（what-if 网格传 `memcg_global_whatif.metric_value`，代价-收益报告按行摘要取值），因此不绑定点 / 行类型。

- `FILTER_OPS = ("==", "!=", "<", "<=", ">", ">=")`：支持的 6 个比较运算符（顺序即报错提示里的可选列表）；
- `MetricWhere(metric, op, value)`（frozen dataclass）：单条谓词 `metric <op> value`，构造期校验
  指标名是非空字符串 / 运算符合法 / 阈值不是 NaN / `None` 阈值只配 `==`·`!=` / `bool` 阈值只配 `==`·`!=`；
- `normalize_where(where)`：把 `None`（无指标条件）、单个 `MetricWhere`、映射 `{"metric","op","value"}`、
  三元组 `(metric, op, value)` 或它们的任意可迭代序列统一成 `MetricWhere` 元组（幂等）；映射键必须恰好是那 3 个；
- `metric_matches(actual, cond)`：判定单个指标取值是否满足谓词——`None` 只认 `==` / `!=`（大小比较报错）、
  `bool` 只与 `bool` 比且只认 `==` / `!=`（一侧 bool 一侧非 bool 报错）、类型不可比较（如 int 与 str 比大小）
  包成 `ValueError`、`NaN` 取值按 Python 语义（`==` / 大小比较 False、`!=` True）；
- `filter_by_metrics(points, where, *, metric_getter)`：按指标条件过滤点序列，保持原顺序并复用对象，
  某条条件已定局时不再求值剩余分支（短路，避免无谓的取指标）；
- `narrow_axis_values(axis_names, axis_values, points)`：按保留下来的点收窄 `axis_values`（不删轴、保持原
  顺序，每个轴只留这些点实际出现过的取值）。

方法层分别挂在 `MemcgGlobalWhatIfResult.filter_grid(where=None, *, criteria=None, **kwargs)` 与
`MemcgGlobalCostBenefitReport.filter_grid(where=None, *, criteria=None, **kwargs)`（what-if 侧轴条件走
`subset()`，报告侧行条件走 `slice_grid()`）。

7.42 推广到其余四个 what-if / 代价-收益结果类（它们没有 `subset` / `slice_grid`，只按指标条件过滤）：
`memcg_whatif.MemcgWhatIfResult.filter_grid(where=None)`、`lmkd_whatif.WhatIfResult.filter_grid(where=None)`、
`cost_benefit.CostBenefitReport.filter_grid(where=None)`、`memcg_cost_benefit.MemcgCostBenefitReport.filter_grid(where=None)`；
四个方法共用 `check_filter_where(where)`（`where` 为空 → `filter_grid 至少需要一个指标条件（where）`）与
`filter_by_metrics` / `narrow_axis_values`，返回同类型的新对象（点 / 行逐 id 复用、`axis_values` 与轴元组属性收窄）。

7.43 把只支持「单指标比较 + 全部 AND」的过滤条件扩成布尔组合表达式（闭合 7.42 报告 §6 遗留 1）：
- 三个 frozen 布尔节点：`MetricNot(child)`（取反，双重取反自动消去）、`MetricAll(children)`（AND，嵌套展平、
  不能为空）、`MetricAny(children)`（OR，嵌套展平、不能为空）；孩子可以是 `MetricWhere` / 布尔节点 / 任何
  原始写法，构造期归一化；
- 映射写法新增 `{"all": [...]}` / `{"any": [...]}` / `{"not": <条件>}`（键必须恰好 1 个逻辑键，不能与
  metric / op / value 混写）；纯序列仍是隐式 AND；原始写法的逻辑嵌套层数上限 `FILTER_MAX_DEPTH = 32`；
- `normalize_filter(where)` → 归一后的表达式节点（`None` / 空序列 → `None`；单条 → 叶子 / 布尔节点；多条 →
  `MetricAll`；幂等）；`normalize_where` 保持 7.41 的「平铺 `MetricWhere` 元组」契约不变；
- `check_filter_expr(where)`：`filter_grid` 入口校验（`normalize_filter` 归一后为 `None` →
  `filter_grid 至少需要一个指标条件（where）`）；六个 `filter_grid` 均改用它；
- `describe_filter(node)`：叶子 `m op v`、`all` 用 ` 且 `、`any` 用 ` 或 `（复合孩子加圆括号）、`not` → `非(...)`、
  `None` → `（空）`；与 `describe_where` 对平铺条件输出逐字符一致；
- `filter_by_metrics` 升级为按表达式求值：AND 遇到假、OR 遇到真即短路（不再求值后续分支的指标），结果保序复用。

7.45 给过滤表达式加语法糖（闭合 7.44 报告 §6 遗留「`filter_grid` 仍缺正则 / 包含 / 区间语法糖」）：
- 五个 frozen 节点：`MetricBetween(metric, low, high)`（闭区间 `low <= x <= high`，`low` / `high` 可为 `None` 表示该侧
  不设界，但不能同时为 `None`；阈值 `bool` / 非数值 / `NaN` 或 `low > high` 构造期报 `ValueError`）、
  `MetricContains(metric, text)`、`MetricStartswith(metric, text)`、`MetricEndswith(metric, text)`（文本必须是非空
  `str`，区分大小写）、`MetricRegex(metric, pattern)`（非空 `str`，构造期 `re.compile`，非法模式报
  `语法糖条件 'regex' 的模式 ... 无法编译: ...`，求值用 `re.search`，支持 `(?i)` 等内联标志）；
- `FILTER_SUGAR_OPS = ("between", "contains", "startswith", "endswith", "regex")`；`FILTER_OPS` 6 个比较运算符、
  `MetricWhere` 的校验与全部旧报错文案不变（`normalize_where` 平铺契约不接受语法糖，仍报
  `未知比较运算符 'between'（可选: '==', '!=', '<', '<=', '>', '>='）`）；
- 写法：三元组 `(metric, op, value)`（`between` 的 value 必须是 `(下界, 上界)` 二元组，否则报
  `区间语法糖 (metric, 'between', value) 的 value 必须是 (下界, 上界) 二元组，得到 ...`）、映射
  `{"metric", "op", "value"}`、或直接传节点；可放进 `{"all": [...]}` / `{"any": [...]}` / `{"not": ...}` 与序列
  （隐式 AND）任意嵌套并展平，`normalize_filter` 对语法糖节点原样返回（幂等）；`_is_filter_item` 认识五个节点；
- `sugar_matches(actual, node)`（`_eval_node` 新增分支调用）：`actual is None` → 一律 `False` 不报错；`MetricBetween`
  对 `bool` 报 `指标 '...' 的取值 True 是 bool，不能用于 between 区间比较`、非数值报
  `指标 '...' 的取值 'x' 不是数值，不能用 between`、`NaN` → `False`；文本 / 正则节点对非字符串报
  `指标 '...' 的取值 5 不是字符串，不能用 contains`（`startswith` / `endswith` / `regex` 同）；
- `describe_filter` / `_describe_node` 追加语法糖格式：`m between [lo, hi]`（`None` 边界照 `repr` 输出 `None`）、
  `m contains 'x'` / `m startswith 'x'` / `m endswith 'x'` / `m regex '^x'`，在 `MetricAll` / `MetricAny` 里按叶子处理
  （不加圆括号）；`_describe_operand` 把五个语法糖节点与 `MetricWhere` 一样视为叶子；
- 六个 `filter_grid` 一行不改即获得语法糖（都经 `normalize_filter` / `check_filter_expr` + `filter_by_metrics`），
  六个模块同样导出 `MetricBetween / MetricContains / MetricStartswith / MetricEndswith / MetricRegex`。

7.47 给过滤表达式加算术子表达式与跨指标比较（闭合 7.46 报告 §6 遗留「`filter_grid` 只能拿单个指标和字面量比」）：
- `FILTER_ARITH_OPS = ("+", "-", "*", "/")`；两个 frozen 节点：`MetricBinary(op, left, right)`（算术子表达式，操作数是
  非空指标名 / 有限数值 / 另一个 `MetricBinary`；未知运算符、空指标名、`bool`、`NaN` / `inf`、其它类型构造期报
  `ValueError`）与 `MetricCompare(left, op, right)`（`op` ∈ `FILTER_OPS` 的跨指标 / 表达式比较；两侧是同样的算术
  操作数，字符串一律视作指标名，字符串常量比较仍用 `MetricWhere`）；
- `_arith_value(operand, point, metric_getter)`（`_compare_matches` 调用）：指标名经 `metric_getter` 取成 `float`，
  `None` → `指标 '...' 在该点为 None，不能用于算术表达式`、`bool` → `... 是 bool，不能用算术表达式`、非数值 →
  `... 不是数值，不能用算术表达式`、`NaN` → `指标 '...' 在该点为 NaN，不能用于算术表达式`；`MetricBinary` 先左后右
  递归求值（左操作数报错优先），`/` 且右侧 == 0 → `算术表达式除数不能为 0`；
- 写法：直接传 `MetricCompare` 节点（可放进 `all / any / not` 映射与序列任意嵌套），`normalize_filter` 对
  `MetricCompare` 原样返回、`_is_filter_item` 认识它；`MetricBinary` 不能直接当过滤条件（`normalize_filter` 报
  `算术节点 (kills + 1) 不能直接作为过滤条件，请用 MetricCompare 比较`）；`normalize_where` 平铺契约仍不接受
  `MetricCompare`（`指标条件 MetricCompare(...) 不支持（...）`）；
- `describe_filter` / `_describe_node` 追加 `MetricCompare`：`_describe_arith` 把指标名原样、数值 `repr`、`MetricBinary`
  写成 `(左 op 右)` 再拼 `左 op 右`（如 `(kills + backpressure_steps) > 9`、`free_kb >= (3250 / 2)`）；`_describe_operand`
  把 `MetricCompare` 当叶子（在 `all / any` 里不加圆括号）；
- 六个 `filter_grid` 一行不改即获得算术子表达式与跨指标比较（都经 `normalize_filter` / `check_filter_expr` +
  `filter_by_metrics`），六个模块同样导出 `MetricBinary / MetricCompare`（常量 `FILTER_ARITH_OPS` 在 `memcg_global_filter`）。

7.48 给算术操作数加标量函数子表达式（闭合 7.47 报告 §6 遗留 1 后半的「无 min / max / abs / round 等标量函数」）：
- `FILTER_FUNC_ARITY = {"abs": 1, "round": 1, "floor": 1, "ceil": 1, "sqrt": 1, "min": 2, "max": 2, "clamp": 3}`
  与 `FILTER_FUNC_NAMES = tuple(FILTER_FUNC_ARITY)`（顺序即报错可选列表）；
- frozen 节点 `MetricCall(name, *args)`（`args` 存成元组，字段 `(name, args)`；也是算术操作数，可嵌进
  `MetricBinary` / `MetricCall` / `MetricCompare`，可任意嵌套）：构造期校验函数名（未知报
  `未知算术函数 'log'（可选: 'abs', 'round', 'floor', 'ceil', 'sqrt', 'min', 'max', 'clamp'）`）、参数个数
  （报 `算术函数 'min' 需要 2 个参数，得到 1 个`）、每个参数走 `_check_arith_operand`（7.47 报错文案不变，
  `MetricBinary 节点` 一条不列出 `MetricCall`）；`MetricCall` **不能直接当过滤条件**（`normalize_filter` 报
  `算术节点 abs(kills) 不能直接作为过滤条件，请用 MetricCompare 比较`）；
- `_arith_value` 新增 `MetricCall` 分支 `_call_value(call, point, metric_getter)`：实参先左后右求成 `float`
  （左侧报错优先），`abs(x)` → `abs(x)`；`round(x)` → `float(round(x))`（Python 内置 round 的银行家舍入：`round(2.5)
  == 2.0`、`round(3.5) == 4.0`）；`floor(x)` → `float(math.floor(x))`；`ceil(x)` → `float(math.ceil(x))`；
  `sqrt(x)` → `math.sqrt(x)`（负数报 `算术函数 'sqrt' 的参数不能为负，得到 -4.0`）；`min(a, b)` / `max(a, b)`；
  `clamp(x, lo, hi)` → `min(max(x, lo), hi)`（`lo > hi` 报 `算术函数 'clamp' 的下界 5.0 不能大于上界 2.0`）；
- `_describe_arith` 追加 `MetricCall`：`名(参1, 参2, ...)`（实参按 `_describe_arith` 各自描述，嵌套算术子式仍带
  自己的括号，如 `abs((kills - 1))`、`clamp((kills + steps), 0, 10)`、`max(min(a, b), abs(c))`）；
- 写法与旧契约：`MetricCompare` 两侧仍是算术操作数，六个 `filter_grid` 一行不改即支持；`FILTER_OPS` /
  `FILTER_ARITH_OPS` / 语法糖 / `MetricWhere` / `normalize_where` 旧契约与 7.47 报错文案不变；六个模块同样导出
  `MetricCall`（常量 `FILTER_FUNC_ARITY / FILTER_FUNC_NAMES` 在 `memcg_global_filter`）。

7.49 给算术操作数加跨点聚合子表达式（闭合 7.47 报告 §6 遗留 1 的另一半「`filter_grid` 仍缺聚合子表达式」）：
- `FILTER_AGG_FUNCS = ("min", "max", "sum", "avg", "count")`（顺序即报错可选列表）；
- frozen 节点 `MetricAggregate(name, metric)`：`name` ∈ `FILTER_AGG_FUNCS`（未知报
  `未知聚合函数 'median'（可选: 'min', 'max', 'sum', 'avg', 'count'）`），`metric` 为非空字符串（报
  `聚合函数的指标名必须是非空字符串，得到 ...`），构造期只校验函数名与指标名（指标是否存在由 `metric_getter` 判定）；
  也是算术操作数（可嵌进 `MetricBinary` / `MetricCall` / `MetricCompare`），**不能直接当过滤条件**
  （`normalize_filter` 报 `聚合节点 avg(kills) 不能直接作为过滤条件，请用 MetricCompare 比较`）；
- 语义（`compute_aggregates(expr, points, *, metric_getter)` 与 `_aggregate_value`）：聚合基准是**候选点集**
  （`filter_by_metrics` 收到的全部点；what-if 侧 `criteria` 先经 `subset()` 收窄、整机联动报告侧 `criteria` 先经
  `slice_grid()` 收窄后的子集）；表达式里每个不同的 `MetricAggregate` 节点在逐点过滤前**只求值一次**（单趟，不随过滤
  迭代收敛）：`min / max / sum / avg` 跳过取值为 `None` 的点，`bool` / 非数值 / `NaN` 报与 `_arith_value` 相同的
  7.47 文案（`指标 'flag' 的取值 True 是 bool，不能用算术表达式` 等），一个数值都没有报
  `聚合函数 'avg' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）`；`count` 统计取值不为 `None` 的点数（不要求
  数值，`bool` / 字符串照数），空候选集为 `0.0`；
- 求值：`_arith_value(operand, point, metric_getter, aggregates=None)` 遇 `MetricAggregate` 直接返回
  `aggregates[node]`（没有上下文报 `聚合函数 avg(kills) 需要在候选点集上求值（请通过 filter_by_metrics / compute_aggregates 使用）`）；
  `aggregates` 经 `filter_by_metrics` → `_eval_node` → `_compare_matches` → `_arith_value` / `_call_value` 逐层透传，
  旧调用方（不传 `aggregates`）行为不变；`_describe_arith` 把 `MetricAggregate` 写成 `名(指标)`（如 `avg(kills)`、
  `(kills - avg(kills)) >= 1`、`clamp(kills, 0, floor(steps)) == 2`）；
- 六个 `filter_grid` 一行不改即获得跨点聚合（都经 `normalize_filter` / `check_filter_expr` + `filter_by_metrics`），
  六个模块同样导出 `MetricAggregate`（常量 `FILTER_AGG_FUNCS` 在 `memcg_global_filter`）；`FILTER_FUNC_ARITY` /
  `FILTER_FUNC_NAMES` / `FILTER_ARITH_OPS` / `FILTER_OPS` / 语法糖 / `MetricWhere` / `normalize_where` 旧契约不变。

7.50 补齐算术表达式剩余运算符（闭合 7.47 / 7.48 / 7.49 三份报告 §6 遗留「算术表达式缺取模 / 幂 / 一元负号」）：
- `FILTER_ARITH_OPS = ("+", "-", "*", "/", "%", "**")`：`%` 取模（右侧为 0 报 `算术表达式取模的除数不能为 0`，结果符号
  跟随除数，如 `-4.0 % 2 == 0.0`、`-2.5 % 2 == 1.5`），`**` 幂（`_power_value`：底数 0 取负数次幂报
  `算术表达式幂运算中底数 0 不能取负数次幂（指数 -1.0）`，负底数配非整数指数得复数报
  `算术表达式幂运算的结果不是实数（底数 -4.0，指数 0.5）`，溢出报 `算术表达式幂运算溢出（底数 4.0，指数 1000.0）`，
  `0.0 ** 0 == 1.0`）；`未知算术运算符` 文案的可选列表随元组一起变长（示例从 `'%'` 换成 `'//'`）；
- frozen 节点 `MetricNeg(operand)`（一元负号）：`operand` 走 `_check_arith_operand`（7.47 报错文案不变），可套指标名 /
  数值 / `MetricBinary` / `MetricCall` / `MetricAggregate` / 另一个 `MetricNeg` 任意嵌套；也是算术操作数（可嵌进
  `MetricBinary` / `MetricCall` 的实参与 `MetricCompare` 两侧）；**不能直接当过滤条件**（`normalize_filter` 报
  `算术节点 -kills 不能直接作为过滤条件，请用 MetricCompare 比较`）；
- 求值：`_arith_value` 新增 `MetricNeg` 分支 `-_arith_value(operand, ...)`（`aggregates` 逐层透传，`-avg(kills)` 先在
  候选点集上求 `avg(kills)` 再取负）；`_collect_arith_aggregates` 递归进 `MetricNeg.operand`；
- 描述：`_describe_arith(MetricNeg)` → `-` + 内层描述；内层是 `MetricNeg` 或负数值时加圆括号（`-(-kills)`、`-(-2.5)`），
  其余直接拼接（`-kills`、`-(kills + 1)`、`-abs(kills)`、`-avg(kills)`、`-2.5`）；描述只是展示用，不保证可回读优先级；
- 写法与旧契约：六个 `filter_grid` 一行不改即支持，六个模块同样导出 `MetricNeg`；`FILTER_OPS` / 语法糖 /
  `MetricWhere` / `normalize_where` / 7.47 ~ 7.49 其余报错文案不变（仅 `FILTER_ARITH_OPS` 元组与 `未知算术运算符`
  的可选列表演进，旧测试随契约同步更新）。

7.51 补齐聚合口径（闭合 7.49 / 7.50 报告 §6 遗留「聚合只有 min / max / sum / avg / count 五个口径，没有中位数 / 分位 / 标准差」）：
- `FILTER_AGG_FUNCS = ("min", "max", "sum", "avg", "count", "median", "p90", "std")`（顺序即报错可选列表）；
- `median`（中位数）：候选点数值升序排序，奇数个取正中，偶数个取中间两个的算术平均（`(a + b) / 2.0`），恒返回 `float`；
- `p90`（90 分位，最近秩法）：升序排序后取第 `rank = (90 * n + 99) // 100`（即 `ceil(90 * n / 100)`，整数运算避免
  浮点误差）个（1 起计，`rank - 1` 下标），恒返回 `float`；`n <= 10` 时 `rank == n` 即等于最大值（如 4 点网格的
  `p90 == max`），`n == 12` 时取第 11 小，`n == 10` 时取第 9 小；
- `std`（总体标准差）：`sqrt(Σ(x − mean)² / n)`，`mean = sum / n`、按候选点顺序两趟累加、`n == 1` 为 `0.0`；
- 三者沿用 `min / max / sum / avg` 的取值口径：跳过 `None`、`bool` / 非数值 / `NaN` 沿用 7.47 文案、一个数值都没有报
  `聚合函数 'median' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）`（用节点自身函数名）；
- 旧契约：构造期「未知聚合函数 'mode'（可选: 'min', 'max', 'sum', 'avg', 'count', 'median', 'p90', 'std'）」可选列表演进
  （旧测试拿 `'median'` 当未知示例的断言同步改成 `'mode'`）；`count` 仍只数非 `None` 点数；`FilterAggregate` 节点字段 /
  `==` / `hash` / 描述 `名(指标)` / 归一 / 六个 `filter_grid` 一行不改。

7.52 补齐聚合的口径族（闭合 7.51 报告 §6 遗留「聚合仍缺 `p50` / `p95` 与样本标准差（除以 n − 1），通用分位只有 `p90` 一个最近秩特例」）：
- `FILTER_AGG_FUNCS = ("min", "max", "sum", "avg", "count", "median", "p90", "std", "p50", "p95", "std_s")`（顺序即报错可选列表）；
- `p50` / `p90` / `p95`（最近秩整数分位，`_AGG_PERCENTILES = {"p50": 50, "p90": 90, "p95": 95}`）统一走新增的公开纯函数
  `nearest_rank_percentile(numbers, q)`：`rank = (q * n + 99) // 100`（= `ceil(q * n / 100)`，1 起计）取升序后第 `rank - 1` 个，
  恒返回 `float`；`p50` 即下中位数（偶数个取较小的中间数，`[2, 4, 4, 4, 5, 5, 7, 9] → 4.0`，与 `median` 的 `4.5` 不同）、
  `p95` 在 `n <= 19` 时等于最大值（`n == 20` 取第 19 小、`n == 21` 取第 20 小）；
- `std_s`（样本标准差）：`sqrt(Σ(x − mean)² / (n − 1))`（贝塞尔校正；`[2, 4, 4, 4, 5, 5, 7, 9] → sqrt(32 / 7)`），数值个数只有 1 个时报
  `聚合函数 'std_s' 的指标 'v' 只有 1 个数值，样本标准差至少需要 2 个数值（除以 n - 1）`（空候选集仍走「没有任何数值（共 N 个点）」文案）；
- `nearest_rank_percentile(numbers, q)`（公开纯函数，通用分位 `quantile(x, q)` 的最近秩版）：`q` 必须为 1 ~ 100 的整数（`bool` 不算，
  否则报 `分位 q 必须是 1 ~ 100 的整数，得到 ...`）；`numbers` 接受任意可迭代的数值序列（`int` / `float`；`bool` / 非数值 / `NaN` 报
  `分位序列里的取值 ... 不是数值`，空序列报 `分位序列不能为空`）；不改入参、返回 `float`；
- 旧契约：构造期「未知聚合函数 'mode'（可选: 'min', 'max', 'sum', 'avg', 'count', 'median', 'p90', 'std', 'p50', 'p95', 'std_s'）」
  可选列表演进（旧测试拿 `'p95'` 当未知示例的断言同步改成 `'p99'`）；取值口径（跳过 `None`、`bool` / 非数值 / `NaN` 文案、无任何数值文案）、
  节点字段 / `==` / `hash` / 描述 `名(指标)` / 归一 / `compute_aggregates` 单趟去重 / 六个 `filter_grid` 一行不改。

7.53 给跨点聚合再加「任意整数分位」节点（闭合 7.52 报告 §6 遗留「表达式侧仍只有 `p50` / `p90` / `p95` 三个固定分位特例」）：
- frozen 节点 `MetricQuantile(metric, q)`：`metric` 为非空字符串（先校验，报 `聚合函数的指标名必须是非空字符串，得到 ...`），`q` 为
  1 ~ 100 的整数（`bool` 不算，后校验，报 `分位 q 必须是 1 ~ 100 的整数，得到 ...`，与 `nearest_rank_percentile` 同文案）；
  `MetricQuantile("kills", 90)` 与 `MetricAggregate("p90", "kills")` 是**两个不同节点**（`==` 为 False），但数值相同；
- 也是算术操作数（可嵌进 `MetricBinary` / `MetricCall` / `MetricNeg` / `MetricCompare` 两侧），**不能直接当过滤条件**
  （`normalize_filter` 报 `聚合节点 quantile(kills, 90) 不能直接作为过滤条件，请用 MetricCompare 比较`；放进 `[node]` 序列仍报
  `指标条件元组必须是 (metric, op, value) 三元组，得到 ...`，与 `MetricAggregate` 同口径）；
- 语义（`_quantile_value`，取值口径与 `_aggregate_value` 共用新增的 `_collect_numbers`）：跳过取值为 `None` 的点，`bool` / 非数值 /
  `NaN` 报与 7.47 相同的文案，一个数值都没有报 `聚合函数 'quantile' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）`，
  然后直接调用 `nearest_rank_percentile(numbers, q)`（升序排序一次，返回 `float`）；
- `compute_aggregates` 单趟求值口径不变：每个不同的 `MetricQuantile` 节点在逐点过滤前只求值一次，与 `MetricAggregate` 混用时按
  先左后右首次出现的顺序去重；`_arith_value` 从 `aggregates` 取值，没有上下文报
  `聚合函数 quantile(kills, 90) 需要在候选点集上求值（请通过 filter_by_metrics / compute_aggregates 使用）`；
- 描述（`_describe_arith`）：`quantile(指标, q)`（如 `kills >= quantile(kills, 90)`、`(quantile(kills, 50) + quantile(kills, 95))`）；
- 旧契约：`FILTER_AGG_FUNCS` 十一个口径 / `MetricAggregate` 构造期报错 / `_aggregate_value` 其余分支 / `nearest_rank_percentile`
  行为一行不改；六个 `filter_grid` 一行不改即获得任意分位，六个模块同样导出 `MetricQuantile`。

7.54 给跨点聚合的输入放宽为逐点算术表达式（闭合 7.53 报告 §6 遗留「`MetricQuantile` / `MetricAggregate` 不可嵌进另一个聚合（不能写 `quantile(kills - reclaimed, 50)`）」）：
- `MetricAggregate(name, metric)` 与 `MetricQuantile(metric, q)` 的 `metric` 字段由「非空指标名」放宽为「指标名或逐点算术表达式」：
  非空 `str` 沿用旧口径；`MetricBinary` / `MetricCall` / `MetricNeg` 视作逐点表达式（其自身构造期校验不变）；`None` / 数值 / `bool` /
  列表等其它类型仍报 `聚合函数的指标名必须是非空字符串，得到 ...`（`MetricAggregate` 仍先校验函数名再校验输入，`MetricQuantile` 仍先输入后 `q`）；
- 聚合的输入里**不能再嵌聚合**：表达式树里出现 `MetricAggregate` / `MetricQuantile`（含直接传入聚合节点）报
  `聚合函数的输入不能再嵌套聚合函数，得到 abs(sum(kills))`；`count` 只接受指标名（表达式报
  `聚合函数 'count' 只接受指标名，不支持表达式输入，得到 abs(kills)`，在输入校验之后）；
- 求值：新增 `_collect_operand_numbers(value, points, metric_getter)`——`str` 走 `_collect_numbers`（跳过 `None`，口径同 7.49 ~ 7.53），
  逐点表达式逐点调用 `_arith_value(expr, point, metric_getter)`（`aggregates=None`，**不跳过** `None`：`None` 报
  `指标 'kills' 在该点为 None，不能用于算术表达式`、`bool` / 非数值 / `NaN` 沿用 7.47 文案），得到 `float` 列表后交给
  `_aggregate_value` / `_quantile_value` 原有口径（`min / max / sum / avg / median / p90 / std / p50 / p95 / std_s` / `nearest_rank_percentile`）；
- 空数值集与单数值文案带主语 `_aggregate_subject(metric)`：指标名仍是 `指标 'nil'`（旧文案逐字不变），表达式为
  `表达式 (kills - reclaimed)`，如 `聚合函数 'avg' 的表达式 (kills - reclaimed) 在候选点集里没有任何数值（共 0 个点）`、
  `聚合函数 'std_s' 的表达式 (kills - reclaimed) 只有 1 个数值，样本标准差至少需要 2 个数值（除以 n - 1）`；
- 描述（`_describe_arith`）：`MetricAggregate` 写 `名(输入的描述)`、`MetricQuantile` 写 `quantile(输入的描述, q)`——指标名输入输出不变
  （`avg(kills)`、`quantile(kills, 90)`），表达式输入按 `_describe_arith` 自带括号：`avg((kills - reclaimed))`、
  `quantile((reclaimed_file_kb - (backpressure_steps * 50)), 50)`、`quantile(-kills, 50)`；
- `compute_aggregates` / `_collect_aggregates` / `_arith_value` / `_compare_matches` / `_eval_node` / `filter_by_metrics` /
  `normalize_filter` / 六个 `filter_grid` 一行不改；`FILTER_AGG_FUNCS` / `nearest_rank_percentile` / 节点字段 / `==` / `hash` 不变。

7.55 给跨点聚合再加「跨点加权聚合」节点（闭合 7.54 报告 §6 遗留第 1 条前半「聚合仍缺按轴分组聚合 / 加权聚合」的「加权聚合」）：
- 新常量 `FILTER_WEIGHTED_FUNCS = ("wsum", "wavg")` 与 frozen 节点 `MetricWeighted(name, metric, weight)`：
  `wsum(metric, weight)` = Σ(取值 × 权重)、`wavg(metric, weight)` = Σ(取值 × 权重) / Σ 权重；
- 构造期校验顺序 = 函数名 → `metric` → `weight`：未知函数名（含非 `str`）报
  `未知加权聚合函数 'wmedian'（可选: 'wsum', 'wavg'）`；`metric` 走 `_check_aggregate_input` 与 7.54 的聚合输入同口径
  （非空指标名或逐点算术表达式 `MetricBinary` / `MetricCall` / `MetricNeg`，不能再嵌聚合，文案逐字沿用
  `聚合函数的指标名必须是非空字符串，得到 ...` / `聚合函数的输入不能再嵌套聚合函数，得到 ...`）；`weight` 先走 `_check_arith_operand`
  （非空指标名 / 有限数值 / 算术节点，旧文案逐字不变），若（递归）含聚合节点报
  `加权聚合的权重不能再嵌套聚合函数，得到 sum(kills)`；
- 求值 `_weighted_value(node, points, metric_getter)`（由 `compute_aggregates` 调用、每个不同节点在候选点集上只求一次）：
  逐点先算取值（`metric` 为指标名时跳过取值为 `None` 的整点、不求权重，`bool` / 非数值 / `NaN` 沿用 7.47 文案；`metric` 为表达式时
  逐点走 `_arith_value`、遇 `None` 报错不跳过），再算权重（`_arith_value`，指标名权重遇 `None` / `bool` / 非数值 / `NaN` 一律报错不跳过），
  权重为负报 `加权聚合 'wavg' 的权重不能为负，得到 -1.0`；一个有效点都没有报
  `聚合函数 'wavg' 的指标 'nil' 在候选点集里没有任何数值（共 2 个点）`（主语沿用 `_aggregate_subject`）；`wsum` 返回
  `Σ(取值 × 权重)`（`Σ 权重 == 0` 时为 `0.0`），`wavg` 在 `Σ 权重 == 0` 报
  `加权聚合 'wavg' 的权重之和为 0，无法求加权平均`，否则返回 `Σ(取值 × 权重) / Σ 权重`；
- 描述（`_describe_arith`）：`名(取值描述, 权重描述)`，如 `wavg(kills, steps)`、`wsum((kills - reclaimed), steps)`；
- 集成：`_contains_aggregate` / `_check_aggregate_input` / `_check_arith_operand` / `_arith_value`（无上下文报
  `聚合函数 wavg(kills, steps) 需要在候选点集上求值（请通过 filter_by_metrics / compute_aggregates 使用）`）/
  `_collect_arith_aggregates` / `compute_aggregates` 认 `MetricWeighted`；`_normalize_filter` 拒直接当条件（报
  `聚合节点 wavg(kills, steps) 不能直接作为过滤条件，请用 MetricCompare 比较`）；六个 `filter_grid` 一行不改即获得加权聚合，
  六个结果类模块（`cost_benefit` / `lmkd_whatif` / `memcg_cost_benefit` / `memcg_global_cost_benefit` / `memcg_global_whatif` /
  `memcg_whatif`）同样导出 `MetricWeighted`；走查 HZ ~ ID 见 knowledge/04 第 4.40 节。

7.56 闭合 7.55 报告 §6 遗留第 1 条前半剩下的「按轴分组聚合」：给跨点聚合补「分区（group-by）窗口」口径 ——
`MetricGroupAggregate(name, axis, metric)`（`name` ∈ `FILTER_GROUP_AGG_FUNCS`：`min_by / max_by / sum_by / avg_by / count_by /
median_by / p90_by / std_by / p50_by / p95_by / std_s_by`）与 `MetricGroupWeighted(name, axis, metric, weight)`
（`name` ∈ `FILTER_GROUP_WEIGHTED_FUNCS`：`wsum_by / wavg_by`）：

- 语义：对候选点集按「点的 `axis` 取值（`point.params[axis]`，默认 `point_axis(point, axis)`，可用 `axis_getter` 覆盖）」分区，
  同一组的点用与 `MetricAggregate` / `MetricWeighted` **完全相同**的归约口径（共用 `_reduce_aggregate` / `_weighted_point_value`）
  求一个组值，逐点取值 = 该点所在组的组值（SQL `AVG(x) OVER (PARTITION BY axis)` 式窗口聚合）；候选点集为空时没有任何组，
  分组聚合返回空表、不报错；分组后 `count_by` 数同组内取值不为 `None` 的点数（空组返回 `0.0`），`std_s_by` 在组内只有 1 个数值时报
  `分组聚合 'std_s_by' 的指标 'v' 在轴 'g' = 'A' 这一组里只有 1 个数值，样本标准差至少需要 2 个数值（除以 n - 1）`；
  组内一个数值都没有报 `分组聚合 'avg_by' 的指标 'nil' 在轴 'g' = 'A' 这一组里没有任何数值（共 2 个点）`；
- 构造校验（`MetricGroupAggregate` = 函数名 → 轴名 → 指标输入 → `count_by` 只收指标名；`MetricGroupWeighted` = 函数名 → 轴名 →
  指标输入 → 权重算术操作数 → 权重拒嵌套聚合）：未知函数名 `未知分组聚合函数 'avg'（可选: 'min_by', 'max_by', 'sum_by', 'avg_by',
  'count_by', 'median_by', 'p90_by', 'std_by', 'p50_by', 'p95_by', 'std_s_by'）` / `未知分组加权聚合函数 'wavg'（可选: 'wsum_by',
  'wavg_by'）`；空轴名 `分组轴名必须是非空字符串，得到 ''`；`count_by` 表达式 `分组聚合函数 'count_by' 只接受指标名，不支持表达式
  输入，得到 abs(kills)`；权重嵌套 `分组加权聚合的权重不能再嵌套聚合函数，得到 sum(steps)`；
- 求值：`_group_aggregate_value` / `_group_weighted_value` 按组返回 `{组值: float}` 表（键按首次出现顺序），
  `compute_aggregates(expr, points, *, metric_getter, axis_getter=None)` 对每个不同分组节点求一次并放进 `aggregates[node]`；
  `_arith_value(operand, point, metric_getter, aggregates=None, axis_getter=None)` 先经 `axis_getter` 取该点组值再查表；
  `_eval_node` / `_compare_matches` / `_call_value` 逐层透传 `axis_getter`；`filter_by_metrics(..., axis_getter=None)` 默认
  `point_axis`（读 `point.params[axis]`），报告类的 `filter_grid` 传 `axis_getter=lambda pair, axis: point_axis(pair[1], axis)`；
  权重为负 `分组加权聚合 'wavg_by' 的权重不能为负，得到 -1.0`、`wavg_by` 组内 Σ 权重为 0 `分组加权聚合 'wavg_by' 的权重之和为 0，
  无法求加权平均`；未知轴 `未知分组轴 'nope'（该点有轴: 'g'）`；无 `params` 的点 `点没有分组轴参数（params），无法按轴 'g' 分组（请通过
  axis_getter 指定）`；不可哈希的轴取值 `分组轴 'g' 的取值 ['x'] 不是可哈希的标量，无法分组`；
- 描述 `_describe_arith`：`avg_by(g, kills)`、`avg_by(g, (kills - reclaimed))`、`wavg_by(g, kills, steps)`；
  `_normalize_filter` 拒直接当条件（`聚合节点 avg_by(g, kills) 不能直接作为过滤条件，请用 MetricCompare 比较`）；
  `_contains_aggregate` / `_check_aggregate_input` / `_check_arith_operand` / `_collect_arith_aggregates` / `_collect_aggregates` /
  `_arith_value` / `_describe_arith` / `_normalize_filter` 认两类分组节点；六个结果类模块同样导出 `MetricGroupAggregate` 与
  `MetricGroupWeighted`，三个报告类另导出 `point_axis`；走查 IE ~ II 见 knowledge/04 第 4.41 节。

7.57 闭合 7.56 报告 §6 遗留第 1 条的「通用分组分位 `quantile_by(axis, metric, q)`」：新增 frozen 节点
`MetricGroupQuantile(axis, metric, q)`（`quantile_by(axis, metric, q)`，同组点上求最近秩第 `q` 百分位）：
- 构造校验顺序 = 轴名 → 指标输入 → `q`：空轴名 `分组轴名必须是非空字符串，得到 ''`；`metric` 走 `_check_aggregate_input`
  （非空指标名或 `MetricBinary / MetricCall / MetricNeg` 逐点表达式，不能再嵌聚合，文案与 7.54 ~ 7.56 逐字一致）；
  `q` 必须是 1 ~ 100 的整数（`bool` 不算）报 `分位 q 必须是 1 ~ 100 的整数，得到 0`（与 `MetricQuantile` / `nearest_rank_percentile` 同文案）；
- 语义：`_group_quantile_value` 先经 `_partition_by_axis(points, node.axis, axis_getter)` 保序分区（空候选点集得 `{}` 不报错），
  每组经 `_collect_operand_numbers(node.metric, group_points, metric_getter)` 取数值（指标名跳过 `None`、表达式遇 `None` 报错不跳过，
  `bool` / 非数值 / `NaN` 沿用 7.47 文案），组内一个数值都没有报
  `分组聚合 'quantile_by' 的指标 'nil' 在轴 'g' = 'A' 这一组里没有任何数值（共 2 个点）`（主语沿用 `_aggregate_subject`），否则调用
  `nearest_rank_percentile(numbers, node.q)`（`rank = (q * n + 99) // 100`，取升序后第 `rank - 1` 个 `float`；单数值组恒取该值）；
  `quantile_by(axis, metric, 50 / 90 / 95)` 数值上分别等于 `p50_by / p90_by / p95_by`（节点不相等），`quantile_by(g, kills, 50)` 偶数点取
  下中位数、与 `median_by` 的中间两数平均不同；
- 逐点取值 `_arith_value`：`aggregates[operand]` 是 `{轴取值: 组值}` 表，无上下文 / 有表无 `axis_getter` / 外来点所在组不在表里三条报错
  沿用分组节点前缀（`分组聚合 quantile_by(g, kills, 90) ...`）；
- 描述 `_describe_arith`：`quantile_by(轴, 输入描述, q)`（如 `quantile_by(g, kills, 90)`、`quantile_by(g, (kills - reclaimed), 50)`）；
- 集成：`_contains_aggregate` / `_check_aggregate_input` / `_arith_value` / `_collect_arith_aggregates` / `_collect_aggregates` /
  `compute_aggregates` / `_describe_arith` / `_normalize_filter` 认 `MetricGroupQuantile`；裸节点 / 嵌 `MetricNeg` 报
  `聚合节点 quantile_by(g, kills, 90) 不能直接作为过滤条件，请用 MetricCompare 比较` / `算术节点 -quantile_by(g, kills, 90) ...`；
  六个结果类模块（`cost_benefit` / `lmkd_whatif` / `memcg_cost_benefit` / `memcg_global_cost_benefit` / `memcg_global_whatif` /
  `memcg_whatif`）同样导出 `MetricGroupQuantile`；其余常量 / 节点 / `filter_grid` 一行不改；走查 IJ ~ IN 见 knowledge/04 第 4.42 节。

7.58 闭合 7.57 报告 §6 遗留第 1 条的「按轴分组仍缺 `wmedian_by` / 加权分位」：新增 frozen 节点
`MetricGroupWeightedQuantile(axis, metric, weight, q)`（`wquantile_by(axis, metric, weight, q)`，同组点上以 `weight` 为权重的加权最近秩第 `q` 百分位，`q = 50` 即分组加权中位数）：
- 构造校验顺序 = 轴名 → 指标输入 → 权重 → `q`：空轴名 `分组轴名必须是非空字符串，得到 ''`；`metric` 走 `_check_aggregate_input`
  （非空指标名或 `MetricBinary / MetricCall / MetricNeg` 逐点表达式，不能再嵌聚合，文案与 7.54 ~ 7.57 逐字一致）；`weight` 先走
  `_check_arith_operand`（7.47 文案），再拒递归含聚合（`分组加权分位的权重不能再嵌套聚合函数，得到 sum(steps)`）；`q` 必须是
  1 ~ 100 的整数（`bool` 不算）报 `分位 q 必须是 1 ~ 100 的整数，得到 0`；
- 语义：`_group_weighted_quantile_value` 先经 `_partition_by_axis(points, node.axis, axis_getter)` 保序分区（空候选点集得 `{}` 不报错），
  每组逐点用 `_weighted_point_value` 取值（指标名取值 `None` 整点跳过且不求权重；表达式取值遇 `None` 报错不跳过；`bool` / 非数值 / `NaN`
  沿用 7.47 文案）、`_arith_value(node.weight, point, metric_getter)` 取权重（遇 `None` / `bool` / 非数值 / `NaN` 一律报错），权重 `< 0`
  报 `分组加权分位 'wquantile_by' 的权重不能为负，得到 -1.0`；组内一个有效点都没有报
  `分组聚合 'wquantile_by' 的指标 'nil' 在轴 'g' = 'A' 这一组里没有任何数值（共 2 个点）`（主语沿用 `_aggregate_subject`）；组内
  `Σ 权重 == 0` 报 `分组加权分位 'wquantile_by' 的权重之和为 0，无法求加权分位`；否则把 `(取值, 权重)` 按取值升序稳定排序，
  `target = total * q / 100.0`，按序累加权重，第一个使累计权重 `>= target` 的取值即组值（`float`；零权重点不贡献、单有效点组恒取该值；
  等权正权重时数值与同参数 `quantile_by(axis, metric, q)` / `nearest_rank_percentile` 一致）；
- 逐点取值 `_arith_value`：`aggregates[operand]` 是 `{轴取值: 组值}` 表，无上下文 / 有表无 `axis_getter` / 外来点所在组不在表里三条报错
  沿用分组节点前缀（`分组聚合 wquantile_by(g, kills, steps, 50) ...`）；
- 描述 `_describe_arith`：`wquantile_by(轴, 输入描述, 权重描述, q)`（如 `wquantile_by(g, kills, steps, 50)`、`wquantile_by(g, (kills - reclaimed), (steps * 2), 90)`）；
- 集成：`_check_arith_operand` / `_contains_aggregate` / `_check_aggregate_input` / `_arith_value` / `_collect_arith_aggregates` /
  `_collect_aggregates` / `compute_aggregates` / `_describe_arith` / `_normalize_filter` 认 `MetricGroupWeightedQuantile`；裸节点 / 嵌
  `MetricNeg` 报 `聚合节点 wquantile_by(g, kills, steps, 50) 不能直接作为过滤条件，请用 MetricCompare 比较` /
  `算术节点 -wquantile_by(g, kills, steps, 50) ...`；六个结果类模块（`cost_benefit` / `lmkd_whatif` / `memcg_cost_benefit` /
  `memcg_global_cost_benefit` / `memcg_global_whatif` / `memcg_whatif`）同样导出 `MetricGroupWeightedQuantile`；其余常量 / 节点 /
  `filter_grid` 一行不改；走查 IO ~ IS 见 knowledge/04 第 4.43 节。

7.59 闭合 7.58 报告 §6 遗留第 3 条「算术 / 聚合节点仍缺常量折叠与 `//`」：`FILTER_ARITH_OPS` 追加整除 `//`，并给过滤表达式补
「常量折叠」口径 —— 新增公开纯函数 `fold_constants(node)`（六个结果类模块同样导出），`normalize_filter` 归一时自动折叠：
- `FILTER_ARITH_OPS = ("+", "-", "*", "/", "//", "%", "**")`：`//` 是 Python 向下取整整除（`_binary_value`），结果 `float`
  （`7 // 2 == 3.0`、`-7 // 2 == -4.0`、`7 // -2 == -4.0`、`7.5 // 2.5 == 3.0`），右侧为 0 报 `算术表达式整除的除数不能为 0`；
  未知算术运算符文案的可选列表随之变成七个（示例从 `'//'` 换成 `'^'`）；
- 折叠规则（`_fold_operand` 自底向上，只在**两侧都是数值常量**（`int` / `float`，`bool` 不算）时求值，结果恒为 `float` 且必须有限）：
  `MetricBinary` → `_binary_value`；`MetricCall` → `_call_result`（与 `_call_value` 共用）；`MetricNeg` → `-float(inner)`；
  求值抛 `ValueError` / `OverflowError` / 结果非有限（如 `1 / 0`、`sqrt(-4)`、`clamp(1, 5, 2)`、`1e308 * 10`）时**保持原节点不折叠**，
  让报错仍发生在求值期（`filter_by_metrics` 逐点求值时抛出，文案不变）；
- 聚合类节点的输入 / 权重：`MetricAggregate.metric` / `MetricQuantile.metric` / 四类分组节点的 `metric` 只折叠内部子式，若整个输入
  折成常量（如 `MetricCall("abs", -3)`）则**原样保留**（`_fold_aggregate_input`，聚合输入必须是指标名或表达式）；`MetricWeighted` /
  `MetricGroupWeighted` / `MetricGroupWeightedQuantile` 的 `weight` 是算术操作数，可折成常量（如 `wavg(kills, -(-2))` 权重变 `2.0`）；
- `normalize_filter(where)` 在归一出表达式后调用 `_fold_constants_expr` 折叠整棵树（`MetricCompare` 两侧走 `_fold_operand`，
  `MetricNot` / `MetricAll` / `MetricAny` 递归折叠孩子；未变化时返回**原对象**，保持 `normalize_filter(x) is x` 的旧断言与幂等），
  因此 `describe_filter` / `check_filter_expr` / `filter_by_metrics` / `compute_aggregates` 与六个 `filter_grid` 一行不改即自动折叠：
  `kills > (1 + 2)` 归一成 `kills > 3.0`、`(1 / 2) == 0.5` 描述变 `0.5 == 0.5`、`-(-2.5) > 0` 描述变 `2.5 > 0`、`-0 == 0` 变 `-0.0 == 0`；
- `fold_constants(node)`：数值常量 / `None` / 节点原样进（`MetricWhere` / 语法糖 / 已折叠节点返回原对象），算术操作数与聚合节点走
  `_fold_operand`，其余先 `normalize_filter` 再折叠；幂等；整树折叠成常量时返回 `float`（如 `fold_constants(MetricBinary("+", 1, 2)) == 3.0`）；
- 旧契约：`MetricBinary` / `MetricCall` / `MetricNeg` / 比较 / 归一的其余报错文案不变（仅 `FILTER_ARITH_OPS` 元组与 `未知算术运算符`
  可选列表变化，旧测试随契约同步）；`MetricCompare` 两侧都是常量（如 `3.0 > 1.0`）不折成布尔常量（仍逐点比较）；走查 IT ~ IX 见 knowledge/04 第 4.44 节。

7.60 多轴分组（`g × h × ...`，闭合 7.59 报告 §6 遗留「仍缺多轴分组（`g × h`）」）：
- 四类分组节点（`MetricGroupAggregate` / `MetricGroupQuantile` / `MetricGroupWeightedQuantile` / `MetricGroupWeighted`）的 `axis` 从
  「非空轴名字符串」放宽为「非空轴名字符串 **或轴元组**」：单轴写法 `'g'` 口径逐字不变（键为该轴取值标量）；多轴写法用元组
  `('g', 'h')`（至少 2 个、全部非空字符串、不可重复，顺序有意义），候选点集按 **轴元组顺序** 对各轴调用 `axis_getter` 得到取值元组，
  分区键即该取值元组（`(g, h)` 与 `(h, g)` 是两套不同的组，轴名顺序不同的两个键互不相等）；
- 轴校验 `_check_group_axis(axis)`（四类节点 `__post_init__` 共用；对单轴与非元组的报错文案逐字不变）：非 `str` 且非 `tuple`（含
  `''` / `None` / `5` / `['g']`）仍报 `分组轴名必须是非空字符串，得到 ...`；元组不足 2 个轴名报
  `多轴分组的轴元组至少需要 2 个轴名，得到 ('g',)`（空元组 `()` 同理）；元组里有非字符串或空串报
  `分组轴元组里的每个轴名必须是非空字符串，得到 ''`；元组里有重复轴名报 `分组轴元组里不能有重复的轴名，得到 ('g', 'g')`；
- 分组键 `_point_group_key(point, axis, axis_getter)`：单轴返回 `axis_getter(point, axis)`（标量）；轴元组按轴顺序返回
  `(axis_getter(point, 轴1), axis_getter(point, 轴2), ...)`，并逐轴校验取值可哈希（不可哈希报
  `分组轴 'h' 的取值 ['x'] 不是可哈希的标量，无法分组`，按轴顺序先出现的先报）；`_partition_by_axis` 与 `_arith_value` 共用它，
  因此多轴与单轴共用同一套分区 / 查表 / 报错路径（`_arith_value` 找不到组报
  `分组聚合 avg_by((g, h), kills) 的轴 ('g', 'h') 取值 ('Z', 1) 不在候选点集里`）；组内报错文案的组标签 `_group_label` 原样复用于元组键：
  `轴 ('g', 'h') = ('A', 1) 这一组`；
- 描述 `_describe_group_axis(axis)`：单轴原样 `g`，轴元组写成 `(g, h)`（如 `avg_by((g, h), kills)`、`sum_by((g, h, k), (kills - reclaimed))`、
  `quantile_by((g, h), kills, 90)`、`wquantile_by((g, h), kills, steps, 50)`、`wavg_by((g, h), kills, steps)`）；其余描述 / 归一 /
  常量折叠 / `compute_aggregates` / `filter_by_metrics` / 六个 `filter_grid` 一行不改即受益（`axis` 是节点字段，`fold_constants` 重建节点时原样带过去）；
- 语义：每个组是「轴元组各轴取值组合」相同的候选点子集（`GROUP BY g, h`）；四类分组节点的组值口径逐字不变；全因子网格按全部轴分组时
  每组恰好 1 个点（组值 = 该点自身取值）；`quantile_by` / `wquantile_by` / `p50_by` 等带分位的节点照旧逐组计算；候选点集为空时为 `{}`；
  三个报告类 `filter_grid` 经 `axis_getter=lambda pair, axis: point_axis(pair[1], axis)` 逐轴读 `point.params`，故报告也自动支持多轴；
- 旧契约：四类分组节点的单轴写法、报错文案、`repr`（单轴 `axis='g'`）与 `FILTER_GROUP_*` 常量全部不变；轴元组与单轴节点可在同一表达式里混用；
  走查 IY ~ JC 见 knowledge/04 第 4.45 节。

7.61 含指标名的代数化简（闭合 7.60 报告 §6 遗留第 4 条前半「`fold_constants` 不折含指标名的恒等 / 消去式」）：
- `_fold_operand` 的 `MetricBinary` 分支在「两侧不都是数值常量」时调用 `_simplify_binary(op, left, right)`（12 条规则，只在两侧都已 `_fold_operand` 之后判）：
  - 恒等 7 条（**保留操作数原对象**）：`x + 0 → x`、`0 + x → x`、`x - 0 → x`、`x * 1 → x`、`1 * x → x`、`x / 1 → x`、`x ** 1 → x`
    （`0` / `1` 由 `_is_zero_constant` / `_is_one_constant` 判定：`int` / `float` 且 `float(v) == 0.0` 或 `== 1.0`，`bool` 不算，`-0.0` 算零）；
  - 常量化 4 条（**丢弃操作数**，返回 `float`）：`x - x → 0.0`（两侧节点相等 `left == right`）、`x * 0 → 0.0`、`0 * x → 0.0`、`x ** 0 → 1.0`；
  - 改写 1 条：`0 - x → MetricNeg(x)`（`x` 求值为 `0.0` 时新式求值为 `-0.0`，与 `0.0 == -0.0` 比较等价）；
- 两侧都是数值常量时**常量求值优先**（`0 + 0` / `0 * 0` / `0 ** 0` 仍走 `_binary_value` 得 `float`），常量求值报错或非有限的节点照旧保持不折叠
  （如 `1 // 0`、`1 / 0`、`0 ** -1` 不命中任何化简规则）；
- 有意不做：`x / x`、`0 / x`、`0 // x`、`x // 1`、`x % 1` 不化简（`x` 可能为 0 要保留除零 / 整除报错；`//` / `%` 不是恒等）；`x + 1` / `1 + x` /
  `x - 1` / `x * 2` / `x ** 2` 等非恒等不改写；7.61 时双重取反 `0 - (0 - x)` 得到 `MetricNeg(MetricNeg(x))` 未消去、`MetricNeg` / `MetricCall` 分支未动
  （7.62 已补上，见下一段）；不做公共子表达式消除；`MetricCompare` 两侧常量仍不折成布尔；
- 报错边界：「恒等类」保留 `x`，`x` 的求值期报错照旧（未知指标 / `None` / 除零）；「常量化类」丢弃 `x`，`x` 的求值期报错不再触发
  （如 `kills * 0 >= 0` 折成 `0.0 >= 0` 全点通过，`bogus * 0` 不再报 `未知指标 'bogus'`）；`0 - x → MetricNeg(x)` 仍对 `x` 求值；
  直接传 `MetricBinary` 作条件时 `_normalize_filter` 的合法性校验仍先于折叠（报错文案用原式描述）；
- `normalize_filter(where)` 归一时自动受益：`kills * 1 >= 1` → `MetricCompare("kills", ">=", 1)`、`kills + 0 >= 1` → `kills >= 1`、
  `0 - kills >= 0` → `-kills >= 0`、`kills - kills == 0` → `0.0 == 0`、`kills * 0 >= 1` → `0.0 >= 1`、`kills ** 0 == 1` → `1.0 == 1`、
  `kills ** 1 >= 8` → `kills >= 8`、`steps / 1 < 2` → `steps < 2`、`steps - 0 < 2` → `steps < 2`、`1 * kills >= 8` → `kills >= 8`、`0 + kills >= 1` → `kills >= 1`；
  `normalize_filter(x) is x` 与幂等保持（化简结果再折返回同一对象）；`describe_filter` / 空结果报错文案回显化简后的条件
  （如 `按指标条件 0.0 >= 1 过滤后没有任何点`）；`filter_by_metrics` / `compute_aggregates` / `fold_constants` 与六个 `filter_grid` 一行不改即受益；
- 聚合输入 / 权重边界（`_fold_aggregate_input`）：化简成指标名会被采纳（`MetricAggregate("avg", kills + 0)` → `MetricAggregate("avg", "kills")`、
  `avg_by(g, peak_some * 1)` → `avg_by(g, peak_some)`）；化简成数值常量时整个输入仍原样保留原表达式（`MetricAggregate("avg", kills * 0)` 保持
  `MetricAggregate("avg", MetricBinary("*", "kills", 0))`，求值时逐点乘 0 得 `0.0`）；`weight` 走 `_fold_operand` 可化简（`wavg(kills, steps + 0)` →
  `wavg(kills, steps)`、`wavg(kills, steps * 0)` → `wavg(kills, 0.0)`）；走查 JD ~ JI 见 knowledge/04 第 4.46 节。

7.62 含指标名代数化简（下半：乘除 -1 改写 3 条 + 双重取反消去 + 标量函数幂等 / 同参消去 6 条，闭合 7.61 报告 §6 遗留第 4 条后半）：
- `_is_minus_one_constant(v)`（`_is_numeric_constant` 且 `float(v) == -1.0`，`bool` 不算）与 `_negate_operand(node)`（`node` 是 `MetricNeg` 时返回其
  `operand` 消去双重取反，否则返回 `MetricNeg(node)`）；`_simplify_binary` 规则 12 → 15 条：`0 - x` 改写改走 `_negate_operand`，并新增
  `x * (-1)` / `(-1) * x` / `x / (-1)` → `MetricNeg(x)`（改写仍对 `x` 求值，未知指标 / `None` 报错照旧）；
- `_fold_operand` 的 `MetricNeg` 分支：数值常量取负之后、原样返回之前，内层折完是 `MetricNeg` 时直接返回 `inner.operand`（`MetricNeg(MetricNeg("kills"))`
  → `"kills"`、`-(0 - kills)` → `"kills"`、三层取反 → `MetricNeg("kills")`）；数值双重取反仍先常量折成 `float`（`MetricNeg(MetricNeg(3))` → `3.0`）；
- `_simplify_call(name, args)`（`_fold_operand` 的 `MetricCall` 分支在全部常量求值之后调用，返回 `None` 表示不改写）：一元幂等 4 条
  `abs(abs(x))` / `round(round(x))` / `floor(floor(x))` / `ceil(ceil(x))` → 内层同名调用原对象（`is`）；同参消去 2 条 `min(x, x)` / `max(x, x)` → `args[0]`
  （`==` 相等即可，等值不同对象也消去）；返回的节点仍含实参，实参的求值期报错照旧；全部实参为数值常量仍常量求值优先（`abs(abs(-3))` → `3.0`、`min(2, 2)` → `2.0`）；
- 有意不做（7.62 复核后固化）：`x / x`、`0 / x`、`0 // x`、`x // 1`、`x % 1`、`x % x` 不化简 —— `//` / `%` 在浮点下不是恒等（`2.7 // 1 == 2.0`、
  `2.7 % 1 == 0.7`），`x / x` / `0 / x` / `0 // x` / `x % x` 在 `x == 0` 时是除零报错（折成常量会吞掉报错），`0 % x` 负除数时结果非 0；`x * (-2)`、`(-1) / x`、
  `x ** -1` 不改写；`sqrt(sqrt(x))` / `clamp` 与跨函数改写不做（7.63 补上，见下一段）；`MetricCompare` 两侧常量仍不折成布尔；不做 CSE；
- 归一 / 描述 / 校验：`normalize_filter` / `check_filter_expr` / `fold_constants` / `describe_filter` 与六个 `filter_grid` 一行不改即受益
  （`kills * -1 >= -2` → `-kills >= -2`、`-(-kills) == 2` → `kills == 2`、`min(kills, kills) >= 2` → `kills >= 2`、`abs(abs(kills)) > 3` → `abs(kills) > 3`）；
  顶层直接传算术节点的合法性校验仍先于折叠（`MetricNeg(MetricNeg("kills"))` 仍报 `算术节点 -(-kills) 不能直接作为过滤条件，请用 MetricCompare 比较`）；
  直接构造的 `MetricNeg(MetricNeg("kills"))` 描述仍是 `-(-kills)`；聚合输入化简成 `MetricNeg(...)` / 指标名会被采纳，乘除 `-1` 的权重化简成 `MetricNeg(...)`；
  走查 JJ ~ JO 见 knowledge/04 第 4.47 节。

7.63 含指标名代数化简（第三期：标量函数跨函数改写 + 整数值吸收，闭合 7.62 报告 §6 遗留「跨函数改写（如 `abs(-x) → abs(x)`）不做」）：
- `_simplify_call(name, args)` 6 → 18 条（7.62 的 6 条 + 7.63 新增 12 条），调用时机与不变式不变（实参都已 `_fold_operand`、常量求值优先、无规则返回 `None`、
  改写出的新调用统一经 `_fold_operand` 再归一到不动点，保证 `fold_constants` / `normalize_filter` 幂等与 `is` 稳定）：
  - **整数值吸收 10 条**（7.62 的 4 条一元幂等并入）：`abs(abs(x)) → abs(x)`；`round` / `floor` / `ceil` 的结果都是整数值 `float`，外层再套这三者任意一个都不变 ——
    `round(round(x))` / `round(floor(x))` / `round(ceil(x))` / `floor(round(x))` / `floor(floor(x))` / `floor(ceil(x))` / `ceil(round(x))` / `ceil(floor(x))` / `ceil(ceil(x))`
    → 内层 `MetricCall` 原对象（`is`）；`abs` 不在整数值函数集合里，故 `abs(floor(x))` / `floor(abs(x))` 不吸收；
  - **负号外提 / 偶函数 4 条**：`abs(MetricNeg(x)) → abs(x)`；`round(MetricNeg(x)) → MetricNeg(round(x))`（银行家舍入对称）、`floor(MetricNeg(x)) → MetricNeg(ceil(x))`、
    `ceil(MetricNeg(x)) → MetricNeg(floor(x))`（结果经 `_fold_operand` 归一，如 `round(-floor(x))` → `-floor(x)`）；
  - **同参消去 2 条**（沿用 `min(x, x)` / `max(x, x)` → `args[0]`，先于同负号规则命中）与**同负号改极大 / 极小 2 条**：
    `min(MetricNeg(a), MetricNeg(b)) → MetricNeg(max(a, b))`、`max(MetricNeg(a), MetricNeg(b)) → MetricNeg(min(a, b))`（`a == b` 时 `max(a, a)` 再消去成 `MetricNeg(a)`）；
- 语义：改写仍对实参照旧求值、报错文案与求值顺序不变（`abs(-kills)`、`round(-kills)`、`min(-kills, -steps)` 在 `kills` 为 `None` 的点仍报 `指标 'kills' 在该点为 None，不能用于算术表达式`）；
  数值常量实参仍常量求值优先（`floor(-2.5)` → `-3.0`、`ceil(-2.5)` → `-2.0`、`abs(-3)` → `3.0`、`min(-2, -5)` → `-5.0`）；符号零差异（`round(-0.4)` → `0.0` 与 `-round(0.4)` → `-0.0`）在比较下等价（`-0.0 == 0.0`）；
- 有意不做：`sqrt(-x)` / `clamp(-x, lo, hi)` 不改写（`sqrt(-x)` 对 `x > 0` 是报错）；只有一侧带负号的 `min(-a, b)` / `max(b, -a)` 不改写；`abs(floor(x))` / `floor(abs(x))` 不吸收；
  `sqrt(sqrt(x))` 不改写；`MetricCompare` 两侧常量仍不折成布尔；不做 CSE；
- 归一 / 描述 / 校验：`normalize_filter` / `check_filter_expr` / `fold_constants` / `describe_filter` / `filter_by_metrics` / `compute_aggregates` 与六个 `filter_grid` 一行不改即受益
  （`abs(-kills) >= 8` → `abs(kills) >= 8`、`round(-kills) <= -8` → `-round(kills) <= -8`、`floor(-steps) <= -5` → `-ceil(steps) <= -5`、`ceil(-steps) <= -5` → `-floor(steps) <= -5`、
  `min(-kills, -steps) <= -8` → `-max(kills, steps) <= -8`、`max(-kills, -steps) == -5` → `-min(kills, steps) == -5`、`round(floor(steps)) >= 5` → `floor(steps) >= 5`）；
  顶层直接传算术节点的合法性校验仍先于折叠（`MetricCall("abs", MetricNeg("kills"))` 报 `算术节点 abs(-kills) 不能直接作为过滤条件，请用 MetricCompare 比较`）；
  直接构造未折叠节点的描述不变（`_describe_arith(MetricCall("abs", MetricNeg("kills"))) == "abs(-kills)"`、`min(-kills, -steps)`、`round(floor(kills))` 原样）；
  聚合输入化简成 `MetricCall("abs", ...)` / `MetricNeg(MetricCall(...))` 被采纳，权重同样走 `_fold_operand`；走查 JP ~ JU 见 knowledge/04 第 4.48 节。

7.64 分组聚合结果再聚合（嵌套聚合输入，闭合 7.63 报告 §6 遗留第 1 条前半「分组聚合（含多轴）结果仍不能再聚合」）：
- `_check_aggregate_input(value)` 放宽：四类分组节点（`MetricGroupAggregate` / `MetricGroupQuantile` / `MetricGroupWeightedQuantile` / `MetricGroupWeighted`，
  直接传入或出现在表达式里）**可以**作任何聚合节点（`MetricAggregate` / `MetricQuantile` / `MetricWeighted` / 四类分组节点）的输入，语义是
  「内层分组聚合的逐点值（该点所在组的组值）再被外层聚合」——`avg(avg_by(g, kills))`、`quantile(avg_by((g, h), kills), 50)`、`wavg(avg_by(g, kills), steps)`、
  `avg_by(g, min_by(h, kills))`、`avg_by(g, avg_by((g, h), kills))`、`wquantile_by(g, avg_by((g, h), kills), steps, 50)`、`avg_by(h, abs(avg_by(g, kills)))` 等；
- 仍然拒绝**标量聚合** `MetricAggregate` / `MetricQuantile` / `MetricWeighted`（直接传入或递归出现在输入表达式里，含与分组节点混写如
  `avg(abs(avg_by(g, kills) - avg(kills)))`）：报错文案逐字不变 `聚合函数的输入不能再嵌套聚合函数，得到 ...`（新增助手 `_contains_scalar_aggregate(node)`
  只认这三类，分组节点视为不含标量聚合；`_contains_aggregate` 保持「含任意七类」原义，7.64 起仅剩权重校验使用）；
- 权重仍拒任何聚合（含分组节点）：`wavg(kills, avg_by(g, steps))` 报 `加权聚合的权重不能再嵌套聚合函数，得到 avg_by(g, steps)`、
  `wavg_by(g, kills, avg_by(g, steps))` 报 `分组加权聚合的权重不能再嵌套聚合函数，得到 avg_by(g, steps)`、
  `wquantile_by(g, kills, avg_by(g, steps), 50)` 报 `分组加权分位的权重不能再嵌套聚合函数，得到 avg_by(g, steps)`；
  `count` / `count_by` 仍只收指标名：`count(avg_by(g, kills))` 报 `聚合函数 'count' 只接受指标名，不支持表达式输入，得到 avg_by(g, kills)`、
  `count_by(g, avg_by(g, kills))` 报 `分组聚合函数 'count_by' 只接受指标名，不支持表达式输入，得到 avg_by(g, kills)`（在输入校验之后）；
- 求值（`compute_aggregates` 后序求值）：`_collect_arith_aggregates` 改为**后序**收集 —— 遇到聚合节点先递归它的输入（`metric`，以及带 `weight` 的节点上的
  `weight`（权重构造期已不能含聚合，递归只是兜底））把内层聚合排前面，再追加自己（去重仍按 `not in out`），因此 `compute_aggregates` 计算外层时内层组值表
  已在 `aggregates` 里；求值循环把已求出的 `aggregates` 与 `get_axis` 透传给 `_aggregate_value` / `_quantile_value` / `_weighted_value`（新增
  `aggregates=None, axis_getter=None`）与四类分组求值函数（在 `axis_getter` 之后追加可选 `aggregates=None`，旧位置参数调用不变）；
  `_collect_operand_numbers(value, points, metric_getter, aggregates=None, axis_getter=None)` 与
  `_weighted_point_value(metric, point, metric_getter, aggregates=None, axis_getter=None)` 的逐点表达式分支改把 `aggregates` / `axis_getter` 透传给
  `_arith_value`，内层分组节点经 `_arith_value` 的分组分支按点查组值表（组值恒为 `float`，不跳过任何点）；权重仍按旧式 `_arith_value(weight, point, metric_getter)` 求值；
- 求值报错语义：无 `aggregates` 直接调用 `_aggregate_value` 等求嵌套输入 → 该点内层节点报 `分组聚合 avg_by(g, kills) 需要在候选点集上求值
  （请通过 filter_by_metrics / compute_aggregates 使用）`；空候选点集时内层表为 `{}`、外层（输入为分组节点 / 含分组节点的表达式）没有任何数值报
  `聚合函数 'avg' 的表达式 avg_by(g, kills) 在候选点集里没有任何数值（共 0 个点）`（外层是分组节点时空点集仍返回 `{}` 不报错）；
  `compute_aggregates` 返回字典键序为后序（内层先于外层），同一内层节点被多处引用只收一次；
- 描述 / 归一 / 折叠 / 六个 `filter_grid` 一行不改即受益：`_describe_arith` 递归拼出 `avg(avg_by(g, kills))`、`quantile(avg_by((g, h), kills), 50)`、
  `wavg(avg_by(g, kills), steps)`、`avg_by(g, min_by(h, kills))`、`wquantile_by(g, avg_by((g, h), kills), steps, 50)` 等；`normalize_filter` / `fold_constants`
  仍只折内层输入（`avg(avg_by(g, kills * 1))` → `avg(avg_by(g, kills))`）；顶层直接传外层节点仍报 `聚合节点 avg(avg_by(g, kills)) 不能直接作为过滤条件，请用 MetricCompare 比较`；
  `filter_by_metrics` / 六个 `filter_grid` 一行不改即支持嵌套输入；旧测试中「分组节点作聚合输入被拒」的断言随契约同步更新（标量聚合被拒断言保留）；
  走查 JV ~ KA 见 knowledge/04 第 4.49 节。

7.65 排序键表达式（分组 / 嵌套聚合结果作排序键，闭合 7.64 报告 §6 遗留第 1 条后半与第 8 条前半）：
- 新增公开 API（纯只读函数，`whatif_query` 的 `rank_points` / `top_points` / `rank_points_multi` / `top_points_multi` /
  `top_points_by_group` 与六个结果类的 `top_grid / top_grid_multi / top_grid_by` 共用）：`SORT_KEY_NODE_TYPES`（十类：`MetricBinary` /
  `MetricCall` / `MetricNeg` 与七类聚合节点）、`is_sort_key_node(key)`（类型判定）、`normalize_sort_key(key)`（= `fold_constants(key)`，
  三态：折成指标名 `str` / 折成数值常量 `float` / 折叠后的节点；幂等、未变返回原对象）、`describe_sort_key(key)`（字符串 → `repr`，
  节点 / 常量 → `_describe_arith`）、`sort_key_values(points, key, *, metric_getter, axis_getter=None) -> tuple[float, ...]`；
- `sort_key_values` 口径：字符串 / 折成指标名的节点逐点按算术操作数取值；折成常量的节点 `(常量,) * 点数`；表达式 / 聚合节点先
  `_collect_arith_aggregates`（后序）+ `_compute_aggregate_values` 在**整个候选点集**上求聚合（`axis_getter` 默认 `point_axis`），
  再逐点 `_arith_value` 取节点值（分组节点逐点取所在组组值、外层聚合基准仍是整个候选点集、7.64 嵌套聚合照常）；空点集：纯逐点表达式
  返回 `()`，含聚合节点时标量 / 嵌套聚合报 `... 没有任何数值（共 0 个点）`、分组聚合组表 `{}` 后返回 `()`；
- 小重构：`compute_aggregates` 的求值循环抽成 `_compute_aggregate_values(out, points_tuple, metric_getter, get_axis)`（行为与报错逐字不变；
  `compute_aggregates` 入口仍先 `normalize_filter(expr)`，拒绝直接传算术 / 聚合节点）；
- 有意不做（留 7.65 报告 §6）：排序键跨调用 / 跨键缓存（CSE）、`whatif_query.pareto / score / best_point / marginal / pivot` 的指标侧
  接纳表达式节点、过滤表达式 `MetricCompare` 两侧聚合 / 算术节点结果布尔化、把排序键表达式暴露为 `rows()` 输出列；
  走查 KB ~ KG 见 knowledge/04 第 4.50 节。

7.68 过滤表达式叶子谓词指标位接纳表达式节点（闭合 7.67 报告 §6 遗留第 1 条「`where` 指标侧仍不接纳排序键表达式节点」）：
- `MetricWhere.metric` 与 `MetricBetween.metric` 由「非空 `str`」放宽为「非空 `str` 或 `_is_metric_expr` 十类排序键表达式节点」
  （`MetricBinary` / `MetricCall` / `MetricNeg` / `MetricAggregate` / `MetricQuantile` / `MetricWeighted` / `MetricGroupAggregate` /
  `MetricGroupQuantile` / `MetricGroupWeightedQuantile` / `MetricGroupWeighted`，可任意嵌套；新增私有助手 `_is_metric_expr` /
  `_metric_label` / `_is_triple_metric`）：节点在求值期由 `_predicate_actual` 走 `_arith_value` 逐点求成 `float`（`aggregates` /
  `axis_getter` 透传），再交 `metric_matches` / `sugar_matches` 与阈值比较；`str` 指标名仍走旧口径 `metric_getter(point, metric)`，
  旧文案与校验顺序逐字不变（`MetricWhere("", ">=", 1)` → `指标名必须是非空字符串，得到 ''`、`MetricWhere(5, ">=", 1)` → `... 5`、
  `MetricWhere(b"k", ">=", 1)` → `... b'k'`）；报错文案里的指标名对节点写成 `_describe_arith` 文本（`指标条件 (kills - 1) 的阈值不能是 NaN`、
  `比较运算符 '>=' 需要非 None 阈值（指标 (kills - 1) 得到 None）`、`bool 阈值 True 只支持 == / !=（指标 (kills - 1) 用了 '>='）`、
  `指标 (kills - 1) 的取值 3.0 与阈值 1 无法比较（>=）`、空结果 `按指标条件 (kills + 1) >= 9 过滤后没有任何点（当前网格共 4 个点）`）；
- 字符串语法糖 `MetricContains / MetricStartswith / MetricEndswith / MetricRegex` 的 `metric` 仍只收非空 `str`（`_check_sugar_metric` 不变）；
  `MetricBetween` 的指标位改走 `_check_between_metric`（`str` 非空或 `_is_metric_expr`，否则旧文案 `指标名必须是非空字符串，得到 ...`），
  区间阈值校验顺序与文案不变（4 条报错里的指标名换 `_metric_label`）；`_sugar_node` 的 `between` 分支先校验指标位再校验 value 二元组形态
  （value 非法仍报 `区间语法糖 (metric, 'between', value) 的 value 必须是 (下界, 上界) 二元组，得到 5`），其它 op 仍先 `_check_sugar_metric`；
- 三元组 / 映射写法首元素（`_is_triple_metric`）同步放宽：`_from_triple` / `_is_condition_item` / `_is_filter_item` / `normalize_where` /
  `_filter_from_triple` / `_normalize_filter` 六处 `isinstance(x, str)` → `_is_triple_metric(x)`，`(node, ">=", 2)`、
  `{"metric": node, "op": "between", "value": [0, 2]}`、`[node, ">=", 2]` 与节点写法归一成同一棵树；`normalize_where` 仍只收平铺的 `MetricWhere`
  （布尔组合 / 语法糖节点不走它），非节点非字符串的非法首元素仍报旧文案 `指标条件元组必须是 (metric, op, value) 三元组，得到 ...`；
- `describe_where` / `_describe_node` 的指标名用 `_describe_arith(metric)`（`str` 原样返回，输出不变；节点得 `(kills - 1) >= 2`、
  `avg_by(g, kills) between [-1, 1]`）；
- `_collect_aggregates` 对 `MetricWhere` / `MetricBetween` 的指标位调 `_collect_arith_aggregates(node.metric, out)`（`str` 为 no-op，节点含聚合时后序收集）；
  求值 `_eval_node` 的 `MetricWhere` / `_is_sugar_node` 两个分支改用 `_predicate_actual`（`str` → `metric_getter(point, metric)`，节点 → `_arith_value(...)`）；
- 常量折叠：`_fold_constants_expr` 的 `MetricWhere` / `MetricBetween` 两分支各对指标位调 `_fold_metric_slot(metric)`（`str` 原样；否则 `_fold_operand(metric)`，
  折成 `str` 或 `_is_metric_expr` 节点才采纳：`kills * 1` → `"kills"`、`-(-kills)` → `"kills"`、`avg(kills * 1)` → `avg(kills)`；折成数值常量如
  `kills - kills` → `0.0` 时保持原节点不折 —— 谓词指标位不接受裸数值常量，求值期仍逐点得同一常量）；其它语法糖与 `MetricCompare` 行为不变；
- 六个 `filter_grid` 一行不改即受益；`MetricWhere(node, "==", None)` 求值期得 `False`（`!= None` 得 `True`），节点含聚合但无 `aggregates` 上下文时
  按 `_arith_value` 旧文案报错（`聚合函数 avg(kills) 需要在候选点集上求值（请通过 filter_by_metrics / compute_aggregates 使用）`）；走查 KT ~ KW 见 knowledge/04 第 4.53 节。

7.70 四个字符串语法糖节点指标位接纳表达式节点（闭合 7.68 / 7.69 报告 §6 遗留「字符串语法糖 `MetricContains / MetricStartswith / MetricEndswith / MetricRegex` 的指标位仍只收非空 `str`」）：
- `_check_sugar_metric` 由「只收非空 `str`」改为「非空 `str` 或 `_is_metric_expr` 十类排序键表达式节点」，`_check_between_metric` 改为直接委托它
  （五个语法糖指标位同一口径）；`MetricContains / MetricStartswith / MetricEndswith / MetricRegex` 的 `metric: str` → `Any`；
  非法值仍报旧文案 `指标名必须是非空字符串，得到 ...`（`''` / `b'k'` / `5` / `None` / `MetricCompare(...)` 逐字不变），`text` / `pattern` 校验顺序与文案不变；
- 三元组 `(node, "contains", "x")` / 映射 `{"metric": node, "op": "regex", "value": "^k"}` 经 `_is_triple_metric` 与 `_sugar_node` 自动转成对应节点
  （`_is_triple_metric` / `_filter_from_triple` / `_filter_from_mapping` 一行不改）；
- 常量折叠：`_fold_constants_expr` 四个字符串语法糖分支各调 `_fold_metric_slot(expr.metric)`，变了才重建（`MetricContains(m, text)` /
  `MetricStartswith(m, text)` / `MetricEndswith(m, text)` / `MetricRegex(m, pattern)`），未变返回原对象 `is`；`MetricBinary("+", "name", 0)` /
  `MetricNeg(MetricNeg("name"))` 折成 `"name"`（走 `str` 指标名旧求值口径），折成数值常量（`kills - kills` → `0.0`）保持原节点不折；
- 聚合收集：`_collect_aggregates` 的 `(MetricWhere, MetricBetween)` 分支改为 `isinstance(node, MetricWhere) or _is_sugar_node(node)`，
  四个字符串语法糖指标位里的聚合节点按后序收集（`str` 为 no-op）；
- 描述：`_describe_node` 四个字符串语法糖分支的 `{node.metric}` 改为 `{_describe_arith(node.metric)}`（`str` 原样返回，旧输出逐字一致；
  节点得 `(kills + 1) contains 'x'`、`-kills endswith 'x'`、`abs(kills) regex '^k'`）；
- 求值：`_predicate_actual` / `sugar_matches` 一行不改 —— 表达式指标位经 `_arith_value` 求成 `float` 后走 `sugar_matches` 非字符串报错分支，
  文案里的指标名走 `_metric_label`（`指标 (kills + 1) 的取值 2.0 不是字符串，不能用 contains`）；`str` 指标位口径与旧文案不变；
- 六个 `filter_grid` 一行不改即受益；`normalize_where` 的平铺契约不变（不接受语法糖）。走查 LC ~ LG 见 knowledge/04 第 4.55 节。
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

FILTER_OPS = ("==", "!=", "<", "<=", ">", ">=")
"""`MetricWhere.op` 支持的 6 个比较运算符（顺序即报错提示里的可选列表）。"""

FILTER_SUGAR_OPS = ("between", "contains", "startswith", "endswith", "regex")
"""7.45：过滤表达式的语法糖运算符（闭区间 `between`、字符串 `contains / startswith / endswith`、正则 `regex`）；`FILTER_OPS` 的 6 个比较运算符不变。"""

FILTER_LOGIC_KEYS = ("all", "any", "not")
"""7.43：布尔组合条件的映射写法关键字（`{"all": [...]}` AND / `{"any": [...]}` OR / `{"not": <条件>}` NOT）。"""

FILTER_ARITH_OPS = ("+", "-", "*", "/", "//", "%", "**")
"""7.47：过滤表达式算术子表达式的运算符（加 / 减 / 乘 / 除），用于 `MetricBinary` 与 `MetricCompare` 的数值操作数树；7.50 追加取模 `%` 与幂 `**`，7.59 追加整除 `//`（顺序即报错可选列表）。"""

FILTER_FUNC_ARITY = {
    "abs": 1,
    "round": 1,
    "floor": 1,
    "ceil": 1,
    "sqrt": 1,
    "min": 2,
    "max": 2,
    "clamp": 3,
}
"""7.48：过滤表达式算术子表达式的标量函数（函数名 → 参数个数），用于 `MetricCall`。"""

FILTER_FUNC_NAMES = tuple(FILTER_FUNC_ARITY)
"""7.48：标量函数名（按 `FILTER_FUNC_ARITY` 定义顺序，报错可选列表用）。"""

FILTER_AGG_FUNCS = ("min", "max", "sum", "avg", "count", "median", "p90", "std", "p50", "p95", "std_s")
"""7.49：过滤表达式跨点聚合子表达式的聚合函数（顺序即报错可选列表），用于 `MetricAggregate`；7.51 追加 `median`（中位数）/ `p90`（90 分位，最近秩）/ `std`（总体标准差）；7.52 追加 `p50`（50 分位，下中位数）/ `p95`（95 分位）/ `std_s`（样本标准差，除以 n − 1）。"""

_AGG_PERCENTILES: Dict[str, int] = {"p50": 50, "p90": 90, "p95": 95}
"""7.52：最近秩整数分位聚合函数名 → 分位 q（1 ~ 100 的整数），统一由 `nearest_rank_percentile` 求值。"""

FILTER_WEIGHTED_FUNCS = ("wsum", "wavg")
"""7.55：过滤表达式跨点加权聚合子表达式的函数名（顺序即报错可选列表），用于 `MetricWeighted`：`wsum` = Σ(取值 × 权重)、`wavg` = Σ(取值 × 权重) / Σ 权重。"""

FILTER_GROUP_AGG_FUNCS = (
    "min_by",
    "max_by",
    "sum_by",
    "avg_by",
    "count_by",
    "median_by",
    "p90_by",
    "std_by",
    "p50_by",
    "p95_by",
    "std_s_by",
)
"""7.56：过滤表达式按轴分组聚合子表达式的函数名（顺序同 `FILTER_AGG_FUNCS`，报错可选列表用），用于 `MetricGroupAggregate`：`avg_by(axis, metric)` = 候选点集里与当前点 `axis` 取值相同的那一组点上求 `avg(metric)`。"""

FILTER_GROUP_WEIGHTED_FUNCS = ("wsum_by", "wavg_by")
"""7.56：过滤表达式按轴分组加权聚合子表达式的函数名（顺序同 `FILTER_WEIGHTED_FUNCS`），用于 `MetricGroupWeighted`：`wavg_by(axis, metric, weight)` = 同组点上求 `wavg(metric, weight)`。"""

FILTER_MAX_DEPTH = 32
"""7.43：原始写法（映射 / 序列）的逻辑嵌套层数上限，超过报 `指标条件嵌套超过最大深度 32`。"""

_EQUALITY_OPS = ("==", "!=")
_MAPPING_KEYS = frozenset({"metric", "op", "value"})
_LOGIC_KEYS = frozenset(FILTER_LOGIC_KEYS)
_SUGAR_OPS = frozenset(FILTER_SUGAR_OPS)


def _unsupported_where(item: Any) -> str:
    return (
        f"指标条件 {item!r} 不支持（支持 MetricWhere(metric, op, value)、三元组 "
        "(metric, op, value) 或 {\"metric\", \"op\", \"value\"} 映射）"
    )


def _is_metric_expr(metric: Any) -> bool:
    """7.68 / 7.70：`MetricWhere` / `MetricBetween` 与四个字符串语法糖节点的指标位是否接纳该值为表达式节点 —— 十类排序键表达式节点（`SORT_KEY_NODE_TYPES`：
    `MetricBinary` / `MetricCall` / `MetricNeg` / `MetricAggregate` / `MetricQuantile` / `MetricWeighted` / `MetricGroupAggregate` /
    `MetricGroupQuantile` / `MetricGroupWeightedQuantile` / `MetricGroupWeighted`，可任意嵌套）。`str` / `None` / 数值 / `bool` /
    过滤表达式节点（`MetricCompare` / `MetricBetween` / `MetricAll` 等）一律 `False`。"""
    return isinstance(
        metric,
        (
            MetricBinary,
            MetricCall,
            MetricNeg,
            MetricAggregate,
            MetricQuantile,
            MetricWeighted,
            MetricGroupAggregate,
            MetricGroupQuantile,
            MetricGroupWeightedQuantile,
            MetricGroupWeighted,
        ),
    )


def _metric_label(metric: Any) -> str:
    """7.68：谓词指标位在报错文案里的文本 —— 字符串指标名用 `repr`（`'kills'`，与 7.41 ~ 7.67 旧文案逐字一致）；
    其余用 `_describe_arith`（节点得 `(kills - avg_by(g, kills))`、`avg_by(g, kills)`；非法非字符串值得 `repr`，如 `5`、`b'k'`）。"""
    if isinstance(metric, str):
        return repr(metric)
    return _describe_arith(metric)


def _is_triple_metric(value: Any) -> bool:
    """7.68：三元组 / 等长 list 的首元素（指标位）是否让整个序列按 `(metric, op, value)` 三元组解读 ——
    任意 `str`（含空串，留给 `MetricWhere` 报旧文案 `指标名必须是非空字符串，得到 ''`）或表达式节点（`_is_metric_expr`）。"""
    return isinstance(value, str) or _is_metric_expr(value)


@dataclass(frozen=True)
class MetricWhere:
    """单条派生指标谓词（7.41）：`metric <op> value`。

    - `metric`：非空字符串（指标名是否存在于网格 / 报告由 `metric_getter` 判定）；7.68 起还可传排序键表达式节点（`_is_metric_expr` 十类，
      可任意嵌套，如 `kills - avg_by(g, kills)`、`avg_by(g, kills)`、`-kills`、`kills * 2`），求值期按 `_arith_value` 逐点求成 `float` 再与阈值比较
      （`aggregates` / `axis_getter` 透传）；非法值仍报 `指标名必须是非空字符串，得到 ...`（`""` / `b"k"` / `5` / `MetricCompare(...)` 等逐字不变）；
    - `op` ∈ `FILTER_OPS`；
    - `value`：阈值；`None` 只允许配 `==` / `!=`（配大小比较报
      `比较运算符 '>=' 需要非 None 阈值（指标 '...' 得到 None）`）；`bool` 只允许配 `==` / `!=`
      （配大小比较报 `bool 阈值 True 只支持 == / !=（指标 '...' 用了 '>='）`）；`NaN` 阈值直接拒绝
      （`指标条件 '...' 的阈值不能是 NaN`）。
    """

    metric: Any
    op: str
    value: Any

    def __post_init__(self) -> None:
        if isinstance(self.metric, str):
            if not self.metric:
                raise ValueError(f"指标名必须是非空字符串，得到 {self.metric!r}")
        elif not _is_metric_expr(self.metric):
            raise ValueError(f"指标名必须是非空字符串，得到 {self.metric!r}")
        if self.op not in FILTER_OPS:
            raise ValueError(
                "未知比较运算符 "
                f"{self.op!r}（可选: {', '.join(repr(op) for op in FILTER_OPS)}）"
            )
        if isinstance(self.value, float) and math.isnan(self.value):
            raise ValueError(f"指标条件 {_metric_label(self.metric)} 的阈值不能是 NaN")
        if self.value is None and self.op not in _EQUALITY_OPS:
            raise ValueError(
                f"比较运算符 {self.op!r} 需要非 None 阈值（指标 {_metric_label(self.metric)} 得到 None）"
            )
        if isinstance(self.value, bool) and self.op not in _EQUALITY_OPS:
            raise ValueError(
                f"bool 阈值 {self.value!r} 只支持 == / !=（指标 {_metric_label(self.metric)} 用了 {self.op!r}）"
            )


def _from_mapping(item: Mapping[str, Any]) -> MetricWhere:
    keys = set(item.keys())
    if keys != _MAPPING_KEYS:
        raise ValueError(
            "指标条件映射需要且只包含 metric / op / value 三个键，得到 "
            f"{sorted(str(k) for k in keys)!r}"
        )
    return MetricWhere(item["metric"], item["op"], item["value"])


def _from_triple(item: Any) -> MetricWhere:
    if not isinstance(item, (tuple, list)) or len(item) != 3 or not _is_triple_metric(item[0]):
        raise ValueError(f"指标条件元组必须是 (metric, op, value) 三元组，得到 {item!r}")
    return MetricWhere(item[0], item[1], item[2])


def _where_item(item: Any) -> MetricWhere:
    if isinstance(item, MetricWhere):
        return item
    if isinstance(item, Mapping):
        return _from_mapping(item)
    if isinstance(item, (tuple, list)):
        return _from_triple(item)
    raise ValueError(_unsupported_where(item))


def _is_condition_item(item: Any) -> bool:
    if isinstance(item, (MetricWhere, Mapping)):
        return True
    return isinstance(item, (tuple, list)) and len(item) == 3 and _is_triple_metric(item[0])


def _is_filter_item(item: Any) -> bool:
    """7.43：`item` 能否作为过滤表达式序列里的一个元素（叶子 / 节点 / 逻辑映射 / 三元组）；7.45 起五个语法糖节点也算；7.47 起 `MetricCompare` 也算。"""
    if isinstance(item, (MetricWhere, MetricCompare, MetricNot, MetricAll, MetricAny, Mapping)):
        return True
    if _is_sugar_node(item):
        return True
    return isinstance(item, (tuple, list)) and len(item) == 3 and _is_triple_metric(item[0])


def normalize_where(where: Any) -> Tuple[MetricWhere, ...]:
    """把多种写法的指标条件统一成 `MetricWhere` 元组（7.41，幂等）。

    接受：`None`（→ `()`）、`MetricWhere`、映射 `{"metric","op","value"}`（键必须恰好 3 个）、三元组
    `(metric, op, value)`（或等长 list）、以上元素的任意可迭代序列（多条之间 AND，保序）。字符串 / bytes /
    int 等单值报 `指标条件 ... 不支持（支持 MetricWhere(metric, op, value)、三元组 (metric, op, value) 或
    {"metric", "op", "value"} 映射）`；元组长度不对或首元素不是字符串 / 表达式节点（7.68）报
    `指标条件元组必须是 (metric, op, value) 三元组，得到 ...`；映射缺键 / 多键报
    `指标条件映射需要且只包含 metric / op / value 三个键，得到 [...]`。

    7.43 起本函数仍只接受平铺的 `MetricWhere` 条件（布尔组合请用 `normalize_filter`）。
    """
    if where is None:
        return ()
    if isinstance(where, MetricWhere):
        return (where,)
    if isinstance(where, Mapping):
        return (_from_mapping(where),)
    if isinstance(where, (str, bytes)):
        raise ValueError(_unsupported_where(where))
    if isinstance(where, (tuple, list)):
        if not where:
            return ()
        if len(where) == 3 and _is_triple_metric(where[0]):
            return (_from_triple(where),)
        if any(_is_condition_item(item) for item in where):
            return tuple(_where_item(item) for item in where)
        raise ValueError(f"指标条件元组必须是 (metric, op, value) 三元组，得到 {where!r}")
    if isinstance(where, Iterable):
        return tuple(_where_item(item) for item in where)
    raise ValueError(_unsupported_where(where))


def describe_where(conditions: Sequence[MetricWhere]) -> str:
    """把条件序列格式化成报错文案里的 `m op v 且 ...`（空序列 → `（空）`）。"""
    if not conditions:
        return "（空）"
    return " 且 ".join(f"{_describe_arith(cond.metric)} {cond.op} {cond.value!r}" for cond in conditions)


FILTER_GRID_NO_CONDITIONS = "filter_grid 至少需要一个指标条件（where）"
"""7.42：`check_filter_where` / `check_filter_expr` 对空 `where` 的统一报错文案（六个 filter_grid 共用）。"""


def check_filter_where(where: Any) -> Tuple[MetricWhere, ...]:
    """`filter_grid` 的 `where` 入口校验（7.42，只接受平铺指标条件；7.43 起 `filter_grid` 改用 `check_filter_expr`）。

    `normalize_where(where)` 归一后为空（`None` / `[]` / `()` / `set()` / 空迭代器）→
    `ValueError("filter_grid 至少需要一个指标条件（where）")`；否则返回归一后的 `MetricWhere` 元组。
    单条条件的格式 / 运算符合法性仍由 `normalize_where` / `MetricWhere` 给出。
    """
    conditions = normalize_where(where)
    if not conditions:
        raise ValueError(FILTER_GRID_NO_CONDITIONS)
    return conditions


def metric_matches(actual: Any, cond: MetricWhere) -> bool:
    """判断单个指标取值 `actual` 是否满足谓词 `cond`（7.41）。

    - `actual is None`：只认 `==` / `!=`（`==` → `cond.value is None`、`!=` → `cond.value is not None`）；
      大小比较报 `指标 '...' 在该点为 None，只支持 == / !=，不能用 '>='`；
    - `cond.value is None`（`actual` 非 None）：`==` → False、`!=` → True（构造期已禁止 None 配大小比较）；
    - `bool` 与 `bool`：只认 `==` / `!=`；一侧 bool 一侧非 bool 报
      `指标 '...' 的取值 True 是 bool，不能与 1 比较` / `指标 '...' 的阈值 True 是 bool，但取值 2 不是 bool`；
    - 其余：按 `cond.op` 比较；类型不可比较（`TypeError`，如 int 与 str 比大小）包成
      `指标 '...' 的取值 5 与阈值 'a' 无法比较（>=）`。`NaN` 取值按 Python 语义（只有 `!=` 为 True）。

    7.68：`cond.metric` 可以是表达式节点（`actual` 由 `_predicate_actual` 经 `_arith_value` 求成 `float`）；文案里的指标名统一走
    `_metric_label`（字符串仍是 `repr`，与旧文案逐字一致）。
    """
    if actual is None:
        if cond.op in _EQUALITY_OPS:
            return (actual == cond.value) if cond.op == "==" else (actual != cond.value)
        raise ValueError(
            f"指标 {_metric_label(cond.metric)} 在该点为 None，只支持 == / !=，不能用 {cond.op!r}"
        )
    if cond.value is None:
        return cond.op == "!="
    if isinstance(actual, bool) or isinstance(cond.value, bool):
        if not (isinstance(actual, bool) and isinstance(cond.value, bool)):
            if isinstance(actual, bool):
                raise ValueError(
                    f"指标 {_metric_label(cond.metric)} 的取值 {actual!r} 是 bool，不能与 {cond.value!r} 比较"
                )
            raise ValueError(
                f"指标 {_metric_label(cond.metric)} 的阈值 {cond.value!r} 是 bool，但取值 {actual!r} 不是 bool"
            )
        return (actual == cond.value) if cond.op == "==" else (actual != cond.value)
    try:
        if cond.op == "==":
            return actual == cond.value
        if cond.op == "!=":
            return actual != cond.value
        if cond.op == "<":
            return actual < cond.value
        if cond.op == "<=":
            return actual <= cond.value
        if cond.op == ">":
            return actual > cond.value
        return actual >= cond.value
    except TypeError:
        raise ValueError(
            f"指标 {_metric_label(cond.metric)} 的取值 {actual!r} 与阈值 {cond.value!r} 无法比较（{cond.op}）"
        ) from None


# ---------------------------------------------------------------------------
# 7.43：布尔组合表达式节点（MetricNot / MetricAll / MetricAny）与归一化
# ---------------------------------------------------------------------------


def _normalize_children(keyword: str, raw: Any) -> Tuple[Any, ...]:
    """把 `MetricAll` / `MetricAny` 的孩子序列归一成节点元组（展平同类型嵌套、不能为空）。"""
    if isinstance(raw, (str, bytes, Mapping)) or not isinstance(raw, Iterable):
        raise ValueError(f"逻辑条件 {keyword} 需要子条件序列，得到 {raw!r}")
    items = list(raw)
    if not items:
        raise ValueError(f"逻辑条件 {keyword} 至少需要一个子条件")
    out: List[Any] = []
    for item in items:
        node = normalize_filter(item)
        if node is None:
            raise ValueError(f"逻辑条件 {keyword} 的子条件不能为空，得到 {item!r}")
        if keyword == "all" and isinstance(node, MetricAll):
            out.extend(node.children)
        elif keyword == "any" and isinstance(node, MetricAny):
            out.extend(node.children)
        else:
            out.append(node)
    return tuple(out)


@dataclass(frozen=True)
class MetricNot:
    """布尔取反节点（7.43）：`非(child)`。

    `child` 可以是 `MetricWhere` / `MetricNot` / `MetricAll` / `MetricAny`，或任何 `normalize_filter` 接受的
    原始写法；构造期归一化。`None` / 空序列报 `逻辑条件 not 需要一个子条件，得到 ...`。
    `MetricNot(MetricNot(x))` 构造后仍是两层节点，经 `normalize_filter` / `filter_by_metrics`（以及六个
    `filter_grid`）会消去双重取反得到 `x`；奇数层则得到 `MetricNot(x)`。
    """

    child: Any

    def __post_init__(self) -> None:
        node = normalize_filter(self.child)
        if node is None:
            raise ValueError(f"逻辑条件 not 需要一个子条件，得到 {self.child!r}")
        object.__setattr__(self, "child", node)


def _normalize_not(node: MetricNot) -> Any:
    """消去 `MetricNot` 的偶数层嵌套（`非(非(x))` → `x`），奇数层保留一层 `MetricNot`。"""
    depth = 0
    cur: Any = node
    while isinstance(cur, MetricNot):
        depth += 1
        cur = cur.child
    cur = normalize_filter(cur)
    if depth % 2 == 0:
        return cur
    return MetricNot(cur)


@dataclass(frozen=True)
class MetricAll:
    """布尔合取节点（7.43）：全部孩子为真。

    `children` 必须是非空的子条件序列（不能是 str / bytes / 映射）；孩子构造期归一化，嵌套的 `MetricAll`
    被展平。`MetricAll(())` 报 `逻辑条件 all 至少需要一个子条件`；非序列报
    `逻辑条件 all 需要子条件序列，得到 ...`；孩子为空（`None` / 空序列）报 `逻辑条件 all 的子条件不能为空，得到 ...`。
    """

    children: Tuple[Any, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "children", _normalize_children("all", self.children))


@dataclass(frozen=True)
class MetricAny:
    """布尔析取节点（7.43）：任一孩子为真（校验与展平规则同 `MetricAll`，关键字为 `any`）。"""

    children: Tuple[Any, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "children", _normalize_children("any", self.children))


# ---------------------------------------------------------------------------
# 7.45：过滤表达式语法糖节点（区间 between / 字符串 contains·startswith·endswith / 正则 regex）
# ---------------------------------------------------------------------------


def _check_sugar_metric(metric: Any) -> None:
    """7.45 / 7.70：五个语法糖节点（`MetricBetween` 与四个字符串语法糖 `MetricContains` / `MetricStartswith` /
    `MetricEndswith` / `MetricRegex`）的指标位校验 —— 非空 `str` 或表达式节点（`_is_metric_expr` 十类排序键表达式节点，
    可任意嵌套）；其它值报旧文案 `指标名必须是非空字符串，得到 ...`（`''` / `b'k'` / `5` / `None` / `MetricCompare(...)`
    等逐字不变）。7.68 只放宽了 `MetricBetween`，7.70 起四个字符串语法糖与它同一口径。"""
    if isinstance(metric, str):
        if not metric:
            raise ValueError(f"指标名必须是非空字符串，得到 {metric!r}")
        return
    if not _is_metric_expr(metric):
        raise ValueError(f"指标名必须是非空字符串，得到 {metric!r}")


def _check_between_metric(metric: Any) -> None:
    """7.68：`MetricBetween` / `between` 语法糖的指标位校验（7.70 起直接委托 `_check_sugar_metric`：非空 `str` 或表达式节点，
    其它报旧文案 `指标名必须是非空字符串，得到 ...`）。"""
    _check_sugar_metric(metric)


def _check_sugar_text(text: Any, op: str) -> None:
    if not isinstance(text, str) or not text:
        raise ValueError(
            f"语法糖条件 {op!r} 的文本必须是非空字符串，得到 {text!r}"
        )


@dataclass(frozen=True)
class MetricBetween:
    """区间语法糖节点（7.45）：`low <= 指标 <= high`（闭区间，`low` / `high` 可为 `None` 表示该侧不设界）。

    - `metric` 非空字符串，或 7.68 起的排序键表达式节点（`_is_metric_expr` 十类，可任意嵌套；报错文案里的指标名走 `_metric_label`）；`low` / `high` 必须是数值或 `None`（`bool` 不算数值）、不能是 `NaN`，且至少给出一端
      （`(None, None)` 报 `区间条件至少需要下界或上界之一（指标 '...' 得到 (None, None)）`）；
      `low > high` 报 `区间条件 '...' 的下界 5 不能大于上界 3`（相等允许，退化成单点区间）；
    - 求值见 `sugar_matches`：取值 `None` → `False`（不报错）、`NaN` → `False`、`bool` / 非数值报错、区间内（含端点）
      → `True`；三元组 / 映射写法 `(metric, "between", (low, high))`。
    """

    metric: Any
    low: Optional[float]
    high: Optional[float]

    def __post_init__(self) -> None:
        _check_between_metric(self.metric)
        for bound in (self.low, self.high):
            if bound is None:
                continue
            if isinstance(bound, bool) or not isinstance(bound, (int, float)):
                raise ValueError(
                    f"指标条件 {_metric_label(self.metric)} 的区间阈值必须是数值或 None，得到 {bound!r}"
                )
            if math.isnan(bound):
                raise ValueError(f"指标条件 {_metric_label(self.metric)} 的区间阈值不能是 NaN")
        if self.low is None and self.high is None:
            raise ValueError(
                f"区间条件至少需要下界或上界之一（指标 {_metric_label(self.metric)} 得到 (None, None)）"
            )
        if self.low is not None and self.high is not None and self.low > self.high:
            raise ValueError(
                f"区间条件 {_metric_label(self.metric)} 的下界 {self.low!r} 不能大于上界 {self.high!r}"
            )


@dataclass(frozen=True)
class MetricContains:
    """字符串包含语法糖节点（7.45）：指标取值为 `str` 且包含子串 `text`（区分大小写）。

    `metric`：非空 `str` 指标名，或 7.70 起的排序键表达式节点（`_is_metric_expr` 十类，可任意嵌套；节点求值期经
    `_predicate_actual` → `_arith_value` 得 `float`，交 `sugar_matches` 按非字符串报错，报错文案里的指标名走 `_metric_label`）；
    `text` 必须是非空 `str`（否则报 `语法糖条件 'contains' 的文本必须是非空字符串，得到 ...`）；
    求值见 `sugar_matches`：`None` → `False`、非字符串报错。
    """

    metric: Any
    text: str

    def __post_init__(self) -> None:
        _check_sugar_metric(self.metric)
        _check_sugar_text(self.text, "contains")


@dataclass(frozen=True)
class MetricStartswith:
    """字符串前缀语法糖节点（7.45）：指标取值为 `str` 且以 `text` 开头（区分大小写，校验同 `MetricContains`，7.70 起指标位也接纳排序键表达式节点）。"""

    metric: Any
    text: str

    def __post_init__(self) -> None:
        _check_sugar_metric(self.metric)
        _check_sugar_text(self.text, "startswith")


@dataclass(frozen=True)
class MetricEndswith:
    """字符串后缀语法糖节点（7.45）：指标取值为 `str` 且以 `text` 结尾（区分大小写，校验同 `MetricContains`，7.70 起指标位也接纳排序键表达式节点）。"""

    metric: Any
    text: str

    def __post_init__(self) -> None:
        _check_sugar_metric(self.metric)
        _check_sugar_text(self.text, "endswith")


@dataclass(frozen=True)
class MetricRegex:
    """正则匹配语法糖节点（7.45）：指标取值为 `str` 且 `re.search(pattern, 取值)` 命中（区分大小写，支持 `(?i)` 等内联标志）。

    `pattern` 必须是非空 `str`（报 `语法糖条件 'regex' 的模式必须是非空字符串，得到 ...`），构造期 `re.compile`
    （非法模式报 `语法糖条件 'regex' 的模式 '[' 无法编译: ...`）；编译结果缓存在非字段属性 `_compiled`
    （`eq` / `hash` 只看 `metric` 与 `pattern`）。求值见 `sugar_matches`：`None` → `False`、非字符串报错。
    7.70 起 `metric` 也接纳排序键表达式节点（同 `MetricContains`）。
    """

    metric: Any
    pattern: str

    def __post_init__(self) -> None:
        _check_sugar_metric(self.metric)
        if not isinstance(self.pattern, str) or not self.pattern:
            raise ValueError(
                f"语法糖条件 'regex' 的模式必须是非空字符串，得到 {self.pattern!r}"
            )
        try:
            compiled = re.compile(self.pattern)
        except re.error as exc:
            raise ValueError(
                f"语法糖条件 'regex' 的模式 {self.pattern!r} 无法编译: {exc}"
            ) from None
        object.__setattr__(self, "_compiled", compiled)


def _is_sugar_node(node: Any) -> bool:
    """7.45：是否为语法糖节点（`MetricBetween` / `MetricContains` / `MetricStartswith` / `MetricEndswith` / `MetricRegex`）。"""
    return isinstance(
        node,
        (MetricBetween, MetricContains, MetricStartswith, MetricEndswith, MetricRegex),
    )


def _sugar_node(metric: Any, op: str, value: Any) -> Any:
    """按语法糖运算符 `op` 构造节点（三元组 / 映射写法的公共入口，7.45）。

    `between` 的 `value` 必须是 `(下界, 上界)` 二元组（tuple / list，长度 2，不能是 str / bytes），否则报
    `区间语法糖 (metric, 'between', value) 的 value 必须是 (下界, 上界) 二元组，得到 ...`；
    7.68：`between` 的指标位走 `_check_between_metric`（`str` 非空或表达式节点，先于 value 形态校验）；其余 op 仍先 `_check_sugar_metric`。
    7.70 起 `_check_sugar_metric` 与 `_check_between_metric` 同口径（非空 `str` 或表达式节点），五个 op 的指标位全部接纳排序键表达式节点。
    未知 `op` 报 `未知的语法糖运算符 ...（可选: ...）`（正常不可达，调用方已判 `op in _SUGAR_OPS`）。
    """
    if op == "between":
        _check_between_metric(metric)
        if (
            isinstance(value, (str, bytes))
            or not isinstance(value, (tuple, list))
            or len(value) != 2
        ):
            raise ValueError(
                "区间语法糖 (metric, 'between', value) 的 value 必须是 (下界, 上界) 二元组，"
                f"得到 {value!r}"
            )
        return MetricBetween(metric, value[0], value[1])
    _check_sugar_metric(metric)
    if op == "contains":
        return MetricContains(metric, value)
    if op == "startswith":
        return MetricStartswith(metric, value)
    if op == "endswith":
        return MetricEndswith(metric, value)
    if op == "regex":
        return MetricRegex(metric, value)
    raise ValueError(
        f"未知的语法糖运算符 {op!r}（可选: {', '.join(repr(o) for o in FILTER_SUGAR_OPS)}）"
    )


def sugar_matches(actual: Any, node: Any) -> bool:
    """判断单个指标取值 `actual` 是否满足语法糖节点 `node`（7.45）。

    - 所有语法糖节点：`actual is None` → `False`（不报错，`None` 一律不匹配）；
    - `MetricBetween`：`NaN` → `False`；`bool` 报 `指标 '...' 的取值 True 是 bool，不能用于 between 区间比较`；
      非数值（`str` / `list` 等）报 `指标 '...' 的取值 'x' 不是数值，不能用 between`；否则闭区间
      `low <= actual <= high`（`None` 一侧不设界）；
    - `MetricContains` / `MetricStartswith` / `MetricEndswith`：非字符串报
      `指标 '...' 的取值 5 不是字符串，不能用 contains`（`startswith` / `endswith` 同）；否则子串包含 /
      前缀 / 后缀（区分大小写）；
    - `MetricRegex`：非字符串报 `指标 '...' 的取值 7 不是字符串，不能用 regex`；否则 `re.search(pattern, actual)`
      是否命中；
    - 其它节点报 `不支持的语法糖节点 ...`。

    7.68：`node.metric` 可以是表达式节点（`actual` 由 `_predicate_actual` 经 `_arith_value` 求成 `float`）；文案里的指标名走 `_metric_label`
    （字符串仍是 `repr`，与旧文案逐字一致）。7.70 起四个字符串语法糖（`MetricContains` / `MetricStartswith` / `MetricEndswith` /
    `MetricRegex`）的 `metric` 也接纳表达式节点：`actual` 为 `float` → 走下面的非字符串报错分支，文案里的指标名同样是
    `_metric_label` 文本（如 `指标 (kills + 1) 的取值 2.0 不是字符串，不能用 contains`）。
    """
    if isinstance(node, MetricBetween):
        if actual is None:
            return False
        if isinstance(actual, bool):
            raise ValueError(
                f"指标 {_metric_label(node.metric)} 的取值 {actual!r} 是 bool，不能用于 between 区间比较"
            )
        if not isinstance(actual, (int, float)):
            raise ValueError(
                f"指标 {_metric_label(node.metric)} 的取值 {actual!r} 不是数值，不能用 between"
            )
        if isinstance(actual, float) and math.isnan(actual):
            return False
        if node.low is not None and actual < node.low:
            return False
        if node.high is not None and actual > node.high:
            return False
        return True
    if isinstance(node, (MetricContains, MetricStartswith, MetricEndswith)):
        if isinstance(node, MetricContains):
            op = "contains"
        elif isinstance(node, MetricStartswith):
            op = "startswith"
        else:
            op = "endswith"
        if actual is None:
            return False
        if not isinstance(actual, str):
            raise ValueError(
                f"指标 {_metric_label(node.metric)} 的取值 {actual!r} 不是字符串，不能用 {op}"
            )
        if op == "contains":
            return node.text in actual
        if op == "startswith":
            return actual.startswith(node.text)
        return actual.endswith(node.text)
    if isinstance(node, MetricRegex):
        if actual is None:
            return False
        if not isinstance(actual, str):
            raise ValueError(
                f"指标 {_metric_label(node.metric)} 的取值 {actual!r} 不是字符串，不能用 regex"
            )
        return node._compiled.search(actual) is not None
    raise ValueError(f"不支持的语法糖节点 {node!r}")


# ---------------------------------------------------------------------------
# 7.47：算术子表达式（MetricBinary）与跨指标 / 表达式比较（MetricCompare）
# ---------------------------------------------------------------------------


def _check_arith_operand(value: Any) -> None:
    """校验算术操作数（7.47；7.48 起 `MetricCall` 也算；7.49 起 `MetricAggregate` 也算；7.50 起 `MetricNeg` 也算；7.53 起 `MetricQuantile` 也算；7.55 起 `MetricWeighted` 也算；7.56 起 `MetricGroupAggregate` / `MetricGroupWeighted` 也算；7.57 起 `MetricGroupQuantile` 也算；7.58 起 `MetricGroupWeightedQuantile` 也算）：
    非空指标名 / 有限数值（`bool` 不算）/ `MetricBinary` / `MetricCall` / `MetricAggregate` / `MetricNeg` / `MetricQuantile` / `MetricWeighted` / `MetricGroupAggregate` / `MetricGroupWeighted` / `MetricGroupQuantile` / `MetricGroupWeightedQuantile` 节点，其它一律报错（文案沿用 7.47，
    不列出 `MetricCall` / `MetricAggregate` / `MetricNeg` / `MetricQuantile` / `MetricWeighted` / 四类分组节点）。"""
    if isinstance(
        value,
        (
            MetricBinary,
            MetricCall,
            MetricAggregate,
            MetricNeg,
            MetricQuantile,
            MetricWeighted,
            MetricGroupAggregate,
            MetricGroupQuantile,
            MetricGroupWeightedQuantile,
            MetricGroupWeighted,
        ),
    ):
        return
    if isinstance(value, str):
        if not value:
            raise ValueError(f"算术表达式里的指标名必须是非空字符串，得到 {value!r}")
        return
    if isinstance(value, bool):
        raise ValueError(f"算术表达式操作数不能是 bool，得到 {value!r}")
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise ValueError(f"算术表达式操作数必须是有限数值，得到 {value!r}")
        return
    raise ValueError(
        f"算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 {value!r}"
    )


@dataclass(frozen=True)
class MetricBinary:
    """算术子表达式节点（7.47）：`left <op> right`，`op` ∈ `FILTER_ARITH_OPS`（`+` / `-` / `*` / `/`，7.50 起再加 `%` / `**`，7.59 起再加 `//`）。

    - `left` / `right`：算术操作数 —— 非空字符串（指标名）、有限数值（`int` / `float`，`bool` 不算）、另一个
      `MetricBinary` / `MetricCall`（7.48）/ `MetricAggregate`（7.49）/ `MetricNeg`（7.50）节点；`left` / `right` 只是
      描述用字段名，构造顺序是 `MetricBinary(op, left, right)`；
    - 构造期报错：未知运算符 `未知算术运算符 '^'（可选: '+', '-', '*', '/', '//', '%', '**'）`；空指标名
      `算术表达式里的指标名必须是非空字符串，得到 ''`；`bool` `算术表达式操作数不能是 bool，得到 True`；
      `NaN` / `inf` `算术表达式操作数必须是有限数值，得到 nan`；其它类型
      `算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 None`；
    - 求值见 `_arith_value` / `_binary_value`：`/` 右侧为 0 报 `算术表达式除数不能为 0`，`//` 右侧为 0 报
      `算术表达式整除的除数不能为 0`（7.59，Python 向下取整：`-7 // 2 == -4.0`），`%` 右侧为 0 报 `算术表达式取模的除数不能为 0`，
      `**` 见 `_power_value`（0 取负数次幂 / 复数结果 / 溢出各有专属 `ValueError`）；
    - 两侧都是数值常量时经 `normalize_filter` / `fold_constants` 折叠成 `float`（7.59，见 `_fold_operand`；求值报错的节点保持不折叠）；
      7.61 起两侧不都是常量时还做含指标名的代数化简（`_simplify_binary` 12 条：`kills + 0` / `0 + kills` / `kills - 0` / `kills * 1` / `1 * kills` /
      `kills / 1` / `kills ** 1` → `kills`，`kills - kills` / `kills * 0` / `0 * kills` → `0.0`，`kills ** 0` → `1.0`，`0 - kills` → `MetricNeg("kills")`）；
      7.62 起再补 3 条乘除 `-1` 改写（`kills * -1` / `-1 * kills` / `kills / -1` → `MetricNeg("kills")`，规则共 15 条），`0 - (0 - kills)` 与
      `(kills * -1) * -1` 经 `_negate_operand` 直接消去双重取反成 `"kills"`；
    - `MetricBinary` 只是数值操作数，**不能直接当过滤条件**（请用 `MetricCompare` 比较，否则 `normalize_filter`
      报 `算术节点 (kills + 1) 不能直接作为过滤条件，请用 MetricCompare 比较`）。
    """

    op: str
    left: Any
    right: Any

    def __post_init__(self) -> None:
        if self.op not in FILTER_ARITH_OPS:
            raise ValueError(
                "未知算术运算符 "
                f"{self.op!r}（可选: {', '.join(repr(op) for op in FILTER_ARITH_OPS)}）"
            )
        _check_arith_operand(self.left)
        _check_arith_operand(self.right)


@dataclass(frozen=True, init=False)
class MetricCall:
    """标量函数子表达式节点（7.48）：`name(arg1, arg2, ...)`，`name` ∈ `FILTER_FUNC_NAMES`。

    - 构造写法是 `MetricCall(name, *args)`：字段为 `name`（函数名）与 `args`（实参元组），可用 `==` / `hash` 比较；
    - 每个实参都是算术操作数 —— 非空字符串（指标名）、有限数值（`bool` 不算）、`MetricBinary` 或另一个
      `MetricCall`（可任意嵌套）；校验与报错文案沿用 7.47（`_check_arith_operand`，文案不列出 `MetricCall`）；
    - 构造期报错：未知函数名 `未知算术函数 'log'（可选: 'abs', 'round', 'floor', 'ceil', 'sqrt', 'min', 'max',
      'clamp'）`；参数个数不对 `算术函数 'min' 需要 2 个参数，得到 1 个`；
    - 语义（求值见 `_call_value`，实参先左后右求成 `float`，左侧报错优先）：`abs(x)`；`round(x)` = `float(round(x))`
      （Python 内置 round 的银行家舍入：`round(2.5) == 2.0`、`round(3.5) == 4.0`）；`floor(x)` = `float(math.floor(x))`；
      `ceil(x)` = `float(math.ceil(x))`；`sqrt(x)` = `math.sqrt(x)`（负数报 `算术函数 'sqrt' 的参数不能为负，得到 -4.0`）；
      `min(a, b)` / `max(a, b)`；`clamp(x, lo, hi)` = `min(max(x, lo), hi)`（`lo > hi` 报
      `算术函数 'clamp' 的下界 5.0 不能大于上界 2.0`）；
    - 7.62 化简（`_simplify_call`，经 `normalize_filter` / `fold_constants` 自动生效）：`abs(abs(x))` / `round(round(x))` /
      `floor(floor(x))` / `ceil(ceil(x))` → 内层同名调用原对象、`min(x, x)` / `max(x, x)` → `x`（实参照旧求值；全部实参为数值常量仍常量求值优先）；
    - `MetricCall` 只是数值操作数，**不能直接当过滤条件**（`normalize_filter` 报
      `算术节点 abs(kills) 不能直接作为过滤条件，请用 MetricCompare 比较`），请放进 `MetricCompare` 的一侧。
    """

    name: str
    args: Tuple[Any, ...]

    def __init__(self, name: str, *args: Any) -> None:
        if not isinstance(name, str) or name not in FILTER_FUNC_ARITY:
            raise ValueError(
                "未知算术函数 "
                f"{name!r}（可选: {', '.join(repr(n) for n in FILTER_FUNC_NAMES)}）"
            )
        arity = FILTER_FUNC_ARITY[name]
        if len(args) != arity:
            raise ValueError(f"算术函数 {name!r} 需要 {arity} 个参数，得到 {len(args)} 个")
        for arg in args:
            _check_arith_operand(arg)
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "args", tuple(args))


def _contains_aggregate(node: Any) -> bool:
    """7.54：聚合输入表达式里是否（递归）出现 `MetricAggregate` / `MetricQuantile`（聚合不能再嵌聚合）；7.55 起 `MetricWeighted` 也算；7.56 起 `MetricGroupAggregate` / `MetricGroupWeighted` 也算；7.57 起 `MetricGroupQuantile` 也算；7.58 起 `MetricGroupWeightedQuantile` 也算。

    7.64 起本函数只用于**权重**校验（权重仍拒任意七类聚合节点，含可再聚合的四类分组节点）；聚合输入校验改走 `_contains_scalar_aggregate`（只拒标量聚合）。
    """
    if isinstance(node, (MetricAggregate, MetricQuantile, MetricWeighted, MetricGroupAggregate, MetricGroupQuantile, MetricGroupWeightedQuantile, MetricGroupWeighted)):
        return True
    if isinstance(node, MetricBinary):
        return _contains_aggregate(node.left) or _contains_aggregate(node.right)
    if isinstance(node, MetricCall):
        return any(_contains_aggregate(arg) for arg in node.args)
    if isinstance(node, MetricNeg):
        return _contains_aggregate(node.operand)
    return False


def _contains_scalar_aggregate(node: Any) -> bool:
    """7.64：聚合输入表达式里是否（递归）出现**标量聚合**节点 `MetricAggregate` / `MetricQuantile` / `MetricWeighted`（仍不能再嵌标量聚合）。

    四类分组节点（`MetricGroupAggregate` / `MetricGroupQuantile` / `MetricGroupWeightedQuantile` / `MetricGroupWeighted`）7.64 起可作聚合输入，
    视为不含标量聚合（其自身输入在构造期已被 `_check_aggregate_input` 校验过，不会有标量聚合）；`MetricBinary` / `MetricCall` / `MetricNeg` 递归检查。
    """
    if isinstance(node, (MetricAggregate, MetricQuantile, MetricWeighted)):
        return True
    if isinstance(node, MetricBinary):
        return _contains_scalar_aggregate(node.left) or _contains_scalar_aggregate(node.right)
    if isinstance(node, MetricCall):
        return any(_contains_scalar_aggregate(arg) for arg in node.args)
    if isinstance(node, MetricNeg):
        return _contains_scalar_aggregate(node.operand)
    return False


def _check_aggregate_input(value: Any) -> None:
    """7.54：校验聚合节点的输入 `value` —— 非空指标名，或逐点算术表达式（`MetricBinary` / `MetricCall` / `MetricNeg`）。

    - 非空 `str`：指标名（旧口径）；空串报 `聚合函数的指标名必须是非空字符串，得到 ''`；
    - 标量聚合 `MetricAggregate` / `MetricQuantile` / `MetricWeighted`（直接传入）：报 `聚合函数的输入不能再嵌套聚合函数，得到 sum(kills)`；
    - 四类分组节点（`MetricGroupAggregate` / `MetricGroupQuantile` / `MetricGroupWeightedQuantile` / `MetricGroupWeighted`）：7.64 起**放行**
      （分组聚合结果可再聚合：逐点取所在组的组值再被外层聚合，由 `compute_aggregates` 后序求值）；
    - `MetricBinary` / `MetricCall` / `MetricNeg`：表达式里（递归）出现标量聚合节点报同一条文案，否则放行（含分组节点可嵌套）；
    - 其它类型（`None` / 数值 / `bool` / 列表等）：沿用旧文案 `聚合函数的指标名必须是非空字符串，得到 ...`。
    """
    if isinstance(value, str):
        if not value:
            raise ValueError(f"聚合函数的指标名必须是非空字符串，得到 {value!r}")
        return
    if isinstance(value, (MetricAggregate, MetricQuantile, MetricWeighted)):
        raise ValueError(
            f"聚合函数的输入不能再嵌套聚合函数，得到 {_describe_arith(value)}"
        )
    if isinstance(value, (MetricGroupAggregate, MetricGroupQuantile, MetricGroupWeightedQuantile, MetricGroupWeighted)):
        return
    if isinstance(value, (MetricBinary, MetricCall, MetricNeg)):
        if _contains_scalar_aggregate(value):
            raise ValueError(
                f"聚合函数的输入不能再嵌套聚合函数，得到 {_describe_arith(value)}"
            )
        return
    raise ValueError(f"聚合函数的指标名必须是非空字符串，得到 {value!r}")


def _check_group_axis(axis: Any) -> None:
    """7.56：校验分组节点的轴参数 `axis`（7.60 起放宽为「非空轴名字符串 或 轴元组」）。

    - 非空 `str`：单轴分组（旧口径，组键为该轴取值标量）；
    - `tuple`（7.60 多轴分组 `g × h × ...`）：至少 2 个轴名、每个轴名都是非空 `str`、不可重复（顺序有意义），组键为按轴顺序的取值元组；
      不足 2 个轴名报 `多轴分组的轴元组至少需要 2 个轴名，得到 ('g',)`；轴名非字符串或空串报
      `分组轴元组里的每个轴名必须是非空字符串，得到 ''`；重复轴名报 `分组轴元组里不能有重复的轴名，得到 ('g', 'g')`；
    - 其它类型（`None` / 数值 / `bool` / 列表如 `['g']` / 空串）：沿用 7.56 文案 `分组轴名必须是非空字符串，得到 ...`。
    """
    if isinstance(axis, tuple):
        if len(axis) < 2:
            raise ValueError(f"多轴分组的轴元组至少需要 2 个轴名，得到 {axis!r}")
        for name in axis:
            if not isinstance(name, str) or not name:
                raise ValueError(f"分组轴元组里的每个轴名必须是非空字符串，得到 {name!r}")
        if len(set(axis)) != len(axis):
            raise ValueError(f"分组轴元组里不能有重复的轴名，得到 {axis!r}")
        return
    if not isinstance(axis, str) or not axis:
        raise ValueError(f"分组轴名必须是非空字符串，得到 {axis!r}")


@dataclass(frozen=True)
class MetricAggregate:
    """跨点聚合子表达式节点（7.49）：`name(metric)`，`name` ∈ `FILTER_AGG_FUNCS`。

    - `name`：聚合函数名 `min / max / sum / avg / count / median / p90 / std / p50 / p95 / std_s`（大小写敏感；未知或非 `str` 报
      `未知聚合函数 'mode'（可选: 'min', 'max', 'sum', 'avg', 'count', 'median', 'p90', 'std', 'p50', 'p95', 'std_s'）`）；
    - `metric`：被聚合的指标名（非空字符串）**或逐点算术表达式**（7.54：`MetricBinary` / `MetricCall` / `MetricNeg`，逐点求值见
      `_collect_operand_numbers`）；其它类型（空串 / `None` / 数值 / `bool` / 列表等）报 `聚合函数的指标名必须是非空字符串，得到 ...`；
      表达式里（递归）出现标量聚合节点（`MetricAggregate` / `MetricQuantile` / `MetricWeighted`）报 `聚合函数的输入不能再嵌套聚合函数，得到 ...`（7.64 起四类分组节点可作输入，见 7.64 段）；`count` 只接受指标名
      （表达式报 `聚合函数 'count' 只接受指标名，不支持表达式输入，得到 ...`）；构造期只校验函数名（先）、输入（后，含嵌套与 `count`），
      不校验指标是否存在（由 `metric_getter` 判定）；
    - 语义（求值见 `compute_aggregates` / `_aggregate_value`）：聚合基准是调用时的**候选点集**（`filter_by_metrics`
      收到的全部点；what-if 侧 `criteria` 先经 `subset()` 收窄、整机联动报告侧 `criteria` 先经 `slice_grid()` 收窄后的
      子集）；每个不同的 `MetricAggregate` 节点在逐点过滤前只求值一次（不随过滤迭代收敛）：`min / max / sum / avg /
      median / p90 / std / p50 / p95 / std_s` 跳过取值为 `None` 的点，`bool` / 非数值 / `NaN` 报与 `_arith_value` 相同的 7.47 文案，一个
      数值都没有报 `聚合函数 'avg' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）`；`count` 统计取值不为 `None`
      的点数（不要求数值，`bool` / 字符串照数），空候选集为 `0.0`；7.51 追加的三个口径：`median` 升序排序后奇数取正中 /
      偶数取中间两数平均（`(a + b) / 2.0`），`p90` 最近秩 `rank = (90 * n + 99) // 100`（1 起计，`n <= 10` 即最大值），
      `std` 为总体标准差 `sqrt(Σ(x − mean)² / n)`（`n == 1` 为 `0.0`）；7.52 追加的三个口径：`p50` / `p95` 同走最近秩
      `nearest_rank_percentile`（`p50` 偶数个取较小的中间数即下中位数、`p95` 在 `n <= 19` 时即最大值），`std_s` 为样本标准差
      `sqrt(Σ(x − mean)² / (n − 1))`（只有 1 个数值时报 `聚合函数 'std_s' 的指标 'v' 只有 1 个数值，样本标准差至少需要 2 个数值（除以 n - 1）`）；
    - `MetricAggregate` 只是数值操作数，**不能直接当过滤条件**（`normalize_filter` 报
      `聚合节点 avg(kills) 不能直接作为过滤条件，请用 MetricCompare 比较`），请放进 `MetricCompare` 的一侧。
    """

    name: str
    metric: Any

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or self.name not in FILTER_AGG_FUNCS:
            raise ValueError(
                "未知聚合函数 "
                f"{self.name!r}（可选: {', '.join(repr(n) for n in FILTER_AGG_FUNCS)}）"
            )
        _check_aggregate_input(self.metric)
        if self.name == "count" and not isinstance(self.metric, str):
            raise ValueError(
                f"聚合函数 'count' 只接受指标名，不支持表达式输入，得到 {_describe_arith(self.metric)}"
            )


@dataclass(frozen=True)
class MetricQuantile:
    """任意整数分位的跨点聚合子表达式节点（7.53）：`quantile(metric, q)`，最近秩法（与 `p50 / p90 / p95` 同算法）。

    - `metric`：被聚合的指标名（非空字符串；先校验，报 `聚合函数的指标名必须是非空字符串，得到 ...`），**或逐点算术表达式**
      （7.54：`MetricBinary` / `MetricCall` / `MetricNeg`，与 `MetricAggregate` 同口径——表达式里（递归）出现标量聚合节点报
      `聚合函数的输入不能再嵌套聚合函数，得到 ...`，7.64 起四类分组节点可作输入），不校验指标是否存在（由 `metric_getter` 判定）；
    - `q`：1 ~ 100 的整数（`bool` 不算；后校验，报 `分位 q 必须是 1 ~ 100 的整数，得到 ...`，与 `nearest_rank_percentile` 同文案）；
    - 语义（求值见 `compute_aggregates` / `_quantile_value`）：聚合基准是调用时的**候选点集**（`filter_by_metrics` 收到的全部点；
      what-if 侧 `criteria` 先经 `subset()` 收窄、整机联动报告侧 `criteria` 先经 `slice_grid()` 收窄后的子集）；每个不同的
      `MetricQuantile` 节点在逐点过滤前只求值一次（不随过滤迭代收敛）：跳过取值为 `None` 的点，`bool` / 非数值 / `NaN` 报与
      `_arith_value` 相同的 7.47 文案，一个数值都没有报
      `聚合函数 'quantile' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）`，然后调用 `nearest_rank_percentile(numbers, q)`
      （`rank = (q * n + 99) // 100`，取升序后第 `rank - 1` 个，恒返回 `float`）；`MetricQuantile("kills", 90)` 与
      `MetricAggregate("p90", "kills")` 数值相同但节点不相等（`==` 为 False）；
    - 描述（`_describe_arith`）：`quantile(指标, q)`（如 `quantile(kills, 90)`）；
    - `MetricQuantile` 只是数值操作数，**不能直接当过滤条件**（`normalize_filter` 报
      `聚合节点 quantile(kills, 90) 不能直接作为过滤条件，请用 MetricCompare 比较`），请放进 `MetricCompare` 的一侧。
    """

    metric: Any
    q: int

    def __post_init__(self) -> None:
        _check_aggregate_input(self.metric)
        if isinstance(self.q, bool) or not isinstance(self.q, int) or self.q < 1 or self.q > 100:
            raise ValueError(f"分位 q 必须是 1 ~ 100 的整数，得到 {self.q!r}")


@dataclass(frozen=True)
class MetricWeighted:
    """跨点加权聚合子表达式节点（7.55）：`name(metric, weight)`，`name` ∈ `FILTER_WEIGHTED_FUNCS`（`wsum` / `wavg`）。

    - `name`：加权聚合函数名 `wsum`（Σ 取值 × 权重）/ `wavg`（Σ 取值 × 权重 / Σ 权重），大小写敏感；未知或非 `str` 报
      `未知加权聚合函数 'wmedian'（可选: 'wsum', 'wavg'）`；
    - `metric`：被加权的取值 —— 非空指标名 **或逐点算术表达式**（`MetricBinary` / `MetricCall` / `MetricNeg`，与 7.54 的聚合输入同口径：
      走 `_check_aggregate_input`，表达式里（递归）出现标量聚合节点报 `聚合函数的输入不能再嵌套聚合函数，得到 ...`（7.64 起四类分组节点可作输入），其它类型报
      `聚合函数的指标名必须是非空字符串，得到 ...`）；
    - `weight`：权重 —— 算术操作数（非空指标名 / 有限数值 / 逐点算术表达式，走 `_check_arith_operand`，报错文案沿用 7.47），
      但**不能再嵌套聚合节点**（含 7.64 起可再聚合的分组节点；递归含任意七类聚合节点报
      `加权聚合的权重不能再嵌套聚合函数，得到 sum(kills)`）；
    - 语义（求值见 `compute_aggregates` / `_weighted_value`）：聚合基准是调用时的**候选点集**，每个不同的 `MetricWeighted` 节点
      在逐点过滤前只求值一次；逐点先算取值（`metric` 为指标名时取值为 `None` 的整点被跳过、不求权重，`bool` / 非数值 / `NaN` 沿用
      7.47 文案；`metric` 为表达式时逐点走 `_arith_value`、遇 `None` 报错不跳过），再算权重（`_arith_value`，指标名权重遇 `None` /
      `bool` / 非数值 / `NaN` 一律报错不跳过），权重为负报 `加权聚合 'wavg' 的权重不能为负，得到 -1.0`；一个有效点都没有报
      `聚合函数 'wavg' 的指标 'nil' 在候选点集里没有任何数值（共 2 个点）`（主语沿用 `_aggregate_subject`）；`wsum` 返回
      `Σ(取值 × 权重)`（权重全为 0 时为 `0.0`），`wavg` 在 `Σ 权重 == 0` 报 `加权聚合 'wavg' 的权重之和为 0，无法求加权平均`，
      否则返回 `Σ(取值 × 权重) / Σ 权重`；
    - 描述（`_describe_arith`）：`名(取值描述, 权重描述)`（如 `wavg(kills, steps)`、`wsum((kills - reclaimed), steps)`）；
    - `MetricWeighted` 只是数值操作数，**不能直接当过滤条件**（`normalize_filter` 报
      `聚合节点 wavg(kills, steps) 不能直接作为过滤条件，请用 MetricCompare 比较`），请放进 `MetricCompare` 的一侧。
    """

    name: str
    metric: Any
    weight: Any

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or self.name not in FILTER_WEIGHTED_FUNCS:
            raise ValueError(
                "未知加权聚合函数 "
                f"{self.name!r}（可选: {', '.join(repr(n) for n in FILTER_WEIGHTED_FUNCS)}）"
            )
        _check_aggregate_input(self.metric)
        _check_arith_operand(self.weight)
        if _contains_aggregate(self.weight):
            raise ValueError(
                f"加权聚合的权重不能再嵌套聚合函数，得到 {_describe_arith(self.weight)}"
            )


@dataclass(frozen=True)
class MetricGroupAggregate:
    """按轴分组聚合子表达式节点（7.56）：`name_by(axis, metric)`，`name_by` ∈ `FILTER_GROUP_AGG_FUNCS`。

    - `name`：分组聚合函数名 `min_by / max_by / sum_by / avg_by / count_by / median_by / p90_by / std_by / p50_by / p95_by / std_s_by`
      （大小写敏感；未知或非 `str` 报 `未知分组聚合函数 'avg'（可选: 'min_by', 'max_by', 'sum_by', 'avg_by', 'count_by',
      'median_by', 'p90_by', 'std_by', 'p50_by', 'p95_by', 'std_s_by'）`），语义 = 把同名聚合（去掉 `_by`）作用在**同组**点上；
    - `axis`：分组轴 —— 非空轴名字符串（后校验；空串 / 非 `str` 且非 `tuple` 报 `分组轴名必须是非空字符串，得到 ''`），**或 7.60 起的轴元组**
      `('g', 'h')`（多轴分组 `g × h × ...`：至少 2 个非空轴名字符串、不可重复，`_check_group_axis` 校验），默认经 `point_axis(point, 轴名)`
      读 `point.params[轴名]`，报告 / 自定义点表可经 `axis_getter(point, 轴名)` 覆盖；单轴时组键为该轴取值标量，轴元组时组键为按轴顺序的
      取值元组 `(v1, v2, ...)`；
    - `metric`：被聚合的指标名 **或逐点算术表达式**（走 `_check_aggregate_input`，与 7.54 ~ 7.55 聚合输入同口径：非空指标名或
      `MetricBinary` / `MetricCall` / `MetricNeg`，表达式里（递归）出现标量聚合节点报 `聚合函数的输入不能再嵌套聚合函数，得到 ...`（7.64 起四类分组节点可作输入），
      其它类型报 `聚合函数的指标名必须是非空字符串，得到 ...`）；`count_by` 只接受指标名（表达式报
      `分组聚合函数 'count_by' 只接受指标名，不支持表达式输入，得到 abs(kills)`，在输入校验之后）；不校验指标 / 轴是否存在
      （分别由 `metric_getter` / `axis_getter` 判定）；
    - 语义（求值见 `compute_aggregates` / `_group_aggregate_value`）：在调用时的**候选点集**上按 `axis_getter(point, axis)` 的取值分区
      （保持首次出现顺序），每组用与 `MetricAggregate` 相同的归约口径（共用 `_reduce_aggregate`）求一个组值，得到
      `{组值: float}` 表（键按组首次出现顺序）；逐点取值 = 该点所在组的组值（SQL `AVG(x) OVER (PARTITION BY axis)` 式窗口聚合）；
      候选点集为空时没有任何组，表为 `{}`（不报错）；`count_by` 数同组内取值不为 `None` 的点数（空组 `0.0`）；组内一个数值都没有报
      `分组聚合 'avg_by' 的指标 'nil' 在轴 'g' = 'A' 这一组里没有任何数值（共 2 个点）`（主语沿用 `_aggregate_subject`）；组内
      `std_s_by` 只有 1 个数值报 `分组聚合 'std_s_by' 的指标 'v' 在轴 'g' = 'A' 这一组里只有 1 个数值，样本标准差至少需要 2 个数值（除以 n - 1）`；
      组内 `bool` / 非数值 / `NaN` / 表达式遇 `None` 沿用 7.47 ~ 7.54 文案（不加分组前缀）；轴取值不可哈希报
      `分组轴 'g' 的取值 ['x'] 不是可哈希的标量，无法分组`；
    - 描述（`_describe_arith`）：`名(轴, 输入描述)`（如 `avg_by(group.bg.high_kb, kills)`、`sum_by(g, (kills - reclaimed))`）；
    - `MetricGroupAggregate` 只是数值操作数，**不能直接当过滤条件**（`normalize_filter` 报
      `聚合节点 avg_by(g, kills) 不能直接作为过滤条件，请用 MetricCompare 比较`），请放进 `MetricCompare` 的一侧。
    """

    name: str
    axis: Union[str, Tuple[str, ...]]
    metric: Any

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or self.name not in FILTER_GROUP_AGG_FUNCS:
            raise ValueError(
                "未知分组聚合函数 "
                f"{self.name!r}（可选: {', '.join(repr(n) for n in FILTER_GROUP_AGG_FUNCS)}）"
            )
        _check_group_axis(self.axis)
        _check_aggregate_input(self.metric)
        if self.name == "count_by" and not isinstance(self.metric, str):
            raise ValueError(
                "分组聚合函数 'count_by' 只接受指标名，不支持表达式输入，"
                f"得到 {_describe_arith(self.metric)}"
            )


@dataclass(frozen=True)
class MetricGroupQuantile:
    """按轴分组任意整数分位聚合子表达式节点（7.57）：`quantile_by(axis, metric, q)`，同组点上的最近秩第 `q` 百分位（与 `MetricQuantile` 同算法）。

    - `axis`：分组轴 —— 非空轴名字符串（**先校验**；空串 / 非 `str` 且非 `tuple` 报 `分组轴名必须是非空字符串，得到 ''`），**或 7.60 起的轴元组**
      `('g', 'h')`（多轴分组 `g × h × ...`：至少 2 个非空轴名字符串、不可重复，`_check_group_axis` 校验），默认经
      `point_axis(point, 轴名)` 读 `point.params[轴名]`，报告 / 自定义点表可经 `axis_getter(point, 轴名)` 覆盖；单轴时组键为该轴取值标量，
      轴元组时组键为按轴顺序的取值元组 `(v1, v2, ...)`；
    - `metric`：被聚合的指标名 **或逐点算术表达式**（走 `_check_aggregate_input`，与 7.54 ~ 7.56 聚合输入同口径：非空指标名或
      `MetricBinary` / `MetricCall` / `MetricNeg`，表达式里（递归）出现标量聚合节点报 `聚合函数的输入不能再嵌套聚合函数，得到 ...`（7.64 起四类分组节点可作输入），
      其它类型报 `聚合函数的指标名必须是非空字符串，得到 ...`）；不校验指标 / 轴是否存在（分别由 `metric_getter` / `axis_getter` 判定）；
    - `q`：1 ~ 100 的整数（`bool` 不算；**后校验**，报 `分位 q 必须是 1 ~ 100 的整数，得到 ...`，与 `MetricQuantile` /
      `nearest_rank_percentile` 同文案）；
    - 语义（求值见 `compute_aggregates` / `_group_quantile_value`）：在调用时的**候选点集**上按 `axis_getter(point, axis)` 的取值分区
      （保持首次出现顺序），每组用与 `MetricQuantile` 相同的取值口径（共用 `_collect_operand_numbers`：指标名输入跳过 `None`，逐点表达式
      遇 `None` 报错不跳过，`bool` / 非数值 / `NaN` 沿用 7.47 文案）收集组内数值，一个数值都没有报
      `分组聚合 'quantile_by' 的指标 'nil' 在轴 'g' = 'A' 这一组里没有任何数值（共 2 个点）`（主语沿用 `_aggregate_subject`），
      否则调用 `nearest_rank_percentile(numbers, q)`（`rank = (q * n + 99) // 100`，升序后第 `rank - 1` 个 `float`）得到
      `{组值: float}` 表（键按组首次出现顺序；单数值组恒取该值不报错）；候选点集为空时表为 `{}`（不报错）；逐点取值 = 该点所在组的组值；
      `quantile_by(axis, metric, 50 / 90 / 95)` 与 `p50_by / p90_by / p95_by` 数值相同但节点不相等；`q == 50` 在偶数个组内取较小的
      中间数（下中位数），与 `median_by` 的中间两数平均不同；
    - 描述（`_describe_arith`）：`quantile_by(轴, 输入描述, q)`（轴名原样不加引号，如 `quantile_by(g, kills, 90)`、
      `quantile_by(g, (kills - reclaimed), 50)`）；
    - `MetricGroupQuantile` 只是数值操作数，**不能直接当过滤条件**（`normalize_filter` 报
      `聚合节点 quantile_by(g, kills, 90) 不能直接作为过滤条件，请用 MetricCompare 比较`），请放进 `MetricCompare` 的一侧。
    """

    axis: Union[str, Tuple[str, ...]]
    metric: Any
    q: int

    def __post_init__(self) -> None:
        _check_group_axis(self.axis)
        _check_aggregate_input(self.metric)
        if isinstance(self.q, bool) or not isinstance(self.q, int) or self.q < 1 or self.q > 100:
            raise ValueError(f"分位 q 必须是 1 ~ 100 的整数，得到 {self.q!r}")


@dataclass(frozen=True)
class MetricGroupWeightedQuantile:
    """按轴分组加权分位聚合子表达式节点（7.58）：`wquantile_by(axis, metric, weight, q)`，同组点上以 `weight` 为权重的加权最近秩第 `q` 百分位。

    - 构造校验顺序 = 轴名 → `metric` → `weight` → `q`：`axis` 为分组轴（非空字符串报 `分组轴名必须是非空字符串，得到 ''`，7.60 起还接受轴元组
      `('g', 'h')` 做多轴分组，`_check_group_axis` 校验）；`metric` 走
      `_check_aggregate_input`（非空指标名或 `MetricBinary` / `MetricCall` / `MetricNeg` 逐点表达式，表达式里（递归）出现标量聚合节点报 `聚合函数的输入不能再嵌套聚合函数，得到 ...`（7.64 起四类分组节点可作输入））；
      `weight` 先走 `_check_arith_operand`（7.47 文案），再拒递归含聚合（`分组加权分位的权重不能再嵌套聚合函数，得到 sum(steps)`）；
      `q` 为 1 ~ 100 的整数（`bool` 不算，报 `分位 q 必须是 1 ~ 100 的整数，得到 ...`，与 `MetricQuantile` / `MetricGroupQuantile` 同文案）；
      只校验类型不校验指标 / 轴是否存在；
    - 语义（求值见 `compute_aggregates` / `_group_weighted_quantile_value`）：按 `axis_getter(point, axis)` 的取值对候选点集分区（保持首次出现顺序；
      空候选点集返回 `{}` 不报错），组内逐点用 `_weighted_point_value` 取值（指标名取值 `None` 整点跳过且不求权重；表达式取值遇 `None`
      报错不跳过；`bool` / 非数值 / `NaN` 沿用 7.47 文案），权重走 `_arith_value(node.weight, point, metric_getter)`（遇 `None` / `bool` /
      非数值 / `NaN` 一律报错）；权重 `< 0` 报 `分组加权分位 'wquantile_by' 的权重不能为负，得到 -1.0`；组内一个有效点都没有报
      `分组聚合 'wquantile_by' 的指标 'nil' 在轴 'g' = 'A' 这一组里没有任何数值（共 2 个点）`（主语沿用 `_aggregate_subject`）；
      组内 `Σ 权重 == 0` 报 `分组加权分位 'wquantile_by' 的权重之和为 0，无法求加权分位`；否则把组内 `(取值, 权重)` 按取值升序稳定排序，
      `target = total * q / 100.0`，按序累加权重，第一个使累计权重 `>= target` 的取值即组值（`float`；零权重点不贡献、单有效点组恒取该值；
      等权正权重时数值与同参数 `quantile_by(axis, metric, q)` / `nearest_rank_percentile` 一致）；`q == 50` 即按轴分组加权中位数；
    - 描述（`_describe_arith`）：`wquantile_by(轴, 输入描述, 权重描述, q)`（如 `wquantile_by(g, kills, steps, 50)`、
      `wquantile_by(g, (kills - reclaimed), (steps * 2), 90)`）；
    - `MetricGroupWeightedQuantile` 只是数值操作数，**不能直接当过滤条件**（`normalize_filter` 报
      `聚合节点 wquantile_by(g, kills, steps, 50) 不能直接作为过滤条件，请用 MetricCompare 比较`），请放进 `MetricCompare` 的一侧。
    """

    axis: Union[str, Tuple[str, ...]]
    metric: Any
    weight: Any
    q: int

    def __post_init__(self) -> None:
        _check_group_axis(self.axis)
        _check_aggregate_input(self.metric)
        _check_arith_operand(self.weight)
        if _contains_aggregate(self.weight):
            raise ValueError(
                f"分组加权分位的权重不能再嵌套聚合函数，得到 {_describe_arith(self.weight)}"
            )
        if isinstance(self.q, bool) or not isinstance(self.q, int) or self.q < 1 or self.q > 100:
            raise ValueError(f"分位 q 必须是 1 ~ 100 的整数，得到 {self.q!r}")


@dataclass(frozen=True)
class MetricGroupWeighted:
    """按轴分组加权聚合子表达式节点（7.56）：`name_by(axis, metric, weight)`，`name_by` ∈ `FILTER_GROUP_WEIGHTED_FUNCS`。

    - `name`：分组加权聚合函数名 `wsum_by`（同组 Σ(取值 × 权重)）/ `wavg_by`（同组 Σ(取值 × 权重) / Σ 权重），大小写敏感；
      未知或非 `str` 报 `未知分组加权聚合函数 'wavg'（可选: 'wsum_by', 'wavg_by'）`；
    - `axis`：分组轴（非空字符串，后校验；报 `分组轴名必须是非空字符串，得到 ''`；7.60 起还接受轴元组 `('g', 'h')` 做多轴分组，`_check_group_axis` 校验），口径同 `MetricGroupAggregate`；
    - `metric`：被加权的取值 —— 非空指标名或逐点算术表达式（走 `_check_aggregate_input`，不能再嵌标量聚合；7.64 起可嵌四类分组节点）；
    - `weight`：权重 —— 算术操作数（非空指标名 / 有限数值 / 逐点算术表达式，走 `_check_arith_operand`，报错文案沿用 7.47），
      但**不能再嵌套聚合节点**（递归含 `MetricAggregate` / `MetricQuantile` / `MetricWeighted` / 两类分组节点报
      `分组加权聚合的权重不能再嵌套聚合函数，得到 sum(steps)`）；构造顺序 = 函数名 → 轴名 → `metric` → `weight` 算术操作数 → 权重拒嵌套；
    - 语义（求值见 `compute_aggregates` / `_group_weighted_value`）：按 `axis_getter(point, axis)` 的取值对候选点集分区，每组用与
      `MetricWeighted` 相同的逐点口径（共用 `_weighted_point_value`：指标名取值 `None` 整点跳过、表达式取值与权重遇 `None` 报错
      不跳过）求组值，返回 `{组值: float}` 表（键按组首次出现顺序）；逐点取值 = 所在组的组值；`name` 为 `wavg_by` 时组内权重 `< 0` 报
      `分组加权聚合 'wavg_by' 的权重不能为负，得到 -1.0`，组内 Σ 权重为 0 报 `分组加权聚合 'wavg_by' 的权重之和为 0，无法求加权平均`，
      `wsum_by` 组内权重全 0 返回 `0.0`；组内一个有效点都没有报
      `分组聚合 'wavg_by' 的指标 'nil' 在轴 'g' = 'B' 这一组里没有任何数值（共 2 个点）`；候选点集为空时表为 `{}`（不报错）；
    - 描述（`_describe_arith`）：`名(轴, 取值描述, 权重描述)`（如 `wavg_by(g, kills, steps)`）；
    - `MetricGroupWeighted` 只是数值操作数，**不能直接当过滤条件**（`normalize_filter` 报
      `聚合节点 wavg_by(g, kills, steps) 不能直接作为过滤条件，请用 MetricCompare 比较`），请放进 `MetricCompare` 的一侧。
    """

    name: str
    axis: Union[str, Tuple[str, ...]]
    metric: Any
    weight: Any

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or self.name not in FILTER_GROUP_WEIGHTED_FUNCS:
            raise ValueError(
                "未知分组加权聚合函数 "
                f"{self.name!r}（可选: {', '.join(repr(n) for n in FILTER_GROUP_WEIGHTED_FUNCS)}）"
            )
        _check_group_axis(self.axis)
        _check_aggregate_input(self.metric)
        _check_arith_operand(self.weight)
        if _contains_aggregate(self.weight):
            raise ValueError(
                f"分组加权聚合的权重不能再嵌套聚合函数，得到 {_describe_arith(self.weight)}"
            )


@dataclass(frozen=True)
class MetricNeg:
    """一元负号算术子表达式节点（7.50）：`-operand`。

    - `operand`：算术操作数 —— 非空字符串（指标名）、有限数值（`int` / `float`，`bool` 不算）、`MetricBinary` /
      `MetricCall` / `MetricAggregate` 或另一个 `MetricNeg` 节点；构造期走 `_check_arith_operand`（报错文案沿用 7.47：
      `算术表达式里的指标名必须是非空字符串，得到 ''` / `算术表达式操作数不能是 bool，得到 True` /
      `算术表达式操作数必须是有限数值，得到 nan` / `算术表达式操作数必须是指标名、数值或 MetricBinary 节点，得到 None`）；
    - 语义（求值见 `_arith_value`）：先按 `operand` 求成 `float` 再取相反数（`-0.0 == 0.0` 按 Python 浮点语义，`aggregates`
      逐层透传，`-avg(kills)` 先在候选点集上求 `avg(kills)` 再取负）；
    - 描述（`_describe_arith`）：`-` + 内层描述；内层是 `MetricNeg` 或负数值时加圆括号（`MetricNeg(MetricNeg("kills"))`
      → `-(-kills)`、`MetricNeg(-2.5)` → `-(-2.5)`），其余直接拼接（`-kills`、`-(kills + 1)`、`-abs(kills)`、`-avg(kills)`、
      `-2.5`）；描述只是展示用，不保证可回读的运算优先级；
    - 7.62 化简（经 `normalize_filter` / `fold_constants` 自动生效）：`MetricNeg(MetricNeg(x))` 消去成 `x`（`-(0 - kills)` → `"kills"`、
      `(kills * -1) * -1` → `"kills"`、`MetricNeg(MetricNeg(3))` → `3.0`）；直接构造的 `MetricNeg(MetricNeg("kills"))` 描述仍写成 `-(-kills)`，
      顶层直接当条件仍按原式报错；
    - `MetricNeg` 只是数值操作数，**不能直接当过滤条件**（`normalize_filter` 报
      `算术节点 -kills 不能直接作为过滤条件，请用 MetricCompare 比较`），请放进 `MetricCompare` 的一侧。
    """

    operand: Any

    def __post_init__(self) -> None:
        _check_arith_operand(self.operand)


@dataclass(frozen=True)
class MetricCompare:
    """跨指标 / 算术表达式比较节点（7.47）：`left <op> right`，`op` ∈ `FILTER_OPS`（6 个比较运算符）。

    - `left` / `right`：算术操作数（非空指标名 / 有限数值 / `MetricBinary` / `MetricCall` / `MetricAggregate`（7.49）/
      `MetricNeg`（7.50）），校验口径与报错文案同 `MetricBinary`；字符串一律视作指标名（字符串常量比较仍用 `MetricWhere`）；
      未知运算符报 `未知比较运算符 '~'（可选: '==', '!=', '<', '<=', '>', '>='）`；
    - 求值见 `_compare_matches`：两侧各按 `_arith_value` 取成 `float` 后按 `op` 比较；指标取值为 `None` / `bool` /
      非数值 / `NaN`、`/` 右侧为 0（`算术表达式除数不能为 0`）、`%` 右侧为 0（`算术表达式取模的除数不能为 0`）、
      `**` 非法（见 `_power_value`）都抛 `ValueError`；
    - 可作为 `normalize_filter` / `check_filter_expr` 的表达式（原样返回），并放进 `all` / `any` / `not` 与序列任意嵌套。
    """

    left: Any
    op: str
    right: Any

    def __post_init__(self) -> None:
        if self.op not in FILTER_OPS:
            raise ValueError(
                "未知比较运算符 "
                f"{self.op!r}（可选: {', '.join(repr(op) for op in FILTER_OPS)}）"
            )
        _check_arith_operand(self.left)
        _check_arith_operand(self.right)


def _arith_value(
    operand: Any,
    point: Any,
    metric_getter: Callable[[Any, str], Any],
    aggregates: Optional[Mapping[Any, Any]] = None,
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> float:
    """求算术操作数在 `point` 上的数值（7.47；7.48 起支持 `MetricCall`；7.49 起支持 `MetricAggregate`；7.50 起支持 `MetricNeg`；7.53 起支持 `MetricQuantile`；7.55 起支持 `MetricWeighted`；7.56 起支持 `MetricGroupAggregate` / `MetricGroupWeighted`；7.57 起支持 `MetricGroupQuantile`；7.58 起支持 `MetricGroupWeightedQuantile`）。

    - `MetricAggregate` / `MetricQuantile` / `MetricWeighted`：从 `aggregates`（候选点集上由 `compute_aggregates` 预先求出的 `节点 → float`）取值，
      不依赖 `point`；没有求值上下文（`aggregates is None` 或不含该节点）报
      `聚合函数 avg(kills) 需要在候选点集上求值（请通过 filter_by_metrics / compute_aggregates 使用）`（`MetricQuantile` 则是
      `聚合函数 quantile(kills, 90) 需要在候选点集上求值（...）`）；7.54 起这两个节点的输入可以是逐点表达式（`MetricBinary` /
      `MetricCall` / `MetricNeg`），由 `_collect_operand_numbers` 在每个候选点上调用本函数求值（7.63 及之前 `aggregates=None`；7.64 起输入里可含分组节点，
      `_collect_operand_numbers` 把 `aggregates` / `axis_getter` 透传进来，经下面分组分支按点查组值表）；
    - `MetricGroupAggregate` / `MetricGroupWeighted` / `MetricGroupQuantile` / `MetricGroupWeightedQuantile`（7.56 / 7.57 / 7.58）：`aggregates[operand]` 是 `compute_aggregates` 预先求出的
      `{轴取值: 组值}` 表；没有求值上下文（`aggregates is None` 或不含该节点）报 `分组聚合 avg_by(g, kills) 需要在候选点集上求值
      （请通过 filter_by_metrics / compute_aggregates 使用）`，有表但没有 `axis_getter` 报 `分组聚合 avg_by(g, kills) 需要在带分组轴的
      上下文里求值（请通过 filter_by_metrics / compute_aggregates 使用）`，再经 `_point_group_key(point, operand.axis, axis_getter)` 取该点所在组的
      组值（单轴 `str` 键为标量取值；7.60 起 `operand.axis` 为轴元组时键为按轴顺序的取值元组 `(v1, v2, ...)`；组不在表里报
      `分组聚合 avg_by(g, kills) 的轴 'g' 取值 'Z' 不在候选点集里`，多轴为
      `分组聚合 avg_by((g, h), kills) 的轴 ('g', 'h') 取值 ('Z', 1) 不在候选点集里`）；`axis_getter` 由 `filter_by_metrics` /
      `_eval_node` / `_compare_matches` / `_call_value` 逐层透传；
    - `MetricCall`：交给 `_call_value`（实参先左后右求值，左侧报错优先，再按函数名计算；`aggregates` / `axis_getter` 逐层透传）；
    - `MetricNeg`：先按 `operand` 求成 `float` 再取相反数（7.50；`aggregates` / `axis_getter` 逐层透传，`-avg(kills)` 先求聚合再取负）；
    - `MetricBinary`：先求左再求右（左操作数的报错优先），再交 `_binary_value`（7.59 起共用）：`/` 且右侧数值 == 0 报
      `算术表达式除数不能为 0`；`//` 且右侧数值 == 0 报 `算术表达式整除的除数不能为 0`（7.59，结果向下取整）；`%` 且右侧
      数值 == 0 报 `算术表达式取模的除数不能为 0`（结果符号跟随除数）；`**` 交给 `_power_value`（0 取负数次幂 /
      复数结果 / 溢出各有专属 `ValueError`）；
    - `str`（指标名）：经 `metric_getter` 取实际值；`None` → `指标 '...' 在该点为 None，不能用于算术表达式`；
      `bool` → `指标 '...' 的取值 True 是 bool，不能用算术表达式`；非数值 →
      `指标 '...' 的取值 'x' 不是数值，不能用算术表达式`；`NaN` → `指标 '...' 在该点为 NaN，不能用于算术表达式`；
    - 数值常量（构造期已校验有限）→ `float(operand)`。
    """
    if isinstance(operand, (MetricGroupAggregate, MetricGroupQuantile, MetricGroupWeightedQuantile, MetricGroupWeighted)):
        described = _describe_arith(operand)
        if aggregates is None or operand not in aggregates:
            raise ValueError(
                f"分组聚合 {described} 需要在候选点集上求值"
                "（请通过 filter_by_metrics / compute_aggregates 使用）"
            )
        if axis_getter is None:
            raise ValueError(
                f"分组聚合 {described} 需要在带分组轴的上下文里求值"
                "（请通过 filter_by_metrics / compute_aggregates 使用）"
            )
        table = aggregates[operand]
        key = _point_group_key(point, operand.axis, axis_getter)
        if key not in table:
            raise ValueError(
                f"分组聚合 {described} 的轴 {operand.axis!r} 取值 {key!r} 不在候选点集里"
            )
        return table[key]
    if isinstance(operand, (MetricAggregate, MetricQuantile, MetricWeighted)):
        if aggregates is None or operand not in aggregates:
            raise ValueError(
                f"聚合函数 {_describe_arith(operand)} 需要在候选点集上求值"
                "（请通过 filter_by_metrics / compute_aggregates 使用）"
            )
        return aggregates[operand]
    if isinstance(operand, MetricCall):
        return _call_value(operand, point, metric_getter, aggregates, axis_getter)
    if isinstance(operand, MetricNeg):
        return -_arith_value(operand.operand, point, metric_getter, aggregates, axis_getter)
    if isinstance(operand, MetricBinary):
        left = _arith_value(operand.left, point, metric_getter, aggregates, axis_getter)
        right = _arith_value(operand.right, point, metric_getter, aggregates, axis_getter)
        return _binary_value(operand.op, left, right)
    if isinstance(operand, str):
        actual = metric_getter(point, operand)
        if actual is None:
            raise ValueError(f"指标 {operand!r} 在该点为 None，不能用于算术表达式")
        if isinstance(actual, bool):
            raise ValueError(f"指标 {operand!r} 的取值 {actual!r} 是 bool，不能用算术表达式")
        if not isinstance(actual, (int, float)):
            raise ValueError(f"指标 {operand!r} 的取值 {actual!r} 不是数值，不能用算术表达式")
        if isinstance(actual, float) and math.isnan(actual):
            raise ValueError(f"指标 {operand!r} 在该点为 NaN，不能用于算术表达式")
        return float(actual)
    return float(operand)


def _power_value(base: float, exp: float) -> float:
    """计算幂运算 `base ** exp` 并拦截三类非法结果（7.50，由 `_arith_value` 的 `**` 分支调用）。

    - 底数 0 取负数次幂（Python 抛 `ZeroDivisionError`）→ `算术表达式幂运算中底数 0 不能取负数次幂（指数 -1.0）`；
    - 负底数配非整数指数（Python 得 `complex`）→ `算术表达式幂运算的结果不是实数（底数 -4.0，指数 0.5）`；
    - 溢出（`OverflowError` 或结果 `inf`）→ `算术表达式幂运算溢出（底数 4.0，指数 1000.0）`；
    其余返回 `float(base ** exp)`（`0.0 ** 0 == 1.0`、`(-1.0) ** 2 == 1.0` 按 Python 语义）。
    """
    try:
        result = base ** exp
    except ZeroDivisionError:
        raise ValueError(
            f"算术表达式幂运算中底数 0 不能取负数次幂（指数 {exp!r}）"
        ) from None
    except OverflowError:
        raise ValueError(
            f"算术表达式幂运算溢出（底数 {base!r}，指数 {exp!r}）"
        ) from None
    if isinstance(result, complex):
        raise ValueError(
            f"算术表达式幂运算的结果不是实数（底数 {base!r}，指数 {exp!r}）"
        )
    if isinstance(result, float) and not math.isfinite(result):
        raise ValueError(
            f"算术表达式幂运算溢出（底数 {base!r}，指数 {exp!r}）"
        )
    return float(result)


def _binary_value(op: str, left: float, right: float) -> float:
    """二元算术运算求值（7.59：由 `_arith_value` 的 `MetricBinary` 分支与常量折叠 `_fold_operand` 共用）。

    `left` / `right` 都已求成 `float`；`+` `-` `*` 按 Python 浮点语义；`/` 右侧为 0 报 `算术表达式除数不能为 0`；
    `//`（7.59）右侧为 0 报 `算术表达式整除的除数不能为 0`，其余返回 Python **向下取整**整除（`7.0 // 2.0 == 3.0`、
    `-7.0 // 2.0 == -4.0`、`7.0 // -2.0 == -4.0`、`7.5 // 2.5 == 3.0`）；`%` 右侧为 0 报 `算术表达式取模的除数不能为 0`；
    `**` 交给 `_power_value`。其它运算符（构造期已被 `FILTER_ARITH_OPS` 拦下）不会到这里。
    """
    if op == "+":
        return left + right
    if op == "-":
        return left - right
    if op == "*":
        return left * right
    if op == "/":
        if right == 0:
            raise ValueError("算术表达式除数不能为 0")
        return left / right
    if op == "//":
        if right == 0:
            raise ValueError("算术表达式整除的除数不能为 0")
        return left // right
    if op == "%":
        if right == 0:
            raise ValueError("算术表达式取模的除数不能为 0")
        return left % right
    return _power_value(left, right)


def _call_result(name: str, values: Sequence[float]) -> float:
    """标量函数求值（7.59：由 `_call_value` 与常量折叠 `_fold_operand` 共用）。

    `values` 已按实参顺序求成 `float`：`abs(x)`；`round(x)` = `float(round(x))`（银行家舍入）；`floor(x)` =
    `float(math.floor(x))`；`ceil(x)` = `float(math.ceil(x))`；`sqrt(x)`（负数报 `算术函数 'sqrt' 的参数不能为负，得到 -4.0`）；
    `min(a, b)` / `max(a, b)`；`clamp(x, lo, hi)`（`lo > hi` 报 `算术函数 'clamp' 的下界 5.0 不能大于上界 2.0`）。
    """
    if name == "abs":
        return abs(values[0])
    if name == "round":
        return float(round(values[0]))
    if name == "floor":
        return float(math.floor(values[0]))
    if name == "ceil":
        return float(math.ceil(values[0]))
    if name == "sqrt":
        value = values[0]
        if value < 0:
            raise ValueError(f"算术函数 'sqrt' 的参数不能为负，得到 {value!r}")
        return math.sqrt(value)
    if name == "min":
        return min(values[0], values[1])
    if name == "max":
        return max(values[0], values[1])
    value, low, high = values
    if low > high:
        raise ValueError(f"算术函数 'clamp' 的下界 {low!r} 不能大于上界 {high!r}")
    return min(max(value, low), high)


def _call_value(
    call: MetricCall,
    point: Any,
    metric_getter: Callable[[Any, str], Any],
    aggregates: Optional[Mapping[Any, Any]] = None,
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> float:
    """求标量函数子表达式 `MetricCall` 在 `point` 上的数值（7.48；7.49 起 `aggregates` 逐层透传给 `_arith_value`；7.56 起 `axis_getter` 也逐层透传）。

    实参先左后右递归 `_arith_value` 求成 `float`（左侧报错优先），再按 `call.name` 计算：`abs` / `round`（Python
    内置 round 的银行家舍入，`float(round(x))`）/ `floor` / `ceil` / `sqrt`（负数报
    `算术函数 'sqrt' 的参数不能为负，得到 ...`）/ `min` / `max` / `clamp`（`lo > hi` 报
    `算术函数 'clamp' 的下界 ... 不能大于上界 ...`）。
    """
    values = [_arith_value(arg, point, metric_getter, aggregates, axis_getter) for arg in call.args]
    return _call_result(call.name, values)


def _is_numeric_constant(value: Any) -> bool:
    """7.59：判断是否是数值常量（`int` / `float`，`bool` 不算）—— 常量折叠的判定口径。"""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_zero_constant(value: Any) -> bool:
    """7.61：判断是否是数值 `0`（`0` / `0.0` / `-0.0`，`bool` 不算）—— 代数化简「零」的判定口径。"""
    return _is_numeric_constant(value) and float(value) == 0.0


def _is_one_constant(value: Any) -> bool:
    """7.61：判断是否是数值 `1`（`1` / `1.0`，`bool` 不算）—— 代数化简「一」的判定口径。"""
    return _is_numeric_constant(value) and float(value) == 1.0


def _is_minus_one_constant(value: Any) -> bool:
    """7.62：判断是否是数值 `-1`（`-1` / `-1.0`，`bool` 不算）—— 代数化简「乘除 -1 改写」的判定口径。"""
    return _is_numeric_constant(value) and float(value) == -1.0


def _negate_operand(node: Any) -> Any:
    """7.62：构造 `-node` —— 内层已是 `MetricNeg` 时直接消去双重取反（返回其操作数原对象），否则返回 `MetricNeg(node)`。"""
    if isinstance(node, MetricNeg):
        return node.operand
    return MetricNeg(node)


def _simplify_binary(op: str, left: Any, right: Any) -> Any:
    """7.61/7.62：含指标名的代数化简（`MetricBinary` 两侧都已经 `_fold_operand` 之后的子式 → 化简结果；无规则可用返回 `None`）。

    只在 `_fold_operand` 的「两侧不都是数值常量」分支命中（两侧都是常量时 `_binary_value` 常量求值优先，如 `0 + 0` → `0.0`）；
    规则 15 条（7.61 的 12 条 + 7.62 的「乘除 -1 改写」3 条），分三类：

    - **恒等（7 条，保留操作数原对象）**：`x + 0 → x`、`0 + x → x`、`x - 0 → x`、`x * 1 → x`、`1 * x → x`、`x / 1 → x`、`x ** 1 → x`
      （`0` / `1` 由 `_is_zero_constant` / `_is_one_constant` 判定：`int` / `float` 且 `float(v) == 0.0` 或 `== 1.0`，`bool` 不算，`-0.0` 算零）；
    - **常量化（4 条，丢弃操作数，返回 `float`）**：`x - x → 0.0`（两侧节点相等 `left == right`）、`x * 0 → 0.0`、`0 * x → 0.0`、`x ** 0 → 1.0`；
    - **改写（4 条，经 `_negate_operand` 构造 `-x`）**：`0 - x → -x`（`0.0 - x` 数值等价于 `-x`）、`x * (-1) → -x`、`(-1) * x → -x`、
      `x / (-1) → -x`（`-1` 由 `_is_minus_one_constant` 判定：`int` / `float` 且 `float(v) == -1.0`，`bool` 不算）；
      `_negate_operand(x)` 在 `x` 本身是 `MetricNeg(y)` 时直接消去双重取反返回 `y` 原对象（`0 - (0 - kills)` → `"kills"`、
      `(kills * -1) * -1` → `"kills"`、`(kills / -1) * -1` → `"kills"`），否则返回 `MetricNeg(x)`。

    边界（有意不做）：`x / x`、`0 / x`、`0 // x`、`x // 1`、`x % 1`、`x % x` 不化简（7.62 复核：`//` / `%` 在浮点下不是恒等 ——
    `2.7 // 1 == 2.0`、`2.7 % 1 == 0.7`；`x / x` / `0 / x` / `0 // x` / `x % x` 在 `x == 0` 时是除零报错，折成常量会把报错吞掉；
    `0 % x` 在负除数时结果不为 `0`）；`x * (-2)` / `(-1) / x` / `x ** -1` / `x + 1` / `x - 1` / `x * 2` / `x ** 2` 等非恒等不改写。
    双重取反由 `_negate_operand` 与本模块 `MetricNeg` 分支（`_fold_operand`）消去，`MetricCall` 的幂等 / 同参消去见 `_simplify_call`；
    `MetricCompare` 两侧常量仍不折成布尔；不做公共子表达式消除。

    恒等类保留 `x`（`x` 的未知指标 / `None` / 除零等求值期报错照旧）；常量化类丢弃 `x`（这些报错不再触发）；改写类（`0 - x` 与乘除 `-1`）
    仍对 `x` 求值（`-x` 求值即对 `x` 求值后取负）。
    """
    if op == "+":
        if _is_zero_constant(right):
            return left
        if _is_zero_constant(left):
            return right
        return None
    if op == "-":
        if _is_zero_constant(right):
            return left
        if left == right:
            return 0.0
        if _is_zero_constant(left):
            return _negate_operand(right)
        return None
    if op == "*":
        if _is_one_constant(right):
            return left
        if _is_one_constant(left):
            return right
        if _is_zero_constant(right) or _is_zero_constant(left):
            return 0.0
        if _is_minus_one_constant(right):
            return _negate_operand(left)
        if _is_minus_one_constant(left):
            return _negate_operand(right)
        return None
    if op == "/":
        if _is_one_constant(right):
            return left
        if _is_minus_one_constant(right):
            return _negate_operand(left)
        return None
    if op == "**":
        if _is_one_constant(right):
            return left
        if _is_zero_constant(right):
            return 1.0
        return None
    return None


_INT_CALL_NAMES = ("round", "floor", "ceil")
_NEGATED_INT_CALL_NAMES = {"round": "round", "floor": "ceil", "ceil": "floor"}
_SAME_ARG_CALL_NAMES = ("min", "max")
_NEGATED_PAIR_CALL_NAMES = {"min": "max", "max": "min"}


def _simplify_call(name: str, args: Tuple[Any, ...]) -> Any:
    """7.62/7.63：含指标名的标量函数化简（`MetricCall` 的实参都已 `_fold_operand`、且不是「全部实参都是数值常量」的常量求值路径 → 化简结果；无规则返回 `None`）。

    只在 `_fold_operand` 的 `MetricCall` 分支常量求值之后调用；18 条规则（7.62 的 6 条 + 7.63 新增的 12 条）都精确保持求值结果、并保留实参自身的求值期报错
    （返回的节点仍含实参，实参照旧被求值；改写出的新调用都经 `_fold_operand` 再归一到不动点，保证 `fold_constants` 幂等）：

    - **整数值吸收（10 条，保留内层调用原对象 `is`）**：`abs(abs(x)) → abs(x)`；`round` / `floor` / `ceil` 三者的结果都是整数值 `float`，
      外层再套 `round` / `floor` / `ceil` 中任意一个都不变 —— `round(round(x))` / `round(floor(x))` / `round(ceil(x))` / `floor(round(x))` /
      `floor(floor(x))` / `floor(ceil(x))` / `ceil(round(x))` / `ceil(floor(x))` / `ceil(ceil(x))` 均 → 内层调用本身；
      `abs` 不在整数值函数集合里，`abs(floor(x))` / `floor(abs(x))` 不吸收；
    - **负号外提 / 偶函数（4 条）**：`abs(MetricNeg(x)) → abs(x)`（`abs` 是偶函数）；`round(MetricNeg(x)) → MetricNeg(round(x))`（银行家舍入对称）、
      `floor(MetricNeg(x)) → MetricNeg(ceil(x))`、`ceil(MetricNeg(x)) → MetricNeg(floor(x))`（结果经 `_fold_operand` 归一，如 `round(-floor(x))` → `-floor(x)`）；
    - **同参消去（2 条，保留第一个实参原对象）**：`min(x, x) → x`、`max(x, x) → x`（两个实参 `==` 相等，等值不同对象也消去，返回 `args[0]`；先于同负号规则命中）；
    - **同负号改极大 / 极小（2 条）**：`min(MetricNeg(a), MetricNeg(b)) → MetricNeg(max(a, b))`、`max(MetricNeg(a), MetricNeg(b)) → MetricNeg(min(a, b))`
      （负号做保序反同构，两侧都带 `MetricNeg` 才改写；结果同样经 `_fold_operand` 归一，如 `a == b` 时 `max(a, a)` 再消去成 `MetricNeg(a)`）。

    边界（有意不做）：`sqrt` / `clamp` 不改写（`sqrt(-x)` 对 `x > 0` 是报错、`sqrt(sqrt(x))` 不是恒等；`clamp` 三参无规则）；只有一侧带负号的 `min(-a, b)` / `max(b, -a)` 不改写；
    全部实参为数值常量时仍常量求值优先（`abs(abs(-3))` → `3.0`、`floor(-2.5)` → `-3.0`、`ceil(-2.5)` → `-2.0`、`min(-2, -5)` → `-5.0`、`min(2, 2)` → `2.0`）。
    """
    if len(args) == 1:
        inner = args[0]
        if isinstance(inner, MetricCall):
            if name == "abs" and inner.name == "abs":
                return inner
            if name in _INT_CALL_NAMES and inner.name in _INT_CALL_NAMES:
                return inner
            return None
        if isinstance(inner, MetricNeg):
            if name == "abs":
                return _fold_operand(MetricCall("abs", inner.operand))
            if name in _INT_CALL_NAMES:
                partner = _NEGATED_INT_CALL_NAMES[name]
                return _fold_operand(MetricNeg(MetricCall(partner, inner.operand)))
            return None
        return None
    if len(args) == 2 and name in _SAME_ARG_CALL_NAMES:
        first, second = args
        if first == second:
            return first
        if isinstance(first, MetricNeg) and isinstance(second, MetricNeg):
            partner = _NEGATED_PAIR_CALL_NAMES[name]
            return _fold_operand(MetricNeg(MetricCall(partner, first.operand, second.operand)))
    return None


def _fold_aggregate_input(metric: Any) -> Any:
    """7.59：折叠聚合类节点的输入（`MetricAggregate` / `MetricQuantile` / 四类分组节点的 `metric`）。

    指标名（`str`）原样返回；表达式只折叠内部子式（`_fold_operand`），但若整个输入折成数值常量（如 `abs(-3)` → `3.0`）
    则**原样返回原表达式**（聚合输入必须是指标名或表达式，不允许退化成数值常量）。

    7.61 起内部子式的代数化简同样生效：化简成指标名会被采纳（`MetricBinary("+", "kills", 0)` → `"kills"`，于是一元聚合 / 分组聚合的输入
    可以写 `kills * 1` / `kills + 0`）；若化简 / 折叠后整个输入成了数值常量（`MetricBinary("*", "kills", 0)` → `0.0`、`abs(-3)` → `3.0`）
    仍原样返回原表达式（聚合输入不整体折成常量）。

    7.62 起化简还覆盖「乘除 -1」「双重取反」「标量函数幂等 / 同参消去」：`avg_by(g, kills * -1)` 的输入化简成 `MetricNeg("kills")`
    （采纳，按 `-kills` 逐点求值）、`avg(MetricNeg(MetricNeg("kills")))` 的输入化简成 `"kills"`、`avg(min(kills, kills))` 的输入化简成 `"kills"`；
    若化简结果成了数值常量仍原样保留原表达式。

    7.63 起跨函数改写 / 整数值吸收同样生效：`avg_by(g, abs(kills * -1))` 的输入化简成 `MetricCall("abs", "kills")`、
    `avg(floor(kills * -1))` → `MetricAggregate("avg", MetricNeg(MetricCall("ceil", "kills")))`、`avg(round(floor(kills)))` → `MetricAggregate("avg", MetricCall("floor", "kills"))`。

    7.64 起输入为四类分组节点（可再聚合）时同样走 `_fold_operand` 折它的内部输入：`avg(avg_by(g, kills * 1))` → `avg(avg_by(g, kills))`、
    `avg(avg_by(g, abs(kills * -1)))` → `avg(avg_by(g, abs(kills)))`（嵌套结构保持，不会折成常量）。
    """
    if isinstance(metric, str):
        return metric
    folded = _fold_operand(metric)
    if _is_numeric_constant(folded):
        return metric
    return folded


def _fold_operand(node: Any) -> Any:
    """7.59：算术操作数 / 聚合节点的常量折叠（自底向上；未变化时返回原对象）。

    - `MetricBinary`：先折两侧；两侧都是数值常量时用 `_binary_value` 求值，结果有限则返回该 `float`（否则保持节点不折叠，
      让报错留在求值期；`_binary_value` 抛 `ValueError` / `OverflowError` / `ZeroDivisionError` 同样不折叠）；
      再走代数化简 `_simplify_binary`（7.61：恒等 `x + 0 / 0 + x / x - 0 / x * 1 / 1 * x / x / 1 / x ** 1 → x`、常量化
      `x - x / x * 0 / 0 * x → 0.0` 与 `x ** 0 → 1.0`、改写 `0 - x → MetricNeg(x)`；7.62 增改写 `x * (-1)` / `(-1) * x` / `x / (-1) → MetricNeg(x)`，
      改写统一走 `_negate_operand`：`x` 是 `MetricNeg` 时直接消去双重取反；恒等类保留 `x` 的求值期报错，常量化类丢弃）；
    - `MetricCall`：先折各实参；全部是数值常量时用 `_call_result` 求值（同上，报错 / 非有限保持不折叠）；再走 `_simplify_call(name, args)`
      （7.62：一元幂等 `abs(abs(x)) / round(round(x)) / floor(floor(x)) / ceil(ceil(x))` → 内层同名调用原对象、同参消去 `min(x, x) / max(x, x) → x`；
      7.63：整数值吸收 `round / floor / ceil` 互套与 `abs(abs(x))` → 内层调用原对象、负号外提 `abs(-x) → abs(x)` / `round(-x) → -round(x)` / `floor(-x) → -ceil(x)` /
      `ceil(-x) → -floor(x)`、同负号 `min(-a, -b) → -max(a, b)` / `max(-a, -b) → -min(a, b)`）；
    - `MetricNeg`：先折内层；数值常量取 `-float(inner)`（`MetricNeg(0)` → `-0.0`、`MetricNeg(-2.5)` → `2.5`）；内层折完是 `MetricNeg` 时
      7.62 直接消去双重取反返回 `inner.operand`（`MetricNeg(MetricNeg("kills"))` → `"kills"`、`-(0 - kills)` → `"kills"`、三层取反 → `MetricNeg("kills")`）；
    - 聚合类节点：`metric` 走 `_fold_aggregate_input`（不把整个输入折成常量），`weight` 走 `_fold_operand`（可折成常量）；
    - 其它（指标名 / 常量 / 过滤表达式节点）原样返回。
    """
    if isinstance(node, MetricBinary):
        left = _fold_operand(node.left)
        right = _fold_operand(node.right)
        if _is_numeric_constant(left) and _is_numeric_constant(right):
            try:
                value = _binary_value(node.op, float(left), float(right))
            except (ValueError, OverflowError, ZeroDivisionError):
                value = None
            if value is not None and math.isfinite(value):
                return value
        simplified = _simplify_binary(node.op, left, right)
        if simplified is not None:
            return simplified
        if left is node.left and right is node.right:
            return node
        return MetricBinary(node.op, left, right)
    if isinstance(node, MetricCall):
        args = tuple(_fold_operand(arg) for arg in node.args)
        if all(_is_numeric_constant(arg) for arg in args):
            try:
                value = _call_result(node.name, [float(arg) for arg in args])
            except (ValueError, OverflowError, ZeroDivisionError):
                value = None
            if value is not None and math.isfinite(value):
                return value
        simplified = _simplify_call(node.name, args)
        if simplified is not None:
            return simplified
        if all(a is b for a, b in zip(args, node.args)):
            return node
        return MetricCall(node.name, *args)
    if isinstance(node, MetricNeg):
        inner = _fold_operand(node.operand)
        if _is_numeric_constant(inner):
            value = -float(inner)
            if math.isfinite(value):
                return value
        if isinstance(inner, MetricNeg):
            return inner.operand
        if inner is node.operand:
            return node
        return MetricNeg(inner)
    if isinstance(node, MetricAggregate):
        metric = _fold_aggregate_input(node.metric)
        return node if metric is node.metric else MetricAggregate(node.name, metric)
    if isinstance(node, MetricQuantile):
        metric = _fold_aggregate_input(node.metric)
        return node if metric is node.metric else MetricQuantile(metric, node.q)
    if isinstance(node, MetricWeighted):
        metric = _fold_aggregate_input(node.metric)
        weight = _fold_operand(node.weight)
        if metric is node.metric and weight is node.weight:
            return node
        return MetricWeighted(node.name, metric, weight)
    if isinstance(node, MetricGroupAggregate):
        metric = _fold_aggregate_input(node.metric)
        return node if metric is node.metric else MetricGroupAggregate(node.name, node.axis, metric)
    if isinstance(node, MetricGroupQuantile):
        metric = _fold_aggregate_input(node.metric)
        return node if metric is node.metric else MetricGroupQuantile(node.axis, metric, node.q)
    if isinstance(node, MetricGroupWeightedQuantile):
        metric = _fold_aggregate_input(node.metric)
        weight = _fold_operand(node.weight)
        if metric is node.metric and weight is node.weight:
            return node
        return MetricGroupWeightedQuantile(node.axis, metric, weight, node.q)
    if isinstance(node, MetricGroupWeighted):
        metric = _fold_aggregate_input(node.metric)
        weight = _fold_operand(node.weight)
        if metric is node.metric and weight is node.weight:
            return node
        return MetricGroupWeighted(node.name, node.axis, metric, weight)
    return node


def _fold_metric_slot(metric: Any) -> Any:
    """7.68：谓词指标位（`MetricWhere` / `MetricBetween` 的 `metric`）的折叠 —— 指标名原样返回（`is`）；表达式节点走 `_fold_operand`，
    折成 `str` 指标名或表达式节点（`_is_metric_expr`）时采纳（`kills * 1` → `"kills"`、`-(-kills)` → `"kills"`、`abs(kills * -1)` → `abs(kills)`、
    `avg(kills * 1)` → `avg(kills)`），折成数值常量（如 `kills - kills` → `0.0`、`kills * 0` → `0.0`、`kills ** 0` → `1.0`）时保持原节点不折叠 ——
    谓词指标位不接受裸数值常量（`MetricWhere(0.0, ...)` 仍报 `指标名必须是非空字符串，得到 0.0`），求值期逐点 `_arith_value` 仍得同一常量
    （含操作数的报错语义：`kills` 为 `None` 仍报 `指标 'kills' 在该点为 None，不能用于算术表达式`）。
    7.70 起五个语法糖节点（`MetricBetween` + 四个字符串语法糖）的指标位都走本函数折叠（如 `MetricContains(MetricBinary("+", "name", 0), "x")`
    折成 `MetricContains("name", "x")`）。"""
    if isinstance(metric, str):
        return metric
    folded = _fold_operand(metric)
    if isinstance(folded, str) or _is_metric_expr(folded):
        return folded
    return metric


def _fold_constants_expr(expr: Any) -> Any:
    """7.59：折叠过滤表达式树里的算术常量（`normalize_filter` 归一时自动调用；未变化时返回原对象）。

    7.61 起 `MetricCompare` 两侧的 `_fold_operand` 还包含含指标名的代数化简（如 `(kills * 1) >= 1` → `kills >= 1`、
    `(0 - kills) >= 0` → `-kills >= 0`、`(kills - kills) == 0` → `0.0 == 0`），常量求值仍优先于化简。
    7.62 起还包含「乘除 -1」「双重取反消去」「标量函数幂等 / 同参消去」（`(kills * -1) >= -2` → `-kills >= -2`、
    `(0 - (0 - kills)) == 2` → `kills == 2`、`min(kills, kills) >= 2` → `kills >= 2`、`abs(abs(kills)) > 3` → `abs(kills) > 3`）。
    7.63 起还包含标量函数跨函数改写与整数值吸收（`abs(kills * -1) >= 1` → `abs(kills) >= 1`、`round(kills * -1) <= -2` → `-round(kills) <= -2`、
    `min(kills * -1, steps * -1) <= -8` → `-max(kills, steps) <= -8`、`round(floor(steps)) >= 5` → `floor(steps) >= 5`）。
    7.64 起嵌套聚合输入里的表达式同样折叠（`avg(avg_by(g, kills * 1)) >= 5` → `avg(avg_by(g, kills)) >= 5`），折叠结果仍是嵌套节点（不会退化成常量）。

    - `None` → 原样返回；
    - 7.68 起 `MetricWhere` / `MetricBetween`：指标位走 `_fold_metric_slot`（`str` 原样；节点 `_fold_operand` 折成 `str` 或表达式节点才采纳，
      折成数值常量保持原节点），变了才重建（`MetricWhere(m, op, value)` / `MetricBetween(m, low, high)`）；
    - 7.70 起四个字符串语法糖 `MetricContains` / `MetricStartswith` / `MetricEndswith` / `MetricRegex` 的指标位同样走 `_fold_metric_slot`
      （变为 `str` 指标名或折叠后的表达式节点才重建，如 `MetricBinary("+", "name", 0)` → `"name"`、`MetricNeg(MetricNeg("name"))` → `"name"`；
      未变化返回原对象 `is`）；
    - `MetricCompare`：两侧走 `_fold_operand`（折成 `float` 或保留节点）；两侧都没变时返回原节点；
    - `MetricNot`：递归折 `child`，变了才重建 `MetricNot(child)`；`MetricAll` / `MetricAny`：逐个折孩子，都没变时返回原节点；
    - 其它（不应出现的类型）原样返回。
    """
    if expr is None:
        return expr
    if isinstance(expr, MetricWhere):
        metric = _fold_metric_slot(expr.metric)
        return expr if metric is expr.metric else MetricWhere(metric, expr.op, expr.value)
    if isinstance(expr, MetricBetween):
        metric = _fold_metric_slot(expr.metric)
        return expr if metric is expr.metric else MetricBetween(metric, expr.low, expr.high)
    if isinstance(expr, MetricContains):
        metric = _fold_metric_slot(expr.metric)
        return expr if metric is expr.metric else MetricContains(metric, expr.text)
    if isinstance(expr, MetricStartswith):
        metric = _fold_metric_slot(expr.metric)
        return expr if metric is expr.metric else MetricStartswith(metric, expr.text)
    if isinstance(expr, MetricEndswith):
        metric = _fold_metric_slot(expr.metric)
        return expr if metric is expr.metric else MetricEndswith(metric, expr.text)
    if isinstance(expr, MetricRegex):
        metric = _fold_metric_slot(expr.metric)
        return expr if metric is expr.metric else MetricRegex(metric, expr.pattern)
    if isinstance(expr, MetricCompare):
        left = _fold_operand(expr.left)
        right = _fold_operand(expr.right)
        if left is expr.left and right is expr.right:
            return expr
        return MetricCompare(left, expr.op, right)
    if isinstance(expr, MetricNot):
        child = _fold_constants_expr(expr.child)
        if child is expr.child:
            return expr
        return MetricNot(child)
    if isinstance(expr, (MetricAll, MetricAny)):
        children = tuple(_fold_constants_expr(child) for child in expr.children)
        if all(a is b for a, b in zip(children, expr.children)):
            return expr
        return type(expr)(children)
    return expr


def fold_constants(node: Any) -> Any:
    """常量折叠公开入口（7.59）：把算术子表达式里的常量部分折成 `float`（幂等；未变化时返回原对象）。

    - 数值常量（`int` / `float`，`bool` 不算）原样返回；
    - 算术操作数（`MetricBinary` / `MetricCall` / `MetricNeg`）与聚合节点（`MetricAggregate` / `MetricQuantile` /
      `MetricWeighted` / 四类按轴分组节点）走 `_fold_operand`：两侧都是数值常量的 `MetricBinary` / 全部实参为数值常量的
      `MetricCall` / 数值常量的 `MetricNeg` 折成 `float`（如 `MetricBinary("+", 1, 2)` → `3.0`、`MetricBinary("//", 7, 2)` → `3.0`、
      `MetricCall("abs", -3)` → `3.0`、`MetricNeg(2.5)` → `-2.5`）；聚合类节点的 `metric` 输入不整体折成常量（`_fold_aggregate_input`），
      `weight` 可折成常量；求值报错或结果非有限（如 `1 / 0`、`sqrt(-4)`、`clamp(1, 5, 2)`、`1e308 * 10`）的节点保持不折叠；
    - 其余（`None` / `MetricWhere` / 五个语法糖节点 / `MetricCompare` / `MetricNot` / `MetricAll` / `MetricAny` / 原始映射 / 序列写法）
      先经 `normalize_filter` 归一（归一本身已自动折叠）再返回；`normalize_filter` 的合法性校验照旧（如 `fold_constants([])` → `None`）；
      整棵树里没有可折叠常量时返回原对象（`fold_constants(MetricCompare("kills", ">=", 1))` 返回同一对象）。

    7.61 起 `_fold_operand` 的 `MetricBinary` 分支还做含指标名的代数化简（`_simplify_binary` 12 条规则）：恒等
    `kills + 0 / 0 + kills / kills - 0 / kills * 1 / 1 * kills / kills / 1 / kills ** 1` → `"kills"`（保留操作数原对象，求值期报错照旧）、
    常量化 `kills - kills / kills * 0 / 0 * kills` → `0.0`、`kills ** 0` → `1.0`（丢弃操作数，原操作数的未知指标 / `None` / 除零报错不再触发）、
    改写 `0 - kills` → `MetricNeg("kills")`；两侧都是数值常量时仍常量求值优先；`x / x` / `0 / x` / `x // 1` / `x % 1` 不做（浮点下非恒等 /
    要保留除零报错），公共子表达式消除不做；`MetricCompare` 两侧常量仍不折成布尔；幂等（化简后的结果再折返回同一对象）。

    7.62 起化简扩展三处（`_simplify_binary` 12 → 15 条 + `_simplify_call` 6 条 + `MetricNeg` 分支消去双重取反）：
    - 乘除 `-1` 改写：`kills * -1` / `-1 * kills` / `kills / -1` → `MetricNeg("kills")`（仍对 `kills` 求值，未知指标 / `None` 报错照旧）；
    - 双重取反消去：`MetricNeg(MetricNeg(x))` → `x`（`0 - (0 - kills)` → `"kills"`、`(kills * -1) * -1` → `"kills"`、`-(0 - kills)` → `"kills"`；
      `MetricNeg(MetricNeg(3))` 仍常量折成 `3.0`）；直接构造的 `MetricNeg(MetricNeg("kills"))` 描述仍是 `-(-kills)`；
    - 标量函数化简（`_simplify_call`）：`abs(abs(kills))` / `round(round(kills))` / `floor(floor(kills))` / `ceil(ceil(kills))` → 内层同名调用原对象、
      `min(kills, kills)` / `max(kills, kills)` → `"kills"`（保留实参求值期报错；全部实参为数值常量仍常量求值优先 `abs(abs(-3))` → `3.0`、`min(2, 2)` → `2.0`）。
    """
    if _is_numeric_constant(node):
        return node
    if isinstance(
        node,
        (
            MetricBinary,
            MetricCall,
            MetricNeg,
            MetricAggregate,
            MetricQuantile,
            MetricWeighted,
            MetricGroupAggregate,
            MetricGroupQuantile,
            MetricGroupWeightedQuantile,
            MetricGroupWeighted,
        ),
    ):
        return _fold_operand(node)
    return _fold_constants_expr(normalize_filter(node))


def nearest_rank_percentile(numbers: Iterable[Any], q: int) -> float:
    """最近秩分位（7.52）：对数值序列 `numbers` 求第 `q` 百分位（通用 `quantile(x, q)` 的最近秩版，供 `p50 / p90 / p95` 聚合与 7.53 的 `MetricQuantile` 节点共用）。

    - `q`：1 ~ 100 的整数（`bool` 不算），否则报 `分位 q 必须是 1 ~ 100 的整数，得到 ...`；
    - `numbers`：任意可迭代的数值序列（`int` / `float`；`bool` / 非数值 / `NaN` 报 `分位序列里的取值 ... 不是数值`，
      空序列报 `分位序列不能为空`），不改入参；
    - 算法：把数值 `float` 化后升序排序，`rank = (q * n + 99) // 100`（整数运算 = `ceil(q * n / 100)`，1 起计，避开
      `q / 100 * n` 的浮点误差），返回 `ordered[rank - 1]`（`float`）；`q == 50` 在偶数个时取较小的中间数（下中位数，
      与 `median` 的中间两数平均不同）、`q == 90` 即 `p90`、`q == 95` 在 `n <= 19` 时等于最大值（`n == 20` 取第 19 小）。
    """
    if isinstance(q, bool) or not isinstance(q, int) or q < 1 or q > 100:
        raise ValueError(f"分位 q 必须是 1 ~ 100 的整数，得到 {q!r}")
    values: List[float] = []
    for item in numbers:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise ValueError(f"分位序列里的取值 {item!r} 不是数值")
        if isinstance(item, float) and math.isnan(item):
            raise ValueError(f"分位序列里的取值 {item!r} 不是数值")
        values.append(float(item))
    if not values:
        raise ValueError("分位序列不能为空")
    ordered = sorted(values)
    rank = (q * len(ordered) + 99) // 100
    return ordered[rank - 1]


def _collect_numbers(
    metric: str,
    points: Sequence[Any],
    metric_getter: Callable[[Any, str], Any],
) -> List[float]:
    """收集候选点集上某指标的数值（7.53 起由 `_aggregate_value` 与 `_quantile_value` 共用，取值口径与 7.49 ~ 7.52 不变）。

    跳过取值为 `None` 的点；`bool` 报 `指标 'flag' 的取值 True 是 bool，不能用算术表达式`、非数值报
    `指标 'text' 的取值 'x' 不是数值，不能用算术表达式`、`NaN` 报 `指标 'nan' 在该点为 NaN，不能用于算术表达式`；
    返回按候选点顺序排列的 `float` 列表（可能为空，空列表由调用方决定报错文案）。

    7.54 起只处理指标名输入（`str`）；聚合的逐点表达式输入由 `_collect_operand_numbers` 处理。
    """
    numbers: List[float] = []
    for point in points:
        actual = metric_getter(point, metric)
        if actual is None:
            continue
        if isinstance(actual, bool):
            raise ValueError(f"指标 {metric!r} 的取值 {actual!r} 是 bool，不能用算术表达式")
        if not isinstance(actual, (int, float)):
            raise ValueError(f"指标 {metric!r} 的取值 {actual!r} 不是数值，不能用算术表达式")
        if isinstance(actual, float) and math.isnan(actual):
            raise ValueError(f"指标 {metric!r} 在该点为 NaN，不能用于算术表达式")
        numbers.append(float(actual))
    return numbers


def _aggregate_subject(metric: Any) -> str:
    """7.54：聚合取值报错文案里的主语 —— 指标名输入 `指标 'nil'`（旧文案逐字不变），表达式输入 `表达式 (kills - reclaimed)`。"""
    if isinstance(metric, str):
        return f"指标 {metric!r}"
    return f"表达式 {_describe_arith(metric)}"


def point_axis(point: Any, axis: str) -> Any:
    """读取点在分组轴 `axis` 上的取值（7.56）：`filter_by_metrics` / `compute_aggregates` 的默认 `axis_getter`。

    - 取 `point.params[axis]`（`params` 需是 `Mapping`，与 `narrow_axis_values` 读 `point.params[轴名]` 同口径）；
    - 点没有 `params` 映射报 `点没有分组轴参数（params），无法按轴 'g' 分组（请通过 axis_getter 指定）`；
    - `params` 里没有该轴报 `未知分组轴 'nope'（该点有轴: 'n', 'g', 'h'）`（按 `params` 键顺序列出）；
    - 报告类（`cost_benefit` / `memcg_cost_benefit` / `memcg_global_cost_benefit`）的 `filter_grid` 把 `(行, 点)` 对传给
      `filter_by_metrics`，以 `axis_getter=lambda pair, axis: point_axis(pair[1], axis)` 复用本函数读点上的轴取值。
    """
    params = getattr(point, "params", None)
    if not isinstance(params, Mapping):
        raise ValueError(
            f"点没有分组轴参数（params），无法按轴 {axis!r} 分组（请通过 axis_getter 指定）"
        )
    if axis not in params:
        available = ", ".join(repr(key) for key in params)
        raise ValueError(f"未知分组轴 {axis!r}（该点有轴: {available}）")
    return params[axis]


def _group_label(axis: Any, key: Any) -> str:
    """7.56：分组聚合报错文案里的组标签 —— `轴 'g' = 'A' 这一组`；7.60 起轴 / 键可以是元组：`轴 ('g', 'h') = ('A', 1) 这一组`。"""
    return f"轴 {axis!r} = {key!r} 这一组"


def _point_group_key(
    point: Any,
    axis: Any,
    axis_getter: Callable[[Any, str], Any],
) -> Any:
    """7.60：点 `point` 在分组轴 `axis`（单轴 `str` 或轴元组 `tuple[str, ...]`）上的分组键（`_partition_by_axis` 与 `_arith_value` 共用）。

    - 单轴 `str`：直接返回 `axis_getter(point, axis)`（标量，7.56 起口径不变）；
    - 轴元组（多轴分组 `g × h × ...`）：按轴顺序对每个轴名调用 `axis_getter(point, 轴名)`，返回取值元组 `(v1, v2, ...)`；
    - 每个分量都校验可哈希（`list` / `dict` 等不可哈希取值报 `分组轴 'h' 的取值 ['x'] 不是可哈希的标量，无法分组`，按轴顺序先出现的先报；
      单轴同样校验，文案与 7.56 逐字一致）。
    """
    if not isinstance(axis, tuple):
        key = axis_getter(point, axis)
        try:
            hash(key)
        except TypeError:
            raise ValueError(
                f"分组轴 {axis!r} 的取值 {key!r} 不是可哈希的标量，无法分组"
            ) from None
        return key
    values = []
    for name in axis:
        value = axis_getter(point, name)
        try:
            hash(value)
        except TypeError:
            raise ValueError(
                f"分组轴 {name!r} 的取值 {value!r} 不是可哈希的标量，无法分组"
            ) from None
        values.append(value)
    return tuple(values)


def _partition_by_axis(
    points: Sequence[Any],
    axis: Any,
    axis_getter: Callable[[Any, str], Any],
) -> Dict[Any, List[Any]]:
    """7.56：按 `_point_group_key(point, axis, axis_getter)` 的取值把候选点集分区（字典保序：键按组首次出现顺序、组内按候选点顺序）。

    `axis` 为单轴 `str` 时键是该轴取值标量；7.60 起 `axis` 可以是轴元组 `('g', 'h')`（多轴分组），键是按轴顺序的取值元组
    `(v1, v2, ...)`；轴取值不可哈希（如 `list` / `dict`）报 `分组轴 'g' 的取值 ['x'] 不是可哈希的标量，无法分组`。
    """
    groups: Dict[Any, List[Any]] = {}
    for point in points:
        key = _point_group_key(point, axis, axis_getter)
        bucket = groups.get(key)
        if bucket is None:
            groups[key] = [point]
        else:
            bucket.append(point)
    return groups


def _collect_operand_numbers(
    value: Any,
    points: Sequence[Any],
    metric_getter: Callable[[Any, str], Any],
    aggregates: Optional[Mapping[Any, Any]] = None,
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> List[float]:
    """收集聚合输入在候选点集上的数值（7.54，`_aggregate_value` 与 `_quantile_value` 共用）。

    - 指标名输入（`str`）：走 `_collect_numbers`（跳过 `None`，`bool` / 非数值 / `NaN` 沿用 7.47 文案），口径与 7.49 ~ 7.53 一致；
    - 逐点表达式输入（`MetricBinary` / `MetricCall` / `MetricNeg`，7.64 起还可含四类分组节点）：对每个候选点调用
      `_arith_value(value, point, metric_getter, aggregates, axis_getter)`，**不跳过** `None`——`None` 报
      `指标 'kills' 在该点为 None，不能用于算术表达式`，`bool` / 非数值 / `NaN` / 除零等沿用 7.47 ~ 7.50 算术文案；
      返回按候选点顺序排列的 `float` 列表（长度恒等于 `len(points)`）；
    - 7.64 起 `aggregates` / `axis_getter` 由 `compute_aggregates` 经各求值函数透传，供表达式里的内层分组节点按点查组值表
      （`aggregates` 为 `None` 时内层分组节点报 `分组聚合 avg_by(g, kills) 需要在候选点集上求值（请通过 filter_by_metrics / compute_aggregates 使用）`）。
    """
    if isinstance(value, str):
        return _collect_numbers(value, points, metric_getter)
    return [
        _arith_value(value, point, metric_getter, aggregates, axis_getter) for point in points
    ]


def _quantile_value(
    node: MetricQuantile,
    points: Sequence[Any],
    metric_getter: Callable[[Any, str], Any],
    aggregates: Optional[Mapping[Any, Any]] = None,
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> float:
    """在候选点集 `points` 上求一个 `MetricQuantile` 的值（7.53，由 `compute_aggregates` 调用）。

    取值口径与 `_aggregate_value` 相同（7.54 起经 `_collect_operand_numbers`：指标名输入走 `_collect_numbers` 跳过 `None`，
    逐点表达式输入逐点走 `_arith_value` 不跳过 `None`；`bool` / 非数值 / `NaN` 沿用 7.47 文案），
    一个数值都没有报 `聚合函数 'quantile' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）`（表达式输入为
    `聚合函数 'quantile' 的表达式 (kills - reclaimed) 在候选点集里没有任何数值（共 0 个点）`）；
    然后返回 `nearest_rank_percentile(numbers, node.q)`（`rank = (q * n + 99) // 100`，升序后第 `rank - 1` 个，恒为 `float`）。
    7.64 起 `aggregates` / `axis_getter` 透传给 `_collect_operand_numbers`，输入里可含内层分组节点（取其逐点组值）。
    """
    numbers = _collect_operand_numbers(node.metric, points, metric_getter, aggregates, axis_getter)
    if not numbers:
        raise ValueError(
            f"聚合函数 'quantile' 的{_aggregate_subject(node.metric)} 在候选点集里没有任何数值"
            f"（共 {len(points)} 个点）"
        )
    return nearest_rank_percentile(numbers, node.q)


def _aggregate_value(
    node: MetricAggregate,
    points: Sequence[Any],
    metric_getter: Callable[[Any, str], Any],
    aggregates: Optional[Mapping[Any, Any]] = None,
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> float:
    """在候选点集 `points` 上求一个 `MetricAggregate` 的值（7.49，由 `compute_aggregates` 调用）。

    - `count`：统计 `metric_getter(point, node.metric)` 不为 `None` 的点数（不要求数值），任何取值报错原样抛出，
      空候选集返回 `0.0`；
    - `min / max / sum / avg / median / p90 / std / p50 / p95 / std_s`：跳过取值为 `None` 的点；`bool` / 非数值 / `NaN` 报与 `_arith_value`
      相同的 7.47 文案（`指标 'flag' 的取值 True 是 bool，不能用算术表达式` / `指标 'text' 的取值 'x' 不是数值，不能用算术表达式` /
      `指标 'nan' 在该点为 NaN，不能用于算术表达式`）；一个数值都没有报
      `聚合函数 'avg' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）`（用 `node.name`）；`avg` = `sum / 个数`；
    - 7.51 追加：`median` 升序排序（不改 `numbers`）后奇数个取正中 `ordered[n // 2]`、偶数个取
      `(ordered[n // 2 - 1] + ordered[n // 2]) / 2.0`；`p90` 最近秩：`rank = (90 * n + 99) // 100`（整数运算 =
      `ceil(90 * n / 100)`）、取 `ordered[rank - 1]`（`n <= 10` 时 `rank == n` 即最大值）；`std` 总体标准差：
      `mean = total / n`、`math.sqrt(sum((x - mean) ** 2 for x in numbers) / n)`（按候选点顺序两趟累加，`n == 1` 为 `0.0`）；
    - 7.52 追加：`p50` / `p95` 与 `p90` 同属 `_AGG_PERCENTILES`，统一调用 `nearest_rank_percentile(numbers, q)`
      （`p50` 偶数个取较小的中间数、`p95` 在 `n <= 19` 时即最大值）；`std_s` 样本标准差：`mean = total / n`、
      `math.sqrt(sum((x - mean) ** 2 for x in numbers) / (n - 1))`，数值个数只有 1 个时报
      `聚合函数 'std_s' 的指标 'v' 只有 1 个数值，样本标准差至少需要 2 个数值（除以 n - 1）`。

    7.54 起取值改经 `_collect_operand_numbers`：`metric` 为逐点表达式（`MetricBinary` / `MetricCall` / `MetricNeg`）时逐点走
    `_arith_value`（`None` / `bool` / 非数值 / `NaN` / 除零按算术表达式文案报错，不跳过任何点），空数值集与单数值文案的主语改为
    `_aggregate_subject`（`表达式 (kills - reclaimed)`）；`count` 仍只接受指标名（构造期已拦下表达式输入）。

    7.64 起 `aggregates` / `axis_getter` 透传给 `_collect_operand_numbers`：输入里可含四类分组节点（逐点取其所在组的组值），
    空候选点集时内层组值表为 `{}`，外层（输入为分组节点 / 含分组节点的表达式）没有任何数值报
    `聚合函数 'avg' 的表达式 avg_by(g, kills) 在候选点集里没有任何数值（共 0 个点）`。
    """
    if node.name == "count":
        count = 0
        for point in points:
            if metric_getter(point, node.metric) is not None:
                count += 1
        return float(count)
    numbers = _collect_operand_numbers(node.metric, points, metric_getter, aggregates, axis_getter)
    if not numbers:
        raise ValueError(
            f"聚合函数 {node.name!r} 的{_aggregate_subject(node.metric)} 在候选点集里没有任何数值"
            f"（共 {len(points)} 个点）"
        )
    if node.name == "std_s" and len(numbers) < 2:
        raise ValueError(
            f"聚合函数 {node.name!r} 的{_aggregate_subject(node.metric)} 只有 {len(numbers)} 个数值，"
            "样本标准差至少需要 2 个数值（除以 n - 1）"
        )
    return _reduce_aggregate(node.name, numbers)


def _reduce_aggregate(name: str, numbers: Sequence[float]) -> float:
    """对非空数值序列 `numbers` 按聚合函数名 `name`（`FILTER_AGG_FUNCS` 去掉 `count`）归约成 `float`（7.56 从 `_aggregate_value`
    抽出，由 `_aggregate_value` 与 `_group_aggregate_value` 共用；口径与 7.49 ~ 7.52 逐字一致，调用方保证 `numbers` 非空且
    `std_s` 至少 2 个数值）：

    - `min` / `max` / `sum` / `avg`（= `sum / 个数`）；
    - `median`：升序排序（不改 `numbers`）后奇数个取正中 `ordered[n // 2]`、偶数个取 `(ordered[n // 2 - 1] + ordered[n // 2]) / 2.0`；
    - `p50` / `p90` / `p95`：`nearest_rank_percentile(numbers, q)`（`rank = (q * n + 99) // 100`）；
    - `std` / `std_s`：`mean = total / n`、`math.sqrt(sum((x - mean) ** 2 for x in numbers) / n)`（总体）/ `... / (n - 1)`（样本）。
    """
    if name == "min":
        return min(numbers)
    if name == "max":
        return max(numbers)
    total = sum(numbers)
    n = len(numbers)
    if name == "sum":
        return total
    if name == "avg":
        return total / n
    if name == "median":
        ordered = sorted(numbers)
        mid = n // 2
        if n % 2 == 1:
            return ordered[mid]
        return (ordered[mid - 1] + ordered[mid]) / 2.0
    percentile_q = _AGG_PERCENTILES.get(name)
    if percentile_q is not None:
        return nearest_rank_percentile(numbers, percentile_q)
    mean = total / n
    if name == "std_s":
        return math.sqrt(sum((x - mean) ** 2 for x in numbers) / (n - 1))
    return math.sqrt(sum((x - mean) ** 2 for x in numbers) / n)


def _weighted_point_value(
    metric: Any,
    point: Any,
    metric_getter: Callable[[Any, str], Any],
    aggregates: Optional[Mapping[Any, Any]] = None,
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> Optional[float]:
    """加权聚合的逐点取值（7.56 从 `_weighted_value` 抽出，由 `_weighted_value` 与 `_group_weighted_value` 共用）。

    - `metric` 为指标名（`str`）：经 `metric_getter` 取值，`None` → 返回 `None`（调用方整点跳过、不求权重）；`bool` 报
      `指标 'flag' 的取值 True 是 bool，不能用算术表达式`、非数值报 `指标 'text' 的取值 'x' 不是数值，不能用算术表达式`、
      `NaN` 报 `指标 'nan' 在该点为 NaN，不能用于算术表达式`（7.47 文案逐字不变）；否则返回 `float(actual)`；
    - `metric` 为逐点算术表达式：`_arith_value(metric, point, metric_getter, aggregates, axis_getter)`（7.64 起可含分组节点，逐点取其组值；
      7.63 及之前 `aggregates=None`，遇 `None` 报错不跳过）。
    """
    if isinstance(metric, str):
        actual = metric_getter(point, metric)
        if actual is None:
            return None
        if isinstance(actual, bool):
            raise ValueError(
                f"指标 {metric!r} 的取值 {actual!r} 是 bool，不能用算术表达式"
            )
        if not isinstance(actual, (int, float)):
            raise ValueError(
                f"指标 {metric!r} 的取值 {actual!r} 不是数值，不能用算术表达式"
            )
        if isinstance(actual, float) and math.isnan(actual):
            raise ValueError(f"指标 {metric!r} 在该点为 NaN，不能用于算术表达式")
        return float(actual)
    return _arith_value(metric, point, metric_getter, aggregates, axis_getter)


def _weighted_value(
    node: MetricWeighted,
    points: Sequence[Any],
    metric_getter: Callable[[Any, str], Any],
    aggregates: Optional[Mapping[Any, Any]] = None,
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> float:
    """在候选点集 `points` 上求一个 `MetricWeighted` 的值（7.55，由 `compute_aggregates` 调用；7.56 起逐点取值抽到 `_weighted_point_value`）。

    - 逐点先算取值（`_weighted_point_value`）：`node.metric` 为指标名（`str`）时经 `metric_getter` 取值，取值为 `None` 的整点被跳过
      （不求权重），`bool` / 非数值 / `NaN` 沿用 7.47 文案（`指标 'flag' 的取值 True 是 bool，不能用算术表达式` 等）；
      `node.metric` 为逐点算术表达式时逐点走 `_arith_value`（`aggregates=None`），遇 `None` 报错不跳过；
    - 再算权重：`_arith_value(node.weight, point, metric_getter)`（指标名权重遇 `None` / `bool` / 非数值 / `NaN` 一律报错不跳过）；
      权重为负报 `加权聚合 'wavg' 的权重不能为负，得到 -1.0`；
    - 一个有效点都没有报 `聚合函数 'wavg' 的指标 'nil' 在候选点集里没有任何数值（共 2 个点）`（主语沿用 `_aggregate_subject`）；
    - `wsum` 返回 `Σ(取值 × 权重)`（权重全为 0 时为 `0.0`）；`wavg` 在 `Σ 权重 == 0` 报
      `加权聚合 'wavg' 的权重之和为 0，无法求加权平均`，否则返回 `Σ(取值 × 权重) / Σ 权重`。
    7.64 起 `aggregates` / `axis_getter` 透传给 `_weighted_point_value`（输入里可含分组节点，逐点取其组值）；权重仍按旧式求值（权重不含聚合）。
    """
    weighted_sum = 0.0
    weight_total = 0.0
    count = 0
    for point in points:
        value = _weighted_point_value(node.metric, point, metric_getter, aggregates, axis_getter)
        if value is None:
            continue
        weight = _arith_value(node.weight, point, metric_getter)
        if weight < 0:
            raise ValueError(f"加权聚合 {node.name!r} 的权重不能为负，得到 {weight!r}")
        weighted_sum += value * weight
        weight_total += weight
        count += 1
    if count == 0:
        raise ValueError(
            f"聚合函数 {node.name!r} 的{_aggregate_subject(node.metric)} 在候选点集里没有任何数值"
            f"（共 {len(points)} 个点）"
        )
    if node.name == "wsum":
        return weighted_sum
    if weight_total == 0.0:
        raise ValueError(f"加权聚合 {node.name!r} 的权重之和为 0，无法求加权平均")
    return weighted_sum / weight_total


def _group_aggregate_value(
    node: MetricGroupAggregate,
    points: Sequence[Any],
    metric_getter: Callable[[Any, str], Any],
    axis_getter: Callable[[Any, str], Any],
    aggregates: Optional[Mapping[Any, Any]] = None,
) -> Dict[Any, float]:
    """在候选点集 `points` 上按轴分组求一个 `MetricGroupAggregate` 的组值表（7.56，由 `compute_aggregates` 调用）。

    - 先经 `_partition_by_axis(points, node.axis, axis_getter)` 分区（键按组首次出现顺序、组内按候选点顺序）；候选点集为空时
      没有任何组、返回 `{}`（不报错）；7.60 起 `node.axis` 可以是轴元组（多轴分组 `g × h × ...`），组键为按轴顺序的取值元组，
      组内报错文案的组标签随之成为 `轴 ('g', 'h') = ('X', 1) 这一组`；
    - `count_by`：每组数取值不为 `None` 的点数（不要求数值，空组 `0.0`），任何取值错误原样抛出（走 `metric_getter` 一次 / 点）；
    - 其余 `*_by`：每组按同名聚合（去掉 `_by`）口径，经 `_collect_operand_numbers` 收集组内数值（`None` 跳过、表达式遇 `None`
      报错不跳过、`bool` / 非数值 / `NaN` 沿用 7.47 文案不加分组前缀），组内一个数值都没有报
      `分组聚合 'avg_by' 的指标 'nil' 在轴 'g' = 'A' 这一组里没有任何数值（共 2 个点）`，`std_s_by` 组内只有 1 个数值报
      `分组聚合 'std_s_by' 的指标 'v' 在轴 'g' = 'A' 这一组里只有 1 个数值，样本标准差至少需要 2 个数值（除以 n - 1）`，
      否则交给 `_reduce_aggregate(name[:-3], numbers)`（与 `_aggregate_value` 共用同一归约函数，数值口径逐字一致）。
    7.64 起 `aggregates` 透传给 `_collect_operand_numbers`：分组输入里可含内层分组节点（逐点取内层组值，如 `avg_by(g, avg_by((g, h), kills))`）。
    """
    groups = _partition_by_axis(points, node.axis, axis_getter)
    out: Dict[Any, float] = {}
    base = node.name[: -len("_by")]
    if base == "count":
        for key, group_points in groups.items():
            out[key] = float(
                sum(1 for point in group_points if metric_getter(point, node.metric) is not None)
            )
        return out
    for key, group_points in groups.items():
        numbers = _collect_operand_numbers(node.metric, group_points, metric_getter, aggregates, axis_getter)
        if not numbers:
            raise ValueError(
                f"分组聚合 {node.name!r} 的{_aggregate_subject(node.metric)} 在{_group_label(node.axis, key)}里没有任何数值"
                f"（共 {len(group_points)} 个点）"
            )
        if base == "std_s" and len(numbers) < 2:
            raise ValueError(
                f"分组聚合 {node.name!r} 的{_aggregate_subject(node.metric)} 在{_group_label(node.axis, key)}里只有 "
                f"{len(numbers)} 个数值，样本标准差至少需要 2 个数值（除以 n - 1）"
            )
        out[key] = _reduce_aggregate(base, numbers)
    return out


def _group_quantile_value(
    node: MetricGroupQuantile,
    points: Sequence[Any],
    metric_getter: Callable[[Any, str], Any],
    axis_getter: Callable[[Any, str], Any],
    aggregates: Optional[Mapping[Any, Any]] = None,
) -> Dict[Any, float]:
    """在候选点集 `points` 上按轴分组求一个 `MetricGroupQuantile` 的组值表（7.57，由 `compute_aggregates` 调用）。

    - 先经 `_partition_by_axis(points, node.axis, axis_getter)` 分区（键按组首次出现顺序、组内按候选点顺序）；候选点集为空时返回 `{}`（不报错）；
      7.60 起 `node.axis` 可以是轴元组（多轴分组），组键为按轴顺序的取值元组，组内报错文案的组标签如 `轴 ('g', 'h') = ('X', 1) 这一组`；
    - 每组经 `_collect_operand_numbers(node.metric, group_points, metric_getter)` 取数值（指标名输入跳过 `None`，逐点表达式输入逐点走
      `_arith_value` 遇 `None` 报错不跳过，`bool` / 非数值 / `NaN` 沿用 7.47 文案不加分组前缀）；组内一个数值都没有报
      `分组聚合 'quantile_by' 的指标 'nil' 在轴 'g' = 'A' 这一组里没有任何数值（共 2 个点）`（主语沿用 `_aggregate_subject`）；
    - 否则调用 `nearest_rank_percentile(numbers, node.q)`（`rank = (q * n + 99) // 100`，升序后第 `rank - 1` 个 `float`；单数值组恒取该值）。
    7.64 起 `aggregates` 透传给 `_collect_operand_numbers`：分组输入里可含内层分组节点（逐点取内层组值）。
    """
    groups = _partition_by_axis(points, node.axis, axis_getter)
    out: Dict[Any, float] = {}
    for key, group_points in groups.items():
        numbers = _collect_operand_numbers(node.metric, group_points, metric_getter, aggregates, axis_getter)
        if not numbers:
            raise ValueError(
                f"分组聚合 'quantile_by' 的{_aggregate_subject(node.metric)} 在{_group_label(node.axis, key)}里没有任何数值"
                f"（共 {len(group_points)} 个点）"
            )
        out[key] = nearest_rank_percentile(numbers, node.q)
    return out


def _group_weighted_quantile_value(
    node: MetricGroupWeightedQuantile,
    points: Sequence[Any],
    metric_getter: Callable[[Any, str], Any],
    axis_getter: Callable[[Any, str], Any],
    aggregates: Optional[Mapping[Any, Any]] = None,
) -> Dict[Any, float]:
    """在候选点集 `points` 上按轴分组求一个 `MetricGroupWeightedQuantile` 的组值表（7.58，由 `compute_aggregates` 调用）。

    - 先经 `_partition_by_axis(points, node.axis, axis_getter)` 分区（键按组首次出现顺序、组内按候选点顺序）；候选点集为空时返回 `{}`（不报错）；
      7.60 起 `node.axis` 可以是轴元组（多轴分组），组键为按轴顺序的取值元组，组内报错文案的组标签如 `轴 ('g', 'h') = ('X', 1) 这一组`；
    - 每组逐点取值走 `_weighted_point_value(node.metric, point, metric_getter)`（指标名取值 `None` 的整点跳过、不求权重；表达式取值遇 `None`
      报错不跳过；`bool` / 非数值 / `NaN` 沿用 7.47 文案），权重走 `_arith_value(node.weight, point, metric_getter)`（遇 `None` / `bool` /
      非数值 / `NaN` 一律报错）；权重 `< 0` 报 `分组加权分位 'wquantile_by' 的权重不能为负，得到 -1.0`；
    - 组内一个有效点都没有报 `分组聚合 'wquantile_by' 的指标 'nil' 在轴 'g' = 'A' 这一组里没有任何数值（共 2 个点）`（主语沿用
      `_aggregate_subject`）；组内 `Σ 权重 == 0` 报 `分组加权分位 'wquantile_by' 的权重之和为 0，无法求加权分位`；
    - 加权最近秩：把组内 `(取值, 权重)` 按取值升序稳定排序（同值保原点序），`total = Σ 权重`，`target = total * q / 100.0`，按序累加权重，
      第一个使累计权重 `>= target` 的取值即组值（`float`）；零权重点不使累计权重增长、不贡献结果；单有效点组任意 `q` 恒取该值；
      等权正权重时数值与 `quantile_by(axis, metric, q)` / `nearest_rank_percentile` 一致。
    7.64 起 `aggregates` 透传给 `_weighted_point_value`：分组取值里可含内层分组节点（逐点取内层组值）；权重仍按旧式求值（权重不含聚合）。
    """
    groups = _partition_by_axis(points, node.axis, axis_getter)
    out: Dict[Any, float] = {}
    for key, group_points in groups.items():
        pairs: List[Tuple[float, float]] = []
        total = 0.0
        for point in group_points:
            value = _weighted_point_value(node.metric, point, metric_getter, aggregates, axis_getter)
            if value is None:
                continue
            weight = _arith_value(node.weight, point, metric_getter)
            if weight < 0:
                raise ValueError(
                    f"分组加权分位 'wquantile_by' 的权重不能为负，得到 {weight!r}"
                )
            pairs.append((value, weight))
            total += weight
        if not pairs:
            raise ValueError(
                f"分组聚合 'wquantile_by' 的{_aggregate_subject(node.metric)} 在{_group_label(node.axis, key)}里没有任何数值"
                f"（共 {len(group_points)} 个点）"
            )
        if total == 0.0:
            raise ValueError("分组加权分位 'wquantile_by' 的权重之和为 0，无法求加权分位")
        ordered = sorted(pairs, key=lambda item: item[0])
        target = total * node.q / 100.0
        chosen = ordered[-1][0]
        cumulative = 0.0
        for value, weight in ordered:
            cumulative += weight
            if cumulative >= target:
                chosen = value
                break
        out[key] = chosen
    return out


def _group_weighted_value(
    node: MetricGroupWeighted,
    points: Sequence[Any],
    metric_getter: Callable[[Any, str], Any],
    axis_getter: Callable[[Any, str], Any],
    aggregates: Optional[Mapping[Any, Any]] = None,
) -> Dict[Any, float]:
    """在候选点集 `points` 上按轴分组求一个 `MetricGroupWeighted` 的组值表（7.56，由 `compute_aggregates` 调用）。

    - 先经 `_partition_by_axis(points, node.axis, axis_getter)` 分区；候选点集为空时返回 `{}`（不报错）；7.60 起 `node.axis` 可以是轴元组
      （多轴分组），组键为按轴顺序的取值元组，组内报错文案的组标签如 `轴 ('g', 'h') = ('X', 1) 这一组`；
    - 每组逐点沿用 `_weighted_value` 的口径：取值走 `_weighted_point_value`（指标名取值 `None` 的整点跳过、不求权重；表达式
      取值遇 `None` 报错不跳过），权重走 `_arith_value(node.weight, point, metric_getter)`（遇 `None` / `bool` / 非数值 /
      `NaN` 一律报错不跳过）；权重 `< 0` 报 `分组加权聚合 'wavg_by' 的权重不能为负，得到 -1.0`（`wsum_by` 报 `'wsum_by'` 文案）；
    - 组内一个有效点都没有报 `分组聚合 'wavg_by' 的指标 'nil' 在轴 'g' = 'B' 这一组里没有任何数值（共 2 个点）`（主语沿用
      `_aggregate_subject`）；`wsum_by` 返回组内 `Σ(取值 × 权重)`（权重全 0 为 `0.0`）；`wavg_by` 在组内 `Σ 权重 == 0` 报
      `分组加权聚合 'wavg_by' 的权重之和为 0，无法求加权平均`，否则返回组内 `Σ(取值 × 权重) / Σ 权重`。
    7.64 起 `aggregates` 透传给 `_weighted_point_value`：分组取值里可含内层分组节点（逐点取内层组值）；权重仍按旧式求值（权重不含聚合）。
    """
    groups = _partition_by_axis(points, node.axis, axis_getter)
    out: Dict[Any, float] = {}
    for key, group_points in groups.items():
        weighted_sum = 0.0
        weight_total = 0.0
        count = 0
        for point in group_points:
            value = _weighted_point_value(node.metric, point, metric_getter, aggregates, axis_getter)
            if value is None:
                continue
            weight = _arith_value(node.weight, point, metric_getter)
            if weight < 0:
                raise ValueError(
                    f"分组加权聚合 {node.name!r} 的权重不能为负，得到 {weight!r}"
                )
            weighted_sum += value * weight
            weight_total += weight
            count += 1
        if count == 0:
            raise ValueError(
                f"分组聚合 {node.name!r} 的{_aggregate_subject(node.metric)} 在{_group_label(node.axis, key)}里没有任何数值"
                f"（共 {len(group_points)} 个点）"
            )
        if node.name == "wsum_by":
            out[key] = weighted_sum
            continue
        if weight_total == 0.0:
            raise ValueError(f"分组加权聚合 {node.name!r} 的权重之和为 0，无法求加权平均")
        out[key] = weighted_sum / weight_total
    return out


def _collect_arith_aggregates(operand: Any, out: List[Any]) -> None:
    """按先左后右顺序收集算术操作数里的 `MetricAggregate` / `MetricQuantile` / `MetricWeighted` / `MetricGroupAggregate` / `MetricGroupWeighted` / `MetricGroupQuantile` / `MetricGroupWeightedQuantile`（去重、保持首次出现的顺序，7.49；7.50 起递归进
    `MetricNeg.operand`；7.53 起也收集 `MetricQuantile`；7.55 起也收集 `MetricWeighted`；7.56 起也收集两类分组节点；7.57 起也收集 `MetricGroupQuantile`；7.58 起也收集 `MetricGroupWeightedQuantile`）。

    7.64 起改为**后序**：遇到聚合节点先递归它的输入（`metric`，以及带 `weight` 的节点上的 `weight`——权重构造期已不能含聚合，递归只是兜底）
    把内层聚合排在前面，再追加自己（去重仍按 `not in out`）；因此 `compute_aggregates` 依 `out` 顺序求值时，外层聚合计算时内层组值表已在
    `aggregates` 里（如 `avg(avg_by(g, kills))` → `[avg_by(g, kills), avg(avg_by(g, kills))]`）。
    """
    if isinstance(operand, (MetricAggregate, MetricQuantile, MetricWeighted, MetricGroupAggregate, MetricGroupQuantile, MetricGroupWeightedQuantile, MetricGroupWeighted)):
        _collect_arith_aggregates(operand.metric, out)
        weight = getattr(operand, "weight", None)
        if weight is not None:
            _collect_arith_aggregates(weight, out)
        if operand not in out:
            out.append(operand)
    elif isinstance(operand, MetricBinary):
        _collect_arith_aggregates(operand.left, out)
        _collect_arith_aggregates(operand.right, out)
    elif isinstance(operand, MetricCall):
        for arg in operand.args:
            _collect_arith_aggregates(arg, out)
    elif isinstance(operand, MetricNeg):
        _collect_arith_aggregates(operand.operand, out)


def _collect_aggregates(node: Any, out: List[Any]) -> None:
    """收集归一后的过滤表达式里的全部七类聚合节点（`MetricAggregate` / `MetricQuantile` / `MetricWeighted` / `MetricGroupAggregate` / `MetricGroupWeighted` / `MetricGroupQuantile` / `MetricGroupWeightedQuantile`；`MetricCompare` 两侧 + 逻辑节点递归，7.49；7.53 起两类节点都收集；7.55 起含 `MetricWeighted`；7.56 起含两类分组节点；7.57 起含 `MetricGroupQuantile`；7.58 起含 `MetricGroupWeightedQuantile`；7.68 起 `MetricWhere` / `MetricBetween` 的指标位也经 `_collect_arith_aggregates` 收集，`str` 为 no-op；7.70 起四个字符串语法糖节点的指标位同样收集）。"""
    if isinstance(node, MetricCompare):
        _collect_arith_aggregates(node.left, out)
        _collect_arith_aggregates(node.right, out)
    elif isinstance(node, MetricWhere) or _is_sugar_node(node):
        _collect_arith_aggregates(node.metric, out)
    elif isinstance(node, MetricNot):
        _collect_aggregates(node.child, out)
    elif isinstance(node, (MetricAll, MetricAny)):
        for child in node.children:
            _collect_aggregates(child, out)


def _compute_aggregate_values(
    out: Sequence[Any],
    points_tuple: Tuple[Any, ...],
    metric_getter: Callable[[Any, str], Any],
    get_axis: Callable[[Any, str], Any],
    aggregates: Optional[Dict[Any, Any]] = None,
) -> Dict[Any, Any]:
    """7.65：按 `out` 顺序（7.64 起为后序：内层聚合在外层之前）逐个求值聚合节点，返回 `节点 → 值` 字典（7.65 从 `compute_aggregates` 抽出）。

    `compute_aggregates`（过滤表达式的聚合预求值）与 `sort_key_values`（排序键表达式求值）共用：`out` 是
    `_collect_aggregates` / `_collect_arith_aggregates` 收集的聚合节点列表，`points_tuple` 是候选点集元组，
    `get_axis` 是已解析的分组轴读取函数（默认 `point_axis`）。求值语义与报错文案见 `compute_aggregates`（7.49 ~ 7.64 口径不变）。

    7.69：新增末尾可选参数 `aggregates`（`None` 时新建空字典）：传入已有字典时在它上面**增量**求值 —— `agg in aggregates` 的节点直接跳过
    （`SortKeyContext` 跨列 / 跨调用共享聚合用），其余节点仍按 `out` 顺序求值并写进同一个字典后返回它；`aggregates=None` 时行为与旧口径逐字一致。
    """
    if aggregates is None:
        aggregates = {}
    for agg in out:
        if agg in aggregates:
            continue
        if isinstance(agg, MetricAggregate):
            aggregates[agg] = _aggregate_value(agg, points_tuple, metric_getter, aggregates, get_axis)
        elif isinstance(agg, MetricQuantile):
            aggregates[agg] = _quantile_value(agg, points_tuple, metric_getter, aggregates, get_axis)
        elif isinstance(agg, MetricWeighted):
            aggregates[agg] = _weighted_value(agg, points_tuple, metric_getter, aggregates, get_axis)
        elif isinstance(agg, MetricGroupAggregate):
            aggregates[agg] = _group_aggregate_value(agg, points_tuple, metric_getter, get_axis, aggregates)
        elif isinstance(agg, MetricGroupQuantile):
            aggregates[agg] = _group_quantile_value(agg, points_tuple, metric_getter, get_axis, aggregates)
        elif isinstance(agg, MetricGroupWeightedQuantile):
            aggregates[agg] = _group_weighted_quantile_value(agg, points_tuple, metric_getter, get_axis, aggregates)
        else:
            aggregates[agg] = _group_weighted_value(agg, points_tuple, metric_getter, get_axis, aggregates)
    return aggregates


def compute_aggregates(
    expr: Any,
    points: Iterable[Any],
    *,
    metric_getter: Callable[[Any, str], Any],
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> Dict[Any, Any]:
    """在候选点集 `points` 上预先求出过滤表达式 `expr` 里全部聚合节点（`MetricAggregate` / `MetricQuantile` / `MetricWeighted` /
    `MetricGroupAggregate` / `MetricGroupWeighted` / `MetricGroupQuantile` / `MetricGroupWeightedQuantile`）的值（7.49；7.53 起含 `MetricQuantile`；7.55 起含 `MetricWeighted`，求值见 `_weighted_value`；
    7.56 起含两类分组节点，求值见 `_group_aggregate_value` / `_group_weighted_value`；7.57 起含 `MetricGroupQuantile`，求值见 `_group_quantile_value`；
    7.58 起含 `MetricGroupWeightedQuantile`，求值见 `_group_weighted_quantile_value`）。

    - `expr` 先经 `normalize_filter` 归一（`None` / 空 → `{}`）；按表达式先左后右首次出现的顺序逐个求值
      （某个聚合求值报错时，先出现的先报），返回 `节点 → float`（前三类）或 `节点 → {轴取值: float}`（分组类，含 7.57 的 `MetricGroupQuantile`）字典；
      返回的字典供 `filter_by_metrics` 逐点过滤时透传（`_arith_value` / `_call_value` / `_compare_matches` / `_eval_node` 的
      `aggregates` 参数）；分组节点的组值表键按组首次出现顺序，候选点集为空时表为 `{}`（不报错）；
    - `points` 可以是任意可迭代对象（内部先转成元组，只遍历一次聚合 + 一次过滤）；一个聚合都没有时直接返回 `{}`，
      不遍历 `points`；
    - `axis_getter`：分组节点读轴取值用的 `(point, axis) -> 键` 函数，默认 `point_axis`（读 `point.params[axis]`）；
      非分组节点时不调用；分组节点经 `_partition_by_axis` 分区（轴取值不可哈希报
      `分组轴 'g' 的取值 ['x'] 不是可哈希的标量，无法分组`）；
    - 语义见 `MetricAggregate` / `_aggregate_value`（`None` 跳过、`count` 数非 `None` 点数、空数值集报
      `聚合函数 'avg' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）`）与 7.53 的 `MetricQuantile` / `_quantile_value`
      （同取值口径，空数值集报 `聚合函数 'quantile' 的指标 'nil' 在候选点集里没有任何数值（共 3 个点）`）；7.54 起两类节点的
      `metric` 可以是逐点算术表达式（`MetricBinary` / `MetricCall` / `MetricNeg`，不含聚合），取值经 `_collect_operand_numbers`
      逐点调用 `_arith_value`（`None` / `bool` / 非数值 / `NaN` 按算术表达式文案报错，不跳过点），空数值集文案主语为
      `表达式 (kills - reclaimed)`；7.56 起分组节点与同名非分组节点共用 `_reduce_aggregate` / `_weighted_point_value`
      （组内空数值集报 `分组聚合 'avg_by' 的指标 'nil' 在轴 'g' = 'A' 这一组里没有任何数值（共 2 个点）`）。

    7.60 起四类分组节点的 `axis` 可以是轴元组（多轴分组 `g × h × ...`）：按轴元组顺序对各轴调用 `axis_getter` 得到取值元组，
    组值表键为取值元组 `(v1, v2, ...)`（如 `avg_by(('g', 'h'), 'kills')` → `{('X', 1): 6.0, ...}`），口径与单轴逐字一致。

    7.64 起支持嵌套聚合输入（分组聚合结果再聚合）：`_collect_aggregates` 经后序的 `_collect_arith_aggregates` 收集，`out` 里内层聚合总在外层之前，
    求值循环把已求出的 `aggregates` 与 `get_axis` 透传给各求值函数（`_aggregate_value` / `_quantile_value` / `_weighted_value` 接收
    `aggregates, axis_getter`；四类分组求值函数在 `axis_getter` 之后接收 `aggregates`），因此外层输入里的内层分组节点逐点查到组值表；
    返回字典键序为后序（如 `avg(avg_by(g, kills))` → `[avg_by(g, kills), avg(avg_by(g, kills))]`），同一内层节点被多处引用只收一次。

    7.65：求值循环抽成 `_compute_aggregate_values`（行为与报错逐字不变），供 `sort_key_values`（排序键表达式）复用；
    `compute_aggregates` 入口仍先经 `normalize_filter(expr)`（拒绝直接传算术 / 聚合节点），排序键请改用 `sort_key_values`。

    7.68：`MetricWhere` / `MetricBetween` 指标位里的聚合节点同样被收集（如 `MetricWhere(MetricBinary('-', 'kills', avg_by(g, kills)), '>=', 0)`
    收集 `avg_by(g, kills)`；嵌套聚合按后序内层先算），`str` 指标位不产生任何聚合。
    """
    node = normalize_filter(expr)
    out: List[Any] = []
    if node is not None:
        _collect_aggregates(node, out)
    if not out:
        return {}
    points_tuple = tuple(points)
    get_axis = point_axis if axis_getter is None else axis_getter
    return _compute_aggregate_values(out, points_tuple, metric_getter, get_axis)


SORT_KEY_NODE_TYPES: Tuple[type, ...] = (
    MetricBinary,
    MetricCall,
    MetricNeg,
    MetricAggregate,
    MetricQuantile,
    MetricWeighted,
    MetricGroupAggregate,
    MetricGroupQuantile,
    MetricGroupWeightedQuantile,
    MetricGroupWeighted,
)


def is_sort_key_node(key: Any) -> bool:
    """7.65：`key` 是否是可作排序键的表达式节点（十类：`MetricBinary` / `MetricCall` / `MetricNeg` 与七类聚合节点）。

    只是类型判定（`isinstance(key, SORT_KEY_NODE_TYPES)`），不构造、不校验内部（构造期已校验）；非空字符串指标名走
    「指标名」口径（`whatif_query` 排序键同时接受非空字符串与本节十类节点），`None` / 数值 / bool / 过滤节点（`MetricCompare` 等）都返回 `False`。
    """
    return isinstance(key, SORT_KEY_NODE_TYPES)


def normalize_sort_key(key: Any) -> Any:
    """7.65：把排序键表达式节点归一（`fold_constants` 口径：常量折叠 + 含指标名代数化简；幂等，未变返回原对象 `is`）。

    排序键节点可以是逐点算术表达式（`MetricBinary` / `MetricCall` / `MetricNeg`）、跨点聚合（`MetricAggregate` /
    `MetricQuantile` / `MetricWeighted`）、按轴分组聚合（`MetricGroupAggregate` / `MetricGroupQuantile` /
    `MetricGroupWeightedQuantile` / `MetricGroupWeighted`）以及它们与指标名的任意嵌套（7.64 起四类分组节点可作聚合输入，
    7.47 ~ 7.62 的全部折叠 / 化简规则原样生效）。返回三态：

    - `str`：整个表达式化简成指标名（`kills + 0` / `0 + kills` / `kills * 1` / `kills - 0` → `"kills"`，`min(kills, kills)` → `"kills"`），
      与直接传该指标名等价；
    - `float`：整个表达式折成数值常量（`kills - kills` / `kills * 0` → `0.0`，`abs(-3)` → `3.0`），逐点同值、排序稳定保持原顺序；
    - 表达式节点：折叠后的节点（`avg(avg_by(g, kills * 1))` → `avg(avg_by(g, kills))`、`abs(kills * -1)` → `abs(kills)`、
      `(kills * -1) * -1` → `"kills"`）。

    只接受 `is_sort_key_node` 为真的节点：`fold_constants` 对裸字符串会按过滤条件归一（`normalize_filter`）报错、对数值常量原样返回，
    所以调用方（`sort_key_values` / `whatif_query`）先按字符串 / 节点分流再调用本函数。
    """
    return fold_constants(key)


def describe_sort_key(key: Any) -> str:
    """7.65：排序键的展示文本 —— 指标名字符串返回 `repr`（`'kills'`，与 7.44 起报错文案 `指标 'kills' ...` 一致）；
    表达式节点 / 数值常量返回 `_describe_arith` 文本（`avg_by(g, kills)`、`(kills - avg_by(g, kills))`、`0.0`）。
    """
    if isinstance(key, str):
        return repr(key)
    return _describe_arith(key)


def sort_key_values(
    points: Iterable[Any],
    key: Any,
    *,
    metric_getter: Callable[[Any, str], Any],
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> Tuple[float, ...]:
    """7.65：按排序键 `key` 对候选点集 `points` 逐点求值，返回与 `points` 等长、同序的 `float` 元组。

    - `key` 口径：非空指标名字符串 → 逐点按算术操作数取值（`None` / `bool` / 非数值 / `NaN` 报算术表达式文案）；
      裸数值常量（`int` / `float`，`bool` 不算）→ `(float(常量),) * 点数`；十类表达式节点（`is_sort_key_node`）→ 先经
      `normalize_sort_key` 折叠化简，折成 `str` 指标名时同指标名口径、折成 `float` 常量时返回 `(常量,) * 点数`、其余按折叠后的
      表达式节点求值；其它类型（`None` / `bool` / 过滤节点 / 序列等）先判类型再折叠，报
      `排序键必须是算术 / 聚合表达式节点（MetricBinary / MetricCall / MetricNeg / 七类聚合节点），得到 ...`；
    - 聚合节点（7.56 ~ 7.60 的分组 / 多轴分组、7.64 的嵌套聚合）在**整个候选点集 `points`** 上求一次：`_collect_arith_aggregates`
      （后序）→ `_compute_aggregate_values`（`axis_getter` 默认 `point_axis`，读 `point.params[axis]`），再逐点经 `_arith_value`
      取节点值（分组节点逐点取所在组组值；外层聚合基准仍是整个候选点集）；逐点算术表达式不经聚合、直接逐点 `_arith_value`；
    - 报错与过滤表达式同口径、先聚合后逐点：未知指标由 `metric_getter` 抛；聚合空数值集报
      `聚合函数 'avg' 的指标 'nil' 在候选点集里没有任何数值（共 N 个点）` /
      `分组聚合 'avg_by' 的指标 'nil' 在轴 'g' = 'A' 这一组里没有任何数值（共 N 个点）` / 嵌套聚合的
      `聚合函数 'avg' 的表达式 avg_by(g, kills) 在候选点集里没有任何数值（共 0 个点）`；逐点取到 `None` 报
      `指标 'kills' 在该点为 None，不能用于算术表达式`、`bool` / 非数值 / `NaN` 各有专属文案（见 `_arith_value`）；
    - 空候选点集：无聚合的纯逐点表达式（含裸指标名）返回 `()`；含聚合节点时仍按 `compute_aggregates` 口径先求聚合，
      标量 / 嵌套聚合报空数值集（`共 0 个点`），分组聚合组表为 `{}` 后无点可逐点求值、返回 `()`；
    - `axis_getter`：`(point, axis) -> 分组轴取值`，默认 `point_axis`；报告类把 `(行, 点)` 对当点传入时由调用方包一层
      `lambda pair, axis: point_axis(pair[1], axis)`；
    - 纯函数、只遍历 `points` 一次（内部转元组）、不改入参；本函数不做跨调用 / 跨排序键缓存（多个排序键各求各的，无 CSE，见 7.65 报告 §6 遗留）；7.69 起需要跨列 / 跨调用复用时改用 `SortKeyContext`（或 `sort_key_columns`），结果与逐键调本函数逐位一致。
    """
    get_axis = point_axis if axis_getter is None else axis_getter
    points_tuple = tuple(points)
    count = len(points_tuple)
    if isinstance(key, str):
        if not key:
            raise ValueError("排序键的指标名必须是非空字符串，得到 ''")
        return tuple(_arith_value(key, point, metric_getter, None, get_axis) for point in points_tuple)
    if _is_numeric_constant(key):
        return (float(key),) * count
    if not is_sort_key_node(key):
        raise ValueError(_SORT_KEY_BAD_MSG.format(key))
    node = normalize_sort_key(key)
    if isinstance(node, str):
        return tuple(_arith_value(node, point, metric_getter, None, get_axis) for point in points_tuple)
    if _is_numeric_constant(node):
        return (float(node),) * count
    if not is_sort_key_node(node):
        raise ValueError(_SORT_KEY_BAD_MSG.format(node))
    out: List[Any] = []
    _collect_arith_aggregates(node, out)
    aggregates: Dict[Any, Any] = {}
    if out:
        aggregates = _compute_aggregate_values(out, points_tuple, metric_getter, get_axis)
    return tuple(_arith_value(node, point, metric_getter, aggregates, get_axis) for point in points_tuple)


_SORT_KEY_BAD_MSG = (
    "排序键必须是算术 / 聚合表达式节点（MetricBinary / MetricCall / MetricNeg / 七类聚合节点），得到 {0!r}"
)


class SortKeyContext:
    """7.69：排序键整列求值的复用上下文（跨列 / 跨调用的公共子表达式复用 CSE）。

    构造时把 `points` 一次转成元组（只遍历一次）、记下 `metric_getter` 与 `axis_getter`（默认 `point_axis`），之后在同一个上下文上
    可以反复调 `values(key)`，复用两样东西：

    - **共享聚合表**（跨列 / 跨调用）：每次 `values` 用 `_collect_arith_aggregates` 按后序收集该键的聚合节点，已在 `_aggregates` 里的
      跳过（计入 `aggregate_reused`），缺的按顺序交给 `_compute_aggregate_values(..., self._aggregates)` 增量求值 ——
      多个排序键引用同一个聚合节点（`avg_by(g, kills)` 与 `kills - avg_by(g, kills)`）时该聚合只在候选点集上算一次；
    - **整列缓存**（按归一后的键）：`str` 指标名与折叠后的表达式节点各对应一条缓存列，同一键（含折叠等价的新节点对象，如
      `avg_by(g, kills * 1)` → `avg_by(g, kills)`）第二次求值直接返回同一个元组对象（`is`），计入 `column_reused`；
      数值常量（`int` / `float`，`bool` 不算；含折成常量的节点如 `kills - kills` → `0.0`）不建缓存，每次现算 `(float(常量),) * 点数`。

    口径与 `sort_key_values` 逐位一致（每个 `values(key)` 的结果、报错类型与文案都相同）：

    - 键先归一（`normalize_sort_key` 折叠）：折成 `str` 指标名 → 指标名口径（逐点 `_arith_value(名字, point, getter, None, get_axis)`）；
      折成数值常量 → 每点同值；其余折叠后节点 → 先聚合（共享表）再逐点 `_arith_value(节点, point, getter, self._aggregates, get_axis)`；
    - 校验顺序同 `sort_key_values`：空字符串报 `排序键的指标名必须是非空字符串，得到 ''`；非 `str` / 非数值常量 / 非十类节点的值报
      `_SORT_KEY_BAD_MSG`（`排序键必须是算术 / 聚合表达式节点（MetricBinary / MetricCall / MetricNeg / 七类聚合节点），得到 ...`）；
    - 缓存只在同一上下文内生效；`metric_getter` / `axis_getter` 按纯函数口径复用（构造上下文后不要再换 getter）——
      跨入口 / 跨调用的复用由调用方持有同一个上下文对象完成（结果类方法本身仍无状态，不跨调用持有缓存）。

    只读只暴露 `points`（元组）与四个累计计数器：`aggregates_computed`（已求值的聚合节点数 = 共享聚合表大小）、`aggregate_reused`
    （`values` 里命中共享聚合表的节点次数）、`columns_computed`（已缓存的整列数）、`column_reused`（`values` 命中整列缓存的次数）。
    """

    def __init__(
        self,
        points: Iterable[Any],
        *,
        metric_getter: Callable[[Any, str], Any],
        axis_getter: Optional[Callable[[Any, str], Any]] = None,
    ) -> None:
        self._points: Tuple[Any, ...] = tuple(points)
        self._metric_getter = metric_getter
        self._get_axis = point_axis if axis_getter is None else axis_getter
        self._aggregates: Dict[Any, Any] = {}
        self._columns: Dict[Any, Tuple[float, ...]] = {}
        self._aggregate_reused = 0
        self._column_reused = 0

    @property
    def points(self) -> Tuple[Any, ...]:
        return self._points

    @property
    def aggregates_computed(self) -> int:
        return len(self._aggregates)

    @property
    def aggregate_reused(self) -> int:
        return self._aggregate_reused

    @property
    def columns_computed(self) -> int:
        return len(self._columns)

    @property
    def column_reused(self) -> int:
        return self._column_reused

    def values(self, key: Any) -> Tuple[float, ...]:
        """按排序键 `key` 求整列 `float` 元组（与 `sort_key_values(self.points, key, ...)` 结果 / 报错逐位一致，命中缓存或共享聚合）。"""
        if isinstance(key, str):
            if not key:
                raise ValueError("排序键的指标名必须是非空字符串，得到 ''")
            return self._string_column(key)
        if _is_numeric_constant(key):
            return (float(key),) * len(self._points)
        if not is_sort_key_node(key):
            raise ValueError(_SORT_KEY_BAD_MSG.format(key))
        node = normalize_sort_key(key)
        if isinstance(node, str):
            return self._string_column(node)
        if _is_numeric_constant(node):
            return (float(node),) * len(self._points)
        if not is_sort_key_node(node):
            raise ValueError(_SORT_KEY_BAD_MSG.format(node))
        cached = self._columns.get(node)
        if cached is not None:
            self._column_reused += 1
            return cached
        out: List[Any] = []
        _collect_arith_aggregates(node, out)
        for agg in out:
            if agg in self._aggregates:
                self._aggregate_reused += 1
        if out:
            _compute_aggregate_values(
                out, self._points, self._metric_getter, self._get_axis, self._aggregates
            )
        column = tuple(
            _arith_value(node, point, self._metric_getter, self._aggregates, self._get_axis)
            for point in self._points
        )
        self._columns[node] = column
        return column

    def _string_column(self, name: str) -> Tuple[float, ...]:
        cached = self._columns.get(name)
        if cached is not None:
            self._column_reused += 1
            return cached
        column = tuple(
            _arith_value(name, point, self._metric_getter, None, self._get_axis)
            for point in self._points
        )
        self._columns[name] = column
        return column


def sort_key_columns(
    points: Iterable[Any],
    keys: Iterable[Any],
    *,
    metric_getter: Callable[[Any, str], Any],
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> Tuple[Tuple[float, ...], ...]:
    """7.69：多条排序键在同一候选点集上各求一条 `float` 整列（`keys` 顺序对应返回元组），等价于逐键 `sort_key_values`，
    但共用一个 `SortKeyContext`（`points` 只转一次元组、跨列共享聚合表、重复 / 折叠等价键复用整列缓存）。

    例：`sort_key_columns(pts, [avg_by(g, kills), kills - avg_by(g, kills)], ...)` 里 `avg_by(g, kills)` 只在候选点集上算一次
    （逐键 `sort_key_values` 会算两次）；`keys` 里同一键出现多次时只算第一遍，后续直接复用。校验与报错顺序同逐键调用（首个非法键先报）。
    """
    context = SortKeyContext(points, metric_getter=metric_getter, axis_getter=axis_getter)
    return tuple(context.values(key) for key in keys)


def _compare_matches(
    node: MetricCompare,
    point: Any,
    metric_getter: Callable[[Any, str], Any],
    aggregates: Optional[Mapping[Any, Any]] = None,
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> bool:
    """判定 `MetricCompare` 在 `point` 上是否成立（7.47；7.49 起 `aggregates` 逐层透传；7.56 起 `axis_getter` 也逐层透传）：两侧各求成 `float` 后按 `op` 比较（先左后右）。"""
    left = _arith_value(node.left, point, metric_getter, aggregates, axis_getter)
    right = _arith_value(node.right, point, metric_getter, aggregates, axis_getter)
    if node.op == "==":
        return left == right
    if node.op == "!=":
        return left != right
    if node.op == "<":
        return left < right
    if node.op == "<=":
        return left <= right
    if node.op == ">":
        return left > right
    return left >= right


def _describe_group_axis(axis: Any) -> str:
    """7.60：分组轴的描述文本 —— 单轴 `str` 原样（`g`），轴元组写成 `(g, h)`（如 `avg_by((g, h), kills)`、`wavg_by((g, h), kills, steps)`）。"""
    if isinstance(axis, tuple):
        return "(" + ", ".join(axis) + ")"
    return axis


def _describe_arith(node: Any) -> str:
    """算术操作数文案（7.47；7.48 起含 `MetricCall`；7.49 起含 `MetricAggregate`；7.50 起含 `MetricNeg`；7.53 起含 `MetricQuantile`；
    7.54 起聚合节点的输入也按 `_describe_arith` 描述；7.55 起含 `MetricWeighted`；7.56 起含 `MetricGroupAggregate` / `MetricGroupWeighted`；7.57 起含 `MetricGroupQuantile`；7.58 起含 `MetricGroupWeightedQuantile`）：指标名原样、数值用 `repr`、
    `MetricBinary` → `(左 op 右)`（嵌套二元子式自己带括号）、`MetricCall` → `名(参1, 参2, ...)`（实参按 `_describe_arith`
    各自描述）、`MetricAggregate` → `名(输入描述)`（指标名 `avg(kills)`、`count(nil)`；表达式 `avg((kills - reclaimed))`）、
    `MetricNeg` → `-` + 内层描述（内层是
    `MetricNeg` 或负数值时加圆括号：`-(-kills)`、`-(-2.5)`，其余直接拼接：`-kills`、`-(kills + 1)`、`-abs(kills)`、`-avg(kills)`）、
    `MetricQuantile` → `quantile(输入描述, q)`（指标名 `quantile(kills, 90)`；表达式 `quantile((kills - reclaimed), 50)`、`quantile(-kills, 50)`）、
    `MetricWeighted` → `名(取值描述, 权重描述)`（如 `wavg(kills, steps)`、`wsum((kills - reclaimed), steps)`）、
    `MetricGroupAggregate` → `名(轴, 输入描述)`（轴名原样不加引号，如 `avg_by(group.bg.high_kb, kills)`、`sum_by(g, (kills - reclaimed))`；7.60 起轴元组写成 `(g, h)`：`avg_by((g, h), kills)`、`sum_by((g, h), (kills - reclaimed))`）、
    `MetricGroupWeighted` → `名(轴, 取值描述, 权重描述)`（如 `wavg_by(g, kills, steps)`、`wsum_by(g, (kills - reclaimed), (steps * 2))`；多轴 `wavg_by((g, h), kills, steps)`）、
    `MetricGroupQuantile` → `quantile_by(轴, 输入描述, q)`（7.57，如 `quantile_by(g, kills, 90)`、`quantile_by(g, (kills - reclaimed), 50)`；多轴 `quantile_by((g, h), kills, 90)`）、
    `MetricGroupWeightedQuantile` → `wquantile_by(轴, 输入描述, 权重描述, q)`（7.58，如 `wquantile_by(g, kills, steps, 50)`、`wquantile_by(g, (kills - reclaimed), (steps * 2), 90)`；多轴 `wquantile_by((g, h), kills, steps, 50)`）。"""
    if isinstance(node, MetricGroupWeightedQuantile):
        return (
            f"wquantile_by({_describe_group_axis(node.axis)}, {_describe_arith(node.metric)}, "
            f"{_describe_arith(node.weight)}, {node.q})"
        )
    if isinstance(node, MetricGroupQuantile):
        return f"quantile_by({_describe_group_axis(node.axis)}, {_describe_arith(node.metric)}, {node.q})"
    if isinstance(node, MetricGroupWeighted):
        return (
            f"{node.name}({_describe_group_axis(node.axis)}, {_describe_arith(node.metric)}, "
            f"{_describe_arith(node.weight)})"
        )
    if isinstance(node, MetricGroupAggregate):
        return f"{node.name}({_describe_group_axis(node.axis)}, {_describe_arith(node.metric)})"
    if isinstance(node, MetricWeighted):
        return f"{node.name}({_describe_arith(node.metric)}, {_describe_arith(node.weight)})"
    if isinstance(node, MetricAggregate):
        return f"{node.name}({_describe_arith(node.metric)})"
    if isinstance(node, MetricQuantile):
        return f"quantile({_describe_arith(node.metric)}, {node.q})"
    if isinstance(node, MetricCall):
        return f"{node.name}({', '.join(_describe_arith(arg) for arg in node.args)})"
    if isinstance(node, MetricNeg):
        inner = _describe_arith(node.operand)
        if isinstance(node.operand, MetricNeg) or (
            isinstance(node.operand, (int, float)) and repr(node.operand).startswith("-")
        ):
            return f"-({inner})"
        return f"-{inner}"
    if isinstance(node, MetricBinary):
        return f"({_describe_arith(node.left)} {node.op} {_describe_arith(node.right)})"
    if isinstance(node, str):
        return node
    return repr(node)


def _filter_from_triple(item: Any) -> Any:
    """7.45：表达式三元组 `(metric, op, value)`——`op` ∈ `FILTER_SUGAR_OPS` 构造语法糖节点，否则交给 `_from_triple`（`MetricWhere`）。"""
    if not isinstance(item, (tuple, list)) or len(item) != 3 or not _is_triple_metric(item[0]):
        raise ValueError(f"指标条件元组必须是 (metric, op, value) 三元组，得到 {item!r}")
    metric, op, value = item
    if isinstance(op, str) and op in _SUGAR_OPS:
        return _sugar_node(metric, op, value)
    return MetricWhere(metric, op, value)


def _filter_from_mapping(item: Mapping[str, Any], depth: int) -> Any:
    """映射写法的过滤条件：`{"metric","op","value"}` 叶子，或 `{"all": [...]}` / `{"any": [...]}` / `{"not": ...}`。"""
    keys = set(item.keys())
    logic = keys & _LOGIC_KEYS
    if logic:
        if len(keys) != 1:
            raise ValueError(
                "逻辑条件映射需要且只包含 all / any / not 之一，得到 "
                f"{sorted(str(k) for k in keys)!r}"
            )
        key = next(iter(logic))
        raw = item[key]
        if key == "not":
            node = _normalize_filter(raw, depth + 1)
            if node is None:
                raise ValueError(f"逻辑条件 not 需要一个子条件，得到 {raw!r}")
            return _normalize_not(MetricNot(node))
        if isinstance(raw, (str, bytes, Mapping)) or not isinstance(raw, Iterable):
            raise ValueError(f"逻辑条件 {key} 需要子条件序列，得到 {raw!r}")
        items = list(raw)
        if not items:
            raise ValueError(f"逻辑条件 {key} 至少需要一个子条件")
        nodes: List[Any] = []
        for child in items:
            node = _normalize_filter(child, depth + 1)
            if node is None:
                raise ValueError(f"逻辑条件 {key} 的子条件不能为空，得到 {child!r}")
            if key == "all" and isinstance(node, MetricAll):
                nodes.extend(node.children)
            elif key == "any" and isinstance(node, MetricAny):
                nodes.extend(node.children)
            else:
                nodes.append(node)
        return MetricAll(tuple(nodes)) if key == "all" else MetricAny(tuple(nodes))
    if keys == _MAPPING_KEYS:
        op = item["op"]
        if isinstance(op, str) and op in _SUGAR_OPS:
            return _sugar_node(item["metric"], op, item["value"])
    return _from_mapping(item)


def _sequence_node(items: Sequence[Any], depth: int) -> Optional[Any]:
    """序列写法 = 隐式 AND：单个元素直接返回该节点，多个元素包成 `MetricAll`。"""
    nodes: List[Any] = []
    for item in items:
        node = _normalize_filter(item, depth)
        if node is None:
            raise ValueError(_unsupported_where(item))
        nodes.append(node)
    if not nodes:
        return None
    if len(nodes) == 1:
        return nodes[0]
    return MetricAll(tuple(nodes))


def _normalize_filter(where: Any, depth: int) -> Optional[Any]:
    if depth > FILTER_MAX_DEPTH:
        raise ValueError(f"指标条件嵌套超过最大深度 {FILTER_MAX_DEPTH}")
    if where is None:
        return None
    if isinstance(where, MetricWhere):
        return where
    if isinstance(where, MetricCompare):
        return where
    if isinstance(where, (MetricBinary, MetricCall, MetricNeg)):
        raise ValueError(
            f"算术节点 {_describe_arith(where)} 不能直接作为过滤条件，请用 MetricCompare 比较"
        )
    if isinstance(where, (MetricAggregate, MetricQuantile, MetricWeighted, MetricGroupAggregate, MetricGroupQuantile, MetricGroupWeightedQuantile, MetricGroupWeighted)):
        raise ValueError(
            f"聚合节点 {_describe_arith(where)} 不能直接作为过滤条件，请用 MetricCompare 比较"
        )
    if _is_sugar_node(where):
        return where
    if isinstance(where, MetricNot):
        return _normalize_not(where)
    if isinstance(where, (MetricAll, MetricAny)):
        return where
    if isinstance(where, Mapping):
        return _filter_from_mapping(where, depth)
    if isinstance(where, (str, bytes)):
        raise ValueError(_unsupported_where(where))
    if isinstance(where, (tuple, list)):
        if not where:
            return None
        if len(where) == 3 and _is_triple_metric(where[0]):
            return _filter_from_triple(where)
        if any(_is_filter_item(item) for item in where):
            return _sequence_node(where, depth)
        raise ValueError(f"指标条件元组必须是 (metric, op, value) 三元组，得到 {where!r}")
    if isinstance(where, Iterable):
        items = list(where)
        if not items:
            return None
        return _sequence_node(items, depth)
    raise ValueError(_unsupported_where(where))


def normalize_filter(where: Any) -> Optional[Any]:
    """把任何支持的写法归一成过滤表达式节点（7.43，幂等；空条件 → `None`）。

    接受：`None` / 空序列 / 空迭代器（→ `None`）、`MetricWhere` / `MetricNot` / `MetricAll` / `MetricAny`
    节点（原样返回）、映射 `{"metric","op","value"}`、映射 `{"all": [...]}` / `{"any": [...]}` / `{"not": ...}`、
    三元组 `(metric, op, value)`，以及以上元素的任意可迭代序列（序列 = 隐式 AND：单元素返回该元素本身，
    多元素包成 `MetricAll`）。规范化：同类型 `MetricAll` / `MetricAny` 嵌套展平、双重 `MetricNot` 消去；
    原始写法的逻辑嵌套层数超过 `FILTER_MAX_DEPTH`（32）报 `指标条件嵌套超过最大深度 32`。
    报错文案与 `normalize_where` 对平铺条件逐字一致（字符串 / bytes 单值 → `指标条件 ... 不支持（...）`；
    长度不对且不含条件项的元组 / 列表 → `指标条件元组必须是 (metric, op, value) 三元组，得到 ...`；
    映射既不含逻辑键又不恰好是 metric / op / value → `指标条件映射需要且只包含 metric / op / value 三个键，得到 [...]`）。

    7.45 起还接受五个语法糖节点（`MetricBetween` / `MetricContains` / `MetricStartswith` / `MetricEndswith` /
    `MetricRegex`）原样返回（幂等），以及 `op` ∈ `FILTER_SUGAR_OPS` 的三元组 `(metric, op, value)` 与映射
    `{"metric", "op", "value"}`（构造对应语法糖节点，`between` 的 value 为 `(下界, 上界)` 二元组）；
    语法糖节点可放进 `all` / `any` / `not` 与序列（隐式 AND）任意嵌套。

    7.47 起还接受 `MetricCompare` 节点（原样返回，幂等），可放进 `all` / `any` / `not` 与序列任意嵌套；直接传
    `MetricBinary`（或把它放进 `all` / `any` / 序列）报
    `算术节点 (kills + 1) 不能直接作为过滤条件，请用 MetricCompare 比较`。

    7.48 起 `MetricCall` 同样不能直接当条件（或放进 `all` / `any` / 序列），报
    `算术节点 abs(kills) 不能直接作为过滤条件，请用 MetricCompare 比较`。

    7.49 起 `MetricAggregate` 不能直接当条件（或放进 `all` / `any` / 序列），报
    `聚合节点 avg(kills) 不能直接作为过滤条件，请用 MetricCompare 比较`。

    7.50 起 `MetricNeg`（一元负号）同样不能直接当条件（或放进 `all` / `any` / 序列），报
    `算术节点 -kills 不能直接作为过滤条件，请用 MetricCompare 比较`。

    7.53 起 `MetricQuantile`（任意整数分位）与 `MetricAggregate` 同口径：直接传（或放进 `all` / `any` / `not`）报
    `聚合节点 quantile(kills, 90) 不能直接作为过滤条件，请用 MetricCompare 比较`。

    7.55 起 `MetricWeighted`（跨点加权聚合）也同口径：直接传（或放进 `all` / `any` / `not`）报
    `聚合节点 wavg(kills, steps) 不能直接作为过滤条件，请用 MetricCompare 比较`。

    7.56 起 `MetricGroupAggregate` / `MetricGroupWeighted`（按轴分组聚合 / 分组加权聚合）也同口径：直接传（或放进 `all` / `any` /
    `not`）报 `聚合节点 avg_by(g, kills) 不能直接作为过滤条件，请用 MetricCompare 比较`（分组加权为
    `聚合节点 wavg_by(g, kills, steps) 不能直接作为过滤条件，请用 MetricCompare 比较`）；外面套 `MetricNeg` 时走算术节点分支报
    `算术节点 -avg_by(g, kills) 不能直接作为过滤条件，请用 MetricCompare 比较`。

    7.57 起 `MetricGroupQuantile`（按轴分组任意整数分位 `quantile_by(axis, metric, q)`）也同口径：直接传（或放进 `all` / `any` /
    `not`）报 `聚合节点 quantile_by(g, kills, 90) 不能直接作为过滤条件，请用 MetricCompare 比较`；外面套 `MetricNeg` 时走算术节点分支报
    `算术节点 -quantile_by(g, kills, 90) 不能直接作为过滤条件，请用 MetricCompare 比较`。

    7.58 起 `MetricGroupWeightedQuantile`（按轴分组加权分位 `wquantile_by(axis, metric, weight, q)`）也同口径：直接传（或放进
    `all` / `any` / `not`）报 `聚合节点 wquantile_by(g, kills, steps, 50) 不能直接作为过滤条件，请用 MetricCompare 比较`；外面套
    `MetricNeg` 时走算术节点分支报 `算术节点 -wquantile_by(g, kills, steps, 50) 不能直接作为过滤条件，请用 MetricCompare 比较`。

    7.59 起归一出表达式后再经 `_fold_constants_expr` 自动常量折叠（算术常量折成 `float`、聚合输入 / 权重按 `_fold_operand` 口径；
    未变化时返回原对象，幂等）：`MetricCompare(MetricBinary("/", 1, 2), "==", 0.5)` 归一成 `MetricCompare(0.5, "==", 0.5)`，
    `MetricNot` / `MetricAll` / `MetricAny` 的孩子同样被折；折叠不改变合法性校验（直接传算术节点 / 聚合节点仍按上面文案报错）。

    7.60 起四类分组节点的 `axis` 可以是轴元组（多轴分组 `g × h × ...`）：归一 / 折叠不改轴参数，直接传多轴分组节点同样报
    `聚合节点 avg_by((g, h), kills) 不能直接作为过滤条件，请用 MetricCompare 比较`。

    7.61 起归一时的自动折叠还包含含指标名的代数化简（`_simplify_binary` 12 条）：`kills * 1 >= 1` 归一成 `MetricCompare("kills", ">=", 1)`、
    `0 - kills >= 0` 归一成 `MetricCompare(MetricNeg("kills"), ">=", 0)`、`kills - kills == 0` 归一成 `MetricCompare(0.0, "==", 0)`、
    `kills * 0 >= 1` 归一成 `MetricCompare(0.0, ">=", 1)`；直接传算术 / 聚合等节点的合法性校验仍先于折叠（报错文案用原式描述）。

    7.62 起自动折叠还做乘除 `-1` 改写、双重取反消去、标量函数幂等 / 同参消去：`kills * -1 >= -2` 归一成 `MetricCompare(MetricNeg("kills"), ">=", -2)`、
    `-(-kills) == 2` 归一成 `MetricCompare("kills", "==", 2)`、`min(kills, kills) >= 2` 归一成 `MetricCompare("kills", ">=", 2)`、
    `abs(abs(kills)) > 3` 归一成 `MetricCompare(MetricCall("abs", "kills"), ">", 3)`；`x / x` / `0 / x` / `x // 1` / `x % 1` 仍不化简；
    直接传算术 / 聚合等节点的合法性校验仍先于折叠（`MetricNeg(MetricNeg("kills"))` 直接当条件仍报 `算术节点 -(-kills) 不能直接作为过滤条件，请用 MetricCompare 比较`）。

    7.64 起自动折叠不改嵌套聚合输入：`avg(avg_by(g, kills * 1))` 归一成 `MetricAggregate("avg", MetricGroupAggregate("avg_by", "g", "kills"))`；
    直接传外层聚合节点报 `聚合节点 avg(avg_by(g, kills)) 不能直接作为过滤条件，请用 MetricCompare 比较`（文案用外层节点描述）。

    7.68 起叶子谓词 `MetricWhere` / `MetricBetween` 的指标位可以是表达式节点（三元组 `(node, op, value)` / 映射 `{"metric": node, ...}` 写法
    归一后即节点写法，`between` 的 value 仍是 `(下界, 上界)` 二元组）；归一时 `MetricWhere` / `MetricBetween` 的指标位走 `_fold_metric_slot`
    自动折叠/化简（`(kills * 1, ">=", 1)` → `MetricWhere("kills", ">=", 1)`、`MetricWhere(MetricNeg(MetricNeg("kills")), ">=", 0)` → `MetricWhere("kills", ">=", 0)`、
    `MetricBetween(MetricBinary("-", "kills", "kills"), 0.0, 0.0)` 保持原节点不折成常量），`MetricCompare` / 逻辑节点口径不变。

    7.70 起四个字符串语法糖的指标位同样接纳表达式节点：三元组 `(node, "contains", "x")` / 列表 / 映射 `{"metric": node, "op": "regex", "value": "^k"}`
    归一回 `MetricContains(node, "x")` / `MetricRegex(node, "^k")`，并走同一 `_fold_metric_slot` 自动折叠（`(MetricBinary("+", "name", 0), "contains", "com")`
    → `MetricContains("name", "com")`、`MetricNeg(MetricNeg("name"))` → `"name"`；折成数值常量保持原节点）；文本 / 正则校验顺序不变
    （先指标位后文本 / 模式）；非节点非字符串的非法指标位三元组仍报旧文案 `指标条件元组必须是 (metric, op, value) 三元组，得到 ...`。
    """
    return _fold_constants_expr(_normalize_filter(where, 0))


def check_filter_expr(where: Any) -> Any:
    """`filter_grid` 的 `where` 入口校验（7.43，六个 what-if / 代价-收益结果类共用）。

    `normalize_filter(where)` 归一后为 `None`（`None` / `[]` / `()` / `set()` / 空迭代器）→
    `ValueError("filter_grid 至少需要一个指标条件（where）")`；否则返回归一后的表达式节点
    （`MetricWhere` / `MetricNot` / `MetricAll` / `MetricAny`，7.45 起含五个语法糖节点，7.47 起含 `MetricCompare`）；
    直接传 `MetricBinary` / `MetricCall` 报 `算术节点 ... 不能直接作为过滤条件，请用 MetricCompare 比较`；
    7.49 起直接传 `MetricAggregate` 报 `聚合节点 ... 不能直接作为过滤条件，请用 MetricCompare 比较`；
    7.50 起直接传 `MetricNeg` 报 `算术节点 ... 不能直接作为过滤条件，请用 MetricCompare 比较`；
    7.53 起直接传 `MetricQuantile` 同样报 `聚合节点 ... 不能直接作为过滤条件，请用 MetricCompare 比较`；
    7.55 起直接传 `MetricWeighted` 同样报 `聚合节点 ... 不能直接作为过滤条件，请用 MetricCompare 比较`；
    7.56 起直接传 `MetricGroupAggregate` / `MetricGroupWeighted` 同样报 `聚合节点 ... 不能直接作为过滤条件，请用 MetricCompare 比较`；
    7.57 起直接传 `MetricGroupQuantile` 同样报 `聚合节点 quantile_by(g, kills, 90) 不能直接作为过滤条件，请用 MetricCompare 比较`；
    7.58 起直接传 `MetricGroupWeightedQuantile` 同样报 `聚合节点 wquantile_by(g, kills, steps, 50) 不能直接作为过滤条件，请用 MetricCompare 比较`。
    """
    expr = normalize_filter(where)
    if expr is None:
        raise ValueError(FILTER_GRID_NO_CONDITIONS)
    return expr


def _describe_operand(node: Any) -> str:
    text = _describe_node(node)
    if isinstance(node, (MetricWhere, MetricCompare)) or _is_sugar_node(node):
        return text
    return f"({text})"


def _describe_node(node: Any) -> str:
    if isinstance(node, MetricWhere):
        return f"{_describe_arith(node.metric)} {node.op} {node.value!r}"
    if isinstance(node, MetricCompare):
        return f"{_describe_arith(node.left)} {node.op} {_describe_arith(node.right)}"
    if isinstance(node, MetricBetween):
        return f"{_describe_arith(node.metric)} between [{node.low!r}, {node.high!r}]"
    if isinstance(node, MetricContains):
        return f"{_describe_arith(node.metric)} contains {node.text!r}"
    if isinstance(node, MetricStartswith):
        return f"{_describe_arith(node.metric)} startswith {node.text!r}"
    if isinstance(node, MetricEndswith):
        return f"{_describe_arith(node.metric)} endswith {node.text!r}"
    if isinstance(node, MetricRegex):
        return f"{_describe_arith(node.metric)} regex {node.pattern!r}"
    if isinstance(node, MetricNot):
        return f"非({_describe_node(node.child)})"
    if isinstance(node, MetricAll):
        return " 且 ".join(_describe_operand(child) for child in node.children)
    if isinstance(node, MetricAny):
        return " 或 ".join(_describe_operand(child) for child in node.children)
    raise ValueError(_unsupported_where(node))


def describe_filter(node: Any) -> str:
    """把过滤表达式格式化成报错文案（7.43）。

    - `None` / 空序列 → `（空）`；叶子 `m op v`（`repr` 阈值，与 `describe_where` 一致）；
    - `MetricAll` 用 ` 且 ` 连接、`MetricAny` 用 ` 或 ` 连接，孩子是复合节点（`MetricNot` / `MetricAll` /
      `MetricAny`）时加圆括号；`MetricNot` → `非(...)`；
    - 入参先经 `normalize_filter` 归一（映射 / 序列写法与节点写法输出一致；双重取反消去后再格式化）；
    - 7.45 语法糖节点：`m between [lo, hi]`（`None` 边界输出 `None`）/ `m contains 'x'` / `m startswith 'x'` /
      `m endswith 'x'` / `m regex '^x'`，与 `MetricWhere` 一样按叶子处理（在 `all` / `any` 里不加圆括号）；
    - 7.47 `MetricCompare`：`_describe_arith(左) op _describe_arith(右)`（指标名原样、数值 `repr`、`MetricBinary`
      写成 `(左 op 右)`，如 `(kills + backpressure_steps) > 9`），与 `MetricWhere` 一样按叶子处理；
    - 7.48 `MetricCall`：`_describe_arith` 写成 `名(参1, 参2, ...)`（实参里的算术子式保留自己的括号，如
      `abs((kills - 1))`、`clamp((kills + steps), 0, 10)`、`max(min(a, b), abs(c))`）；
    - 7.49 `MetricAggregate`：`_describe_arith` 写成 `名(指标)`（如 `kills > avg(kills)`、`(kills - avg(kills)) >= 1`、
      `clamp(kills, 0, floor(steps)) == 2`）；
    - 7.50 `MetricNeg`：`_describe_arith` 写成 `-` + 内层描述（如 `-kills <= -2`、`-(kills + 1) >= 0`、`-(-kills) == 2`、
      `-abs(kills) >= 0`、`-avg(kills) < 0`、`-(-2.5) > 0`），`%` / `**` 仍按 `MetricBinary` 写成 `(kills % 2)`、`(steps ** 2)`；
    - 7.53 `MetricQuantile`：`_describe_arith` 写成 `quantile(指标, q)`（如 `kills >= quantile(kills, 90)`、
      `(quantile(kills, 50) + quantile(kills, 95)) >= 7`）；
    - 7.55 `MetricWeighted`：`_describe_arith` 写成 `名(取值, 权重)`（如 `reclaimed_file_kb >= wavg(reclaimed_file_kb, backpressure_steps)`、
      `kills >= wsum(kills, (steps + 1))`）；
    - 7.56 `MetricGroupAggregate` / `MetricGroupWeighted`：`_describe_arith` 写成 `名(轴, 取值)` / `名(轴, 取值, 权重)`（轴名原样不加引号，如
      `kills >= avg_by(backpressure.some_threshold, kills)`、`free_kb >= wavg_by(group.bg.high_kb, free_kb, (throttled + 1))`）；
    - 7.57 `MetricGroupQuantile`：`_describe_arith` 写成 `quantile_by(轴, 取值, q)`（轴名原样不加引号，如
      `kills >= quantile_by(backpressure.some_threshold, kills, 90)`）；
    - 7.58 `MetricGroupWeightedQuantile`：`_describe_arith` 写成 `wquantile_by(轴, 取值, 权重, q)`（轴名原样不加引号，如
      `kills >= wquantile_by(backpressure.some_threshold, kills, reclaimed_file_kb, 90)`、
      `peak_some > wquantile_by(backpressure.some_threshold, peak_some, (1.0 - (swap_cost_some_per_mb / 2.56)), 90)`）；
    - 7.59 常量折叠：入参先经 `normalize_filter`（自动折叠常量），因此常量算术子式按折后值 `repr` 输出（`(1 / 2) == 0.5` →
      `0.5 == 0.5`、`-(-2.5) > 0` → `2.5 > 0`、`-0 == 0` → `-0.0 == 0`、`kills > (1 + 2)` → `kills > 3.0`）；
    - 7.60 多轴分组：分组节点的轴元组写成 `(g, h)`（如 `kills >= avg_by((g, h), kills)`、
      `kills >= wquantile_by((g, h), kills, steps, 50)`、`kills >= avg_by((g, h, k), kills)`）；单轴写法输出与 7.56 ~ 7.58 逐字一致；
    - 7.61 代数化简：归一即化简，描述按化简后的表达式输出（如 `(kills + 0) >= 1` → `kills >= 1`、`(0 - kills) >= 0` → `-kills >= 0`、
      `(kills - kills) == 0` → `0.0 == 0`、`(kills ** 0) == 1` → `1.0 == 1`、`(kills * 1) > 0` → `kills > 0`）；
      空结果报错文案同样回显化简后的条件；
    - 7.62 代数化简（乘除 `-1` / 双重取反消去 / 标量函数幂等与同参消去）：同样先归一后描述（`(kills * -1) >= -2` → `-kills >= -2`、
      `-(-kills) == 2` → `kills == 2`、`min(kills, kills) >= 2` → `kills >= 2`、`abs(abs(kills)) > 3` → `abs(kills) > 3`）；
    - 平铺条件（叶子或叶子组成的 `MetricAll`）的输出与 `describe_where` 逐字符一致。
    - 7.68 `MetricWhere` / `MetricBetween` 的指标位是表达式节点时按 `_describe_arith` 描述（`(kills + 1) >= 2`、`(kills - 1) between [0, 2]`、
      `avg_by(g, kills) >= 4`）；字符串指标名输出与旧版逐字一致。
    - 7.70 四个字符串语法糖节点的指标位是表达式节点时同样按 `_describe_arith` 描述（`(kills + 1) contains 'x'`、`(kills - 1) startswith 'x'`、
      `-kills endswith 'x'`、`abs(kills) regex '^k'`）；字符串指标名输出与旧版逐字一致。
    """
    expr = normalize_filter(node)
    if expr is None:
        return "（空）"
    return _describe_node(expr)


def _predicate_actual(
    node: Any,
    point: Any,
    metric_getter: Callable[[Any, str], Any],
    aggregates: Optional[Mapping[Any, Any]],
    axis_getter: Optional[Callable[[Any, str], Any]],
) -> Any:
    """7.68：叶子谓词（`MetricWhere` / 语法糖节点）在 `point` 上的「指标位取值」—— `metric` 是 `str` 指标名时走旧口径
    `metric_getter(point, metric)`（原始取值 `None` / `bool` / 字符串等照旧交 `metric_matches` / `sugar_matches` 处理、报错文案不变）；
    `metric` 是表达式节点时走 `_arith_value`（逐点求成 `float`，`aggregates` / `axis_getter` 透传；`None` / `bool` / 非数值 / `NaN` /
    除零等按算术表达式文案报错，含聚合而 `aggregates` 为 `None` / 空时按 `_arith_value` 的聚合上下文文案报错）。
    7.70 起四个字符串语法糖节点（`MetricContains` / `MetricStartswith` / `MetricEndswith` / `MetricRegex`）的表达式指标位
    也走本函数，求成 `float` 后交 `sugar_matches` 按「不是字符串」报错（如 `指标 (kills + 1) 的取值 2.0 不是字符串，不能用 contains`）；
    指标位折成 `str` 指标名时仍走旧 `metric_getter` 口径。"""
    if isinstance(node.metric, str):
        return metric_getter(point, node.metric)
    return _arith_value(node.metric, point, metric_getter, aggregates, axis_getter)


def _eval_node(
    node: Any,
    point: Any,
    metric_getter: Callable[[Any, str], Any],
    aggregates: Optional[Mapping[Any, Any]] = None,
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> bool:
    if isinstance(node, MetricWhere):
        return metric_matches(_predicate_actual(node, point, metric_getter, aggregates, axis_getter), node)
    if _is_sugar_node(node):
        return sugar_matches(_predicate_actual(node, point, metric_getter, aggregates, axis_getter), node)
    if isinstance(node, MetricCompare):
        return _compare_matches(node, point, metric_getter, aggregates, axis_getter)
    if isinstance(node, MetricNot):
        return not _eval_node(node.child, point, metric_getter, aggregates, axis_getter)
    if isinstance(node, MetricAll):
        for child in node.children:
            if not _eval_node(child, point, metric_getter, aggregates, axis_getter):
                return False
        return True
    if isinstance(node, MetricAny):
        for child in node.children:
            if _eval_node(child, point, metric_getter, aggregates, axis_getter):
                return True
        return False
    raise ValueError(_unsupported_where(node))


def filter_by_metrics(
    points: Iterable[Any],
    where: Any,
    *,
    metric_getter: Callable[[Any, str], Any],
    axis_getter: Optional[Callable[[Any, str], Any]] = None,
) -> Tuple[Any, ...]:
    """按指标条件 / 布尔表达式过滤点序列（7.41；7.43 支持 all / any / not 嵌套组合；7.49 支持跨点聚合子表达式；7.56 支持按轴分组聚合）。

    `points` 任意可迭代对象（点 / 行的顺序即结果顺序，对象直接复用）；`where` 经 `normalize_filter` 统一
    （`None` / 空序列 → 全部保留且不求值）；`metric_getter(point, metric)` 返回该点的指标取值（未知指标由它
    自己抛错，文案与 `values()` 一致）。求值短路：`MetricAll` 遇到假、`MetricAny` 遇到真、叶子失败后都不再
    求值后续分支的指标。返回元组；不改入参。

    7.49 起表达式里含 `MetricAggregate`（如 `kills > avg(kills)`）时，先把 `points` 转成元组并在**整个候选点集**上
    用 `compute_aggregates(expr, points, metric_getter=metric_getter)` 把每个不同的聚合节点求值一次（单趟，不随过滤
    迭代收敛；聚合求值先于逐点过滤，其报错先抛出），再把 `聚合节点 → float` 字典经 `_eval_node` → `_compare_matches`
    → `_arith_value` / `_call_value` 逐层透传；表达式里没有任何聚合节点时不遍历候选点集、行为与 7.47 / 7.48 逐字节一致。
    7.53 起 `MetricQuantile` 与 `MetricAggregate` 同属这里的「聚合节点」（单趟求值一次、同一 `aggregates` 字典透传）；
    7.55 起 `MetricWeighted` 同属「聚合节点」。

    7.56 起 `MetricGroupAggregate` / `MetricGroupWeighted`（如 `kills >= avg_by(g, kills)`）同属「聚合节点」：`axis_getter`
    （默认 `point_axis`，读 `point.params[axis]`）同时传给 `compute_aggregates`（按轴上把候选点集分区、每组求一个组值，
    得到 `{轴取值: 组值}` 表）与 `_eval_node`（逐点经 `axis_getter(point, 轴名)` 取出该点所在组的组值再比较）；
    `aggregates` 里分组节点的值是 `{键: float}` 表，非分组节点仍是 `float`（`_arith_value` 按节点类型分别取值）；
    规则与 7.55 相同：分组节点只在当前候选点集（子网格 / 子报告）上**重新**分区求值，一次过滤里每个不同分组节点只算一次；
    表达式里没有任何聚合节点时不调用 `axis_getter`。

    7.57 起 `MetricGroupQuantile`（如 `kills >= quantile_by(g, kills, 90)`）同属「聚合节点」：求值口径与两类分组节点一致
    （`compute_aggregates` 按轴分区后每组求最近秩第 `q` 百分位得到 `{轴取值: 组值}` 表，`_arith_value` 逐点经 `axis_getter` 取所在组组值）。

    7.60 起四类分组节点的 `axis` 可以是轴元组（多轴分组，如 `kills >= avg_by(('g', 'h'), kills)`）：`compute_aggregates` 按取值元组
    分区求出 `{(v1, v2, ...): 组值}` 表，`_arith_value` 经 `_point_group_key` 取该点所在组（`axis_getter` 逐轴调用，口径不变）。

    7.64 起聚合输入里可含四类分组节点（分组聚合结果再聚合，如 `kills >= avg(avg_by(g, kills))`、`kills >= max_by(g, avg_by((g, h), kills))`）：
    `compute_aggregates` 按后序先算内层组值表、再算外层（透传已求出的 `aggregates` 与 `axis_getter`），逐点过滤时外层输入里的内层分组节点
    经 `_arith_value` 分组分支取所在组组值；标量聚合仍不能作输入（构造期已拦下），权重仍拒任何聚合。

    7.68 起叶子谓词 `MetricWhere` / `MetricBetween` 的指标位可以是表达式节点（如 `kills - avg_by(g, kills) >= 0`、
    `MetricBetween(MetricBinary("-", "reclaimed_file_kb", "kills"), 599, 600)`）：`compute_aggregates` 经 `_collect_aggregates` 收集指标位里的聚合节点
    （`str` 指标位不变），求值时 `_predicate_actual` 以 `_arith_value` 逐点求成 `float` 后交 `metric_matches` / `sugar_matches`；候选点集与
    `axis_getter` 口径不变。

    7.70 起四个字符串语法糖节点（`MetricContains` / `MetricStartswith` / `MetricEndswith` / `MetricRegex`）的指标位也可以是表达式节点：
    聚合收集、求值（`_predicate_actual` → `_arith_value` → `sugar_matches`）、归一折叠、描述全链路与 `MetricWhere` / `MetricBetween` 同口径
    （指标位折成 `str` 指标名时按旧 `metric_getter` 口径求值；仍是数值表达式时求成 `float`，`sugar_matches` 报「不是字符串」文案）。
    """
    expr = normalize_filter(where)
    if expr is None:
        return tuple(points)
    points_tuple = tuple(points)
    get_axis = point_axis if axis_getter is None else axis_getter
    aggregates = compute_aggregates(
        expr, points_tuple, metric_getter=metric_getter, axis_getter=get_axis
    )
    kept: List[Any] = []
    for point in points_tuple:
        if _eval_node(expr, point, metric_getter, aggregates, get_axis):
            kept.append(point)
    return tuple(kept)


def narrow_axis_values(
    axis_names: Sequence[str],
    axis_values: Mapping[str, Sequence[Any]],
    points: Iterable[Any],
) -> Dict[str, Tuple[Any, ...]]:
    """按保留下来的点收窄 `axis_values`（7.41；不删轴、每轴按原 `axis_values` 顺序只留出现过的取值）。

    点的轴取值取自 `point.params[轴名]`。返回新的 `轴名 → 取值元组` 字典（未出现的轴为空元组 `()`）。
    """
    kept = tuple(points)
    narrowed: Dict[str, Tuple[Any, ...]] = {}
    for name in axis_names:
        present = {point.params[name] for point in kept}
        narrowed[name] = tuple(value for value in axis_values[name] if value in present)
    return narrowed
