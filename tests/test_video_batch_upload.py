from types import SimpleNamespace

import pytest

from app.bot.video_router import _video_upload_metadata


def _message(*, video=None, document=None, caption=None):
    return SimpleNamespace(
        video=video,
        document=document,
        caption=caption,
        chat=SimpleNamespace(id=12345),
        message_id=678,
    )


def test_video_caption_becomes_lesson_title_and_description():
    message = _message(
        video=SimpleNamespace(duration=125),
        caption="فصل اول - جلسه یک\nآموزش مقدمات و مثال‌ها",
    )

    item = _video_upload_metadata(message)

    assert item == {
        "source_chat_id": 12345,
        "source_message_id": 678,
        "title": "فصل اول - جلسه یک",
        "description": "آموزش مقدمات و مثال‌ها",
        "duration_seconds": 125,
    }


def test_video_document_uses_filename_when_caption_is_missing():
    message = _message(
        document=SimpleNamespace(
            mime_type="video/mp4",
            file_name="trigonometry-intro.mp4",
        )
    )

    item = _video_upload_metadata(message)

    assert item["title"] == "trigonometry-intro"
    assert item["description"] == ""
    assert item["duration_seconds"] is None


def test_uncaptioned_video_without_filename_gets_automatic_title_later():
    item = _video_upload_metadata(
        _message(video=SimpleNamespace(duration=60))
    )

    assert item["title"] == ""


def test_non_video_message_is_rejected():
    with pytest.raises(ValueError, match="ویدیو نیست"):
        _video_upload_metadata(_message())


def test_caption_title_must_fit_database_limit():
    with pytest.raises(ValueError, match="عنوان هر ویدیو"):
        _video_upload_metadata(
            _message(
                video=SimpleNamespace(duration=60),
                caption="ع" * 181,
            )
        )
