class_name TitledGroup
extends PanelContainer
## 带标题控件组（对应 PyQt-SiliconUI 的 SiTitledWidgetGroup / SiPanelCard）。
## 顶部标题（CardTitle 语义样式）+ 下方内容容器 content，卡片外观由主题 PanelContainer 面板提供。
##
## 用法：
##   var g := TitledGroup.new()
##   g.title = "通信参数"
##   g.content.add_child(your_control)
## 需要把状态文字放在标题右边时，往 header 里追加（标题行右侧，同一水平线）：
##   g.header.add_child(status_label)

@export var title := "标题":
	set(v):
		title = v
		if _title_label:
			_title_label.text = v

var _title_label: Label
var _content: VBoxContainer
var _header: HBoxContainer

var content: Control:
	get:
		return _content

## 标题行右侧的扩展区：标题在左，追加的控件从这里往后排（通常给状态文字用）。
var header: HBoxContainer:
	get:
		return _header


func _init() -> void:
	# 子节点在 _init 里构建，保证 new() 之后即可访问 content / header（无需等进入场景树）。
	var vb := VBoxContainer.new()
	vb.add_theme_constant_override("separation", int(ThemePalette.PAD_CARD_V))
	add_child(vb)

	# 标题独占一行时就是一个普通 Label；加 header 里的控件后，标题行会与它们同高对齐。
	_header = HBoxContainer.new()
	_header.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	vb.add_child(_header)

	_title_label = Label.new()
	_title_label.text = title
	_title_label.theme_type_variation = "CardTitle"
	_title_label.vertical_alignment = VERTICAL_ALIGNMENT_CENTER
	_header.add_child(_title_label)

	_content = VBoxContainer.new()
	_content.add_theme_constant_override("separation", 6)
	vb.add_child(_content)
