from unittest.mock import AsyncMock

import pytest

from app.application.video_teaching import (
    create_video_course,
    create_video_session,
    list_video_schools,
)


class _Mappings:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows

    def one_or_none(self):
        return self._rows[0] if self._rows else None


class _Result:
    def __init__(self, rows=None, scalar=None):
        self._rows = rows or []
        self._scalar = scalar

    def mappings(self):
        return _Mappings(self._rows)

    def scalar_one(self):
        if self._scalar is None:
            raise AssertionError("Expected a scalar result")
        return self._scalar

    def scalar_one_or_none(self):
        return self._scalar


@pytest.mark.asyncio
async def test_list_video_schools_uses_bounded_pagination():
    db = AsyncMock()
    db.execute.return_value = _Result(
        rows=[{"id": 1, "name": "مدرسه یک"}, {"id": 2, "name": "مدرسه دو"}]
    )

    schools, has_next = await list_video_schools(db, page=2, page_size=1)

    assert schools == [{"id": 1, "name": "مدرسه یک"}]
    assert has_next is True
    assert db.execute.await_args.args[1] == {"limit": 2, "offset": 1}


@pytest.mark.asyncio
async def test_create_video_course_rejects_empty_class_selection_before_database_write():
    db = AsyncMock()

    with pytest.raises(ValueError, match="حداقل یک کلاس"):
        await create_video_course(
            db,
            title="ریاضی دهم",
            description="",
            class_ids=[],
        )

    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_video_course_persists_only_valid_product_class_assignments():
    db = AsyncMock()
    db.execute.side_effect = [
        _Result(rows=[{"id": 7, "grade": "دهم"}, {"id": 9, "grade": "دهم"}]),
        _Result(scalar=31),
        _Result(),
    ]

    course_id = await create_video_course(
        db,
        title="  ریاضی   دهم ",
        description=" فصل مثلثات ",
        class_ids=[9, 7, 9],
    )

    assert course_id == 31
    assert db.execute.await_count == 3
    course_params = db.execute.await_args_list[1].args[1]
    assert course_params == {
        "title": "ریاضی دهم",
        "description": "فصل مثلثات",
        "grade": "دهم",
    }
    assignment_params = db.execute.await_args_list[2].args[1]
    assert assignment_params == {"course_id": 31, "class_ids": [7, 9]}


@pytest.mark.asyncio
async def test_create_video_course_rejects_class_ids_not_found_in_active_product_school():
    db = AsyncMock()
    db.execute.return_value = _Result(rows=[{"id": 7, "grade": "دهم"}])

    with pytest.raises(ValueError, match="کلاس انتخاب‌شده فعال نیست"):
        await create_video_course(
            db,
            title="ریاضی دهم",
            description="",
            class_ids=[7, 99],
        )

    assert db.execute.await_count == 1


@pytest.mark.asyncio
async def test_create_video_session_rejects_invalid_title_without_copy_metadata_write():
    db = AsyncMock()

    with pytest.raises(ValueError, match="عنوان جلسه"):
        await create_video_session(
            db,
            course_id=1,
            title=" ",
            description="",
            storage_chat_id=-100123456,
            storage_message_id=22,
            duration_seconds=120,
        )

    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_video_session_stores_telegram_message_reference_not_file_bytes():
    db = AsyncMock()
    db.execute.side_effect = [
        _Result(scalar=4),
        _Result(scalar=3),
        _Result(scalar=81),
    ]

    session_id = await create_video_session(
        db,
        course_id=4,
        title="جلسه نسبت‌های مثلثاتی",
        description="نسبت‌ها و مثال‌ها",
        storage_chat_id=-1001234567890,
        storage_message_id=456,
        duration_seconds=900,
    )

    assert session_id == 81
    assert db.execute.await_count == 3
    insert_params = db.execute.await_args_list[2].args[1]
    assert insert_params["storage_chat_id"] == -1001234567890
    assert insert_params["storage_message_id"] == 456
    assert insert_params["duration_seconds"] == 900
    assert "video_bytes" not in insert_params
