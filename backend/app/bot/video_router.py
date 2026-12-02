from __future__ import annotations

import json
import logging
import secrets
from html import escape

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardRemove,
)
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.video_teaching import (
    archive_video_course,
    create_video_course,
    create_video_session,
    deactivate_video_session,
    get_video_course_details,
    get_video_storage_config,
    list_video_classes,
    list_video_courses,
    list_video_schools,
    move_video_session,
    rename_video_course,
    save_video_storage_config,
    set_video_course_published,
)
from app.bot.ux import ensure_back_button, wizard_controls
from app.modules.access.policy import has_permission
from app.modules.identity.principal import TelegramPrincipal

logger = logging.getLogger(__name__)
router = Router(name="video-teaching-admin")

_UPLOAD_LOCK_RELEASE = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""

VIDEO_BUTTON = "🎬 ویدیو تدریس"
PAGE_SIZE = 8


class ChannelSetup(StatesGroup):
    waiting = State()
    confirm = State()


class CourseWizard(StatesGroup):
    title = State()
    description = State()
    confirm = State()


class CourseEditWizard(StatesGroup):
    title = State()
    description = State()
    confirm = State()


class VideoUploadWizard(StatesGroup):
    file = State()
    confirm = State()


MAX_VIDEO_BATCH_SIZE = 20
VIDEO_BATCH_TTL_SECONDS = 2 * 60 * 60
_VIDEO_BATCH_APPEND = """
if redis.call('SISMEMBER', KEYS[2], ARGV[1]) == 1 then
    return -2
end
if redis.call('LLEN', KEYS[1]) >= tonumber(ARGV[3]) then
    return -1
end
redis.call('SADD', KEYS[2], ARGV[1])
local count = redis.call('RPUSH', KEYS[1], ARGV[2])
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[4]))
redis.call('EXPIRE', KEYS[2], tonumber(ARGV[4]))
return count
"""


def _video_batch_key(token: str) -> str:
    return f"classmatework:video-upload-batch:{token}"


def _video_batch_items_key(token: str) -> str:
    return f"{_video_batch_key(token)}:message-ids"


def _video_upload_metadata(message: Message) -> dict:
    """Validate a Telegram video message and derive its lesson title/description."""
    duration = None
    fallback_title = ""
    if message.video is not None:
        duration = message.video.duration
    elif (
        message.document is not None
        and (message.document.mime_type or "").startswith("video/")
    ):
        file_name = (message.document.file_name or "").rsplit("/", 1)[-1]
        fallback_title = file_name.rsplit(".", 1)[0].strip() or fallback_title
    else:
        raise ValueError(
            "پیام ارسالی ویدیو نیست. فایل را به‌صورت Video یا Document با MIME نوع video/* بفرست."
        )

    caption = (message.caption or "").strip()
    if caption:
        lines = caption.splitlines()
        title = " ".join(lines[0].split())
        description = "\n".join(lines[1:]).strip()
    else:
        title = " ".join(fallback_title.split())[:180]
        description = ""

    if caption and (len(title) < 2 or len(title) > 180):
        raise ValueError("عنوان هر ویدیو باید بین ۲ تا ۱۸۰ نویسه باشد؛ عنوان را در کپشن بنویس.")
    if not caption and len(title) < 2:
        title = ""
    if len(description) > 3000:
        raise ValueError("توضیحات کپشن حداکثر ۳۰۰۰ نویسه است.")

    return {
        "source_chat_id": int(message.chat.id),
        "source_message_id": int(message.message_id),
        "title": title,
        "description": description,
        "duration_seconds": duration,
    }


async def _cleanup_video_batch_copies(bot, storage_chat_id: int, message_ids: list[int]) -> None:
    for message_id in reversed(message_ids):
        try:
            await bot.delete_message(storage_chat_id, message_id)
        except TelegramAPIError:
            logger.exception(
                "Could not roll back a copied teaching video from storage.",
                extra={"storage_chat_id": storage_chat_id, "storage_message_id": message_id},
            )


def _kb(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return ensure_back_button(InlineKeyboardMarkup(inline_keyboard=rows))


def _back(callback: str = "root:menu", label: str = "⬅️ بازگشت") -> list[InlineKeyboardButton]:
    return [InlineKeyboardButton(text=label, callback_data=callback)]


async def _allowed(db: AsyncSession, principal: TelegramPrincipal) -> bool:
    return await has_permission(
        db,
        user_id=principal.user.id,
        permission_key="platform:classes:manage",
        tenant_id=None,
        scope_type="platform",
        scope_id=None,
    )


async def _hide_keyboard(message: Message) -> None:
    try:
        carrier = await message.answer("·", reply_markup=ReplyKeyboardRemove())
        await carrier.delete()
    except Exception:
        logger.debug("Could not remove admin root keyboard.", exc_info=True)


async def _show(
    target: Message,
    body: str,
    markup: InlineKeyboardMarkup,
    *,
    edit: bool = False,
) -> None:
    if edit:
        try:
            await target.edit_text(body, reply_markup=markup, parse_mode="HTML")
            return
        except Exception:
            logger.debug("Could not edit video admin panel.", exc_info=True)
    await target.answer(body, reply_markup=markup, parse_mode="HTML")


async def _ready(
    target: Message,
    db: AsyncSession,
    principal: TelegramPrincipal,
    product_session_factory: async_sessionmaker[AsyncSession] | None,
) -> bool:
    if not await _allowed(db, principal):
        await target.answer("مجوز مدیریت ویدیوهای آموزشی را ندارید.")
        return False
    if product_session_factory is None:
        await target.answer(
            "اتصال دیتابیس اصلی ClassMate فعال نیست؛ مدیریت دوره‌ها در دسترس نیست."
        )
        return False
    return True


async def _home(
    target: Message,
    db: AsyncSession,
    *,
    edit: bool = False,
) -> None:
    config = await get_video_storage_config(db)
    channel_label = (
        f"🟢 مخزن متصل: {escape(str(config.channel_title or config.storage_chat_id))}"
        if config is not None
        else "🔴 مخزن ویدیو تنظیم نشده"
    )
    rows = [
        [InlineKeyboardButton(text="📚 مدیریت دوره‌ها", callback_data="vadmin:courses:1")],
        [InlineKeyboardButton(text="➕ ایجاد دوره آموزشی", callback_data="vadmin:create")],
        [InlineKeyboardButton(text="🗄 تنظیم کانال مخزن", callback_data="vadmin:channel")],
        _back(),
    ]
    await _show(
        target,
        "🎬 <b>مدیریت ویدیو تدریس</b>\n\n"
        f"{channel_label}\n\n"
        "از این بخش دوره‌ها را می‌سازید، کلاس‌های مجاز را انتخاب می‌کنید، "
        "جلسات را به ترتیب بارگذاری می‌کنید و انتشار را کنترل می‌کنید.\n\n"
        "فایل ویدیو در PostgreSQL ذخیره نمی‌شود؛ فقط شناسه پیام کانال نگهداری می‌شود.",
        _kb(rows),
        edit=edit,
    )


@router.message(F.text == VIDEO_BUTTON)
async def video_teaching_menu(
    message: Message,
    principal: TelegramPrincipal,
    db: AsyncSession,
    state: FSMContext,
    product_session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    await state.clear()
    if not await _ready(message, db, principal, product_session_factory):
        return
    await _hide_keyboard(message)
    await _home(message, db)


@router.callback_query(F.data == "vadmin:home")
async def video_home_callback(
    callback: CallbackQuery,
    principal: TelegramPrincipal,
    db: AsyncSession,
    state: FSMContext,
    product_session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    if callback.message is None or not await _allowed(db, principal):
        await callback.answer("دسترسی غیرمجاز است.", show_alert=True)
        return
    if product_session_factory is None:
        await callback.answer("اتصال دیتابیس اصلی فعال نیست.", show_alert=True)
        return
    await state.clear()
    await _home(callback.message, db, edit=True)
    await callback.answer()


@router.callback_query(F.data == "vadmin:channel")
async def channel_setup_begin(
    callback: CallbackQuery,
    principal: TelegramPrincipal,
    db: AsyncSession,
    state: FSMContext,
) -> None:
    if callback.message is None or not await _allowed(db, principal):
        await callback.answer("دسترسی غیرمجاز است.", show_alert=True)
        return
    await state.clear()
    await state.set_state(ChannelSetup.waiting)
    await _show(
        callback.message,
        "🗄 <b>اتصال کانال مخزن ویدیو</b>\n\n"
        "یک پیام از کانال خصوصی مخزن را برای ربات فوروارد کن، یا شناسه عددی کانال "
        "را بفرست. برای کانال عمومی می‌توانی @username را وارد کنی.\n\n"
        "ربات مدیریتی باید در کانال ادمین و دارای مجوز ارسال پیام باشد. "
        "ربات دانش‌آموزی ClassMate نیز باید در همان کانال دسترسی مشاهده/دریافت پیام داشته باشد.\n\n"
        "این تنظیم فقط شناسه کانال را ذخیره می‌کند؛ هیچ فایل ویدیویی در دیتابیس قرار نمی‌گیرد.",
        _kb([
            [InlineKeyboardButton(text="❌ لغو", callback_data="vadmin:cancel")],
            _back("vadmin:cancel"),
        ]),
        edit=True,
    )
    await callback.answer()


@router.message(ChannelSetup.waiting)
async def channel_setup_input(
    message: Message,
    principal: TelegramPrincipal,
    db: AsyncSession,
    state: FSMContext,
) -> None:
    if not await _allowed(db, principal):
        await state.clear()
        await message.answer("مجوز تنظیم کانال را ندارید.")
        return

    source_chat = getattr(getattr(message, "forward_origin", None), "chat", None)
    raw = (message.text or "").strip()
    try:
        if source_chat is not None:
            channel = await message.bot.get_chat(source_chat.id)
        elif raw:
            channel = await message.bot.get_chat(int(raw) if raw.lstrip("-").isdigit() else raw)
        else:
            raise ValueError("لطفاً پیام فورواردشده از کانال یا شناسه کانال را ارسال کن.")

        if getattr(channel, "type", None) != "channel":
            raise ValueError("شناسه واردشده مربوط به یک کانال تلگرام نیست.")
        me = await message.bot.get_me()
        member = await message.bot.get_chat_member(channel.id, me.id)
        if member.status not in {"administrator", "creator"}:
            raise ValueError("ربات مدیریتی هنوز در این کانال ادمین نیست.")
        if member.status == "administrator" and not getattr(member, "can_post_messages", False):
            raise ValueError("ربات ادمین است اما مجوز ارسال پیام در کانال را ندارد.")

        await state.update_data(
            pending_storage_chat_id=channel.id,
            pending_storage_title=channel.title or str(channel.id),
        )
        await state.set_state(ChannelSetup.confirm)
    except (ValueError, TypeError) as exc:
        await message.answer(
            f"⚠️ {exc}\n\nدوباره شناسه یا پیام کانال را بفرست:",
            reply_markup=wizard_controls(cancel_callback="vadmin:cancel"),
        )
        return
    except TelegramAPIError:
        logger.exception("Telegram channel verification failed.")
        await message.answer(
            "تلگرام نتوانست کانال را بررسی کند. مطمئن شو ربات عضو کانال است و دوباره تلاش کن.",
            reply_markup=wizard_controls(cancel_callback="vadmin:cancel"),
        )
        return
    except Exception:
        await db.rollback()
        logger.exception("Video storage channel could not be saved.")
        await message.answer("ذخیره تنظیم کانال ناموفق بود؛ دوباره تلاش کن.")
        return

    await message.answer(
        "👁 <b>پیش‌نمایش اتصال کانال مخزن</b>\n\n"
        f"نام کانال: <b>{escape(channel.title or '')}</b>\n"
        f"شناسه کانال: <code>{channel.id}</code>\n\n"
        "با تأیید، این کانال به‌عنوان مخزن اصلی ویدیوها ثبت می‌شود. "
        "ربات اصلی دانش‌آموزی ClassMate نیز باید در همین کانال ادمین باشد.",
        parse_mode="HTML",
        reply_markup=_kb([
            [InlineKeyboardButton(text="✅ تأیید اتصال کانال", callback_data="vadmin:channel:confirm")],
            [InlineKeyboardButton(text="❌ لغو", callback_data="vadmin:cancel")],
        ]),
    )


@router.callback_query(F.data == "vadmin:channel:confirm")
async def channel_setup_confirm(
    callback: CallbackQuery,
    principal: TelegramPrincipal,
    db: AsyncSession,
    state: FSMContext,
) -> None:
    if callback.message is None or not await _allowed(db, principal):
        await callback.answer("دسترسی غیرمجاز است.", show_alert=True)
        return
    data = await state.get_data()
    if await state.get_state() != ChannelSetup.confirm.state or not data.get("pending_storage_chat_id"):
        await callback.answer("پیش‌نمایش اتصال کانال منقضی شده است.", show_alert=True)
        return
    chat_id = int(data["pending_storage_chat_id"])
    try:
        channel = await callback.bot.get_chat(chat_id)
        me = await callback.bot.get_me()
        member = await callback.bot.get_chat_member(chat_id, me.id)
        if channel.type != "channel" or member.status not in {"administrator", "creator"}:
            raise ValueError("وضعیت ادمین ربات در کانال تغییر کرده است.")
        if member.status == "administrator" and not getattr(member, "can_post_messages", False):
            raise ValueError("مجوز ارسال پیام ربات در کانال فعال نیست.")
        await save_video_storage_config(
            db,
            storage_chat_id=chat_id,
            channel_title=str(data["pending_storage_title"]),
            configured_by_id=principal.user.id,
        )
        await db.commit()
    except Exception as exc:
        await db.rollback()
        logger.exception("Could not confirm Telegram video storage channel.")
        await callback.answer(str(exc)[:180] or "ذخیره کانال ناموفق بود.", show_alert=True)
        return
    await state.clear()
    await _home(callback.message, db, edit=True)
    await callback.answer("کانال مخزن ثبت شد.")


@router.callback_query(F.data == "vadmin:create")
async def course_create_begin(
    callback: CallbackQuery,
    principal: TelegramPrincipal,
    db: AsyncSession,
    state: FSMContext,
    product_session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    if callback.message is None or not await _ready(callback.message, db, principal, product_session_factory):
        await callback.answer("عملیات در دسترس نیست.", show_alert=True)
        return
    await state.clear()
    token = secrets.token_urlsafe(8)
    await state.update_data(video_flow=token, selected_class_ids=[])
    await state.set_state(CourseWizard.title)
    await _show(
        callback.message,
        "➕ <b>ایجاد دوره آموزشی</b>\n\nعنوان دوره را وارد کن (۲ تا ۱۸۰ نویسه):",
        _kb([_back("vadmin:home"), [InlineKeyboardButton(text="❌ لغو", callback_data="vadmin:cancel")]]),
        edit=True,
    )
    await callback.answer()


@router.message(CourseWizard.title, F.text)
async def course_title_input(message: Message, state: FSMContext) -> None:
    title = " ".join((message.text or "").split())
    if not 2 <= len(title) <= 180:
        await message.answer("عنوان دوره باید بین ۲ تا ۱۸۰ نویسه باشد. دوباره وارد کن:")
        return
    await state.update_data(course_title=title)
    await state.set_state(CourseWizard.description)
    await message.answer(
        "توضیحات دوره را وارد کن (حداکثر ۴۰۰۰ نویسه)، یا بدون توضیحات ادامه بده:",
        reply_markup=_kb([[InlineKeyboardButton(text="رد کردن توضیحات", callback_data="vadmin:create:description:skip")],
                          [InlineKeyboardButton(text="❌ لغو", callback_data="vadmin:cancel")]]),
    )


async def _show_school_picker(
    target: Message,
    product_db: AsyncSession,
    *,
    page: int = 1,
    edit: bool = False,
) -> None:
    schools, has_next = await list_video_schools(product_db, page=page, page_size=PAGE_SIZE)
    rows = [
        [InlineKeyboardButton(text=f"🏫 {school['name'][:45]}", callback_data=f"vadmin:create:school:{school['id']}")]
        for school in schools
    ]
    nav: list[InlineKeyboardButton] = []
    if page > 1:
        nav.append(InlineKeyboardButton(text="⬅️ قبلی", callback_data=f"vadmin:create:schools:{page - 1}"))
    if has_next:
        nav.append(InlineKeyboardButton(text="بعدی ➡️", callback_data=f"vadmin:create:schools:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.extend([_back("vadmin:home"), [InlineKeyboardButton(text="❌ لغو", callback_data="vadmin:cancel")]])
    await _show(target, "🏫 <b>انتخاب مدرسه</b>\n\nمدرسه‌ای را انتخاب کن که کلاس‌های مقصد در آن قرار دارند:", _kb(rows), edit=edit)


@router.message(CourseWizard.description, F.text)
async def course_description_input(
    message: Message,
    state: FSMContext,
    product_session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    description = (message.text or "").strip()
    if len(description) > 4000:
        await message.answer("توضیحات حداکثر ۴۰۰۰ نویسه است. دوباره وارد کن:")
        return
    await state.update_data(course_description=description)
    if product_session_factory is None:
        await message.answer("اتصال دیتابیس اصلی ClassMate فعال نیست.")
        await state.clear()
        return
    await state.set_state(CourseWizard.confirm)
    async with product_session_factory() as product_db:
        await _show_school_picker(message, product_db)


@router.callback_query(F.data == "vadmin:create:description:skip")
async def course_description_skip(
    callback: CallbackQuery,
    state: FSMContext,
    product_session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    if callback.message is None:
        await callback.answer()
        return
    await state.update_data(course_description="")
    if product_session_factory is None:
        await callback.answer("اتصال دیتابیس اصلی فعال نیست.", show_alert=True)
        return
    await state.set_state(CourseWizard.confirm)
    async with product_session_factory() as product_db:
        await _show_school_picker(callback.message, product_db, edit=True)
    await callback.answer()


@router.callback_query(F.data.regexp(r"^vadmin:create:schools:[1-9][0-9]*$"))
async def course_schools_page(
    callback: CallbackQuery,
    principal: TelegramPrincipal,
    db: AsyncSession,
    state: FSMContext,
    product_session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    if callback.message is None or not await _allowed(db, principal) or product_session_factory is None:
        await callback.answer("دسترسی یا اتصال دیتابیس در دسترس نیست.", show_alert=True)
        return
    if await state.get_state() != CourseWizard.confirm.state:
        await callback.answer("فرم ایجاد دوره منقضی شده است.", show_alert=True)
        return
    page = int((callback.data or "").rsplit(":", 1)[-1])
    async with product_session_factory() as product_db:
        await _show_school_picker(callback.message, product_db, page=page, edit=True)
    await callback.answer()


async def _show_class_picker(
    target: Message,
    product_db: AsyncSession,
    *,
    school_id: int,
    page: int,
    selected: list[int],
    edit: bool = False,
) -> None:
    classes, has_next = await list_video_classes(product_db, school_id=school_id, page=page, page_size=PAGE_SIZE)
    rows: list[list[InlineKeyboardButton]] = []
    for item in classes:
        mark = "✅" if int(item["id"]) in selected else "▫️"
        label = f"{mark} {item['grade']} · {item['name']} {item['section'] or ''}"
        rows.append([InlineKeyboardButton(text=label[:60], callback_data=f"vadmin:create:class:{item['id']}:{page}")])
    nav: list[InlineKeyboardButton] = []
    if page > 1:
        nav.append(InlineKeyboardButton(text="⬅️ قبلی", callback_data=f"vadmin:create:classes:{school_id}:{page - 1}"))
    if has_next:
        nav.append(InlineKeyboardButton(text="بعدی ➡️", callback_data=f"vadmin:create:classes:{school_id}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(text=f"✅ ادامه با {len(selected)} کلاس", callback_data=f"vadmin:create:classes:done:{school_id}")])
    rows.append([InlineKeyboardButton(text="⬅️ انتخاب مدرسه", callback_data="vadmin:create:schools:1")])
    rows.append([InlineKeyboardButton(text="❌ لغو", callback_data="vadmin:cancel")])
    await _show(target, "🎓 <b>انتخاب کلاس‌های مجاز</b>\n\nبرای هر دوره یک یا چند کلاس را انتخاب کن. با زدن روی نام کلاس، انتخاب آن تغییر می‌کند.", _kb(rows), edit=edit)


@router.callback_query(F.data.regexp(r"^vadmin:create:school:[1-9][0-9]*$"))
async def course_school_selected(
    callback: CallbackQuery,
    principal: TelegramPrincipal,
    db: AsyncSession,
    state: FSMContext,
    product_session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    if callback.message is None or not await _allowed(db, principal) or product_session_factory is None:
        await callback.answer("دسترسی یا اتصال دیتابیس در دسترس نیست.", show_alert=True)
        return
    if await state.get_state() != CourseWizard.confirm.state:
        await callback.answer("فرم منقضی شده است.", show_alert=True)
        return
    school_id = int((callback.data or "").rsplit(":", 1)[-1])
    await state.update_data(video_school_id=school_id, selected_class_ids=[])
    async with product_session_factory() as product_db:
        await _show_class_picker(callback.message, product_db, school_id=school_id, page=1, selected=[], edit=True)
    await callback.answer()


@router.callback_query(F.data.regexp(r"^vadmin:create:classes:[1-9][0-9]*:[1-9][0-9]*$"))
async def course_classes_page(
    callback: CallbackQuery,
    principal: TelegramPrincipal,
    db: AsyncSession,
    state: FSMContext,
    product_session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    if callback.message is None or not await _allowed(db, principal) or product_session_factory is None:
        await callback.answer("دسترسی یا اتصال دیتابیس در دسترس نیست.", show_alert=True)
        return
    if await state.get_state() != CourseWizard.confirm.state:
        await callback.answer("فرم منقضی شده است.", show_alert=True)
        return
    _, _, _, school_id, page = (callback.data or "").split(":")
    data = await state.get_data()
    async with product_session_factory() as product_db:
        await _show_class_picker(
            callback.message, product_db, school_id=int(school_id), page=int(page),
            selected=[int(x) for x in data.get("selected_class_ids", [])], edit=True,
        )
    await callback.answer()


@router.callback_query(F.data.regexp(r"^vadmin:create:class:[1-9][0-9]*:[1-9][0-9]*$"))
async def course_class_toggle(
    callback: CallbackQuery,
    principal: TelegramPrincipal,
    db: AsyncSession,
    state: FSMContext,
    product_session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    if callback.message is None or not await _allowed(db, principal) or product_session_factory is None:
        await callback.answer("دسترسی یا اتصال دیتابیس در دسترس نیست.", show_alert=True)
        return
    if await state.get_state() != CourseWizard.confirm.state:
        await callback.answer("فرم منقضی شده است.", show_alert=True)
        return
    _, _, _, raw_id, raw_page = (callback.data or "").split(":")
    class_id, page = int(raw_id), int(raw_page)
    data = await state.get_data()
    selected = [int(x) for x in data.get("selected_class_ids", [])]
    if class_id in selected:
        selected.remove(class_id)
    else:
        selected.append(class_id)
    selected = sorted(set(selected))
    await state.update_data(selected_class_ids=selected)
    school_id = int(data["video_school_id"])
    async with product_session_factory() as product_db:
        await _show_class_picker(callback.message, product_db, school_id=school_id, page=page, selected=selected, edit=True)
    await callback.answer("انتخاب بروزرسانی شد.")


@router.callback_query(F.data.regexp(r"^vadmin:create:classes:done:[1-9][0-9]*$"))
async def course_classes_done(
    callback: CallbackQuery,
    principal: TelegramPrincipal,
    db: AsyncSession,
    state: FSMContext,
    product_session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    if callback.message is None or not await _allowed(db, principal):
        await callback.answer("دسترسی غیرمجاز است.", show_alert=True)
        return
    data = await state.get_data()
    selected = [int(x) for x in data.get("selected_class_ids", [])]
    token = data.get("video_flow")
    if await state.get_state() != CourseWizard.confirm.state or not token:
        await callback.answer("فرم منقضی شده است.", show_alert=True)
        return
    if not selected:
        await callback.answer("حداقل یک کلاس را انتخاب کن.", show_alert=True)
        return
    await state.set_state(CourseWizard.confirm)
    body = (
        "👁 <b>پیش‌نمایش ایجاد دوره</b>\n\n"
        f"عنوان: <b>{escape(str(data.get('course_title') or ''))}</b>\n"
        f"توضیحات: {escape(str(data.get('course_description') or 'بدون توضیحات'))}\n"
        f"تعداد کلاس‌های انتخاب‌شده: <b>{len(selected)}</b>\n\n"
        "دوره با وضعیت پیش‌نویس ساخته می‌شود و تا زمان انتشار برای دانش‌آموزان نمایش داده نمی‌شود."
    )
    await _show(
        callback.message, body,
        _kb([
            [InlineKeyboardButton(text="✅ تأیید و ایجاد دوره", callback_data=f"vadmin:create:confirm:{token}")],
            [InlineKeyboardButton(text="⬅️ بازگشت به انتخاب کلاس", callback_data=f"vadmin:create:classes:{data['video_school_id']}:1")],
            [InlineKeyboardButton(text="❌ لغو", callback_data="vadmin:cancel")],
        ]),
        edit=True,
    )
    await callback.answer()


@router.callback_query(F.data.regexp(r"^vadmin:create:confirm:[A-Za-z0-9_-]+$"))
async def course_create_confirm(
    callback: CallbackQuery,
    principal: TelegramPrincipal,
    db: AsyncSession,
    state: FSMContext,
    product_session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    if callback.message is None or not await _allowed(db, principal) or product_session_factory is None:
        await callback.answer("دسترسی یا اتصال دیتابیس در دسترس نیست.", show_alert=True)
        return
    data = await state.get_data()
    token = (callback.data or "").rsplit(":", 1)[-1]
    if await state.get_state() != CourseWizard.confirm.state or token != data.get("video_flow"):
        await callback.answer("تأیید منقضی شده است.", show_alert=True)
        return
    try:
        async with product_session_factory() as product_db:
            async with product_db.begin():
                course_id = await create_video_course(
                    product_db,
                    title=data["course_title"],
                    description=data.get("course_description", ""),
                    class_ids=[int(x) for x in data.get("selected_class_ids", [])],
                )
    except Exception as exc:
        logger.exception("Could not create video course.")
        await callback.answer(str(exc)[:180] or "ایجاد دوره ناموفق بود.", show_alert=True)
        return
    await state.clear()
    await callback.answer("دوره ایجاد شد.")
    await _course_panel(callback.message, product_session_factory, course_id, edit=True)


async def _courses_panel(
    target: Message,
    product_session_factory: async_sessionmaker[AsyncSession],
    *,
    page: int = 1,
    edit: bool = False,
) -> None:
    async with product_session_factory() as product_db:
        courses, has_next = await list_video_courses(product_db, page=page, page_size=PAGE_SIZE)
    rows = []
    for course in courses:
        rows.append([
            InlineKeyboardButton(
                text=f"{'🟢' if course['is_published'] else '📝'} {course['title'][:36]} · {course['session_count']} جلسه",
                callback_data=f"vadmin:course:{course['id']}",
            )
        ])
    nav = []
    if page > 1:
        nav.append(InlineKeyboardButton(text="⬅️ قبلی", callback_data=f"vadmin:courses:{page - 1}"))
    if has_next:
        nav.append(InlineKeyboardButton(text="بعدی ➡️", callback_data=f"vadmin:courses:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.extend([
        [InlineKeyboardButton(text="➕ ایجاد دوره", callback_data="vadmin:create")],
        _back("vadmin:home"),
    ])
    body = (
        f"📚 <b>دوره‌های ویدیو تدریس</b>\nصفحه {page}\n\n"
        + ("\n".join(f"• {escape(str(c['title']))} — {c['class_count']} کلاس، {c['session_count']} جلسه" for c in courses)
           if courses else "هنوز دوره‌ای ایجاد نشده است.")
    )
    await _show(target, body, _kb(rows), edit=edit)


@router.callback_query(F.data.regexp(r"^vadmin:courses:[1-9][0-9]*$"))
async def courses_list_callback(
    callback: CallbackQuery,
    principal: TelegramPrincipal,
    db: AsyncSession,
    product_session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    if callback.message is None or not await _allowed(db, principal) or product_session_factory is None:
        await callback.answer("دسترسی یا اتصال دیتابیس در دسترس نیست.", show_alert=True)
        return
    page = int((callback.data or "").rsplit(":", 1)[-1])
    await _courses_panel(callback.message, product_session_factory, page=page, edit=True)
    await callback.answer()


async def _course_panel(
    target: Message,
    product_session_factory: async_sessionmaker[AsyncSession],
    course_id: int,
    *,
    session_page: int = 1,
    edit: bool = False,
) -> None:
    async with product_session_factory() as product_db:
        details = await get_video_course_details(product_db, course_id=course_id)
    if details is None:
        await _show(target, "دوره پیدا نشد.", _kb([_back("vadmin:courses:1")]), edit=edit)
        return
    course, classes = details["course"], details["classes"]
    sessions = [item for item in details["sessions"] if item["is_active"]]
    total_session_pages = max(1, (len(sessions) + PAGE_SIZE - 1) // PAGE_SIZE)
    session_page = min(max(session_page, 1), total_session_pages)
    visible_sessions = sessions[(session_page - 1) * PAGE_SIZE : session_page * PAGE_SIZE]
    rows = [
        [InlineKeyboardButton(text="➕ بارگذاری گروهی جلسات", callback_data=f"vadmin:session:add:{course_id}")],
        [InlineKeyboardButton(text="✏️ ویرایش عنوان و توضیحات", callback_data=f"vadmin:course:edit:{course_id}")],
    ]
    if course["is_published"]:
        rows.append([InlineKeyboardButton(text="⏸ لغو انتشار دوره", callback_data=f"vadmin:course:unpublish:preview:{course_id}")])
    else:
        rows.append([InlineKeyboardButton(text="🚀 انتشار دوره", callback_data=f"vadmin:course:publish:preview:{course_id}")])
    rows.append([InlineKeyboardButton(text="🗃 آرشیو دوره", callback_data=f"vadmin:course:archive:preview:{course_id}")])
    for item in visible_sessions:
        rows.append([
            InlineKeyboardButton(text=f"⬆️ {item['sequence']}", callback_data=f"vadmin:session:move:{course_id}:{item['id']}:-1"),
            InlineKeyboardButton(text=f"⬇️ {item['sequence']}", callback_data=f"vadmin:session:move:{course_id}:{item['id']}:1"),
            InlineKeyboardButton(text=f"🗑 {item['title'][:15]}", callback_data=f"vadmin:session:archive:preview:{course_id}:{item['id']}"),
        ])
    if total_session_pages > 1:
        navigation = []
        if session_page > 1:
            navigation.append(InlineKeyboardButton(
                text="⬅️ جلسات قبلی",
                callback_data=f"vadmin:course:sessions:{course_id}:{session_page - 1}",
            ))
        if session_page < total_session_pages:
            navigation.append(InlineKeyboardButton(
                text="جلسات بعدی ➡️",
                callback_data=f"vadmin:course:sessions:{course_id}:{session_page + 1}",
            ))
        if navigation:
            rows.append(navigation)
    rows.append(_back("vadmin:courses:1", "⬅️ بازگشت به دوره‌ها"))
    lines = [
        f"🎬 <b>{escape(str(course['title']))}</b>",
        f"وضعیت: {'منتشرشده' if course['is_published'] else 'پیش‌نویس'}",
        f"پایه: {escape(str(course['grade'] or 'مشخص نشده'))}",
        f"توضیحات: {escape(str(course['description'] or 'بدون توضیحات'))}",
        "",
        "<b>کلاس‌های مجاز:</b>",
    ]
    lines.extend(f"• {escape(str(item['school_name']))} — {escape(str(item['grade']))} {escape(str(item['name']))}" for item in classes)
    lines.extend(["", f"<b>جلسات ({len(sessions)}):</b>"])
    lines.extend(
        f"{'✅' if item['is_published'] and item['is_active'] else '⚪'} "
        f"{item['sequence']:02d}. {escape(str(item['title']))} ({item['duration_seconds'] or '?'} ثانیه)"
        for item in visible_sessions
    )
    if sessions:
        lines.append(f"صفحه جلسات: {session_page} از {total_session_pages}")
    else:
        lines.append("هنوز جلسه‌ای ثبت نشده است.")
    await _show(target, "\n".join(lines), _kb(rows), edit=edit)


@router.callback_query(F.data.regexp(r"^vadmin:course:sessions:[1-9][0-9]*:[1-9][0-9]*$"))
async def course_sessions_page(
    callback: CallbackQuery,
    principal: TelegramPrincipal,
    db: AsyncSession,
    product_session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    if callback.message is None or not await _allowed(db, principal) or product_session_factory is None:
        await callback.answer("دسترسی یا اتصال دیتابیس در دسترس نیست.", show_alert=True)
        return
    _, _, _, raw_course, raw_page = (callback.data or "").split(":")
    await _course_panel(
        callback.message,
        product_session_factory,
        int(raw_course),
        session_page=int(raw_page),
        edit=True,
    )
    await callback.answer()


@router.callback_query(F.data.regexp(r"^vadmin:course:[1-9][0-9]*$"))
async def course_detail_callback(
    callback: CallbackQuery,
    principal: TelegramPrincipal,
    db: AsyncSession,
    product_session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    if callback.message is None or not await _allowed(db, principal) or product_session_factory is None:
        await callback.answer("دسترسی یا اتصال دیتابیس در دسترس نیست.", show_alert=True)
        return
    course_id = int((callback.data or "").rsplit(":", 1)[-1])
    await _course_panel(callback.message, product_session_factory, course_id, edit=True)
    await callback.answer()


@router.callback_query(F.data.regexp(r"^vadmin:course:(publish|unpublish):preview:[1-9][0-9]*$"))
async def course_publish_preview(
    callback: CallbackQuery,
    principal: TelegramPrincipal,
    db: AsyncSession,
    product_session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    if callback.message is None or not await _allowed(db, principal) or product_session_factory is None:
        await callback.answer("دسترسی یا اتصال دیتابیس در دسترس نیست.", show_alert=True)
        return
    _, _, action, _, raw_id = (callback.data or "").split(":")
    course_id = int(raw_id)
    publish = action == "publish"
    await _show(
        callback.message,
        "👁 <b>پیش‌نمایش انتشار دوره</b>\n\n"
        + ("دوره برای تمام کلاس‌های تخصیص‌یافته قابل مشاهده می‌شود." if publish else "دوره از فهرست دانش‌آموزان پنهان می‌شود؛ اطلاعات و جلسات حذف نمی‌شوند.")
        + "\n\nآیا این تغییر را تأیید می‌کنی؟",
        _kb([
            [InlineKeyboardButton(text="✅ تأیید", callback_data=f"vadmin:course:publish:confirm:{course_id}:{int(publish)}")],
            [InlineKeyboardButton(text="❌ انصراف", callback_data=f"vadmin:course:{course_id}")],
        ]),
        edit=True,
    )
    await callback.answer()


@router.callback_query(F.data.regexp(r"^vadmin:course:publish:confirm:[1-9][0-9]*:[01]$"))
async def course_publish_confirm(
    callback: CallbackQuery,
    principal: TelegramPrincipal,
    db: AsyncSession,
    product_session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    if callback.message is None or not await _allowed(db, principal) or product_session_factory is None:
        await callback.answer("دسترسی یا اتصال دیتابیس در دسترس نیست.", show_alert=True)
        return
    _, _, _, _, raw_id, raw_value = (callback.data or "").split(":")
    course_id, published = int(raw_id), bool(int(raw_value))
    try:
        async with product_session_factory() as product_db:
            async with product_db.begin():
                await set_video_course_published(product_db, course_id=course_id, published=published)
    except Exception as exc:
        await callback.answer(str(exc)[:180], show_alert=True)
        return
    await _course_panel(callback.message, product_session_factory, course_id, edit=True)
    await callback.answer("وضعیت انتشار بروزرسانی شد.")


@router.callback_query(F.data.regexp(r"^vadmin:course:archive:preview:[1-9][0-9]*$"))
async def course_archive_preview(
    callback: CallbackQuery,
    principal: TelegramPrincipal,
    db: AsyncSession,
) -> None:
    if callback.message is None or not await _allowed(db, principal):
        await callback.answer("دسترسی غیرمجاز است.", show_alert=True)
        return
    course_id = int((callback.data or "").rsplit(":", 1)[-1])
    await _show(
        callback.message,
        "⚠️ <b>پیش‌نمایش آرشیو دوره</b>\n\n"
        "دوره از دسترس دانش‌آموزان خارج می‌شود، اما سوابق و پیام‌های کانال حذف نمی‌شوند.\n\n"
        "آرشیو انجام شود؟",
        _kb([
            [InlineKeyboardButton(text="🗃 تأیید آرشیو", callback_data=f"vadmin:course:archive:confirm:{course_id}")],
            [InlineKeyboardButton(text="❌ انصراف", callback_data=f"vadmin:course:{course_id}")],
        ]),
        edit=True,
    )
    await callback.answer()


@router.callback_query(F.data.regexp(r"^vadmin:course:archive:confirm:[1-9][0-9]*$"))
async def course_archive_confirm(
    callback: CallbackQuery,
    principal: TelegramPrincipal,
    db: AsyncSession,
    product_session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    if callback.message is None or not await _allowed(db, principal) or product_session_factory is None:
        await callback.answer("دسترسی یا اتصال دیتابیس در دسترس نیست.", show_alert=True)
        return
    course_id = int((callback.data or "").rsplit(":", 1)[-1])
    try:
        async with product_session_factory() as product_db:
            async with product_db.begin():
                await archive_video_course(product_db, course_id=course_id)
    except Exception as exc:
        await callback.answer(str(exc)[:180], show_alert=True)
        return
    await _courses_panel(callback.message, product_session_factory, edit=True)
    await callback.answer("دوره آرشیو شد.")


@router.callback_query(F.data.regexp(r"^vadmin:course:edit:[1-9][0-9]*$"))
async def course_edit_begin(
    callback: CallbackQuery,
    principal: TelegramPrincipal,
    db: AsyncSession,
    state: FSMContext,
    product_session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    if callback.message is None or not await _allowed(db, principal) or product_session_factory is None:
        await callback.answer("دسترسی یا اتصال دیتابیس در دسترس نیست.", show_alert=True)
        return
    course_id = int((callback.data or "").rsplit(":", 1)[-1])
    async with product_session_factory() as product_db:
        details = await get_video_course_details(product_db, course_id=course_id)
    if details is None or not details["course"]["is_active"]:
        await callback.answer("دوره فعال پیدا نشد.", show_alert=True)
        return
    await state.clear()
    token = secrets.token_urlsafe(8)
    await state.update_data(video_edit_course_id=course_id, video_edit_token=token)
    await state.set_state(CourseEditWizard.title)
    await callback.message.answer("عنوان جدید دوره را وارد کن:")
    await callback.answer()


@router.message(CourseEditWizard.title, F.text)
async def course_edit_title(message: Message, state: FSMContext) -> None:
    title = " ".join((message.text or "").split())
    if not 2 <= len(title) <= 180:
        await message.answer("عنوان باید بین ۲ تا ۱۸۰ نویسه باشد. دوباره وارد کن:")
        return
    await state.update_data(video_edit_title=title)
    await state.set_state(CourseEditWizard.description)
    await message.answer("توضیحات جدید دوره را وارد کن (برای خالی‌کردن، فقط - بفرست):")


@router.message(CourseEditWizard.description, F.text)
async def course_edit_description(message: Message, state: FSMContext) -> None:
    description = "" if (message.text or "").strip() == "-" else (message.text or "").strip()
    if len(description) > 4000:
        await message.answer("توضیحات حداکثر ۴۰۰۰ نویسه است. دوباره وارد کن:")
        return
    await state.update_data(video_edit_description=description)
    await state.set_state(CourseEditWizard.confirm)
    data = await state.get_data()
    await message.answer(
        "👁 <b>پیش‌نمایش ویرایش دوره</b>\n\n"
        f"عنوان جدید: <b>{escape(str(data['video_edit_title']))}</b>\n"
        f"توضیحات جدید: {escape(description or 'بدون توضیحات')}\n\n"
        "تغییرات ثبت شود؟",
        parse_mode="HTML",
        reply_markup=_kb([
            [InlineKeyboardButton(text="✅ تأیید ویرایش", callback_data=f"vadmin:course:edit:confirm:{data['video_edit_token']}")],
            [InlineKeyboardButton(text="❌ لغو", callback_data="vadmin:cancel")],
        ]),
    )


@router.callback_query(F.data.regexp(r"^vadmin:course:edit:confirm:[A-Za-z0-9_-]+$"))
async def course_edit_confirm(
    callback: CallbackQuery,
    principal: TelegramPrincipal,
    db: AsyncSession,
    state: FSMContext,
    product_session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    if callback.message is None or not await _allowed(db, principal) or product_session_factory is None:
        await callback.answer("دسترسی یا اتصال دیتابیس در دسترس نیست.", show_alert=True)
        return
    data = await state.get_data()
    token = (callback.data or "").rsplit(":", 1)[-1]
    if await state.get_state() != CourseEditWizard.confirm.state or token != data.get("video_edit_token"):
        await callback.answer("تأیید ویرایش منقضی شده است.", show_alert=True)
        return
    course_id = int(data["video_edit_course_id"])
    try:
        async with product_session_factory() as product_db:
            async with product_db.begin():
                await rename_video_course(
                    product_db,
                    course_id=course_id,
                    title=data["video_edit_title"],
                    description=data.get("video_edit_description", ""),
                )
    except Exception as exc:
        await callback.answer(str(exc)[:180], show_alert=True)
        return
    await state.clear()
    await _course_panel(callback.message, product_session_factory, course_id, edit=True)
    await callback.answer("مشخصات دوره ویرایش شد.")


@router.callback_query(F.data.regexp(r"^vadmin:session:add:[1-9][0-9]*$"))
async def session_add_begin(
    callback: CallbackQuery,
    principal: TelegramPrincipal,
    db: AsyncSession,
    state: FSMContext,
    redis: Redis,
    product_session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    if callback.message is None or not await _allowed(db, principal) or product_session_factory is None:
        await callback.answer("دسترسی یا اتصال دیتابیس در دسترس نیست.", show_alert=True)
        return
    config = await get_video_storage_config(db)
    if config is None:
        await callback.answer("ابتدا کانال مخزن را تنظیم کن.", show_alert=True)
        return
    course_id = int((callback.data or "").rsplit(":", 1)[-1])
    async with product_session_factory() as product_db:
        details = await get_video_course_details(product_db, course_id=course_id)
    if details is None or not details["course"]["is_active"]:
        await callback.answer("دوره فعال پیدا نشد.", show_alert=True)
        return

    token = secrets.token_urlsafe(12)
    await state.clear()
    await redis.delete(_video_batch_key(token), _video_batch_items_key(token))
    await state.update_data(
        video_upload_course_id=course_id,
        video_upload_batch_token=token,
    )
    await state.set_state(VideoUploadWizard.file)
    await callback.message.answer(
        "📥 <b>بارگذاری گروهی جلسات</b>\n\n"
        "حالا یک یا چند ویدیو را پشت سر هم بفرست؛ آلبوم تلگرام هم پشتیبانی می‌شود.\n"
        "هر پیام ویدیویی یک جلسه مستقل خواهد بود.\n\n"
        "• خط اول کپشن = عنوان جلسه\n"
        "• خط‌های بعدی کپشن = توضیحات جلسه\n"
        "• اگر کپشن نداشته باشد، عنوان از نام فایل یا شماره جلسه ساخته می‌شود\n"
        f"• حداکثر در هر نوبت: <b>{MAX_VIDEO_BATCH_SIZE}</b> ویدیو\n\n"
        "بعد از ارسال همه فایل‌ها، «پیش‌نمایش و ثبت گروهی» را بزن.",
        parse_mode="HTML",
        reply_markup=_kb([
            [InlineKeyboardButton(text="❌ لغو", callback_data="vadmin:cancel")],
            _back(f"vadmin:course:{course_id}"),
        ]),
    )
    await callback.answer()


@router.message(VideoUploadWizard.file)
async def session_video_file_input(
    message: Message,
    state: FSMContext,
    redis: Redis,
) -> None:
    data = await state.get_data()
    token = data.get("video_upload_batch_token")
    if not token:
        await state.clear()
        await message.answer("فرم بارگذاری منقضی شده است. دوباره از داخل دوره شروع کن.")
        return

    batch_key = _video_batch_key(str(token))
    try:
        item = _video_upload_metadata(message)
    except ValueError as exc:
        await message.answer(
            f"⚠️ {escape(str(exc))}",
            reply_markup=_kb([[InlineKeyboardButton(text="❌ لغو", callback_data="vadmin:cancel")]]),
        )
        return

    message_key = f"{item['source_chat_id']}:{item['source_message_id']}"
    count = int(
        await redis.eval(
            _VIDEO_BATCH_APPEND,
            2,
            batch_key,
            _video_batch_items_key(str(token)),
            message_key,
            json.dumps(item, ensure_ascii=False),
            MAX_VIDEO_BATCH_SIZE,
            VIDEO_BATCH_TTL_SECONDS,
        )
    )
    if count == -1:
        await message.answer(
            f"سقف این نوبت {MAX_VIDEO_BATCH_SIZE} ویدیو است. برای ثبت همین موارد، پیش‌نمایش را باز کن."
        )
        return
    if count == -2:
        await message.answer("این پیام قبلاً به صف بارگذاری اضافه شده است.")
        return

    controls = [
        [InlineKeyboardButton(text=f"👁 پیش‌نمایش و ثبت گروهی ({count})", callback_data="vadmin:session:batch:preview")],
        [InlineKeyboardButton(text="❌ لغو", callback_data="vadmin:cancel")],
    ]
    display_title = item["title"] or f"ویدیوی {count}"
    await message.answer(
        f"✅ {count} از {MAX_VIDEO_BATCH_SIZE} ویدیو دریافت شد: <b>{escape(display_title)}</b>\n"
        "می‌توانی ویدیوهای بعدی را هم بفرستی.",
        parse_mode="HTML",
        reply_markup=_kb(controls),
    )


@router.callback_query(F.data == "vadmin:session:batch:preview")
async def session_batch_preview(
    callback: CallbackQuery,
    principal: TelegramPrincipal,
    db: AsyncSession,
    state: FSMContext,
    redis: Redis,
) -> None:
    if callback.message is None or not await _allowed(db, principal):
        await callback.answer("دسترسی غیرمجاز است.", show_alert=True)
        return
    if await state.get_state() != VideoUploadWizard.file.state:
        await callback.answer("فرم بارگذاری فعال نیست یا منقضی شده است.", show_alert=True)
        return
    data = await state.get_data()
    token = str(data.get("video_upload_batch_token") or "")
    if not token:
        await callback.answer("شناسه بارگذاری پیدا نشد؛ دوباره شروع کن.", show_alert=True)
        return
    raw_items = await redis.lrange(_video_batch_key(token), 0, -1)
    items = [
        json.loads(value.decode("utf-8") if isinstance(value, bytes) else value)
        for value in raw_items
    ]
    items.sort(key=lambda item: (int(item["source_chat_id"]), int(item["source_message_id"])))
    if not items:
        await callback.answer("هنوز ویدیویی دریافت نشده است.", show_alert=True)
        return
    for index, item in enumerate(items, start=1):
        if not item.get("title"):
            item["title"] = f"جلسه {index:02d}"

    rows_text = []
    for index, item in enumerate(items, start=1):
        duration = item.get("duration_seconds")
        duration_text = f"{duration} ثانیه" if duration else "نامشخص"
        title_preview = str(item["title"])
        if len(title_preview) > 100:
            title_preview = title_preview[:97] + "..."
        rows_text.append(
            f"{index}. <b>{escape(title_preview)}</b> · {duration_text}"
        )
    course_id = int(data["video_upload_course_id"])
    await state.set_state(VideoUploadWizard.confirm)
    await _show(
        callback.message,
        "👁 <b>پیش‌نمایش بارگذاری گروهی</b>\n\n"
        f"دوره: <code>{course_id}</code>\n"
        f"تعداد جلسات: <b>{len(items)}</b>\n\n"
        + "\n".join(rows_text)
        + "\n\nبا تأیید، همه ویدیوها به کانال مخزن کپی و سپس در یک تراکنش دیتابیس ثبت می‌شوند. "
        "اگر یکی از مراحل شکست بخورد، پیام‌های کپی‌شده نیز پاک‌سازی خواهند شد.",
        _kb([
            [InlineKeyboardButton(text=f"✅ تأیید و ثبت {len(items)} جلسه", callback_data=f"vadmin:session:upload:confirm:{token}")],
            [InlineKeyboardButton(text="➕ افزودن ویدیوهای بیشتر", callback_data="vadmin:session:batch:continue")],
            [InlineKeyboardButton(text="❌ لغو", callback_data="vadmin:cancel")],
        ]),
        edit=True,
    )
    await callback.answer()


@router.callback_query(F.data == "vadmin:session:batch:continue")
async def session_batch_continue(
    callback: CallbackQuery,
    principal: TelegramPrincipal,
    db: AsyncSession,
    state: FSMContext,
) -> None:
    if callback.message is None or not await _allowed(db, principal):
        await callback.answer("دسترسی غیرمجاز است.", show_alert=True)
        return
    if await state.get_state() != VideoUploadWizard.confirm.state:
        await callback.answer("فرم بارگذاری فعال نیست یا منقضی شده است.", show_alert=True)
        return
    await state.set_state(VideoUploadWizard.file)
    await callback.message.answer(
        "ویدیوهای بیشتری بفرست. پس از اتمام، پیش‌نمایش و ثبت گروهی را انتخاب کن.",
        reply_markup=_kb([
            [InlineKeyboardButton(text="👁 پیش‌نمایش و ثبت گروهی", callback_data="vadmin:session:batch:preview")],
            [InlineKeyboardButton(text="❌ لغو", callback_data="vadmin:cancel")],
        ]),
    )
    await callback.answer()


@router.callback_query(F.data.regexp(r"^vadmin:session:upload:confirm:[A-Za-z0-9_-]+$"))
async def session_upload_confirm(
    callback: CallbackQuery,
    principal: TelegramPrincipal,
    db: AsyncSession,
    state: FSMContext,
    redis: Redis,
    product_session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    if callback.message is None or not await _allowed(db, principal) or product_session_factory is None:
        await callback.answer("دسترسی یا اتصال دیتابیس در دسترس نیست.", show_alert=True)
        return
    data = await state.get_data()
    token = (callback.data or "").rsplit(":", 1)[-1]
    if (
        await state.get_state() != VideoUploadWizard.confirm.state
        or token != data.get("video_upload_batch_token")
    ):
        await callback.answer("تأیید بارگذاری منقضی شده است.", show_alert=True)
        return
    config = await get_video_storage_config(db)
    if config is None:
        await callback.answer("کانال مخزن تنظیم نشده است.", show_alert=True)
        return

    batch_key = _video_batch_key(token)
    raw_items = await redis.lrange(batch_key, 0, -1)
    items = [
        json.loads(value.decode("utf-8") if isinstance(value, bytes) else value)
        for value in raw_items
    ]
    items.sort(key=lambda item: (int(item["source_chat_id"]), int(item["source_message_id"])))
    if not items or len(items) > MAX_VIDEO_BATCH_SIZE:
        await callback.answer("فهرست ویدیوها خالی یا نامعتبر است؛ دوباره بارگذاری کن.", show_alert=True)
        return
    for index, item in enumerate(items, start=1):
        if not item.get("title"):
            item["title"] = f"جلسه {index:02d}"

    lock_key = f"classmatework:video-upload:{principal.user.id}:{token}"
    acquired = await redis.set(lock_key, token, nx=True, ex=300)
    if not acquired:
        await callback.answer("این بارگذاری در حال پردازش است؛ دوباره کلیک نکن.", show_alert=True)
        return

    await callback.answer("پردازش گروهی شروع شد؛ نتیجه در همین گفت‌وگو نمایش داده می‌شود.")
    copied_message_ids: list[int] = []
    session_ids: list[int] = []
    try:
        try:
            for item in items:
                copied = await callback.bot.copy_message(
                    chat_id=config.storage_chat_id,
                    from_chat_id=int(item["source_chat_id"]),
                    message_id=int(item["source_message_id"]),
                )
                copied_message_ids.append(int(copied.message_id))

            async with product_session_factory() as product_db:
                async with product_db.begin():
                    for item, copied_message_id in zip(items, copied_message_ids):
                        session_id = await create_video_session(
                            product_db,
                            course_id=int(data["video_upload_course_id"]),
                            title=str(item["title"]),
                            description=str(item.get("description") or ""),
                            storage_chat_id=config.storage_chat_id,
                            storage_message_id=copied_message_id,
                            duration_seconds=item.get("duration_seconds"),
                        )
                        session_ids.append(int(session_id))
        except TelegramAPIError:
            logger.exception(
                "Batch copy to the teaching video storage channel failed.",
                extra={"course_id": data.get("video_upload_course_id"), "batch_size": len(items)},
            )
            await _cleanup_video_batch_copies(callback.bot, config.storage_chat_id, copied_message_ids)
            await _show(
                callback.message,
                "⚠️ کپی گروهی در کانال مخزن شکست خورد. پیام‌های کپی‌شده پاک‌سازی شدند؛ "
                "فهرست بارگذاری حفظ شده و می‌توانی دوباره تلاش کنی.",
                _kb([
                    [InlineKeyboardButton(text="🔄 تلاش دوباره", callback_data=f"vadmin:session:upload:confirm:{token}")],
                    [InlineKeyboardButton(text="❌ لغو", callback_data="vadmin:cancel")],
                ]),
                edit=True,
            )
            return
        except Exception:
            logger.exception(
                "Batch video metadata transaction failed.",
                extra={"course_id": data.get("video_upload_course_id"), "batch_size": len(items)},
            )
            await _cleanup_video_batch_copies(callback.bot, config.storage_chat_id, copied_message_ids)
            await _show(
                callback.message,
                "⚠️ ثبت گروهی در دیتابیس شکست خورد. تراکنش برگشت داده شد و برای حذف پیام‌های کپی‌شده تلاش شد؛ موارد حذف‌نشده ممکن است در مخزن باقی بمانند. "
                "فهرست بارگذاری حفظ شده و می‌توانی دوباره تلاش کنی.",
                _kb([
                    [InlineKeyboardButton(text="🔄 تلاش دوباره", callback_data=f"vadmin:session:upload:confirm:{token}")],
                    [InlineKeyboardButton(text="❌ لغو", callback_data="vadmin:cancel")],
                ]),
                edit=True,
            )
            return
    finally:
        try:
            await redis.eval(_UPLOAD_LOCK_RELEASE, 1, lock_key, token)
        except Exception:
            logger.exception("Could not release the Redis lock for a video batch upload.")

    course_id = int(data["video_upload_course_id"])
    await state.clear()
    try:
        await redis.delete(batch_key, _video_batch_items_key(token))
    except Exception:
        logger.exception("Could not clear the temporary Redis queue for a completed video batch.")
    await _show(
        callback.message,
        f"✅ <b>بارگذاری گروهی تکمیل شد.</b>\n\n"
        f"{len(session_ids)} جلسه به دوره اضافه شد و همه فایل‌ها در کانال مخزن ذخیره شدند.",
        _kb([_back(f"vadmin:course:{course_id}", "بازگشت به دوره")]),
        edit=True,
    )
    await _course_panel(callback.message, product_session_factory, course_id)


@router.callback_query(F.data.regexp(r"^vadmin:session:move:[1-9][0-9]*:[1-9][0-9]*:-?[1]$"))
async def session_move_callback(
    callback: CallbackQuery,
    principal: TelegramPrincipal,
    db: AsyncSession,
    product_session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    if callback.message is None or not await _allowed(db, principal) or product_session_factory is None:
        await callback.answer("دسترسی یا اتصال دیتابیس در دسترس نیست.", show_alert=True)
        return
    _, _, _, raw_course, raw_session, raw_direction = (callback.data or "").split(":")
    course_id, session_id, direction = int(raw_course), int(raw_session), int(raw_direction)
    try:
        async with product_session_factory() as product_db:
            async with product_db.begin():
                moved = await move_video_session(product_db, course_id=course_id, session_id=session_id, direction=direction)
    except Exception as exc:
        await callback.answer(str(exc)[:180], show_alert=True)
        return
    await _course_panel(callback.message, product_session_factory, course_id, edit=True)
    await callback.answer("ترتیب جلسه تغییر کرد." if moved else "جلسه در این جهت جابه‌جا نمی‌شود.")


@router.callback_query(F.data.regexp(r"^vadmin:session:archive:preview:[1-9][0-9]*:[1-9][0-9]*$"))
async def session_archive_preview(
    callback: CallbackQuery,
    principal: TelegramPrincipal,
    db: AsyncSession,
) -> None:
    if callback.message is None or not await _allowed(db, principal):
        await callback.answer("دسترسی غیرمجاز است.", show_alert=True)
        return
    _, _, _, _, raw_course, raw_session = (callback.data or "").split(":")
    await _show(
        callback.message,
        "⚠️ <b>آرشیو جلسه</b>\n\nجلسه از فهرست دانش‌آموزان خارج می‌شود؛ پیام کانال حذف نمی‌شود.\n\nادامه می‌دهی؟",
        _kb([
            [InlineKeyboardButton(text="🗃 تأیید آرشیو", callback_data=f"vadmin:session:archive:confirm:{raw_course}:{raw_session}")],
            [InlineKeyboardButton(text="❌ انصراف", callback_data=f"vadmin:course:{raw_course}")],
        ]),
        edit=True,
    )
    await callback.answer()


@router.callback_query(F.data.regexp(r"^vadmin:session:archive:confirm:[1-9][0-9]*:[1-9][0-9]*$"))
async def session_archive_confirm(
    callback: CallbackQuery,
    principal: TelegramPrincipal,
    db: AsyncSession,
    product_session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    if callback.message is None or not await _allowed(db, principal) or product_session_factory is None:
        await callback.answer("دسترسی یا اتصال دیتابیس در دسترس نیست.", show_alert=True)
        return
    _, _, _, _, raw_course, raw_session = (callback.data or "").split(":")
    course_id, session_id = int(raw_course), int(raw_session)
    try:
        async with product_session_factory() as product_db:
            async with product_db.begin():
                await deactivate_video_session(product_db, course_id=course_id, session_id=session_id)
    except Exception as exc:
        await callback.answer(str(exc)[:180], show_alert=True)
        return
    await _course_panel(callback.message, product_session_factory, course_id, edit=True)
    await callback.answer("جلسه آرشیو شد.")


@router.callback_query(F.data == "vadmin:cancel")
async def video_wizard_cancel(
    callback: CallbackQuery,
    state: FSMContext,
    db: AsyncSession,
    principal: TelegramPrincipal,
    redis: Redis,
) -> None:
    data = await state.get_data()
    token = data.get("video_upload_batch_token")
    if token:
        await redis.delete(_video_batch_key(str(token)), _video_batch_items_key(str(token)))
    await state.clear()
    await callback.answer("عملیات لغو شد.")
    if callback.message is not None and await _allowed(db, principal):
        await _home(callback.message, db, edit=True)
