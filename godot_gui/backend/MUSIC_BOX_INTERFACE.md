# 八音盒模式 —— 后端接口说明

> 面向：负责 `godot_gui/backend/main.py` 的后端模型。
> 前端已经改好：开关、参数锁定、配置持久化、`music_box` 字段都已在 `scripts/app.gd` 中实现。

## 1. 一句话

`music_box=true` 时，后端走**完全独立的八音盒编配/记谱流程**，不再使用钢琴记谱的那套参数；
`music_box=false`（或缺省）时，现有钢琴流程必须**一行不变**地工作。

## 2. 前端已经做了什么

开关位置：左栏「② 转谱参数」最上面，「八音盒模式」。

开启后：

- 拍号、调号、左右手、分界音、聚类窗口、跳音、圆滑线、琶音、重音、力度、8va、谱号变化、八度谱号全部置灰；
- 「高级参数」「记谱标记」两个折叠组的标题也置灰，不能展开；
- 参数值**不会被清空**：关掉八音盒模式后，原来的选择原样恢复；
- 参数值仍会随命令发给后端（因为控件只是禁用，不是删除），**后端必须忽略它们**；
- 模式会记到 `user://config.cfg` 的 `[a2s] music_box`，默认 `false`；
- 已有转谱结果时，切换开关会触发自动预览（`renotate`，约 1~2 秒，不重跑 AMT；
  前提是「改参数后自动刷新预览」开着）。

## 3. 协议字段

在 `transcribe` 和 `renotate` 的 `args` 里新增：

| 字段 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `music_box` | bool | 否 | `false` | `true` = 八音盒模式；`false`/缺省 = 现有钢琴流程 |

前端**每次**都会带这个字段（开/关都带），不要依赖缺省值判断。

示例（八音盒模式下的重新记谱）：

```json
{"type":"command","id":3,"cmd":"renotate","args":{
  "midi":"C:/music/song.mid",
  "audio":"C:/music/song.wav",
  "save":false,
  "music_box":true,
  "time_sig":"3/4",
  "key_spec":"2",
  "hand_split_method":"dp",
  "hand_split":60,
  "cluster_window":4.0,
  "staccato":false,
  "slurs":false,
  "arpeggio":false,
  "accents":false,
  "dynamics":false,
  "ottava":false,
  "clef_changes":false,
  "octave_clef":false
}}
```

注意：上面 `time_sig` / `key_spec` / `hand_split` / `staccato` … 虽然还在 JSON 里，
**在 `music_box=true` 时必须全部忽略**。它们只是 UI 上被禁用的旧值。

## 4. 后端必须改的地方

### 4.1 `Session.parse_params()`

把布尔值规整后放进返回字典：

```python
return {
    # ...现有字段...
    "music_box": _bool(args.get("music_box"), False),
}
```

### 4.2 `transcribe`

```python
params = self.parse_params(args)
...
if params["music_box"]:
    # 独立的八音盒编配 → MusicXML
    await asyncio.to_thread(build_music_box_score, midi_path, xml_path, ...)
else:
    await asyncio.to_thread(build_score, midi_path, xml_path, ...)
```

要求：

- `music_box=true` 时，`build_score()` 的 `staccato/slurs/arpeggio/accents/dynamics/ottava/clef_changes/octave_clef/hand_split*/time_sig/key_spec/cluster_window` **一个都不要传**；
- 仍按现有阶段推进度：AMT → 节拍 → 八音盒编配 → MuseScore 预览；
- 日志里打印模式，例如 `参数={..., 'music_box': True}`，方便排查。

### 4.3 `renotate`

要求：

- 从 `_scores[score_key(midi)]` 复用缓存 MIDI / tempo / downbeats / beats，**不重跑 AMT**；
- 切到八音盒模式后的自动预览必须能在 1~2 秒内出图（与现有调参预览同量级）；
- `save=false` 写预览文件，`save=true` 写最终乐谱；文件名/路径契约见第 6 节；
- 缓存里没有节拍时，仍按现有逻辑用 `audio` 补算（可接受 ~8 秒），但不要重跑钢琴 AMT。

### 4.4 建议的拆分

在 `backend/main.py` 里新增一个独立函数（名字自定），不要让八音盒逻辑散进 `build_score`：

```python
def build_music_box_score(midi_path, out_xml, *, tempo, downbeats, beats_per_bar, beats=None) -> str:
    ...
```

它可以从 `audio2score/notation.py` 复用**与钢琴无关的底层步骤**（pretty_midi 读音符、量化、tie、MusicXML 写出），
但不要复用钢琴专属的左右手/谱号/记号开关。



## 6. 文件 / 返回 / 错误契约（不变）

- `transcribe` / `renotate` 仍返回 `a2s_done` / `a2s_notation_done`，字段不变：
  `tempo`、`midi`、`musicxml`、`pngs`、`elapsed`、`meta`（`renotate` 另有 `saved`）。
- 路径契约保持现状：
  - `save=false` → `<stem>.preview.musicxml`
  - `save=true` → `<stem>.musicxml`
  - 预览图 → `<stem>_preview-N.png`
- 如果后端想用模式专属的中间文件，可以，但**返回给前端的 `musicxml` / `pngs` 必须是最终可打开的文件**。
- 出错仍走 `a2s_error`，命令结束仍回 `ack`；前端会显示 `a2s_error` 的 message。
- `meta` 可以增加字段（前端忽略未知字段），但不要删现有字段。

