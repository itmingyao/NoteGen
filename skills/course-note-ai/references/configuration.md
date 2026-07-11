# 配置与 Manifest

默认配置位置是 `~/.course-note-ai/config.toml`。运行 `python scripts/course_note.py --init-config` 从公开示例创建配置；密钥本身不要写入 TOML。

## API 配置

`language_model_api` 生成笔记，支持两种协议：

- `wire_api = "responses"`：调用 `/responses`，必须收到 `response.completed` 才接受输出。
- `wire_api = "chat_completions"`：调用 `/chat/completions`，必须同时收到 `finish_reason=stop` 和 `[DONE]`。

`transcription_api` 调用 `/audio/transcriptions`，仅在输入是音视频时使用。

共同字段：

- `base_url`：无账号、查询参数和片段的受信任 HTTPS API 根地址。
- `model`：服务商实际支持的模型名。
- `api_key_source`：`env` 或 `codex`。
- `api_key_env`：`env` 模式读取的环境变量名。
- `trust_env`：是否继承 `HTTP_PROXY`、`HTTPS_PROXY` 和 `NO_PROXY` 等环境设置。

`codex` 密钥来源只允许精确的 `https://api.openai.com/v1`。第三方中转站必须使用 `env`；脚本无法判断环境变量中的值来自哪家服务，因此用户应提供该中转站自己的专用、限额、可撤销密钥。所有请求禁止自动跟随重定向。

## 流程配置

```toml
[pipeline]
language = "zh"
audience = "零基础学习者"
chunk_seconds = 600
max_input_chars = 120000
target_chars = 14000
workers = 2
retries = 1
connect_timeout = 30
read_timeout = 1200
output_dir = "./course-notes"
```

- `max_input_chars`：普通输入在上限内只调用一次语言模型；超限时完整切片提炼后再生成笔记，不截断字符。
- `target_chars`：软目标，只用于提示模型，不机械裁剪 Markdown。
- `workers`：批量并发课程数，默认 2。
- `retries`：临时错误的额外尝试次数；`1` 表示最多调用两次。
- 相对 `output_dir` 以配置文件所在目录为基准。

## 批量 Manifest

Manifest 是 JSON 数组。`input` 和 `courseware` 必须使用相对路径，以 manifest 所在目录为基准，解析后不得离开 manifest 目录：

```json
[
  {
    "title": "第一课",
    "input": "courses/lesson-01.md",
    "courseware": ["slides/lesson-01.pdf"],
    "context": "面向零基础学习者"
  }
]
```

字段：

- `title`：必填，决定 H1 和输出文件名。
- `input`：必填，单个课程音视频或逐字稿。
- `courseware`：可选的 `.txt`、`.md`、`.pdf` 数组。
- `context`：可选课程背景、讲师术语或缺失资料说明。

脚本先检查所有文件、输入与输出重叠及 Windows 文件名清洗后的冲突，再开始调用 API。使用 `--start` 和 `--end` 处理 manifest 的一部分；已有且合格的笔记默认跳过。

## 输出与隐私

每门课程只生成一个 `<标题>-notes.md`。脚本不会创建、覆盖或删除 `raw-transcript`、`corrected-transcript` 文件。已有目标属于其他课程或无法确认归属时会拒绝覆盖；只有用户明确核对后才能使用 `--force`。课程音频、逐字稿和课件文字会发送给配置的 API 服务商，使用前确认授权与隐私政策。
