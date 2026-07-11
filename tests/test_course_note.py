import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import requests


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills" / "course-note-ai" / "scripts" / "course_note.py"
SPEC = importlib.util.spec_from_file_location("course_note", SCRIPT)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError(f"无法加载测试目标：{SCRIPT}")
course_note = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = course_note
SPEC.loader.exec_module(course_note)


def api_config(**overrides):
    config = {
        "base_url": "https://api.example.com/v1",
        "model": "example-model",
        "api_key_source": "env",
        "api_key_env": "COURSE_NOTE_API_KEY",
        "wire_api": "responses",
        "trust_env": True,
    }
    config.update(overrides)
    return config


def runtime_config(**pipeline_overrides):
    pipeline = {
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
    pipeline.update(pipeline_overrides)
    transcription = api_config()
    transcription.pop("wire_api")
    return {
        "language_model_api": api_config(),
        "transcription_api": transcription,
        "pipeline": pipeline,
    }


SECTIONS = (
    "一句话讲清本课",
    "像讲给零基础同学一样解释",
    "用生活类比理解",
    "专业名词翻译成白话",
    "从例子一步步推导",
    "我还讲不清的地方",
    "不看原文复述",
    "检验理解的小练习",
)


def valid_note(title="课程"):
    lines = [f"# {title}｜费曼学习笔记"]
    for heading in SECTIONS:
        lines.extend(["", f"## {heading}", "", f"{heading}的有效内容。"])
    return "\n".join(lines) + "\n"


class ConfigAndManifestTests(unittest.TestCase):
    def test_wire_api_is_an_explicit_enum(self):
        with self.assertRaisesRegex(ValueError, "wire_api"):
            course_note.validate_api_config(
                api_config(wire_api="automatic"), "language_model_api"
            )

    def test_codex_key_is_restricted_to_exact_openai_base_url(self):
        with self.assertRaisesRegex(ValueError, "Codex"):
            course_note.validate_api_config(
                api_config(api_key_source="codex", api_key_env=None),
                "language_model_api",
            )

        official = api_config(
            base_url="https://api.openai.com/v1",
            api_key_source="codex",
            api_key_env=None,
        )
        course_note.validate_api_config(official, "language_model_api")

    def test_example_config_loads_without_a_secret_literal(self):
        config_path = (
            ROOT
            / "skills"
            / "course-note-ai"
            / "assets"
            / "config.example.toml"
        )

        config = course_note.load_config(config_path)

        self.assertEqual(config["language_model_api"]["wire_api"], "responses")
        self.assertEqual(config["pipeline"]["workers"], 2)
        self.assertNotIn("api_key", config["language_model_api"])

    def test_legacy_010_config_receives_new_pipeline_defaults(self):
        legacy = """
[transcription_api]
base_url = "https://api.openai.com/v1"
api_key_source = "codex"
model = "transcription-model"

[language_model_api]
base_url = "https://api.example.com/v1"
api_key_source = "env"
api_key_env = "COURSE_NOTE_API_KEY"
model = "language-model"
wire_api = "responses"

[pipeline]
language = "zh"
template = "feynman"
audience = "零基础学习者"
explain_terms = true
chunk_seconds = 600
max_chars_per_call = 12000
output_dir = "./course-notes"
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            path.write_text(legacy, encoding="utf-8")

            config = course_note.load_config(path)

        pipeline = config["pipeline"]
        self.assertEqual(pipeline["max_input_chars"], 120000)
        self.assertEqual(pipeline["target_chars"], 14000)
        self.assertEqual(pipeline["workers"], 2)
        self.assertEqual(pipeline["retries"], 1)
        self.assertEqual(pipeline["connect_timeout"], 30)
        self.assertEqual(pipeline["read_timeout"], 1200)

    def test_api_key_reads_the_named_environment_variable(self):
        with mock.patch.dict("os.environ", {"COURSE_NOTE_API_KEY": "test-key"}):
            self.assertEqual(course_note.api_key(api_config()), "test-key")

    def test_read_utf8_rejects_invalid_bytes_and_replacement_characters(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "course.md"
            path.write_bytes(b"\xff")
            with self.assertRaisesRegex(ValueError, "UTF-8"):
                course_note.read_utf8(path)

            path.write_text("bad \ufffd text", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "替换字符"):
                course_note.read_utf8(path)

    def test_manifest_resolves_paths_relative_to_itself(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "courses").mkdir()
            (root / "slides").mkdir()
            source = root / "courses" / "one.md"
            courseware = root / "slides" / "one.md"
            source.write_text("课程一", encoding="utf-8")
            courseware.write_text("课件一", encoding="utf-8")
            manifest = root / "manifest.json"
            manifest.write_text(
                json.dumps(
                    [
                        {
                            "title": "第一课",
                            "input": "courses/one.md",
                            "courseware": ["slides/one.md"],
                            "context": "零基础",
                        }
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            jobs = course_note.load_manifest(manifest, root / "out")

            self.assertEqual(jobs[0].input_path, source.resolve())
            self.assertEqual(jobs[0].courseware_paths, (courseware.resolve(),))
            self.assertEqual(jobs[0].output_path, root / "out" / "第一课-notes.md")

    def test_manifest_rejects_absolute_input(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "one.md"
            source.write_text("课程", encoding="utf-8")
            manifest = root / "manifest.json"
            manifest.write_text(
                json.dumps([{"title": "课程", "input": str(source)}], ensure_ascii=False),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "相对路径"):
                course_note.load_manifest(manifest, root / "out")

    def test_manifest_rejects_paths_outside_its_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest_dir = root / "batch"
            manifest_dir.mkdir()
            (root / "secret.md").write_text("secret", encoding="utf-8")
            manifest = manifest_dir / "manifest.json"
            manifest.write_text(
                json.dumps(
                    [{"title": "课程", "input": "../secret.md"}],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "不得离开 manifest 目录"):
                course_note.load_manifest(manifest, root / "out")

    def test_manifest_rejects_sanitized_output_collisions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "one.md").write_text("课程一", encoding="utf-8")
            (root / "two.md").write_text("课程二", encoding="utf-8")
            manifest = root / "manifest.json"
            manifest.write_text(
                json.dumps(
                    [
                        {"title": "A/B", "input": "one.md"},
                        {"title": "A:B", "input": "two.md"},
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "输出文件名冲突"):
                course_note.load_manifest(manifest, root / "out")

    def test_manifest_rejects_output_that_is_also_an_input(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "课程-notes.md"
            source.write_text("原始课程", encoding="utf-8")
            manifest = root / "manifest.json"
            manifest.write_text(
                json.dumps(
                    [{"title": "课程", "input": "课程-notes.md"}],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "输出路径与输入冲突"):
                course_note.load_manifest(manifest, root)
            self.assertEqual(source.read_text(encoding="utf-8"), "原始课程")


class FakeResponse:
    def __init__(self, lines=(), status_code=200, headers=None, payload=None):
        self._lines = list(lines)
        self.status_code = status_code
        self.headers = headers or {}
        self._payload = payload

    def iter_lines(self, decode_unicode=False):
        if decode_unicode:
            raise AssertionError("流必须由解析器严格解码")
        return iter(self._lines)

    def json(self):
        if isinstance(self._payload, BaseException):
            raise self._payload
        return self._payload


class FakeSession:
    def __init__(self, response):
        self.response = response
        self.calls = []
        self.trust_env = True

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response


class StreamingTests(unittest.TestCase):
    def test_responses_requires_completed(self):
        lines = [
            b'data: {"type":"response.output_text.delta","delta":"hello"}',
            b'data: {"type":"response.completed"}',
        ]
        self.assertEqual(course_note.parse_sse(lines, "responses"), "hello")

        with self.assertRaises(course_note.IncompleteStreamError):
            course_note.parse_sse(lines[:1], "responses")

    def test_responses_rejects_bad_data_and_incomplete_output(self):
        with self.assertRaises(course_note.ProtocolError):
            course_note.parse_sse([b"data: {broken"], "responses")
        with self.assertRaises(UnicodeDecodeError):
            course_note.parse_sse([b"data: \xff"], "responses")
        with self.assertRaises(course_note.OutputTruncatedError):
            course_note.parse_sse(
                [b'data: {"type":"response.incomplete"}'], "responses"
            )

    def test_stream_rejects_control_characters_before_trimming(self):
        lines = [
            b'data: {"type":"response.output_text.delta","delta":"\\u000bnote"}',
            b'data: {"type":"response.completed"}',
        ]
        with self.assertRaises(course_note.ProtocolError):
            course_note.parse_sse(lines, "responses")

    def test_chat_requires_stop_and_done(self):
        lines = [
            b'data: {"choices":[{"delta":{"content":"hello"},"finish_reason":null}]}',
            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
            b"data: [DONE]",
        ]
        self.assertEqual(
            course_note.parse_sse(lines, "chat_completions"), "hello"
        )
        with self.assertRaises(course_note.IncompleteStreamError):
            course_note.parse_sse(lines[:-1], "chat_completions")
        with self.assertRaises(course_note.IncompleteStreamError):
            course_note.parse_sse([lines[0], lines[2]], "chat_completions")

    def test_chat_length_is_not_publishable(self):
        lines = [
            b'data: {"choices":[{"delta":{"content":"partial"},"finish_reason":"length"}]}',
            b"data: [DONE]",
        ]
        with self.assertRaises(course_note.OutputTruncatedError):
            course_note.parse_sse(lines, "chat_completions")

    def test_chat_rejects_tool_and_function_call_deltas(self):
        deltas = [
            {"tool_calls": [{"index": 0, "function": {"name": "write"}}]},
            {"function_call": {"name": "write"}},
        ]
        for delta in deltas:
            with self.subTest(delta=delta):
                lines = [
                    b'data: {"choices":[{"delta":{"content":"partial"},"finish_reason":null}]}',
                    (
                        "data: "
                        + json.dumps(
                            {"choices": [{"delta": delta, "finish_reason": None}]}
                        )
                    ).encode("utf-8"),
                    b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
                    b"data: [DONE]",
                ]
                with self.assertRaises(course_note.ProtocolError):
                    course_note.parse_sse(lines, "chat_completions")

    def test_retry_uses_exponential_delays(self):
        attempts = []
        delays = []

        def operation():
            attempts.append(1)
            if len(attempts) < 3:
                raise course_note.IncompleteStreamError("cut off")
            return "ok"

        self.assertEqual(
            course_note.with_retries(operation, 2, sleep=delays.append), "ok"
        )
        self.assertEqual(len(attempts), 3)
        self.assertEqual(delays, [1, 2])

    def test_retry_classifies_http_and_protocol_errors(self):
        self.assertTrue(course_note.is_retryable(requests.Timeout()))
        self.assertTrue(course_note.is_retryable(requests.ConnectionError()))
        self.assertTrue(course_note.is_retryable(course_note.HTTPStatusError(429)))
        self.assertTrue(course_note.is_retryable(course_note.HTTPStatusError(500)))
        self.assertFalse(course_note.is_retryable(course_note.HTTPStatusError(401)))
        self.assertFalse(course_note.is_retryable(course_note.ProtocolError("bad")))
        self.assertFalse(course_note.is_retryable(course_note.OutputTruncatedError("long")))

    def test_request_uses_streaming_without_redirects(self):
        response = FakeResponse(
            [
                b'data: {"type":"response.output_text.delta","delta":"note"}',
                b'data: {"type":"response.completed"}',
            ]
        )
        session = FakeSession(response)
        config = api_config(trust_env=False)
        with mock.patch.dict("os.environ", {"COURSE_NOTE_API_KEY": "test-key"}):
            result = course_note.request_notes(
                config, "system", "user", session=session, timeout=(1, 2)
            )

        self.assertEqual(result, "note")
        self.assertFalse(session.trust_env)
        url, kwargs = session.calls[0]
        self.assertEqual(url, "https://api.example.com/v1/responses")
        self.assertFalse(kwargs["allow_redirects"])
        self.assertTrue(kwargs["stream"])
        self.assertEqual(kwargs["timeout"], (1, 2))
        self.assertNotIn("test-key", str(kwargs["json"]))

    def test_request_reports_status_without_response_body(self):
        session = FakeSession(
            FakeResponse(status_code=401, headers={"x-request-id": "request-1"})
        )
        with mock.patch.dict("os.environ", {"COURSE_NOTE_API_KEY": "test-key"}):
            with self.assertRaises(course_note.HTTPStatusError) as raised:
                course_note.request_notes(
                    api_config(), "system", "secret prompt", session=session
                )

        message = str(raised.exception)
        self.assertIn("401", message)
        self.assertIn("request-1", message)
        self.assertNotIn("secret prompt", message)
        self.assertNotIn("test-key", message)


class NoteContractTests(unittest.TestCase):
    def test_accepts_exact_title_and_eight_nonempty_sections(self):
        self.assertIsNone(course_note.validate_notes(valid_note(), "课程"))

    def test_rejects_wrong_title_missing_duplicate_and_out_of_order_sections(self):
        cases = {
            "标题": valid_note().replace("# 课程｜费曼学习笔记", "# 其他课程｜费曼学习笔记"),
            "缺少": valid_note().replace(
                "\n## 一句话讲清本课\n\n一句话讲清本课的有效内容。", ""
            ),
            "重复": valid_note()
            + "\n## 一句话讲清本课\n\n重复内容。\n",
            "顺序": valid_note().replace(
                "## 一句话讲清本课", "## TEMP", 1
            ).replace(
                "## 像讲给零基础同学一样解释", "## 一句话讲清本课", 1
            ).replace("## TEMP", "## 像讲给零基础同学一样解释", 1),
        }
        for label, text in cases.items():
            with self.subTest(label=label):
                with self.assertRaises(course_note.NoteValidationError):
                    course_note.validate_notes(text, "课程")

    def test_rejects_empty_sections_replacement_controls_and_surrogates(self):
        empty = valid_note().replace(
            "## 一句话讲清本课\n\n一句话讲清本课的有效内容。",
            "## 一句话讲清本课\n",
        )
        for text in (
            empty,
            valid_note() + "\ufffd",
            valid_note() + "\x00",
            valid_note() + "\u0085",
            valid_note() + "\ud800",
        ):
            with self.subTest(repr=repr(text[-20:])):
                with self.assertRaises(course_note.NoteValidationError):
                    course_note.validate_notes(text, "课程")

    def test_validates_and_writes_one_note_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "课程-notes.md"

            course_note.write_notes_atomically(target, valid_note(), "课程")

            self.assertEqual(target.read_text(encoding="utf-8"), valid_note())
            self.assertEqual(list(root.glob("*.tmp")), [])
            self.assertTrue(course_note.is_valid_notes_file(target, "课程"))

    def test_invalid_note_preserves_existing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "课程-notes.md"
            target.write_text("old", encoding="utf-8")

            with self.assertRaises(course_note.NoteValidationError):
                course_note.write_notes_atomically(target, "# wrong\n", "课程")

            self.assertEqual(target.read_text(encoding="utf-8"), "old")
            self.assertEqual(list(root.glob("*.tmp")), [])

    def test_replace_failure_preserves_existing_file_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "课程-notes.md"
            target.write_text("old", encoding="utf-8")

            with mock.patch("os.replace", side_effect=OSError("locked")):
                with self.assertRaisesRegex(OSError, "locked"):
                    course_note.write_notes_atomically(target, valid_note(), "课程")

            self.assertEqual(target.read_text(encoding="utf-8"), "old")
            self.assertEqual(list(root.glob("*.tmp")), [])

    def test_atomic_writer_rejects_control_trim_bypass(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "课程-notes.md"
            target.write_text("old", encoding="utf-8")

            with self.assertRaises(course_note.NoteValidationError):
                course_note.write_notes_atomically(
                    target, valid_note() + "\x0b", "课程"
                )

            self.assertEqual(target.read_text(encoding="utf-8"), "old")

    def test_split_text_preserves_every_character(self):
        source = ("甲" * 700) + "\n\n" + ("乙" * 700)
        chunks = course_note.split_text(source, 1000)
        self.assertEqual("".join(chunks), source)
        self.assertEqual([len(chunk) for chunk in chunks], [1000, 402])

    def test_long_input_distills_every_chunk_before_final_note(self):
        source = "甲" * 2200
        calls = []

        def request(config, system, user, **kwargs):
            calls.append((system, user))
            if "片段提炼" in system:
                return f"摘要{len(calls)}"
            return valid_note("长课程")

        result = course_note.generate_notes(
            source,
            api_config(),
            "长课程",
            "template",
            "零基础学习者",
            "",
            1000,
            14000,
            request=request,
        )

        self.assertEqual(result, valid_note("长课程"))
        self.assertEqual(len(calls), 4)
        chunks = course_note.split_text(source, 1000)
        for chunk, (_, user) in zip(chunks, calls[:3]):
            self.assertIn(chunk, user)


class InputExtractionTests(unittest.TestCase):
    def test_collect_source_combines_text_course_and_courseware(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "lesson.md"
            courseware = root / "slides.txt"
            source.write_text("课程正文", encoding="utf-8")
            courseware.write_text("课件正文", encoding="utf-8")
            job = course_note.CourseJob(
                "第一课", source, (courseware,), "", root / "out" / "第一课-notes.md"
            )

            merged = course_note.collect_source(job, runtime_config())

            self.assertIn("课程正文", merged)
            self.assertIn("课件正文", merged)
            self.assertLess(merged.index("课程正文"), merged.index("课件正文"))

    def test_extract_pdf_rejects_invalid_utf8(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "slides.pdf"
            path.write_bytes(b"pdf")
            completed = subprocess.CompletedProcess([], 0, stdout=b"\xff", stderr=b"")
            with mock.patch("shutil.which", return_value="pdftotext"), mock.patch(
                "subprocess.run", return_value=completed
            ):
                with self.assertRaisesRegex(ValueError, "UTF-8"):
                    course_note.extract_pdf(path)

    def test_extract_pdf_rejects_control_characters_before_trimming(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "slides.pdf"
            path.write_bytes(b"pdf")
            completed = subprocess.CompletedProcess(
                [], 0, stdout=b"\x0bslides", stderr=b""
            )
            with mock.patch("shutil.which", return_value="pdftotext"), mock.patch(
                "subprocess.run", return_value=completed
            ):
                with self.assertRaisesRegex(ValueError, "控制字符"):
                    course_note.extract_pdf(path)

    def test_external_tools_receive_timeouts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "lesson.mp4"
            media.write_bytes(b"media")
            chunks = root / "chunks"
            chunks.mkdir()
            pdf = root / "slides.pdf"
            pdf.write_bytes(b"pdf")
            calls = []

            def fake_run(command, **kwargs):
                calls.append(kwargs["timeout"])
                if "ffmpeg" in str(command[0]):
                    (chunks / "chunk-000.mp3").write_bytes(b"audio")
                    return subprocess.CompletedProcess(command, 0, stdout=b"", stderr=b"")
                return subprocess.CompletedProcess(
                    command, 0, stdout="课件".encode(), stderr=b""
                )

            with mock.patch("shutil.which", side_effect=lambda name: name), mock.patch(
                "subprocess.run", side_effect=fake_run
            ):
                course_note.prepare_audio(media, chunks, 600, timeout=17)
                course_note.extract_pdf(pdf, timeout=19)

            self.assertEqual(calls, [17, 19])

    def test_external_tool_timeout_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "slides.pdf"
            path.write_bytes(b"pdf")
            with mock.patch("shutil.which", return_value="pdftotext"), mock.patch(
                "subprocess.run",
                side_effect=subprocess.TimeoutExpired("pdftotext", 1),
            ):
                with self.assertRaisesRegex(RuntimeError, "超时"):
                    course_note.extract_pdf(path, timeout=1)

    def test_prepare_audio_uses_temporary_chunks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "lesson.mp4"
            source.write_bytes(b"media")
            target = root / "chunks"
            target.mkdir()

            def fake_run(command, **kwargs):
                (target / "chunk-000.mp3").write_bytes(b"audio")
                return subprocess.CompletedProcess(command, 0, stdout=b"", stderr=b"")

            with mock.patch("shutil.which", return_value="ffmpeg"), mock.patch(
                "subprocess.run", side_effect=fake_run
            ):
                chunks = course_note.prepare_audio(source, target, 600)

            self.assertEqual(chunks, [target / "chunk-000.mp3"])

    def test_transcribe_disables_redirects_and_requires_text(self):
        with tempfile.TemporaryDirectory() as directory:
            audio = Path(directory) / "chunk.mp3"
            audio.write_bytes(b"audio")
            session = FakeSession(FakeResponse(payload={"text": "转写内容"}))
            config = runtime_config()["transcription_api"]

            with mock.patch.dict("os.environ", {"COURSE_NOTE_API_KEY": "test-key"}):
                result = course_note.transcribe(
                    audio, config, "zh", session=session, timeout=(1, 2)
                )

            self.assertEqual(result, "转写内容")
            url, kwargs = session.calls[0]
            self.assertEqual(url, "https://api.example.com/v1/audio/transcriptions")
            self.assertFalse(kwargs["allow_redirects"])
            self.assertEqual(kwargs["timeout"], (1, 2))

    def test_transcribe_rejects_replacement_and_control_characters(self):
        with tempfile.TemporaryDirectory() as directory:
            audio = Path(directory) / "chunk.mp3"
            audio.write_bytes(b"audio")
            config = runtime_config()["transcription_api"]
            for text in (
                "bad \ufffd",
                "bad \x00",
                "\x0bbad",
                "\x0cbad",
                "\u0085bad",
            ):
                session = FakeSession(FakeResponse(payload={"text": text}))
                with self.subTest(text=repr(text)), mock.patch.dict(
                    "os.environ", {"COURSE_NOTE_API_KEY": "test-key"}
                ):
                    with self.assertRaisesRegex(ValueError, "转写"):
                        course_note.transcribe(audio, config, "zh", session=session)


class NotesOnlyTests(unittest.TestCase):
    def test_processing_preserves_transcript_sentinels(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "lesson.md"
            source.write_text("课程内容", encoding="utf-8")
            output = root / "lesson-notes.md"
            raw = root / "lesson-raw-transcript.md"
            corrected = root / "lesson-corrected-transcript.md"
            raw.write_text("keep raw", encoding="utf-8")
            corrected.write_text("keep corrected", encoding="utf-8")
            job = course_note.CourseJob("lesson", source, (), "", output)

            result = course_note.process_course(
                job,
                runtime_config(),
                "template",
                generate=lambda *args, **kwargs: valid_note("lesson"),
            )

            self.assertEqual(result, "created")
            self.assertEqual(raw.read_text(encoding="utf-8"), "keep raw")
            self.assertEqual(corrected.read_text(encoding="utf-8"), "keep corrected")
            self.assertEqual(
                {path.name for path in root.glob("*")},
                {
                    "lesson.md",
                    "lesson-notes.md",
                    "lesson-raw-transcript.md",
                    "lesson-corrected-transcript.md",
                },
            )

    def test_valid_note_is_skipped_without_generation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "lesson.md"
            output = root / "lesson-notes.md"
            source.write_text("课程内容", encoding="utf-8")
            output.write_text(valid_note("lesson"), encoding="utf-8")
            job = course_note.CourseJob("lesson", source, (), "", output)

            result = course_note.process_course(
                job,
                runtime_config(),
                "template",
                generate=mock.Mock(side_effect=AssertionError("must not generate")),
            )

            self.assertEqual(result, "skipped")

    def test_processing_rejects_output_that_matches_its_input(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "lesson-notes.md"
            source.write_text("original transcript", encoding="utf-8")
            job = course_note.CourseJob("lesson", source, (), "", source)
            generate = mock.Mock(return_value=valid_note("lesson"))

            with self.assertRaisesRegex(ValueError, "输出路径与输入冲突"):
                course_note.process_course(
                    job, runtime_config(), "template", generate=generate
                )

            generate.assert_not_called()
            self.assertEqual(
                source.read_text(encoding="utf-8"), "original transcript"
            )

    def test_processing_rejects_existing_note_for_a_different_title(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "lesson.md"
            source.write_text("课程内容", encoding="utf-8")
            output = root / "A-B-notes.md"
            original = valid_note("A/B")
            output.write_text(original, encoding="utf-8")
            job = course_note.CourseJob("A:B", source, (), "", output)
            generate = mock.Mock(return_value=valid_note("A:B"))

            with self.assertRaisesRegex(ValueError, "属于其他课程"):
                course_note.process_course(
                    job, runtime_config(), "template", generate=generate
                )

            generate.assert_not_called()
            self.assertEqual(output.read_text(encoding="utf-8"), original)

    def test_output_lock_prevents_parallel_processing_and_is_cleaned(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "lesson.md"
            output = root / "lesson-notes.md"
            source.write_text("课程内容", encoding="utf-8")
            job = course_note.CourseJob("lesson", source, (), "", output)
            generate = mock.Mock(return_value=valid_note("lesson"))

            with course_note.output_lock(output):
                with self.assertRaises(course_note.OutputLockedError):
                    course_note.process_course(
                        job, runtime_config(), "template", generate=generate
                    )

            generate.assert_not_called()
            self.assertEqual(list(root.glob("*.lock")), [])

    def test_output_lock_recovers_after_process_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "lesson-notes.md"
            program = """
import importlib.util
import os
import sys
from pathlib import Path

spec = importlib.util.spec_from_file_location("course_note_crash", sys.argv[1])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
with module.output_lock(Path(sys.argv[2])):
    os._exit(0)
"""
            environment = os.environ.copy()
            environment["PYTHONUTF8"] = "1"
            completed = subprocess.run(
                [sys.executable, "-c", program, str(SCRIPT), str(output)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=environment,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)

            with course_note.output_lock(output):
                pass
            self.assertEqual(list(Path(directory).glob("*.lock")), [])

    def test_batch_preflight_rejects_cross_course_input_overlap(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.md"
            second = root / "second.md"
            first.write_text("first", encoding="utf-8")
            second.write_text("second", encoding="utf-8")
            jobs = [
                course_note.CourseJob("first", first, (), "", second),
                course_note.CourseJob(
                    "second", second, (), "", root / "second-notes.md"
                ),
            ]
            process = mock.Mock(return_value="created")

            with self.assertRaisesRegex(ValueError, "输出路径与输入冲突"):
                course_note.run_batch(
                    jobs,
                    runtime_config(),
                    "template",
                    workers=2,
                    process=process,
                )

            process.assert_not_called()
            self.assertEqual(second.read_text(encoding="utf-8"), "second")

    def test_processing_retries_transcription_timeouts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "lesson.mp4"
            source.write_bytes(b"media")
            job = course_note.CourseJob(
                "lesson", source, (), "", root / "lesson-notes.md"
            )
            delays = []
            transcribe = mock.Mock(
                side_effect=[requests.Timeout("temporary"), "转写内容"]
            )

            with mock.patch.object(
                course_note, "prepare_audio", return_value=[source]
            ), mock.patch.object(course_note, "transcribe", transcribe):
                result = course_note.process_course(
                    job,
                    runtime_config(retries=1),
                    "template",
                    generate=lambda *args, **kwargs: valid_note("lesson"),
                    sleep=delays.append,
                )

            self.assertEqual(result, "created")
            self.assertEqual(transcribe.call_count, 2)
            self.assertEqual(delays, [1])

    def test_batch_isolates_failures(self):
        jobs = [
            course_note.CourseJob("ok", Path("ok"), (), "", Path("ok-notes.md")),
            course_note.CourseJob("bad", Path("bad"), (), "", Path("bad-notes.md")),
        ]

        def process(job, *args, **kwargs):
            if job.title == "bad":
                raise RuntimeError("failed")
            return "created"

        failures = course_note.run_batch(
            jobs, runtime_config(), "template", workers=2, process=process
        )

        self.assertEqual(failures, [("bad", "failed")])

    def test_main_returns_nonzero_for_batch_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "lesson.md"
            source.write_text("课程", encoding="utf-8")
            manifest = root / "manifest.json"
            manifest.write_text(
                json.dumps([{"title": "课程", "input": "lesson.md"}], ensure_ascii=False),
                encoding="utf-8",
            )
            with mock.patch.object(
                course_note, "run_batch", return_value=[("课程", "failed")]
            ), redirect_stderr(io.StringIO()):
                result = course_note.main(
                    [
                        "--manifest",
                        str(manifest),
                        "--config",
                        str(
                            ROOT
                            / "skills"
                            / "course-note-ai"
                            / "assets"
                            / "config.example.toml"
                        ),
                        "--output-dir",
                        str(root / "out"),
                    ]
                )

            self.assertEqual(result, 1)

    def test_init_config_creates_once_without_overwriting(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.toml"
            with redirect_stdout(io.StringIO()):
                self.assertEqual(
                    course_note.main(["--init-config", "--config", str(config)]), 0
                )
                self.assertTrue(config.is_file())
                config.write_text("marker", encoding="utf-8")
                self.assertEqual(
                    course_note.main(["--init-config", "--config", str(config)]), 0
                )
            self.assertEqual(config.read_text(encoding="utf-8"), "marker")

    def test_list_templates_contains_only_feynman(self):
        output = io.StringIO()
        with redirect_stdout(output):
            result = course_note.main(["--list-templates"])
        self.assertEqual(result, 0)
        self.assertEqual(output.getvalue().strip(), "feynman: 费曼学习笔记")

    def test_doctor_reports_missing_key_without_printing_a_value(self):
        config = (
            ROOT
            / "skills"
            / "course-note-ai"
            / "assets"
            / "config.example.toml"
        )
        output = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), redirect_stdout(output):
            result = course_note.main(["--doctor", "--config", str(config)])
        self.assertEqual(result, 1)
        self.assertIn("COURSE_NOTE_API_KEY", output.getvalue())
        self.assertNotIn("test-key", output.getvalue())


class CLIEntrypointTests(unittest.TestCase):
    def test_manifest_cli_has_all_helpers_defined_before_main_runs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "lesson.md").write_text("课程", encoding="utf-8")
            manifest = root / "manifest.json"
            manifest.write_text(
                json.dumps([{"title": "课程", "input": "lesson.md"}], ensure_ascii=False),
                encoding="utf-8",
            )
            config = (
                ROOT
                / "skills"
                / "course-note-ai"
                / "assets"
                / "config.example.toml"
            )
            environment = os.environ.copy()
            environment["PYTHONUTF8"] = "1"

            completed = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--manifest",
                    str(manifest),
                    "--config",
                    str(config),
                    "--output-dir",
                    str(root / "out"),
                    "--start",
                    "0",
                    "--end",
                    "0",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=environment,
                check=False,
            )

            self.assertNotEqual(completed.returncode, 0)
            self.assertIn("课程范围无效", completed.stderr)
            self.assertNotIn("NameError", completed.stderr)


if __name__ == "__main__":
    unittest.main()
