# =============================================================================
# PH Agent Hub — Vision: attached images sent to a vision-capable model (#791)
# =============================================================================
# An uploaded image used to be inert: the upload was allowed, the file was
# stored in MinIO, and the send was refused because the provider string said
# "deepseek".  This module is the single place that decides whether an image
# attachment may be sent, and builds the content parts that carry it.
#
# Fail-closed.  The provider does not protect us: a PNG sent to a model that
# cannot see images answered HTTP 200 while the image was silently dropped
# (measured on ``deepseek-v4-pro``: 22 prompt tokens against 201 on Flash for
# the same request).  Only ``Model.supports_vision`` admits an image.
#
# The wire format is the OpenAI-compatible one the SDK already emits for
# ``Content.from_data(bytes, media_type="image/*")``:
#     {"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}
# and it is confirmed against the live DeepSeek endpoint through the hub's own
# ``DeepSeekThinkingClient``, which inherits the conversion unchanged.
#
# Images are only ever attached to a *user* message: the vision guide rejects
# images in ``assistant`` messages with a 400, and this module never builds one.
# =============================================================================

import logging
from dataclasses import dataclass, field
from typing import Any, Sequence

from sqlalchemy import select

from ..core.config import settings
from ..core.exceptions import ValidationError

logger = logging.getLogger(__name__)


#: Image formats a vision model accepts (DeepSeek vision guide, "Limits").
#: The provider detects the format from the bytes; a mismatch in the declared
#: type only affects our own gate, and the provider answers 400 if it is wrong.
IMAGE_MIME_TYPES: frozenset[str] = frozenset({
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
})

#: Input-token ceiling per image.  DeepSeek resizes every image so that the
#: total pixel count matches roughly a 1300x1300 image and bills at most 1024
#: tokens for it, so this is a bound, never an under-estimate.
VISION_IMAGE_TOKENS = 1024

#: Per-image and per-request raw-byte ceilings.  Inline images are base64
#: encoded (+33%), and the provider caps the whole request body at 48 MiB;
#: 24 MiB of raw bytes is ~32 MiB encoded, which leaves room for the prompt
#: and the tool definitions.
VISION_MAX_IMAGE_BYTES = 16 * 1024 * 1024
VISION_MAX_TOTAL_BYTES = 24 * 1024 * 1024

#: The sentence the chat UI shows verbatim (Issue #788).  Frozen on purpose:
#: the frontend tests and the API contract assert it.
UNSUPPORTED_MESSAGE = (
    "This model cannot accept an image attachment. Remove the "
    "image, or attach a PDF or text file instead."
)

#: Replay images are a convenience, so their label goes into the prompt as a
#: text part ahead of the images it names.
REPLAY_LABEL_TEMPLATE = (
    "[Images attached earlier in this conversation: {names}]"
)

#: Execution modes that take a plain string, never a content list.  Refusing
#: is deliberate: silently dropping the image would leave the model answering
#: about a picture it never saw.
MODE_UNSUPPORTED_MESSAGE = (
    "Image attachments are not supported in Autopilot or workflow mode yet. "
    "Send the image in a normal Chat turn."
)


# ---------------------------------------------------------------------------
# Content types
# ---------------------------------------------------------------------------


def is_image_content_type(content_type: str | None) -> bool:
    """True for any ``image/*`` upload, vision-capable or not."""
    return (content_type or "").strip().lower().startswith("image/")


def is_vision_content_type(content_type: str | None) -> bool:
    """True when the image format is one a vision model accepts."""
    return (content_type or "").strip().lower() in IMAGE_MIME_TYPES


# ---------------------------------------------------------------------------
# Value objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ImagePart:
    """One image ready to travel: the stored row's identity plus its bytes."""

    file_id: str
    filename: str
    content_type: str
    content: Any  # agent_framework.Content, type "data"


@dataclass
class TurnImages:
    """The images one turn attaches to its user message.

    ``current`` are this turn's attachments; ``replay`` are the images of the
    most recent image-bearing messages already in the replayed history, so a
    follow-up question can still refer to them.  ``skipped`` records images
    that were dropped without failing the turn.
    """

    current: list[ImagePart] = field(default_factory=list)
    replay: list[ImagePart] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)

    @property
    def token_estimate(self) -> int:
        return VISION_IMAGE_TOKENS * (len(self.current) + len(self.replay))

    @property
    def replay_token_estimate(self) -> int:
        """Tokens the replayed images add on top of the current turn's."""
        return VISION_IMAGE_TOKENS * len(self.replay)

    @property
    def has_images(self) -> bool:
        return bool(self.current or self.replay)

    def skipped_payload(self) -> dict:
        return {"images_skipped": list(self.skipped)}


# ---------------------------------------------------------------------------
# Guard
# ---------------------------------------------------------------------------


def guard_image_attachments(
    model: Any,
    uploads: Sequence[Any],
    *,
    max_images: int | None = None,
) -> None:
    """Refuse an image attachment the model cannot be sent.

    Raises :class:`ValidationError` (HTTP 422) with a machine-readable
    ``code`` in the body:

    * ``image_attachment_unsupported`` — the model has no vision capability,
      or its row is missing (fail-closed).  The message is the frozen #788
      sentence;
    * ``image_format_unsupported`` — the upload is an ``image/*`` type a
      vision model does not accept (SVG, BMP, TIFF, AVIF);
    * ``image_limit_exceeded`` — more images than one turn may send.

    Only image uploads are inspected: a PDF or a spreadsheet passes through
    untouched whatever the model is.
    """
    images = [
        upload
        for upload in (uploads or ())
        if is_image_content_type(getattr(upload, "content_type", ""))
    ]
    if not images:
        return

    if model is None or not bool(getattr(model, "supports_vision", False)):
        raise ValidationError(
            UNSUPPORTED_MESSAGE,
            extra={"code": "image_attachment_unsupported"},
        )

    unsupported = [
        upload for upload in images
        if not is_vision_content_type(getattr(upload, "content_type", ""))
    ]
    if unsupported:
        names = ", ".join(
            getattr(upload, "original_filename", "") or "image"
            for upload in unsupported[:5]
        )
        raise ValidationError(
            f"Only JPEG, PNG, GIF and WebP images can be sent to the model "
            f"({names}). Remove the image, or convert it first.",
            extra={"code": "image_format_unsupported"},
        )

    limit = (
        int(max_images)
        if max_images is not None
        else int(getattr(settings, "VISION_MAX_IMAGES_PER_TURN", 8) or 8)
    )
    if limit > 0 and len(images) > limit:
        raise ValidationError(
            f"This turn attached {len(images)} images but the model accepts "
            f"at most {limit}. Remove some images and try again.",
            extra={"code": "image_limit_exceeded"},
        )


def refuse_images_for_autopilot(image_file_ids: Sequence[str]) -> None:
    """Refuse an image attachment on an autopilot/background turn.

    Every autopilot turn receives a synthetic goal message, so the attachment
    would be dropped without a word.  The HTTP layer answers the 422 up front.
    """
    if image_file_ids:
        raise ValidationError(
            MODE_UNSUPPORTED_MESSAGE,
            extra={"code": "image_attachment_not_supported_in_mode"},
        )


def refuse_images_in_mode(
    execution_type: str | None,
    uploads: Sequence[Any],
) -> None:
    """Refuse image attachments in a mode whose input is a plain string.

    Autopilot and workflow runs hand the model a string built by the mode
    itself, so an attachment cannot reach it.  Answering the 422 says so.
    """
    if not any(
        is_image_content_type(getattr(upload, "content_type", ""))
        for upload in (uploads or ())
    ):
        return
    if (execution_type or "") in ("workflow", "workflow_based"):
        raise ValidationError(
            MODE_UNSUPPORTED_MESSAGE,
            extra={"code": "image_attachment_not_supported_in_mode"},
        )


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


async def load_image_uploads(
    db: Any,
    *,
    file_ids: Sequence[str],
    tenant_id: str,
) -> list[Any]:
    """Return the image ``FileUpload`` rows for *file_ids*, in the given order.

    Tenant-scoped and non-image rows filtered out.  Order follows *file_ids*
    so the images reach the model in the order the user attached them.
    """
    wanted = [str(file_id) for file_id in (file_ids or ()) if file_id]
    if not wanted:
        return []

    from ..db.orm.file_uploads import FileUpload

    result = await db.execute(
        select(FileUpload).where(
            FileUpload.id.in_(wanted),
            FileUpload.tenant_id == tenant_id,
        )
    )
    by_id = {
        row.id: row
        for row in result.scalars().all()
        if is_image_content_type(row.content_type)
    }
    return [by_id[file_id] for file_id in wanted if file_id in by_id]


async def any_image_attachment(
    db: Any,
    *,
    file_ids: Sequence[str],
    tenant_id: str,
) -> bool:
    """True when *file_ids* contains at least one image upload.

    Used before auto-routing, where the session has no model yet: the router
    must only consider vision-capable candidates for such a turn.
    """
    return bool(
        await load_image_uploads(db, file_ids=file_ids, tenant_id=tenant_id)
    )


async def guard_session_images(
    db: Any,
    *,
    session_data: dict,
    file_ids: Sequence[str],
) -> None:
    """HTTP-layer guard for the guest entry points (widget, demo).

    They share the runner with the authenticated chat, so the runner refuses
    an inadmissible image anyway — but by then the SSE response has already
    started and the client sees a broken stream instead of the 422 sentence.
    Resolving the session's model here answers the 422 up front.
    """
    if not file_ids:
        return

    from ..db.orm.models import Model

    session_data = session_data or {}
    tenant_id = str(session_data.get("tenant_id") or "")
    uploads = await load_image_uploads(
        db, file_ids=file_ids, tenant_id=tenant_id,
    )
    if not uploads:
        return

    model = None
    model_id = session_data.get("selected_model_id")
    if model_id:
        result = await db.execute(
            select(Model).where(Model.id == model_id)
        )
        model = result.scalar_one_or_none()
    guard_image_attachments(model, uploads)


async def load_image_uploads_for_messages(
    db: Any,
    *,
    message_ids: Sequence[str],
    tenant_id: str,
) -> dict[str, list[Any]]:
    """Return ``{message_id: [image upload, ...]}`` for the last turns.

    Only messages that actually still own an image row appear in the result.
    """
    wanted = [str(mid) for mid in (message_ids or ()) if mid]
    if not wanted:
        return {}

    from ..db.orm.file_uploads import FileUpload

    result = await db.execute(
        select(FileUpload)
        .where(
            FileUpload.message_id.in_(wanted),
            FileUpload.tenant_id == tenant_id,
        )
        .order_by(FileUpload.created_at, FileUpload.id)
    )
    grouped: dict[str, list[Any]] = {}
    for row in result.scalars().all():
        if not is_image_content_type(row.content_type):
            continue
        grouped.setdefault(str(row.message_id), []).append(row)
    return grouped


# ---------------------------------------------------------------------------
# Building the turn's images
# ---------------------------------------------------------------------------


def _skipped_entry(upload: Any, reason: str) -> dict:
    return {
        "file_id": str(getattr(upload, "id", "") or ""),
        "filename": str(getattr(upload, "original_filename", "") or ""),
        "reason": reason,
    }


async def _load_parts(
    uploads: Sequence[Any],
    *,
    budget: list[int],
) -> tuple[list[ImagePart], list[dict]]:
    """Download *uploads* and turn each into an image part.

    *budget* is a one-element list holding the remaining raw-byte allowance;
    it is decremented in place so the caller's total across current and
    replay parts stays under ``VISION_MAX_TOTAL_BYTES``.  An upload that
    cannot be read, or that does not fit, is reported in the second return
    value instead of failing the turn.
    """
    from agent_framework import Content

    from ..storage.s3 import download_object

    parts: list[ImagePart] = []
    skipped: list[dict] = []

    for upload in uploads:
        if not is_vision_content_type(getattr(upload, "content_type", "")):
            skipped.append(_skipped_entry(upload, "unsupported_format"))
            continue

        declared = int(getattr(upload, "size_bytes", 0) or 0)
        if declared > VISION_MAX_IMAGE_BYTES:
            skipped.append(_skipped_entry(upload, "too_large"))
            continue

        try:
            data = await download_object(upload.bucket, upload.storage_key)
        except Exception:
            logger.warning(
                "Vision: could not read image %s (issue #791)", upload.id,
                exc_info=True,
            )
            skipped.append(_skipped_entry(upload, "unavailable"))
            continue

        if len(data) > VISION_MAX_IMAGE_BYTES:
            skipped.append(_skipped_entry(upload, "too_large"))
            continue
        if len(data) > budget[0]:
            skipped.append(_skipped_entry(upload, "total_size_exceeded"))
            continue

        budget[0] -= len(data)
        try:
            content = Content.from_data(
                data=data,
                media_type=upload.content_type,
            )
        except Exception:
            logger.warning(
                "Vision: could not encode image %s (issue #791)", upload.id,
                exc_info=True,
            )
            skipped.append(_skipped_entry(upload, "unavailable"))
            continue

        parts.append(
            ImagePart(
                file_id=str(upload.id),
                filename=str(upload.original_filename or "image"),
                content_type=str(upload.content_type),
                content=content,
            )
        )

    return parts, skipped


async def build_turn_images(
    db: Any,
    *,
    model: Any,
    file_ids: Sequence[str],
    tenant_id: str,
    replay_message_ids: Sequence[str] = (),
    current_uploads: Sequence[Any] | None = None,
) -> TurnImages:
    """Validate and load the images this turn sends to *model*.

    Enforces the guard (so no call path — chat, widget, demo, sub-agent —
    can bypass the capability check), downloads the bytes, and applies the
    size and count limits.  Raises :class:`ValidationError` when the model
    cannot take images at all, when an image's format is unsupported, or when
    every current-turn image failed; an individual failure is recorded in
    ``TurnImages.skipped`` and the turn continues.

    *current_uploads*, when given, replaces the query for this turn's
    attachments — the runner loads them earlier so their token count can go
    into the prompt estimate.
    """
    limit = int(getattr(settings, "VISION_MAX_IMAGES_PER_TURN", 8) or 8)

    if current_uploads is None:
        current_uploads = await load_image_uploads(
            db, file_ids=file_ids, tenant_id=tenant_id,
        )
    guard_image_attachments(model, current_uploads, max_images=limit)

    if not current_uploads and not replay_message_ids:
        return TurnImages()

    if not bool(getattr(model, "supports_vision", False)):
        # Replay images must be admissible too — a session that switched to a
        # text-only model mid-conversation simply replays no images.
        return TurnImages()

    budget = [VISION_MAX_TOTAL_BYTES]

    current, skipped = await _load_parts(current_uploads, budget=budget)

    if current_uploads and not current:
        raise ValidationError(
            "None of the attached images could be sent to the model (they "
            "could not be read, or exceed the size limit). Attach them "
            "again, or remove them and retry.",
            extra={"code": "image_unavailable", "images_skipped": skipped},
        )

    # Replay images of the most recent image-bearing messages that were
    # actually replayed.  They are capped so the whole request stays within
    # the per-turn image limit, and they never turn a good turn into an error.
    replay_window = int(getattr(settings, "VISION_REPLAY_IMAGE_TURNS", 1) or 0)
    replay: list[ImagePart] = []
    if replay_window > 0 and replay_message_ids:
        ordered_ids = [str(mid) for mid in replay_message_ids if mid]
        grouped = await load_image_uploads_for_messages(
            db, message_ids=ordered_ids, tenant_id=tenant_id,
        )
        # Only the most recent *image-bearing* turns count: a text-only reply
        # in between must not push the image out of the window.
        image_bearing = [mid for mid in ordered_ids if grouped.get(mid)]
        replay_uploads: list[Any] = []
        for message_id in image_bearing[-replay_window:]:
            replay_uploads.extend(grouped[message_id])
        room = max(0, limit - len(current)) if limit > 0 else len(replay_uploads)
        replay_uploads = replay_uploads[:room]
        if replay_uploads:
            replay, replay_skipped = await _load_parts(
                replay_uploads, budget=budget,
            )
            skipped.extend(replay_skipped)

    return TurnImages(current=current, replay=replay, skipped=skipped)


# ---------------------------------------------------------------------------
# Message assembly
# ---------------------------------------------------------------------------


def build_user_input(text: str, images: TurnImages | None) -> Any:
    """Return the agent input for one turn.

    Without images this is the plain *text* string — byte-identical to the
    pre-#791 input, so every existing path and test keeps its exact shape.
    With images it is a ``Message`` whose contents are, in order: a text
    label naming the replayed images (when any), the replayed image parts,
    the current turn's image parts, and the text.
    """
    if images is None or not images.has_images:
        return text

    from agent_framework import Content, Message

    contents: list[Any] = []
    if images.replay:
        names = ", ".join(part.filename for part in images.replay)
        contents.append(
            Content.from_text(REPLAY_LABEL_TEMPLATE.format(names=names))
        )
        contents.extend(part.content for part in images.replay)
    contents.extend(part.content for part in images.current)
    contents.append(Content.from_text(text))
    return Message("user", contents)
