# 快速开始

## 1. 初始化

在 Skill 目录运行：

```powershell
python scripts/course_note.py --init-config
python scripts/course_note.py --doctor
```

编辑 `~/.course-note-ai/config.toml`，填写服务商的 `base_url`、模型和环境变量名。第三方服务使用当前 PowerShell 会话环境变量：

```powershell
[Environment]::SetEnvironmentVariable(
  "COURSE_NOTE_API_KEY",
  "请替换为服务商密钥",
  "Process"
)
```

不要把密钥粘贴到聊天或写进配置文件。

## 2. 单门课程与课件

```powershell
python scripts/course_note.py "D:\课程\第一课.md" `
  --courseware "D:\课程\第一课.pdf" `
  --title "第一课" `
  --output-dir "D:\课程\学习笔记"
```

成功后只会新增 `第一课-notes.md`。不会先生成再清理逐字稿，也不会删除目录中原有的逐字稿。

## 3. 批量课程

在课程目录创建 `manifest.json`：

```json
[
  {
    "title": "第一课",
    "input": "transcripts/01.md",
    "courseware": ["slides/01.pdf"],
    "context": "术语面向零基础解释"
  },
  {
    "title": "第二课",
    "input": "transcripts/02.md",
    "courseware": ["slides/02.md"]
  }
]
```

执行：

```powershell
python scripts/course_note.py --manifest "D:\课程\manifest.json" `
  --output-dir "D:\课程\学习笔记" `
  --workers 2
```

重新执行同一命令会跳过结构、标题和编码都合格的笔记。只处理第 6 到第 10 项可使用 `--start 5 --end 10`。若目标文件属于其他课程或无法确认归属，脚本会拒绝覆盖；人工核对后明确要求重做时才使用 `--force`。

## 4. 验收

确认每篇笔记标题为 `# <课程标题>｜费曼学习笔记`，八个二级章节各出现一次且都有内容。Responses 流必须收到 `response.completed`；若长连接截断，脚本返回失败并保留原有正式笔记。
