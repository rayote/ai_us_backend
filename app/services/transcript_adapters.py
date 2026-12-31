from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import PurePosixPath
from typing import Any, NoReturn
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup, NavigableString, Tag

KST = ZoneInfo("Asia/Seoul")
SCHEMA_VERSION = "transcript-v1"
AI_MODE_PRODUCTS = {"AI 모드", "AI Mode"}
SEARCH_PRODUCTS = {"Search", "Google 검색", "검색"}
CLAUDE_MD_HEADING_RE = re.compile(
    r"^###\s+(?:(🙋)\s*사용자|(🤖)\s*Claude)(?:\s*·\s*(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}))?\s*$"
)
CLAUDE_MD_DIVIDER_RE = re.compile(r"^(?:-{3,}|\*{3,}|={3,})$")


class UnsupportedTranscriptError(ValueError):
    pass


class InvalidTranscriptSourceError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _is_macos_metadata(name: str) -> bool:
    path = PurePosixPath(name)
    return '__macosx' in {part.lower() for part in path.parts} or path.name.startswith('._')


def _missing_export_source(archive: zipfile.ZipFile, message: str) -> NoReturn:
    metadata_names = {"archive_browser.html", "summary.html", "readme.txt", ".ds_store"}
    if any(not member.is_dir() and not _is_macos_metadata(member.filename) and PurePosixPath(member.filename).name.lower() not in metadata_names for member in archive.infolist()):
        raise UnsupportedTranscriptError("필수 대화 파일이 없어 ZIP의 다른 자료 형식을 확인해야 합니다.")
    raise InvalidTranscriptSourceError("missing_required_files", message)


def normalize_export(
    tool: str | None, filename: str, content: bytes, participant_id: str
) -> tuple[str, str, dict[str, Any], list[str]]:
    name = filename.lower()
    selected_tool = (tool or "").lower()
    known_export = any(service in selected_tool for service in ("chatgpt", "claude", "grok", "gemini")) or (
        not selected_tool and any(service in name for service in ("claude", "grok", "takeout"))
    )
    if known_export and name.endswith(".zip") and not zipfile.is_zipfile(io.BytesIO(content)):
        raise InvalidTranscriptSourceError("invalid_archive", "ZIP 파일이 손상되었거나 올바른 ZIP이 아닙니다.")
    if "chatgpt" in selected_tool or (
        not selected_tool and name == "conversations.json"
    ):
        normalized, warnings = _normalize_chatgpt(content, participant_id)
        return (
            "chatgpt-json",
            "chatgpt-json-v1",
            normalized,
            warnings,
        )
    if "claude" in selected_tool or (not selected_tool and "claude" in name):
        source_kind, payload, warnings = _claude_source(content, name)
        if source_kind == "markdown":
            normalized, parse_warnings = _parse_claude_markdown(payload, participant_id)
            return (
                "claude-markdown",
                "claude-markdown-v1",
                normalized,
                warnings + parse_warnings,
            )
        normalized, parse_warnings = _parse_claude(payload, participant_id)
        return (
            "claude-json",
            "claude-json-v1",
            normalized,
            warnings + parse_warnings,
        )
    if "grok" in selected_tool or (not selected_tool and "grok" in name):
        payload, warning = _grok_payload(content)
        return (
            "grok-json",
            "grok-json-v1",
            _parse_grok(payload, participant_id),
            warning,
        )
    if "gemini" in selected_tool or (not selected_tool and "takeout" in name):
        payload, source_name = _gemini_payload(content)
        normalized = _parse_gemini(payload, participant_id)
        warnings = [f"ZIP 내부의 {source_name} 파일을 파싱했습니다."] if source_name else []
        if normalized["platform"] == "google_ai_mode":
            warnings.append("Google 검색 AI 모드 자료입니다. Gemini 앱 대화와 구분해 보존합니다.")
            uncertain = sum(any(turn["role"] == "unknown" for turn in session["turns"])
                            for session in normalized["sessions"])
            if uncertain:
                warnings.append(f"입력 유형을 확인하지 못한 활동 {uncertain}건은 unknown 역할로 보존했습니다.")
            return "google-ai-mode-takeout-html", "google-ai-mode-takeout-html-v1", normalized, warnings
        return (
            "gemini-takeout-html",
            "gemini-takeout-html-v2",
            normalized,
            warnings,
        )
    raise UnsupportedTranscriptError(
        f"{filename} 파일 형식에 대한 parser adapter가 아직 없습니다."
    )


def _decode_json(content: bytes) -> Any:
    errors: list[str] = []
    for encoding in ("utf-8-sig", "utf-8", "cp949", "euc-kr"):
        try:
            return json.loads(content.decode(encoding))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            errors.append(f"{encoding}: {error}")
    raise ValueError(
        "JSON 파일 인코딩 또는 형식을 읽을 수 없습니다. " + " / ".join(errors)
    )


def _is_grok_export(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    conversations = payload.get("conversations")
    if not isinstance(conversations, list) or not conversations:
        return False
    for item in conversations:
        if not isinstance(item, dict):
            return False
        if not isinstance(item.get("conversation"), dict):
            return False
        responses = item.get("responses")
        if not isinstance(responses, list):
            return False
        if not all(
            isinstance(row, dict) and isinstance(row.get("response"), dict)
            for row in responses
        ):
            return False
    return True


def find_grok_export_member(archive: zipfile.ZipFile) -> str:
    candidates = [name for name in archive.namelist() if not _is_macos_metadata(name) and name.lower().endswith(".json")]
    if not candidates:
        _missing_export_source(archive, "ZIP 파일 안에 필수 Grok 대화 JSON이 없습니다.")
    candidates.sort(
        key=lambda name: (
            "grok" not in name.lower() and "conversation" not in name.lower(),
            name.lower(),
        )
    )
    for name in candidates:
        try:
            payload = _decode_json(archive.read(name))
        except ValueError:
            continue
        if _is_grok_export(payload):
            return name
    raise ValueError(
        "ZIP 파일 안에서 올바른 Grok 대화 내보내기 파일을 찾지 못했습니다."
    )


def _is_claude_export(payload: Any) -> bool:
    if not isinstance(payload, list) or not payload:
        return False
    for conversation in payload:
        if not isinstance(conversation, dict) or not isinstance(
            conversation.get("uuid"), str
        ):
            return False
        messages = conversation.get("chat_messages")
        if not isinstance(messages, list):
            return False
        for message in messages:
            if not isinstance(message, dict):
                return False
            if message.get("sender") not in {"human", "assistant"}:
                return False
    return True


def _is_claude_markdown_candidate(name: str) -> bool:
    return not _is_macos_metadata(name) and name.lower().endswith((".md", ".markdown"))


def _claude_markdown_turns(text: str) -> tuple[str, list[dict[str, Any]]]:
    preamble: list[str] = []
    turns: list[dict[str, Any]] = []
    current_role: str | None = None
    current_timestamp: str | None = None
    current_lines: list[str] = []
    fence_char: str | None = None
    fence_len = 0

    def _flush() -> None:
        if current_role is None:
            return
        lines = list(current_lines)
        while lines and (not lines[0].strip() or CLAUDE_MD_DIVIDER_RE.match(lines[0].strip())):
            lines.pop(0)
        while lines and (not lines[-1].strip() or CLAUDE_MD_DIVIDER_RE.match(lines[-1].strip())):
            lines.pop()
        body = "\n".join(lines).strip()
        if not body:
            return
        turns.append(
            {
                "turnId": len(turns) + 1,
                "role": current_role,
                "content": body,
                "contentFormat": "markdown" if current_role == "assistant" else "plainText",
                "timestamp": current_timestamp,
                "turnMetadata": None,
            }
        )

    for raw_line in text.splitlines():
        stripped = raw_line.lstrip()
        fence_match = re.match(r"^(`{3,}|~{3,})(.*)$", stripped)
        if fence_match:
            marker, rest = fence_match.group(1), fence_match.group(2)
            if fence_char is None:
                if marker[0] == "~" or "`" not in rest:
                    fence_char, fence_len = marker[0], len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len and not rest.strip():
                fence_char, fence_len = None, 0
        if fence_char is None:
            heading_match = CLAUDE_MD_HEADING_RE.match(raw_line.strip())
            if heading_match:
                _flush()
                current_role = "user" if heading_match.group(1) else "assistant"
                current_timestamp = _kst_ymd_hm(heading_match.group(3))
                current_lines = []
                continue
        if current_role is None:
            preamble.append(raw_line)
        else:
            current_lines.append(raw_line)

    _flush()
    title = ""
    for line in preamble:
        stripped = line.strip()
        if stripped.startswith("# ") and not stripped.startswith("##"):
            title = stripped[2:].strip()
            break
    return title, turns


def _is_claude_markdown(content: bytes) -> bool:
    try:
        text = _decode_html(content)
    except ValueError:
        return False
    _, turns = _claude_markdown_turns(text)
    return any(turn["role"] == "user" for turn in turns) and any(
        turn["role"] == "assistant" for turn in turns
    )


def find_claude_export_member(archive: zipfile.ZipFile) -> str:
    candidates = [name for name in archive.namelist() if not _is_macos_metadata(name) and name.lower().endswith(".json")]
    if not candidates:
        md_candidates = sorted(
            [
                member.filename
                for member in archive.infolist()
                if not member.is_dir() and _is_claude_markdown_candidate(member.filename)
            ],
            key=lambda name: (PurePosixPath(name).name.lower(), name.lower()),
        )
        for md_name in md_candidates:
            if _is_claude_markdown(archive.read(md_name)):
                return md_name
        _missing_export_source(archive, "ZIP 파일 안에 필수 Claude 대화 JSON이 없습니다.")
    candidates.sort(
        key=lambda name: (
            PurePosixPath(name).name.lower() != "conversations.json",
            name.lower(),
        )
    )
    metadata_only = True
    for name in candidates:
        try:
            payload = _decode_json(archive.read(name))
        except ValueError:
            metadata_only = False
            continue
        if _is_claude_export(payload):
            return name
        account_rows = isinstance(payload, list) and bool(payload) and all(
            isinstance(row, dict)
            and {"uuid", "email_address", "full_name", "verified_phone_number"} == set(row)
            for row in payload
        )
        login_events = isinstance(payload, dict) and set(payload) == {"login_events"}
        project_settings = isinstance(payload, dict) and set(payload) == {
            "uuid", "name", "description", "creator", "created_at", "updated_at",
            "is_private", "is_starter_project", "prompt_template", "docs",
        }
        metadata_only = metadata_only and (account_rows or login_events or project_settings)
    if metadata_only and all(
        member.is_dir() or _is_macos_metadata(member.filename) or member.filename in candidates
        or PurePosixPath(member.filename).name.lower() in {"readme.txt", ".ds_store"}
        for member in archive.infolist()
    ):
        raise InvalidTranscriptSourceError("missing_required_files", "Claude 계정 또는 프로젝트 설정만 있고 대화 파일이 없습니다.")
    raise ValueError(
        "ZIP 파일 안에서 올바른 Claude conversations.json을 찾지 못했습니다."
    )


def find_chatgpt_export_members(archive: zipfile.ZipFile) -> list[str]:
    legacy: list[str] = []
    shards: list[tuple[int, str]] = []
    for member in archive.infolist():
        if member.is_dir() or _is_macos_metadata(member.filename):
            continue
        name = PurePosixPath(member.filename).name.lower()
        if name == "conversations.json":
            legacy.append(member.filename)
        elif match := re.fullmatch(r"conversations-([0-9]+)\.json", name):
            shards.append((int(match.group(1)), member.filename))
    if not legacy and not shards:
        html_exports = []
        for member in archive.infolist():
            if member.is_dir() or _is_macos_metadata(member.filename) or not member.filename.lower().endswith((".html", ".htm")):
                continue
            try:
                _chatgpt_html_payload(archive.read(member))
            except UnsupportedTranscriptError:
                continue
            html_exports.append(member.filename)
        if len(html_exports) == 1:
            return html_exports
        if len(html_exports) > 1:
            raise UnsupportedTranscriptError("복수의 ChatGPT HTML 내보내기가 있어 원본을 분리해야 합니다.")
        _missing_export_source(
            archive,
            "ZIP 파일 안에서 ChatGPT conversations.json 또는 분할 파일을 찾지 못했습니다."
        )
    if len(legacy) > 1 or (legacy and shards):
        raise ValueError("ZIP에 여러 ChatGPT 내보내기 구성이 섞여 있습니다.")
    if legacy:
        return legacy
    shards.sort()
    if len({str(PurePosixPath(name).parent) for _, name in shards}) != 1:
        raise ValueError("ChatGPT 분할 파일은 같은 폴더에 있어야 합니다.")
    if [index for index, _ in shards] != list(range(len(shards))):
        raise ValueError("ChatGPT 분할 파일 번호가 누락되거나 중복되었습니다.")
    return [name for _, name in shards]


def _chatgpt_html_payload(content: bytes) -> bytes:
    document = BeautifulSoup(_decode_html(content), "html.parser")
    matches = []
    for script in document.find_all("script"):
        source = script.string or ""
        assignment = re.search(r"(?:^|[;\n])\s*(?:var|let|const)\s+jsonData\s*=\s*", source)
        if assignment is None:
            continue
        try:
            payload, end = json.JSONDecoder().raw_decode(source[assignment.end():])
        except ValueError:
            continue
        tail = source[assignment.end() + end:]
        if not re.match(
            r"^[ \t]*(?:$|;|(?:\r?\n(?:\s*(?:$|//|/\*|(?:var|let|const|function)\b))))",
            tail,
        ):
            continue
        if isinstance(payload, list) and payload and all(
            isinstance(item, dict) and isinstance(item.get("mapping"), dict)
            and (item.get("current_node") is None or isinstance(item.get("current_node"), str))
            for item in payload
        ):
            matches.append(payload)
    if len(matches) != 1:
        raise UnsupportedTranscriptError("HTML 안에 단일 정식 ChatGPT 대화 JSON이 없습니다.")
    return json.dumps(matches[0], ensure_ascii=False).encode("utf-8")


def _normalize_chatgpt(
    content: bytes, participant_id: str
) -> tuple[dict[str, Any], list[str]]:
    if not zipfile.is_zipfile(io.BytesIO(content)):
        if content.lstrip().startswith((b"<", b"\xef\xbb\xbf<", b"\xff\xfe<\x00", b"\xfe\xff\x00<")):
            content = _chatgpt_html_payload(content)
        return _parse_chatgpt(content, participant_id), []
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        source_names = find_chatgpt_export_members(archive)
        sessions: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        warnings: list[str] = []
        for source_name in source_names:
            try:
                payload = archive.read(source_name)
                if source_name.lower().endswith((".html", ".htm")):
                    payload = _chatgpt_html_payload(payload)
                normalized = _parse_chatgpt(payload, participant_id)
            except ValueError as error:
                raise ValueError(f"ChatGPT {source_name} 파일을 파싱하지 못했습니다.") from error
            for session in normalized["sessions"]:
                session_id = session["sessionId"]
                if len(source_names) > 1 and session_id in seen_ids:
                    raise ValueError("ChatGPT 분할 파일에 중복 대화 ID가 있습니다.")
                seen_ids.add(session_id)
                sessions.append(session)
            warnings.append(f"ZIP 내부의 {source_name} 파일을 파싱했습니다.")
        return _summary(participant_id, "chatgpt", "chatgpt_export_json", sessions), warnings


def _claude_source(content: bytes, filename: str = "") -> tuple[str, bytes, list[str]]:
    if not zipfile.is_zipfile(io.BytesIO(content)):
        if filename.lower().endswith((".md", ".markdown")) or _is_claude_markdown(content):
            return "markdown", content, []
        return "json", content, []
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        source_name = find_claude_export_member(archive)
        kind = "markdown" if _is_claude_markdown_candidate(source_name) else "json"
        return kind, archive.read(source_name), [
            f"ZIP 내부의 {source_name} 파일을 파싱했습니다."
        ]


def _claude_payload(content: bytes) -> tuple[bytes, list[str]]:
    _, payload, warnings = _claude_source(content)
    return payload, warnings


def _grok_payload(content: bytes) -> tuple[bytes, list[str]]:
    if not zipfile.is_zipfile(io.BytesIO(content)):
        return content, []
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        source_name = find_grok_export_member(archive)
        return archive.read(source_name), [
            f"ZIP 내부의 {source_name} 파일을 파싱했습니다."
        ]


def _decode_html(content: bytes) -> str:
    encodings = ["utf-8-sig", "utf-8", "cp949", "euc-kr"]
    if content.startswith((b"\xff\xfe", b"\xfe\xff")):
        encodings = ["utf-16", *encodings]
    elif b"\x00" in content[:256]:
        encodings = [*encodings, "utf-16-le", "utf-16-be"]
    for encoding in encodings:
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError("HTML 파일 인코딩을 읽을 수 없습니다.")


def _gemini_payload(content: bytes) -> tuple[bytes, str | None]:
    if not zipfile.is_zipfile(io.BytesIO(content)):
        return content, None
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        source_name = find_gemini_export_member(archive)
        return archive.read(source_name), source_name


def find_gemini_export_member(archive: zipfile.ZipFile) -> str:
    candidates = [
        name for name in archive.namelist()
        if not _is_macos_metadata(name) and name.lower().endswith((".html", ".htm"))
    ]
    source_name = next(
        (
            name for name in candidates
            if "gemini" in name.lower()
            and PurePosixPath(name).name.lower().replace(" ", "") in {"myactivity.html", "내활동.html"}
        ),
        next((name for name in candidates if "gemini" in name.lower()), None),
    )
    if source_name is not None:
        preferred = _GeminiTakeoutParser()
        preferred.feed(_decode_html(archive.read(source_name)))
        if not preferred.activities:
            alternatives = []
            unknown_content = False
            for name in candidates:
                if name == source_name:
                    continue
                html = _decode_html(archive.read(name))
                parser = _GeminiTakeoutParser()
                parser.feed(html)
                gemini_products = bool(parser.products) and all(
                    re.fullmatch(r"(?:Gemini|Bard)(?:\s+Apps?|\s+앱)?", product, re.IGNORECASE)
                    for product in parser.products
                )
                ai_mode_products = bool(parser.products & AI_MODE_PRODUCTS) and parser.products <= (
                    AI_MODE_PRODUCTS | SEARCH_PRODUCTS
                )
                if parser.activities and (gemini_products or ai_mode_products):
                    alternatives.append(name)
                else:
                    document = BeautifulSoup(html, "html.parser")
                    body = document.find("body") or document
                    unknown_content = unknown_content or bool(body.get_text().strip()) or bool(body.find(["img", "script", "iframe", "object"]))
            if len(alternatives) == 1:
                source_name = alternatives[0]
            elif len(alternatives) > 1 or unknown_content:
                raise UnsupportedTranscriptError("Gemini 안내 HTML 외의 자료 구조를 확인해야 합니다.")
    if source_name is None:
        verified = []
        custom_verified = []
        other_products = set()
        for name in candidates:
            is_std = PurePosixPath(name).name.lower().replace(" ", "") in {"myactivity.html", "내활동.html"}
            parser = _GeminiTakeoutParser()
            parser.feed(_decode_html(archive.read(name)))
            if is_std:
                other_products.update(parser.products)
            gemini_products = parser.products and all(
                re.fullmatch(r"(?:Gemini|Bard)(?:\s+Apps?|\s+앱)?", product, re.IGNORECASE)
                for product in parser.products
            )
            ai_mode_products = bool(parser.products & AI_MODE_PRODUCTS) and parser.products <= (
                AI_MODE_PRODUCTS | SEARCH_PRODUCTS
            )
            if parser.activities and (gemini_products or ai_mode_products):
                if is_std:
                    verified.append(name)
                else:
                    custom_verified.append(name)
        if len(verified) == 1:
            source_name = verified[0]
        elif not verified and len(custom_verified) == 1:
            source_name = custom_verified[0]
        elif not verified and not custom_verified and other_products and all(
            product in {"Gmail", "Search", "YouTube", "Google 검색", "검색"}
            for product in other_products
        ):
            raise InvalidTranscriptSourceError("wrong_service_export", "Gemini 대화가 없는 다른 서비스 내보내기입니다.")
    if source_name is None:
        if any(not _is_macos_metadata(name) and name.lower().endswith(".json") for name in archive.namelist()):
            raise UnsupportedTranscriptError("Gemini 대화 HTML이 없어 ZIP의 JSON 형식을 확인해야 합니다.")
        if not any(PurePosixPath(name).name.lower().replace(" ", "") in {"myactivity.html", "내활동.html"} for name in candidates):
            _missing_export_source(archive, "ZIP 파일 안에 필수 Gemini 대화 파일이 없습니다.")
        raise ValueError("ZIP 파일 안에서 Gemini 내 활동 HTML 파일을 찾지 못했습니다.")
    return source_name


class _GeminiTakeoutParser(HTMLParser):
    _VOID_TAGS = {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "source",
        "track",
        "wbr",
    }
    _BLOCK_TAGS = {"p", "li", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "blockquote"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.activities: list[tuple[list[str], list[str], list[str]]] = []
        self.products: set[str] = set()
        self._header_parts: list[str] | None = None
        self._stack: list[tuple[str, set[str]]] = []
        self._direct: list[str] | None = None
        self._blocks: list[str] | None = None
        self._block_parts: list[str] | None = None
        self._links: list[str] | None = None
        self._in_body = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        classes = set(dict(attrs).get("class", "").split())
        self._stack.append((tag, classes))
        if "outer-cell" in classes:
            self._direct, self._blocks, self._links = [], [], []
        elif "header-cell" in classes:
            self._header_parts = []
        elif self._links is not None and tag == "a":
            href = dict(attrs).get("href")
            if href:
                self._links.append(href)
        elif self._direct is not None and "content-cell" in classes:
            self._in_body = (
                "mdl-typography--caption" not in classes
                and "mdl-typography--text-right" not in classes
            )
        elif self._in_body and self._blocks is not None and tag in self._BLOCK_TAGS:
            self._block_parts = []
        if tag in self._VOID_TAGS:
            self._stack.pop()

    def handle_endtag(self, tag: str) -> None:
        if tag == "div" and self._stack and "header-cell" in self._stack[-1][1]:
            self.products.add(" ".join(self._header_parts or []))
            self._header_parts = None
        if self._block_parts is not None and tag in self._BLOCK_TAGS:
            text = " ".join(self._block_parts).strip()
            if text and self._blocks is not None:
                self._blocks.append(text)
            self._block_parts = None
        if tag == "div" and self._stack and "content-cell" in self._stack[-1][1]:
            self._in_body = False
        if tag == "div" and self._stack and "outer-cell" in self._stack[-1][1]:
            if (
                self._direct is not None
                and self._blocks is not None
                and self._links is not None
            ):
                self.activities.append((self._direct, self._blocks, self._links))
            self._direct = None
            self._blocks = None
            self._links = None
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index][0] == tag:
                del self._stack[index:]
                break

    def handle_data(self, data: str) -> None:
        text = " ".join(data.split())
        if text and self._header_parts is not None:
            self._header_parts.append(text)
        if not text or self._direct is None or not self._in_body:
            return
        if self._block_parts is not None:
            self._block_parts.append(text)
        elif self._stack and "content-cell" in self._stack[-1][1]:
            self._direct.append(text)


def _gemini_timestamp(value: str) -> str | None:
    match = re.search(
        r"(\d{4})\.\s*(\d{1,2})\.\s*(\d{1,2})\.\s*(오전|오후)\s*(\d{1,2}):(\d{2}):(\d{2})\s*KST",
        value,
    )
    if match is None:
        return None
    year, month, day, period, hour, minute, second = match.groups()
    hour_value = int(hour) % 12 + (12 if period == "오후" else 0)
    return datetime(
        int(year),
        int(month),
        int(day),
        hour_value,
        int(minute),
        int(second),
        tzinfo=KST,
    ).isoformat()


def _gemini_conversation_id(links: list[str]) -> str | None:
    for link in links:
        parsed = urlparse(link)
        if parsed.hostname not in {"gemini.google.com", "bard.google.com"}:
            continue
        parts = [part for part in parsed.path.split("/") if part]
        if (
            len(parts) >= 2
            and parts[-2] == "app"
            and re.fullmatch(r"[A-Za-z0-9_-]+", parts[-1])
        ):
            return parts[-1]
    return None


def _parse_gemini(content: bytes, participant_id: str) -> dict[str, Any]:
    parser = _GeminiTakeoutParser()
    parser.feed(_decode_html(content))
    if parser.products & AI_MODE_PRODUCTS:
        if not parser.products <= AI_MODE_PRODUCTS | SEARCH_PRODUCTS:
            raise UnsupportedTranscriptError("AI 모드와 다른 제품의 활동이 섞여 있어 파일을 분리해야 합니다.")
        return _parse_google_ai_mode(content, participant_id)
    grouped: dict[str, list[tuple[int, str | None, str, str]]] = {}
    for index, (direct, blocks, links) in enumerate(parser.activities, start=1):
        timestamps = [_gemini_timestamp(value) for value in direct]
        timestamp = next((value for value in timestamps if value is not None), None)
        prompt = next(
            (value for value in direct if _gemini_timestamp(value) is None), ""
        )
        prompt = re.sub(r"\s*항목을 검색함\s*$", "", prompt).strip()
        response = "\n".join(blocks).strip()
        if prompt or response:
            session_id = _gemini_conversation_id(links) or f"takeout-{index}"
            grouped.setdefault(session_id, []).append(
                (index, timestamp, prompt, response)
            )
    sessions: list[dict[str, Any]] = []
    for session_id, activities in grouped.items():
        activities.sort(key=lambda item: (item[1] is None, item[1] or "", item[0]))
        turns: list[dict[str, Any]] = []
        for _, timestamp, prompt, response in activities:
            if prompt:
                turns.append(
                    {
                        "turnId": len(turns) + 1,
                        "role": "user",
                        "content": prompt,
                        "timestamp": timestamp,
                    }
                )
            if response:
                turns.append(
                    {
                        "turnId": len(turns) + 1,
                        "role": "assistant",
                        "content": response,
                        "timestamp": timestamp,
                    }
                )
        if turns:
            title = next((prompt for _, _, prompt, _ in activities if prompt), "")
            sessions.append(_session("gemini", session_id, title[:80], turns))
    sessions.sort(
        key=lambda session: (
            session["sessionMetadata"].get("startTime") is None,
            session["sessionMetadata"].get("startTime") or "",
        )
    )
    if not sessions:
        document = BeautifulSoup(_decode_html(content), "html.parser")
        body = document.find("body") or document
        if not body.get_text().strip() and all(
            tag.name in {"html", "body", "div", "span", "p", "br", "section", "article", "main"}
            and set(tag.attrs) <= {"class", "style"}
            for tag in body.find_all(True)
        ):
            raise InvalidTranscriptSourceError("missing_required_files", "HTML 파일에 대화 내용이 없습니다.")
        raise ValueError("Gemini 내 활동 HTML에서 대화 내역을 찾지 못했습니다.")
    return _summary(participant_id, "gemini", "gemini_takeout_html", sessions)


def _parse_google_ai_mode(content: bytes, participant_id: str) -> dict[str, Any]:
    document = BeautifulSoup(_decode_html(content), "html.parser")
    sessions = []
    for index, card in enumerate(document.select(".outer-cell"), start=1):
        header = card.select_one(".header-cell")
        if header is None or header.get_text(" ", strip=True) not in AI_MODE_PRODUCTS:
            continue
        body = next((cell for cell in card.select(".content-cell")
                     if not {"mdl-typography--caption", "mdl-typography--text-right"}
                     .intersection(cell.get("class", []))), None)
        if body is None:
            continue
        for hidden in body.select("script, style"):
            hidden.decompose()
        leading, response_nodes = [], []
        prompt = ""
        prompt_evidence = "none"
        in_response = False
        for child in body.children:
            if isinstance(child, Tag) and child.name in {
                "p", "div", "ul", "ol", "pre", "table", "blockquote",
                "h1", "h2", "h3", "h4", "h5", "h6", "hr",
            }:
                in_response = True
            if in_response:
                response_nodes.append(child)
            elif isinstance(child, Tag):
                if child.name == "br":
                    leading.append("\n")
                else:
                    text = child.get_text(" ", strip=True)
                    leading.append(text)
                    if child.name == "a" and not prompt:
                        link = urlparse(child.get("href", ""))
                        if link.hostname in {"google.com", "www.google.com", "www.google.co.kr"} and parse_qs(link.query).get("q"):
                            prompt = text
                            prompt_evidence = "linked_query"
            elif isinstance(child, NavigableString):
                leading.append(str(child))
        lines = [" ".join(line.split()) for line in "".join(leading).splitlines() if line.strip()]
        timestamp = next((value for line in lines if (value := _gemini_timestamp(line))), None)
        if not prompt:
            prompt = next((line for line in lines if _gemini_timestamp(line) is None), "")
            if prompt:
                prompt_evidence = "search_action" if re.search(r"(?:항목을 검색함|검색함)\s*$", prompt) else "unverified_activity_text"
            prompt = re.sub(r"\s*(?:항목을 검색함|검색함)\s*$", "", prompt).strip()
        response_parts = []
        for child in response_nodes:
            if isinstance(child, Tag):
                text = child.get_text(" " if child.name != "pre" else "", strip=child.name != "pre").strip()
                label = child.find(["strong", "b"], recursive=False)
                if child.name == "p" and label is not None and re.fullmatch(
                    r"(?:Prompt|프롬프트|질문)\s*[:：]?", label.get_text(" ", strip=True), re.IGNORECASE,
                ):
                    remainder = text.removeprefix(label.get_text(" ", strip=True)).strip()
                    if prompt and remainder == prompt:
                        prompt_evidence = "explicit_prompt_label"
                        continue
                    if not prompt and remainder:
                        prompt = remainder
                        prompt_evidence = "explicit_prompt_label"
                        continue
            else:
                text = str(child).strip()
            if text:
                response_parts.append(text)
        response = "\n".join(response_parts)
        turns = []
        if not response and card.find("img") is not None and prompt_evidence == "search_action":
            prompt_evidence = "unverified_image_activity"
        prompt_role = "unknown" if prompt_evidence.startswith("unverified_") else "user"
        for role, text in [(prompt_role, prompt), ("assistant", response)]:
            if text:
                turns.append({"turnId": len(turns) + 1, "role": role,
                              "content": text, "timestamp": timestamp})
        if turns:
            session = _session("google_ai_mode", f"takeout-{index}", prompt[:80], turns)
            session["sessionMetadata"]["sourceProduct"] = "google_ai_mode"
            session["sessionMetadata"]["groupingBasis"] = "activity_card"
            session["sessionMetadata"]["promptEvidence"] = prompt_evidence
            session["sessionMetadata"]["responseMissing"] = not bool(response)
            sessions.append(session)
    sessions.sort(key=lambda session: (session["sessionMetadata"].get("startTime") is None,
                                       session["sessionMetadata"].get("startTime") or ""))
    if not sessions:
        raise UnsupportedTranscriptError("AI 모드 활동 HTML에서 대화 본문을 확인하지 못했습니다.")
    return _summary(participant_id, "google_ai_mode", "google_ai_mode_takeout_html", sessions)


def _iso(value: object) -> str | None:
    try:
        return (
            datetime.fromtimestamp(float(value), tz=UTC).astimezone(KST).isoformat()
            if value
            else None
        )
    except (TypeError, ValueError, OSError):
        return None


def _kst_ymd_hm(value: str | None) -> str | None:
    if not value:
        return None
    try:
        parsed = datetime.strptime(value.strip(), "%Y-%m-%d %H:%M")
    except ValueError:
        return None
    return parsed.replace(tzinfo=KST).isoformat()


def _iso_datetime(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(KST).isoformat()


def _summary(
    participant_id: str, platform: str, source_type: str, sessions: list[dict[str, Any]]
) -> dict[str, Any]:
    starts = [
        item["sessionMetadata"]["startTime"]
        for item in sessions
        if item["sessionMetadata"].get("startTime")
    ]
    ends = [
        item["sessionMetadata"]["endTime"]
        for item in sessions
        if item["sessionMetadata"].get("endTime")
    ]
    return {
        "participantId": participant_id,
        "platform": platform,
        "sourceType": source_type,
        "schemaVersion": SCHEMA_VERSION,
        "parsedAt": datetime.now(UTC).isoformat(),
        "summary": {
            "totalSessions": len(sessions),
            "totalTurns": sum(len(item["turns"]) for item in sessions),
            "firstActivityTime": min(starts) if starts else None,
            "lastActivityTime": max(ends) if ends else None,
        },
        "sessions": sessions,
    }


def _parse_chatgpt(content: bytes, participant_id: str) -> dict[str, Any]:
    conversations = _decode_json(content)
    if not isinstance(conversations, list):
        raise ValueError("ChatGPT conversations.json은 배열이어야 합니다.")
    sessions: list[dict[str, Any]] = []
    for conversation in conversations:
        if not isinstance(conversation, dict):
            continue
        mapping = conversation.get("mapping") or {}
        current = conversation.get("current_node")
        path: list[dict[str, Any]] = []
        while current and isinstance(mapping, dict):
            node = mapping.get(current)
            if not isinstance(node, dict):
                break
            path.append(node)
            current = node.get("parent")
        path.reverse()
        turns: list[dict[str, Any]] = []
        for node in path:
            message = node.get("message")
            if not isinstance(message, dict):
                continue
            role = message.get("author", {}).get("role")
            if role not in {"user", "assistant"}:
                continue
            parts = message.get("content", {}).get("parts", [])
            text = "\n".join(
                part if isinstance(part, str) else str(part.get("text", ""))
                for part in parts
                if isinstance(part, (str, dict))
            ).strip()
            if not text:
                continue
            metadata = message.get("metadata") or {}
            turns.append(
                {
                    "turnId": len(turns) + 1,
                    "role": role,
                    "content": text,
                    "contentFormat": "markdown" if role == "assistant" else "plainText",
                    "timestamp": _iso(message.get("create_time")),
                    "turnMetadata": (
                        {"modelSlug": metadata.get("model_slug")}
                        if metadata.get("model_slug")
                        else None
                    ),
                }
            )
        if turns:
            sessions.append(
                _session(
                    "chatgpt",
                    conversation.get("conversation_id")
                    or conversation.get("id")
                    or "unknown",
                    conversation.get("title") or "",
                    turns,
                )
            )
    return _summary(participant_id, "chatgpt", "chatgpt_export_json", sessions)


def _parse_claude(
    content: bytes, participant_id: str
) -> tuple[dict[str, Any], list[str]]:
    conversations = _decode_json(content)
    if not _is_claude_export(conversations):
        raise ValueError("올바른 Claude conversations.json 구조가 아닙니다.")
    sessions: list[dict[str, Any]] = []
    empty_messages = 0
    attachment_messages = 0
    for index, conversation in enumerate(conversations, start=1):
        turns: list[dict[str, Any]] = []
        for message in conversation.get("chat_messages", []):
            attachments = message.get("attachments") or []
            files = message.get("files") or []
            if attachments or files:
                attachment_messages += 1
            text = message.get("text")
            if not isinstance(text, str) or not text.strip():
                empty_messages += 1
                continue
            role = "user" if message.get("sender") == "human" else "assistant"
            metadata = {
                "messageUuid": message.get("uuid"),
                "parentMessageUuid": message.get("parent_message_uuid"),
            }
            turn_metadata = {
                key: value for key, value in metadata.items() if value
            } or None
            turns.append(
                {
                    "turnId": len(turns) + 1,
                    "role": role,
                    "content": text.strip(),
                    "contentFormat": "markdown" if role == "assistant" else "plainText",
                    "timestamp": _iso_datetime(message.get("created_at")),
                    "turnMetadata": turn_metadata,
                }
            )
        if turns:
            title = conversation.get("name")
            sessions.append(
                _session(
                    "claude",
                    conversation.get("uuid") or f"conversation-{index}",
                    title if isinstance(title, str) else "",
                    turns,
                )
            )
    if not sessions:
        raise ValueError("Claude conversations.json에서 대화 내역을 찾지 못했습니다.")
    warnings: list[str] = []
    if attachment_messages:
        warnings.append(
            f"Claude 첨부 파일이 포함된 메시지 {attachment_messages}개의 파일 본문은 대화문에 포함하지 않았습니다."
        )
    if empty_messages:
        warnings.append(
            f"Claude 본문이 비어 있는 메시지 {empty_messages}개를 제외했습니다."
        )
    return (
        _summary(participant_id, "claude", "claude_export_json", sessions),
        warnings,
    )


def _parse_claude_markdown(
    content: bytes, participant_id: str
) -> tuple[dict[str, Any], list[str]]:
    text = _decode_html(content)
    title, turns = _claude_markdown_turns(text)
    if not any(turn["role"] == "user" for turn in turns) or not any(
        turn["role"] == "assistant" for turn in turns
    ):
        raise UnsupportedTranscriptError(
            "Claude 마크다운 대화 형식을 인식할 수 없습니다."
        )
    digest = hashlib.sha256(content).hexdigest()[:12]
    sessions = [_session("claude", f"markdown-{digest}", title, turns)]
    return (
        _summary(participant_id, "claude", "claude_export_json", sessions),
        [],
    )


def _parse_grok(content: bytes, participant_id: str) -> dict[str, Any]:
    data = _decode_json(content)
    if not _is_grok_export(data):
        raise ValueError("올바른 Grok 대화 내보내기 구조가 아닙니다.")
    sessions: list[dict[str, Any]] = []
    for item in data.get("conversations", []) if isinstance(data, dict) else []:
        conversation = item.get("conversation") or {}
        turns: list[dict[str, Any]] = []
        responses = [
            row.get("response") or {}
            for row in item.get("responses", [])
            if isinstance(row, dict)
        ]
        for response in sorted(
            responses,
            key=lambda row: (
                (row.get("create_time") or {}).get("$date", {}).get("$numberLong", 0)
            ),
        ):
            value = ((response.get("create_time") or {}).get("$date", {}) or {}).get(
                "$numberLong"
            )
            timestamp = _iso(float(value) / 1000) if value else None
            role = "user" if response.get("sender") == "human" else "assistant"
            metadata = response.get("metadata") or {}
            turns.append(
                {
                    "turnId": len(turns) + 1,
                    "role": role,
                    "content": response.get("message") or "",
                    "contentFormat": "markdown" if role == "assistant" else "plainText",
                    "timestamp": timestamp,
                    "turnMetadata": (
                        {
                            "model": response.get("model"),
                            "errors": metadata.get("stream_errors"),
                        }
                        if role == "assistant"
                        else None
                    ),
                }
            )
        if turns:
            sessions.append(
                _session(
                    "grok",
                    conversation.get("id") or "unknown",
                    conversation.get("title") or "",
                    turns,
                )
            )
    return _summary(participant_id, "grok", "grok_export_json", sessions)


def _session(
    platform: str, original_id: str, title: str, turns: list[dict[str, Any]]
) -> dict[str, Any]:
    timestamps = [turn["timestamp"] for turn in turns if turn.get("timestamp")]
    start, end = (timestamps[0], timestamps[-1]) if timestamps else (None, None)
    duration = (
        int(
            (
                datetime.fromisoformat(end) - datetime.fromisoformat(start)
            ).total_seconds()
        )
        if start and end
        else None
    )
    return {
        "sessionId": f"{platform}_{original_id}",
        "originalSessionId": original_id,
        "sessionTitle": title,
        "sessionMetadata": {
            "startTime": start,
            "endTime": end,
            "durationSeconds": duration,
            "totalTurns": len(turns),
            "userTurns": sum(turn["role"] == "user" for turn in turns),
            "assistantTurns": sum(turn["role"] == "assistant" for turn in turns),
        },
        "turns": turns,
    }
