# Audio2Score — Godot 4 前端 + Python 后端

把钢琴音频转成**钢琴双谱表 MusicXML**：前端选音频 / 调参数 / 看乐谱预览，后端跑
ByteDance AMT（音频→MIDI）+ music21（记谱），再用 MuseScore 把 MusicXML 渲染成 PNG
给前端预览（Godot 运行时不能加载 SVG，只能显示位图）。

双击仓库根目录的 `run_godot_gui.bat` 启动；后端由 `BackendLauncher` 按
`project.godot` 的 `[backend]` 段自动拉起（`python` 指向 audio2score conda 环境），
不需要另开终端。

窗口**默认最大化**，界面缩放默认 **100%**（左下角可改，档位会记住）。

## 界面布局

```
┌───────────────────────────────────────────────────────────────┐
│ ① 选择音频            │ ┌ 乐谱预览  ♩=150 · 3/4 · 调号 2♯ · 24 小节 ┐ │
│ ② 转谱参数            │ │ ‹上一页 第1/3页 下一页 显示[□][□][□] │ │
│ 开始转谱 / 应用参数    │ │ [第1页][第2页][第3页]…（滚动即连续） │ │
│                      │ └──────────────────────────────────────┘ │
│ ● 已连接后端  100% ▾  │                                        │
└──────────────────────┴────────────────────────────────────────┘
```

## 用法（界面就是按这个顺序排的）

1. **① 选择音频**：把 wav / mp3 / flac / m4a / ogg 拖进窗口（拖到哪都行），或点
   「选择文件…」。输出固定写在音频同目录。
2. **② 转谱参数**：
   - 八音盒模式：开启后走独立的八音盒编配流程，本卡其它参数（拍号/调号/左右手/记谱标记…）
     全部停用且不参与生成；关掉后原值恢复。后端实现契约见
     [`backend/MUSIC_BOX_INTERFACE.md`](backend/MUSIC_BOX_INTERFACE.md)。
   - 拍号：默认「自动」（由节拍检测决定）；选具体拍号会**强制覆盖**自动结果。
   - 调号：留空自动估计；也可填升降号个数（`2` / `-3`）或调名（`D` / `bm`）。
   - 左右手：`dp`（时变音域，默认）/ `cluster`（局部聚类）。
   - 「高级参数」里按当前算法只显示相关项：dp 的**分界音**初始先验、cluster 的**聚类窗口**。
   - 「改参数后自动刷新预览」默认开。
3. **开始转谱**（或 Ctrl+Enter）：界面上有阶段进度条 + 已用秒数（整秒），首次约 20~40 秒
   （含模型加载）。AMT 那一段后端报不出细粒度进度，进度条是按时间平滑估算的，
   收到下一阶段的真实值会跳到真实位置。
4. **看预览**：工具行里的「显示」有三个图标按钮，切换显示模式（选择会记住）：
   - **独立分页**：一次只显示一页，「上一页/下一页」换页。
   - **左右拼接**（默认）：多页按顺序横向无缝拼成一条，横向滚动就是连续阅读。
   - **上下拼接**：多页纵向堆叠，竖向滚动连续阅读（最接近常见 PDF 阅读器）。
   当前页一律取「占据视口面积最大的那一页」（文档阅读器的通用口径：pdf.js 的 visible pages /
   PDF SDK 的 dominant page），所以滚到哪、页码就跟到哪；「上一页/下一页」把目标页对齐到视口。
   缩放：Ctrl+滚轮 / 缩小 / 放大 / 页宽 / 整页（默认「整页」，宽屏下一眼 1~2 页）；
   滚轮：上下拼接时竖滚；页面比视口高时竖滚；否则左右拼接/单页时横滚（Shift+滚轮始终横滚），
   ↑/↓ 键按视口比例竖滚。
5. **调参**：转谱完成后后端缓存了 MIDI 与节拍，改参数只**重新记谱 + 重渲染**
   （约 1~2 秒，不重新跑 AMT）。这时预览是「未保存」状态，满意就点
   **保存为最终乐谱**；不满意继续调。
6. **收尾**：「打开输出目录」/「在 MuseScore 打开」去人工微调。

左下角固定条显示后端连接状态 + 「重连」+ 界面缩放。**界面里不保留日志面板**：
当前状态/结果只显示在「乐谱预览」标题行里、标题右侧（出错时变红/橙）；完整后端 stdout 仍在
`user://logs/backend.log`（由 BackendLauncher 传 `--log-file`，用于排查后端启动失败）。

输出文件（音频同目录）：`<名字>.mid`、`<名字>.musicxml`、`<名字>_preview-N.png`；
调参预览期间会多一个临时的 `<名字>.preview.musicxml`，点保存后自动删掉。

## 协议（`backend/main.py`）

前端 → 后端（`{"type":"command","id":N,"cmd":...,"args":{...}}`）：

| cmd | args | 说明 |
|---|---|---|
| `transcribe` | `audio`, `time_sig?`, `key_spec?`, `hand_split`, `hand_split_method`, `cluster_window`, `music_box?` | 音频 → MIDI → 节拍 → 乐谱 → 预览图 |
| `renotate` | `midi`, `audio?`, `save`, `music_box?`, 以及上面那些记谱参数 | **不重跑 AMT**，只重跑记谱层；`save=false` 写 `.preview.musicxml`，`save=true` 覆盖最终乐谱 |
| `open_musescore` | `musicxml` | 用 MuseScore 4 打开这份谱 |

后端 → 前端：

```
{"type":"a2s_log","level":"info|ok|warn|error","message":"..."}
{"type":"a2s_progress","label":"...","value":-1|0..100}      // -1 = 不确定进度
{"type":"a2s_done","tempo","midi","musicxml","pngs":[...],"elapsed","meta":{...}}
{"type":"a2s_notation_done","tempo","musicxml","pngs":[...],"elapsed","saved","meta":{...}}
{"type":"a2s_error","message":"..."}
```

`meta` = `{key_fifths, key_mode, beats, beat_type, measures, notes}`，从生成的
MusicXML 里读出来给界面显示。

## 为什么后端自己串「AMT → 节拍 → 记谱」

`audio2score/pipeline.py` 不返回 downbeats / beats_per_bar，而调参预览要复用它们
（重算一次 madmom 要 8 秒）；另外 `notation.midi_to_musicxml` 里 `beats_per_bar`
会**覆盖**显式拍号的分子，pipeline 总是把检测值传进去，于是前端手选「4/4」会被
静默改成检测到的 3/4。这两点只能在调用层解决，所以后端按阶段调用
（`transcribe_to_score(midi_only=True)` + `tempo.detect_downbeats` + `midi_to_musicxml`），
`audio2score/` 核心包不动。

## 目录

```
godot_gui/
├── project.godot        # 工程配置 + autoload + [backend] 段
├── scenes/app.tscn      # 主场景（只挂 scripts/app.gd，界面全部由代码构建）
├── scripts/
│   ├── app.gd           # ← 业务界面（选音频 / 参数 / 进度 / 预览 / 日志）
│   ├── autoload/        # NetClient / ThemeManager / AppShell / BackendLauncher
│   ├── theme/           # theme_palette.gd（唯一的样式令牌来源）+ theme_factory.gd
│   ├── ui/              # 可复用控件（class_name）：FileDropBox / LogView / TitledGroup …
│   └── util/            # Fmt / TrayWindow
├── backend/main.py      # WebSocket 服务 + 转谱/重记谱命令
├── themes/              # 图标 SVG + 着色器
└── bin/                 # 原生窗口扩展 dll（跟 exe 一起分发）
```

改样式只动 `scripts/theme/theme_palette.gd`；语义样式用 `theme_type_variation`。
开发约定与踩坑清单见 `CLAUDE.md`。
