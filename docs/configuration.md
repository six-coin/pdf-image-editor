# 配置与数据格式

程序只有一个配置文件 `app.json`，放在**数据目录**里（默认 `%PROGRAMDATA%\six-coin\pdf-image-editor`），UTF-8 编码的 JSON。写入使用「临时文件 + `os.replace`」的原子替换，中途崩溃不会留下写了一半的文件。

| 位置 | 内容 |
|---|---|
| `<数据目录>\app.json` | 设置 |
| `<数据目录>\pdfs\` | 打开对话框的默认目录 |
| `<数据目录>\backup\` | 就地保存前的备份，`YYYYMMDD-原标题.bak.pdf`；同名时排号成 `.bak1.pdf`、`.bak2.pdf`… |
| `%LOCALAPPDATA%\six-coin\pdf-image-editor\data-dir.txt` | 数据目录指针，改目录后写这里 |
| `%LOCALAPPDATA%\six-coin\pdf-image-editor\logs\` | 日志 |
| `%TEMP%\six-coin\pdf-image-editor\` | 外部编辑的临时目录 |

数据目录在设置页「关于」里改：左边输入框，右边「更改」「重置」。落点自动补上 `pdf-image-editor`，并且**当场**建目录、写一次探针文件——路径打错、盘符不存在、没有写权限都在点按钮的这一刻报错，不会留到重启变成一个没人看见的警告。校验通过后写进 `data-dir.pending`，**重启后**把旧目录的内容**复制**过去再改指针：同名文件保留目标那一份，同名目录按层合并。复制不成功（目标不可用、文件被占用）就什么都不动、保留标记，设置页写明原因，下次启动再试；复制成功之后才删掉旧目录。**只读文件照搬不误**：复制保留原属性，删旧目录时先清掉只读位再删，所以从光盘或别人机器上拷来的只读 PDF 不会把整次搬迁卡在第一个文件上。改完直接点输入框下面的「立即重启」，由程序自己拉起新进程。

指针文件 `data-dir.txt` 是权威：只有用户选新目录时才做「补项目代号」的规范化，历史指针原样沿用。把指针改写成它自己的子目录，等于要求把目录搬进自己里面，永远搬不成。

首次启动时若文件不存在，会自动生成一份可用的默认内容。手改坏了不会静默重建，而是抛 `ConfigError`、弹窗指出文件名并退出——静默重建会把用户数据洗掉。

## 1. `app.json`

```json
{
    "language": "zh-CN",
    "theme": "light",
    "undo_limit": 100,
    "render_dpi_cap": 300,
    "preprocess_threshold": 227,
    "table_min_span": 170,
    "trim_threshold": 227,
    "show_guides": true,
    "show_inspector": true,
    "eight_handles": true,
    "keybindings": {
        "global": { "save": "Ctrl+S" },
        "split": { "split_keep": "1" }
    },
    "log_level": "INFO",
    "log_cleanup": true,
    "log_retention_days": 30,
    "backup_retention_days": 30,
    "reference": {
        "left_mm": [10.0],
        "top_mm": [10.0],
        "right_mm": [10.0, 50.0],
        "bottom_mm": [10.0]
    },
    "align": {
        "left_mm": [10.0, 85.0],
        "top_mm": [10.0],
        "right_mm": [10.0, 50.0],
        "bottom_mm": [10.0]
    },
    "text_font": "msyh",
    "text_size_px": 14,
    "text_color": "blue",
    "text_width_mm": 45.0,
    "text_line_height": 1.15,
    "text_default": "",
    "open_dir": "",
    "highlight_height_px": 15,
    "highlight_color": "yellow"
}
```

| 字段 | 类型 | 默认 | 取值与行为 |
|---|---|---|---|
| `language` | 字符串 | 系统语言 | `app/locales` 下已有的语言代码；没有匹配或无法识别时回退 `en-US` |
| `theme` | 字符串 | 系统主题 | `light` / `dark`，没有 `system`；首次启动读一次系统偏好，之后以文件里的值为准 |
| `undo_limit` | 整数 | `100` | 10–500，越界夹取；非数字回退 100 |
| `render_dpi_cap` | 整数 | `300` | 96–400，越界夹取；页面位图的渲染上限，调低省内存但放大后发虚 |
| `preprocess_threshold` | 整数 | `227` | 0–255，越界夹取；黑白化时亮于该值的像素压成纯白 |
| `table_min_span` | 整数 | `170` | 20–340，越界夹取；表格框线的最短长度（px），短于它的笔画不当作表格线 |
| `trim_threshold` | 整数 | `227` | 64–255，越界夹取；裁白边的灰度阈值，灰度不低于它的像素算白。默认与 `preprocess_threshold` 一致（预处理会丢弃的那个值） |
| `show_guides` | 布尔 | `true` | 画布上的页边距参考线 |
| `show_inspector` | 布尔 | `true` | 右侧属性栏是否展开 |
| `eight_handles` | 布尔 | `true` | 选中图片时显示八个手柄（四角 + 四边中点）；关掉只留四角 |
| `open_dir` | 字符串 | `""` | 本次运行第一次打开文件时对话框的起始目录；之后的打开/导入沿用本次运行最后一次选中文件所在目录（只存在内存里，不写回配置）。空字符串表示数据目录下的 `pdfs/`。目录不存在时回退 `pdfs/`，路径可以是文件（取父目录） |
| `keybindings` | 对象 | `{}` | 见 1.1 |
| `log_level` | 字符串 | `INFO` | `DEBUG` / `INFO` / `WARNING` / `ERROR`，认不出来的值回退 `INFO`。改完立刻生效，日志仍写在同一个文件里 |
| `log_cleanup` | 布尔 | `true` | 为真时在启动与保存这三项设置时清空过期日志，为假时一条都不删 |
| `log_retention_days` | 整数 | `30` | 1–365，越界夹取，非数字回退 30；`log_cleanup` 为假时不起作用 |
| `backup_retention_days` | 整数 | `30` | 1–3650，越界夹取，非数字回退 30；启动时删掉 `backup\` 里修改时间早于这个天数的备份 |
| `reference.left_mm` 等 | 数字列表 | `[10] / [10] / [10, 50] / [10]` | 每项 0–300，越界夹取；每边可以有任意多条参考线（上限 12），读的时候升序去重。也接受 `"10, 50"` 这样的字符串 |
| `align.left_mm` 等 | 数字列表 | `[10, 85] / [10] / [10, 50] / [10]` | 结构、取值范围与解析规则同 `reference`；这是移动元素时用来吸附的对齐线。默认就是五条参考线再加左边 85mm，平时不画出来 |
| `text_font` | 字符串 | `msyh` | `msyh` / `simsun` / `simfang` / `simkai` / `simhei` / `times`；新建文本框的默认字体 |
| `text_size_px` | 整数 | `14` | 6–200，越界夹取；字号单位是 px（1px = 0.75pt，与 Edge 的批注一致），只能是整数 |
| `text_color` | 字符串 | `blue` | `blue` / `red` / `green` / `black`；新建文本框的默认颜色 |
| `text_width_mm` | 数字 | `45` | 10–300，越界夹取；新建文本框的默认宽度（毫米） |
| `text_line_height` | 数字 | `1.15` | 0.8–6，越界夹取；行高是字号的倍数，允许两位小数 |
| `text_default` | 字符串 | `""` | 新建文本框时自动填入的文本；空字符串表示不填。保留前导/尾随空格；新建时按住 Ctrl 可跳过 |
| `highlight_height_px` | 整数 | `15` | 4–200，越界夹取；荧光带的默认高度（px） |
| `highlight_color` | 字符串 | `yellow` | 固定 `yellow`；其它值在读取时归一为黄色。荧光笔只有黄色一种 |

说明：

- 布尔字段除 `true` / `false` 外也接受 `1` / `0`、`"true"` / `"yes"` / `"on"`，手改文件时不必纠结写法。
- `NaN` 视为非法数字，回退默认值。
- 参考线与对齐线的列表里逐项夹取、去重、升序；整条都解析不出数字就退回默认值，不会把这一边清空。
- `reference` 与 `align` 是两份独立配置：改参考线不会动对齐线，反之亦然。
- **未知键原样保留**：手改文件时加的自定义字段不会在保存时被丢掉。
- `keybindings` 为空对象表示「全部用前端内置的默认键位」，用户改过才会写进来。

### 1.1 `keybindings`

两层结构：`{作用域: {命令: 组合键}}`。

| 作用域 | 包含 |
|---|---|
| `global` | 打开、保存、另存为、导出、撤销、重做、删除、全选（当前页）、粘贴、缩放、切分、置顶/置底、外部编辑、设置、属性栏开关 |
| `split` | 仅保留此格、提取此格、按格切分、撤销上一刀、退出分割 |

- 组合键形如 `Ctrl+Shift+S`、`E`、`Delete`，修饰键顺序固定 `Ctrl+Alt+Shift+Win`。
- 只接受非空字符串；其他类型（数字、`null`、纯空格）整条丢弃，回落到默认键位。
- 组合键由前端用 `event.code` 归一化，所以 `Ctrl+Shift+S` 与 `Ctrl+S` 不会因为 Shift 改变字符而混淆。
- 同一作用域里重复的组合键在设置面板当场拦下，不会写进文件。

## 2. 校验时机

| 时机 | 检查内容 |
|---|---|
| 读取 | 顶层必须是对象；语言与主题必须在允许集合里；数字夹取范围；键位表过滤非法项 |
| 保存前 | 先归一化（夹取、过滤、补默认），再原子写入 |
| 启动 | `EditorApi()` 构造时读一次，损坏就在这里抛 `ConfigError` |

## 3. 语言包

`app/locales/{语言代码}.json` 是扁平的键值表，**文件名就是语言代码**：

```json
{
  "app.title": "PDF 图像编辑器",
  "page.indicator": "第 {current} 页 / 共 {total} 页"
}
```

- 键名点分小写，形如 `<域>.<对象>_<属性>`：`toolbar.save`、`save.warning_page`、`error.pdf_open`。
- `{name}` 形式的占位符由 `i18n.t("键", name=值)` 填充；占位符对不上时原样返回模板，不抛异常。
- 其他语言缺键时回退 `zh-CN`；再缺返回键名本身，界面不会崩，但会露出裸键——所以 `tests/test_i18n.py` 强制两份语言的键集合完全相等。
- 语言在设置里的显示名来自语言包自己的 `language.name` 键（文件第一个键，用该语言自己的文字书写，如 `简体中文 (中国)` / `English (US)`），程序里没有硬编码的名称表。
- 前端拿到的是**合并后的整张表**（默认语言打底 + 当前语言覆盖），因为前端没有回退逻辑。

新增一种语言的步骤见 [extending.md](extending.md)。

## 4. 日志

`%LOCALAPPDATA%\six-coin\pdf-image-editor\logs\main_*.log`，每次启动新建一个，文件名带启动时间。

- 级别取 `log_level`，`DEBUG` / `INFO` / `WARNING` / `ERROR`。
- 单文件超过 5 MB 轮转。
- 清空：`log_cleanup` 打开时，启动与保存这三项设置时删掉超过 `log_retention_days` 天的 `*.log`。
- 格式：`[级别] [YYYY-MM-DD HH:MM:SS] 消息`。
- 不打印局部变量：只格式化调用方给出的参数，避免把路径、密钥一类内容带出去。
- 第三方库（`http.server`、PyMuPDF 等）的标准库 `logging` 输出走同一个根记录器，`pythonw` 下不会丢。
- 未捕获异常由 `sys.excepthook` / `threading.excepthook` 记录后弹原生窗口，窗口里给出错误、时间与日志文件路径。

日志路径永远是绝对路径，由 `app/paths.py::LOG_DIR` 决定。

「自动清空」不靠轮转：轮转只在文件涨到 5 MB 时触发，日志目录一直没涨到就永远不清。启动时扫一遍 `logs\*.log`，按修改时间删；另一个进程正开着的文件删不掉，跳过，下次启动再试。

### 4.1 右键菜单

设置页「右键菜单」一节控制两个资源管理器动词。它们不在 `app.json` 里，注册表才是唯一真相：

```
HKCU\Software\Classes\SystemFileAssociations\.pdf\shell\PdfImageEditor.Open
HKCU\Software\Classes\SystemFileAssociations\.pdf\shell\PdfImageEditor.Preprocess
```

- `command` 的值是 `"<pythonw>" "<程序目录>\app\entries\main.pyw" "%1"`；预处理那条多一个 `--preprocess`。
- 只写当前用户，不需要管理员权限；注销只删这两个键，不动 `.pdf` 的其它关联。
- 菜单文案在注册时按当前界面语言写入，切语言时会重写已注册项。
- 程序路径变了（换目录、换虚拟环境）时，重新开关一次即可指向新位置。

## 5. 运行期目录

| 目录 | 内容 | 位置 |
|---|---|---|
| 数据目录 | `app.json`、`pdfs/`、`backup/` | `%PROGRAMDATA%\six-coin\pdf-image-editor`，可更改 |
| 本地目录 | `logs/`、`locks/`、`data-dir.txt` | `%LOCALAPPDATA%\six-coin\pdf-image-editor` |
| 临时目录 | 外部编辑的临时目录，启动时清理一天前的残留 | `%TEMP%\six-coin\pdf-image-editor` |

删除日志或临时目录不影响程序；删除 `app.json` 会重新问一次语言并生成默认设置。换数据目录时旧内容在重启后复制过去：同名文件保留目标那一份，同名目录按层合并，复制成功才删旧目录；复制不动就留在原处，不会出现「目录换了、设置没了」。

## 6. 标记文件 `.psign`

「仅导出标记」生成、导入标记读取的自有格式，UTF-8 JSON：

```json
{
  "format": "sixcoin-psign",
  "version": 1,
  "pages": [
    {"width": 595.0, "height": 842.0, "items": [ /* 与 PDF 覆盖层元数据同结构 */ ]}
  ]
}
```

- 只存荧光笔与文字（`items` 里是 `to_pdf_dict()` 的紧凑字段），不存图片和 PDF 原内容；
- 每页记录页面尺寸（pt）；没有标记的页也保留为 `items: []` 的空页，因此「在当前文档导入标记」可以直接用页数是否相等来判断；
- 导入时保持原坐标与大小，不做缩放；旋转页拒绝导入；
- 只读打开 `.psign` 时，程序把每页标记画进一份内存 PDF 作为只读文档展示，不写回磁盘。
