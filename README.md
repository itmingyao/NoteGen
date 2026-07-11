# NoteGen

NoteGen 是一个 Codex 单插件仓库。`course-note-ai` 读取课程音视频、逐字稿和可选配套课件，通过用户配置的 OpenAI 兼容 API 生成费曼学习笔记。

## 特性

- 单门课程或 JSON manifest 批量处理，默认双并发。
- 课程内容与 `.txt`、`.md`、`.pdf` 配套课件合并整理。
- Responses API 和 Chat Completions 严格流式完成校验。
- 合格笔记跳过、临时错误有限重试、同目录原子写入。
- 默认且唯一的正式产物是 `*-notes.md`，不会生成或删除 raw/corrected transcript。

## 环境

- Python 3.11+
- `requests>=2.31,<3`
- 音视频输入需要 FFmpeg
- PDF 课件需要 `pdftotext`

安装 Python 依赖：

```powershell
python -m pip install -r skills/course-note-ai/scripts/requirements.txt
```

## 本地插件

将仓库检出到个人插件目录中的 `course-note-ai`，并在个人 marketplace 的 `plugins` 数组中指向 `./plugins/course-note-ai`。源码更新后运行：

```powershell
codex plugin marketplace upgrade personal
```

插件入口保持为 `plugin://course-note-ai@personal`。

## 使用

初始化配置：

```powershell
python skills/course-note-ai/scripts/course_note.py --init-config
python skills/course-note-ai/scripts/course_note.py --doctor
```

单门课程与课件：

```powershell
python skills/course-note-ai/scripts/course_note.py "D:\课程\第一课.md" `
  --courseware "D:\课程\第一课.pdf" `
  --title "第一课"
```

批量处理：

```powershell
python skills/course-note-ai/scripts/course_note.py `
  --manifest "D:\课程\manifest.json" `
  --workers 2
```

Manifest 的 `input` 和 `courseware` 使用相对 manifest 文件的路径，解析后不得离开 manifest 目录。完整字段和安全边界见 [配置说明](skills/course-note-ai/references/configuration.md)，一步步示例见 [快速开始](skills/course-note-ai/references/quick-start.md)。

## 隐私

课程音频、逐字稿和课件文字会发送给配置的 API 服务商。自动读取 Codex Platform API Key 只允许连接 `https://api.openai.com/v1`；`env` 模式由用户明确选择，应使用该第三方服务商自己的专用密钥。仓库不包含用户配置、密钥、课程资料、生成笔记或本机路径。

## 验证

```powershell
python -m py_compile skills/course-note-ai/scripts/course_note.py
python -m unittest discover -s tests -p "test_*.py" -v
python skills/course-note-ai/scripts/course_note.py --help
python skills/course-note-ai/scripts/course_note.py --list-templates
```
