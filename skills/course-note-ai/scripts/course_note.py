#!/usr/bin/env python3
"""Generate validated Feynman notes from local course materials."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, TypeVar
from urllib.parse import urlparse

try:
    import tomllib
except ModuleNotFoundError as exc:
    raise SystemExit("需要 Python 3.11 或更高版本。") from exc

try:
    import requests
except ModuleNotFoundError as exc:
    raise SystemExit("缺少 requests，请运行：python -m pip install requests") from exc


SKILL_DIR = Path(__file__).resolve().parent.parent
EXAMPLE_CONFIG = SKILL_DIR / "assets" / "config.example.toml"
DEFAULT_CONFIG = Path.home() / ".course-note-ai" / "config.toml"
TEMPLATE_DIR = SKILL_DIR / "assets" / "templates"
TEXT_EXTENSIONS = {".txt", ".md"}
_INVALID_STEM = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_T = TypeVar("_T")
PIPELINE_DEFAULTS = {
    "language": "zh",
    "audience": "零基础学习者",
    "chunk_seconds": 600,
    "max_input_chars": 120000,
    "target_chars": 14000,
    "workers": 2,
    "retries": 1,
    "connect_timeout": 30,
    "read_timeout": 1200,
    "output_dir": "./course-notes",
}
REQUIRED_SECTIONS = (
    "## 一句话讲清本课",
    "## 像讲给零基础同学一样解释",
    "## 用生活类比理解",
    "## 专业名词翻译成白话",
    "## 从例子一步步推导",
    "## 我还讲不清的地方",
    "## 不看原文复述",
    "## 检验理解的小练习",
)


class ProtocolError(RuntimeError):
    """The upstream stream did not follow the selected API protocol."""


class IncompleteStreamError(RuntimeError):
    """The upstream stream ended before its required completion marker."""


class OutputTruncatedError(RuntimeError):
    """The upstream explicitly reported a truncated or filtered output."""


class HTTPStatusError(RuntimeError):
    def __init__(
        self, status_code: int, request_id: str = "", retry_after: float | None = None
    ) -> None:
        message = f"API 请求失败：HTTP {status_code}"
        if request_id:
            message += f"（request_id={request_id}）"
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


class RemoteAPIError(RuntimeError):
    def __init__(self, code: str, retryable: bool) -> None:
        super().__init__(f"API 流式事件失败：{code or 'unknown_error'}")
        self.code = code
        self.retryable = retryable


class NoteValidationError(ValueError):
    """A generated note does not satisfy the publishable output contract."""


class OutputLockedError(RuntimeError):
    """Another process is already producing the same output path."""


@dataclass(frozen=True)
class CourseJob:
    title: str
    input_path: Path
    courseware_paths: tuple[Path, ...]
    context: str
    output_path: Path


@contextmanager
def output_lock(path: Path) -> Iterator[None]:
    lock_root = Path(tempfile.gettempdir()) / "course-note-ai-locks"
    lock_root.mkdir(parents=True, exist_ok=True)
    identity = os.path.normcase(str(path.resolve())).encode("utf-8")
    lock_path = lock_root / f"{hashlib.sha256(identity).hexdigest()}.lock"
    lock_file = lock_path.open("a+b")
    lock_file.seek(0, os.SEEK_END)
    if lock_file.tell() == 0:
        lock_file.write(b"0")
        lock_file.flush()
    lock_file.seek(0)
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        lock_file.close()
        raise OutputLockedError(f"已有任务正在处理该输出：{path}") from exc
    try:
        yield
    finally:
        lock_file.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        lock_file.close()


def validate_job_paths(jobs: list[CourseJob]) -> None:
    inputs: dict[Path, str] = {}
    outputs: dict[Path, str] = {}
    for job in jobs:
        for path in (job.input_path, *job.courseware_paths):
            inputs[path.resolve()] = job.title
        output = job.output_path.resolve()
        previous = outputs.get(output)
        if previous is not None:
            raise ValueError(f"输出文件名冲突：{previous} 与 {job.title}")
        outputs[output] = job.title

    for output, title in outputs.items():
        if output in inputs:
            raise ValueError(f"输出路径与输入冲突：{title}：{output}")


def safe_stem(value: str) -> str:
    cleaned = _INVALID_STEM.sub("-", unicodedata.normalize("NFKC", value)).strip(" .")
    return cleaned or "course"


def read_utf8(path: Path) -> str:
    try:
        text = path.read_bytes().decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError as exc:
        raise ValueError(f"文件不是有效 UTF-8：{path}") from exc
    return validate_text(text, f"文件 {path}")


def validate_text(text: str, label: str) -> str:
    try:
        text.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{label} 不是可编码的 UTF-8 文本") from exc
    if "\ufffd" in text:
        raise ValueError(f"{label} 包含 Unicode 替换字符")
    if _has_forbidden_control(text):
        raise ValueError(f"{label} 包含异常控制字符")
    return text


def _has_forbidden_control(text: str) -> bool:
    return any(
        char not in "\n\r\t" and unicodedata.category(char) == "Cc"
        for char in text
    )


def validate_api_config(api_config: dict[str, Any], section: str) -> None:
    for key in ("base_url", "model"):
        if not isinstance(api_config.get(key), str) or not api_config[key].strip():
            raise ValueError(f"配置缺少 {section}.{key}")

    parsed = urlparse(api_config["base_url"])
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.port not in (None, 443)
    ):
        raise ValueError(f"{section}.base_url 必须是无凭据、查询和片段的 HTTPS 地址")

    source = api_config.get("api_key_source", "env")
    if source not in {"codex", "env"}:
        raise ValueError(f"{section}.api_key_source 只支持 codex 或 env")
    if source == "env":
        variable = api_config.get("api_key_env")
        if not isinstance(variable, str) or not variable.strip():
            raise ValueError(f"配置缺少 {section}.api_key_env")
    else:
        normalized = api_config["base_url"].rstrip("/")
        if normalized != "https://api.openai.com/v1":
            raise ValueError(f"{section} 使用 Codex 密钥时只能连接 OpenAI 官方 API")

    if "trust_env" in api_config and not isinstance(api_config["trust_env"], bool):
        raise ValueError(f"{section}.trust_env 必须是 true 或 false")

    if section == "language_model_api":
        wire_api = api_config.get("wire_api", "responses")
        if wire_api not in {"responses", "chat_completions"}:
            raise ValueError(
                f"{section}.wire_api 只支持 responses 或 chat_completions"
            )


def load_config(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ValueError(f"配置文件不存在：{path}")
    try:
        with path.open("rb") as file:
            config = tomllib.load(file)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"配置文件 TOML 无效：{path}") from exc

    for section in ("language_model_api", "transcription_api", "pipeline"):
        if not isinstance(config.get(section), dict):
            raise ValueError(f"配置缺少 [{section}] 部分")
    validate_api_config(config["language_model_api"], "language_model_api")
    validate_api_config(config["transcription_api"], "transcription_api")

    pipeline = config["pipeline"]
    for key, value in PIPELINE_DEFAULTS.items():
        pipeline.setdefault(key, value)
    numeric_minimums = {
        "chunk_seconds": 60,
        "max_input_chars": 1000,
        "target_chars": 1000,
        "workers": 1,
        "retries": 0,
        "connect_timeout": 1,
        "read_timeout": 1,
    }
    for key, minimum in numeric_minimums.items():
        value = pipeline.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
            raise ValueError(f"pipeline.{key} 必须是至少 {minimum} 的整数")
    if not isinstance(pipeline.get("output_dir"), str) or not pipeline["output_dir"].strip():
        raise ValueError("pipeline.output_dir 不能为空")
    return config


def api_key(api_config: dict[str, Any]) -> str:
    if api_config.get("api_key_source", "env") == "codex":
        codex_home = Path(os.getenv("CODEX_HOME", Path.home() / ".codex"))
        auth_path = codex_home / "auth.json"
        try:
            payload = json.loads(read_utf8(auth_path))
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            raise ValueError(f"无法读取 Codex 登录文件：{auth_path}") from exc
        value = payload.get("OPENAI_API_KEY")
        if not isinstance(value, str) or not value:
            raise ValueError("当前 Codex 登录没有可复用的 Platform API Key")
        return value

    variable = api_config["api_key_env"]
    value = os.getenv(variable)
    if not value:
        raise ValueError(f"尚未设置环境变量 {variable}")
    return value


def api_url(api_config: dict[str, Any], endpoint: str) -> str:
    return f"{api_config['base_url'].rstrip('/')}/{endpoint.lstrip('/')}"


def _stream_error(event: dict[str, Any]) -> RemoteAPIError:
    error = event.get("error")
    if not isinstance(error, dict):
        response = event.get("response")
        error = response.get("error") if isinstance(response, dict) else None
    code = str(error.get("code", "unknown_error")) if isinstance(error, dict) else "unknown_error"
    retryable = code in {"rate_limit_exceeded", "server_error", "internal_error"}
    return RemoteAPIError(code, retryable)


def parse_sse(lines: Iterable[bytes | str], wire_api: str) -> str:
    if wire_api not in {"responses", "chat_completions"}:
        raise ValueError("wire_api 只支持 responses 或 chat_completions")

    parts: list[str] = []
    responses_completed = False
    chat_stopped = False
    done = False

    for raw_line in lines:
        line = raw_line.decode("utf-8", errors="strict") if isinstance(raw_line, bytes) else raw_line
        line = line.strip()
        if not line or line.startswith(":") or not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            done = True
            break
        try:
            event = json.loads(data)
        except json.JSONDecodeError as exc:
            raise ProtocolError("SSE data 不是有效 JSON") from exc
        if not isinstance(event, dict):
            raise ProtocolError("SSE data 必须是 JSON 对象")

        if wire_api == "responses":
            event_type = event.get("type")
            if event_type == "response.output_text.delta":
                delta = event.get("delta")
                if not isinstance(delta, str):
                    raise ProtocolError("Responses delta 必须是字符串")
                parts.append(delta)
            elif event_type == "response.completed":
                responses_completed = True
            elif event_type == "response.incomplete":
                raise OutputTruncatedError("Responses API 输出不完整")
            elif event_type in {"response.failed", "error"}:
                raise _stream_error(event)
            continue

        choices = event.get("choices")
        if not choices:
            continue
        if not isinstance(choices, list) or not isinstance(choices[0], dict):
            raise ProtocolError("Chat Completions choices 格式无效")
        choice = choices[0]
        delta = choice.get("delta")
        if isinstance(delta, dict):
            if delta.get("tool_calls") is not None or delta.get("function_call") is not None:
                raise ProtocolError("Chat Completions 返回了工具调用")
            content = delta.get("content")
            if isinstance(content, str):
                parts.append(content)
            elif content is not None:
                raise ProtocolError("Chat Completions delta.content 必须是字符串")
        finish_reason = choice.get("finish_reason")
        if finish_reason == "stop":
            chat_stopped = True
        elif finish_reason == "length":
            raise OutputTruncatedError("Chat Completions 输出达到长度上限")
        elif finish_reason is not None:
            raise ProtocolError(f"Chat Completions 意外结束：{finish_reason}")

    if wire_api == "responses" and not responses_completed:
        raise IncompleteStreamError("Responses API 流未收到 response.completed")
    if wire_api == "chat_completions" and not (chat_stopped and done):
        raise IncompleteStreamError("Chat Completions 流未正常结束")
    result = "".join(parts)
    if not result.strip():
        raise ProtocolError("流式 API 未返回文本")
    try:
        validate_text(result, "流式 API 输出")
    except ValueError as exc:
        raise ProtocolError(str(exc)) from exc
    return result.strip()


def is_retryable(error: BaseException) -> bool:
    if isinstance(
        error,
        (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError),
    ):
        return True
    if isinstance(error, IncompleteStreamError):
        return True
    if isinstance(error, HTTPStatusError):
        return error.status_code in {408, 429} or error.status_code >= 500
    if isinstance(error, RemoteAPIError):
        return error.retryable
    return False


def with_retries(
    operation: Callable[[], _T],
    retries: int,
    *,
    sleep: Callable[[float], Any] = time.sleep,
) -> _T:
    if retries < 0:
        raise ValueError("retries 不能小于 0")
    for attempt in range(retries + 1):
        try:
            return operation()
        except Exception as error:
            if attempt >= retries or not is_retryable(error):
                raise
            retry_after = getattr(error, "retry_after", None)
            delay = retry_after if isinstance(retry_after, (int, float)) and retry_after >= 0 else 2**attempt
            sleep(delay)
    raise AssertionError("unreachable")


def create_session(trust_env: bool) -> requests.Session:
    session = requests.Session()
    session.trust_env = trust_env
    return session


def _retry_after(headers: Any) -> float | None:
    raw = headers.get("Retry-After") if headers is not None else None
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return max(value, 0)


def request_notes(
    api_config: dict[str, Any],
    system: str,
    user: str,
    *,
    session: requests.Session | Any | None = None,
    timeout: tuple[int, int] = (30, 1200),
) -> str:
    validate_api_config(api_config, "language_model_api")
    wire_api = api_config.get("wire_api", "responses")
    if wire_api == "responses":
        endpoint = "responses"
        payload = {
            "model": api_config["model"],
            "instructions": system,
            "input": user,
            "stream": True,
            "store": False,
        }
    else:
        endpoint = "chat/completions"
        payload = {
            "model": api_config["model"],
            "temperature": 0.1,
            "stream": True,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }

    owns_session = session is None
    active_session = session or create_session(bool(api_config.get("trust_env", True)))
    active_session.trust_env = bool(api_config.get("trust_env", True))
    try:
        response = active_session.post(
            api_url(api_config, endpoint),
            headers={
                "Authorization": f"Bearer {api_key(api_config)}",
                "Content-Type": "application/json",
            },
            json=payload,
            stream=True,
            timeout=timeout,
            allow_redirects=False,
        )
        if not 200 <= response.status_code < 300:
            request_id = response.headers.get("x-request-id", "")
            raise HTTPStatusError(
                response.status_code,
                request_id=request_id,
                retry_after=_retry_after(response.headers),
            )
        return parse_sse(response.iter_lines(decode_unicode=False), wire_api)
    finally:
        if owns_session:
            active_session.close()


def split_text(text: str, limit: int) -> list[str]:
    if limit < 1000:
        raise ValueError("字符切分上限不能小于 1000")
    return [text[index : index + limit] for index in range(0, len(text), limit)] or [""]


def validate_notes(text: str, title: str) -> None:
    try:
        text.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise NoteValidationError("笔记不是可编码的 UTF-8 文本") from exc
    if "\ufffd" in text:
        raise NoteValidationError("笔记包含 Unicode 替换字符")
    if _has_forbidden_control(text):
        raise NoteValidationError("笔记包含异常控制字符")

    lines = text.splitlines()
    first = next((line.strip() for line in lines if line.strip()), "")
    expected_title = f"# {title}｜费曼学习笔记"
    if first != expected_title:
        raise NoteValidationError(f"笔记标题必须是：{expected_title}")

    positions: list[int] = []
    for section in REQUIRED_SECTIONS:
        matches = [index for index, line in enumerate(lines) if line.strip() == section]
        if len(matches) != 1:
            raise NoteValidationError(f"章节必须恰好出现一次：{section}")
        positions.append(matches[0])
    if positions != sorted(positions):
        raise NoteValidationError("费曼模板章节顺序错误")

    for index, section_position in enumerate(positions):
        end = positions[index + 1] if index + 1 < len(positions) else len(lines)
        content = [
            line.strip()
            for line in lines[section_position + 1 : end]
            if line.strip() and not line.lstrip().startswith("#")
        ]
        if not content:
            raise NoteValidationError(f"章节内容不能为空：{REQUIRED_SECTIONS[index]}")


def is_valid_notes_file(path: Path, title: str) -> bool:
    if not path.is_file():
        return False
    try:
        text = read_utf8(path)
        validate_notes(text, title)
    except (OSError, ValueError, UnicodeError):
        return False
    return True


def write_notes_atomically(path: Path, notes: str, title: str) -> None:
    validate_notes(notes, title)
    content = notes.strip() + "\n"
    validate_notes(content, title)
    encoded = content.encode("utf-8", errors="strict")
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f"{path.name}.", suffix=".tmp", dir=path.parent
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        temporary.write_bytes(encoded)
        if temporary.read_bytes() != encoded:
            raise OSError(f"临时笔记回读不一致：{temporary}")
        validate_notes(read_utf8(temporary), title)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)

    final = read_utf8(path)
    validate_notes(final, title)
    if final != content:
        raise OSError(f"正式笔记回读不一致：{path}")


def build_prompt(
    source: str,
    title: str,
    template: str,
    audience: str,
    context: str,
    target_chars: int,
) -> tuple[str, str]:
    system = (
        "你是严谨的中文课程笔记编辑。生成笔记时一并修正明显的 ASR 错别字、同音字、断句和标点，"
        "但不要输出逐字稿。只能依据课程与配套课件，不得补充未提及的事实；冲突或不确定处标注[待核实]。"
        "直接输出完整 Markdown，不要使用代码围栏。"
    )
    user = (
        f"课程标题：{title}\n"
        f"目标读者：{audience}\n"
        f"课程补充上下文：{context or '无'}\n\n"
        "合并重复内容，保留定义、条件、步骤、公式、例子和教师强调点。"
        "重要术语首次出现时先准确解释，再用零基础能懂的白话解释。"
        f"全文以 {target_chars} 个中文字符左右为软目标，优先保证准确、完整和去重。\n\n"
        f"必须严格采用以下 Markdown 结构并填写每一节：\n{template}\n\n"
        f"课程内容：\n{source}"
    )
    return system, user


def generate_notes(
    source: str,
    api_config: dict[str, Any],
    title: str,
    template: str,
    audience: str,
    context: str,
    max_input_chars: int,
    target_chars: int,
    *,
    request: Callable[..., str] = request_notes,
    session: requests.Session | Any | None = None,
    timeout: tuple[int, int] = (30, 1200),
) -> str:
    chunks = split_text(source, max_input_chars)
    note_source = source
    if len(chunks) > 1:
        summaries: list[str] = []
        for index, chunk in enumerate(chunks, start=1):
            summaries.append(
                request(
                    api_config,
                    "课程片段提炼：完整提取本段的知识点、定义、条件、步骤、公式、例子和强调内容，不得补充事实。",
                    f"第 {index}/{len(chunks)} 段：\n{chunk}",
                    session=session,
                    timeout=timeout,
                )
            )
        note_source = "\n\n".join(summaries)

    system, user = build_prompt(
        note_source, title, template, audience, context, target_chars
    )
    notes = request(
        api_config, system, user, session=session, timeout=timeout
    )
    validate_notes(notes, title)
    return notes.strip() + "\n"


def prepare_audio(
    source: Path, target_dir: Path, chunk_seconds: int, *, timeout: int = 1200
) -> list[Path]:
    executable = shutil.which("ffmpeg")
    if not executable:
        raise RuntimeError("未找到 ffmpeg；处理音视频前请先安装")
    if chunk_seconds < 60:
        raise ValueError("音频分段时长不能小于 60 秒")
    pattern = target_dir / "chunk-%03d.mp3"
    command = [
        executable,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(source),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-b:a",
        "64k",
        "-f",
        "segment",
        "-segment_time",
        str(chunk_seconds),
        "-reset_timestamps",
        "1",
        str(pattern),
    ]
    try:
        result = subprocess.run(
            command, capture_output=True, check=False, timeout=timeout
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"ffmpeg 处理超时（{timeout} 秒）") from exc
    if result.returncode:
        error = result.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"ffmpeg 处理失败：{error or 'unknown error'}")
    chunks = sorted(target_dir.glob("chunk-*.mp3"))
    if not chunks:
        raise RuntimeError("没有从输入文件中提取到音频")
    return chunks


def extract_pdf(path: Path, *, timeout: int = 1200) -> str:
    executable = shutil.which("pdftotext")
    if not executable:
        raise RuntimeError("未找到 pdftotext；读取 PDF 课件前请先安装")
    try:
        result = subprocess.run(
            [executable, "-layout", "-enc", "UTF-8", "-nopgbrk", str(path), "-"],
            capture_output=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"PDF 提取超时（{timeout} 秒）：{path.name}") from exc
    if result.returncode:
        error = result.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"PDF 提取失败：{path.name}：{error or 'unknown error'}")
    try:
        text = result.stdout.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ValueError(f"PDF 提取结果不是有效 UTF-8：{path}") from exc
    if not text.strip():
        raise ValueError(f"PDF 未提取到文字：{path}")
    return validate_text(text, f"PDF 提取结果 {path}").strip()


def transcribe(
    audio_file: Path,
    api_config: dict[str, Any],
    language: str,
    *,
    session: requests.Session | Any | None = None,
    timeout: tuple[int, int] = (30, 1200),
) -> str:
    validate_api_config(api_config, "transcription_api")
    owns_session = session is None
    active_session = session or create_session(bool(api_config.get("trust_env", True)))
    active_session.trust_env = bool(api_config.get("trust_env", True))
    try:
        with audio_file.open("rb") as file:
            response = active_session.post(
                api_url(api_config, "audio/transcriptions"),
                headers={"Authorization": f"Bearer {api_key(api_config)}"},
                data={
                    "model": api_config["model"],
                    "language": language,
                    "response_format": "json",
                },
                files={"file": (audio_file.name, file, "audio/mpeg")},
                timeout=timeout,
                allow_redirects=False,
            )
        if not 200 <= response.status_code < 300:
            raise HTTPStatusError(
                response.status_code,
                request_id=response.headers.get("x-request-id", ""),
                retry_after=_retry_after(response.headers),
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise ProtocolError("转写 API 响应不是有效 JSON") from exc
        text = payload.get("text") if isinstance(payload, dict) else None
        if not isinstance(text, str) or not text.strip():
            raise ProtocolError("转写 API 响应中没有 text")
        return validate_text(text, "转写结果").strip()
    finally:
        if owns_session:
            active_session.close()


def collect_source(
    job: CourseJob,
    config: dict[str, Any],
    *,
    session: requests.Session | Any | None = None,
    retries: int | None = None,
    sleep: Callable[[float], Any] = time.sleep,
) -> str:
    pipeline = config["pipeline"]
    retry_count = pipeline["retries"] if retries is None else retries
    if job.input_path.suffix.lower() in TEXT_EXTENSIONS:
        course_text = read_utf8(job.input_path).strip()
    else:
        timeout = (pipeline["connect_timeout"], pipeline["read_timeout"])
        with tempfile.TemporaryDirectory(prefix="course-note-audio-") as directory:
            chunks = prepare_audio(
                job.input_path,
                Path(directory),
                pipeline["chunk_seconds"],
                timeout=pipeline["read_timeout"],
            )
            transcripts = []
            for chunk in chunks:
                transcripts.append(
                    with_retries(
                        lambda chunk=chunk: transcribe(
                            chunk,
                            config["transcription_api"],
                            pipeline["language"],
                            session=session,
                            timeout=timeout,
                        ),
                        retry_count,
                        sleep=sleep,
                    )
                )
        course_text = "\n\n".join(transcripts).strip()
    if not course_text:
        raise ValueError(f"课程输入没有可用文字：{job.input_path}")

    parts = [
        f"# {job.title}｜课程合并输入",
        "",
        "## 课程内容",
        "",
        course_text,
    ]
    for courseware in job.courseware_paths:
        suffix = courseware.suffix.lower()
        if suffix == ".pdf":
            content = extract_pdf(courseware, timeout=pipeline["read_timeout"])
        elif suffix in TEXT_EXTENSIONS:
            content = read_utf8(courseware).strip()
        else:
            raise ValueError(f"不支持的配套课件格式：{courseware}")
        if not content:
            raise ValueError(f"配套课件没有可用文字：{courseware}")
        parts.extend(
            ["", f"## 配套课件：{courseware.name}", "", content]
        )
    return "\n".join(parts).strip() + "\n"


def _process_course_locked(
    job: CourseJob,
    config: dict[str, Any],
    template: str,
    *,
    force: bool = False,
    retries: int | None = None,
    generate: Callable[..., str] = generate_notes,
    sleep: Callable[[float], Any] = time.sleep,
) -> str:
    if not force and is_valid_notes_file(job.output_path, job.title):
        return "skipped"
    if job.output_path.exists() and not force:
        try:
            existing = read_utf8(job.output_path)
        except (OSError, ValueError) as exc:
            raise ValueError(
                f"已有输出无法确认课程归属；如需覆盖请使用 --force：{job.output_path}"
            ) from exc
        existing_title = _existing_note_title(existing)
        if existing_title is None:
            raise ValueError(
                f"已有输出无法确认课程归属；如需覆盖请使用 --force：{job.output_path}"
            )
        if existing_title != job.title:
            raise ValueError(
                f"已有输出属于其他课程：{existing_title}：{job.output_path}"
            )

    pipeline = config["pipeline"]
    retry_count = pipeline["retries"] if retries is None else retries
    session = create_session(bool(config["language_model_api"].get("trust_env", True)))
    try:
        source = collect_source(
            job,
            config,
            session=session,
            retries=retry_count,
            sleep=sleep,
        )
        timeout = (pipeline["connect_timeout"], pipeline["read_timeout"])

        def operation() -> str:
            return generate(
                source,
                config["language_model_api"],
                job.title,
                template,
                pipeline["audience"],
                job.context,
                pipeline["max_input_chars"],
                pipeline["target_chars"],
                session=session,
                timeout=timeout,
            )

        notes = with_retries(operation, retry_count, sleep=sleep)
        write_notes_atomically(job.output_path, notes, job.title)
        return "created"
    finally:
        session.close()


def process_course(
    job: CourseJob,
    config: dict[str, Any],
    template: str,
    *,
    force: bool = False,
    retries: int | None = None,
    generate: Callable[..., str] = generate_notes,
    sleep: Callable[[float], Any] = time.sleep,
) -> str:
    validate_job_paths([job])
    with output_lock(job.output_path):
        return _process_course_locked(
            job,
            config,
            template,
            force=force,
            retries=retries,
            generate=generate,
            sleep=sleep,
        )


def run_batch(
    jobs: list[CourseJob],
    config: dict[str, Any],
    template: str,
    *,
    workers: int | None = None,
    retries: int | None = None,
    force: bool = False,
    process: Callable[..., str] = process_course,
) -> list[tuple[str, str]]:
    if not jobs:
        return []
    validate_job_paths(jobs)
    worker_count = config["pipeline"]["workers"] if workers is None else workers
    if worker_count < 1:
        raise ValueError("workers 必须至少为 1")

    failures: dict[int, tuple[str, str]] = {}
    with ThreadPoolExecutor(max_workers=min(worker_count, len(jobs))) as executor:
        futures = {
            executor.submit(
                process,
                job,
                config,
                template,
                force=force,
                retries=retries,
            ): (index, job.title)
            for index, job in enumerate(jobs)
        }
        for future in as_completed(futures):
            index, title = futures[future]
            try:
                future.result()
            except Exception as error:
                failures[index] = (title, str(error))
    return [failures[index] for index in sorted(failures)]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="把课程和配套课件整理成只含最终产物的费曼学习笔记"
    )
    parser.add_argument("input", nargs="?", type=Path, help="单门课程音视频或逐字稿")
    parser.add_argument("--courseware", action="append", type=Path, default=[])
    parser.add_argument("--manifest", type=Path, help="批量课程 JSON manifest")
    parser.add_argument("--config", type=Path, help=f"配置文件；默认 {DEFAULT_CONFIG}")
    parser.add_argument("--title", help="单门课程标题；默认使用输入文件名")
    parser.add_argument("--context", default="", help="课程背景或术语上下文")
    parser.add_argument("--output-dir", type=Path, help="覆盖配置中的输出目录")
    parser.add_argument("--start", type=int, default=0, help="批量起始索引，包含")
    parser.add_argument("--end", type=int, help="批量结束索引，不包含")
    parser.add_argument("--workers", type=int, help="并行课程数")
    parser.add_argument("--retries", type=int, help="临时失败重试次数")
    parser.add_argument("--force", action="store_true", help="重新生成已有合格笔记")
    parser.add_argument("--init-config", action="store_true", help="创建示例配置后退出")
    parser.add_argument("--doctor", action="store_true", help="检查配置和密钥后退出")
    parser.add_argument("--list-templates", action="store_true", help="列出模板后退出")
    return parser.parse_args(argv)


def init_config(path: Path) -> None:
    if path.exists():
        print(f"配置文件已存在，未覆盖：{path}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(EXAMPLE_CONFIG, path)
    print(f"已创建配置文件：{path}")


def doctor(path: Path) -> int:
    try:
        config = load_config(path)
        sources = []
        for section in ("transcription_api", "language_model_api"):
            api_key(config[section])
            sources.append(config[section].get("api_key_source", "env"))
    except ValueError as error:
        print(f"自检失败：{error}")
        return 1
    print(f"配置正常：{path}")
    print(f"密钥来源正常：{', '.join(sorted(set(sources)))}（不会显示密钥）")
    print(f"FFmpeg：{'已安装' if shutil.which('ffmpeg') else '未安装（仅音视频需要）'}")
    print(f"pdftotext：{'已安装' if shutil.which('pdftotext') else '未安装（仅 PDF 需要）'}")
    return 0


def _configured_output_dir(
    args: argparse.Namespace, config_path: Path, config: dict[str, Any]
) -> Path:
    if args.output_dir:
        return args.output_dir.expanduser().resolve()
    output = Path(config["pipeline"]["output_dir"]).expanduser()
    return output.resolve() if output.is_absolute() else (config_path.parent / output).resolve()


def _single_job(args: argparse.Namespace, output_dir: Path) -> CourseJob:
    if args.input is None:
        raise ValueError("请提供课程输入文件或 --manifest")
    source = args.input.expanduser().resolve()
    if not source.is_file():
        raise ValueError(f"课程输入文件不存在：{source}")
    courseware = tuple(path.expanduser().resolve() for path in args.courseware)
    missing = [path for path in courseware if not path.is_file()]
    if missing:
        raise ValueError(f"配套课件不存在：{missing[0]}")
    title = (args.title or source.stem).strip()
    if not title:
        raise ValueError("课程标题不能为空")
    return CourseJob(
        title,
        source,
        courseware,
        args.context,
        output_dir / f"{safe_stem(title)}-notes.md",
    )


def _existing_note_title(text: str) -> str | None:
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    match = re.fullmatch(r"# (.+)｜费曼学习笔记", first)
    return match.group(1) if match else None


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    config_path = (args.config or DEFAULT_CONFIG).expanduser().resolve()
    if args.init_config:
        init_config(config_path)
        return 0
    if args.list_templates:
        print("feynman: 费曼学习笔记")
        return 0
    if args.doctor:
        return doctor(config_path)
    if args.input and args.manifest:
        raise ValueError("单门课程输入和 --manifest 不能同时使用")

    config = load_config(config_path)
    output_dir = _configured_output_dir(args, config_path, config)
    template = (TEMPLATE_DIR / "feynman.md").read_text(encoding="utf-8")
    if args.manifest:
        jobs = load_manifest(args.manifest.expanduser().resolve(), output_dir)
        end = len(jobs) if args.end is None else args.end
        if not 0 <= args.start < end <= len(jobs):
            raise ValueError(f"课程范围无效：{args.start}:{end}")
        jobs = jobs[args.start:end]
    else:
        jobs = [_single_job(args, output_dir)]

    failures = run_batch(
        jobs,
        config,
        template,
        workers=args.workers,
        retries=args.retries,
        force=args.force,
    )
    for title, error in failures:
        print(f"失败：{title}：{error}", file=sys.stderr)
    return 1 if failures else 0


def _relative_file(base: Path, raw: Any, field: str) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"manifest 的 {field} 必须是非空相对路径")
    path = Path(raw)
    if path.is_absolute():
        raise ValueError(f"manifest 的 {field} 必须使用相对路径")
    base = base.resolve()
    resolved = (base / path).resolve()
    if not resolved.is_relative_to(base):
        raise ValueError(f"manifest 的 {field} 不得离开 manifest 目录")
    if not resolved.is_file():
        raise ValueError(f"manifest 的 {field} 文件不存在：{raw}")
    return resolved


def load_manifest(path: Path, output_dir: Path) -> list[CourseJob]:
    try:
        payload = json.loads(read_utf8(path))
    except json.JSONDecodeError as exc:
        raise ValueError(f"manifest JSON 无效：{path}") from exc
    if not isinstance(payload, list) or not payload:
        raise ValueError("manifest 必须是非空 JSON 数组")

    base = path.resolve().parent
    output_dir = output_dir.resolve()
    jobs: list[CourseJob] = []
    stems: dict[str, str] = {}
    for index, item in enumerate(payload):
        if not isinstance(item, dict):
            raise ValueError(f"manifest 第 {index + 1} 项必须是对象")
        title = item.get("title")
        if not isinstance(title, str) or not title.strip():
            raise ValueError(f"manifest 第 {index + 1} 项缺少 title")
        title = title.strip()
        stem = safe_stem(title)
        collision_key = stem.rstrip(" .").casefold()
        previous = stems.get(collision_key)
        if previous is not None:
            raise ValueError(f"输出文件名冲突：{previous} 与 {title}")
        stems[collision_key] = title

        source = _relative_file(base, item.get("input"), f"第 {index + 1} 项 input")
        raw_courseware = item.get("courseware", [])
        if not isinstance(raw_courseware, list):
            raise ValueError(f"manifest 第 {index + 1} 项 courseware 必须是数组")
        courseware = tuple(
            _relative_file(base, value, f"第 {index + 1} 项 courseware")
            for value in raw_courseware
        )
        context = item.get("context", "")
        if not isinstance(context, str):
            raise ValueError(f"manifest 第 {index + 1} 项 context 必须是字符串")
        jobs.append(
            CourseJob(
                title=title,
                input_path=source,
                courseware_paths=courseware,
                context=context,
                output_path=output_dir / f"{stem}-notes.md",
            )
        )
    validate_job_paths(jobs)
    return jobs


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, ValueError, requests.RequestException) as error:
        raise SystemExit(f"错误：{error}") from error
