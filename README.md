# 康复训练督导（Rehab Coach）

PineaCAM（松果派，MaixCAM2，MaixPy 4.12.6）上的单文件应用：**侧面机位** 用板载 `yolo11n_pose.mud`（YOLO11-Pose，COCO-17）实时测关节角，用带迟滞和保持时间的状态机计次，并提示动作质量问题；训练结束后可选调用云端 `MiniCPM-V-4.7-35B-A3B` 生成训练小结。

> 定位：训练督导与记录工具。**不做诊断、不建议加量或改处方**；屏幕始终保留「不适/停止」按钮；出现持续不适请停止并联系治疗师。

| 首页 | 准备页 | 训练页 | 不适停止 | 小结页 |
| --- | --- | --- | --- | --- |
| <img src="docs/home.jpg" width="200"> | <img src="docs/ready.jpg" width="200"> | <img src="docs/running.jpg" width="200"> | <img src="docs/stopped.jpg" width="200"> | <img src="docs/summary.jpg" width="200"> |

（以上为板端 640×480 实拍界面；截图时桌面无人体，所以画面显示「未检测到人」提示。）

## 演示视频

**[▶ docs/demo.mp4](docs/demo.mp4)** — 28 秒 · 1440×900 · 约 1.0 MB（H.264 / yuv420p，无音轨）

板端真机 640×480 界面逐帧录制 + 字幕与阈值说明：片头 → 首页（3 个动作）→ 准备页（骨架叠加）→ 训练页（坐-站转移自动计次 1 → 2 → 3，显示膝角、状态、计数）→ 不适停止页 → 训练小结 → 片尾。

> 如实说明：训练页与准备页的 17 个关键点由演示脚本按「坐 → 站 → 坐」时间线输入（示意，非真人拍摄；序列见 `tools/build_demo_probe.py` 的 `SIT_PTS` / `STAND_PTS`），画面底色为纯色。`measure()` 角度计算（坐下 88°、站直约 179°）、`RepEngine` 计次与质量标签、骨架叠加与全部界面渲染、提示音均为板上真实应用代码。本演示未配置个人 Key，小结页的「云端小结」停在未触发的初始状态。

复现方式：`python -B tools/build_demo_probe.py` 生成 `tools/probe_rehab_demo.py`，用松果派开发包的 `skills/maixpy`（`cli.py run tools/probe_rehab_demo.py --debug-images`）上板运行，探针把每屏 canvas 存入该次 run 的 artifacts（stdout 的 `DEMO_FRAME` 行给出帧时间/状态/角度/计数），离线用 ffmpeg 合成 mp4。

## 功能要点

- **3 个 v1 动作**：坐-站转移、坐位伸膝、肩前屈上举，各带起始 / 目标角度、目标保持时间、最短周期与质量标签。
- **端侧实时**：640×480 取景 + 关键点 + 叠加显示，板上实测 19.2–19.8 fps（检测约 5.8 ms/帧）。
- **抗抖动计次**：220 ms 迟滞确认；丢人 / 多人每帧判失效，持续 700 ms 才解除武装，恢复后须先回到起始相，不补计；错点只会「不计次」，不会凭空加分。
- **人工修正**：暂停 / +1 / -1 / 本次不计；「不适 / 停止」立即停住计数并进入休息提示页。
- **训练小结**：本地模板离线可用；可选「生成云端总结」——只上传结构化统计（不含照片）给 MiniCPM-V，按固定栏目生成小结并写回会话记录；无 Key / 断网时提示原因并可重试。
- **会话历史**：保存到 `/root/rehab_coach/sessions/<YYYYmmdd_HHMMSS>_<pid%1000>.json`，含云端小结。
- **处方覆盖（只读）**：治疗师可放 `/root/.config/rehab_coach/prescription.json` 调整目标次数与阈值。

## 文件

| 文件 | 说明 |
| --- | --- |
| `main.py` | 应用本体（纯逻辑 + UI 自包含，单文件即可运行） |
| `app.yaml` / `icon.png` | 应用清单与 110×110 图标 |
| `install.py` | 电脑端 `check / selftest / install / set-key / clear-key` |
| `test_local.py` | 离线测试（角度、状态机、会话、云端响应处理等，不连设备不联网） |
| `tools/build_demo_probe.py` | 演示视频的板上记录探针生成器（脚本关键点输入，透明起见随仓库提供，不属于应用本体） |
| `docs/` | 板端界面截图（`*.jpg`）与演示视频 `demo.mp4` |

## 电脑端

在本目录（`rehab_coach/`）内执行：

```powershell
python -B install.py check      # 只读核对三件套、id、PNG 头与语法
python -B install.py selftest   # 跑 test_local.py（23 项，含 32 组合成序列计数误差 0 验收）
```

安装到设备首页需要松果派 PineaCAM 开发包里的 `skills/maixpy` 工具（并已用 `maixpy_skill/cli.py device set/check` 配好设备）。把本目录放回开发包根目录、保持目录名 `rehab_coach`，然后：

```powershell
python -B rehab_coach/install.py install     # 需先确认板子空闲，按提示输入 yes
python -B rehab_coach/install.py set-key     # 本人在终端输入个人 Key → /root/.config/rehab_coach/key（0700/0600）
python -B rehab_coach/install.py clear-key
```

没有开发包时，也可把 `main.py`、`app.yaml`、`icon.png` 三个文件拷到板端 `/maixapp/apps/rehab_coach/`，再在板上执行 `python3 /maixapp/apps/gen_app_info.py` 刷新首页。

应用只读 Key，顺序：`/run/rehab_coach/key`（临时覆盖）→ `/root/.config/rehab_coach/key`（持久）。不打印、不写日志。

## 板端用法

1. 首页点「康复训练督导」→ 选择动作（坐-站转移 / 坐位伸膝 / 肩前屈上举）。
2. 准备页：按提示摆好侧面全身机位（屏幕上实时叠加骨架与人数提示），点「开始训练」。
3. 训练页：大号计数、实时角度面板、阶段状态；底部按钮：**暂停 / +1 / -1 / 本次不计 / 不适·停止**，右上角「退出」。
   - 点「暂停」或「不适/停止」后计数立即停住；继续时先回到起始姿势才重新武装，不补计中断期间的次数。
   - 「+1 / -1」记入人工修正 `manual_delta`；「本次不计」撤销最近一次自动计数（`corrections` 留痕）。
4. 结束后进入小结页：显示本地模板小结（离线可用）；点「生成云端总结」才上传**结构化统计（不含照片）**；失败会保留本地模板可重试。结果写回同一 JSON 的 `cloud_summary`。
5. 首页「历史记录」查看最近会话和云端小结。

## v1 动作与计次规则（`MOVEMENTS`）

| 动作 | 主角度 | 起始（≤） | 目标（≥） | 目标保持 | 最短周期 | 质量标签（`flags`） |
| --- | --- | --- | --- | --- | --- | --- |
| `sit_stand` 坐-站转移 | ∠髋-膝-踝 | 115° | 160° | 0 ms | 1500 ms | `too_fast`、`lean`(>55°) |
| `seated_knee_ext` 坐位伸膝 | ∠髋-膝-踝 | 110° | 160° | 1000 ms | 1800 ms | `hold_short`、`too_fast`、`lean`(>30°) |
| `shoulder_flexion` 肩前屈上举 | ∠髋-肩-肘 | 25° | 140° | 500 ms | 1500 ms | `elbow_bent`(肘<150°)、`lean`(>20°)、`too_fast` |

状态机要点（`RepEngine`）：

- 原始区间 → 连续 `hold_ms=220 ms` 确认后才切换 `confirmed` 区间（抑制边界抖动）。
- 一次完整周期：起始相 → 目标相 → 回到起始相 +1 次；`peak` 为本次最大角度，`dwell_ms` 为达标相持续时间。
- 丢失目标 / 多人入镜：每帧都判为失效；持续 `loss_ms=700 ms` 才解除武装回 `idle`，多人时不误计；恢复后必须先回起始相再开始。
- `total = max(0, auto_reps + manual_delta)`。

### 处方覆盖（只读，屏上不可改）

治疗师可放 `/root/.config/rehab_coach/prescription.json`（可选）：

```json
{
  "sit_stand": {"target_reps": 10, "start_max": 115, "target_min": 155},
  "seated_knee_ext": {"target_reps": 12, "target_hold_ms": 1500}
}
```

允许字段：`target_reps`、`start_max`、`target_min`、`hold_ms`、`target_hold_ms`、`min_cycle_ms`、`loss_ms`、`trunk_lean_max`、`elbow_min`、`side`。未配置时用代码内默认值。

## 云端小结

- 接口：`POST https://api.modelbest.cn/v1/chat/completions`，模型默认 `MiniCPM-V-4.7-35B-A3B`（`VISION_MODEL` 可改）。
- 输入：`action`、目标/完成次数、auto/manual、时长、结束原因、质量标签汇总、各次峰值角度（`cloud_stats`）。
- 提示词约束：固定栏目「完成情况 / 动作质量 / 需关注 / 建议咨询治疗师」+ 免责声明；不做诊断、不编造、不建议加量。
- 无 Key / 断网 / 超时：小结页显示中文原因并允许重试；本地模板小结和小结记录始终可用。

## 会话记录

- 保存路径：`/root/rehab_coach/sessions/<YYYYmmdd_HHMMSS>_<pid%1000>.json`（API 失败或重启后仍保留）。
- `stop_source`：`normal` / `pain` / `exit` / `estop`（屏上留作扩展，v1 不接实体急停）。
- 云端小结成功后写回同一文件的 `cloud_summary` 字段（重试幂等，不新增记录）。

## 验证状态

- 已验证（电脑端）：`python -B test_local.py` → 23 项通过（1 项 POSIX Key 权限用例在 Windows 跳过），含 32 组随机合成序列计数误差 0、空场/多人 0 误计、恢复不补计、半程/抖动不计数。
- 已验证（板端，2026-12-22）：
  - `yolo11n_pose.mud`（输入 640×480）加载成功；640×480 摄像头取景 + 每帧检测 + 叠加绘制实测 **19.2–19.8 fps**，检测本身约 5.8 ms/次；
  - 首页、准备页、训练页、不适停止页、小结页渲染正常；无目标时正确提示「未检测到人」且计数保持 0；无 Key 时「生成云端总结」返回中文提示；
  - 6 张公开侧视人物照片在板上实测：**4 张关键点角度正确**（站直膝 169–177°、肩下垂 7–15°；坐姿屈膝 94–102°；直臂上举肩 165°、肘 169°、膝 169°），**2 张失败**（花纹睡衣坐姿被判成站直、逆光抬臂被判成手臂下垂）。对比 `yolo11s_pose.mud`：精度无实质改善且检测 10.6 ms/次，故默认保留 `yolo11n_pose.mud`。
- 未验证：真人在环多组动作的计数一致性（需 3 场×≥20 次实拍校准阈值）、不同机位/衣着/光照、真实云端 Key 调用；公开数据集（UI-PRMD、IntelliRehabDS、KINECAL）回放转换脚本尚未加入（数据未下载）。
- 已知风险与建议：Pose 模型为 COCO 通用单人 17 点，对遮挡（椅子）、杂乱花纹、强逆光和极端抬臂存在漏检/错点；任何错点只会导致「不计次」或状态不切换，不会凭空加分（需先满足起始相→目标相→起始相且带 220 ms 确认）。建议下一步：录制 3 场×≥20 次真人侧面视频做回放校准，必要时改用自采数据微调姿态模型或给 `measure()` 增加左右侧一致性校验。

## 许可

未附带开源许可证文件；转载或商用请联系作者。