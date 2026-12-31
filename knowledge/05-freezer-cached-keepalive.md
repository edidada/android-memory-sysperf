# 05 后台保活、Cached 进程与 App Freezer

> JD 能力点：后台保活与进程冻结策略、多任务留存/被杀问题治理。
> 对应代码验证：`code/python/sysperf/freezer_model.py`（缓存进程/冻结状态机模型）。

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

## 3. App 层的"保活"手段（从系统治理视角看）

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

## 7. 自查清单

- [ ] 能说出 3 个让进程 adj 变高的合法手段
- [ ] 能查 `cached_apps_freezer` 并解释冻结开关
- [ ] 能看懂 `dumpsys activity processes` 里进程的 frozen/cached 状态
- [ ] 会写一份"误杀问题"的定位步骤清单
