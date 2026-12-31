# 00 从 Android App 开发到系统层：认知地图

> 面向读者：只有 App 应用开发经验，想转 Android 系统 Framework / 内核内存性能方向。
> 这一篇先解决"我熟悉的东西和系统层是什么关系"，后面每一篇再逐个能力点深入。

## 1. App 开发看到的世界 vs 系统开发看到的世界

| 你熟悉的 App 概念 | 系统层对应物 | 谁在管理 |
| --- | --- | --- |
| `Activity` 生命周期 | `ActivityRecord` / `ActivityStarter` / `ActivityTaskSupervisor` | `system_server` 中的 AMS / ATMS |
| `Service`、`startForeground` | `ServiceRecord`、前台服务通知、FGS 类型 | AMS（`ActiveServices`） |
| `BroadcastReceiver`、`ContentProvider` | 广播队列、Provider 注册与启动 | AMS（`BroadcastQueue`、`ContentProviderHelper`） |
| `Process`、`Runtime.getRuntime()` | `ProcessRecord`、`ProcessList`、`OomAdjuster` | AMS |
| `onTrimMemory(int level)` / `onLowMemory()` | AMS 触发 `ComponentCallbacks2`，通知进程"可以释放内存了" | AMS → `ActivityThread` |
| 内存泄漏、OOM（Java 堆） | 系统级内存不足 → LMKD 杀进程；`lmkd` 日志里的 `am_kill` | `lmkd`（userspace daemon） |
| `ActivityManager.getRunningAppProcesses()` | 进程重要性等级 `IMPORTANCE_*` | AMS |
| 进程被杀、Service 重启 | `oom_score_adj` / `oom_adj` 评分 → LMKD 选 victim | AMS 写分，LMKD 决策 |

**关键认知转变：**

- App 层：内存是"我的堆"，关注 `onTrimMemory`、Bitmap、泄漏。
- 系统层：内存是"全系统的资源池"，关注**谁该活着、谁该被杀、什么时候把谁的内存换出/压缩/回收**。
- App 的 `onTrimMemory` 只是一个"友情提示"，真正决定生死的是 **AMS 的进程优先级（adj）+ LMKD 的杀进程策略 + 内核的内存回收机制**。

## 2. 系统层技术全景（从你的 App 往上/往下看）

```
App 进程（你熟悉的 Activity/Service/Application）
   │  Binder IPC（ActivityManagerService 的代理：IActivityManager）
   ▼
system_server（Framework 层，Java/Kotlin）
   ├─ AMS / ATMS         进程管理、生命周期、进程优先级（OomAdjuster）
   ├─ ProcessList        进程列表、LRU 列表、cached 进程管理
   └─ ActiveServices     前台服务、Service 生命周期
   │  socket / sysfs / proc
   ▼
Native daemon
   ├─ lmkd（system/memory/lmkd）  内存压力监控 + 杀进程
   ├─ zygote                       fork App 进程
   └─ installd / vold / statsd     …
   │  系统调用 / procfs / cgroupfs
   ▼
Linux Kernel
   ├─ mm（内存管理）：buddy、kswapd、direct reclaim、LRU、vmscan
   ├─ PSI（pressure stall information）：/proc/pressure/memory
   ├─ zram / swap：压缩内存换出
   └─ cgroup：memory/cpu/cpuset/freezer 等控制器
```

## 3. 为什么这个方向要从"进程优先级"入门

因为它是整条链路的**枢纽**：

1. 你在 App 里点开 Activity → AMS 更新 `ProcessRecord` 状态 → `OomAdjuster` 重新计算 adj；
2. adj 写入 `/proc/<pid>/oom_score_adj`，决定内核 OOM killer 和 LMKD 的"可杀顺序"；
3. 内存紧张时 LMKD 根据 PSI/水位挑一个 adj 最大的进程杀掉；
4. 被杀后 AMS 清理 `ProcessRecord`、记录 `am_kill` 事件；下次启动冷启。

所以后面几篇的顺序就是沿着这条链路：**AMS 优先级 → LMKD → 内核内存 → cgroup → 冻结与保活 → 性能剖析 → 新版本变更 → AI 预测**。

## 4. 你怎么把 App 经验变成优势

- 你懂 `ActivityManager.RunningAppProcessInfo.IMPORTANCE_*`，这就是 adj 的"用户视角"；
- 你懂 `onTrimMemory` 各个 level 的触发时机，这正是 AMS `trimApplications()` 通知进程的直接证据；
- 你懂 Service 保活、前台服务、`JobScheduler`，这正是系统层"保活 vs 杀进程"博弈的对手方；
- 你了解 App 冷启动流程、ANR、内存泄漏，换到系统视角就是"冷启动优化 / 内存治理"的输入。

**欠缺的部分：** 内核内存管理（mm）、cgroup、PSI、LMKD 源码、AOSP Framework 源码阅读与修改、perfetto trace 分析。这部分就是本仓库 `knowledge/` 和 `code/` 要补齐的。

## 5. 每个能力点的学习闭环

1. **读知识点**（knowledge/ 对应文档）→ 知道原理、源码位置、关键数据结构；
2. **跑最小验证**（code/ 对应模块，由 GitHub Actions 编译运行）→ 把原理写成代码/测试，确保理解正确；
3. **上真机采集**（scripts/ 脚本 + labs/ 实验）→ 得到可复现的实测数据与结论；
4. **写复盘**（labs/*/notes.md）→ 形成面试可讲的量化项目。

## 6. 参考入口

- AOSP 源码检索：<https://cs.android.com>
- lmkd 官方文档：<https://source.android.com/docs/core/perf/lmkd>
- lmkd 源码 README：<https://android.googlesource.com/platform/system/memory/lmkd/+/master/README.md>
- 内核内存管理文档：<https://www.kernel.org/doc/html/latest/mm/index.html>
- Perfetto 文档：<https://perfetto.dev/docs/>
