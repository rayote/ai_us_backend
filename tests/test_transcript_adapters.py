import csv
import io
import json
import zipfile

import pytest
from app.services.transcript_adapters import (
    InvalidTranscriptSourceError,
    UnsupportedTranscriptError,
    normalize_export,
)
from app.services.transcript_runs import _project_transcript, normalized_to_csv


def test_gemini_empty_html_is_a_confirmed_source_error() -> None:
    with pytest.raises(InvalidTranscriptSourceError) as failure:
        normalize_export("gemini", "MyActivity.html", b"<div></div>", "participant-1")
    assert failure.value.code == "missing_required_files"


@pytest.mark.parametrize("content", [b"<div>unknown format</div>", b"<img src='capture.png'>", b"<div data-text='hello'></div>"])
def test_gemini_unrecognized_or_media_html_is_not_marked_empty(content: bytes) -> None:
    with pytest.raises(ValueError) as failure:
        normalize_export("gemini", "MyActivity.html", content, "participant-1")
    assert not isinstance(failure.value, InvalidTranscriptSourceError)


def test_chatgpt_adapter_follows_active_path() -> None:
    export = [
        {
            "id": "conversation-1",
            "title": "테스트",
            "current_node": "assistant",
            "mapping": {
                "root": {"parent": None, "message": None},
                "user": {
                    "parent": "root",
                    "message": {
                        "author": {"role": "user"},
                        "content": {"parts": ["안녕"]},
                        "create_time": 1_700_000_000,
                    },
                },
                "assistant": {
                    "parent": "user",
                    "message": {
                        "author": {"role": "assistant"},
                        "content": {"parts": ["반가워"]},
                        "create_time": 1_700_000_010,
                        "metadata": {"model_slug": "gpt-test"},
                    },
                },
            },
        }
    ]

    name, version, normalized, warnings = normalize_export(
        "chatgpt", "conversations.json", json.dumps(export).encode(), "participant-1"
    )

    assert (name, version, warnings) == ("chatgpt-json", "chatgpt-json-v1", [])
    assert normalized["summary"]["totalTurns"] == 2
    assert (
        normalized["sessions"][0]["turns"][1]["turnMetadata"]["modelSlug"] == "gpt-test"
    )


@pytest.mark.parametrize("payload", [
    [{"uuid": "synthetic", "email_address": "example@example.com", "full_name": "Synthetic", "verified_phone_number": None}],
    {"login_events": []},
    {"uuid": "synthetic", "name": "Synthetic", "description": "", "creator": {},
     "created_at": "", "updated_at": "", "is_private": True, "is_starter_project": False,
     "prompt_template": "", "docs": []},
])
def test_claude_known_metadata_only_archive_is_a_source_error(payload) -> None:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        zipper.writestr("metadata.json", json.dumps(payload))
    with pytest.raises(InvalidTranscriptSourceError) as failure:
        normalize_export("claude", "export.zip", archive.getvalue(), "participant-1")
    assert failure.value.code == "missing_required_files"


def test_claude_unknown_json_with_metadata_is_not_invalidated() -> None:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        zipper.writestr("account.json", json.dumps({"login_events": []}))
        zipper.writestr("unknown.json", json.dumps({"new_conversation_format": []}))
    with pytest.raises(ValueError) as failure:
        normalize_export("claude", "export.zip", archive.getvalue(), "participant-1")
    assert not isinstance(failure.value, InvalidTranscriptSourceError)


def test_chatgpt_adapter_extracts_conversations_json_from_zip() -> None:
    export = [
        {
            "id": "conversation-zip",
            "title": "압축 테스트",
            "current_node": "user",
            "mapping": {
                "user": {
                    "parent": None,
                    "message": {
                        "author": {"role": "user"},
                        "content": {"parts": ["압축 질문"]},
                        "create_time": 1_700_000_000,
                    },
                }
            },
        }
    ]
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        zipper.writestr("user.json", "{}")
        zipper.writestr(
            "nested/conversations.json", json.dumps(export, ensure_ascii=False).encode()
        )

    name, version, normalized, warnings = normalize_export(
        "chatgpt", "chatgpt-export.zip", archive.getvalue(), "participant-1"
    )

    assert (name, version) == ("chatgpt-json", "chatgpt-json-v1")
    assert normalized["summary"] == {
        "totalSessions": 1,
        "totalTurns": 1,
        "firstActivityTime": "2023-11-15T07:13:20+09:00",
        "lastActivityTime": "2023-11-15T07:13:20+09:00",
    }
    assert warnings == ["ZIP 내부의 nested/conversations.json 파일을 파싱했습니다."]


def test_chatgpt_html_embedded_native_json_is_parsed_without_running_javascript() -> None:
    export = [{"id": "synthetic", "title": "Synthetic", "current_node": "user",
               "mapping": {"user": {"parent": None, "message": {"author": {"role": "user"},
                           "content": {"parts": ["Synthetic question"]}}}}}]
    html = "<html><script>const jsonData = " + json.dumps(export) + "; throw new Error('must not execute');</script></html>"
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        zipper.writestr("chat.html", html)
    _, _, normalized, _ = normalize_export("chatgpt", "export.zip", archive.getvalue(), "participant-1")
    assert normalized["summary"]["totalTurns"] == 1
    assert normalized["sessions"][0]["turns"][0]["content"] == "Synthetic question"


@pytest.mark.parametrize("script", [
    'const jsonData = [{"role":"user","content":"not a native export"}];',
    'const jsonData = JSON.parse("[]");',
    'const jsonData = [{"mapping": {}}] + externalData;',
])
def test_chatgpt_unverified_html_payload_is_not_fabricated(script: str) -> None:
    with pytest.raises(UnsupportedTranscriptError):
        normalize_export("chatgpt", "chat.html", ("<script>" + script + "</script>").encode(), "participant-1")


def test_chatgpt_adapter_preserves_multiple_conversations_as_sessions() -> None:
    export = [
        {
            "id": conversation_id,
            "title": title,
            "current_node": "user",
            "mapping": {
                "user": {
                    "parent": None,
                    "message": {
                        "author": {"role": "user"},
                        "content": {"parts": [title]},
                        "create_time": timestamp,
                    },
                }
            },
        }
        for conversation_id, title, timestamp in (
            ("conversation-1", "첫 대화", 1_700_000_000),
            ("conversation-2", "둘째 대화", 1_700_100_000),
        )
    ]

    _, _, normalized, _ = normalize_export(
        "chatgpt",
        "conversations.json",
        json.dumps(export, ensure_ascii=False).encode(),
        "participant-1",
    )
    csv_rows = list(csv.DictReader(io.StringIO(normalized_to_csv(normalized))))

    assert normalized["summary"]["totalSessions"] == 2
    assert [session["sessionId"] for session in normalized["sessions"]] == [
        "chatgpt_conversation-1",
        "chatgpt_conversation-2",
    ]
    assert [row["sessionId"] for row in csv_rows] == [
        "chatgpt_conversation-1",
        "chatgpt_conversation-2",
    ]


def test_chatgpt_adapter_combines_shards_in_numeric_order() -> None:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        for index in reversed(range(11)):
            export = [
                {
                    "id": f"conversation-{index}",
                    "current_node": "user",
                    "mapping": {
                        "user": {
                            "parent": None,
                            "message": {
                                "author": {"role": "user"},
                                "content": {"parts": [f"Question {index}"]},
                                "create_time": 1_700_000_000 + index,
                            },
                        }
                    },
                }
            ]
            zipper.writestr(f"nested/conversations-{index}.json", json.dumps(export))
        zipper.writestr("user.json", "{}")
        zipper.writestr("chat.html", "ignored")

    name, version, normalized, warnings = normalize_export(
        "chatgpt", "export.zip", archive.getvalue(), "participant-1"
    )

    assert (name, version) == ("chatgpt-json", "chatgpt-json-v1")
    assert normalized["participantId"] == "participant-1"
    assert normalized["summary"] == {
        "totalSessions": 11,
        "totalTurns": 11,
        "firstActivityTime": "2023-11-15T07:13:20+09:00",
        "lastActivityTime": "2023-11-15T07:13:30+09:00",
    }
    expected_ids = [f"chatgpt_conversation-{index}" for index in range(11)]
    assert [session["sessionId"] for session in normalized["sessions"]] == expected_ids
    rows = list(csv.DictReader(io.StringIO(normalized_to_csv(normalized))))
    assert [row["sessionId"] for row in rows] == expected_ids
    assert warnings == [
        f"ZIP 내부의 nested/conversations-{index}.json 파일을 파싱했습니다."
        for index in range(11)
    ]


@pytest.mark.parametrize("invalid_payload", ["{broken", "{}"])
def test_chatgpt_adapter_rejects_invalid_shard(invalid_payload: str) -> None:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        zipper.writestr("conversations-000.json", "[]")
        zipper.writestr("conversations-001.json", invalid_payload)

    with pytest.raises(ValueError, match="conversations-001.json"):
        normalize_export("chatgpt", "export.zip", archive.getvalue(), "participant-1")


def test_chatgpt_adapter_rejects_duplicate_conversations_across_shards() -> None:
    export = [
        {
            "id": "duplicate",
            "current_node": "user",
            "mapping": {
                "user": {
                    "parent": None,
                    "message": {
                        "author": {"role": "user"},
                        "content": {"parts": ["Question"]},
                    },
                }
            },
        }
    ]
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        for index in range(2):
            zipper.writestr(f"conversations-{index:03}.json", json.dumps(export))

    with pytest.raises(ValueError, match="중복 대화 ID"):
        normalize_export("chatgpt", "export.zip", archive.getvalue(), "participant-1")


def test_chatgpt_adapter_accepts_empty_shards() -> None:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        zipper.writestr("conversations-000.json", "[]")
        zipper.writestr("conversations-001.json", "[]")

    _, _, normalized, warnings = normalize_export(
        "chatgpt", "export.zip", archive.getvalue(), "participant-1"
    )

    assert normalized["sessions"] == []
    assert normalized["summary"]["totalTurns"] == 0
    assert len(warnings) == 2


def test_claude_adapter_decodes_unicode_and_excludes_internal_content() -> None:
    export = [
        {
            "uuid": "claude-conversation-1",
            "name": "상담 대화",
            "summary": "\\uc0c1\\ub2f4 요약은 대화 본문으로 사용하지 않음",
            "created_at": "2026-09-28T01:00:00.000Z",
            "updated_at": "2026-09-28T01:01:00.000Z",
            "account": {"uuid": "account-1"},
            "chat_messages": [
                {
                    "uuid": "message-1",
                    "parent_message_uuid": None,
                    "sender": "human",
                    "text": "안녕하세요",
                    "content": [{"type": "text", "text": "안녕하세요"}],
                    "created_at": "2026-09-28T01:00:00.000Z",
                    "updated_at": "2026-09-28T01:00:00.000Z",
                    "attachments": [{"file_name": "private.txt"}],
                    "files": [],
                },
                {
                    "uuid": "message-2",
                    "parent_message_uuid": "message-1",
                    "sender": "assistant",
                    "text": "반갑습니다",
                    "content": [
                        {"type": "thinking", "thinking": "내부 추론"},
                        {"type": "text", "text": "반갑습니다"},
                    ],
                    "created_at": "2026-09-28T01:01:00.000Z",
                    "updated_at": "2026-09-28T01:01:00.000Z",
                    "attachments": [],
                    "files": [],
                },
                {
                    "uuid": "message-3",
                    "parent_message_uuid": "message-2",
                    "sender": "assistant",
                    "text": "",
                    "content": [{"type": "thinking", "thinking": "제외"}],
                    "created_at": "2026-09-28T01:02:00.000Z",
                    "updated_at": "2026-09-28T01:02:00.000Z",
                    "attachments": [],
                    "files": [],
                },
            ],
        }
    ]
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        zipper.writestr("metadata.json", "{}")
        zipper.writestr("conversations.json", json.dumps(export).encode())

    name, version, normalized, warnings = normalize_export(
        "claude", "conversations-000.zip", archive.getvalue(), "participant-1"
    )

    assert (name, version) == ("claude-json", "claude-json-v1")
    assert normalized["platform"] == "claude"
    assert normalized["summary"]["totalSessions"] == 1
    assert normalized["summary"]["totalTurns"] == 2
    assert normalized["sessions"][0]["sessionTitle"] == "상담 대화"
    assert [turn["content"] for turn in normalized["sessions"][0]["turns"]] == [
        "안녕하세요",
        "반갑습니다",
    ]
    assert all(
        "\\u" not in turn["content"] for turn in normalized["sessions"][0]["turns"]
    )
    assert (
        normalized["sessions"][0]["turns"][0]["timestamp"]
        == "2026-09-28T10:00:00+09:00"
    )
    assert warnings == [
        "ZIP 내부의 conversations.json 파일을 파싱했습니다.",
        "Claude 첨부 파일이 포함된 메시지 1개의 파일 본문은 대화문에 포함하지 않았습니다.",
        "Claude 본문이 비어 있는 메시지 1개를 제외했습니다.",
    ]


def test_claude_adapter_rejects_chatgpt_conversations_json() -> None:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        zipper.writestr(
            "conversations.json",
            json.dumps([{"id": "chatgpt-1", "mapping": {}}]).encode(),
        )

    with pytest.raises(ValueError, match="올바른 Claude conversations.json"):
        normalize_export(
            "claude", "conversations-000.zip", archive.getvalue(), "participant-1"
        )


def test_grok_adapter_preserves_errors_and_csv_rows() -> None:
    export = {
        "conversations": [
            {
                "conversation": {"id": "grok-1", "title": "테스트"},
                "responses": [
                    {
                        "response": {
                            "sender": "human",
                            "message": "질문",
                            "create_time": {"$date": {"$numberLong": "1700000000000"}},
                        }
                    },
                    {
                        "response": {
                            "sender": "assistant",
                            "message": "",
                            "create_time": {"$date": {"$numberLong": "1700000001000"}},
                            "metadata": {"stream_errors": [{"message": "temporary"}]},
                        }
                    },
                ],
            }
        ]
    }

    name, version, normalized, warnings = normalize_export(
        "grok", "export.json", json.dumps(export).encode(), "participant-1"
    )
    csv_text = normalized_to_csv(normalized)

    assert (name, version, warnings) == ("grok-json", "grok-json-v1", [])
    assert (
        normalized["sessions"][0]["turns"][1]["turnMetadata"]["errors"][0]["message"]
        == "temporary"
    )
    assert "participant-1" in csv_text
    assert "assistant" in csv_text


def test_grok_adapter_accepts_cp949_json() -> None:
    export = {
        "conversations": [
            {"conversation": {"id": "grok-1", "title": "한글"}, "responses": []}
        ]
    }

    _, _, normalized, _ = normalize_export(
        "grok",
        "grok-export.json",
        json.dumps(export, ensure_ascii=False).encode("cp949"),
        "participant-1",
    )

    assert normalized["platform"] == "grok"


def test_grok_adapter_extracts_json_from_zip() -> None:
    export = {
        "conversations": [
            {"conversation": {"id": "grok-zip", "title": "zip"}, "responses": []}
        ]
    }
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        zipper.writestr(
            "grok-metadata.json", json.dumps({"exportedAt": "2026-09-28"}).encode()
        )
        zipper.writestr("data.json", json.dumps(export).encode())

    _, _, normalized, warnings = normalize_export(
        "grok", "submission.zip", archive.getvalue(), "participant-1"
    )

    assert normalized["platform"] == "grok"
    assert warnings == ["ZIP 내부의 data.json 파일을 파싱했습니다."]


def test_grok_adapter_rejects_unrelated_json_in_zip() -> None:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        zipper.writestr("grok.json", json.dumps({"items": []}).encode())

    with pytest.raises(ValueError, match="올바른 Grok 대화 내보내기"):
        normalize_export("grok", "submission.zip", archive.getvalue(), "participant-1")


def test_grok_adapter_preserves_multiple_conversations_as_sessions() -> None:
    export = {
        "conversations": [
            {
                "conversation": {"id": conversation_id, "title": title},
                "responses": [
                    {
                        "response": {
                            "sender": "human",
                            "message": title,
                            "create_time": {"$date": {"$numberLong": timestamp}},
                        }
                    }
                ],
            }
            for conversation_id, title, timestamp in (
                ("grok-1", "첫 대화", "1700000000000"),
                ("grok-2", "둘째 대화", "1700100000000"),
            )
        ]
    }

    _, _, normalized, _ = normalize_export(
        "grok",
        "grok.json",
        json.dumps(export, ensure_ascii=False).encode(),
        "participant-1",
    )
    csv_rows = list(csv.DictReader(io.StringIO(normalized_to_csv(normalized))))

    assert normalized["summary"]["totalSessions"] == 2
    assert [session["sessionId"] for session in normalized["sessions"]] == [
        "grok_grok-1",
        "grok_grok-2",
    ]
    assert [row["sessionId"] for row in csv_rows] == ["grok_grok-1", "grok_grok-2"]


def test_gemini_adapter_extracts_takeout_html_from_zip() -> None:
    html = """
    <div class="outer-cell mdl-cell mdl-cell--12-col mdl-shadow--2dp">
      <div class="mdl-grid">
        <div class="header-cell mdl-cell mdl-cell--12-col"><p>Gemini 앱</p></div>
        <div class="content-cell mdl-cell mdl-cell--6-col mdl-typography--body-1">
          오늘 날씨 항목을 검색함<br>2026. 9. 8. 오후 1:54:14 KST<br>
          <p>맑고 선선합니다.</p><p><strong>기온:</strong> 22도</p>
        </div>
        <div class="content-cell mdl-cell mdl-cell--6-col mdl-typography--text-right"></div>
        <div class="content-cell mdl-cell mdl-cell--12-col mdl-typography--caption"><b>제품:</b><br>Gemini 앱</div>
      </div>
    </div>
    """
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        zipper.writestr("Takeout/내 활동/테이크아웃/내활동.html", "<html></html>")
        zipper.writestr("Takeout/내 활동/Gemini 앱/내활동.html", html)

    name, version, normalized, warnings = normalize_export(
        "gemini", "takeout.zip", archive.getvalue(), "participant-1"
    )

    assert (name, version) == ("gemini-takeout-html", "gemini-takeout-html-v2")
    assert normalized["summary"]["totalSessions"] == 1
    assert normalized["summary"]["totalTurns"] == 2
    assert normalized["sessions"][0]["turns"] == [
        {
            "turnId": 1,
            "role": "user",
            "content": "오늘 날씨",
            "timestamp": "2026-09-08T13:54:14+09:00",
        },
        {
            "turnId": 2,
            "role": "assistant",
            "content": "맑고 선선합니다.\n기온: 22도",
            "timestamp": "2026-09-08T13:54:14+09:00",
        },
    ]
    assert warnings == [
        "ZIP 내부의 Takeout/내 활동/Gemini 앱/내활동.html 파일을 파싱했습니다."
    ]


@pytest.mark.parametrize("member", ["MyActivity.html", "내활동.html", "내 활동.html"])
@pytest.mark.parametrize("product", ["Gemini", "Gemini 앱", "Bard"])
def test_gemini_adapter_recognizes_product_marked_activity_without_gemini_in_path(member, product):
    html = f"""
    <div class="outer-cell">
      <div class="header-cell"><p>{product}</p></div>
      <div class="content-cell">A question<br><p>An answer</p></div>
    </div>
    """
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        zipper.writestr(member, html)
        zipper.writestr("summary.html", "Gemini archive summary")
    _, _, normalized, _ = normalize_export("gemini", "export.zip", archive.getvalue(), "participant-1")
    assert normalized["summary"]["totalTurns"] == 2
    assert normalized["sessions"][0]["turns"][0]["content"] == "A question"


def test_gemini_archive_skips_empty_named_page_for_product_verified_activity() -> None:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        zipper.writestr("Gemini/overview.html", "<div></div>")
        zipper.writestr("other/activity.html", """
            <div class="outer-cell"><div class="header-cell">Gemini</div>
            <div class="content-cell">Question<br><p>Answer</p></div></div>
        """)
    _, _, normalized, _ = normalize_export("gemini", "takeout.zip", archive.getvalue(), "participant-1")
    assert normalized["summary"]["totalTurns"] == 2


@pytest.mark.parametrize('auxiliary', ['__MACOSX/Gemini/._overview.html', 'Gemini/._overview.html'])
def test_gemini_ignores_binary_macos_html_metadata(auxiliary):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w') as zipper:
        zipper.writestr('Gemini/overview.html', '<div></div>')
        zipper.writestr(auxiliary, bytes.fromhex('00051607') + b'\xff' * 203)
        zipper.writestr('other/activity.html', '''
            <div class="outer-cell"><div class="header-cell">Gemini</div>
            <div class="content-cell">Question<br><p>Answer</p></div></div>
        ''')
    _, _, normalized, _ = normalize_export('gemini', 'takeout.zip', archive.getvalue(), 'participant-1')
    assert normalized['summary']['totalTurns'] == 2


@pytest.mark.parametrize('tool', ['chatgpt', 'claude', 'grok'])
def test_native_export_selection_does_not_read_macos_metadata(tool):
    from app.services.transcript_adapters import find_chatgpt_export_members, find_claude_export_member, find_grok_export_member
    selectors = {'chatgpt': find_chatgpt_export_members, 'claude': find_claude_export_member, 'grok': find_grok_export_member}
    payloads = {'chatgpt': [], 'claude': [{'uuid': 'synthetic', 'chat_messages': []}], 'grok': {'conversations': [{'conversation': {}, 'responses': []}]}}
    name = 'export/grok.json' if tool == 'grok' else 'export/conversations.json'
    content = io.BytesIO()
    with zipfile.ZipFile(content, 'w') as archive:
        archive.writestr('__MACOSX/export/conversations.json', b'\xff')
        archive.writestr(name, json.dumps(payloads[tool]))
    with zipfile.ZipFile(io.BytesIO(content.getvalue())) as archive:
        original_read = archive.read

        def read_payload(member):
            assert not member.startswith('__MACOSX/')
            return original_read(member)

        archive.read = read_payload
        selected = selectors[tool](archive)
    assert selected == ([name] if tool == 'chatgpt' else name)


def test_gemini_empty_named_page_does_not_invalidate_unknown_other_html() -> None:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        zipper.writestr("Gemini/overview.html", "<div></div>")
        zipper.writestr("unknown.html", "<div>Unknown conversation format</div>")
    with pytest.raises(UnsupportedTranscriptError):
        normalize_export("gemini", "takeout.zip", archive.getvalue(), "participant-1")


@pytest.mark.parametrize("product", ["Search", "", "Gemini was mentioned in a search"])
def test_gemini_fallback_does_not_accept_other_activity_products(product):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        zipper.writestr("MyActivity.html", f"""
        <div class="outer-cell"><div class="header-cell">{product}</div>
        <div class="content-cell">Gemini is in this prompt</div></div>
        """)
    with pytest.raises(ValueError, match="Gemini"):
        normalize_export("gemini", "export.zip", archive.getvalue(), "participant-1")


def test_gemini_fallback_rejects_multiple_matching_activity_files():
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        for folder in ["first", "second"]:
            zipper.writestr(f"{folder}/MyActivity.html", """
            <div class="outer-cell"><div class="header-cell">Gemini</div>
            <div class="content-cell">A question</div></div>
            """)
    with pytest.raises(ValueError, match="Gemini"):
        normalize_export("gemini", "export.zip", archive.getvalue(), "participant-1")


@pytest.mark.parametrize("product", ["AI 모드", "AI Mode"])
def test_ai_mode_preserves_linked_prompt_nested_answer_and_distinct_source(product):
        html = f"""
        <div class="outer-cell"><div class="header-cell">{product}</div>
            <div class="content-cell">
                <a href="https://www.google.com/?q=test&amp;udm=50">A synthetic question</a> 항목을 검색함<br>
                2026. 11. 2. 오후 1:02:03 KST<br>
                <p><strong>Prompt:</strong><br>A synthetic question</p>
                <p>Opening <strong>important</strong> answer.</p>
                <ul><li>Outer <strong>point</strong><ul><li>Nested detail</li></ul> Tail</li></ul>
                <pre><code>print("test")\n  indented</code></pre>
            </div>
            <div class="content-cell mdl-typography--caption">Products: {product}</div>
        </div>
        <div class="outer-cell"><div class="header-cell">Search</div>
            <div class="content-cell">Ordinary search must not become dialogue</div></div>
        """
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as zipper:
                zipper.writestr("Takeout/My Activity/AI Mode/내 활동.html", html)
        name, version, normalized, warnings = normalize_export("gemini", "takeout.zip", archive.getvalue(), "participant-1")
        assert (name, version) == ("google-ai-mode-takeout-html", "google-ai-mode-takeout-html-v1")
        assert normalized["platform"] == "google_ai_mode"
        assert normalized["summary"]["totalSessions"] == 1
        assert normalized["summary"]["totalTurns"] == 2
        session = normalized["sessions"][0]
        assert session["sessionMetadata"]["sourceProduct"] == "google_ai_mode"
        assert session["sessionMetadata"]["groupingBasis"] == "activity_card"
        assert session["turns"][0]["content"] == "A synthetic question"
        assert session["turns"][0]["timestamp"] == "2026-11-02T13:02:03+09:00"
        assert session["turns"][1]["content"] == 'Opening important answer.\nOuter point Nested detail Tail\nprint("test")\n  indented'
        assert any("Gemini" in warning for warning in warnings)


def test_ai_mode_missing_answers_stay_user_only_and_cards_are_not_merged():
        html = "".join(f"""
            <div class="outer-cell"><div class="header-cell">AI Mode</div>
                <div class="content-cell">Question {index} 항목을 검색함<br>
                    2026. 11. 2. 오후 1:02:03 KST</div></div>
        """ for index in range(2))
        _, _, normalized, _ = normalize_export("gemini", "MyActivity.html", html.encode(), "participant-1")
        assert normalized["summary"]["totalSessions"] == 2
        assert normalized["summary"]["totalTurns"] == 2
        assert len({session["sessionId"] for session in normalized["sessions"]}) == 2
        assert all(session["turns"][0]["role"] == "user" for session in normalized["sessions"])


def test_ai_mode_unverified_image_activity_is_not_invented_as_a_user_question():
        html = """
        <div class="outer-cell"><div class="header-cell">AI Mode</div>
            <div class="content-cell">Unverified activity label<br>
                2026. 11. 2. 오후 1:02:03 KST<img src="images/local.jpg"></div></div>
        """
        _, _, normalized, warnings = normalize_export("gemini", "MyActivity.html", html.encode(), "participant-1")
        session = normalized["sessions"][0]
        assert session["turns"][0]["role"] == "unknown"
        assert session["turns"][0]["content"] == "Unverified activity label"
        assert session["sessionMetadata"]["promptEvidence"] == "unverified_activity_text"
        assert session["sessionMetadata"]["responseMissing"] is True
        assert any("unknown" in warning for warning in warnings)


def test_ai_mode_mixed_with_gemini_is_not_silently_relabelled():
    html = """
    <div class="outer-cell"><div class="header-cell">AI Mode</div><div class="content-cell">AI text</div></div>
    <div class="outer-cell"><div class="header-cell">Gemini</div><div class="content-cell">Gemini text</div></div>
    """
    from app.services.transcript_adapters import UnsupportedTranscriptError
    with pytest.raises(UnsupportedTranscriptError, match="분리"):
        normalize_export("gemini", "MyActivity.html", html.encode(), "participant-1")


def test_ai_mode_image_search_action_does_not_confirm_a_text_question():
        html = """
        <div class="outer-cell"><div class="header-cell">AI Mode</div>
            <div class="content-cell">Attached input 항목을 검색함<br>
                2026. 11. 2. 오후 1:02:03 KST</div>
            <div class="content-cell mdl-typography--text-right"><img src="images/local.jpg"></div></div>
        """
        _, _, normalized, _ = normalize_export("gemini", "MyActivity.html", html.encode(), "participant-1")
        session = normalized["sessions"][0]
        assert session["turns"][0]["role"] == "unknown"
        assert session["sessionMetadata"]["promptEvidence"] == "unverified_image_activity"
        assert session["sessionMetadata"]["responseMissing"] is True


def test_wrong_product_and_missing_activity_are_terminal_source_errors() -> None:
    from app.services.transcript_adapters import InvalidTranscriptSourceError

    for member, html, expected_code in [
        ("Takeout/내 활동/Gmail/내활동.html", '<div class="outer-cell"><div class="header-cell">Gmail</div><div class="content-cell">search</div></div>', "wrong_service_export"),
        ("archive_browser.html", "Takeout summary", "missing_required_files"),
    ]:
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as zipper:
            zipper.writestr(member, html)
        with pytest.raises(InvalidTranscriptSourceError) as error:
            normalize_export("gemini", "takeout.zip", archive.getvalue(), "participant-1")
        assert error.value.code == expected_code
    with pytest.raises(InvalidTranscriptSourceError) as error:
        normalize_export("gemini", "takeout.zip", b"not a zip", "participant-1")
    assert error.value.code == "invalid_archive"


@pytest.mark.parametrize("tool", ["chatgpt", "claude", "grok"])
def test_missing_required_native_export_files_are_terminal(tool):
    from app.services.transcript_adapters import InvalidTranscriptSourceError

    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        zipper.writestr("summary.html", "No conversation data")
    with pytest.raises(InvalidTranscriptSourceError) as error:
        normalize_export(tool, "export.zip", archive.getvalue(), "participant-1")
    assert error.value.code == "missing_required_files"


@pytest.mark.parametrize("tool", ["gemini", "chatgpt", "claude", "grok"])
def test_alternate_documents_remain_unsupported_not_invalid(tool):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        zipper.writestr("chat.html", "<p>User question</p><p>Assistant answer</p>")
    with pytest.raises(UnsupportedTranscriptError):
        normalize_export(tool, "export.zip", archive.getvalue(), "participant-1")


def test_alternate_gemini_json_format_remains_unsupported_not_invalid():
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        zipper.writestr("Takeout/Gemini/MyActivity.json", "[]")
    with pytest.raises(UnsupportedTranscriptError):
        normalize_export("gemini", "takeout.zip", archive.getvalue(), "participant-1")


def test_gemini_adapter_groups_activity_cards_by_conversation() -> None:
    def activity(
        conversation_id: str, timestamp: str, prompt: str, response: str
    ) -> str:
        return f"""
                <div class="outer-cell mdl-cell mdl-cell--12-col mdl-shadow--2dp">
                    <div class="mdl-grid">
                        <div class="content-cell mdl-cell mdl-cell--6-col mdl-typography--body-1">
                            {prompt} 항목을 검색함<br>{timestamp}<br><p>{response}</p>
                        </div>
                        <div class="content-cell mdl-cell mdl-cell--12-col mdl-typography--caption">
                            <a href="https://gemini.google.com/app/{conversation_id}">Gemini</a>
                        </div>
                    </div>
                </div>
                """

    html = "".join(
        [
            activity(
                "session-a",
                "2026. 9. 8. 오후 1:55:14 KST",
                "두 번째 질문",
                "두 번째 응답",
            ),
            activity(
                "session-b", "2026. 9. 9. 오전 9:00:00 KST", "다른 대화", "다른 응답"
            ),
            activity("session-a", "2026. 9. 8. 오후 1:54:14 KST", "첫 질문", "첫 응답"),
        ]
    )

    _, _, normalized, _ = normalize_export(
        "gemini", "내활동.html", html.encode(), "participant-1"
    )
    csv_rows = list(csv.DictReader(io.StringIO(normalized_to_csv(normalized))))

    assert normalized["summary"]["totalSessions"] == 2
    assert normalized["summary"]["totalTurns"] == 6
    assert [session["sessionId"] for session in normalized["sessions"]] == [
        "gemini_session-a",
        "gemini_session-b",
    ]
    first = normalized["sessions"][0]
    assert first["sessionMetadata"]["durationSeconds"] == 60
    assert [turn["turnId"] for turn in first["turns"]] == [1, 2, 3, 4]
    assert [turn["content"] for turn in first["turns"]] == [
        "첫 질문",
        "첫 응답",
        "두 번째 질문",
        "두 번째 응답",
    ]
    assert [row["sessionId"] for row in csv_rows] == [
        "gemini_session-a",
        "gemini_session-a",
        "gemini_session-a",
        "gemini_session-a",
        "gemini_session-b",
        "gemini_session-b",
    ]


def test_unsupported_export_reports_actionable_warning() -> None:
    with pytest.raises(UnsupportedTranscriptError, match="parser adapter"):
        normalize_export("perplexity", "export.zip", b"not-supported", "participant-1")


def test_normalized_result_projects_to_legacy_transcript() -> None:
    normalized = {
        "sessions": [
            {
                "turns": [
                    {"role": "user", "content": "질문"},
                    {"role": "assistant", "content": "응답"},
                ]
            }
        ]
    }

    transcript = _project_transcript(normalized, "adapter-v1", ["경고"])

    assert transcript.status == "parsed"
    assert transcript.parser_version == "adapter-v1"
    assert transcript.plain_text == "user: 질문\nassistant: 응답"
    assert transcript.warnings == ["경고"]


def test_chatgpt_html_accepts_asi_newline_after_json_data_and_utf16_bom() -> None:
    export = [{"id": "conv-asi", "title": "ASI", "current_node": "user",
               "mapping": {"user": {"parent": None, "message": {"author": {"role": "user"},
                           "content": {"parts": ["ASI question"]}}}}}]
    html = (
        "<html><script>\n      var jsonData = "
        + json.dumps(export)
        + "\n      var assetsJson = null\n      function f() {}\n</script></html>"
    )
    _, _, normalized, _ = normalize_export("chatgpt", "chat.html", html.encode("utf-8"), "participant-1")
    assert normalized["sessions"][0]["turns"][0]["content"] == "ASI question"

    _, _, utf16_normalized, _ = normalize_export("chatgpt", "chat.html", html.encode("utf-16"), "participant-1")
    assert utf16_normalized["sessions"][0]["turns"][0]["content"] == "ASI question"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zipper:
        zipper.writestr("chat.html", html.encode("utf-16"))
    _, _, zip_utf16, _ = normalize_export("chatgpt", "export.zip", buf.getvalue(), "participant-1")
    assert zip_utf16["sessions"][0]["turns"][0]["content"] == "ASI question"


@pytest.mark.parametrize("script", [
    'const jsonData = [{"mapping": {}}]\n.concat([]);',
    'var jsonData = [{"mapping": {}}] && fallback;',
])
def test_chatgpt_html_rejects_trailing_expression_after_newline(script: str) -> None:
    with pytest.raises(UnsupportedTranscriptError):
        normalize_export("chatgpt", "chat.html", ("<script>" + script + "</script>").encode(), "participant-1")
def test_claude_markdown_zip_parses_dialogue_and_ignores_internal_h3_or_fences() -> None:
    md_text = """# Claude 대화 제목

### 🙋 사용자 · 0000-00-00 00:00

안녕 클로드

---

### 🤖 Claude · 2026-11-30 14:05

### 1. 내부 소제목

본문입니다.

```markdown
### 🙋 사용자 · 2026-11-30 14:06
코드 블록 안의 예시 헤더는 턴으로 분리되지 않아야 합니다.
```

---

### 🙋 사용자 · 2026-11-30 14:10

고마워!

---

### 🤖 Claude · 2026-11-30 14:11

천만에요!
"""
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        zipper.writestr("claude_chat.md", md_text.encode("utf-8-sig"))
    source_name, version, normalized, warnings = normalize_export(
        "claude", "claude_export.zip", archive.getvalue(), "participant-1"
    )
    assert (source_name, version) == ("claude-markdown", "claude-markdown-v1")
    assert normalized["sourceType"] == "claude_export_json"
    assert normalized["summary"]["totalSessions"] == 1
    assert normalized["summary"]["totalTurns"] == 4
    sess = normalized["sessions"][0]
    assert sess["sessionTitle"] == "Claude 대화 제목"
    assert sess["originalSessionId"].startswith("markdown-")
    assert sess["turns"][0]["timestamp"] is None
    assert sess["turns"][1]["timestamp"] == "2026-11-30T14:05:00+09:00"
    assert "### 1. 내부 소제목" in sess["turns"][1]["content"]
    assert "코드 블록 안의 예시 헤더" in sess["turns"][1]["content"]
    assert not sess["turns"][1]["content"].endswith("---")
    assert warnings == ["ZIP 내부의 claude_chat.md 파일을 파싱했습니다."]


def test_claude_non_dialogue_markdown_zip_raises_unsupported() -> None:
    notion_md = """# Notion 메모

- 일반 문서입니다.
![image](shot.png)
"""
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipper:
        zipper.writestr("notes/Export.md", notion_md.encode("utf-8"))
        zipper.writestr("notes/shot.png", b"\x89PNG\r\n\x1a\n")
    with pytest.raises(UnsupportedTranscriptError):
        normalize_export("claude", "notion_export.zip", archive.getvalue(), "participant-1")


def test_gemini_zip_selects_renamed_verified_activity_html() -> None:
    html = """
    <html><body>
      <div class="outer-cell">
        <div class="header-cell">Gemini 앱</div>
        <div class="content-cell">
          작성한 프롬프트: 안녕<br/>
          2026. 11. 1. 오전 10:00:00 KST<br/>
          <p>안녕하세요!</p>
        </div>
      </div>
    </body></html>
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zipper:
        zipper.writestr("export_renamed_01.html", html)
    parser_name, _, normalized, warnings = normalize_export(
        "gemini", "renamed.zip", buffer.getvalue(), "participant-renamed"
    )
    assert parser_name == "gemini-takeout-html"
    assert normalized["summary"]["totalSessions"] == 1
    assert normalized["summary"]["totalTurns"] == 2
    assert any("export_renamed_01.html" in w for w in warnings)


def test_gemini_zip_rejects_renamed_non_gemini_html() -> None:
    html = """
    <html><body>
      <div class="outer-cell">
        <div class="header-cell">YouTube</div>
        <div class="content-cell">
          Watched Video<br/>
          2026. 11. 1. 오전 10:00:00 KST
        </div>
      </div>
    </body></html>
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zipper:
        zipper.writestr("youtube_renamed.html", html)
    with pytest.raises(UnsupportedTranscriptError):
        normalize_export("gemini", "youtube.zip", buffer.getvalue(), "participant-yt")
