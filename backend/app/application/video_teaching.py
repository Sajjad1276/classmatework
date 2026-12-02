from __future__ import annotations

from sqlalchemy import text, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import VideoStorageConfig


async def get_video_storage_config(db: AsyncSession) -> VideoStorageConfig | None:
    return await db.scalar(select(VideoStorageConfig).where(VideoStorageConfig.id == 1))


async def save_video_storage_config(
    db: AsyncSession,
    *,
    storage_chat_id: int,
    channel_title: str,
    configured_by_id,
) -> VideoStorageConfig:
    config = await db.scalar(
        select(VideoStorageConfig)
        .where(VideoStorageConfig.id == 1)
        .with_for_update()
    )
    if config is None:
        config = VideoStorageConfig(
            id=1,
            storage_chat_id=storage_chat_id,
            channel_title=channel_title[:255],
            configured_by_id=configured_by_id,
        )
        db.add(config)
    else:
        config.storage_chat_id = storage_chat_id
        config.channel_title = channel_title[:255]
        config.configured_by_id = configured_by_id
    await db.flush()
    return config


async def list_video_schools(db: AsyncSession, *, page: int = 1, page_size: int = 8) -> tuple[list[dict], bool]:
    page = max(1, page)
    rows = (
        await db.execute(
            text(
                """
                SELECT s.id, s.name
                FROM public.schools AS s
                WHERE s.is_active IS TRUE
                ORDER BY s.name, s.id
                LIMIT :limit OFFSET :offset
                """
            ),
            {"limit": page_size + 1, "offset": (page - 1) * page_size},
        )
    ).mappings().all()
    return [dict(row) for row in rows[:page_size]], len(rows) > page_size


async def list_video_classes(
    db: AsyncSession,
    *,
    school_id: int,
    page: int = 1,
    page_size: int = 8,
) -> tuple[list[dict], bool]:
    if school_id <= 0:
        raise ValueError("شناسه مدرسه معتبر نیست.")
    page = max(1, page)
    rows = (
        await db.execute(
            text(
                """
                SELECT c.id, c.name, c.grade, c.section
                FROM public.classes AS c
                JOIN public.academic_years AS ay ON ay.id = c.academic_year_id
                WHERE ay.school_id = :school_id
                  AND c.is_active IS TRUE
                  AND ay.is_current IS TRUE
                ORDER BY c.grade, c.name, c.section, c.id
                LIMIT :limit OFFSET :offset
                """
            ),
            {"school_id": school_id, "limit": page_size + 1, "offset": (page - 1) * page_size},
        )
    ).mappings().all()
    return [dict(row) for row in rows[:page_size]], len(rows) > page_size


async def create_video_course(
    db: AsyncSession,
    *,
    title: str,
    description: str,
    class_ids: list[int],
) -> int:
    normalized_title = " ".join(title.split())
    normalized_description = description.strip()
    ids = sorted({int(item) for item in class_ids})
    if not 2 <= len(normalized_title) <= 180:
        raise ValueError("عنوان دوره باید بین ۲ تا ۱۸۰ نویسه باشد.")
    if len(normalized_description) > 4000:
        raise ValueError("توضیحات دوره حداکثر ۴۰۰۰ نویسه است.")
    if not ids:
        raise ValueError("حداقل یک کلاس باید برای دوره انتخاب شود.")

    rows = (
        await db.execute(
            text(
                """
                SELECT c.id, c.grade
                FROM public.classes AS c
                JOIN public.academic_years AS ay ON ay.id = c.academic_year_id
                JOIN public.schools AS s ON s.id = ay.school_id
                WHERE c.id = ANY(CAST(:class_ids AS integer[]))
                  AND c.is_active IS TRUE
                  AND ay.is_current IS TRUE
                  AND s.is_active IS TRUE
                """
            ),
            {"class_ids": ids},
        )
    ).mappings().all()
    valid_ids = {int(row["id"]) for row in rows}
    if valid_ids != set(ids):
        raise ValueError("یک یا چند کلاس انتخاب‌شده فعال نیستند؛ فهرست کلاس‌ها را دوباره بررسی کنید.")

    grades = {str(row["grade"]) for row in rows if row["grade"]}
    grade = next(iter(grades)) if len(grades) == 1 else ("چندپایه" if grades else None)
    result = await db.execute(
        text(
            """
            INSERT INTO public.video_courses
                (title, description, grade, is_published, is_active, created_by)
            VALUES
                (:title, :description, :grade, FALSE, TRUE, NULL)
            RETURNING id
            """
        ),
        {"title": normalized_title, "description": normalized_description, "grade": grade},
    )
    course_id = int(result.scalar_one())
    await db.execute(
        text(
            """
            INSERT INTO public.video_course_classes (course_id, class_id)
            SELECT :course_id, unnest(CAST(:class_ids AS integer[]))
            ON CONFLICT (course_id, class_id) DO NOTHING
            """
        ),
        {"course_id": course_id, "class_ids": ids},
    )
    return course_id


async def list_video_courses(
    db: AsyncSession,
    *,
    page: int = 1,
    page_size: int = 8,
) -> tuple[list[dict], bool]:
    page = max(1, page)
    rows = (
        await db.execute(
            text(
                """
                SELECT
                    c.id, c.title, c.grade, c.is_published, c.is_active,
                    COUNT(DISTINCT s.id) FILTER (WHERE s.is_active IS TRUE) AS session_count,
                    COUNT(DISTINCT cc.class_id) AS class_count
                FROM public.video_courses AS c
                LEFT JOIN public.video_sessions AS s ON s.course_id = c.id
                LEFT JOIN public.video_course_classes AS cc ON cc.course_id = c.id
                WHERE c.is_active IS TRUE
                GROUP BY c.id
                ORDER BY c.updated_at DESC, c.id DESC
                LIMIT :limit OFFSET :offset
                """
            ),
            {"limit": page_size + 1, "offset": (page - 1) * page_size},
        )
    ).mappings().all()
    return [dict(row) for row in rows[:page_size]], len(rows) > page_size


async def get_video_course_details(db: AsyncSession, *, course_id: int) -> dict | None:
    course = (
        await db.execute(
            text(
                """
                SELECT id, title, description, grade, is_published, is_active
                FROM public.video_courses
                WHERE id = :course_id
                """
            ),
            {"course_id": course_id},
        )
    ).mappings().one_or_none()
    if course is None:
        return None
    classes = (
        await db.execute(
            text(
                """
                SELECT c.id, c.name, c.grade, s.name AS school_name
                FROM public.video_course_classes AS cc
                JOIN public.classes AS c ON c.id = cc.class_id
                JOIN public.academic_years AS ay ON ay.id = c.academic_year_id
                JOIN public.schools AS s ON s.id = ay.school_id
                WHERE cc.course_id = :course_id
                ORDER BY s.name, c.grade, c.name
                """
            ),
            {"course_id": course_id},
        )
    ).mappings().all()
    sessions = (
        await db.execute(
            text(
                """
                SELECT id, sequence, title, description, duration_seconds,
                       is_published, is_active
                FROM public.video_sessions
                WHERE course_id = :course_id
                ORDER BY sequence, id
                """
            ),
            {"course_id": course_id},
        )
    ).mappings().all()
    return {
        "course": dict(course),
        "classes": [dict(row) for row in classes],
        "sessions": [dict(row) for row in sessions],
    }


async def rename_video_course(
    db: AsyncSession,
    *,
    course_id: int,
    title: str,
    description: str,
) -> None:
    normalized_title = " ".join(title.split())
    normalized_description = description.strip()
    if not 2 <= len(normalized_title) <= 180:
        raise ValueError("عنوان دوره باید بین ۲ تا ۱۸۰ نویسه باشد.")
    if len(normalized_description) > 4000:
        raise ValueError("توضیحات دوره حداکثر ۴۰۰۰ نویسه است.")
    result = await db.execute(
        text(
            """
            UPDATE public.video_courses
            SET title = :title, description = :description, updated_at = now()
            WHERE id = :course_id AND is_active IS TRUE
            RETURNING id
            """
        ),
        {"course_id": course_id, "title": normalized_title, "description": normalized_description},
    )
    if result.scalar_one_or_none() is None:
        raise ValueError("دوره فعال پیدا نشد.")


async def set_video_course_published(
    db: AsyncSession,
    *,
    course_id: int,
    published: bool,
) -> None:
    course = (
        await db.execute(
            text(
                """
                SELECT id, is_active,
                    (SELECT COUNT(*) FROM public.video_course_classes cc
                     WHERE cc.course_id = c.id) AS class_count,
                    (SELECT COUNT(*) FROM public.video_sessions vs
                     WHERE vs.course_id = c.id AND vs.is_active IS TRUE
                       AND vs.is_published IS TRUE) AS session_count
                FROM public.video_courses c
                WHERE id = :course_id
                FOR UPDATE
                """
            ),
            {"course_id": course_id},
        )
    ).mappings().one_or_none()
    if course is None or not course["is_active"]:
        raise ValueError("دوره فعال پیدا نشد.")
    if published and (int(course["class_count"]) < 1 or int(course["session_count"]) < 1):
        raise ValueError("برای انتشار، دوره باید حداقل یک کلاس و یک جلسه منتشرشده داشته باشد.")
    await db.execute(
        text(
            """
            UPDATE public.video_courses
            SET is_published = :published, updated_at = now()
            WHERE id = :course_id
            """
        ),
        {"course_id": course_id, "published": published},
    )


async def archive_video_course(db: AsyncSession, *, course_id: int) -> None:
    result = await db.execute(
        text(
            """
            UPDATE public.video_courses
            SET is_active = FALSE, is_published = FALSE, updated_at = now()
            WHERE id = :course_id AND is_active IS TRUE
            RETURNING id
            """
        ),
        {"course_id": course_id},
    )
    if result.scalar_one_or_none() is None:
        raise ValueError("دوره فعال پیدا نشد.")


async def create_video_session(
    db: AsyncSession,
    *,
    course_id: int,
    title: str,
    description: str,
    storage_chat_id: int,
    storage_message_id: int,
    duration_seconds: int | None,
) -> int:
    normalized_title = " ".join(title.split())
    normalized_description = description.strip()
    if not 2 <= len(normalized_title) <= 180:
        raise ValueError("عنوان جلسه باید بین ۲ تا ۱۸۰ نویسه باشد.")
    if len(normalized_description) > 3000:
        raise ValueError("توضیحات جلسه حداکثر ۳۰۰۰ نویسه است.")
    if duration_seconds is not None and duration_seconds <= 0:
        duration_seconds = None

    course = (
        await db.execute(
            text("SELECT id FROM public.video_courses WHERE id = :id AND is_active IS TRUE FOR UPDATE"),
            {"id": course_id},
        )
    ).scalar_one_or_none()
    if course is None:
        raise ValueError("دوره فعال پیدا نشد.")
    sequence = int(
        (
            await db.execute(
                text(
                    "SELECT COALESCE(MAX(sequence), 0) + 1 FROM public.video_sessions "
                    "WHERE course_id = :course_id"
                ),
                {"course_id": course_id},
            )
        ).scalar_one()
    )
    result = await db.execute(
        text(
            """
            INSERT INTO public.video_sessions
                (course_id, sequence, title, description, storage_chat_id,
                 storage_message_id, duration_seconds, is_published, is_active)
            VALUES
                (:course_id, :sequence, :title, :description, :storage_chat_id,
                 :storage_message_id, :duration_seconds, TRUE, TRUE)
            RETURNING id
            """
        ),
        {
            "course_id": course_id,
            "sequence": sequence,
            "title": normalized_title,
            "description": normalized_description,
            "storage_chat_id": storage_chat_id,
            "storage_message_id": storage_message_id,
            "duration_seconds": duration_seconds,
        },
    )
    return int(result.scalar_one())


async def move_video_session(
    db: AsyncSession,
    *,
    course_id: int,
    session_id: int,
    direction: int,
) -> bool:
    if direction not in {-1, 1}:
        raise ValueError("جهت جابه‌جایی معتبر نیست.")
    rows = (
        await db.execute(
            text(
                """
                SELECT id, sequence FROM public.video_sessions
                WHERE course_id = :course_id AND is_active IS TRUE
                ORDER BY sequence, id
                FOR UPDATE
                """
            ),
            {"course_id": course_id},
        )
    ).mappings().all()
    ids = [int(row["id"]) for row in rows]
    if session_id not in ids:
        raise ValueError("جلسه فعال پیدا نشد.")
    index = ids.index(session_id)
    neighbor_index = index + direction
    if neighbor_index < 0 or neighbor_index >= len(rows):
        return False
    current = rows[index]
    neighbor = rows[neighbor_index]
    current_sequence = int(current["sequence"])
    neighbor_sequence = int(neighbor["sequence"])
    minimum_sequence = int(
        (
            await db.execute(
                text(
                    "SELECT COALESCE(MIN(sequence), 0) - 1 "
                    "FROM public.video_sessions WHERE course_id = :course_id"
                ),
                {"course_id": course_id},
            )
        ).scalar_one()
    )
    await db.execute(
        text("UPDATE public.video_sessions SET sequence = :temporary WHERE id = :id"),
        {"temporary": minimum_sequence, "id": session_id},
    )
    await db.execute(
        text(
            "UPDATE public.video_sessions SET sequence = :sequence, updated_at = now() "
            "WHERE id = :id"
        ),
        {"sequence": current_sequence, "id": int(neighbor["id"])},
    )
    await db.execute(
        text(
            "UPDATE public.video_sessions SET sequence = :sequence, updated_at = now() "
            "WHERE id = :id"
        ),
        {"sequence": neighbor_sequence, "id": session_id},
    )
    return True


async def deactivate_video_session(db: AsyncSession, *, course_id: int, session_id: int) -> None:
    result = await db.execute(
        text(
            """
            UPDATE public.video_sessions
            SET is_active = FALSE, is_published = FALSE, updated_at = now()
            WHERE id = :session_id AND course_id = :course_id AND is_active IS TRUE
            RETURNING id
            """
        ),
        {"session_id": session_id, "course_id": course_id},
    )
    if result.scalar_one_or_none() is None:
        raise ValueError("جلسه فعال پیدا نشد.")
