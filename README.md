# Audio2Score

音频 → 钢琴双谱表乐谱（MusicXML）。目标：把钢琴音乐（独奏或带伴奏）自动转成规范钢琴谱。

![Audio2Score 图标](README.assets/icon-256.png)

## 架构（路线 B，双入口）

```
带伴奏音频 ──► UVR htdemucs_6s 分轨 ──► 钢琴轨 ─┐
独奏钢琴 ─────────────────────────────────────┴─► ByteDance AMT ──► MIDI
                                                        │
      MusicXML ◄── 量化 / 分左右手 / 调号 / 踏板记号 ◄──────┘
        │
        ▼
MuseScore 人工微调
```

## 环境安装

> ⚠️ 本项目**故意不提供 `requirements.txt`**：torch 的 CUDA 本地版本标识（`torch==2.8.0+cu126`）会导致 PyCharm 的依赖分析卡死。

### 1. conda 环境（Python 3.11）

```bash
conda create -n audio2score python=3.11 -y
conda activate audio2score
```

> 用 3.11 已验证；3.12 也可用（torch 2.8 有 cp312 wheel，`piano_transcription_inference` 无 3.12 移除模块）。本项目并未使用 `basic-pitch`。

### 2. PyTorch（GPU / CUDA 12.6）

```bash
pip install torch==2.8.0 torchvision==0.23.0 --index-url https://download.pytorch.org/whl/cu126
```

> 需 NVIDIA 驱动 ≥ 560（支持 CUDA 12.6 运行时）。纯推理**无需**另装 CUDA Toolkit——wheel 自带 runtime。

### 3. 音频 / MIDI / 乐谱库

```bash
pip install librosa                  # 自动带 scipy / numba / soundfile
pip install pretty_midi
pip install music21
pip install madmom-infer               # 下拍检测（纯 numpy 的 madmom 重写，无编译）
pip install beat-this                  # 可选：CPJKU 神经节拍/下拍跟踪（--downbeat-method beatthis）
pip install websockets                 # Godot GUI 后端（WebSocket 通信，仅用 GUI 时）
pip install Pillow                     # Godot GUI 预览图缩放（可选）
```

> ⚠️ `beat-this` 依赖 `torchaudio`，用 PyPI 直接装会**把 CUDA torch 换成 CPU 版**。若已装好 CUDA torch，装 beat-this 后务必重装 CUDA 栈：
> ```bash
> pip install torch==2.8.0 torchvision==0.23.0 torchaudio==2.8.0 --index-url https://download.pytorch.org/whl/cu126
> ```
> 本项目默认仍用 `madmom-infer`（下拍/拍号更准），beat-this 仅作 MIT 许可下的备选。

### 4. 钢琴转录模型（ByteDance）

```bash
pip install piano_transcription_inference
```

#### 4.1 下载模型权重（~172 MB）

包首次运行会用 `wget` 下载，但 **Windows 下 `wget` 不可用**，会静默失败，因此需手动下载到：

```
%USERPROFILE%\piano_transcription_inference_data\note_F1=0.9677_pedal_F1=0.9186.pth
```

下载地址（Zenodo，DOI `10.5281/zenodo.4034264`）：

```
https://zenodo.org/records/4034264/files/CRNN_note_F1%3D0.9677_pedal_F1%3D0.9186.pth?download=1
```

- 完整文件 **171,966,578 字节**（≈164 MiB；代码要求 >160 MB 才判定完整）。
- **权重 License：CC BY 4.0**（© Qiuqiang Kong et al.）。可随项目再分发，但须署名并附 license 链接；项目自有代码为 Apache 2.0，二者不冲突。

#### 4.2 验证

```bash
python -c "import torch; print(torch.__version__, torch.cuda.is_available(), torch.cuda.get_device_name(0))"
```

预期输出含 `True` 与 `NVIDIA GeForce RTX 4060`。

## 模型信息

| 项 | 值 |
|---|---|
| 模型 | ByteDance High-Resolution Piano Transcription（`Note_pedal` 版） |
| 输入 | 16 kHz 单声道 |
| 输出 | MIDI（含踏板 CC64 事件） |
| 音域 | 88 键（A0=21 ~ C8=108） |
| 帧率 | 100 fps |
| 显存占用 | 峰值 ~357 MB（8GB 显存富余） |
| 权重 License | CC BY 4.0（© Qiuqiang Kong et al.，Zenodo DOI `10.5281/zenodo.4034264`） |

## 使用

### 命令行

```bash
# 音频 → MIDI + MusicXML（双谱表）
python -m audio2score input.wav -o out_dir

# 只要 MIDI
python -m audio2score input.wav -o out_dir --midi-only

# 手动指定拍号 / 调号 / 强制 CPU
python -m audio2score input.wav -o out_dir --time-sig 3/4 --key 2 --cpu

# 左右手分割方式（默认 dp=时变音域；cluster=局部 k-means 聚类）
python -m audio2score input.wav -o out_dir --hand-split-method cluster --cluster-window 4

# 左右手初始分界音（默认 60=C4；仅 dp 方法用，作初始先验）
python -m audio2score input.wav -o out_dir --hand-split 60

# 下拍跟踪器（默认 madmom；beatthis 为 MIT 许可备选，但下拍/拍号精度略低）
python -m audio2score input.wav -o out_dir --downbeat-method beatthis

# 不写可选记谱标记（默认都会写：跳音点、乐句圆滑线）
python -m audio2score input.wav -o out_dir --no-staccato --no-slurs

# 再打开其余可选标记（默认关，不是每首曲子都合适）
python -m audio2score input.wav -o out_dir --accents --dynamics --ottava --clef-changes
```

> 可选标记：**跳音**（发声早于下一个音）、**圆滑线**（不断开的乐句）、**重音**（小节内力度峰值）、
> **力度记号** p/mp/mf/f（段落平均）、**8va/8vb**（持续偏高/偏低）、**谱号变化**（左手走高或右手走低）。
> GUI 的「记谱标记（可选）」卡片里也是这六个开关。

> 记谱已支持：四分三连音 / 五连音 / 六连音（自动检测，含八分三连音）；跨小节长音自动切成 tie；复合拍（6/8 等）自动识别分母（保守启发式，`--time-sig` 仍可手动覆盖）；调性拼写（变调 / 借调感知）；量化支持到 32 分音符；**跳音点（staccato）与圆滑线（slur）**（可选，GUI 里也有开关）。

### GUI（Godot，推荐）

双击 `run_godot_gui.bat`（通用示例见 `run_gui_example.bat`，把 `GODOT=` 改成你的 Godot 4.7 路径）。

> 后端（audio2score 转谱引擎）由 Godot 前端自动拉起，无需手动开。功能：选音频 → 转谱 → 乐谱预览（MuseScore 渲染 PNG）、实时调参预览（改参数 1 秒级重记谱）、翻页 / 缩放 / 三种显示模式、打开 MuseScore。

![Godot GUI](README.assets/Snipaste_2026-11-28_22-27-23.png)

### Python API

```python
from audio2score.pipeline import transcribe_to_score

res = transcribe_to_score("input.wav", "output_dir")
# {'tempo': 150.0, 'midi': 'output_dir/input.mid', 'musicxml': 'output_dir/input.musicxml'}
```

## 目录结构

```
audio2score/
  audio.py       # 音频加载/重采样
  transcribe.py  # ByteDance AMT：音频 → MIDI
  tempo.py       # 速度/拍号/下拍检测
  notation.py    # MIDI → MusicXML（量化/左右手分割/调号/拼写/连音/tie）
  pipeline.py    # 串联：音频 → MIDI → MusicXML
  cli.py         # 命令行入口（python -m audio2score）
godot_gui/       # Godot 4 前端 GUI（推荐，见「使用」）
run_gui_example.bat  # Godot GUI 启动示例（通用，GODOT 路径留空）
README.md        # 说明
```
