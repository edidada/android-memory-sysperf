# 01 AMS 进程优先级：oom_adj / oom_score_adj 是怎么算出来的

> JD 能力点：深度理解 Android 进程优先级机制、AMS 内存管理与进程生命周期。
> 对应代码验证：`code/java/OomAdjSimulator.java`（GitHub Actions 编译运行自测）。

## 1. 先厘清四个容易混淆的概念

| 名称 | 层级 | 含义 |
| --- | --- | --- |
| `ProcessRecord` | AMS（Java） | AMS 里一个 App 进程的完整描述（包含 adj、进程状态、组件列表） |
| `oom_adj` | AMS 内部（历史概念） | AMS 内部排序用的"重要性分"，越小越重要；现在是 `ProcessList` 的一组常量 |
| `oom_score_adj` | Linux 内核 | `/proc/<pid>/oom_score_adj`，用户态写、内核 OOM killer 读，范围 -1000~1000，**越大越容易被杀** |
| `IMPORTANCE_*` | 对外 API | `RunningAppProcessInfo.importance` 给 App 看的抽象等级 |

**关系：** AMS 计算出的 adj 最终会通过 `Process.setProcessOomAdj(pid, adj)` → native → 写 `/proc/<pid>/oom_score_adj`。所以你用 App 能看到的 `IMPORTANCE_*`，是系统层 adj 的用户态投影。

## 2. 关键源码位置（AOSP）

- `frameworks/base/services/core/java/com/android/server/am/ProcessList.java`：adj 常量定义
- `frameworks/base/services/core/java/com/android/server/am/OomAdjuster.java`：核心 `computeOomAdjLocked()`、`applyOomAdjLocked()`
- `frameworks/base/services/core/java/com/android/server/am/ProcessRecord.java`：进程记录本体；Android 10+ 之后 `setAdj()`、`setOomAdj()` 等状态字段与方法多已拆分到同包的 `ProcessStateRecord.java`（`ProcessRecord` 里持有 `mState` 引用），查旧版资料时注意类名差异
- `frameworks/base/services/core/java/com/android/server/am/ActivityManagerService.java`：入口与触发
- `frameworks/base/core/java/android/os/Process.java`：`setProcessOomAdj()`（native 调用）
- `frameworks/base/core/jni/android_util_Process.cpp`：写入 `/proc/<pid>/oom_score_adj`

查源码可直接在 <https://cs.android.com> 搜类名，确保和你读的 Android 版本一致。

## 3. adj 常量（`ProcessList.java` 中定义）

摘录常见值（**以你本地 Android 版本源码为准**，值会随版本走样）：

```java
FOREGROUND_APP_ADJ    = 0      // 前台：有可交互 Activity
VISIBLE_APP_ADJ       = 100    // 可见但非前台：被对话框遮挡、最近任务预览等
PERCEPTIBLE_APP_ADJ   = 200    // 可感知：前台服务、音乐播放等
BACKUP_APP_ADJ        = 300    // 正在备份
CACHED_APP_MIN_ADJ    = 900    // 缓存进程区间下限
CACHED_APP_MAX_ADJ    = 999    // 缓存进程区间上限
```

> 记忆法（理解优先，别背具体数字）：**0 前台 → 100 可见 → 200 可感知 → 300~800 服务/后台 → 900~999 缓存 → 1000+ 空进程/被系统标记可回收**。越靠后，LMKD 越先挑选它。

另外注意 `procState`（进程状态）：它是 Android 10+ 之后与 `adj` 并行维护的另一套机制（`ActivityManager.PROCESS_STATE_*`），用于统计和权限判定，两者在 `OomAdjuster` 里一起计算。

## 4. `computeOomAdjLocked()` 在算什么（简化版逻辑）

真实逻辑很长（涉及 Service、Provider、广播、输入法、绑定关系、`maxAdj` 上限、`curAdj` 收敛等），但主干可以这样理解：

1. **前台判断**：进程是否有处于 RESUMED/PAUSED 的 Activity，或正在处理输入事件。
2. **可见判断**：进程是否有可见 Activity，或被可见进程绑定（`hasVisibleActivity || isBoundByVisible`）。
3. **可感知判断**：是否有前台服务（`ServiceRecord` 带 `isForeground`）、是否有媒体播放等。
4. **服务/后台判断**：普通 Service、BroadcastReceiver 处理中、ContentProvider 被使用中。
5. **缓存判断**：什么都没有 → 进入缓存进程，按 LRU 位置落 900~999 区间。
6. **上限约束 `maxAdj`**：某些场景（如输入法、Wallpaper）有 adj 上限（`maxAdj` 约束进程不会被算得比它更低），防止被算得太低；另外绑定的 `ConnectionRecord` 还会把 `bindFlags` 映射到 `maxAdj`（如 `BIND_NOT_PERCEPTIBLE`）。
7. **UidRecord / 多进程 uid**：同 uid 多个进程会取最小值传播（uid 级别重要性）。

## 5. 谁触发重算 adj

- Activity 生命周期变化（`resume/stop`）
- Service 的启动/绑定/销毁、前台服务通知
- `BroadcastReceiver` 开始/结束处理
- ContentProvider 的访问
- 全局内存事件 `trimApplications()`（内存紧张时会批量重算）
- 时间推移：缓存的 LRU 顺序变化
- 屏幕亮灭、锁屏、系统辅助（输入法、无障碍、系统 UI）

## 6. 从 App 代码的视角怎么观察

```bash
# 1) 查看 AMS 侧的进程列表与 adj
adb shell dumpsys activity processes | grep -E "ProcessRecord|oom_adj|curAdj"

# 2) 直接看内核侧分数
adb shell cat /proc/<pid>/oom_score_adj

# 3) 看进程重要性（App 侧 API）
adb shell dumpsys activity processes | grep -A2 "IMPORTANCE"
```

## 7. 简化模型（用于本仓库 `code/java/OomAdjSimulator.java` 验证）

| 条件 | 简化后的 adj |
| --- | --- |
| 有前台 Activity | 0 |
| 可见 Activity，或被可见进程绑定 | 100 |
| 前台服务 | 200 |
| 正在备份（backup） | 300 |
| 系统关键进程（`SYSTEM_ADJ`，如 system_server / persistent） | -900（负值，LMKD 不可杀） |
| 缓存进程（LRU 第 i 位） | `min(900 + i, 999)` |
| 其他 | 999 |

> 判定顺序即优先级：从前往后，命中即返回（所以"前台 Activity + 前台服务"取 0，"备份 + 前台服务"取 200）。`pickVictim` 会跳过 adj < 0 的进程（与真实 LMKD 一致：`oom_score_adj < 0` 属于系统关键进程，不在可杀范围）。

**这只是教学模型**，用于在 CI 里验证"条件 → 分数"的决策逻辑；真实 AMS 中还包含 maxAdj、procState、绑定关系、uid 传播等大量细节，读源码时注意对照。

## 8. 面试重点问题

1. `oom_adj` 和 `oom_score_adj` 的区别与联系？
2. AMS 在什么时候更新进程 adj？举一个前台服务启动的完整链路。
3. 为什么缓存进程分布在 900~999 而不是单一值？
4. 被 LMKD 杀掉后，AMS 怎么知道？`JobScheduler`/`Service` 怎么重启？
5. 你怎么在真机上证明某个改动影响了进程优先级？

## 9. 自查清单

- [ ] 能在 `dumpsys activity processes` 里找到 `curAdj`/`oom_adj` 字段并解释含义
- [ ] 能画出"App 启动 → adj 变化 → 后台 → 缓存 → 被杀"时序
- [ ] 读了 `OomAdjuster.computeOomAdjLocked()` 的主干分支
- [ ] 能说出至少 3 个会触发 adj 重算的场景
