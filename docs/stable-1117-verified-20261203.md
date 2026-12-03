# v-1117-verified 现场确认可用版：三份备份

**日期**：2026-12-03
**结论**：跳/蹲较准确，左右移动可用。这是目前唯一被现场确认「能玩」的完整版本。

## 版本来源

- Git 标签：`v-1117-verified`
- 提交：`76a40cf`
- 分支：`stable-1117-verified`
- 原始存档说明：`docs/archive-1117-verified.md`（2026-11-19 建档）

## 三份备份位置

| 编号 | 路径 | 用途 |
|---|---|---|
| A | `<项目>/backup/v-1117-verified-20261203/` | 项目内备份，已加入 `.gitignore` |
| B | `D:\江沁钊\毫米波雷达-稳定版备份\v-1117-verified-20261203\` | 项目外冗余备份 |
| C | `<项目>/.deepworks/tmp/v-1117-verified/` | 日常运行的活副本（可能被 tmp 清理波及） |

三份内容相同：482 个文件，约 40.7 MB。备份内含 `SHA256SUMS.txt` 和 `【禁止删除】现场确认可用稳定版.txt`。

**禁止删除 A 和 B。** A/B 是防误删的底线，C 只是工作副本。

## 实测运行配置（与 11/17 文档有差异）

| 项 | 11/17 文档 | 12/03 实况 |
|---|---|---|
| 水平雷达 | COM5 | **COM3** |
| 竖直雷达 | COM3 | **COM6** |
| `lr_flip` | 关闭 | **开启（true）** |

实况配置保存在备份的 `.deepworks/tmp/dual-radar-assign.json`。恢复时若只拷代码、不拷这个文件，行为可能不一致。

游戏侧阈值（与 11/17 完全一致）：

- `enterThreshold = 0.22`
- `exitThreshold = 0.12`
- `bigStepThreshold = 0.62`
- `laneCooldownMs = 120`

雷达侧参数：

- `--mode pos`、`--scale-deg 20`、`--zero-secs 3`
- `cfar_scale 2.6`、`min_snr 7.0`、`remove_clutter True`、`clutter_keep 1.0`

## 恢复方法

从任意一份备份直接运行：

```
双击 启动-双雷达游戏.cmd
或
python tools\dual_radar_manager.py
```

浏览器打开 `http://127.0.0.1:8778/radar-connect-dual.html`，确认两块雷达在线后
点「启动双雷达游戏」。**启动后前 3 秒人必须站定不动**（zero 锁定窗口）。

若要覆盖回主工作区：

```
git checkout v-1117-verified -- bear-run-new tools dual-radar-kit radar-pointcloud
```

注意：会覆盖当前未提交的改动，先备份。

## 已知边界

- 这一版对**站位和动作幅度敏感**：启动时 zero 锁在谁身上，就只对谁的幅度灵敏。换人需要重开局、重新锁 zero。
- 这与 `docs/archive-1117-verified.md` 第 3 节的结论一致：门限是绝对归一化值，不是自适应的。
