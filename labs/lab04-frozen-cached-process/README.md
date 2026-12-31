# Lab04：后台保活、进程冻结与冷启动

## 目标
定位「误杀 / 过度驻留 / 冷启动慢」三类问题，理解 Cached / Frozen 机制。

## 步骤
1. 查看冻结配置：
   - `adb shell settings get global cached_apps_freezer`
   - `adb shell dumpsys activity processes | grep -i frozen`
2. 构造场景：播一个音乐 App，再切到多个重应用，观察音乐是否被杀、是否被冻结
3. 抓 `adb logcat -b events | grep -i lmkd` 和 `adb shell dumpsys activity processes`
4. 用 perfetto 抓一次冷启动 trace（`am startup` 或手动冷启），定位耗时点

## 验收问题
- 冻结进程的作用是什么？冻结后还会被 lmkd 杀吗？
- 音乐 App 被杀，是优先级设置问题，还是 LMKD 阈值过低？
- 冷启动耗时分解：进程创建 / 类加载 / UI 绘制各占多少？

## 产出
- 问题定位报告（现象 → 证据 → 根因 → 建议）
- 1 份冷启动 perfetto 分析笔记
