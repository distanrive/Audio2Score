# 制谱准确性提升路线（2026-11 调研）

> 目标：把「音频 → 钢琴双谱表 MusicXML」的**人工微调量**降到最低。
> 本文是 2026-11-29 的联网调研 + 代码梳理 + 实测误差预算的结论汇总。
> 阅读顺序建议：§0 决策摘要 → §2 实测数据 → §5 方案 → §6 路线。

---

## 0. 决策摘要（TL;DR）

1. **瓶颈不在音高，在「时值语义」。** case01 实测：AMT onset 中位误差 **1.9 ms**、音高召回 **98.8%**，但**时值中位数 1.00 s vs 参考 0.40 s（≈2 倍偏长）**，170 个匹配音里 104 个偏长。ByteDance 模型训练目标是 **PedOff**（含踏板延音），制谱要的是 **KeyOff**（手指离键）。同一模型两种约定 F1 差 40–50 点（Rubato, NeurIPS 2026, Table 5 报告：KeyOff 37.7 / PedOff 85.2）。**换 checkpoint 或换解码约定，比继续加启发式更根本。**
2. **记谱层（music21 那一段）已是当前管线最值钱的部分，但也是天花板最低的部分。** case01 记谱后：170/172 音匹配、onset 100% 精确、时值 79.4% 精确、左右手 94.1%、overfull 0、隐形休止 0。剩下的错主要是手分配 + 时值写法（tie/切分）。
3. **2026 年出现了直接替代「量化 + 分谱表 + 排版」整段的学习式方案，必须做一次对照才谈得上选型。** DuET（arXiv 2610.21467，2026-10）在 ASAP 报 staff error 4.98%、**流行钢琴集 Gangqinpu 2.80%、MUSTER 3.64%**；MuScriptor（Kyutai/Mirelo，2026-07，MIT 代码）一条命令 `--format sheets` 直接出 MuseScore 排版的 MusicXML。两者权重都是 **CC BY-NC**（不可随项目分发），但**作为评测基线完全可用**。
4. **评测是本项目现在最大的短板，不是算法。** 全部结论建立在 1 首 172 音上：95.35% 的 Wilson 95% CI 是 **[91.1%, 97.6%]**——「95% vs 96.3%」在统计上不可区分。已补 `tools/score_diff.py`（本次新增）做逐阶段误差归因；下一步应接 `(n)ASAP`（235 谱 / 1067 演奏 / 带 MusicXML + 逐音符对齐）把 n 提到 6000+。
5. **零成本/低风险的三件事**（不需要新依赖、不换模型）：① `_warp_to_grid` 的锚点从小节改成**逐拍**（消 rubato 残差）；② 标准**弱起小节**（`Measure.paddingLeft`，替掉「整体平移整小节」）；③ **按拍切分 + tie**（"切分写得不像人"的主因）+ 修 `_chord_merge` 的 `max(dur)`。合计 1–1.5 人日，直接改善观感。
6. **左右手还有 1–2 个点可捡，但不是靠换 GNN。** 8 个残留错全是重叠区声部连续歧义；正确升级是「**双手隐状态 Viterbi**」（状态 = 左手位置 × 右手位置，88×88 网格，纯 numpy，<1 s）+ 单手跨度硬约束，而不是再引 `torch_geometric`。另注意：论文的 "staff accuracy" 是**制谱谱表**，不是**物理手**，两者在 52–70 音区系统性不同，不能直接对比。
7. **最便宜且收益最大的一项可能是「人工修正定位」而不是「自动修正」**：MusicXML `<note color>` 给低置信度音符着色，用户在 MuseScore 里「只改红的」；GUI 里钢琴卷帘叠频谱 + tap downbeat。这把微调量从 O(全谱) 降到 O(错误数)，且没有 license 风险。
8. **明确不做**（维持原判，但有新证据）：踏板画线（AMT CC64 跨域 F1 0.84→0.51）、滚奏标记（信息在 MIDI 层已丢，Rubato 实测仅值 2.2 个 F1 点）、带伴奏分轨。

---

## 1. 现状梳理（代码 + 结构）

### 1.1 管线

```
音频 ──► audio.load (16k mono) ──► transcribe.PianoAMT
                                      │  ByteDance CRNN, 100 fps, 88 键, CC64
                                      ▼
                                   note_events(onset/offset/pitch/vel)
                                      │
             tempo.detect_downbeats (madmom-infer RNN+DBN, 44.1 kHz)
                                      │  → downbeats, beats_per_bar, tempo
                                      ▼
                          notation.midi_to_musicxml
   ├─ _warp_to_grid        按【小节】下拍分段线性 → 固定网格（消 tempo 漂移/rubato）
   ├─ _detect_subdiv       2/4/8 网格（八分/十六分/三十二分）
   ├─ _detect_tuplets      3/5/6 连音，硬编码 gap 窗口，精确 1/3 分数
   ├─ _split_hands         DP：和弦感知 + 时变音域 EM（或 cluster_local 局部 2-means）
   ├─ _clip_offsets        截到「下一个量化 onset」+ 小节边界 + 典型时值
   ├─ _chord_merge         同 onset 合并和弦，时值取 max（⚠ 见 §3.3）
   ├─ _tie_candidates/_apply_ties  跨小节长音切 tie
   └─ _assemble_score      两个 PartStaff + StaffGroup(brace) + makeRests(可见休止)
                                      ▼
                                  MusicXML ──► MuseScore（预览 PNG / 人工微调）
```

### 1.2 关键函数（行号）

| 函数 | 位置 | 作用 | 现状评价 |
|---|---|---|---|
| `_warp_to_grid` | `notation.py:338` | 下拍 → 固定网格 | 只锚**小节**，小节内仍常数 bpm → 残留 ~0.5 拍 rubato |
| `_quantize` | `:496` | 逐音独立取整 | 无全局代价、无复杂度先验 → 跨拍切分不自然 |
| `_detect_tuplets` | `:457` | 3/5/6 连音 | 窗口写死（`_TUPLETS` 表），对 tempo/rubato 敏感 |
| `_chord_merge` | `:567` | 同 onset 合并 | **`max(dur)` 会把和弦里短音拉长**，与 `_clip_offsets` 的逐音截断自相矛盾 |
| `_split_hands` | `:209` | DP 时变音域 | case01 94.12%（10 误分）；重叠区声部连续歧义 |
| `_split_hands_cluster_local` | `:312` | 局部 2-means | 同量级；两者决定因素是「时变」 |
| `_clip_offsets` | `:364` | 时值截断 | 用启发式掩盖 AMT 的 PedOff 语义（见 §3.1） |
| `_tie_candidates` | `:581` | 跨小节 tie | 只在「下一音在不早于小节线」时切（合理） |
| `_spell_note` / `_estimate_local_keys` | `:800` / `:543` | 五度圈拼写 + 变调 | 已够用；未处理等音异名的和声语境 |
| `_assemble_score` | `:643` | 双 PartStaff 组装 | 无 Voice、无显式 `makeBeams`、无 `paddingLeft` |

### 1.3 当前能力边界

- **已支持**：简单拍号 + 3/4 vs 6/4 消歧、复合拍分母启发式（保守）、八分/四分三连音 + 5/6 连音、跨小节 tie、变调拼写、32 分网格、可见休止、单声部双谱表。
- **不支持**：多声部/复调（单手内两条独立声部）、标准弱起小节、装饰音/倚音、踏板、滚奏、渐强渐弱等表情、跨谱表（cross-staff）、和弦符号。
- **评测**：无。只有人工听感 + 单曲计数。

---

## 2. 实测误差预算（case01，本次新增工具）

工具：`tools/score_diff.py`（新增）。按秒对齐（各文件用自己的 tempo 归一），支持 MIDI/MusicXML 混比、自动全局偏移搜索、逐小节错误定位、记谱统计。

```bash
python tools/score_diff.py --ref testcases/case01/reference.mid \
                           --est testcases/case01/input.mid --ignore-part --measure-ql 3
python tools/score_diff.py --ref testcases/case01/reference.musicxml \
                           --est testcases/case01/input.musicxml --measure-ql 3
```

### 2.1 AMT 阶段（参考 MIDI vs AMT MIDI）

| 指标 | 值 |
|---|---|
| 音符数 ref / est | 172 / 173 |
| 匹配 / 漏 / 多 | **170 / 2 / 3** |
| 音高+onset 召回 / 精确 | **98.84% / 98.27%** |
| onset 误差中位 | **1.9 ms**（95 分位 5.1 ms） |
| **时值误差中位** | **305 ms** |
| 时值中位 ref / est | **0.399 s / 1.002 s（≈2.0×）** |
| 时值偏长的音 | **104 / 170** |

→ **音高与 onset 已经接近可用极限；时值是主要失真源，且是系统性的（≈2×），不是随机噪声。**

### 2.2 记谱阶段（参考 MusicXML vs 我们的输出）

| 指标 | 值 |
|---|---|
| 音符数 ref / est | 172 / 174 |
| 匹配 / 漏 / 多 | **170 / 2 / 4** |
| onset 精确（<1 ms） | **100%** |
| 时值精确 | **79.4%** |
| 左右手一致 | **94.12%（10 错）** |
| overfull 小节 | **0** |
| 隐形休止 `print-object="no"` | **0** |
| tie / 连音 / 踏板 / beam 组 | 2 / 0 / 0 / 46 |

参考谱同项：`tie 0 / 踏板 48 / beam 62 / 隐形休止 2`。

→ 记谱层把「2× 偏长」压回 79.4% 时值精确、0 溢出，说明 `_clip_offsets` 在超负荷工作；**剩余 20.6% 时值差异 + 10 个手错 + 踏板缺失**是可见差距。beam 组比参考少（46 vs 62），tie 比参考多（2 vs 0）。

### 2.3 结论：错误归因

| 环节 | 现状 | 还可捡的 |
|---|---|---|
| 音高/onset（AMT） | ≈99% | ~1 个点（换模型/换约定） |
| **时值/offset（AMT 语义）** | **系统性 2×，靠启发式硬压** | **最大的一块**：换 KeyOff 模型或换解码约定 |
| 量化/记谱（写法） | 时值 79%、切分不自然、弱起靠平移 | 逐拍 warp + 按拍切分 + 弱起小节 |
| 左右手 | 94.1% | 2-chain Viterbi，+1~2 点 |
| 记谱信息（踏板/表情/声部） | 缺失 | 踏板可考虑「按小节」约定（参考谱正是每小节一踏板） |

---

## 3. 三个「认知纠偏」（会改变选型）

### 3.1 offset 偏长不是 bug，是**约定错配**

ByteDance 的 offset 目标是「声音消失」= 含踏板延音（PedOff）。制谱要「手指离键」（KeyOff）。Rubato（NeurIPS 2026，[arXiv 2605.24291](https://arxiv.org/abs/2605.24291)）Table 5 同口径对照：ByteDance Note F1 96.8，**KeyOff 37.7 / PedOff 85.2**；TransKun V2 则是 KeyOff 42.6 / PedOff 93.4，而其 **NoExt 变体（KeyOff 训练）onset 98.3 / on+off 81.9**。含义：

- 现在 `_clip_offsets` 的「截到下一个音 + 典型时值」本质是在**手工重建 KeyOff**。换 KeyOff 权重后这套可以被简化甚至放宽。
- 但**下游全部按 PedOff 调过参**（量化网格、tie、休止），换约定必须整体回归，不是免费午餐。

### 3.2 「staff accuracy」≠「手的准确率」

`piano_svsep`（Foscarin et al., ISMIR 2024, [arXiv 2407.21030](https://arxiv.org/abs/2407.21030)）/ DuET / EngravingGNN 预测的是**制谱谱表**（出版谱里音符画在哪一行），GT 来自 MuseScore 谱；我们的 GT 是 `reference.mid` 的**物理轨**（哪只手弹）。在 52–70 重叠区，制谱者常按「少加线、少跨谱表」排版而非「这只手够得着」。→ 拿 93.02%（喂它）对比 95.35%（我们）本身不可比；**以后评测必须声明用 hand 还是 staff**。

### 3.3 一个真实的内部不一致（低成本可修）

`process()` 里先 `_clip_offsets(...)`（逐音截到下一 onset，防止重叠），随后 `_chord_merge` 又对同 onset 的**整个和弦取 `max(dur)`**——把刚截短的音重新拉长，可能盖住后续音符。修法：和弦时值取 `min(max(dur), 到下一个同谱表 onset 的距离)`，或（正解）把不同时值的音拆到不同 `Voice`。

---

## 4. 2026 技术地图（按管线环节）

### 4.1 AMT（音频→音符）

| 方案 | 年份 | 链接 | 权重 license | 关键指标 | 对本项目 |
|---|---|---|---|---|---|
| ByteDance Kong（现用） | 2021 | [repo](https://github.com/qiuqiangkong/piano_transcription_inference) / [权重](https://zenodo.org/records/4034264) | 权重 **CC BY 4.0**（最干净） | MAESTRO 96.8；MAPS 82.4 | 保留基线 |
| **TransKun V2 / V2-NoExt** | 2021/2024 | [repo](https://github.com/Yujia-Yan/Transkun)（MIT 代码） | 训练于 MAESTRO，权重**未声明**（灰区） | V2: onset 0.953 / on+off 0.935；**V2-NoExt: onset 0.983 / on+off 0.815**（KeyOff） | **首选试换**：semi-CRF 事件式解码，onset/offset 天然成对 |
| **Edwards 重训 Kong（增强）** | 2024 | [权重](https://zenodo.org/records/10610212)（**CC BY 4.0**, 104 MB） | CC BY 4.0 | MAESTRO 96.6；**MAPS 82.4→88.4（+6）** | **零改动替换**，专治域漂移；**不含踏板** |
| hFT-Transformer | 2023 | [repo](https://github.com/sony/hFT-Transformer) | 代码 MIT / 权重 **CC BY-NC-SA** | MIREX MAPS 0.80（最差） | ❌ 排除（NC + 更差） |
| Aria-AMT | 2025 | [repo](https://github.com/EleutherAI/aria-amt) | 代码 Apache-2.0；HF 元数据 **cc-by-nc-sa-4.0**（两点矛盾，按严处理） | onset 97.6；**KeyOff 41.6** | ❌ 排除（offset 最差 + NC） |
| MuScriptor | 2026 | [repo](https://github.com/muscriptor/muscriptor)（MIT 代码） | **CC BY-NC 4.0** | 官方称 SOTA（未独立复现） | ⚠️ 只能做**评测基线** |
| Rubato（端到端出谱） | 2026 | [arXiv](https://arxiv.org/abs/2605.24291) | 论文 NC-ND，**权重未发布** | OMR-NED ATEPP 75.9 / ASAP 78.7 | 🔭 跟踪，不可用 |

### 4.2 节拍 / 下拍 / 拍号

| 方案 | 说明 | 结论 |
|---|---|---|
| madmom-infer（现用） | RNN + DBN，权重 CC BY-NC-SA | 保留默认（实测最准）；注意 license |
| **BeatThis**（CPJKU, ISMIR 2024） | [repo](https://github.com/CPJKU/beat_this)，**代码+权重 MIT**，无 DBN 后处理 | 已接入 `--downbeat-method`；MIT 是分发优势，但钢琴独奏属域外，需 A/B |
| Explore This!（2026-10） | [arXiv 2610.14817](https://arxiv.org/abs/2610.14817)，学 tatum 网格，显式保留多 tempo/拍号假设 | 关注（变拍号最对症） |
| BeatNet（2021） | [arXiv 2108.03576](https://arxiv.org/abs/2108.03576)，双粒子滤波，**唯一联合估计 meter** | 备选，不首选 |
| 拍号（分母） | 2024–2026 **没有**专用模型；工程靠 downbeat 间距 + tatum 比 | 自己用 beats 几何推断（10–20 行），别等模型 |

### 4.3 量化 / 记谱生成

| 方案 | 说明 | 结论 |
|---|---|---|
| 逐音取整（现用） | `round(start/grid)` | 退化版（σ→0、无先验）→ 同和弦不齐、切分不自然 |
| **Cemgil 贝叶斯量化**（CMJ 2000） | 对齐项 + 记谱复杂度先验 + tempo 平滑 | 可作为**和弦同步 Viterbi** 的代价设计蓝本 |
| **MIDI2ScoreTransformer**（Beyer & Dai, ISMIR 2024） | [repo](https://github.com/TimFelixBeyer/MIDI2ScoreTransformer)，P-MIDI→MusicXML；**时值用 1/24 网格**（98.6% 覆盖 vs 2 的幂 85.4%）；MUSTER ε_avg 11.30（MuseScore 基线 23.35） | ① **1/24 = LCM(8,3) 统一网格**思想可直接借；② 代码需 fork 版 music21 + MuseScore，重 |
| **DuET**（2026-10） | [arXiv 2610.21467](https://arxiv.org/abs/2610.21467)，note+frame 双编码、联合 beat/downbeat；ASAP staff 4.98%、Gangqinpu staff 2.80%、MUSTER 3.64% | **最该做的对照实验**（流行钢琴域最贴近） |
| 按拍切分 + tie | music21 `makeTies` 只在小节线切，不暴露拍点 | 自己写 `split_at_beats`（P0） |
| beaming | music21 导出时会自动 `makeBeams`（我们已有 46 组） | 不需要额外做；跨谱表连杠别碰 |

### 4.4 左右手 / 声部

| 方案 | 说明 | 结论 |
|---|---|---|
| DP / cluster_local（现用） | 时变音域先验 | 保留；94.1%（10/170） |
| **双手隐状态 Viterbi（新）** | 状态 `(pos_L, pos_R)`，88×88；发射 `λ·|pitch−pos|`；转移含惯性、大跳罚、交叉罚；硬约束单手跨度 ≤12 半音 | **推荐升级**（纯 numpy，<1 s，1–2 人日） |
| 单手跨度 veto（后处理） | 出标签后扫每个 onset，跨度 >12 且能翻转 | 半天，零风险，先做 |
| piano_svsep | [repo](https://github.com/CPJKU/piano_svsep)，MIT；93.02%（喂它） | 离线对照/可作 DP 一元项，不进主链 |
| DuET 的 staff 列 | `score.npz` 有 per-note staff | 盲测对照 |
| voice separation 经典 | Temperley 2001、Chew & Wu 2004、**Madsen & Widmer 2006** | 只借思想 |

### 4.5 端到端 / 评测 / 数据集

| 项 | 说明 | 结论 |
|---|---|---|
| piano-a2s（IJCAI 2024） | 5 小节 / 12 s 限制，作者自述「不可用于真实场景」 | ❌ |
| MuseScore Audio-to-Score（2026-08 beta） | 免费，MP3 ≤30 MB / ≈3 min，只支持独奏钢琴+木吉他，出 MSCZ | 竞品参考，不可集成 |
| **MUSTER**（[repo](https://github.com/TimFelixBeyer/amtevaluation.github.io)） | 6 项编辑距离，含 **hand error rate**；`pip install .`（C++ 需 MSVC） | 想用先试装；否则用 `score_diff.py` |
| **musicdiff**（PyPI） | 两份 MusicXML 的「可见记谱差异」（tie/beam/拼写都算） | A/B 神器 |
| **(n)ASAP**（[repo](https://github.com/CPJKU/asap-dataset)） | 235 谱 + 1067 演奏 + 逐音符对齐 + `robust_note_alignment`；**CC BY-NC-SA 4.0** | **主力评测集**（仅内部评测） |
| PianoCoRe（2026） | 25 万演奏 / 1591 谱逐音符对齐；CC BY-NC-SA | 扩充期用 |

---

## 5. 方案清单（按 ROI 排序）

> 收益/成本为估计值；"位置"指代码落点。

### P0 —— 半天内、无新依赖、低风险

| # | 方案 | 位置 | 预期 | 风险 |
|---|---|---|---|---|
| P0-1 | **逐拍 anchor warp**：`_warp_to_grid` 锚点从 `downbeats` 换成 `beats`（小节内每拍线性），`pipeline.py` 把 madmom 的 `beats` 一起传进来 | `notation.py:338`、`tempo.py:65`、`pipeline.py:47` | 消掉 ~0.5 拍 rubato 残差；小节内网格更贴合演奏 | 中：madmom beat 有 ±20 ms 抖动，需 `np.maximum.accumulate` + 中值平滑；6/8 时 `ql_per_beat` 依赖分母正确 |
| P0-2 | **标准弱起小节**：`Measure.paddingLeft = measure_ql − pickup_ql`，首小节 `number=0`，替掉「整体平移整小节」 | `notation.py:112-125`、`_assemble_score` | 不再多一整小节空谱；beaming/stem 正确 | 低：需实测 music21 是否写 `implicit="yes"` |
| P0-3 | **按拍切分 + tie**：遮住拍点的时值切成 tie 链（`Tie('continue')`） | `process()` 之后 | 「切分不像人写」直接改善；观感提升最大 | 低-中：音符数 +5~15%，需听测确认播放不变 |
| P0-4 | **修 `_chord_merge` 的 `max(dur)`**：cap 到「下一同谱表 onset」 | `notation.py:567` | 和弦不再盖住后续音；与 `_clip_offsets` 一致 | 低 |
| P0-5 | **单手跨度 veto**：同 onset 单手跨度 >12 半音且可翻转则翻转 | `_split_hands` 后 | 直接修 2–3 个重叠区错 | 低 |

### P1 —— 1–2 天，收益明确

| # | 方案 | 说明 | 预期 |
|---|---|---|---|
| P1-1 | **换 KeyOff 权重**（TransKun V2-NoExt 或 Edwards CC-BY Kong） | 一个 `--amt` 开关 + 适配层；Edwards 无踏板、CC BY 4.0 最干净 | 时值失真从 2× 降到可量化；`_clip_offsets` 可放宽 |
| P1-2 | **1/24 统一网格 + 逐拍 MDL 选细分** | 替 `_detect_subdiv`(2/4/8) + `_detect_tuplets` 硬窗口；天然覆盖 5/6/7 连音 | 稀疏 16/32 分不再靠阈值；七连音自动 |
| P1-3 | **双手隐状态 Viterbi** | 见 §4.4 | 手错 8→3~5（估计） |
| P1-4 | **评测基准**：`(n)ASAP` 抽样 30–50 首 + `score_diff.py` + Wilson CI | 把 n 从 172 提到 6000+ | 让所有改动可判定 |
| P1-5 | **外部对照**：MuScriptor / DuET 跑我们 4 首，对比 `score_diff` | 两者都需 HF 登录 + 接受 NC 许可（用户操作） | 回答「我们是否还有竞争力」 |

### P2 —— 结构级（先有评测再做）

| # | 方案 | 说明 | 成本 |
|---|---|---|---|
| P2-1 | **和弦同步 Viterbi 量化器** | 替 `_clip_offsets + _quantize + _tie_candidates`；代价 = 对齐项 + 复杂度先验（α/β/γ 可网格搜索） | 2–5 天 |
| P2-2 | **学习式 PM2S 作为可选后端** | DuET / MIDI2ScoreTransformer 以子进程接入（独立 conda env），失败回退启发式；权重 NC → 不随项目分发，只支持「用户自装」 | 2–3 天 |
| P2-3 | **参考谱对齐支路** | `parangonar`（Apache-2.0）把 AMT MIDI 对到用户提供的 MusicXML，直接抄 staff/拼写/时值；`--reference-score` 可选参数 | L1（只借手标签）1–2 天 |
| P2-4 | **多声部 / Voice** | 单手内两条独立声部拆 `Voice`；注意 music21 `PartStaff` 跨谱表支持不完整 | 2–3 天 |

### P3 —— 人工修正定位（性价比可能最高）

| # | 方案 | 说明 |
|---|---|---|
| P3-1 | **MusicXML 置信度着色** | `<note color="#FF0000">` 低置信音标红，MuseScore 直接渲染；把微调量从 O(n) 降到 O(错误数)。需要 AMT 暴露 frame/onset 概率 |
| P3-2 | **tap downbeat** | GUI 里跟着听点强拍，直接重切小节（修 madmom 的 downbeat 错） |
| P3-3 | **钢琴卷帘 + 频谱叠加** | 时间轴共用，点击音符跳转音频；比做全谱编辑器便宜 10 倍 |
| P3-4 | **MuseScore 侧批处理** | `-j job.json` 一次出 PDF/MIDI/分谱；`-M midi-import.xml` 给「只出 MIDI」分支兜底；`ms3` 做导入后质检 |

---

## 6. 推荐路线

### 阶段 0：先有度量（0.5–1 天）

1. 保留 `tools/score_diff.py`，把它接进 `pytest` / `make eval`：4 首现有曲子 + case01 双阶段（AMT / 记谱）。
2. 拉 `(n)ASAP` 子集（`robust_note_alignment==1`，2 谱表），写 30 首的评测脚本：per-note acc、per-piece macro、Wilson CI、hard subset（双手在 ±1 s 内都活跃）。
3. 验收：一条命令输出表格，改动前后可 diff。

### 阶段 1：外部对照 + 认知校准（1 天，需要用户配合）

4. MuScriptor（`uvx muscriptor transcribe x.wav --format sheets`）与 DuET（`duet input.mid`）跑 case01 + 另外 2 首；用 `score_diff` 对比。
5. 判定：
   - 若**明显优于**我们（记谱级 >5 pp）→ 走 P2-2/P2-1，把学习式或 DP 量化作为主干；
   - 若**持平/更差** → 说明启发式已在该数据上到顶，重点转向 P0/P1 + P3（人工修正定位）。

### 阶段 2：无依赖的写法修复（1–1.5 天）

6. P0-1（逐拍 warp）→ P0-2（弱起）→ P0-3（按拍切分）→ P0-4（和弦时值）→ P0-5（跨度 veto）。
7. 每步跑阶段 0 的评测 + 出 .musicxml 给用户肉眼比对（**不要只报百分比**）。

### 阶段 3：时值语义（1–2 天）

8. P1-1：加 `--amt {bytedance,transkun-noext,edwards}`；先在 case01/大切な約束 上比「时值误差中位」「时值精确率」「overfull」，再决定默认值。
9. 视结果放宽 `_clip_offsets`。

### 阶段 4：左右手升级（1–2 天）

10. P1-3 双手 Viterbi；用阶段 0 的 ASAP 基准 + CI 判定，而不是单曲百分比。

### 阶段 5：只在阶段 1 判定「学习式更强」时才做

11. P2-2 学习式 PM2S 后端（子进程 + 回退）或 P2-1 自研 Viterbi 量化器。

> 提醒：P3 与上面并行不冲突，且对「降低人工微调量」的边际收益可能最大，建议在阶段 2 之后穿插做 P3-1（着色，半天）。

---

## 7. 不要再做的事（含新证据）

| 项 | 结论 | 证据 |
|---|---|---|
| 踏板画线（CC64） | 不做 | 跨域 pedal on+off F1：MAESTRO 0.84 → MAPS 0.51（TransKun model card）；参考谱是「每小节一踏板」的排版约定，与 CC64 语义不同 |
| 滚奏/琶音标记 | 不做 | Rubato 附录：折叠滚奏仅值 2.2 个 F1 点，且 MIDI 层信息已丢 |
| 全局谱聚类分手 | 不做 | 58%（已证伪）；关键是时变先验 |
| 再引 `torch_geometric` 系 GNN | 不做 | piano_svsep 喂我们最佳输入 93.02% < 95.35% |
| 换 hFT / Aria 系 | 不做 | 权重 NC + KeyOff offset 更差 |
| `midi2ly` / MuseScore MIDI 导入当主路 | 不做 | LilyPond 官方自述量化差；MuseScore 导入器 ε_onset 47.9 vs 我们的 0 |
| partitura 当导出层 | 不做 | 多声部/跨谱表导出坏（已实测） |

---

## 8. 评测方法（可落地）

**A. 参考无关（每次改动都跑，回归哨兵）**
`overfull=0`、隐形休止=0、音符总数（P0-3 会 +5~15%）、tie/小节、连音数、beam 组数、空小节占比。

**B. 参考相关（case01 双阶段 + ASAP 子集）**
- 逐阶段：`reference.mid ↔ AMT.MIDI`（AMT 误差）、`reference.musicxml ↔ out.musicxml`（最终误差）。
- 指标：匹配/漏/多、onset 中位误差、时值精确率、手一致率、逐小节错误定位。
- 统计：Wilson CI；曲目级 cluster bootstrap；A/B 用「同小节并排 PNG + musicdiff 文本 diff」，不用裸百分比。

**C. 人耳 A/B（可选）**
用同一 soundfont 渲染「预测谱」与「参考谱 MIDI」，响度对齐后盲听；控制音色差异只测音符/时值。

---

## 9. License 风险表

| 组件 | 代码 | 权重 | 影响 |
|---|---|---|---|
| ByteDance 推理包 | MIT（2026-11 才加 LICENSE） | **CC BY 4.0**（Zenodo 4034264） | 最干净；但上游训练仓库无 license，别分发训练代码 |
| madmom-infer | — | CC BY-NC-SA | **非商用**隐患（已存在） |
| BeatThis | MIT | MIT | 可分发；精度需 A/B |
| hFT / Aria-AMT / MuScriptor / DuET / NeuTraNote 系 | 部分 MIT/Apache | **NC**（多数） | 只能自用/评测，不得随项目分发 |
| (n)ASAP / PianoCoRe | — | CC BY-NC-SA | 仅内部评测 |
| MuseScore / LilyPond | GPL | — | 独立进程调用安全；链接/分发需 GPL |

---

## 10. 参考链接（精选）

**AMT**
- Kong et al. 2021 权重：https://zenodo.org/records/4034264 ｜ 推理包：https://github.com/qiuqiangkong/piano_transcription_inference
- Edwards et al. 2024（增强重训 Kong，CC BY 4.0）：https://zenodo.org/records/10610212 ｜ 论文：https://arxiv.org/abs/2402.01424
- TransKun：https://github.com/Yujia-Yan/Transkun
- Rubato（NeurIPS 2026）：https://arxiv.org/abs/2605.24291
- MuScriptor：https://github.com/muscriptor/muscriptor
- Aria-AMT：https://github.com/EleutherAI/aria-amt
- hFT-Transformer：https://github.com/sony/hFT-Transformer

**记谱 / PM2S**
- Beyer & Dai 2024：https://arxiv.org/abs/2410.00210 ｜ 代码：https://github.com/TimFelixBeyer/MIDI2ScoreTransformer
- DuET 2026：https://arxiv.org/abs/2610.21467
- Cemgil et al. 2000 量化：https://doi.org/10.1162/014892600559218
- Beat-based rhythm quantization 2025：https://arxiv.org/abs/2508.19262
- music21 makeNotation 源码：https://music21.org/music21docs/_modules/music21/stream/makeNotation.html

**节拍**
- BeatThis：https://github.com/CPJKU/beat_this ｜ https://arxiv.org/abs/2407.21658
- Explore This!（2026）：https://arxiv.org/abs/2610.14817
- BeatNet：https://arxiv.org/abs/2108.03576

**分手 / 声部**
- piano_svsep：https://github.com/CPJKU/piano_svsep ｜ https://arxiv.org/abs/2407.21030
- EngravingGNN（2025）：https://arxiv.org/abs/2509.19412
- Madsen & Widmer 2006：https://ofai.at/~soren.madsen/pub/ismir06.pdf

**对齐 / 评测 / 数据**
- parangonar：https://github.com/sildater/parangonar（Apache-2.0）
- MUSTER：https://github.com/TimFelixBeyer/amtevaluation.github.io
- musicdiff：https://pypi.org/project/musicdiff/
- (n)ASAP：https://github.com/CPJKU/asap-dataset ｜ https://transactions.ismir.net/articles/10.5334/tismir.149
- PianoCoRe：https://zenodo.org/records/19186016

**竞品**
- MuseScore Audio-to-Score（2026-08）：https://www.mu.se/posts/musescore-audio-score-features
- Klangio API：https://klang.io/api

---

## 11. 追加（2026-11-29）：ASAP 真实出版谱基准已接通

参考谱由人工扒写时，「与它一致」不等于「对」。所以又接了一套**带真实出版谱**的公开数据：`(n)ASAP`（CC BY-NC-SA 4.0，仅内部评测）。仓库 333 MB，含 242 个 `xml_score.musicxml`（真实出版谱）、1068 个量化 `midi_score.mid`、1068 个演奏 MIDI、1063 份逐音符对齐（`note_alignment.tsv`）；音频走 MAESTRO 单独下载，**评记谱层不需要音频**。

工具：`tools/asap_eval.py`（本次新增）。做法：把每个作品的 `midi_score.mid` 当作「已知量化 MIDI」，只从参考谱取**拍号 / 调号 / 弱起长度**（meter 信息，不含音符），跑我们的 `midi_to_musicxml`，再与 `xml_score.musicxml` 对比。

```bash
git clone --depth 1 https://github.com/CPJKU/asap-dataset.git D:\python_file\asap-dataset
python tools/asap_eval.py --asap D:\python_file\asap-dataset --limit 45 --out review/asap
```

**首轮结果（45 首 Bach，含 WTC 前奏曲/赋格）：**

| 指标 | 值 |
|---|---|
| 音高+onset 召回 / 精确 | **88.7% / 91.9%** |
| 时值精确 | **81.1%** |
| 谱表（左右手）一致 | **92.7%** |
| overfull 小节 | **0** |
| 排除 | 变拍号作品（引擎目前单拍号） |

注意这批是**复调古典**（每谱表多声部、密集十六分、频繁跨声部），比 pop 翻奏难得多；数字不能直接和 case01 比。

**基准立刻抓到两个 bug（已修）：**

1. **`notation.py` 小节长度算错**：`measure_sec = numerator * beat_len` 只在分母为 4 时成立。2/2 拍小节被算成一半、6/8 被算成两倍、12/16 被算成四倍——整首谱经 `_warp_to_grid` 后压缩/拉伸。修复：`measure_ql = numerator * 4/denominator`，`measure_sec = measure_ql * beat_len`。**修前 45 首聚合召回 58.5%，修后 88.7%**；pop 曲目全是 /4 所以一直没暴露。case01 回归验证：重跑输出与已提交文件 174/174 完全一致（分母 4 时该式恒等）。
2. **`tools/score_diff.py` 全局对齐符号反了**：`votes` 记录的是 `est - ref`（估计超前多少），却直接拿来当平移量，等于把误差加倍。修复后弱起作品（如 BWV 856，3/8 起拍 0.5 拍）召回从 16% → 96%。

**已知仍不支持的**：变拍号作品（ASAP 里 BWV 880 等）；跨谱表声部；多声部同谱表（复调 fugue 的中间声部）。这三项是下一步「按拍切分 + Voice」要解决的。

---

## 附：本次新增/变更

- 新增 `tools/score_diff.py`：逐阶段谱面对比（秒级归一、自动偏移、逐小节定位、记谱统计）。
- 新增 `tools/asap_eval.py`：接 (n)ASAP 真实出版谱的记谱层基准。
- 新增 `tools/make_review_clips.py`：为每个争议点切音频，人工裁定参考谱/输出谁对。
- 修复 `notation.py` 非 /4 拍号的小节长度计算（2/2、6/8、12/16）。
- 修复 `tools/score_diff.py` 全局对齐的符号错误。
- 其余源码未改。
