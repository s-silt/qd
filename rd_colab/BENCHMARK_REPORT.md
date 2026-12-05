# QD 算法与模型实验报告（C1 / C2 / C3 / C4）

## 2026-12-05 C2 纯矩阵流量嗅探徽章与 C4 移动端 GUI 视觉清障验收

在基线提交 `7db630f`（532 passed）基础上完成 **C2 14 维抓包分类器纯矩阵化与 App Studio 非破坏性提示徽章激活**，以及 **C4 移动端屏幕弹窗清障与签到控件定位模型** 云端 Tesla T4 训练、独立 OOD 盲测、本机单核端到端择优落盘与 `apk_ui_macro` 自愈回放闭环。`requirements.txt` 保持零重依赖污染（未引入 `torch`、`torchvision` 或 `opencv-python`），训练用 Colab T4 会话已在产物拉回核验后立即销毁。

### 1. C2 纯矩阵批量打分与零丢包软提示徽章

- **离线权重提取与零依赖加载**：从已冻结的 `4,687` 字节 14 维静态 INT8 ONNX 资产（SHA-256 `5a36763565a6838a453dd2429dea8a69e03a9256929fddb0189be2a2552ea40c`）提取精确 QDQ 尺度、零点、整型权重与偏置至无压缩 [c2_compact_weights.npz](../libs/ml_artifacts/c2_compact_weights.npz)（**`3,596` 字节**，SHA-256 `8f67146a07d200764f148f7466b525e339c8f0bd9611b191b78c3a0b5ec5c5b2`，热读取中位耗时 `0.0837 ms`），由纯 NumPy 矩阵前向模块 [c2_stream_scorer.py](../libs/ml_artifacts/c2_stream_scorer.py) 直接执行 6 阶段定点等价矩阵运算，全程不导入 `onnxruntime`。
- **与原 ONNX 数值对齐校验**：在 `2,048` 条合成摘要、`500` 条原始抓包事务与 `32` 条量化饱和边界样本上对拍原 `CPUExecutionProvider`（`ORT_DISABLE_ALL` 参考图），logits 最大绝对误差 **`max_abs_diff_vs_onnx = 0.0`（`< 1e-5` 门禁）**，`argmax` 类别一致率 **`100.00%`（`1.0`）**。
- **本机 500 条不重复抓包完整入口压测**（含预编译特征提取 + 批量矩阵前向 + 只读徽章字典封装，单进程禁用 GC 连续计时 200 轮）：[本机矩阵实测记录](c2_har_sniffer/results/c2_matrix_benchmark.json)

| 方案口径 | 批处理规模 | P50 耗时 | P95 耗时 | P99 耗时 | 较历史 `91.80 ms` 加速比 | `< 10.0 ms` 门禁 |
|---|---:|---:|---:|---:|---:|---|
| 历史逐条特征 + ORT 跨边界调用 | 500 条 | — | — | 91.8005 ms | 1.00× | 未通过 |
| **C2 纯 NumPy 向量化矩阵前向（当前）** | **500 条** | **6.1353 ms** | **6.4099 ms** | **6.8208 ms** | **13.46×** | **通过** |

- **零丢包契约与 UI 软徽章接线**（[apk_workbench.py](../libs/apk_workbench.py)、[app_studio.js](../web/static/js/app_studio.js)、[test_prop_c2_zero_drop.py](../tests/property/test_prop_c2_zero_drop.py)）：仅附加只读字段 `ai_hint_tag`、`ai_hint_confidence`、`ai_hint_badge`（`CHECKIN_ACTION -> ✨ 疑似签到`、`TOKEN_REFRESH -> 🔑 凭证续期`、`AUTH_LOGIN -> 🛡️ 登录鉴权`）及前端可逆软排序按钮，`Hypothesis` 属性测试证明任意 $N$ 条抓包（含强制 `0.999` 置信度 `NOISE_TRACKING` 与 `1,025` 条大流式/HAR 导入）100% 原样保留 $N$ 条抓包，零丢弃、零隐藏、零截断。

### 2. C4 移动端 GUI 清障与控件定位模型产物与盲测精度

- **落盘路径**：[app_gui_grounding_v1.onnx](../libs/ml_artifacts/app_gui_grounding_v1.onnx)（选中紧凑 FP32 权重，输入 `gui_input: 1×3×256×144`，输出 `dets_map: 1×8×32×18` + 纯 NumPy 类内 NMS）
- **骨干参数量**：`132,680`（`< 900,000` 上限）
- **精确字节数**：**`553,735` 字节**（`0.5281 MB` ≤ `3.5 MB` 门禁）
- **SHA-256**：`0f8d7bc54b765a457bea941431d691c058a37074115b66172ee59ed34ea471c1`
- **Static INT8 QDQ 候选对照**：`266,279` 字节（SHA-256 `942aab893e8dfbb12206befd014ff66a9b7ce0afc7df5d7bedf0f4a1b3f2dc5c`）。[云端训练与盲测记录](c4_gui_grounding/results/cloud_training_and_ood.json) · [本机端到端实测记录](c4_gui_grounding/results/local_benchmark.json)
- **独立 OOD 盲测精度（4,200 帧物理隔离盲测竖屏图）**：云端训练共使用 `149,760` 帧多主题合成界面（种子 `20261240`，其中纯几何无字 `×` 占弹窗样本 `55.0%`、不含 `"签到"` 字样的泛化打卡控件占 `80.2%`；80,000 帧含图集构建总渲染耗时 `15.77s`，吞吐 `5,074 fps`）。模型冻结导出并锁定哈希后，首次导入独立盲测脚本 [synth_ood_blind.py](c4_gui_grounding/synth_ood_blind.py)（盲测种子 `94817263`）生成 `4,200` 帧未见深色/节日高饱和皮肤、独立字体/图标画法、未见竖屏宽高比（`9:16` / `9:19.5` / `9:21`）与物理隔离遮罩透明度区间（`[0.42, 0.54]` 与 `[0.74, 0.84]`）样本（含弹窗 `2,600` 帧、无弹窗正常页 `1,600` 帧）：

| 候选版本 | 文件大小 | 四类 `mAP@0.5` | 分项 AP (`MODAL / NAV / CHECKIN / SIGNED`) | `MODAL_DISMISS` 框内点击命中率 (`@0.82`) | 正常页弹窗误报率 (`@0.82`) | OOD 精度门禁 |
|---|---:|---:|---:|---:|---:|---|
| **紧凑 FP32（入选落盘）** | **553,735 B (0.53 MB)** | **0.9392** | **0.9355 / 0.9590 / 0.8851 / 0.9770** | **93.69% (2436/2600)** | **1.25% (20/1600)** | **全部通过**（≥0.88, ≥93%, <1.5%） |
| Static INT8 QDQ（淘汰） | 266,279 B (0.25 MB) | 0.9216 | 0.9166 / 0.9647 / 0.8472 / 0.9581 | 91.85% (2388/2600) | 1.19% (19/1600) | 未达 93% 框内命中门禁 |

### 3. C4 本机单核端到端耗时对比（含竖屏图解码 + Resize + NumPy 归一化 + ORT 推理 + NumPy NMS）

固定 `CPUExecutionProvider / ORT_SEQUENTIAL / intra_op_num_threads=1 / inter_op_num_threads=1`，预热 15 帧后连续测量 **100 帧不重复竖屏 PNG/JPEG 截图**（覆盖 `360×640`、`360×780`、`360×840`）：

| 候选版本 | 100 帧单核 E2E P50 | 100 帧单核 E2E P95 | 100 帧单核 E2E P99 | `< 12.0 ms` 时延门禁 |
|---|---:|---:|---:|---|
| **紧凑 FP32（入选落盘）** | **7.4140 ms** | **9.4524 ms** | **10.1911 ms** | **通过** |
| Static INT8 QDQ（淘汰） | 14.7629 ms | 16.7501 ms | 17.4451 ms | 未通过（深度可分离卷积 QDQ 重排开销） |

### 4. `apk_ui_macro` 自愈回放闭环与双条件全量回归

- **自愈回放与空载零开销**（[inference.py](../libs/ml_artifacts/inference.py)、[apk_workbench.py](../libs/apk_workbench.py)、[test_gui_grounding_c4.py](../tests/test_gui_grounding_c4.py)）：`guard_and_resolve_step` 与 `replay_apk_ui_macro` 支持最多 3 次防死循环 `MODAL_DISMISS` 自动清障点击（`conf >= 0.82`）、语义锚点偏移吸附（`ANCHOR_SNAPPED`）、回放后 `SIGNED_BADGE` 幂等成功判定（`ALREADY_SIGNED / SUCCESS`），并在无 `onnxruntime`、模型缺失或低置信度时 100% 静默回退至原始归一化坐标。子进程审计钩子验证 `import worker, libs.fetcher, libs.apk_workbench` 时 `'onnxruntime' not in sys.modules` 且打开 `.onnx` 文件数为 `0`。

| 全量回归条件 | 运行环境 | pytest 结果 | 跳过 |
|---|---|---|---:|
| **已安装 `onnxruntime` (1.32.0)** | 本机 CPython 3.12.10 | **604 passed in 285.19s** | **0** |
| **`monkeypatch` 模拟无 `onnxruntime`** | 本机 CPython 3.12.10 (`-p no_ort_plugin`) | **604 passed in 344.07s** | **0** |

---

## 2026-12-05 C3 运动学插值器与 C1 双头几何视觉配准验收

在基线提交 `fc788b0`（516 passed）基础上完成纯标准库 UI 运动学平滑插值器（C3）与轻量级双头几何视觉配准模型（C1）云端 GPU 训练、独立 OOD 盲测、本机单核端到端择优落盘与按需懒加载接线。`requirements.txt` 保持零重依赖污染（未引入 `torch`、`torchvision` 或 `opencv-python`），训练用 Colab Tesla T4 会话已在产物拉回核验后立即销毁（`colab sessions` 活动会话数为 0）。

### 1. C1 模型产物、体积与哈希

- **落盘路径**：[vision_reg_v1.onnx](../libs/ml_artifacts/vision_reg_v1.onnx)（选中紧凑 FP32 `If(is_patch)` 单分支执行图）
- **骨干参数量**：`150,622`（`< 800,000` 上限）
- **精确字节数**：**`863,910` 字节**（`0.8239 MB` ≤ `3.5 MB` 门禁）
- **SHA-256**：`75d0f11154552af0d3336d0bae3a679426c6ca2a15bfb6b53b0b2bf675399657`
- **云端原始平坦图对照**：FP32 `851,472` 字节（SHA-256 `9cc0145edf249d7349e8313d88bd339048de5daf7555980e0d0178e836e51141`）；Static INT8 QDQ `469,880` 字节（`If` 封装后 `473,348` 字节，SHA-256 `2628faa0253bb77456fb87c5c83252a5a1ee58e7b8209ed6814e3e339b85e86e`）。FP32 `If` 封装与 2D 傅里叶矩阵折叠为纯无参图等价改写（Head A 最大浮点差 `0.0`，Head B 最大浮点差 `3.01e-6`）。[云端训练与盲测记录](c1_vision_reg/results/cloud_training_and_ood.json) · [本机端到端实测记录](c1_vision_reg/results/local_benchmark.json)

### 2. 独立 OOD 盲测精度（6,400 张物理隔离盲测图）

云端训练共使用 `358,400` 张合成图像（Head A `179,200` 张 + Head B `179,200` 张，训练种子 `20261205`）。模型冻结导出后，由独立脚本 [synth_ood_blind.py](c1_vision_reg/synth_ood_blind.py)（盲测种子 `90817263`）生成 `6,400` 张训练期未见频段、未见凹槽轮廓（梯形/圆弧拱顶/胶囊/斜切六边形，强制附带 1~2 个无高光或异对比度干扰块）、未见阴影透明度区间、内圆独立亮度/对比度/色相微扰 + 高斯接缝羽化及 JPEG `QF 55~75` 压缩图像（Head A `3,200` 张 + Head B `3,200` 张）：

| 候选版本 | 文件大小 | Head A `\|Δx\| ≤ 4px` (300px) | Head A MAE | Head B 旋转 MAE | Head B `\|Δθ\| ≤ 8°` | OOD 精度门禁 |
|---|---:|---:|---:|---:|---:|---|
| **紧凑 FP32（入选落盘）** | **863,910 B (0.82 MB)** | **100.00% (3200/3200)** | **0.8286 px** | **3.2186°** | **95.84% (3067/3200)** | **通过**（≥93%, ≤4.0°, ≥92%） |
| Static INT8 QDQ（淘汰） | 473,348 B (0.45 MB) | 100.00% (3200/3200) | 0.8954 px | 20.7951° | 68.59% (2195/3200) | 未通过（极坐标谐波量化失真） |

### 3. 本机单核端到端耗时对比（含 Pillow 解码 + Resize + NumPy 归一化 + ORT 推理）

本机环境为 Windows 11 ARM64（CPython 3.12.10 `win-amd64`、ONNX Runtime `1.32.0`、Pillow `12.2.0`、NumPy `2.4.4`），固定 `intra_op_num_threads=1, inter_op_num_threads=1, ORT_SEQUENTIAL`，每个任务预热 15 张后连续推理 **200 张不重复盲测 JPEG 图像**，从公开入口 `estimate_patch_offset(img_bytes)` / `estimate_rotation_angle(img_bytes)` 完整计时：

| 候选版本 | Head A (200 张) P50 / P99 | Head B (200 张) P50 / P99 | 合并 400 张 P50 / P99 | 最差单头 P99 | `< 8.0 ms` 时延门禁 |
|---|---:|---:|---:|---:|---|
| **紧凑 FP32（入选落盘）** | **1.5872 ms / 3.1928 ms** | **4.5951 ms / 6.7617 ms** | **4.3637 ms / 6.3968 ms** | **6.7617 ms** | **通过** |
| Static INT8 QDQ（淘汰） | 2.7902 ms / 4.8450 ms | 10.3875 ms / 22.4202 ms | 5.8650 ms / 21.7742 ms | 22.4202 ms | 未通过（小卷积 QDQ 重排开销） |

### 4. C3 最小加加速度插值器、懒加载断言与双条件全量回归

- **C3 运动学插值器**（[kinematics.py](../libs/_utils/kinematics.py)）：纯标准库实现五次多项式最小加加速度基底 $s(\tau)=10\tau^3-15\tau^4+6\tau^5$、精确解析步进 Ornstein-Uhlenbeck 法向/切向微扰、概率末端过冲回拉，以及 `mouse`（`8~18ms`）/ `touch`（`6~14ms` + `radius`）双剖面；已注册 `min_jerk_track` Jinja2 过滤器并接入 Playwright 平滑拖拽与 APK UI 宏滑动轨迹扩展。`Hypothesis` 属性门禁（[test_prop_kinematics.py](../tests/property/test_prop_kinematics.py)）对 $D \in [40, 360]$ 验证终点误差 $\le 1\text{ px}$、时间戳严格单调递增、瞬时速度 $< 4.5\text{ px/ms}$ 及同距离连续采样 50 次轨迹两两不坍缩。
- **空载零开销与优雅回退**（[inference.py](../libs/ml_artifacts/inference.py)、[test_vision_reg_c1.py](../tests/test_vision_reg_c1.py)）：独立子进程挂载 `sys.addaudithook` 与 `tracemalloc` 验证 `import worker, libs.fetcher` 时：`onnxruntime` 不在 `sys.modules` 中、`libs.ml_artifacts` 不在 `sys.modules` 中、打开 `.onnx` 文件数为 `0`、ML/ORT 相关堆内存增量为 **`0` 字节**。缺失 `onnxruntime`、损坏字节流或预测置信度低于阈值时 100% 静默回退至原有 `ddddocr` / 外部接口路径。

| 全量回归条件 | 运行环境 | pytest 结果 | 跳过 |
|---|---|---|---:|
| **已安装 `onnxruntime` (1.32.0)** | 本机 CPython 3.12.10 | **532 passed in 299.96s** | **0** |
| **`monkeypatch` 模拟无 `onnxruntime`** | 本机 CPython 3.12.10 (`-p no_ort_plugin`) | **532 passed in 269.16s** | **0** |

---

## C2 脱敏 HAR 摘要分类实验历史记录

2026-12-04 在本地分支 `codex/qd-har-classifier` 验收。基线 `a093aae` 与 `06d045e` 拥有相同的 Git tree。

14 维 C2 候选已封存，仅供离线复核。真实抓包漏判率未验证。生产过滤链不使用 C2，默认 Docker 构建排除候选权重和实验目录。今后如获准应用于 App Studio，范围限于列表排序和高亮，必须保留每条原始请求。

## 2026-12-05 安全修复与离线封存验收

本机实际运行 CPython 3.12.3 和 3.12.10，两者使用各自的标准库及相同的 CPython 3.12 第三方测试依赖。修复前，3.12.3 会拦截映射公网地址 `::ffff:8.8.8.8`。修复后，两版均放行该地址，均拦截映射回环和云元数据地址。映射 RFC1918 地址沿用原生 IPv4 的策略，默认内网模式放行，公开目的地址模式和显式私网拦截模式拒绝。回归用例覆盖主程序 IP 与 URL 校验、DNS AAAA 回答、APK 工作台、独立代理和 `is_lan`。

| 验收范围 | 环境 | pytest 输出 | 跳过 |
|---|---|---|---:|
| 映射地址回归 | 本机 CPython 3.12.3 | 9 passed in 1.04s | 0 |
| 映射地址回归 | 本机 CPython 3.12.10 | 9 passed in 0.49s | 0 |
| 全量 | Colab CPU，CPython 3.12.3，ONNX Runtime 1.32.0 | 516 passed, 1 warning in 138.21s (0:02:18) | 0 |
| 全量 | Colab CPU，CPython 3.12.3，未安装 ONNX Runtime | 516 passed in 134.47s (0:02:14) | 0 |

云端从相同 Git 源码树 `867fc36b9a82f1f5d6ceca668192472cb2e50208` 串行执行两次完整的 `python -m pytest`，均包含原 515 项和新增的映射地址回归。两套环境均未安装 Torch 或 ddddocr，ONNX Runtime 为两套环境之间有意改变的可选依赖。两套通过后，交付快照仅补入本节报告和验收回执。下载并核对两份 JUnit 文件后，已释放 CPU 会话。

按用户要求转移验收前，本机含 ONNX Runtime 的全量运行在 156 个进度标记后停止，显示 1 个失败标记，未生成完整 JUnit。本机无 ONNX Runtime 的全量运行未启动。按收集顺序定位的回环集成用例在本机独立复核时达到 38 秒上限，未取得本机通过记录。

从 Git 检出内容重建离线候选，校验了冻结源码和模型哈希，14 维权重为 4,687 字节。C1 和 C3 均记为未验证。[两地测试摘要、JUnit 哈希与封存回执](c2_har_sniffer/results/local-and-colab-closeout.json)

## 第四轮 C2 云端盲测与本机门槛

14 维 INT8 候选在新一批独立混淆样本上的两类 Macro-F1 为 **0.945141**，按模型实际输入去重后为 **0.948455**。Colab 单核处理 500 条的完整入口 P50/P99 为 **1.737 / 2.932 ms**。本机最近一次实测来自 51 维候选，P99 为 **91.800500 ms**。用户要求减轻本机负载后，14 维候选的本机时延留待验证。真实签到漏判率仍为 **未验证**。两个候选均保存在实验目录，生产使用现有规则。[独立盲评](c2_har_sniffer/results/compact-cloud-ood.json) · [云端时延原始样本](c2_har_sniffer/results/compact-cpu-colab.json) · [本机时延原始样本](c2_har_sniffer/results/robust-cpu.json)

### 同一批噪声上的比较

云端盲测覆盖 192 个新模拟站点、24,576 条事务，其中 15,148 条为无语义混淆命名。所有候选共享样本、顺序与四分类计分方式。下表的噪声误报率以同批的 3,678 条噪声为分母。

| 候选 | 噪声误判为续期 | 续期 F1 | 签到 F1 | 两类 Macro-F1 | 去重后两类 Macro-F1 |
|---|---:|---:|---:|---:|---:|
| 原监督模型 | 843（22.92%） | 0.855794 | 0.946433 | 0.901114 | 0.906777 |
| 51 维，Colab T4 训练 | **57（1.55%）** | 0.938530 | 0.948440 | 0.943485 | 0.946810 |
| 14 维，Colab CPU 训练 | 62（1.69%） | **0.941376** | **0.948907** | **0.945141** | **0.948455** |

14 维候选比原监督模型少报 781 条噪声，比 51 维候选多报 5 条。其续期和签到召回率为 94.14% 和 93.85%，原监督模型为 94.48% 和 96.07%。按站点自举，14 维候选的两类 Macro-F1 的 95% 区间为 [0.941192, 0.948876]，严格去重后的区间为 [0.944568, 0.952162]。[完整混淆矩阵、召回率与区间](c2_har_sniffer/results/compact-cloud-ood.json)

云端预登记规定先冻结输入列、权重、开发集结果、计时语料与 450 个时延样本，再向独立评测任务揭示新的盲测种子。所有 51 维输入和站点均与开发数据分离。14 维投影后，24,576 条中有 536 条与开发数据重合，另有 74 条与留出集中较早的输入重合。按照预先规定的顺序去重，无需查看标签或预测，剩余混淆样本 14,801 条。该子集中噪声误判续期为 62/3,445。本机预留的另一枚盲测种子仍封存。[云端预登记](c2_har_sniffer/results/compact-cloud-protocol.json) · [模型与计时冻结记录](c2_har_sniffer/results/compact-cloud-freeze.json)

### 14 维训练与完整入口时延

额外申请的 Colab GPU 当时不可用，本轮实际使用 Colab CPU 双线程训练。数据构造种子为 `61289`，选轮和优化种子为 `76159`。训练使用 165,888 条事务，普通验证、困难验证和量化校准各有 8,192 条。教师训练 14 轮，损失从 0.48559 降至 0.34537，选中第 12 轮。学生训练 26 轮，损失从 1.01321 降至 0.26755，选中第 22 轮。静态 INT8 的三层全连接输入输出为 14→24→12→4，模型大小为 **4,687 字节**，SHA-256 为 `5a36763565a6838a453dd2429dea8a69e03a9256929fddb0189be2a2552ea40c`。普通和困难开发集 Macro-F1 分别为 0.949483 和 **0.724109**，投影去重后为 0.951933 和 0.726847。[逐轮曲线与量化](c2_har_sniffer/results/compact-cloud-training.json) · [权重文件](../libs/ml_artifacts/candidates/compact/har_sniffer_v1_int8.onnx)

两种候选都用同一组 1,024 条脱敏合成摘要，在 Colab 上固定一个逻辑核、普通优先级、ORT 单线程。每批 500 条，三个新进程各预热 10 次、计时 150 次，完整调用包含文件状态查询、编码、推理、校验和计数。每批核对独立标量参考结果。450 次测量全部计入，14 维候选三个进程各自的 P99 为 3.056、2.878 和 2.937 ms，超过或等于 15 ms 的批次为 0。相同口径下 51 维候选的云端 P50/P99 为 2.064 / 5.575 ms。[14 维时延](c2_har_sniffer/results/compact-cpu-colab.json) · [51 维时延](c2_har_sniffer/results/robust-cpu-colab.json)

### 云端回归与离线复现

Colab 的 CPython 3.12.10 基础环境无 ONNX Runtime、Torch 或 ddddocr，全量 **515 passed，0 skipped**，用时 121.60 秒。此前本机同一 Python 补丁版本安装 ONNX Runtime 的全量结果为 **515 passed，0 skipped**。另一次 Colab 发行版 Python 3.12.3 全量为 514 项通过、1 项失败、0 跳过。在未经修改的基线提交上，3.12.3 对公开映射地址 `::ffff:8.8.8.8` 的 `is_reserved` 返回真，同一个测试失败。3.12.10 返回假，同一测试通过。[云端全量与基线复核](c2_har_sniffer/results/base-colab-suite.json) · [3.12.3 失败记录](c2_har_sniffer/results/base-colab-3123.json) · [本机全量记录](c2_har_sniffer/results/robust-tests-local.json)

14 维候选的训练器、编码器和最小接口补丁保存在实验目录。下面的命令用于 Colab 云端的研究环境，使用已公布的盲测种子重建一次验收。准备脚本会在新的临时目录内核对训练源码、计时源码和权重的冻结哈希。[实验准备脚本](c2_har_sniffer/compact_trial/prepare.py) · [盲测复算程序](c2_har_sniffer/compact_trial/verify_compact.py)

```sh
python rd_colab/c2_har_sniffer/compact_trial/prepare.py /content/qd-c2-replay
cd /content/qd-c2-replay
python tests/check_compact.py
python verify_compact.py
python rd_colab/c2_har_sniffer/cloud_cpu.py --model compact.onnx --model-sha256 5a36763565a6838a453dd2429dea8a69e03a9256929fddb0189be2a2552ea40c --corpus-sha256 825259d76067e40a4430f4bd6b7062c5eb49438ec61959295310093a9016f3ab
```

重新训练可在单独的输出目录运行 `python rd_colab/c2_har_sniffer/compact_train.py --device cpu --seed 76159 --output-dir /content/qd-c2-refit`，使用训练记录所列的 PyTorch、ONNX 和 ORT 版本。[训练器](c2_har_sniffer/compact_trial/compact_train.py)

从上述交付文件在 Colab 新临时目录重建后，36 项编码与推理分派检查通过，覆盖实际的 14 维和 51 维 ONNX 图。24,576 条留出数据复算后，三个模型的全部混淆矩阵、分组区间和去重掩码均与原始记录一致。复核结束后，Colab CLI 确认终止本任务的 CPU 会话，运行中列表也已核对。[独立重建回执](c2_har_sniffer/results/compact-cloud-replay.json)

## 第三轮 C2 独立验收

新候选在 14,831 条独立混淆命名事务上的两类 Macro-F1 为 **0.937259**，按 192 个模拟站点自举得到的 95% 区间为 **[0.932524, 0.941781]**。真实签到漏判率 **未验证**，目前没有人工标注的真实事务作为分母。权重保存在实验候选目录，主应用仍使用现有规则。

| 同一混淆子集 | 噪声误判续期 / 3,702 | 续期 F1 | 签到 F1 | 两类 Macro-F1 | 续期召回率 | 签到召回率 |
|---|---:|---:|---:|---:|---:|---:|
| 原监督模型 | 801（21.64%） | 0.856376 | 0.949536 | 0.902956 | 94.35% | 95.35% |
| 原蒸馏模型 | 1,533（41.41%） | 0.783401 | 0.955874 | 0.869638 | 93.65% | 95.43% |
| 新候选 | **76（2.05%）** | **0.931913** | **0.942605** | **0.937259** | 92.93% | 92.32% |

与原监督模型配对比较，新候选少误报 725 条，降幅为 90.51%。续期与签到召回率分别下降 1.43 和 3.03 个百分点。表中各项均来自合成盲评。[配对混淆矩阵与按站点自举区间](c2_har_sniffer/results/robust-ood.json)

训练前固定了留出种子的 SHA-256、生成器、特征编码、样本量和时延方法。Colab 收到训练程序、共享合成器、编码器及训练种子。留出种子保存在本机。下载并冻结 INT8 权重后，在本机重建 190,464 条开发特征和 840 个开发组，排除重复，再从独立网关生成器生成 24,576 条事务。三个模型都在同一掩码选中的 14,831 条无语义命名样本上评估。两类 F1 按完整四分类混淆矩阵计算，噪声和登录上的误报计入分母。[预登记](c2_har_sniffer/results/robust-protocol.json) · [冻结记录](c2_har_sniffer/results/robust-freeze.json) · [留出集复核程序](c2_har_sniffer/verify_robust.py)

### 训练与困难样本

训练端增加了容易与续期混淆的 JSON 遥测、批量上报、配置与回执，独立变化网关写 Cookie、请求方法和响应封装。选轮同时考虑噪声误报与两类 F1，续期判定偏置只使用开发验证集选取。输入为脱敏协议摘要，接口仅返回四类计数。

Tesla T4 使用种子 `61289` 训练 165,888 条样本，普通验证、困难验证各 8,192 条，静态 INT8 校准另用 8,192 条。教师 14 轮，首末损失 0.49077 / 0.34458，选中第 13 轮。学生 23 轮，首末损失 0.68310 / 0.23641，选中第 16 轮。模型含 3 个静态 QDQ 量化的全连接层，单文件 **10,119 字节**，SHA-256 为 `45713877ab0f65f759a6e12c9f68e3a213417235ab17ec8bc2c613ebf3549c9c`。下载后核对了云端哈希并释放该 GPU 会话。[逐轮记录与量化证据](c2_har_sniffer/results/robust-training.json) · [候选权重](../libs/ml_artifacts/candidates/robust/har_sniffer_v1_int8.onnx)

基础与随机化训练分区中，三类非噪声样本的无语义命名比例分别为 60.80% 和 60.46%。冻结模型在普通开发验证集上的两类 Macro-F1 为 0.950843，噪声误报续期 26/2,048。另设的困难开发验证集包含四个标签共享的操作和响应形态，两类 Macro-F1 为 **0.725263**，噪声误报续期 147/2,048。这一结果限制了对其他协议分布的外推。[两组开发验证的混淆矩阵](c2_har_sniffer/results/robust-training.json)

### 本机与 Colab 单核时延

正式 x64 完整入口 P99 为 **91.800 ms**，15 ms 门槛未通过。Colab 的完整入口 P50 为 **2.064 ms**，P99 为 **5.575 ms**，通过云端 15 ms 门槛。用户要求释放本机资源后，首个无并发 pytest 窗口的附加复测在启动前取消，采样数为 0。

本机为四逻辑核 Windows ARM64，Python 3.12.10。Colab 为两逻辑核 Linux x86_64，Python 3.12.3。两地均使用 NumPy 2.4.4 与 ONNX Runtime 1.32.0，固定逻辑核 0、普通优先级、单线程 CPUExecutionProvider。每组三个新进程，每个批量大小预热 10 次并计时 150 次。下表 P50/P99 对 450 次完整入口墙钟取最近秩，单位为 ms。1,024 条输入按既定顺序轮换。每批与独立标量编码、ONNX 推理得到的四类总数逐项核对。

| 运行环境与版本 | 完整入口 P50 | 完整入口 P99 | 三个进程各自 P99 | 达到或超过 15 ms 的批次 |
|---|---:|---:|---:|---:|
| x64 批量编码首测 | 5.685 | **68.610** | 61.902 / 85.413 / 63.941 | 84/450 |
| x64 数值编码调优后 | 7.164 | **91.800** | 108.695 / 78.298 / 66.085 | 100/450 |
| 原生 ARM64 同版本对照 | 2.653 | **105.063** | 138.999 / 80.479 / 65.843 | 73/450 |
| Colab Linux x86_64 单核 | 2.064 | **5.575** | 3.788 / 3.296 / 7.607 | 0/450 |

计时从调用 `class_counts` 开始，覆盖模型文件状态检查、输入验证、51 维编码、ONNX 推理、输出校验和返回四类总数。模型首次加载和 JSON 文件读取另计。批量路径使用 NumPy 编码，并用固定的 `log1p(0…8191)` 数学表减少常见字节计数的重复计算。这个 65,536 字节的表在首次实际导入批量模块时创建。这里没有保存输入行或分类结果。[批量实现](../libs/ml_artifacts/batch.py) · [公开入口](../libs/ml_artifacts/inference.py)

单独的 160 次分段测量中，完整入口墙钟 P50/P99 为 4.56 / 45.60 ms，当前线程执行周期 P50/P99 为 8.93 / 11.19 百万。模型文件检查、批量编码以及 ONNX 推理加聚合的墙钟 P99 分别为 8.92、44.68 和 27.54 ms。相邻执行的固定工作量对照为 5.99 / 62.38 ms。最慢的调用跨越约 101 ms 墙钟，其线程消耗约 9.9 百万周期。另一工作区的 pytest 于 14:40:18 UTC 开始，覆盖调优后 x64 的部分测量与整组原生 ARM64 对照。更早的 x64 首测也出现了长尾。所有慢调用均计入 P99。[分段记录](c2_har_sniffer/results/robust-cpu-diagnostic.json) · [附加测量预登记](c2_har_sniffer/results/robust-contention-protocol.json)

各次测量的原始记录分别见 [x64 首测](c2_har_sniffer/results/robust-cpu-before-tuning.json)、[调优后 x64](c2_har_sniffer/results/robust-cpu.json)、[原生 ARM64](c2_har_sniffer/results/robust-cpu-native.json) 与 [Colab 单核](c2_har_sniffer/results/robust-cpu-colab.json)。[本机附加复测状态](c2_har_sniffer/results/robust-cpu-after-pytest.json)

本机安装 ONNX Runtime 的环境全量 pytest 为 **515 passed，0 failed，0 skipped**。验证涵盖 1–512 的所有批量大小、畸形输入、float32 舍入边界与三个真实 ONNX 模型。独立子进程核对了常规 worker 和 fetcher 的导入状态。基础环境的本机复跑按用户要求停止。[本机 JUnit 记录摘要](c2_har_sniffer/results/robust-tests-local.json)

### 复现第三轮

```sh
python rd_colab/c2_har_sniffer/robust_train.py --seed 61289 --teacher-epochs 14 --epochs 23 --output-dir /content/qd-c2-robust
python rd_colab/c2_har_sniffer/verify_robust.py
python rd_colab/c2_har_sniffer/latency_gate.py --model libs/ml_artifacts/candidates/robust/har_sniffer_v1_int8.onnx
python -m pytest -q
```

## 前两轮的原始验收记录

两份 C2 候选都在 Colab 的 Tesla T4 上训练并导出为静态 INT8 ONNX。本地按发布的种子重建全部四个数据分区，并用下载的模型逐项复现了云端两个混淆矩阵。两份模型均未达到混淆命名留出集上 0.92 的两类 Macro-F1 门槛。权重留在候选目录，应用沿用已有规则。真实签到包漏判率缺少人工标注样本，记为未验证。

C2 只接收脱敏后的方法、状态、大小、深度、计数和路径形态。公开接口返回四类总数。C1 验证码破解和 C3 风控规避轨迹未开展。

### 数据和质量

每组数据有独立的模拟来源。训练集、验证集和校准集使用混合事务生成器，OOD 使用单独编写的生成器，包含压缩或填充后的统计、通用 RPC 和语义重叠的事务。分组编号与编码后的 float32 特征指纹跨四个分区去重。程序只按验证集选模型，静态量化只使用校准集。

| 候选 | 训练 / 验证 / 校准 / OOD 样本 | 无语义命名的训练正例 | OOD 混淆子集 | TOKEN_REFRESH F1 | CHECKIN_ACTION F1 | 两类 Macro-F1 | 合成签到漏判率 |
|---|---:|---:|---:|---:|---:|---:|---:|
| 监督模型 | 81,920 / 8,192 / 4,096 / 12,288 | 60.66% | 7,400 | 0.857911 | 0.951041 | **0.904476** | 3.67% |
| 蒸馏模型 | 163,840 / 12,288 / 4,096 / 12,288 | 60.86% | 7,510 | 0.787786 | 0.957531 | **0.872659** | 4.07% |

无语义命名比例统计登录、续期、签到三类正例。Macro-F1 单独取续期与签到两类的 F1 算术平均。表中漏判率仅描述合成 OOD 混淆子集，在真实业务流量上没有可报告的分母。

### 训练曲线和产物

Colab CLI 分配了独立的 Tesla T4 会话，云端使用 PyTorch 2.14.1+cu130、CUDA 13.0、ONNX 1.23.2、ONNX Runtime 1.32.0。源码和合成种子是训练输入。下载后校对 SHA-256 并释放该 GPU 会话。

| 训练阶段 | 轮数 | 首轮 / 最后轮训练损失 | 选中轮 | 选中轮验证集两类 Macro-F1 |
|---|---:|---:|---:|---:|
| 首轮监督训练 | 18 | 0.40770 / 0.21465 | 14 | 0.95319 |
| 第二轮教师 | 22 | 0.29879 / 0.21047 | 19 | 0.94931 |
| 第二轮学生 | 22 | 0.39196 / 0.09726 | 13 | 0.94947 |

首轮训练种子为 4297。第二轮训练种子为 6089，另行锁定 OOD 种子 91753。蒸馏使用温度 2.5、软目标权重 0.55，并在清洁验证集与不依赖标签的统计扰动验证集上选轮。两轮使用同一独立 OOD 生成机制的不同抽样。两者的点估计不构成同一批样本上的配对比较。

| 文件 | 精确字节 | SHA-256 |
|---|---:|---|
| [打开监督模型](../libs/ml_artifacts/candidates/supervised/har_sniffer_v1_int8.onnx) | 14,807 | `ade4d93ec336659c8400980fb5eb3edff337213d611b926ca5064c4fbea02b40` |
| [打开蒸馏模型](../libs/ml_artifacts/candidates/distilled/har_sniffer_v1_int8.onnx) | 20,530 | `e9e9ec9bc683d06bf78d9042e625066fba8a46a228b679401861224519076f7b` |

每个 ONNX 含 3 个经过静态校准的全连接层，激活和权重使用有符号 INT8 QDQ，权重都在同一个文件内。云端实际验证动态批量 1、17 和 500。两份产物均低于 1,500,000 字节。

### 本机单核时延

Windows ARM64 运行 x64 Python 3.12.10 与 ONNX Runtime 1.32.0。进程固定在逻辑核 0，仅启用 CPUExecutionProvider，算子内与算子间线程均为 1。每个批量预热 10 次，计时 150 次，以最近秩法计算 P50/P99。两个模型使用完全相同的 1,024 条不同合成摘要，计时批次轮换。时延单位为 ms。

| 候选 | 批量 | 仅 ORT P50 / P99 | 特征加推理 P50 / P99 | 公开入口 P50 / P99 |
|---|---:|---:|---:|---:|
| 监督模型 | 1 | 0.047 / 1.383 | 0.068 / 6.183 | **0.151 / 6.084** |
| 监督模型 | 500 | 1.105 / 5.105 | 10.481 / 38.232 | **11.059 / 37.438** |
| 蒸馏模型 | 1 | 0.050 / 3.242 | 0.072 / 3.267 | **0.175 / 6.157** |
| 蒸馏模型 | 500 | 1.290 / 10.489 | 9.372 / 51.614 | **9.759 / 41.901** |

公开入口的计时包含模型文件元数据检查、摘要编码、float32 转换、推理、输出校验和聚合返回，文件解析与首次载入另计。公开入口和内部路径分别执行计时。15 ms 门槛使用 500 条公开入口的 P99。
监督模型的整批 P99 为 37.438 ms，未通过。
蒸馏模型的整批 P99 为 41.901 ms，未通过。

### 空载和回退

常规协议工作进程与 Web 应用不导入此可选包。依赖探针只查看模块和文件元数据，实际调用才加载 ONNX Runtime。缺依赖、坏权重、非有限输出、超限输入时返回回退信号。单批最多 512 条，单模型上限 1,500,000 字节。

在基线和本次源码上分别交替启动 5 个独立进程，构造 Application 和 QueueWorker。两组记录到的模型文件打开次数均为 0，torch 和 onnxruntime 导入次数均为 0。基线 RSS 中位数为 95,297,536 Bytes，本次为 95,318,016 Bytes，差值 +20,480 Bytes。模型权重的空载读取量为 0 Bytes。Windows 工作集存在采样波动，这组 RSS 读数无法证明进程级差值严格恒为 0 MB。

### 测试与复现

包含 ONNX Runtime 的本地隔离环境和缺少 ONNX Runtime 的基础环境各通过全量 pytest 505 项，两次均为 0 failed、0 skipped。用例清单包括原有 477 项与 28 项 ML 测试。隔离环境运行真实候选图和损坏模型测试，基础环境覆盖依赖缺失时的回退。项目依赖、版本配置、发布工作流和 Git 标签均沿用原值。

云端训练后，本地对编码器的枚举列和边界检查做了等价优化。两份模型的所有训练、验证、校准、OOD 特征与分组指纹均与云端原记录一致。

本次先执行 `colab new --session <会话名> --gpu T4`，用 `colab upload` 上传训练脚本、合成器与特征编码器组成的小型压缩包。`colab exec --file` 在设备上核对各源文件的 SHA-256 后执行以下命令。模型、指标和留出掩码通过 `colab download` 从 `/content` 下的绝对路径取回。工作目录为源码根目录，云端环境提供 CUDA 版 PyTorch、NumPy、ONNX 和 ONNX Runtime。

```sh
python -u rd_colab/c2_har_sniffer/train.py --seed 4297 --epochs 18 --output-dir /content/qd-c2-output
python -u rd_colab/c2_har_sniffer/distill.py --seed 6089 --teacher-epochs 22 --student-epochs 22 --output-dir /content/qd-c2-distill-output
```

下载后可在安装 NumPy 和 ONNX Runtime 的 CPU 环境重建留出集并核对逐格结果。以下两条命令均已在本机实跑。

```sh
python rd_colab/c2_har_sniffer/verify_ood.py supervised
python rd_colab/c2_har_sniffer/verify_ood.py distilled
```

每轮训练曲线、各类支持数、混淆矩阵与数据指纹见[首轮云端记录](c2_har_sniffer/results/supervised.json)和[蒸馏云端记录](c2_har_sniffer/results/distilled.json)。原始本机计时统计及空载样本见[监督模型记录](c2_har_sniffer/results/cpu-supervised.json)和[蒸馏模型记录](c2_har_sniffer/results/cpu-distilled.json)。
