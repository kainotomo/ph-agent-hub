# =============================================================================
# PH Agent Hub — Vision (Issue #791)
# =============================================================================
"""Tests for attached images sent to a vision-capable model.

The capability decision is a column (``models.supports_vision``) and not a
provider check: a PNG sent to ``deepseek-v4-pro`` answered HTTP 200 with the
image silently dropped (22 prompt tokens against 201 on Flash), so the gate
must be fail-closed and nothing may bypass it.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from src.agents import vision
from src.agents.runner import _build_history
from src.core.exceptions import ValidationError


def _upload(
    *,
    content_type: str = "image/png",
    size: int = 1024,
    filename: str = "photo.png",
    upload_id: str | None = None,
):
    return SimpleNamespace(
        id=upload_id or str(uuid.uuid4()),
        content_type=content_type,
        size_bytes=size,
        original_filename=filename,
        bucket="phhub-test",
        storage_key="uploads/test/photo.png",
    )


def _model(*, supports_vision: bool):
    return SimpleNamespace(supports_vision=supports_vision, provider="deepseek")


# ---------------------------------------------------------------------------
# The guard
# ---------------------------------------------------------------------------


class TestGuardImageAttachments:
    def test_no_images_passes_whatever_the_model(self):
        vision.guard_image_attachments(None, [])
        pdf = SimpleNamespace(content_type="application/pdf", original_filename="a.pdf")
        vision.guard_image_attachments(None, [pdf])

    def test_text_only_model_is_refused_with_the_frozen_sentence(self):
        with pytest.raises(ValidationError) as exc:
            vision.guard_image_attachments(_model(supports_vision=False), [_upload()])
        assert exc.value.status_code == 422
        assert exc.value.extra["code"] == "image_attachment_unsupported"
        assert exc.value.message == vision.UNSUPPORTED_MESSAGE
        assert "cannot accept an image attachment" in exc.value.message

    def test_missing_model_fails_closed(self):
        with pytest.raises(ValidationError) as exc:
            vision.guard_image_attachments(None, [_upload()])
        assert exc.value.extra["code"] == "image_attachment_unsupported"

    def test_vision_model_accepts_a_supported_format(self):
        vision.guard_image_attachments(_model(supports_vision=True), [_upload()])

    def test_unsupported_image_format_is_refused(self):
        svg = _upload(content_type="image/svg+xml", filename="chart.svg")
        with pytest.raises(ValidationError) as exc:
            vision.guard_image_attachments(_model(supports_vision=True), [svg])
        assert exc.value.extra["code"] == "image_format_unsupported"
        assert "chart.svg" in exc.value.message

    def test_too_many_images_is_refused(self):
        uploads = [_upload() for _ in range(9)]
        with pytest.raises(ValidationError) as exc:
            vision.guard_image_attachments(
                _model(supports_vision=True), uploads, max_images=8,
            )
        assert exc.value.extra["code"] == "image_limit_exceeded"


# ---------------------------------------------------------------------------
# Message assembly and the OpenAI wire format
# ---------------------------------------------------------------------------


class TestBuildUserInput:
    def test_without_images_returns_the_plain_string(self):
        assert vision.build_user_input("hello", None) == "hello"
        assert vision.build_user_input("hello", vision.TurnImages()) == "hello"

    def test_with_images_returns_a_message_in_documented_order(self):
        from agent_framework import Content, Message

        current = vision.ImagePart(
            file_id="a",
            filename="new.png",
            content_type="image/png",
            content=Content.from_data(data=b"\x89PNG\r\n\x1a\n", media_type="image/png"),
        )
        replay = vision.ImagePart(
            file_id="b",
            filename="old.png",
            content_type="image/png",
            content=Content.from_data(data=b"\x89PNG\r\n\x1a\n", media_type="image/png"),
        )
        turn = vision.TurnImages(current=[current], replay=[replay])

        built = vision.build_user_input("what is it?", turn)

        assert isinstance(built, Message)
        assert built.role == "user"
        assert [c.type for c in built.contents] == ["text", "data", "data", "text"]
        assert "old.png" in built.contents[0].text
        assert built.contents[1].uri == replay.content.uri
        assert built.contents[2].uri == current.content.uri
        assert built.contents[3].text == "what is it?"

    def test_openai_conversion_emits_an_image_url_data_uri(self):
        from agent_framework import Content
        from agent_framework_openai import OpenAIChatCompletionClient

        content = Content.from_data(
            data=b"\x89PNG\r\n\x1a\n", media_type="image/png",
        )
        prepared = OpenAIChatCompletionClient._prepare_content_for_openai(
            None, content,
        )
        assert prepared["type"] == "image_url"
        assert prepared["image_url"]["url"].startswith("data:image/png;base64,")


# ---------------------------------------------------------------------------
# Token accounting for replay
# ---------------------------------------------------------------------------


def test_turn_images_token_estimate():
    part = vision.ImagePart(
        file_id="a", filename="a.png", content_type="image/png", content=None,
    )
    turn = vision.TurnImages(current=[part], replay=[part, part])
    assert turn.token_estimate == 3 * vision.VISION_IMAGE_TOKENS
    assert turn.replay_token_estimate == 2 * vision.VISION_IMAGE_TOKENS


# ---------------------------------------------------------------------------
# Which replayed turns carry images
# ---------------------------------------------------------------------------


def test_build_history_reports_rendered_user_message_ids():
    messages = [
        SimpleNamespace(
            id="u1", sender="user", summarized=False,
            content=[{"type": "text", "text": "first"}], created_at=None,
        ),
        SimpleNamespace(
            id="a1", sender="assistant", summarized=False,
            content=[{"type": "text", "text": "answer"}], created_at=None,
        ),
        SimpleNamespace(
            id="u2", sender="user", summarized=False,
            content=[{"type": "text", "text": "second"}], created_at=None,
        ),
    ]
    rendered: list[str] = []
    text, count = _build_history(
        messages, 128_000, history_budget_tokens=8_000, rendered_ids_out=rendered,
    )
    assert count == 3
    assert rendered == ["u1", "u2"]
    assert "first" in text and "second" in text


def test_build_history_skips_summarized_user_ids():
    messages = [
        SimpleNamespace(
            id="u1", sender="user", summarized=True,
            content=[{"type": "text", "text": "gone"}], created_at=None,
        ),
        SimpleNamespace(
            id="u2", sender="user", summarized=False,
            content=[{"type": "text", "text": "kept"}], created_at=None,
        ),
    ]
    rendered: list[str] = []
    _build_history(
        messages, 128_000, history_budget_tokens=8_000, rendered_ids_out=rendered,
    )
    assert rendered == ["u2"]


# ---------------------------------------------------------------------------
# Loading the bytes (no network: the MinIO read is patched)
# ---------------------------------------------------------------------------


class TestBuildTurnImages:
    async def test_all_images_unreadable_raises(self, monkeypatch):
        async def _boom(bucket, key):  # noqa: ARG001
            raise RuntimeError("no such key")

        monkeypatch.setattr("src.storage.s3.download_object", _boom)
        uploads = [_upload()]

        with pytest.raises(ValidationError) as exc:
            await vision.build_turn_images(
                None,
                model=_model(supports_vision=True),
                file_ids=[uploads[0].id],
                tenant_id="t",
                current_uploads=uploads,
            )
        assert exc.value.extra["code"] == "image_unavailable"

    async def test_oversized_image_is_skipped_not_fatal(self, monkeypatch):
        async def _download(bucket, key):  # noqa: ARG001
            return b"x" * 1024

        monkeypatch.setattr("src.storage.s3.download_object", _download)
        big = _upload(size=vision.VISION_MAX_IMAGE_BYTES + 1, filename="big.png")
        ok = _upload(upload_id=str(uuid.uuid4()), filename="ok.png")

        turn = await vision.build_turn_images(
            None,
            model=_model(supports_vision=True),
            file_ids=[big.id, ok.id],
            tenant_id="t",
            current_uploads=[big, ok],
        )
        assert [part.filename for part in turn.current] == ["ok.png"]
        assert turn.skipped[0]["filename"] == "big.png"
        assert turn.skipped[0]["reason"] == "too_large"

    async def test_text_only_model_never_loads_bytes(self, monkeypatch):
        async def _boom(bucket, key):  # noqa: ARG001
            raise AssertionError("bytes must not be read for a text-only model")

        monkeypatch.setattr("src.storage.s3.download_object", _boom)
        with pytest.raises(ValidationError):
            await vision.build_turn_images(
                None,
                model=_model(supports_vision=False),
                file_ids=["x"],
                tenant_id="t",
                current_uploads=[_upload()],
            )
