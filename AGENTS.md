# AGENTS.md — 毫米波雷达体感跑酷游戏

> 本文件是**稳定且不易推断**的约定。项目进展、待办、临时状态写在 `docs/` 的文档里，不要堆进本文件。

## 项目一句话

用矽典微 DEV202H 毫米波雷达（ICL1122，**1T2R**）无接触操作一个跑酷游戏，闭环为：雷达采集 → 人体状态识别 → 游戏逻辑 → 计分结算。

## 事实基线（不要凭印象改写）

- 手上有**两块板**：**1T2R**（DEV202H / ICL1122，链路已打通、参数已实测）与 **2T4R**（一直在手上，**链路验证进行中**，10/16 起实验中、结论未出）。跳/蹲 走哪块板，由 T2 决策。
- USB-UART 转换芯片是 **CP2102**，装 **CP210x 驱动**。小组原方案写的「FTDI 驱动」是错的，别再照着装。
- 授权（Vikey）已确认可用，设备**可以连上**。不要把工具日志里的窗口/线程生命周期记录误读为「设备未连接」。
- 帧周期 **129.5 ms（≈7.7 Hz）**，这是全项目的体验上限来源，任何交互设计都要先过这一关。
- **垂直（俯仰）角不可用**（`VertAngleInfo` 无通道组合）→ 无法直接测人体高度。
- 水平方位角可用；水平视场 ±45°，垂直波束 ±25°。
- **1T2R 实测最佳中线 ≈ +9°（2026-11-03，`data/lr3b` 静息中位）**：左移 az +14~+28、右移 az -8~0。更早一次扫描给过 +8.0°，两者一致；`radar-pointcloud/center.json` 已写 +9，所有「偏多少度」以它为 0。
- **雷达是斜放的**：板面不朝正前方，成像落在视场一侧，**两侧（斜向）精度反而比正法线高**。人固定站在其中一侧（当前 +9°），**另一侧是电脑/显示器，完全静止且反射强**。取「最强点」会锁到电脑（11/03 实测：`align_assist` 因此报出 -29°，与人的实际位置差 38°，是错值）。规则：
  - 采集与对准都必须用 `--exclude-az lo,hi` 把电脑那一侧扇区排除；
  - 判「是不是人」不能只看角度，要用分段时间占比（静止体在 静息/左/右 三类帧里占比近似相等，人只在动作段出现）；
  - 详细数据见 `docs/lr3b-dataset-review.md`。
- **1T2R 距离只有 1.02 / 1.70 两个 bin（1.0 m 站位）**，正好差一个 0.68 m 分辨率。写死的 `band=[1.36,2.04]` 只覆盖高的那个，会丢掉 48% 的帧——这是「检出率 47%、RIGHT 只剩 31 帧」的真正原因。采集默认 `--auto-band`（lead 段 r 的 **5%~95% 分位**定带，必须覆盖**两个** bin），不要再用固定带。
- 距离分辨率 ≈0.68 m；速度分辨率 ≈0.05 m/s；最大不模糊速度 ≈±1.53 m/s。
- **双雷达角色分配**记在 `.deepworks/tmp/dual-radar-assign.json`（**不进 Git**）：当前 `COM3 = lr`（水平）、`COM6 = ud`（竖直）。换机器或清 tmp 后必须重设，否则 ud 不会被启动、8767 一直空着（2026-11-19 踩过）。恢复方法见 `docs/贡献-20261124.md` §3。
- 水平实时桥接用的是 `--band 0.5,1.9`（覆盖双 bin）。`radar_live_ws.py` **没有** `--auto-band` 参数；`--auto-band` 只存在于采集脚本 `segment_capture.py` 与 `radar_actions.py`。旧交接文档里「改成 --auto-band（lr 侧已有）」是错的，别照着做。
- **左右移有两条判据，默认仍是规则**：`crit='xbase'`（默认）与 `crit='ml'`（2026-11-25 接入，`radar-pointcloud/models/lane_mlp.json`，12 维因果特征 + 16 隐单元）。上线口径实测（真跑 `analyze_file`，16 文件 224 段）：ML **158/224=70.5%**、延迟 1.295 s、误报 2.9/min；规则 **150/224=67.0%**、1.684 s、7.9/min。离线重放的 84%/89% 是**宽松口径**（无检出帧也能凑证据），不要单独引用。详见 `docs/贡献-20261125.md`。
  - **2026-12-03 起桥接器两路并行**：`radar_live_ws.py` 默认同时跑 xbase 与 ml，ML 结果在 ws 帧 `raw.ml`；游戏里点右下角「判据」或按 **M** 热切（`CFG.RADAR.laneMode`，持久化到 localStorage），不重启、不断线。见 `docs/贡献-20261203.md`。
- **采集：2026-12-03 起 `segment_capture.py` 支持 `--interleave`**（按次轮转 left/right/jump/duck）。整块采集把动作类型和时间先后绑死（11-25 的 jump 整块→duck 整块），置换检验排不掉漂移；跳蹲要翻案必须交替重采。`tools/bin_to_jd.py` 把 bin 还原成 `frames.npz`（z=(N,2,64,8)）喂 `tools/train_jumpduck_1t2r.py`，转换后要删 `.deepworks/tmp/jd_feat_cache.npz`。
- ML 判据的坑：`--top-k 1` **必须**配 `--min-pts 1`，否则每帧裁成单点后失锁、检出率 0%；模型文件里的 `thr.on=0.60 / thr.off=0.35` 可用 `--ml-thr / --ml-release` 覆盖。

## 硬设计约束

1. **交互范式是「动作触发」**：身体移动一次 → 角色切一条道。不要改成绝对位置映射，7.7 Hz 下那样手感很差。
2. **真实雷达与模拟器必须实现同一事件接口**，且能用一个热键在 1 秒内切换。现场演示不允许因为设备问题中断。
3. **模拟器兜底是 P1 需求**，不是可选项。
4. 状态判定**优先规则法**（阈值 + 滞回 + 最小切换间隔），不引入深度学习。左右移已有一条可选的
   ML 判据 `crit='ml'`（12 维特征 + 16 隐单元，纯 numpy），但与规则**同一套状态机**、默认不启用，
   演示可热键切换；跳/蹲不做 ML（LOSO 58.8%，区间下界低于随机）。
5. **跳/蹲已确认纳入 MVP，但实现路径未定**：验证门（P0 验证 2T4R 链路 → T0 内置算法探路 → T1 离线特征可分性 → **T2 决策走哪条路**）完成前，不得把它写进「已实现功能」或验收结论。候选路径：2T4R 俯仰角测高（可靠）或 1T2R 多普勒间接特征（未证实）。
   - **1T2R 这条已在 2026-11-25 量化**（`docs/jump-duck-1t2r-findings.md`，`tools/train_jumpduck_1t2r.py`）：逐帧单变量**不可分**（AUC 0.43–0.57）；4 帧窗口 + MLP 留一会话 **段级 88.5%、窗口级 66.2%**；配对 Δ 检验（动作 − 最近 rest）`v_std` **AUC 0.738**，且 4 个会话方向一致。
   - 但它**仍不能上线**：单受试者 4 会话、每个会话里 jump 整块在前 duck 整块在后 → 置换检验（p<0.01）**排除不了时间漂移**；段级分数还依赖完美段切分。要翻案必须先**交替重采**（A/B/A/B）。
6. 雷达安装几何（高度/俯仰角）是**实验变量**，不是固定前提。

## 证据纪律（课程验收直接审查这一点）

- 区分「**计划中的检查**」与「**已执行的证据**」。文档里不得把计划写成结果。
- 阈值类数字若属本项目提案，必须标注「提案，待小组确认」。
- 测试必须有**真值标注**（人体实际位置/动作），否则不算测试。
- 每个结论尽量给出来源文件与位置（如 `Radar_Config.ini` L58）。

## 保密与边界

- 厂商官方资料、授权文件（`.lic`）、课程材料**不外传**，不复制进公开仓库。
- 雷达录制数据是**不含图像的人体数据**，但对外分享前仍要按课程保密要求确认。
- 本项目全程**本地运行**：不联网上传数据、不写生产环境、不涉及账号与支付。
- AI 使用需留**决策记录表**（问了什么、得到什么、为何采纳/否决）。

## 目录与产物约定

```
docs/          # 交付文档（PRD、技术设计、研究报告、硬件基线、决策记录、验收测试表）
outputs/       # 面向用户的产物（报告、图表、演示材料）
.opencode/     # Skill 与配置
.deepworks/tmp # 临时脚本与提取文本（不属交付物）
```

- 交付文档放 `docs/`；面向展示的成品放 `outputs/`；临时脚本放 `.deepworks/tmp/`。
- **交接包**：`python tools/make_kit.py` 生成 `outputs/mmwave-bear-run-kit-<日期>.zip`（白名单 + 排除规则，覆盖文件在 `tools/kit/`）。**不要手工拼包**——11/20 的包就是手工拼的，漏了 `UD_ARGS` 定义，组员插上竖直板一启动就 NameError。
- `tools/regress_drift.py` 被 `lane_eval.py` 等 5 个评估脚本 import，属产线依赖（2026-11-24 从 `.deepworks/tmp` 提升），不要挪回临时目录。
- 既有文档：`docs/proposal-motion-game.md`（课程交付用项目提案，1–2 页，含分工与里程碑）、`docs/hardware-baseline.md`、`docs/research-motion-game.md`、`docs/PRD-motion-game-MVP.md`、`docs/TechDesign-motion-game-MVP.md`、`docs/jump-duck-verification-plan.md`、`docs/acceptance-test-table.md`、`docs/ai-decision-log.md`，以及雷达链路侧的 `docs/radar-uplink-protocol.md`、`docs/radar-control-and-actions.md`、`docs/capture-checklist.md`、`docs/radar-hardware-stop-plan.md`、`docs/progress-radar-pointcloud.md`。
- **交接文档（就近读最新一份）**：`docs/贡献-20261124.md`（当前状态盘点 + 上机执行清单）、`docs/贡献-20261119.md`（波束朝向、跳蹲参数、COM6 角色排查）、`docs/handoff-20261117-dual-radar-tuning.md`、`docs/handoff-lr2-1022.md`（更早）。

### 受保护备份（禁止删除）

- `backup/v-1117-verified-20261203/` 与项目外 `D:\江沁钊\毫米波雷达-稳定版备份\v-1117-verified-20261203\` 是**同一份现场确认可用版**（2026-12-03 实测：跳/蹲较准、左右可用）。**禁止删除、禁止清理、禁止 `git clean` 波及**；`.gitignore` 已加 `backup/`，它不入库但必须留盘。
- 该版运行实况：`COM3=lr / COM6=ud`、`lr_flip=true`（与 11/17 文档写的「翻转关闭」不同，以实况为准）；配置随备份存在 `.deepworks/tmp/dual-radar-assign.json`。
- 版本来源：Git 标签 `v-1117-verified` / 提交 `76a40cf`，存档说明见 `docs/archive-1117-verified.md`。备份内有 `SHA256SUMS.txt` 和 `【禁止删除】*.txt`。

## 关键契约

层间**唯一耦合点**是事件流（`GameEvent`：`LANE_LEFT` / `LANE_RIGHT` / `JUMP` / `DUCK` / `CALIBRATED` / `TARGET_LOST` / `TARGET_BACK`）。游戏层不得直接读串口或感知数据来源。

`RadarFrame`（`t_ms`, `targets[{range_m, angle_deg, speed_mps, energy}]`）的实际字段需在 **M0 阶段**依据官方 demo 真实输出**冻结**，冻结后不再变更。

## 里程碑（硬节点）

| 节点 | 日期 | 判定 |
|---|---|---|
| M0 链路打通 | 10/16–10/17 | 实时看到距离/方位角数据，冻结数据契约 |
| M1 真雷达驱动画面 | **10/19** | 挥手 → 角色换道 |
| M2 验收冻结 | **10/25** | 验收项逐条通过，MVP v1.0 |
| M3 中期演示 | **10/28** | 现场演示（真机 + 模拟器双方案） |
| M4 课程终演 | **12/8** | 现场演示 + PPT |

延误处置：M1 延误 1 天 → 立即砍难度递增；任何取舍都死保「左/中/右识别 + 完整游戏闭环」。

## Git 提交规范（本工作区固定标准）

用户说「提交 GitHub」时按本节执行，不再逐条确认。

**提交前三查**：`git status`、`git diff`、`git log --oneline -10`。先分清哪些是本次改动、哪些是别人或别的主题留下的未完成改动。

**只提交与本次结论相关的东西**。同仓库里其它主题的改动（游戏侧联调、别的板型、10 月遗留的 kit 副本）不顺带提交。

**commit message 格式**：`主题：做了什么 + 为什么（带实测数字）`，与既有风格一致：

```
雷达侧：左右移右门 0.18→0.12，lr3c 实测 93.8%（RIGHT 4/8→7/8）
文档：中线实测 +9°、双 bin 真相、门限与延迟结论
```

**必须提交**：

- 产线代码与它依赖的配置（`radar-pointcloud/`、`tools/`）；
- 结论性文档（`docs/`）；
- 支撑结论的**关键**评估产物（`outputs/` 里命名清晰、能复现的那几个 json/md）。

**禁止提交**：

- 采集原始数据与日志：`data/`、`*.bin`、`*.log`、`*.err`；
- 临时脚本与中间产物：`.deepworks/tmp/`、扫参留下的 `lat-*.json` / `scan-*.json` / `smoke.json`、`latv*.json`；
- 缓存与旧副本：`cache/`、`radar-kit-1030/`、`radar-runner-1030/`、`*-clone-backup/`；
- 厂商资料、授权文件（`*.lic`）、课程材料、`.zip`；
- 内容不明的零散文件（例如根目录 16 字节的 `Bear`）。

**一次提交只讲一件事**。跨主题就拆成多个 commit，不要一个 commit 塞进算法、工具、文档、数据四类东西。

**提交前跑最小验证**：改动的 Python 至少 `py_compile` 通过；涉及识别的改动要给出 `tools/lane_eval.py` 的实测数字，不能只写「应该更好了」。

## 远端仓库与推送（2026-11-03 实测）

- 远端：`https://github.com/gf199lin/bear-run.git`，默认分支 **`main`（211 个提交，整合仓库）**：游戏在根，雷达在 `radar-service/`。
- **本目录是独立历史**（无共同祖先，雷达代码在根 `radar-pointcloud/`），且比远端 `radar-service/radar-pointcloud/` **新**（`radar_actions.py` 1267 行 vs 1003 行）。
- **禁止** `git push origin master` 或对 `main` 强推——会覆盖远端 211 个提交。本目录的成果推独立分支：

  ```
  git push -u origin master:radar-lr3c
  ```

- **直连可用，不需要代理**。`curl` 测 `github.com` 会报 `http=000`，那是 OpenSSL 侧的假阴性；git 走 Windows schannel 正常。判断网络以 `git ls-remote origin` 为准，不要以 `curl` 为准，也不要因此去开梯子。
