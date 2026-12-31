# 05 后台保活、Cached 进程与 App Freezer

> JD 能力点：后台保活与进程冻结策略、多任务留存/被杀问题治理。
> 对应代码验证：`code/python/sysperf/freezer_model.py`（缓存进程/冻结状态机模型）、`code/python/sysperf/keepalive_policy.py`（前台服务/绑定/作业保活下的冻结资格 + JobScheduler 配额与冻结唤醒约束模型）、`code/python/sysperf/dumpsys_state.py`（`dumpsys activity processes` / `dumpsys jobscheduler` 文本解析 + 回放校验）。

## 1. Cached 进程：什么是"缓存应用"

- 定义：没有任何前台/可见组件、没有前台服务、没有活跃绑定的进程，进入"缓存"状态；
- 目的：留着做热启动（下次打开不用重新冷启），但内存不够时要第一个被回收；
- 管理：AMS 用 LRU 列表（`ProcessList` 的 `mLruProcesses`）管理，越久没用的越靠后；
- adj 区间：`CACHED_APP_MIN_ADJ`(900) ~ `CACHED_APP_MAX_ADJ`(999)，越靠后分数越大，越先被 LMKD 杀；
- 数量上限：系统有缓存进程数量/内存相关的限制常量，防止缓存进程无限堆积。

## 2. App Freezer：把缓存进程"冻起来"

### 2.1 为什么需要冻结

缓存进程虽然后台不显示，但还会消耗 CPU（定时任务、唤醒、动画）、可能被调度抢占前台资源。冻结后：
- 进程被暂停调度（不占 CPU）；
- 内存仍然保留（没被杀，热启动依然快）；
- 相当于"低成本的保活"。

### 2.2 实现机制

- 内核侧：cgroup v2 的 `freezer` 控制器（`cgroup.freeze`），或旧实现的 binder freezer；
- 系统侧：AMS 的 `CachedAppOptimizer` / `Freezer` 逻辑决定何时冻结、何时解冻；
- 开关：`settings get global cached_apps_freezer`（`enabled` / `disabled` / `default`）；
- 观察：`adb shell dumpsys activity processes | grep -i frozen`，能看到 `isFrozen` 状态。

### 2.3 冻结时机

- 进程进入缓存后等待一段时间（防抖，避免刚切后台就冻，影响体验）；
- 解冻时机：用户再次打开、有广播/绑定/前台服务需要它；
- 冻结与 LMKD：冻结进程内存仍在，内存压力大时同样会被 LMKD 杀；
- 冻结的代价：解冻延迟；某些进程（播放音乐、导航、下载）不能被冻，需要靠 adj（前台服务=200）保活。

### 2.4 前台服务 / 绑定 / 运行中作业对冻结的影响（模型：`KeepAliveProcess`）

真实系统里"能不能冻"不是只看进程是否在后台，而是看它**当前 adj 是否已经落到 cached 区间**：
带前台服务（adj=200，`PERCEPTIBLE_APP_ADJ`）、被前台服务/顶层/可见组件绑定（`ProcessServiceRecord` 里存在对应绑定记录）、
或正在执行 JobService（JobScheduler 作业通过绑定 service 运行）时，进程都不在 cached 区间，App Freezer 不会把它当冻结候选。

`keepalive_policy.py` 的教学模型用三种保活来源表达上述约束：

| 保活来源 | 模型 API | 现实对应 | 冻结效果 |
| --- | --- | --- | --- |
| 前台服务（按类型，如 `mediaPlayback`、`dataSync`、`camera`、`location`） | `start_foreground_service(kind, now)` / `stop_foreground_service(kind, now)` | `ServiceRecord` 前台服务 + FGS 类型；adj=200 | 存在时进程保持 active，不冻结；冻结中启动会先解冻（`thaw_count+1`） |
| 跨进程绑定（`top` / `visible` / `foregroundService`） | `add_binding(flag, now)` / `remove_binding(flag, now)` | `ConnectionRecord` 的 bind flag（`BIND_*`）与 client 进程 adj | 同上；绑定到来触发解冻 |
| 运行中的 JobScheduler / WorkManager 作业 | `job_started(job_id, now)` / `job_finished(job_id, now)` | JobService 绑定执行期间进程 adj 高于 cached | 同上；作业结束才重新计时 |

关键迁移规则（`KeepAliveConfig`：`debounce_ms=10_000` 对应 `freeze_debounce_timeout`，`reenter_defer_ms=30_000` 为保活解除后的额外缓冲，`freeze_enabled` 对应 `cached_apps_freezer` 开关）：

1. `on_background(now)`：若**仍有保活**且不是激进策略（`allow_freeze_with_keepalive=False`），进程保持 active（因为 adj 还高于 cached）；没有保活才进入 cached 并记录 `cached_since = now`；
2. `tick(now)`：仅当 `state == CACHED`、`can_freeze()` 为真（冻结开关打开且无保活阻碍）、且 `now - cached_since >= debounce_ms` 时进入 frozen；
3. **保活全部解除**（最后一个前台服务/绑定/作业都结束）且进程不在顶层（`top=False`）时：`cached_since = now + reenter_defer_ms`，即先缓冲 30s 再开始 10s 防抖，总共 40s 后才允许冻结——避免"前台服务刚停就被冻、用户马上回来要解冻"；
4. 冻结中的进程收到任何保活事件：先解冻回 active（`thaw_count += 1`），再按 active 处理；`thaw_count` 就是评估"冻结-唤醒抖动"的计数器；
5. `freeze_block_reason()` 给出可直接打日志/写测试的原因字符串：`freeze_disabled`，或 `keepalive:foregroundService:mediaPlayback,binding:top,job:3`（顺序固定：前台服务类型 → 绑定标志 → 作业 id）；
6. `advance_all(procs, now)`：批量推进并返回 `(frozen, blocked)`，`blocked` 是未冻结但存在冻结阻碍的进程，便于做"该冻的没冻 / 不该冻的冻了"的批量验收。

> 面试表达：**"冻结的前置条件是进程先成为 cached；前台服务、绑定、运行中作业都在把 adj 往回拉，所以我的策略模型里先判断保活集合是否为空，再算防抖，而不是直接按后台时间冻结。"**

### 2.5 JobScheduler 配额与冻结进程唤醒约束（模型：`JobQuotaTracker` / `JobWakeScheduler`）

后台保活的另一条主线是 JobScheduler：App 想靠 Job 定时醒来干活，系统用配额与 Doze 限制它；而**冻结进程被 Job 唤醒必须先去冻结**，这正是"冻结策略"与"后台任务"的交叉点。

**（1）配额模型（教学值，方向性建模 Android 16 的配额收紧）**

| 维度 | 默认值（`JobQuotaPolicy`） | 说明 |
| --- | --- | --- |
| 窗口 `window_ms` | 24h | 按包、按窗口统计已用运行时长，跨窗口重置（`next_reset_ms`） |
| 常规作业配额 `regular_quota_ms` | 600_000 ms（10min） | 活跃分桶 + 前台调度 + 未与 FGS 并发时的满额 |
| 待机分桶倍率 `regular_quota_background_ratio` | 0.5 | 非 `active` 分桶（`working_set`/`frequent`/`rare`/`restricted`）收紧 |
| 后台/FGS 并发倍率 `fgs_regular_ratio` | 0.5 | `in_foreground=False` 或 `fgs_running=True` 时收紧（对应 Android 16 "是否前台启动、是否与 FGS 同时运行"调整配额） |
| 加急通道 `expedited_quota_ms` | 120_000 ms（2min） | 独立通道，不受前台/FGS 倍率影响；非 active 分桶同样 ×0.5 → 60s |
| 配额下限 `min_quota_ms` | 60_000 ms | 防止倍率叠乘趋近 0 |

- `reserve(job, now, standby_bucket=..., in_foreground=..., fgs_running=...)` 返回 `QuotaDecision(allowed, kind, remaining_ms, quota_ms, reason, used_ms)`；
  `allowed=True` 时立即把 `runtime_ms` 计入已用；放不下则 `reason="quota_exhausted"` 且不扣配额（`used_ms` 保持原值）；
- 常规与加急两条通道互相隔离，不同包也互相隔离；
- 课内例：`600_000 × 0.5(后台) × 0.5(rare) = 150_000`；`120_000 × 0.5 = 60_000`。

**（2）冻结进程唤醒约束（`JobWakeScheduler.request`）**

判定顺序固定，保证"延后的作业不会白解冻、也不会白扣配额"：

1. **深度 Doze**且不是加急作业、当前时刻还在下一个维护窗口之前 → `WakeDecision(accepted=False, deferred=True, run_at_ms=维护窗口, thawed=False, reason="doze_deferred")`，**不解冻进程、不扣配额**；
2. **配额预留失败** → `accepted=False, deferred=True, run_at_ms=next_reset_ms(pkg, now)`（窗口重置时刻），`reason="quota_exhausted"`，**不解冻**；
3. **接受**：若进程处于 frozen 先调用 `job_started` 解冻（`thaw_count+1`），`run_at_ms = now + thaw_latency_ms`（默认 50ms，估算解冻到可执行的首包延迟；未冻结则 `thaw_latency_ms=0`），`thawed` 标记本次是否发生解冻；
4. 作业登记为 `running_jobs` 后，进程因 `keepalive:job:<id>` 保持 active，执行期间不会被再次冻结；
5. `complete_job(proc, job_id, now)` 结束作业：移除保活后按 2.4 规则回到 cached 并重新计算 `cached_since = now + reenter_defer_ms`，之后 `tick` 才可能再次冻结。

**（3）对排查的意义**

- 看到"App 后台任务没跑/迟到"：先分清是**配额耗尽**（延后到窗口重置，通常小时级）、**Doze 维护窗口**（延后到下一个窗口）还是**冻结**（本应 50ms 级解冻即可运行，但需要确认 `thaw_count` 是否异常增长）；
- 看到"后台电耗高/内存驻留多"：统计单位时间内的 `thaw_count` 与 Job 运行时长，判断是否是"冻结-唤醒"频繁抖动，或是 App 用 FGS + Job 并发抢占配额；
- 真机证据来源：`dumpsys jobscheduler`（配额与历史）、`dumpsys deviceidle`（Doze/维护窗口）、`dumpsys activity processes | grep -i frozen`（冻结状态）、`logcat -b events | grep -E "am_freeze|am_job"`。

### 2.6 真机状态解析与回放校验（模型：`dumpsys_state.py`）

2.4 / 2.5 的 `KeepAliveProcess` / `JobQuotaTracker` 输入靠手工登记。真机上要回答的是："这台机器现在的冻结状态、保活来源、配额用量，和模型预期一致吗？" 本节把 `dumpsys activity processes` 与 `dumpsys jobscheduler` 的文本喂给模型做回放。

**（1）`dumpsys activity processes` → `ActivityProcessRecord`（`parse_activity_processes`）**

| dump 里的行 | 模型字段 | 说明 |
| --- | --- | --- |
| `Proc # 3: cch  F/ /P  trm: 0 2302:com.example.chat:push/u0a103 (frozen)` | `slot / kind / pid / name / uid` | `kind` 前缀：`cch` 缓存、`svc` 服务、`fg`/`top` 前台、`prc` 常驻、`vis`/`rec` … |
| `oom: max=999 curRaw=920 setRaw=920 cur=920 set=920` | `adj / set_adj` | `cur=` 生效 adj（缓存区间 900~999），`set=` AMS 设定值；缺 `cur=` 时回退 `curRaw=` |
| `isFrozen=true`（或 `frozen=true`） | `frozen` | App Freezer 冻结态 |
| `thawCount=3` | `thaw_count` | 设备侧累计解冻次数 |
| `fgServices=[dataSync]` / `bindings=[top]` / `runningJobs=[2001]` | `fg_services / bindings / running_jobs` | **跨 dump 汇总行**（真机分别来自 `dumpsys activity services` / `connections` / `jobscheduler`），fixture 合并进进程块；`keepalive_reasons()` 输出顺序与 `KeepAliveProcess` 一致 |

- `observed_state`：`frozen` 优先 → `cch` 记 `cached` → 其余 kind 记 `active`；
- `is_foreground()`：`fg`/`top` 前缀，或 `adj ≤ 0`（`prc`、`system` 等持久进程），对应模型里的 `top` 标志；
- 解析器对未知行忽略；缺 `oom:` 记 `adj=None`、缺列表记空、`runningJobs` 里非数字项跳过。

**（2）`dumpsys jobscheduler` → `SchedulerSnapshot`（`parse_jobscheduler`）**

只取键值子集：`Package <pkg>` 块内 `standbyBucket=`（也接受 `Standby bucket: 30 (FREQUENT)`，数字按 AppStandby 常量 5=exempted、10=active、20=working_set、30=frequent、40=rare、45=restricted、50=never 归一）、`inForeground=`、`regularUsedMs=`、`expeditedUsedMs=`、`activeJobs=[...]`；全局 `inDeepDoze=`、`nextMaintenanceWindowMs=`。缺省：分桶 `active`、前台 `True`、用量 0、作业空；同包后者覆盖前者。

**（3）回放规则（`replay_activity(snapshots, config)`）**

1. 按 `ts_ms` 升序；每进程**第一次出现**的快照只做基线定种（按 `observed_state` / `top` / 保活集合落到模型状态与 `cached_since` 估计），不判定——避免把"回放窗口之前就已经冻结"误报成偏差；
2. 之后每份快照：先同步 `top`（`on_foreground` / `on_background`），再按差集增删前台服务、绑定、作业（会触发解冻、`reenter_defer` 重新计时）→ `tick(ts)` → 比较模型状态与 `observed_state`；
3. 不一致记 `ReplayMismatch(ts_ms, name, kind, detail)`，`kind = model_<模型状态>_observed_<观测状态>`，`detail` 带 `kind/adj/keepalive/block`；`agreement = matched / evaluations`；
4. `thaw_count` 两种口径：`observed_thaw_delta = Σ(末次观测 thawCount − 首次观测 thawCount)`，`model_thaw_count = Σ 进程模型 thaw_count`；
5. 快照间隔要小于 `debounce_ms`（默认 10s），否则"进缓存→冻结"的瞬间会被采样粒度错过。

**（4）四份快照走查（`tests/fixtures/activity_processes_t1~t4.txt`）**

| t(ms) | nav(fg) | system(prc) | app(cch) | chat:push | sync(svc→cch) |
| --- | --- | --- | --- | --- | --- |
| 0（基线） | active，bindings=[top] | active，adj -1000 | cached(since=0)，thawCount=2 | **frozen**，thawCount=3 | active，fgServices=[dataSync] |
| 15000 | active | active | **frozen**（15000≥10000） | 作业 2001 到来 → 解冻，thaw=1，active | active |
| 55000 | active | active | frozen | 作业完成（55000）→ cached，since=55000+30000=85000 | 前台服务停止 → cached，since=85000 |
| 95000 | active | active | frozen | 95000−85000=10000≥10000 → **frozen** | 同左 → **frozen** |

回放结果：15 次判定（5 进程 × 3 份后续快照）全部一致，`model_thaw_count = observed_thaw_delta = 1`（chat:push 被作业 2001 唤醒）。

**（5）回放能发现的三类偏差**

| mismatch kind | 含义 | 常见原因 |
| --- | --- | --- |
| `model_cached_observed_frozen` | 模型认为防抖未满/不该冻，设备已冻 | 真机 `freeze_debounce_timeout` 比模型小、厂商更激进、快照粒度过粗 |
| `model_active_observed_frozen` | 模型认为有保活（前台服务/绑定/作业），设备仍冻了 | 漏登记的保活来源、厂商激进冻结（类似 `allow_freeze_with_keepalive`）、保活已释放但快照还没反映 |
| `model_active_observed_cached` / `model_frozen_observed_active` | 设备已进缓存/已解冻，模型仍 active/frozen | 未建模的保活（sync adapter、厂商白名单）或解冻事件（广播、Job、bind）不在模型事件流里 |

**（6）配额核对（`reconcile_jobscheduler`）**

用真实分桶/前台/已用时长复算 `JobQuotaTracker.quota_for`，每包每通道一条 `JobQuotaFinding`：`over_quota`（设备用量超过模型配额，说明模型倍率更紧或真机超配运行）、`exhausted_with_active_jobs`（剩余 0 但设备上仍有作业在跑）。例（fixture）：chat 位于 `frequent` 且 `inForeground=false` → 常规配额 `600000×0.5×0.5=150000`，已用 150000 恰好用尽且 `[2001]` 仍在跑；sync 位于 `working_set`、`inForeground=false` → 配额 150000 但已用 160000 → `over_quota=True`（真实设备行为与教学倍率的差异点）。

> 面试表达："我会用 `dumpsys activity processes` + `dumpsys jobscheduler` 按时间抓多份快照回放进模型：每个进程首次出现只定基线，后续每份快照只按 top 和保活集合做增量迁移，再比对 frozen/cached/active 三态，不一致按 `model_*_observed_*` 归类；`thaw_count` 用设备增量与模型解冻次数对账。这样能直接暴露'该冻没冻、不该冻却冻了'和配额倍率偏差。"

## 3. App 层的“保活”手段（从系统治理视角看）

| App 手段 | 系统层对应机制 | 系统治理关注点 |
| --- | --- | --- |
| 前台服务 + 常驻通知 | `PERCEPTIBLE_APP_ADJ`(200) | FGS 类型限制、通知滥用、电量 |
| `startForegroundService` 超时 | FGS 超时限制（新版本更严） | ANR/异常 |
| 双进程 / 守护进程 | 多进程 + 互相拉起 | 被系统识别为异常驻留 |
| `AlarmManager` 定时唤醒 | 唤醒锁、Doze | 后台耗电 |
| `JobScheduler` / `WorkManager` | Job 配额管理 | 被限制后会延迟/失败 |
| 广播拉活 | 隐式广播限制 | 新版本限制 |
| 通知栏 / 桌面小组件 | 系统 UI 绑定 | 正常场景 |

> 关键认知：**保活本质是提高进程优先级/降低被杀概率**；系统性能团队的职责一侧是尽量不误杀用户需要的进程，另一侧是治理"无意义常驻"。

## 4. 误杀 / 过度驻留问题怎么排查

**误杀（用户需要的进程被杀）**
1. 确认进程被杀的原因：`logcat -b events | grep am_kill`，看 `oom_adj` 和 reason；
2. 看被杀时的 `adj` 是否太低（是否应该有前台服务/绑定）；
3. 看 LMKD 阈值是否过激、PSI 是否真的高；
4. 看冻结策略是否导致"冻结后更容易被杀"。

**过度驻留（不该活的进程一直活着）**
1. `dumpsys activity processes` 看常驻进程的 adj/状态；
2. 看是否有前台服务滥用、多进程互相拉起；
3. 看冻结开关是否开启、是否生效。

## 5. 相关命令

```bash
adb shell settings get global cached_apps_freezer
adb shell dumpsys activity processes | grep -iE "frozen|Cached"
adb shell device_config get activity_manager_native_boot freeze_debounce_timeout
adb shell dumpsys activity service <pkg>      # 前台服务信息
adb shell logcat -b events | grep -E "am_kill|am_proc_died|am_freeze"
```

## 6. 面试重点问题

1. 缓存进程和冻结进程是什么关系？冻了还能被 LMKD 杀吗？
2. 为什么冻结要加防抖时间？
3. 你的 App 高频被后台杀掉，从系统层你会怎么查？如何证明是 LMKD 还是内核 OOM 还是 App 自己崩了？
4. 前台服务在 Android 14+ 有哪些限制？对保活策略有什么影响？
5. 你怎么评估"冻结策略"带来的体验收益与代价（解冻延迟）？
6. 一个进程有前台服务（`mediaPlayback`）时能冻结吗？前台服务停止后多久才会重新进入 cached 并允许冻结？为什么要有这段缓冲（`reenter_defer_ms`）？
7. 冻结进程被 JobScheduler 唤醒会发生什么？如果作业配额耗尽或者处于深度 Doze，进程会不会被提前解冻？如何用 `thaw_count` 与配额用量判断"冻结-唤醒抖动"？
8. 怎么用 `dumpsys activity processes` 和 `dumpsys jobscheduler` 做模型回放校验？`model_active_observed_frozen` 和 `model_active_observed_cached` 各说明什么问题？为什么回放时第一份快照只定基线不判定？

## 7. 自查清单

- [ ] 能说出 3 个让进程 adj 变高的合法手段
- [ ] 能查 `cached_apps_freezer` 并解释冻结开关
- [ ] 能看懂 `dumpsys activity processes` 里进程的 frozen/cached 状态
- [ ] 会写一份"误杀问题"的定位步骤清单
- [ ] 能画出"保活事件（前台服务/绑定/作业）→ active，保活解除 → buffered cached → debounce → frozen"的状态迁移，并说出 `thaw_count` 的意义
- [ ] 能解释 JobScheduler 配额窗口、待机分桶/FGS 并发倍率，以及"配额耗尽 / Doze 延后时不解冻、不扣配额"的判定顺序
- [ ] 能拿多份 `dumpsys activity processes` 快照回放 `KeepAliveProcess`，说出 `model_cached_observed_frozen` / `model_active_observed_frozen` / `model_active_observed_cached` 三类偏差的排查方向，以及快照间隔要小于 `freeze_debounce_timeout` 的原因
