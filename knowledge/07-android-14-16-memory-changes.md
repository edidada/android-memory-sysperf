# 07 Android 14 / 15 / 16 内存与后台相关变更

> JD 能力点：跟进 Android 14/15/16+ 的 Memory API 与后台策略变更适配。
> 说明：以下为写本文时的关键方向，**具体细节以官方行为变更文档为准**；建议每季度对照官方文档复核。

## 1. 官方行为变更文档入口

- Android 14：<https://developer.android.com/about/versions/14/behavior-changes-all>
- Android 15：<https://developer.android.com/about/versions/15/behavior-changes-all>
- Android 16：<https://developer.android.com/about/versions/16/behavior-changes-all>
- 平台版本总览：<https://developer.android.com/about/versions>

## 2. Android 14 重点（与内存/后台相关）

- **前台服务类型强制**：`startForeground()` 必须声明并匹配 FGS 类型（如 `dataSync`、`mediaPlayback`、`camera` 等），类型不对会抛异常；
- **隐式 Intent / 广播限制继续收紧**，影响用广播拉活的传统保活手段；
- **后台启动限制**继续收紧，影响"后台拉起 Activity"的保活玩法；
- 对 `JobScheduler`、`AlarmManager` 的配额管理持续调整；
- 大屏/折叠屏适配相关的多窗口与进程保活行为变化（厂商差异较大）。

> 对系统性能岗的意义：**保活空间越来越小**，系统层更需要靠合理的 adj/LMKD/冻结策略来保障体验。

## 3. Android 15 重点

- **16KB 内存页支持**：为提升性能引入 16KB page size，对 native 代码、ELF 对齐、内存占用产生影响；原生库需按 16KB 对齐重新编译（NDK 版本、库依赖都要升级）；
- **前台服务超时**：部分 FGS 类型（如 `dataSync`、`mediaProcessing`）有超时限制，超时后回调/停止；
- **后台行为**：广播/后台启动等继续收紧；
- **`ApplicationStartInfo`** 等启动信息 API 完善，便于做启动性能观测。

## 4. Android 16 重点（截至本文写作时的公开信息）

- **JobScheduler 配额优化**：按应用待机分桶、是否在前台启动、是否与 FGS 同时运行来调整常规作业和加急作业的运行时配额；调试用 `JobParameters.getStopReason()` / `WorkInfo.getStopReason()`；
- **16KB 页面大小兼容模式**：为 4KB 页面构建的部分应用可在 16KB 设备上以兼容模式运行（`android:pageSizeCompat` 属性控制）；
- **有序广播优先级不再全局**等后台/广播相关行为收紧；
- 更多细节见官方行为变更页面（含"仅影响以 Android 16 为目标平台的应用"部分）。

> 注：上表是会随官方文档更新的摘要，写本仓库时不保证覆盖全部变更；**面试时讲"我关注哪些方向、在哪里查证"比背清单更重要**。

## 5. 记忆框架（面试答题模板）

| 维度 | 关注点 |
| --- | --- |
| 应用侧内存 | 16KB page size、native 库对齐、内存峰值 API |
| 后台与保活 | FGS 类型/超时、Job 配额、广播限制、待机分桶 |
| 观测 API | `ApplicationStartInfo`、Profiler/Perfetto 增强、StopReason |
| 系统侧策略 | 冻结、LMKD 属性、cgroup 限制、zram 演进 |

## 6. 面试重点问题

1. 16KB page size 对 App 和系统分别有什么影响？为什么能提升性能？
2. Android 14 前台服务类型限制对保活方案有什么影响？
3. JobScheduler 配额收紧后，你之前依赖 Job 的保活/同步方案要怎么改？
4. 你怎么跟踪 Android 版本行为变更并评估对现有策略的影响？

## 7. 自查清单

- [ ] 能画出"Android 14→15→16 后台策略收紧"的时间线
- [ ] 能解释 16KB page size 的收益与代价
- [ ] 能说出至少 3 个新版本上会影响的 App 行为
