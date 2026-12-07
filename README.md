# Audio2Score

> 把一段钢琴音频，自动变成一份**规范的双谱表乐谱（MusicXML）**——识音符、定节拍、分左右手、量化、加记号，一气呵成，最后在 MuseScore 里做少量人工微调即可。

<p align="center">
  <img src="README.assets/icon-256.png" alt="Audio2Score" width="128">
</p>

Audio2Score 面向「想把手上的钢琴录音 / 演奏音频变成可编辑乐谱」的人：翻奏、扒谱、视奏、教学、二次创作，都能省下最枯燥的记谱工作。

---

## ✨ 特色

### 🎹 高精度音符识别
基于 ByteDance High-Resolution Piano Transcription（AMT），实测 note-F1 ≈ 0.97。和弦、快速跑动、踏板都能识别成 MIDI（含踏板 CC64）。

### 🕐 可靠的节拍 / 拍号检测
用 madmom 检测下拍、拍号和速度，**自动纠正倍速误判**（例如一段 79 bpm 的曲子被 AMT 误判成 158）。长曲的 tempo 漂移用下拍线性拟合消除，不会再出现「越往后小节线越歪」的累积误差。

### 🤲 左右手自动分离（时变音域）
不是简单按一个固定音高切一刀。算法按乐句**动态估计左右手各自的音域**，和弦感知、单调分割，实测正确率 94%+。交叉音区（旋律下探、低音上浮）也基本能分对。提供 DP 和局部聚类两种方法。

### 📝 规范记谱
- **量化到 16 / 32 分音符**，自动识别**三连音 / 五连音 / 六连音**；
- **跨小节长音**自动切成 tie；**弱起（anacrusis）**正确归入前置小节；
- **复合拍**（6/8、9/8、12/8…）支持分母 8/16；
- **调性感知拼写**：感知局部转调，异名同音自动优化（如降号调里不会冒出 F♯/A♯）；
- **符杠规范分组**：4/4 的八分音符按半小节 4+4 连杠，符合通行刻谱习惯；
- **琶音（滚奏和弦）自动识别**：把 AMT 输出的快速滚奏折成「和弦 + 波浪线」，而不是一串别扭的 16 分音符。

### 🏷️ 可选记谱标记（按需开关）
| 标记 | 作用 | 默认 |
|---|---|---|
| 跳音点（staccato） | 发声明显短于记谱时值的音 | 开 |
| 圆滑线（slur） | 连成乐句弧线 | 开 |
| 琶音（arpeggio） | 滚奏和弦折成「和弦 + 波浪线」 | 开 |
| 重音（accent） | 小节内力度峰值 | 关 |
| 力度记号 p/mp/mf/f | 按段落平均力度 | 关 |
| 8va / 8vb | 持续偏高 / 偏低的段落 | 关 |
| 谱号变化 | 左手走高 / 右手走低时换谱号 | 关 |
| 　八度谱号（8va/8vb/15ma/15mb 谱号） | 持续过高 / 过低的段落用八度谱号（音符不动，由谱号上的 8/15 标记移调）｜需先开「谱号变化」 | 关 |

### 🖥️ 实时调参的图形界面
Godot 4 前端 + 本地后端：拖入音频 → 转谱 → 乐谱预览（MuseScore 渲染 PNG）。转谱完成后**改参数 1 秒内重新记谱并刷新预览**，不用重新识别音频。支持翻页 / 缩放 / 三种显示模式，一键在 MuseScore 中打开做最终微调。

### 🎼 与 MuseScore 无缝衔接
输出标准 MusicXML，可直接导入 MuseScore 4 编辑、排版、导出 PDF / 音频。整个流程是「自动转谱 + 人工微调」，而不是「自动转谱 + 重头改」。

---

## 🚀 快速开始

### 方式一：图形界面（推荐）

双击根目录的 `run_godot_gui.bat`（首次需把 `run_gui_example.bat` 里的 `GODOT=` 改成你的 Godot 4.7 路径）。

![Godot GUI](README.assets/Snipaste_2026-11-28_22-27-23.png)

后端会自动拉起，无需手动开。流程：**选音频 → 点「开始转谱」→ 看预览、按需调参 → 满意后「保存为最终乐谱」**。

### 方式二：命令行

```bash
# 最简：音频 → MIDI + MusicXML（双谱表）
python -m audio2score input.wav -o out_dir

# 只要 MIDI
python -m audio2score input.wav -o out_dir --midi-only

# 手动指定拍号 / 调号 / 强制 CPU
python -m audio2score input.wav -o out_dir --time-sig 3/4 --key 2 --cpu

# 不写跳音点 / 圆滑线 / 琶音
python -m audio2score input.wav -o out_dir --no-staccato --no-slurs --no-arpeggio

# 打开其它可选标记（重音 / 力度 / 8va / 谱号变化）
python -m audio2score input.wav -o out_dir --accents --dynamics --ottava --clef-changes

# 八音盒模式（谱峰跟踪 AMT → 只出 MIDI，见下方「八音盒模式」）
python -m audio2score musicbox.wav -o out_dir --music-box
```

输出会与音频放在同一目录：`<音频名>.mid` 和 `<音频名>.musicxml`（八音盒模式只出 `.mid`）。

---

## 📖 命令行选项

| 选项 | 说明 |
|---|---|
| `-o DIR` | 输出目录（默认与音频同目录） |
| `--midi-only` | 只输出 MIDI |
| `--musicxml-only` | 只输出 MusicXML |
| `--time-sig N/D` | 手动指定拍号（如 `3/4`、`6/8`），否则自动检测 |
| `--key K` | 手动指定调号（如 `2`=两个升号、`-3`、或 `D`、`bm`），否则自动估计 |
| `--hand-split N` | 左右手初始分界音（MIDI 音高，默认 60=C4；仅 dp 方法作先验） |
| `--hand-split-method dp\|cluster` | 左右手分割：`dp`=时变音域（默认），`cluster`=局部 k-means |
| `--cluster-window N` | cluster 方法参考前后多少小节（默认 4） |
| `--downbeat-method madmom\|beatthis` | 节拍/下拍跟踪器（默认 madmom；beatthis 为 MIT 许可备选） |
| `--no-staccato` / `--no-slurs` / `--no-arpeggio` | 关掉跳音点 / 圆滑线 / 琶音 |
| `--accents` / `--dynamics` / `--ottava` / `--clef-changes` | 打开重音 / 力度 / 8va / 谱号变化 |
| `--octave-clef` | 八度谱号（8va/8vb/15ma/15mb，需配合 `--clef-changes`） |
| `--music-box` | 八音盒模式：谱峰跟踪 AMT → 只出 MIDI（GM 10），导入 FairyMusicBox（见下方「八音盒模式」） |
| `--cpu` | 强制 CPU 推理（默认有 CUDA 就用 GPU） |

---

## 🎵 八音盒模式

`--music-box` 是为**八音盒 / 钟琴 / 钢片琴（celesta / glockenspiel）这类纯音复音乐器**准备的专用转录通道，**不适用于钢琴**。它**只输出 MIDI**（不生成 MusicXML、不做 MuseScore 预览），因为八音盒的最终产物是 MIDI——导入 **FairyMusicBox** 这类八音盒编曲软件里预览、打孔、精修。

原理：八音盒的梳齿是近乎**正弦的纯音**（几乎没有谐波串），而钢琴 AMT 假设「基频 + 一串谐波」，对纯音不匹配——所以「滤波后再喂钢琴模型」效果很差。八音盒模式改用**谱峰跟踪（partial tracking）**：每个纯音在频谱上是一个孤立峰，复音就是几个峰，直接「找谱峰 → 跟踪 onset/offset → 量化」即得音符，无需谐波模板。

针对八音盒的特有后处理：

- **去共振假峰**：一个音敲响会引发邻近梳齿共振，产生低幅度、短时值的假峰，用「幅度阈值 + 最短时值（约 60 ms）+ 同发共振门限（`res_win` 窗口内、比同发音低 `res_db` 即删）+ 八度泛音门限（同刻恰高 1/2 个八度且低 6 dB 的 2f/4f 泛音即删）」多层过滤；
- **去长衰减尾音**：峰的消失 ≠ 音符结束，offset 用能量阈值判定，尾音不会被记成超长时值；
- **音高漂移**：高音梳齿普遍偏 sharp，量化时按 ±50 cents 容差（每个音取频率中位数再取整），不硬按 12-EDO 严格量化；
- **软量化 + 适配机芯（白名单）**：30 音机芯是**离散白名单**，不是连续音域——`C3,D3,G3,A3,B3,C4,D4`，中间一段 **E4–C6 完整半音阶**（含全部黑键，标准 C 记名、黑键记升号），再加 `D6,E6`，共 30 音；音域外（低于 C3、高于 E6）和机芯上没有的音（如 C#3、F6）都是删除对象。所以：① **删除**不在白名单里的音（一律删，不做吸附/折回）；② 把起止时刻**软量化**到 16 分网格——**只吸附已经离网格线很近的音，琶音/自由节奏保留原时值**（否则硬量化会把琶音掰到错误位置）；③ 合并过近的同音连击，且**重击音的 onset 锚在包络谷底**（真正敲击点），避免同音重击被记晚。音高**不做移调**，按转录原样保留。MIDI 的 **key signature 写成 C 大调（0 升降号）**（机芯按 C 调标注，黑键记升号）。

用法：

```bash
# 30 音机芯（C3~E6，中段 E4~C6 半音阶）—— 默认：量化 + 删白名单外音 + 合并连音，只出 MIDI
python -m audio2score musicbox.wav -o out_dir --music-box
```

输出 `<音频名>.mid`（GM 音色 10 = Music Box，单轨，软量化网格，key signature = C 大调）+ **`<音频名>_timesig.txt`**（写有自动检测出的拍号和速度，供你在 FairyMusicBox 里手动填写）。**不生成 `.musicxml`**。

> 注意：`--music-box` 会忽略 `--hand-split`、`--key`、`--time-sig` 及各种钢琴记谱标记；它也不需要下载钢琴模型权重（不加载 ByteDance 模型）。

---

## 🛠️ 环境安装

> ⚠️ 本项目**故意不提供 `requirements.txt`**：torch 的 CUDA 本地版本标识（`torch==2.8.0+cu126`）会导致 PyCharm 的依赖分析卡死，安装说明统一写在这里。

### 1. conda 环境（Python 3.11）

```bash
conda create -n audio2score python=3.11 -y
conda activate audio2score
```

### 2. PyTorch（GPU / CUDA 12.6）

```bash
pip install torch==2.8.0 torchvision==0.23.0 --index-url https://download.pytorch.org/whl/cu126
```

> 需 NVIDIA 驱动 ≥ 560。纯推理**无需**另装 CUDA Toolkit——wheel 自带 runtime。

### 3. 音频 / MIDI / 乐谱库

```bash
pip install librosa pretty_midi music21 madmom-infer
pip install beat-this        # 可选：神经节拍跟踪（--downbeat-method beatthis）
pip install websockets Pillow  # 仅 Godot GUI 需要
```

> ⚠️ `beat-this` 依赖 `torchaudio`，PyPI 直装会**把 CUDA torch 换成 CPU 版**。装完 beat-this 后务必重装 CUDA 栈：
> ```bash
> pip install torch==2.8.0 torchvision==0.23.0 torchaudio==2.8.0 --index-url https://download.pytorch.org/whl/cu126
> ```
> 默认仍用 `madmom-infer`（下拍/拍号更准），beat-this 仅作 MIT 许可下的备选。

### 4. 钢琴转录模型（ByteDance）

```bash
pip install piano_transcription_inference
```

模型权重（~172 MB）需手动下载到：

```
%USERPROFILE%\piano_transcription_inference_data\note_F1=0.9677_pedal_F1=0.9186.pth
```

下载地址（Zenodo，DOI `10.5281/zenodo.4034264`）：

```
https://zenodo.org/records/4034264/files/CRNN_note_F1%3D0.9677_pedal_F1%3D0.9186.pth?download=1
```

> 完整文件 171,966,578 字节（≈164 MiB）。权重 License：CC BY 4.0（© Qiuqiang Kong et al.）。

### 5. 验证

```bash
python -c "import torch; print(torch.__version__, torch.cuda.is_available(), torch.cuda.get_device_name(0))"
```

预期输出含 `True` 与你的 GPU 型号。

---

## 🐍 Python API

```python
from audio2score.pipeline import transcribe_to_score

res = transcribe_to_score("input.wav", "output_dir")
# {'tempo': 150.0, 'midi': 'output_dir/input.mid', 'musicxml': 'output_dir/input.musicxml'}
```

更细的记谱层控制见 `audio2score.notation.midi_to_musicxml`（MIDI → MusicXML，可单独调拍号 / 左右手 / 各种标记）。

---

## 📁 目录结构

```
audio2score/
  audio.py       # 音频加载 / 重采样
  transcribe.py  # ByteDance AMT：音频 → MIDI
  musicbox.py    # 八音盒 AMT：谱峰跟踪（纯音复音乐器）
  tempo.py       # 速度 / 拍号 / 下拍检测
  notation.py    # MIDI → MusicXML（量化 / 左右手 / 调号 / 拼写 / 连音 / tie / 琶音 / 记号）
  pipeline.py    # 串联：音频 → MIDI → MusicXML
  cli.py         # 命令行入口（python -m audio2score）
godot_gui/       # Godot 4 前端 GUI（推荐入口）
run_godot_gui.bat / run_gui_example.bat  # GUI 启动脚本
```

---

## 📄 License

- 项目自有代码：Apache 2.0
- AMT 模型权重：CC BY 4.0（© Qiuqiang Kong et al.，Zenodo DOI `10.5281/zenodo.4034264`）
