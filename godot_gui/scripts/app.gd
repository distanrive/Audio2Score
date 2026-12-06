extends Control
## Audio2Score 前端：音频 → 钢琴双谱表乐谱（MusicXML）+ 预览 + 日志。
##
## 交互主线（从左到右、从上到下都是这个顺序）：
##   ① 拖入 / 选择音频 → ② 点「开始转谱」→ ③ 看乐谱预览、按需调参
##   → ④ 调参后自动「只重新记谱」刷新预览（不重新识别音频，1~2 秒）
##   → ⑤ 满意后「保存为最终乐谱」，需要微调就「在 MuseScore 打开」。
##
## 为什么调参能这么快：后端转谱完成后缓存了 MIDI 与节拍，`renotate` 只调
## `audio2score.notation.midi_to_musicxml`（实测 0.4s）+ MuseScore 出图（约 0.9s）；
## 重新跑 AMT 要 20~30 秒，所以这里刻意把它和记谱层拆开。
##
## 约定（见 godot_gui/CLAUDE.md）：网络只走 NetClient 单例；后端进程生命周期交给
## BackendLauncher；样式只用 theme_type_variation，不做 per-control 主题补丁；
## 可复用控件全部用 scripts/ui/ 里的 class_name。
##
## 预览说明：Godot 运行时不能加载 SVG（SVG 只在导入期被栅格化），所以后端用
## MuseScore 把 MusicXML 导成 PNG（-r 150 ≈ 1240px 宽），这里用
## `Image.load_from_file` + `ImageTexture.create_from_image` 显示。

const _CFG := "a2s"                                  # AppShell.config 里的段名
const _AUDIO_EXTS := ["wav", "mp3", "flac", "m4a", "ogg", "aiff", "aif"]
const _TIME_SIGS := ["自动", "4/4", "3/4", "2/4", "6/8", "9/8", "12/8", "6/4", "5/4", "7/8"]
const _ZOOM_MIN := 0.05
const _ZOOM_MAX := 4.0
const _ZOOM_STEP := 1.2
const _LAYOUT_SINGLE := "single"                     # 独立分页：一次只显示一页
const _LAYOUT_H := "h"                               # 左右拼接：横向连续
const _LAYOUT_V := "v"                               # 上下拼接：纵向连续
const _PLACEHOLDER_EMPTY := "还没有乐谱预览。\n\n① 拖入音频文件　② 点「开始转谱」\n\n转谱完成后这里会显示由 MuseScore 渲染的乐谱页面。"

# ---------------------------------------------------------------- 控件
var _drop: FileDropBox
var _file_info: Label

var _time_sig: OptionButton
var _key_spec: LineEdit
var _hand_method: OptionButton
var _hand_split_spin: SpinBox
var _cluster_spin: SpinBox
var _row_hand_split: Control
var _row_cluster: Control
var _advanced: ExpandWidget
var _marks: ExpandWidget
var _staccato_sw: Switch
var _slurs_sw: Switch
var _arpeggio_sw: Switch
var _octave_clef_sw: Switch
var _extra_sw := {}
var _music_box_sw: Switch
var _music_box_hint: Label
var _auto_preview: Switch

var _start_button: Button
var _renotate_button: Button
var _save_button: Button
var _progress: ProgressBar
var _progress_label: Label
var _out_label: Label

var _status_chip: Label
var _retry_button: Button

var _prev_button: Button
var _next_button: Button
var _page_label: Label
var _zoom_label: Label
var _zoom_buttons: Array[Button] = []
var _layout_buttons: Array[Button] = []
var _scroll: ScrollContainer
var _holder: Control
## 页容器：横向 / 纵向拼接都靠它（BoxContainer 的 vertical 属性切换），页与页之间无缝。
var _pages_box: BoxContainer
var _page_nodes: Array[TextureRect] = []
var _page_sizes: Array[Vector2] = []   # 每页原始像素尺寸（MuseScore 每页同尺寸）
var _placeholder: Label
var _open_dir_button: Button
var _open_ms_button: Button
var _info_label: Label
var _dirty_label: Label

var _busy_timer: Timer
var _renotate_timer: Timer
var _config_timer: Timer

# ---------------------------------------------------------------- 状态
var _pages := PackedStringArray()     # 当前预览的 PNG 路径（每页一张）
var _page := 0                        # 当前页（0 基，按「可见面积最大」判定，见 _update_current_page）
var _zoom := 1.0
var _fit_mode := "page"               # "width" | "page" | "manual"
var _layout := _LAYOUT_H              # "single" | "h" | "v"
var _busy_kind := ""                  # "" | "transcribe" | "renotate"
var _busy_label := ""
var _busy_started_ms := 0
var _prog_value := 0.0                # 进度条当前值（自己估算的平滑值）
var _prog_cap := 50.0                 # 当前阶段的上限（不知道真实进度时的封顶）
var _prog_from := 0.0                 # 当前阶段的起点值（指数曲线从这里出发）
var _prog_stage_ms := 0               # 当前阶段的起始时刻
var _midi_path := ""                  # 上一次转谱的 MIDI（renotate 的输入）
var _xml_path := ""
var _out_dir := ""
var _preview_dirty := false           # 当前预览是「改过参数但还没保存」的版本
var _result_audio := ""               # 当前预览对应的是哪个音频（换文件时用来判断要不要清空）
var _pending_audio := ""              # 正在转谱的那条音频（转谱途中换文件也不会记错）
var _loading := true
var _last_clients := 1


func _ready() -> void:
	_build_ui()
	_load_config()
	_loading = false

	# 后端进程生命周期：连不上就自动拉起（scripts/autoload/backend_launcher.gd）
	BackendLauncher.status_changed.connect(_on_backend_status)
	BackendLauncher.launch_failed.connect(_on_backend_failed)

	NetClient.connected.connect(_on_connected)
	NetClient.disconnected.connect(_on_disconnected)
	NetClient.data_received.connect(_on_data)
	NetClient.connect_to()

	# 整个窗口都能接住拖入的音频（FileDropBox 只接自己框内的）
	get_window().files_dropped.connect(_on_window_files_dropped)

	AppShell.set_window_title("Audio2Score — 音频转钢琴谱")
	_on_backend_status(BackendLauncher.status_text(), BackendLauncher.status_level())
	_update_actions()
	_update_nav()
	_log("就绪，等待选择音频", "system")


func _notification(what: int) -> void:
	# Alt+F4 / 点关闭按钮时把参数与缩放记下来（AppShell 自己会存窗口尺寸）
	if what == NOTIFICATION_WM_CLOSE_REQUEST:
		_write_config()


# ================================================================ 界面

func _build_ui() -> void:
	# 计时器：进度秒表 / 调参防抖 / 配置落盘防抖
	_busy_timer = Timer.new()
	_busy_timer.wait_time = 0.1
	_busy_timer.timeout.connect(_tick_busy)
	add_child(_busy_timer)

	_renotate_timer = Timer.new()
	_renotate_timer.one_shot = true
	_renotate_timer.wait_time = 0.75
	_renotate_timer.timeout.connect(_on_renotate_timer_timeout)
	add_child(_renotate_timer)

	_config_timer = Timer.new()
	_config_timer.one_shot = true
	_config_timer.wait_time = 0.8
	_config_timer.timeout.connect(_write_config)
	add_child(_config_timer)

	var margin := MarginContainer.new()
	margin.set_anchors_and_offsets_preset(Control.PRESET_FULL_RECT)
	add_child(margin)

	# 不再保留窗口内的标题行（窗口标题栏里已经有 "Audio2Score — 音频转钢琴谱"）。
	# body 直接作为页边距的第一个子节点，左右两栏都从同一个上边距开始。
	var body := HBoxContainer.new()
	body.add_theme_constant_override("separation", 12)
	body.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	body.size_flags_vertical = Control.SIZE_EXPAND_FILL
	margin.add_child(body)
	body.add_child(_build_left_column())
	body.add_child(_build_stage())


## 左栏：可滚动的参数区 + **固定在最底部**的连接状态 / 界面缩放。
func _build_left_column() -> Control:
	var column := VBoxContainer.new()
	column.custom_minimum_size = Vector2(ThemePalette.SIDEBAR_W, 0)
	column.size_flags_vertical = Control.SIZE_EXPAND_FILL
	column.add_theme_constant_override("separation", 8)

	var scroll := ScrollContainer.new()
	scroll.custom_minimum_size = Vector2(ThemePalette.SIDEBAR_W, 0)
	scroll.horizontal_scroll_mode = ScrollContainer.SCROLL_MODE_DISABLED
	scroll.size_flags_vertical = Control.SIZE_EXPAND_FILL

	var vb := VBoxContainer.new()
	vb.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	vb.add_theme_constant_override("separation", 10)
	scroll.add_child(vb)

	vb.add_child(_build_input_card())
	vb.add_child(_build_params_card())
	vb.add_child(_build_actions())

	column.add_child(scroll)
	# 连接状态 + 重连 + 界面缩放钉在左下角：参数区怎么滚都能看到。
	column.add_child(_build_bottom_bar())
	return column


## 左下角固定条：连接状态 + 重连 + 界面缩放。
func _build_bottom_bar() -> Control:
	var bar := HBoxContainer.new()
	bar.add_theme_constant_override("separation", 6)

	_status_chip = Label.new()
	_status_chip.text = "未连接后端"
	_status_chip.theme_type_variation = "StatusIdle"
	_status_chip.vertical_alignment = VERTICAL_ALIGNMENT_CENTER
	bar.add_child(_status_chip)

	_retry_button = _make_button("重连", "GhostButton", _on_retry_backend)
	_retry_button.tooltip_text = "让 BackendLauncher 重新检查并拉起后端进程"
	bar.add_child(_retry_button)

	var spacer := Control.new()
	spacer.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	bar.add_child(spacer)

	bar.add_child(UiScaleOption.new())
	return bar


func _build_input_card() -> Control:
	var card := TitledGroup.new()
	card.title = "① 选择音频"

	_drop = FileDropBox.new()
	_drop.hint_text = "把音频拖到这里，或"
	_drop.dialog_title = "选择要转谱的音频"
	_drop.filters = PackedStringArray([
		"*.wav ; WAV 音频", "*.mp3 ; MP3 音频", "*.flac ; FLAC 音频",
		"*.m4a ; M4A 音频", "*.ogg ; OGG 音频", "*.aiff, *.aif ; AIFF 音频",
	])
	_drop.path_changed.connect(_on_file_changed)
	card.content.add_child(_drop)

	_file_info = Label.new()
	_file_info.text = "尚未选择音频"
	_file_info.theme_type_variation = "Caption"
	_file_info.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	card.content.add_child(_file_info)

	var hint := Label.new()
	hint.text = "支持 wav / mp3 / flac / m4a / ogg（钢琴独奏最佳）。"
	hint.theme_type_variation = "Caption"
	hint.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	card.content.add_child(hint)
	return card


func _build_params_card() -> Control:
	var card := TitledGroup.new()
	card.title = "② 转谱参数"

	# ---- 输出模式：八音盒 ----
	# 八音盒不是「再加几个记号」，而是换一条完全不同的编配/记谱路径。
	# 所以开启后本卡其它参数全部停用；值保留着，关掉模式后原样恢复。
	var mode_row := HBoxContainer.new()
	var mode_label := Label.new()
	mode_label.text = "八音盒模式"
	mode_label.theme_type_variation = "Subtitle"
	mode_row.add_child(mode_label)
	var mode_spacer := Control.new()
	mode_spacer.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	mode_row.add_child(mode_spacer)
	_music_box_sw = Switch.new()
	_music_box_sw.tooltip_text = "开启后走独立的八音盒编配流程（音域、复音、去钢琴记号等由后端处理）；下面的拍号/调号/左右手/记谱标记全部不生效"
	_music_box_sw.toggled.connect(func(_on: bool) -> void: _on_params_changed())
	mode_row.add_child(_music_box_sw)
	card.content.add_child(mode_row)

	_music_box_hint = Label.new()
	_music_box_hint.text = "八音盒模式使用独立处理流程：下面的转谱参数已停用，不参与生成。"
	_music_box_hint.theme_type_variation = "Caption"
	_music_box_hint.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	_music_box_hint.visible = false
	card.content.add_child(_music_box_hint)

	# ---- 拍号（自动 + 常用） ----
	_time_sig = OptionButton.new()
	for t in _TIME_SIGS:
		_time_sig.add_item(t)
		_time_sig.set_item_metadata(_time_sig.item_count - 1, "" if t == "自动" else t)
	_time_sig.tooltip_text = "「自动」让节拍检测决定；选具体拍号会强制使用（覆盖自动检测的结果）"
	_time_sig.item_selected.connect(func(_i: int) -> void: _on_params_changed())
	card.content.add_child(_form_row("拍号", _time_sig))

	# ---- 调号（留空自动） ----
	_key_spec = LineEdit.new()
	_key_spec.placeholder_text = "留空自动；可填 2 / -3 / D / bm"
	_key_spec.tooltip_text = "升降号个数（正数 = ♯，负数 = ♭）或调名（D、Bb、c#m…）；留空按音符自动估计"
	_key_spec.focus_exited.connect(_on_params_changed)
	_key_spec.text_submitted.connect(func(_t: String) -> void: _on_params_changed())
	card.content.add_child(_form_row("调号", _key_spec))

	# ---- 左右手分割方式 ----
	_hand_method = OptionButton.new()
	_hand_method.add_item("dp · 时变音域（推荐）")
	_hand_method.set_item_metadata(0, "dp")
	_hand_method.add_item("cluster · 局部聚类")
	_hand_method.set_item_metadata(1, "cluster")
	_hand_method.tooltip_text = "dp：和弦感知 + 时变音域（默认）；cluster：每个和弦按邻近小节做 2-means"
	_hand_method.item_selected.connect(func(_i: int) -> void: _on_params_changed())
	card.content.add_child(_form_row("左右手", _hand_method))

	# ---- 高级参数（默认折叠：平时用不到，但调不好时很有用） ----
	_advanced = ExpandWidget.new()
	_advanced.title = "高级参数"
	_advanced.expanded = false

	_hand_split_spin = SpinBox.new()
	_hand_split_spin.min_value = 24
	_hand_split_spin.max_value = 96
	_hand_split_spin.step = 1
	_hand_split_spin.value = 60
	_hand_split_spin.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	_hand_split_spin.tooltip_text = "左右手分界音的初始先验（MIDI 音高，60 = C4）。dp 算法会按乐句时变调整"
	_hand_split_spin.value_changed.connect(func(_v: float) -> void: _on_params_changed())
	_row_hand_split = _form_row("分界音", _hand_split_spin)
	_advanced.content.add_child(_row_hand_split)

	_cluster_spin = SpinBox.new()
	_cluster_spin.min_value = 0.5
	_cluster_spin.max_value = 32.0
	_cluster_spin.step = 0.5
	_cluster_spin.value = 4.0
	_cluster_spin.suffix = " 小节"
	_cluster_spin.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	_cluster_spin.tooltip_text = "cluster 算法参考前后多少小节来定局部左右手阈值"
	_cluster_spin.value_changed.connect(func(_v: float) -> void: _on_params_changed())
	_row_cluster = _form_row("聚类窗口", _cluster_spin)
	_advanced.content.add_child(_row_cluster)

	var adv_hint := Label.new()
	adv_hint.text = "分界音只影响 dp，聚类窗口只影响 cluster。一般保持默认即可。"
	adv_hint.theme_type_variation = "Caption"
	adv_hint.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	_advanced.content.add_child(adv_hint)
	card.content.add_child(_advanced)

	# ---- 记谱标记（可选，不是每首曲子都合适） ----
	_marks = ExpandWidget.new()
	_marks.title = "记谱标记（可选）"
	_marks.expanded = true

	var marks_hint := Label.new()
	marks_hint.text = "这些标记不是每首曲子都合适，按需开关。关掉后谱面更干净。"
	marks_hint.theme_type_variation = "Caption"
	marks_hint.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	_marks.content.add_child(marks_hint)

	var st_row := HBoxContainer.new()
	var st_label := Label.new()
	st_label.text = "跳音（断奏点）"
	st_label.theme_type_variation = "Subtitle"
	st_row.add_child(st_label)
	var st_spacer := Control.new()
	st_spacer.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	st_row.add_child(st_spacer)
	_staccato_sw = Switch.new()
	_staccato_sw.tooltip_text = "实际发声明显短于记谱时值的音，加小圆点。依赖「手指离键」的时长，当前 AMT 输出偏长，命中会比较保守"
	_staccato_sw.toggled.connect(func(_on: bool) -> void: _on_params_changed())
	st_row.add_child(_staccato_sw)
	_marks.content.add_child(st_row)

	var sl_row := HBoxContainer.new()
	var sl_label := Label.new()
	sl_label.text = "圆滑线（乐句连线）"
	sl_label.theme_type_variation = "Subtitle"
	sl_row.add_child(sl_label)
	var sl_spacer := Control.new()
	sl_spacer.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	sl_row.add_child(sl_spacer)
	_slurs_sw = Switch.new()
	_slurs_sw.tooltip_text = "把没有断开的连续音连成一条乐句弧线（3~8 音）。和弦密集的段落可能显得偏多"
	_slurs_sw.toggled.connect(func(_on: bool) -> void: _on_params_changed())
	sl_row.add_child(_slurs_sw)
	_marks.content.add_child(sl_row)

	var arp_row := HBoxContainer.new()
	var arp_label := Label.new()
	arp_label.text = "琶音（滚奏和弦）"
	arp_label.theme_type_variation = "Subtitle"
	arp_row.add_child(arp_label)
	var arp_spacer := Control.new()
	arp_spacer.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	arp_row.add_child(arp_spacer)
	_arpeggio_sw = Switch.new()
	_arpeggio_sw.tooltip_text = "把 AMT 输出的快速滚奏折成「和弦 + 波浪线」，而不是一串别扭的 16 分音符"
	_arpeggio_sw.toggled.connect(func(_on: bool) -> void: _on_params_changed())
	arp_row.add_child(_arpeggio_sw)
	_marks.content.add_child(arp_row)

	# 重音 / 力度 / 8va：默认关，曲子合适时再开
	var extra := [
		["重音（>）", "accents", "把同一小节里明显更响的音标上重音（AMT 力度范围窄，只在节拍位置判断）"],
		["力度记号（p/mf/f）", "dynamics", "按段落平均力度写 p/mp/mf/f；只写在上行谱表，只在换档时写"],
		["8va / 8vb", "ottava", "持续偏高（或偏低）的段落用八度线，减少加线"],
		["谱号变化", "clef_changes", "左手持续偏高（或右手偏低）的段落换成另一行谱号，减少加线"],
	]
	_extra_sw = {}
	for spec in extra:
		var row := HBoxContainer.new()
		var lab := Label.new()
		lab.text = str(spec[0])
		lab.theme_type_variation = "Subtitle"
		row.add_child(lab)
		var sp := Control.new()
		sp.size_flags_horizontal = Control.SIZE_EXPAND_FILL
		row.add_child(sp)
		var sw := Switch.new()
		sw.tooltip_text = str(spec[2])
		sw.toggled.connect(func(_on: bool) -> void: _on_params_changed())
		row.add_child(sw)
		_marks.content.add_child(row)
		_extra_sw[str(spec[1])] = sw

	# 八度谱号：谱号变化的子选项，只有开启「谱号变化」才可选
	var oct_row := HBoxContainer.new()
	var oct_lab := Label.new()
	oct_lab.text = "　八度谱号（8va / 8vb / 15ma / 15mb）"
	oct_lab.theme_type_variation = "Subtitle"
	oct_row.add_child(oct_lab)
	var oct_sp := Control.new()
	oct_sp.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	oct_row.add_child(oct_sp)
	_octave_clef_sw = Switch.new()
	_octave_clef_sw.tooltip_text = "持续过高（右手）或过低（左手）的段落改用 8va/8vb（或倍高/倍低 15ma/15mb）谱号：音符本身不动，由谱号上的 8/15 标记承担移调。需先开启上面的「谱号变化」"
	_octave_clef_sw.toggled.connect(func(_on: bool) -> void: _on_params_changed())
	oct_row.add_child(_octave_clef_sw)
	_marks.content.add_child(oct_row)

	card.content.add_child(_marks)

	# ---- 自动预览开关 ----
	var auto_row := HBoxContainer.new()
	var auto_label := Label.new()
	auto_label.text = "改参数后自动刷新预览"
	auto_label.theme_type_variation = "Subtitle"
	auto_row.add_child(auto_label)
	var auto_spacer := Control.new()
	auto_spacer.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	auto_row.add_child(auto_spacer)
	_auto_preview = Switch.new()
	_auto_preview.tooltip_text = "打开后：改拍号 / 调号 / 左右手，自动只重新记谱并刷新预览（约 1~2 秒，不重新识别音频）"
	_auto_preview.toggled.connect(func(_on: bool) -> void: _on_params_changed())
	auto_row.add_child(_auto_preview)
	card.content.add_child(auto_row)

	var tip := Label.new()
	tip.text = "首次约 20~40 秒（含模型加载），之后调参 1~2 秒。"
	tip.theme_type_variation = "Caption"
	tip.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	card.content.add_child(tip)
	return card


func _build_actions() -> Control:
	var vb := VBoxContainer.new()
	vb.add_theme_constant_override("separation", 8)

	_start_button = _make_button("开始转谱", "AccentButton", _on_start_pressed)
	_start_button.custom_minimum_size = Vector2(0, 42)
	_start_button.tooltip_text = "识别音频中的音符 → 检测节拍 → 生成乐谱 → 出预览图（Ctrl + Enter）"
	vb.add_child(_start_button)

	_renotate_button = _make_button("应用参数并刷新预览", "", _on_renotate_pressed)
	_renotate_button.tooltip_text = "不重新识别音频：只按当前参数重新记谱并重渲染预览"
	vb.add_child(_renotate_button)

	_save_button = _make_button("保存为最终乐谱", "SuccessButton", _on_save_pressed)
	_save_button.tooltip_text = "把当前预览的样子写成 <音频名>.musicxml（覆盖上一次的最终乐谱）"
	_save_button.visible = false
	vb.add_child(_save_button)

	_progress = ProgressBar.new()
	_progress.max_value = 100
	_progress.show_percentage = false
	_progress.custom_minimum_size = Vector2(0, 10)
	_progress.visible = false
	vb.add_child(_progress)

	_progress_label = Label.new()
	_progress_label.theme_type_variation = "StatusIdle"
	_progress_label.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	_progress_label.visible = false
	vb.add_child(_progress_label)

	_out_label = Label.new()
	_out_label.theme_type_variation = "PathLabel"
	_out_label.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	_out_label.visible = false
	vb.add_child(_out_label)
	return vb


## 右侧主显示区：乐谱预览（连续横排，含翻页/缩放/打开）。
## 转谱状态原先单独占标题上的一行，现在放进「乐谱预览」标题行的右侧：
## 这样预览卡片上边缘与左栏「① 选择音频」卡片对齐，头部也不再多一行。
func _build_stage() -> Control:
	var vb := VBoxContainer.new()
	vb.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	vb.size_flags_vertical = Control.SIZE_EXPAND_FILL
	vb.add_theme_constant_override("separation", 8)

	var preview_card := TitledGroup.new()
	preview_card.title = "乐谱预览"
	preview_card.size_flags_vertical = Control.SIZE_EXPAND_FILL
	preview_card.custom_minimum_size = Vector2(0, ThemePalette.PANEL_MIN_H)

	# 状态文字紧接在标题右边；占满剩余宽度，过长时省略，不把标题行撑宽。
	_info_label = Label.new()
	_info_label.theme_type_variation = "Subtitle"
	_info_label.text = "尚未转谱"
	_info_label.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	_info_label.vertical_alignment = VERTICAL_ALIGNMENT_CENTER
	_info_label.clip_text = true
	_info_label.text_overrun_behavior = TextServer.OVERRUN_TRIM_ELLIPSIS
	preview_card.header.add_child(_info_label)

	# 「预览（未保存）」是状态的一部分，跟着状态文字走，钉在标题行最右。
	_dirty_label = Label.new()
	_dirty_label.theme_type_variation = "StatusWarn"
	_dirty_label.text = "预览（未保存）"
	_dirty_label.vertical_alignment = VERTICAL_ALIGNMENT_CENTER
	_dirty_label.visible = false
	preview_card.header.add_child(_dirty_label)

	preview_card.content.size_flags_vertical = Control.SIZE_EXPAND_FILL
	preview_card.content.add_child(_build_preview_toolbar())

	_scroll = ScrollContainer.new()
	_scroll.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	_scroll.size_flags_vertical = Control.SIZE_EXPAND_FILL
	_scroll.visible = false
	_scroll.resized.connect(_apply_zoom)
	preview_card.content.add_child(_scroll)

	# 滚动时实时重算「当前页」（和文档阅读器的 pagechanging 一个意思）
	var hbar := _scroll.get_h_scroll_bar()
	if hbar != null:
		hbar.value_changed.connect(_on_scroll_changed)
	var vbar := _scroll.get_v_scroll_bar()
	if vbar != null:
		vbar.value_changed.connect(_on_scroll_changed)

	# 外层 holder 比内容大时把内容居中：ScrollContainer 不会自己居中它的子节点。
	_holder = Control.new()
	_holder.mouse_filter = Control.MOUSE_FILTER_IGNORE
	_scroll.add_child(_holder)

	# 页容器：横向 / 纵向拼接靠 vertical 切换，页与页之间不留缝（separation = 0）。
	_pages_box = BoxContainer.new()
	_pages_box.add_theme_constant_override("separation", 0)
	_pages_box.mouse_filter = Control.MOUSE_FILTER_IGNORE
	_holder.add_child(_pages_box)

	_placeholder = Label.new()
	_placeholder.theme_type_variation = "Caption"
	_placeholder.text = _PLACEHOLDER_EMPTY
	_placeholder.horizontal_alignment = HORIZONTAL_ALIGNMENT_CENTER
	_placeholder.vertical_alignment = VERTICAL_ALIGNMENT_CENTER
	_placeholder.autowrap_mode = TextServer.AUTOWRAP_WORD_SMART
	_placeholder.size_flags_vertical = Control.SIZE_EXPAND_FILL
	preview_card.content.add_child(_placeholder)

	vb.add_child(preview_card)
	return vb


func _build_preview_toolbar() -> Control:
	# 用 HFlowContainer：窗口窄时按钮自动换行，而不是被裁掉
	var bar := HFlowContainer.new()
	bar.add_theme_constant_override("h_separation", 6)
	bar.add_theme_constant_override("v_separation", 6)

	_prev_button = _make_button("‹ 上一页", "GhostButton", func() -> void: _flip_page(-1))
	_prev_button.tooltip_text = "上一页（← 或 PageUp）"
	bar.add_child(_prev_button)

	_page_label = Label.new()
	_page_label.text = "—"
	_page_label.theme_type_variation = "Subtitle"
	_page_label.custom_minimum_size = Vector2(88, 0)
	_page_label.horizontal_alignment = HORIZONTAL_ALIGNMENT_CENTER
	_page_label.vertical_alignment = VERTICAL_ALIGNMENT_CENTER
	bar.add_child(_page_label)

	_next_button = _make_button("下一页 ›", "GhostButton", func() -> void: _flip_page(1))
	_next_button.tooltip_text = "下一页（→ 或 PageDown）"
	bar.add_child(_next_button)

	# ---- 显示模式：独立分页 / 左右拼接 / 上下拼接（图标切换） ----
	var layout_label := Label.new()
	layout_label.text = "显示"
	layout_label.theme_type_variation = "Subtitle"
	layout_label.vertical_alignment = VERTICAL_ALIGNMENT_CENTER
	bar.add_child(layout_label)

	var layout_group := ButtonGroup.new()
	_layout_buttons.clear()
	var layout_specs := [
		[_LAYOUT_SINGLE, "view_single.svg", "独立分页：一次只显示一页"],
		[_LAYOUT_H, "view_h.svg", "左右拼接：多页横向连续排列"],
		[_LAYOUT_V, "view_v.svg", "上下拼接：多页纵向连续排列"],
	]
	for spec in layout_specs:
		var mode: String = spec[0]
		var btn := Button.new()
		btn.icon = load("res://themes/icons/" + spec[1])
		btn.toggle_mode = true
		btn.button_group = layout_group
		btn.tooltip_text = spec[2]
		btn.custom_minimum_size = Vector2(34, 0)
		btn.set_meta("layout", mode)
		btn.pressed.connect(func() -> void: _set_layout(mode))
		bar.add_child(btn)
		_layout_buttons.append(btn)
	_sync_layout_buttons()

	var zoom_out := _make_button("缩小", "GhostButton", func() -> void: _zoom_by(1.0 / _ZOOM_STEP))
	zoom_out.tooltip_text = "缩小（Ctrl + 滚轮，或按 -）"
	zoom_out.disabled = true
	bar.add_child(zoom_out)

	_zoom_label = Label.new()
	_zoom_label.text = "—"
	_zoom_label.theme_type_variation = "Subtitle"
	_zoom_label.custom_minimum_size = Vector2(52, 0)
	_zoom_label.horizontal_alignment = HORIZONTAL_ALIGNMENT_CENTER
	_zoom_label.vertical_alignment = VERTICAL_ALIGNMENT_CENTER
	bar.add_child(_zoom_label)

	var zoom_in := _make_button("放大", "GhostButton", func() -> void: _zoom_by(_ZOOM_STEP))
	zoom_in.tooltip_text = "放大（Ctrl + 滚轮，或按 +）"
	zoom_in.disabled = true
	bar.add_child(zoom_in)

	var fit_width := _make_button("页宽", "GhostButton", func() -> void: _set_fit("width"))
	fit_width.tooltip_text = "缩放到刚好占满预览宽度"
	fit_width.disabled = true
	bar.add_child(fit_width)

	var fit_page := _make_button("整页", "GhostButton", func() -> void: _set_fit("page"))
	fit_page.tooltip_text = "缩放到整页都能看见"
	fit_page.disabled = true
	bar.add_child(fit_page)

	_zoom_buttons = [zoom_out, zoom_in, fit_width, fit_page]

	_open_dir_button = _make_button("打开输出目录", "GhostButton", _on_open_dir_pressed)
	bar.add_child(_open_dir_button)

	_open_ms_button = _make_button("在 MuseScore 打开", "GhostButton", _on_open_musescore_pressed)
	_open_ms_button.tooltip_text = "去 MuseScore 4 里人工微调（改完记得另存）"
	bar.add_child(_open_ms_button)
	return bar


# ---------------------------------------------------------------- 小工具

func _make_button(text: String, variation: String, cb: Callable) -> Button:
	var b := Button.new()
	b.text = text
	if variation != "":
		b.theme_type_variation = variation
	b.pressed.connect(cb)
	return b


## 一行「标签 + 控件」（标签固定宽度，控件占满剩余宽度）。
func _form_row(text: String, control: Control) -> HBoxContainer:
	var row := HBoxContainer.new()
	var label := Label.new()
	label.text = text
	label.theme_type_variation = "Subtitle"
	label.custom_minimum_size = Vector2(72, 0)
	label.vertical_alignment = VERTICAL_ALIGNMENT_CENTER
	row.add_child(label)
	control.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	row.add_child(control)
	return row


## 只往 stdout 打（界面里不留日志面板，也不写本地日志文件）；正常启动 .bat 时看不见。
func _log(message: String, level := "info", source := "应用") -> void:
	print("[a2s][%s][%s] %s" % [level, source, message])


## 「乐谱预览」标题行里的一句话状态：平时是结果摘要，出错/提醒时临时接管（带颜色）。
func _set_info(text: String, level := "idle") -> void:
	_info_label.text = text
	var variation := "Subtitle"
	match level:
		"ok":
			variation = "StatusOk"
		"warn":
			variation = "StatusWarn"
		"error":
			variation = "StatusError"
	_info_label.theme_type_variation = variation


## 用户能看懂的「哪里不对」：写在预览标题行的状态位（红色/橙色）+ stdout。
func _show_problem(message: String) -> void:
	_log(message, "warn")
	_set_info(message, "warn")


func _is_audio(path: String) -> bool:
	return _AUDIO_EXTS.has(path.get_extension().to_lower())


func _fmt_size(bytes: int) -> String:
	if bytes <= 0:
		return "大小未知"
	if bytes < 1024:
		return "%d B" % bytes
	if bytes < 1024 * 1024:
		return "%.1f KB" % (float(bytes) / 1024.0)
	return "%.1f MB" % (float(bytes) / (1024.0 * 1024.0))


# ================================================================ 预览：连续横向拼接 / 翻页 / 缩放
#
# 多页不再「一次只显示一页」，而是把所有页按顺序横向拼成一条带子（页与页之间 0 间距），
# 滚动就是连续的阅读流 —— PDF/文档阅读器里 continuous 模式的横向版。
# 「当前页」的判定用文档阅读器的通用做法：**占据视口面积最大的那一页**
# （pdf.js 的 _getVisiblePages / PDF SDK 的 "dominant page" 都是这个口径；
#   页面正好对半分时用视口中心落在哪页做兜底）。

func _apply_pngs(payload: Dictionary, keep_page := false) -> void:
	var raw: Variant = payload.get("pngs", [])
	var paths := PackedStringArray()
	if raw is Array:
		for p in raw:
			var s := str(p)
			if s != "":
				paths.append(s)
	elif raw is PackedStringArray:
		paths = raw
	var wanted := _page if keep_page else 0
	_load_pages(paths)
	if _pages.is_empty():
		_placeholder.text = "没有生成预览图（找不到 MuseScore 4？）。\n\n乐谱与 MIDI 已经生成：\n%s\n\n可以用「打开输出目录」查看，或直接用 MuseScore 打开。" % _xml_path
	_page = clampi(wanted, 0, maxi(_pages.size() - 1, 0))
	_apply_zoom()                                   # 先把尺寸/位置算好
	call_deferred("_scroll_to_page", _page)         # 等布局跑完再把当前页对齐


## 按顺序建好横向页带；`_pages` 只保留真正加载成功的那些。
func _load_pages(paths: PackedStringArray) -> void:
	for node in _page_nodes:
		_pages_box.remove_child(node)
		node.queue_free()
	_page_nodes.clear()
	_page_sizes.clear()
	_pages = PackedStringArray()

	for path in paths:
		var img := Image.load_from_file(path)
		if img == null:
			_log("预览图加载失败：%s" % path, "error", "预览")
			continue
		var tex := ImageTexture.create_from_image(img)
		var node := TextureRect.new()
		node.texture = tex
		node.expand_mode = TextureRect.EXPAND_IGNORE_SIZE   # 尺寸完全由 custom_minimum_size 决定
		node.stretch_mode = TextureRect.STRETCH_SCALE
		node.size_flags_vertical = Control.SIZE_SHRINK_BEGIN  # 各页按自己的高度，不被拉高变形
		node.mouse_filter = Control.MOUSE_FILTER_PASS
		node.gui_input.connect(_on_page_gui_input.bind(node))
		_pages_box.add_child(node)
		_page_nodes.append(node)
		_page_sizes.append(Vector2(tex.get_width(), tex.get_height()))
		_pages.append(path)

	if _page_nodes.is_empty():
		_scroll.visible = false
		_placeholder.visible = true
		_page = 0
		_update_nav()
		return
	_placeholder.visible = false
	_scroll.visible = true


func _update_nav() -> void:
	var total := _page_nodes.size()
	if total == 0:
		_page_label.text = "—"
		_prev_button.disabled = true
		_next_button.disabled = true
	else:
		_page_label.text = "第 %d / %d 页" % [_page + 1, total]
		_prev_button.disabled = _page <= 0
		_next_button.disabled = _page >= total - 1


## 按页翻：把目标页对齐到视口（单页模式就是换显示的那一页）。
func _flip_page(delta: int) -> void:
	if _page_nodes.is_empty():
		return
	_scroll_to_page(clampi(_page + delta, 0, _page_nodes.size() - 1))


## 切换显示模式：单页 / 左右拼接 / 上下拼接。保持当前页与缩放。
func _set_layout(mode: String) -> void:
	if mode != _LAYOUT_SINGLE and mode != _LAYOUT_H and mode != _LAYOUT_V:
		return
	_layout = mode
	_pages_box.vertical = (mode == _LAYOUT_V)
	_apply_page_visibility()
	_apply_zoom()                       # 会重新算尺寸、并把当前页对齐
	_sync_layout_buttons()
	_save_config()


## 单页模式只让当前页可见（BoxContainer 不排布隐藏的子节点，于是容器尺寸就是一页）。
func _apply_page_visibility() -> void:
	var single := _layout == _LAYOUT_SINGLE
	for i in _page_nodes.size():
		_page_nodes[i].visible = (not single) or i == _page


func _sync_layout_buttons() -> void:
	for b in _layout_buttons:
		b.set_pressed_no_signal(str(b.get_meta("layout", "")) == _layout)


## 目标页对齐到视口：横向按左缘、纵向按上缘；已完整可见就不动（避免把居中位置推偏）。
func _scroll_to_page(index: int) -> void:
	if index < 0 or index >= _page_nodes.size():
		return
	_page = index
	_apply_page_visibility()
	_update_nav()
	if _layout == _LAYOUT_SINGLE:
		_reflow()                       # 单页：换页 = 容器尺寸换成一页
		return
	# 刚改过缩放/布局时，容器要重排 1~2 帧、ScrollContainer 才会更新滚动范围；
	# 在那之前给滚动条赋值会被钳回旧范围（页切过去了、视图却没动）。等它跟上再滚。
	var layout := _layout
	var vertical := layout == _LAYOUT_V
	var expected := _holder.custom_minimum_size.y if vertical else _holder.custom_minimum_size.x
	_wait_then_scroll(index, layout, vertical, expected)


func _wait_then_scroll(index: int, layout: String, vertical: bool, expected: float) -> void:
	for _i in 8:
		await get_tree().process_frame
		if not is_inside_tree() or layout != _layout or index >= _page_nodes.size():
			return
		var bar: ScrollBar = _scroll.get_v_scroll_bar() if vertical else _scroll.get_h_scroll_bar()
		if bar == null or bar.max_value >= expected - 1.0:
			break
	_apply_page_scroll(index)


func _apply_page_scroll(index: int) -> void:
	if index < 0 or index >= _page_nodes.size() or _layout == _LAYOUT_SINGLE:
		return
	var vertical := _layout == _LAYOUT_V
	var view_len := _scroll.size.y if vertical else _scroll.size.x
	if view_len < 10.0:
		return
	# 用「页尺寸 × 当前缩放」算位置，而不是读 node.position —— 容器可能还没重排
	var page_start := _pages_box.position.y if vertical else _pages_box.position.x
	for i in index:
		page_start += (_page_sizes[i].y if vertical else _page_sizes[i].x) * _zoom
	var page_len := (_page_sizes[index].y if vertical else _page_sizes[index].x) * _zoom
	var cur := float(_scroll.scroll_vertical) if vertical else float(_scroll.scroll_horizontal)
	if page_start >= cur - 0.5 and page_start + page_len <= cur + view_len + 0.5:
		return
	var total := _holder.custom_minimum_size.y if vertical else _holder.custom_minimum_size.x
	var max_scroll := maxf(total - view_len, 0.0)
	if vertical:
		_scroll.scroll_vertical = int(clampf(page_start, 0.0, max_scroll))
	else:
		_scroll.scroll_horizontal = int(clampf(page_start, 0.0, max_scroll))
	# 上面这次赋值会触发 value_changed → _update_current_page；几何短暂不一时它可能改错 _page
	_page = index
	_update_nav()
	# 上面这次赋值会触发 value_changed → _update_current_page；几何短暂不一时它可能改错 _page
	_page = index
	_update_nav()


## 滚动后重新判定「当前页」：可见面积最大的那页；平分时看视口中心落在哪页。
## 只在**用户滚动**时调用（缩放/改窗口大小不应该改变「我正在看第几页」）。
func _update_current_page() -> void:
	var total := _page_nodes.size()
	if total == 0:
		_page = 0
		_update_nav()
		return
	var view := _scroll.get_global_rect()
	var center := view.position + view.size * 0.5
	var best := 0
	var best_area := -1.0
	for i in total:
		if not _page_nodes[i].visible:
			continue
		var rect := _page_nodes[i].get_global_rect()
		var inter := rect.intersection(view)
		var area := maxf(inter.size.x, 0.0) * maxf(inter.size.y, 0.0)
		if rect.has_point(center) and absf(area - best_area) <= 0.5:
			best = i                      # 两页各占一半时，取视口中心所在的那页
			best_area = area
		elif area > best_area + 0.5:
			best = i
			best_area = area
	_page = best
	_update_nav()


func _on_scroll_changed(_value: float) -> void:
	_update_current_page()


## 计算并应用当前缩放。`_fit_mode` 为 width/page 时按预览区尺寸算，manual 时用 _zoom。
func _apply_zoom() -> void:
	var has_pages := not _page_nodes.is_empty()
	for b in _zoom_buttons:
		b.disabled = not has_pages
	if not has_pages:
		_zoom_label.text = "—"
		return
	var avail := _scroll.size
	if _fit_mode != "manual" and avail.x > 40.0 and avail.y > 40.0:
		var pad := 18.0
		var base := _page_sizes[clampi(_page, 0, _page_sizes.size() - 1)]
		var zx := (avail.x - pad) / base.x
		var zy := (avail.y - pad) / base.y
		_zoom = zx if _fit_mode == "width" else minf(zx, zy)
	_zoom = clampf(_zoom, _ZOOM_MIN, _ZOOM_MAX)
	for i in _page_nodes.size():
		_page_nodes[i].custom_minimum_size = _page_sizes[i] * _zoom
	_reflow()
	_zoom_label.text = "%d%%" % int(round(_zoom * 100.0))
	_scroll_to_page(_page)                  # 缩放后仍然停在原来那一页


## 重算页容器尺寸与居中：内容比视口小就居中，比视口大就让它滚动。
func _reflow() -> void:
	if _page_nodes.is_empty():
		_holder.custom_minimum_size = Vector2.ZERO
		_update_nav()
		return
	var strip := Vector2.ZERO
	if _layout == _LAYOUT_SINGLE:
		var i := clampi(_page, 0, _page_nodes.size() - 1)
		strip = _page_sizes[i] * _zoom
	elif _layout == _LAYOUT_V:
		for i in _page_nodes.size():
			strip.x = maxf(strip.x, _page_sizes[i].x * _zoom)
			strip.y += _page_sizes[i].y * _zoom
	else:
		for i in _page_nodes.size():
			strip.x += _page_sizes[i].x * _zoom
			strip.y = maxf(strip.y, _page_sizes[i].y * _zoom)
	var avail := _scroll.size
	var extents := Vector2(maxf(strip.x, avail.x), maxf(strip.y, avail.y))
	_holder.custom_minimum_size = extents
	_pages_box.position = ((extents - strip) * 0.5).max(Vector2.ZERO)
	_pages_box.size = strip
	_update_nav()


func _set_fit(mode: String) -> void:
	_fit_mode = mode
	_apply_zoom()
	_save_config()


func _zoom_by(factor: float) -> void:
	if _page_nodes.is_empty():
		return
	if _fit_mode != "manual":
		_apply_zoom()          # 先把 fit 算出来的 _zoom 落到当前值
	_fit_mode = "manual"
	_zoom = clampf(_zoom * factor, _ZOOM_MIN, _ZOOM_MAX)
	_apply_zoom()
	_save_config()


## 页上的滚轮：Ctrl 缩放；Shift 横向滚；其余情况——上下拼接 / 页面比视口高 就交给
## ScrollContainer 原生竖滚，否则滚横向（单页/左右拼接时竖滚没有意义）。
func _on_page_gui_input(event: InputEvent, node: Control) -> void:
	if not (event is InputEventMouseButton) or not event.pressed:
		return
	var wheel := event as InputEventMouseButton
	var up := wheel.button_index == MOUSE_BUTTON_WHEEL_UP
	var down := wheel.button_index == MOUSE_BUTTON_WHEEL_DOWN
	if not up and not down:
		return
	if wheel.ctrl_pressed:
		_zoom_by(_ZOOM_STEP if up else 1.0 / _ZOOM_STEP)
		node.accept_event()
		return
	var tall := _holder.custom_minimum_size.y > _scroll.size.y + 1.0
	if not wheel.shift_pressed and (_layout == _LAYOUT_V or tall):
		return                                   # 交给 ScrollContainer 竖滚
	var dir := -1.0 if up else 1.0
	var max_scroll := maxf(_holder.custom_minimum_size.x - _scroll.size.x, 0.0)
	var step := maxf(_scroll.size.x * 0.12, 80.0)
	_scroll.scroll_horizontal = int(clampf(_scroll.scroll_horizontal + dir * step, 0.0, max_scroll))
	node.accept_event()


func _unhandled_key_input(event: InputEvent) -> void:
	if not (event is InputEventKey) or not event.pressed or event.echo:
		return
	if event.ctrl_pressed:
		match event.keycode:
			KEY_O:
				_drop.open_dialog()
			KEY_ENTER, KEY_KP_ENTER:
				_on_start_pressed()
			_:
				return
		get_viewport().set_input_as_handled()
		return
	match event.keycode:
		KEY_LEFT, KEY_PAGEUP:
			_flip_page(-1)
		KEY_RIGHT, KEY_PAGEDOWN:
			_flip_page(1)
		KEY_UP:
			_scroll_vertical_by(-0.25)
		KEY_DOWN:
			_scroll_vertical_by(0.25)
		KEY_EQUAL, KEY_PLUS, KEY_KP_ADD:
			_zoom_by(_ZOOM_STEP)
		KEY_MINUS, KEY_KP_SUBTRACT:
			_zoom_by(1.0 / _ZOOM_STEP)
		_:
			return
	get_viewport().set_input_as_handled()


## ↑/↓：按视口高度的比例竖向滚动（放大后看细节、上下拼接时都能用）。
func _scroll_vertical_by(ratio: float) -> void:
	var max_scroll := maxf(_holder.custom_minimum_size.y - _scroll.size.y, 0.0)
	var step := maxf(_scroll.size.y * absf(ratio), 40.0) * signf(ratio)
	_scroll.scroll_vertical = int(clampf(_scroll.scroll_vertical + step, 0.0, max_scroll))


# ================================================================ 参数 / 配置

func _collect_params() -> Dictionary:
	var args := {}
	var ts := str(_time_sig.get_item_metadata(_time_sig.selected))
	if ts != "":
		args["time_sig"] = ts
	var key_spec := _key_spec.text.strip_edges()
	if key_spec != "":
		args["key_spec"] = key_spec
	args["hand_split_method"] = str(_hand_method.get_item_metadata(_hand_method.selected))
	args["hand_split"] = int(_hand_split_spin.value)
	args["cluster_window"] = snappedf(_cluster_spin.value, 0.1)
	# 八音盒是独立处理路径：仍把 music_box 原样发过去，其它参数即使带着也会被后端忽略。
	args["music_box"] = _music_box_on()
	args["staccato"] = _staccato_sw.is_pressed() if _staccato_sw else true
	args["slurs"] = _slurs_sw.is_pressed() if _slurs_sw else true
	args["arpeggio"] = _arpeggio_sw.is_pressed() if _arpeggio_sw else true
	for key in ["accents", "dynamics", "ottava", "clef_changes"]:
		if _extra_sw.has(key):
			args[key] = _extra_sw[key].is_pressed()
	if _octave_clef_sw:
		args["octave_clef"] = _octave_clef_sw.is_pressed()
	return args


## 八度谱号是「谱号变化」的子选项：谱号变化关掉时禁用并强制关。
func _sync_octave_clef_sw() -> void:
	if _octave_clef_sw == null or not _extra_sw.has("clef_changes"):
		return
	var clef_on: bool = _extra_sw["clef_changes"].is_pressed()
	var locked: bool = _busy_kind != "" or _music_box_on()
	_octave_clef_sw.disabled = locked or not clef_on
	# 八音盒模式下只置灰、不改值：关掉模式后用户原来的选择要原样回来。
	if not clef_on and not _music_box_on():
		_octave_clef_sw.set_pressed_no_signal(false)


## 八音盒模式是否开启（控件还没建好时按关闭处理）。
func _music_box_on() -> bool:
	return _music_box_sw != null and _music_box_sw.is_pressed()


## 参数改动：记忆 + 必要时自动「只重新记谱」刷新预览。
func _on_params_changed() -> void:
	if _loading:
		return
	_update_advanced_visibility()
	_update_actions()          # 八音盒模式下把所有转谱参数置灰 / 解除置灰
	_save_config()
	if _midi_path == "" or _busy_kind != "":
		return
	if _auto_preview.is_pressed():
		_renotate_timer.start()


func _update_advanced_visibility() -> void:
	# 分界音只对 dp 有意义，聚类窗口只对 cluster 有意义 —— 只显示当前算法用得上的那个
	var cluster := str(_hand_method.get_item_metadata(_hand_method.selected)) == "cluster"
	_row_hand_split.visible = not cluster
	_row_cluster.visible = cluster


func _on_renotate_timer_timeout() -> void:
	if _busy_kind == "" and _midi_path != "":
		_request_renotate(false)


func _select_option_text(option: OptionButton, text: String) -> void:
	for i in option.item_count:
		if option.get_item_text(i) == text:
			option.select(i)
			return


func _select_option_meta(option: OptionButton, meta: String) -> void:
	for i in option.item_count:
		if str(option.get_item_metadata(i)) == meta:
			option.select(i)
			return


func _load_config() -> void:
	var c := AppShell.config
	_select_option_text(_time_sig, str(c.get_value(_CFG, "time_sig", "自动")))
	_key_spec.text = str(c.get_value(_CFG, "key_spec", ""))
	_select_option_meta(_hand_method, str(c.get_value(_CFG, "hand_split_method", "dp")))
	_hand_split_spin.value = float(c.get_value(_CFG, "hand_split", 60))
	_cluster_spin.value = float(c.get_value(_CFG, "cluster_window", 4.0))
	if _music_box_sw:
		_music_box_sw.set_pressed_no_signal(bool(c.get_value(_CFG, "music_box", false)))
	if _staccato_sw:
		_staccato_sw.set_pressed_no_signal(bool(c.get_value(_CFG, "staccato", true)))
	if _slurs_sw:
		_slurs_sw.set_pressed_no_signal(bool(c.get_value(_CFG, "slurs", true)))
	if _arpeggio_sw:
		_arpeggio_sw.set_pressed_no_signal(bool(c.get_value(_CFG, "arpeggio", true)))
	for key in _extra_sw:
		_extra_sw[key].set_pressed_no_signal(bool(c.get_value(_CFG, key, false)))
	if _octave_clef_sw:
		_octave_clef_sw.set_pressed_no_signal(bool(c.get_value(_CFG, "octave_clef", false)))
	_auto_preview.set_pressed_no_signal(bool(c.get_value(_CFG, "auto_preview", true)))
	_fit_mode = str(c.get_value(_CFG, "fit_mode", "page"))
	_zoom = float(c.get_value(_CFG, "zoom", 1.0))
	_layout = str(c.get_value(_CFG, "layout", _LAYOUT_H))
	if _layout != _LAYOUT_SINGLE and _layout != _LAYOUT_H and _layout != _LAYOUT_V:
		_layout = _LAYOUT_H
	_pages_box.vertical = (_layout == _LAYOUT_V)
	_sync_layout_buttons()
	_update_advanced_visibility()
	_sync_octave_clef_sw()

	var last_audio := str(c.get_value(_CFG, "last_audio", ""))
	if last_audio != "" and FileAccess.file_exists(last_audio):
		_drop.set_path(last_audio, false)
		_file_info.text = _describe_file(last_audio)
		_out_dir = last_audio.get_base_dir()
		_out_label.text = "输出到：%s" % _out_dir
		_out_label.visible = true


func _describe_file(path: String) -> String:
	if not FileAccess.file_exists(path):
		return "%s（文件不存在）" % path.get_file()
	var size := 0
	var f := FileAccess.open(path, FileAccess.READ)
	if f != null:
		size = f.get_length()
		f.close()
	return "%s · %s · %s" % [path.get_file(), _fmt_size(size), path.get_extension().to_upper()]


## 配置落盘防抖：参数连点时不要每次都写盘。
func _save_config(immediate := false) -> void:
	if _loading:
		return
	if immediate:
		_write_config()
	else:
		_config_timer.start()


func _write_config() -> void:
	if _loading or _time_sig == null:
		return
	var c := AppShell.config
	c.set_value(_CFG, "time_sig", _time_sig.get_item_text(_time_sig.selected))
	c.set_value(_CFG, "key_spec", _key_spec.text.strip_edges())
	c.set_value(_CFG, "hand_split_method", str(_hand_method.get_item_metadata(_hand_method.selected)))
	c.set_value(_CFG, "hand_split", int(_hand_split_spin.value))
	c.set_value(_CFG, "cluster_window", snappedf(_cluster_spin.value, 0.1))
	if _music_box_sw:
		c.set_value(_CFG, "music_box", _music_box_sw.is_pressed())
	if _staccato_sw:
		c.set_value(_CFG, "staccato", _staccato_sw.is_pressed())
	if _slurs_sw:
		c.set_value(_CFG, "slurs", _slurs_sw.is_pressed())
	if _arpeggio_sw:
		c.set_value(_CFG, "arpeggio", _arpeggio_sw.is_pressed())
	for key in _extra_sw:
		c.set_value(_CFG, key, _extra_sw[key].is_pressed())
	if _octave_clef_sw:
		c.set_value(_CFG, "octave_clef", _octave_clef_sw.is_pressed())
	c.set_value(_CFG, "auto_preview", _auto_preview.is_pressed())
	c.set_value(_CFG, "fit_mode", _fit_mode)
	c.set_value(_CFG, "zoom", _zoom)
	c.set_value(_CFG, "layout", _layout)
	c.set_value(_CFG, "last_audio", _drop.path)
	AppShell.save_config()


# ================================================================ 业务动作

func _audio_problem(path: String) -> String:
	if path.is_empty():
		return "请先选择音频文件（拖入，或点「选择文件…」）"
	if not FileAccess.file_exists(path):
		return "文件不存在：%s" % path
	if not _is_audio(path):
		return "不支持的文件类型（%s），请用 wav / mp3 / flac / m4a / ogg" % path.get_extension()
	return ""


func _on_file_changed(path: String) -> void:
	var p := path.strip_edges()
	if p.is_empty():
		_file_info.text = "尚未选择音频"
		_update_actions()
		return
	_file_info.text = _describe_file(p)
	_out_dir = p.get_base_dir()
	_out_label.text = "输出到：%s" % _out_dir
	_out_label.visible = true
	if not _is_audio(p):
		_log("这个扩展名不在支持列表里：%s" % p.get_extension(), "warn")
	else:
		_log("已选择音频：%s" % p.get_file(), "info")
	# 换了另一条音频：上一份结果的预览/保存按钮就不该再摆在那儿（文件都还在磁盘上）
	if _result_audio != "" and p != _result_audio and _busy_kind == "":
		_reset_result()
		_log("已换音频：点「开始转谱」生成新乐谱", "info")
	elif _result_audio == "":
		_set_info("尚未转谱")          # 选好文件后，把「请先选择音频」之类的提醒收掉
	_save_config()
	_update_actions()


## 清空「上一条音频的结果」（预览 + 可复用的 MIDI/乐谱），不动磁盘上已生成的文件。
func _reset_result() -> void:
	_result_audio = ""
	_midi_path = ""
	_xml_path = ""
	_preview_dirty = false
	_page = 0
	_load_pages(PackedStringArray())
	_placeholder.text = _PLACEHOLDER_EMPTY
	_placeholder.visible = true
	_set_info("尚未转谱")
	_apply_zoom()
	_update_nav()
	_update_actions()


func _on_start_pressed() -> void:
	if _busy_kind != "":
		return
	var audio := _drop.path.strip_edges()
	var problem := _audio_problem(audio)
	if problem != "":
		_show_problem(problem)
		return
	if not NetClient.is_open():
		_show_problem("后端未连接（正在自动拉起，稍等几秒再试；也可以点左下角「重连」）")
		return

	_save_config(true)
	var args := _collect_params()
	args["audio"] = audio
	_pending_audio = audio
	_out_dir = audio.get_base_dir()
	_out_label.text = "输出到：%s" % _out_dir
	_out_label.visible = true
	_begin_busy("transcribe", "正在转谱（首次需加载模型）…")
	_set_info("正在转谱…（首次约 20~40 秒）")
	NetClient.send_command("transcribe", args)
	_log("提交转谱：%s" % audio.get_file(), "info")


func _on_renotate_pressed() -> void:
	_request_renotate(false)


func _on_save_pressed() -> void:
	_request_renotate(true)


## 只重新记谱（不重新识别音频）。`save=true` 覆盖最终乐谱，否则只更新预览。
func _request_renotate(save: bool) -> void:
	if _busy_kind != "":
		return
	if _midi_path == "":
		_show_problem("还没有可复用的 MIDI：请先「开始转谱」一次")
		return
	if not FileAccess.file_exists(_midi_path):
		_show_problem("缓存的 MIDI 不见了：请重新转谱")
		return
	if not NetClient.is_open():
		_show_problem("后端未连接，无法重新记谱")
		return

	_save_config(true)
	var args := _collect_params()
	args["midi"] = _midi_path
	args["audio"] = _drop.path.strip_edges()   # 后端重启过时用它补算节拍（仍不跑 AMT）
	args["save"] = save
	_begin_busy("renotate", "正在重新记谱…")
	_set_info("正在重新记谱…（约 1~2 秒）")
	_log("重新记谱并保存…" if save else "重新记谱（仅预览）…", "info")
	NetClient.send_command("renotate", args)


func _on_open_dir_pressed() -> void:
	if _out_dir == "":
		return
	var err := OS.shell_open(_out_dir)
	if err != OK:
		_log("打开目录失败（err=%d）：%s" % [err, _out_dir], "error")


func _on_open_musescore_pressed() -> void:
	if _xml_path == "":
		return
	if not FileAccess.file_exists(_xml_path):
		_show_problem("乐谱文件不存在：%s" % _xml_path)
		return
	if not NetClient.is_open():
		_show_problem("后端未连接，无法启动 MuseScore")
		return
	NetClient.send_command("open_musescore", {"musicxml": _xml_path})
	_log("请后端用 MuseScore 打开：%s" % _xml_path.get_file(), "info")


func _on_retry_backend() -> void:
	_log("请求重新拉起后端…", "info", "网络")
	NetClient.connect_to()
	BackendLauncher.ensure_running(true)


func _on_window_files_dropped(files: PackedStringArray) -> void:
	# 整个窗口都能接住音频（FileDropBox 只认自己框内）。框内的那份由它自己处理，
	# 这里重复写同一个路径不会触发 path_changed，所以不用去重。
	for f in files:
		if _is_audio(f):
			_drop.set_path(f)
			return
	if files.is_empty():
		return
	if _drop.get_global_rect().has_point(get_global_mouse_position()):
		return   # 框内拖放由 FileDropBox 处理，它接受任意文件
	_log("拖入的文件不是支持的音频类型：%s" % files[0].get_file(), "warn")


# ================================================================ 进行中状态
#
# 进度条：后端只在阶段之间报进度（AMT 那 20~30 秒是黑盒），所以这里自己做一个
# **平滑的估算**：每个阶段从当前值出发，用指数曲线逼近该阶段的上限，看着一直往前走；
# 收到后端的真实阶段值就跳到真实值并换下一段上限。不显示百分比文字，只显示阶段名 + 整秒。

func _begin_busy(kind: String, label: String) -> void:
	_busy_kind = kind
	_busy_label = label
	_busy_started_ms = Time.get_ticks_msec()
	_prog_value = 0.0
	_prog_cap = 50.0            # 不确定阶段最多爬到 50%，剩下的等真实值
	_prog_from = 0.0
	_prog_stage_ms = _busy_started_ms
	_progress.visible = true
	_progress.value = 0.0
	_progress_label.visible = true
	_progress_label.text = label
	_busy_timer.start()
	_update_actions()


func _end_busy() -> void:
	if _busy_kind == "":
		return
	_busy_kind = ""
	_busy_timer.stop()
	_progress.visible = false
	_progress.value = 0.0
	_progress_label.visible = false
	_update_actions()


func _tick_busy() -> void:
	if _busy_kind == "":
		return
	var secs := float(Time.get_ticks_msec() - _busy_started_ms) / 1000.0
	_progress_label.text = "%s　%d 秒" % [_busy_label, roundi(secs)]
	_advance_progress_estimate()


## 指数逼近期望值（tau 越大爬得越慢），永远爬不到上限，视觉上「一直在走」。
func _advance_progress_estimate() -> void:
	var t := float(Time.get_ticks_msec() - _prog_stage_ms) / 1000.0
	var frac := 1.0 - exp(-t / 12.0)
	var target := _prog_from + (_prog_cap - _prog_from) * frac
	target = minf(target, _prog_cap - 0.5)
	if target > _prog_value:
		_prog_value = maxf(_prog_value, target)
		_progress.value = _prog_value


## 后端报了一个阶段值：跳到真实值，并把下一段上限设成「再往前 12%」。
func _set_progress_stage(value: float) -> void:
	_prog_value = maxf(_prog_value, clampf(value, 0.0, 100.0))
	_prog_cap = minf(100.0, _prog_value + 12.0)
	_prog_from = _prog_value
	_prog_stage_ms = Time.get_ticks_msec()
	_progress.value = _prog_value


func _update_actions() -> void:
	var busy := _busy_kind != ""
	_start_button.disabled = busy
	_start_button.text = "正在转谱…" if _busy_kind == "transcribe" else "开始转谱"
	_renotate_button.disabled = busy or _midi_path == ""
	_renotate_button.text = "正在重新记谱…" if _busy_kind == "renotate" else "应用参数并刷新预览"
	_save_button.visible = _preview_dirty
	_save_button.disabled = busy
	_dirty_label.visible = _preview_dirty
	_open_dir_button.disabled = _out_dir == ""
	_open_ms_button.disabled = _xml_path == ""

	# 进行中 / 八音盒模式时锁住参数：前者防止「正在跑的这版」和界面参数对不上，
	# 后者因为八音盒走完全不同的编配流程，这些参数根本不参与。
	var locked := busy or _music_box_on()
	if _music_box_sw:
		_music_box_sw.disabled = busy
	_time_sig.disabled = locked
	_key_spec.editable = not locked
	_hand_method.disabled = locked
	_hand_split_spin.editable = not locked
	_cluster_spin.editable = not locked
	if _staccato_sw:
		_staccato_sw.disabled = locked
	if _slurs_sw:
		_slurs_sw.disabled = locked
	if _arpeggio_sw:
		_arpeggio_sw.disabled = locked
	for key in _extra_sw:
		_extra_sw[key].disabled = locked
	if _advanced:
		_advanced.disabled = locked
	if _marks:
		_marks.disabled = locked
	_auto_preview.disabled = busy
	if _music_box_hint:
		_music_box_hint.visible = _music_box_on()
	_sync_octave_clef_sw()


# ================================================================ 结果展示

func _format_result(payload: Dictionary, prefix := "") -> String:
	var parts := PackedStringArray()
	var tempo: Variant = payload.get("tempo")
	if tempo != null:
		parts.append("♩ = %.1f" % float(tempo))
	var meta: Variant = payload.get("meta")
	if meta is Dictionary and not meta.is_empty():
		var beats := int(meta.get("beats", 0))
		var beat_type := int(meta.get("beat_type", 0))
		if beats > 0 and beat_type > 0:
			parts.append("%d/%d" % [beats, beat_type])
		if meta.has("key_fifths"):
			var fifths := int(meta["key_fifths"])
			if fifths == 0:
				parts.append("无升降号")
			elif fifths > 0:
				parts.append("调号 %d♯" % fifths)
			else:
				parts.append("调号 %d♭" % -fifths)
		var measures := int(meta.get("measures", 0))
		if measures > 0:
			parts.append("%d 小节" % measures)
	if not _pages.is_empty():
		parts.append("%d 页" % _pages.size())
	var elapsed: Variant = payload.get("elapsed")
	if elapsed != null:
		parts.append("用时 %d 秒" % roundi(float(elapsed)))
	var text := " · ".join(parts) if not parts.is_empty() else "完成"
	return (prefix + text) if prefix != "" else text


func _on_done(payload: Dictionary) -> void:
	_end_busy()
	_result_audio = _pending_audio if _pending_audio != "" else _drop.path.strip_edges()
	_midi_path = str(payload.get("midi", ""))
	_xml_path = str(payload.get("musicxml", ""))
	if _xml_path != "":
		_out_dir = _xml_path.get_base_dir()
	elif _midi_path != "":
		_out_dir = _midi_path.get_base_dir()
	_preview_dirty = false
	_fit_mode = "page"            # 新结果从「整页」开始看：宽屏下一眼能看到 1~2 页
	_apply_pngs(payload)
	_set_info(_format_result(payload))
	_out_label.text = "输出到：%s" % _out_dir
	_out_label.visible = _out_dir != ""
	_log("MusicXML：%s" % _xml_path.get_file(), "info")
	_log("MIDI：%s" % _midi_path.get_file(), "info")
	if _pages.is_empty():
		_log("没有预览图（MuseScore 缺失或渲染失败）", "warn")
	_update_actions()


func _on_notation_done(payload: Dictionary) -> void:
	_end_busy()
	var saved := bool(payload.get("saved", false))
	_xml_path = str(payload.get("musicxml", _xml_path))
	if _xml_path != "":
		_out_dir = _xml_path.get_base_dir()
	_preview_dirty = not saved
	_apply_pngs(payload, true)    # 调参刷新时保持当前页，别把人从第 3 页拽回第 1 页
	_set_info(_format_result(payload, "已保存 · " if saved else "预览 · "))
	_out_label.text = "输出到：%s" % _out_dir
	_out_label.visible = _out_dir != ""
	if saved:
		_log("已保存：%s" % _xml_path.get_file(), "ok")
	_update_actions()


func _on_progress(payload: Dictionary) -> void:
	var label := str(payload.get("label", ""))
	var value := int(payload.get("value", -1))
	if _busy_kind == "":
		# 兜底：没收到 ack 就先开始了（后端主动推的进度）
		_begin_busy("transcribe", label)
	if label != "":
		_busy_label = label
	if value >= 0:
		_set_progress_stage(float(value))
	_tick_busy()


func _on_error(payload: Dictionary) -> void:
	var message := str(payload.get("message", "未知错误"))
	_end_busy()
	_log("失败：%s" % message, "error", "后端")
	var short := message if message.length() <= 200 else message.substr(0, 200) + "…"
	_set_info("失败：%s" % short, "error")


# ================================================================ 网络 / 后端状态

func _on_connected() -> void:
	NetClient.send_json({"type": "hello"})
	_status_chip.text = "已连接后端"
	_status_chip.theme_type_variation = "StatusOk"
	_retry_button.visible = false
	_log("已连接后端，可以开始转谱。", "ok", "网络")
	_update_actions()


func _on_disconnected() -> void:
	var was_busy := _busy_kind != ""
	_end_busy()
	_status_chip.text = "后端已断开"
	_status_chip.theme_type_variation = "StatusError"
	_retry_button.visible = true
	_log("与后端断开连接。", "warn", "网络")
	if was_busy:
		_set_info("后端断开，任务中断", "error")
	_update_actions()


func _on_backend_status(text: String, level: String) -> void:
	_status_chip.tooltip_text = text
	match level:
		"ok":
			_status_chip.text = "已连接后端"
			_status_chip.theme_type_variation = "StatusOk"
			_retry_button.visible = false
		"error":
			_status_chip.text = "后端未连接"
			_status_chip.theme_type_variation = "StatusError"
			_retry_button.visible = true
			_log(text, "error", "后端")
		_:
			_status_chip.text = "正在连接后端"
			_status_chip.theme_type_variation = "StatusWarn"
			_retry_button.visible = true


func _on_backend_failed(reason: String) -> void:
	_log("后端没起来：%s" % reason, "error", "后端")
	_set_info("后端没起来：看 Godot 控制台/后端日志里的 Python 报错，或点左下角「重连」", "error")


func _on_clients(count: int) -> void:
	if count != _last_clients:
		_last_clients = count
		if count > 1:
			_log("共 %d 个窗口连接后端" % count, "info", "网络")


func _on_data(payload: Variant) -> void:
	if typeof(payload) != TYPE_DICTIONARY:
		return
	var msg: Dictionary = payload
	match str(msg.get("type", "")):
		"a2s_log":
			_log(str(msg.get("message", "")), str(msg.get("level", "info")), "后端")
		"a2s_progress":
			_on_progress(msg)
		"a2s_done":
			_on_done(msg)
		"a2s_notation_done":
			_on_notation_done(msg)
		"a2s_error":
			_on_error(msg)
		"clients":
			_on_clients(int(msg.get("count", 1)))
		"hello_ack", "ack":
			pass
