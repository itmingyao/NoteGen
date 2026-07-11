---
name: course-note-ai
description: Use when 用户要求把本地课程音视频、课程录音、讲座、逐字稿、字幕或配套课件整理成课程笔记、学习笔记、费曼笔记，或批量处理网课课程目录。
---

# 网课 AI 学习笔记

代表用户执行 `scripts/course_note.py`，不要让用户手工拼接流程或改用旧的课程 wrapper。

## 核心规则

- 只生成 `*-notes.md`。中间转写只保存在内存或临时目录。
- 不要生成后再删除 raw/corrected transcript；不要删除用户已有的逐字稿或纠错稿。
- 不要在聊天、命令参数、日志或笔记中显示 API Key。第三方 API 必须使用环境变量密钥。
- 先完整校验标题、八个费曼章节、UTF-8 和流式完成事件，再原子替换正式笔记。
- 已有笔记通过完整校验时直接跳过；只有用户明确要求重做时使用 `--force`。

## 执行流程

1. 定位本 Skill 目录，并确认输入课程及可选课件存在。
2. 首次使用时执行：

```powershell
python scripts/course_note.py --init-config
python scripts/course_note.py --doctor
```

3. 单门课程使用位置参数和可重复的 `--courseware`：

```powershell
python scripts/course_note.py "D:\课程\第一课.md" `
  --courseware "D:\课程\第一课.pdf" `
  --title "第一课"
```

4. 多门课程先建立相对路径 manifest，再默认双并发执行：

```powershell
python scripts/course_note.py --manifest "D:\课程\manifest.json" --workers 2
```

5. 批次结束后报告生成、跳过和失败课程。确认输出目录只有预期的 `*-notes.md`；若目录原本存在逐字稿，确认其内容没有变化。

## 处理边界

- 文本课程支持 `.txt`、`.md`；音视频需要 FFmpeg；PDF 课件需要 `pdftotext`。
- manifest 中的输入和课件路径必须相对 manifest 文件；脚本在发送 API 请求前检查缺失文件和输出名冲突。
- 只重试超时、连接中断、HTTP 408/429/5xx 和未完成的流。不要重试 401、配置错误、模板错误、协议错误或长度截断。
- Responses 必须收到 `response.completed`；Chat Completions 必须同时收到 `finish_reason=stop` 和 `[DONE]`。

需要 TOML 字段、代理、密钥和 manifest 结构时读取 `references/configuration.md`。用户首次使用或要求示例时读取 `references/quick-start.md`。
