from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from aiogram.types import InlineKeyboardMarkup

from app.bot import product_router


class ProductSessionContext:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def begin(self):
        return self


class MemoryState:
    def __init__(self):
        self.data = {}
        self.current_state = None

    async def clear(self):
        self.data.clear()
        self.current_state = None

    async def update_data(self, **values):
        self.data.update(values)

    async def get_data(self):
        return dict(self.data)

    async def set_state(self, state):
        self.current_state = getattr(state, "state", state)

    async def get_state(self):
        return self.current_state


def _callback(data: str, *, chat_type: str = "private"):
    message = SimpleNamespace(
        chat=SimpleNamespace(type=chat_type),
        edit_text=AsyncMock(),
    )
    return SimpleNamespace(
        data=data,
        message=message,
        answer=AsyncMock(),
    )


@pytest.mark.asyncio
async def test_class_button_opens_detail_and_displays_all_permitted_actions(monkeypatch):
    async def allowed(_db, _principal, permission_key):
        return permission_key in {
            "platform:classes:read",
            "platform:subjects:manage",
            "platform:timetable:manage",
            "platform:classes:manage",
            "platform:members:manage",
            "platform:announcements:manage",
            "platform:records:read",
        }

    monkeypatch.setattr(product_router, "_has_permission", allowed)
    monkeypatch.setattr(
        product_router,
        "get_product_class",
        AsyncMock(
            return_value={
                "id": 37,
                "name": "دهم الف",
                "school_id": 6,
                "school_name": "دبیرستان نمونه",
                "grade": "دهم",
                "section": "الف",
                "is_active": True,
                "has_member_join_code": True,
                "member_join_code_expires_at": None,
                "group_chat_id": None,
                "group_chat_title": None,
            }
        ),
    )
    monkeypatch.setattr(product_router, "list_class_subjects", AsyncMock(return_value=[]))
    monkeypatch.setattr(product_router, "list_class_timetable", AsyncMock(return_value=[]))

    callback = _callback("product:class:37")
    principal = SimpleNamespace(user=SimpleNamespace(id=42))

    await product_router.product_class_detail_callback(
        callback,
        principal=principal,
        db=object(),
        product_session_factory=lambda: ProductSessionContext(),
    )

    callback.answer.assert_awaited_once()
    callback.message.edit_text.assert_awaited_once()
    markup = callback.message.edit_text.await_args.kwargs["reply_markup"]
    buttons = [button for row in markup.inline_keyboard for button in row]
    callback_data = {button.callback_data for button in buttons}
    labels = {button.text for button in buttons}

    assert "product:class:join-code:37" in callback_data
    assert "product:group:link:37" not in callback_data
    assert "product:subject:add:37" in callback_data
    assert "product:timetable:view:37" in callback_data
    assert "product:timetable:add:37" in callback_data
    assert "product:members:37" in callback_data
    assert "product:announcements:37" in callback_data
    assert "🔑 کد ورود به کلاس" in labels
    assert not any("گروه" in label for label in labels)
    assert "⬅️ بازگشت به مدرسه" in labels


@pytest.mark.asyncio
async def test_class_detail_hides_actions_without_their_permissions(monkeypatch):
    async def allowed(_db, _principal, permission_key):
        return permission_key == "platform:classes:read"

    monkeypatch.setattr(product_router, "_has_permission", allowed)
    monkeypatch.setattr(
        product_router,
        "get_product_class",
        AsyncMock(
            return_value={
                "id": 37,
                "name": "دهم الف",
                "school_id": 6,
                "school_name": "دبیرستان نمونه",
                "grade": "دهم",
                "section": "الف",
                "is_active": True,
                "has_member_join_code": False,
                "member_join_code_expires_at": None,
                "group_chat_id": None,
                "group_chat_title": None,
            }
        ),
    )
    monkeypatch.setattr(product_router, "list_class_subjects", AsyncMock(return_value=[]))
    monkeypatch.setattr(product_router, "list_class_timetable", AsyncMock(return_value=[]))

    callback = _callback("product:class:37")
    await product_router.product_class_detail_callback(
        callback,
        principal=SimpleNamespace(user=SimpleNamespace(id=42)),
        db=object(),
        product_session_factory=lambda: ProductSessionContext(),
    )

    markup = callback.message.edit_text.await_args.kwargs["reply_markup"]
    callback_data = {
        button.callback_data
        for row in markup.inline_keyboard
        for button in row
    }
    assert callback_data == {"product:school:6"}


@pytest.mark.asyncio
async def test_class_join_code_button_displays_the_existing_code_without_rotating(monkeypatch):
    monkeypatch.setattr(product_router, "_has_permission", AsyncMock(return_value=True))
    saved_secret = {
        "class_id": 37,
        "join_code": "ABCD2345XY",
        "join_code_hash": "current-hash",
    }
    get_secret = AsyncMock(return_value=saved_secret)
    get_class = AsyncMock(
        return_value={
            "id": 37,
            "name": "دهم الف",
            "is_active": True,
            "has_member_join_code": True,
            "member_join_code_hash": "current-hash",
        }
    )
    issue_code = AsyncMock()
    store_secret = AsyncMock()
    record = AsyncMock()
    monkeypatch.setattr(product_router, "get_class_join_code_secret", get_secret)
    monkeypatch.setattr(product_router, "get_product_class", get_class)
    monkeypatch.setattr(product_router, "issue_product_class_join_code", issue_code)
    monkeypatch.setattr(product_router, "store_class_join_code_secret", store_secret)
    sync_token = AsyncMock()
    monkeypatch.setattr(product_router, "sync_product_class_join_code_token", sync_token)
    monkeypatch.setattr(product_router, "record_event", record)

    callback = _callback("product:class:join-code:37")
    principal = SimpleNamespace(user=SimpleNamespace(id=42))
    db = SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock())

    await product_router.product_class_join_code_issue_callback(
        callback,
        principal=principal,
        db=db,
        state=MemoryState(),
        product_session_factory=lambda: ProductSessionContext(),
    )

    get_secret.assert_awaited_once_with(db, class_id=37)
    get_class.assert_awaited_once()
    issue_code.assert_not_awaited()
    store_secret.assert_not_awaited()
    sync_token.assert_awaited_once()
    record.assert_not_awaited()
    db.commit.assert_not_awaited()
    text = callback.message.edit_text.await_args.args[0]
    assert "ABCD2345XY" in text
    assert "/join " not in text
    markup = callback.message.edit_text.await_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].text == "♻️ تغییر کد ورود"
    assert markup.inline_keyboard[0][0].callback_data == "product:class:join-code:rotate:37"


@pytest.mark.asyncio
async def test_class_join_code_rotation_replaces_code_and_stores_the_new_secret(monkeypatch):
    monkeypatch.setattr(product_router, "_has_permission", AsyncMock(return_value=True))
    monkeypatch.setattr(product_router, "_require_private_callback", AsyncMock(return_value=True))
    monkeypatch.setattr(
        product_router,
        "get_product_class",
        AsyncMock(return_value={"id": 37, "name": "دهم الف"}),
    )
    issue_code = AsyncMock(return_value={"id": 37, "name": "دهم الف"})
    store_secret = AsyncMock()
    record = AsyncMock()
    monkeypatch.setattr(product_router, "issue_product_class_join_code", issue_code)
    monkeypatch.setattr(product_router, "store_class_join_code_secret", store_secret)
    monkeypatch.setattr(product_router, "record_event", record)

    callback = _callback("product:class:join-code:rotate:37")
    principal = SimpleNamespace(user=SimpleNamespace(id=42))
    db = SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock())
    state = MemoryState()

    await product_router.product_class_join_code_rotate_callback(
        callback,
        principal=principal,
        db=db,
        state=state,
        product_session_factory=lambda: ProductSessionContext(),
    )

    issue_code.assert_not_awaited()
    store_secret.assert_not_awaited()
    record.assert_not_awaited()
    db.commit.assert_not_awaited()
    preview_text = callback.message.edit_text.await_args.args[0]
    assert "پیش‌نمایش تغییر کد ورود کلاس" in preview_text
    confirm_markup = callback.message.edit_text.await_args.kwargs["reply_markup"]
    confirm_data = confirm_markup.inline_keyboard[0][0].callback_data
    assert confirm_data.startswith("product:class:join-code:rotate-confirm:")

    confirm_callback = _callback(confirm_data)
    await product_router.product_class_join_code_rotate_confirm_callback(
        confirm_callback,
        principal=principal,
        db=db,
        state=state,
        product_session_factory=lambda: ProductSessionContext(),
    )

    issue_code.assert_awaited_once()
    code = issue_code.await_args.kwargs["code"]
    assert len(code) == 10
    assert set(code) <= set("ABCDEFGHJKLMNPQRSTUVWXYZ23456789")
    store_secret.assert_awaited_once_with(db, class_id=37, code=code)
    record.assert_awaited_once()
    db.commit.assert_awaited_once()
    final_text = confirm_callback.message.edit_text.await_args.args[0]
    assert code in final_text
    assert "کد ورود" in final_text


@pytest.mark.asyncio
async def test_class_join_code_button_rejects_group_chats_before_issuing_code(monkeypatch):
    issue_code = AsyncMock()
    monkeypatch.setattr(product_router, "_has_permission", AsyncMock(return_value=True))
    monkeypatch.setattr(product_router, "issue_product_class_join_code", issue_code)

    callback = _callback("product:class:join-code:37", chat_type="supergroup")
    await product_router.product_class_join_code_issue_callback(
        callback,
        principal=SimpleNamespace(user=SimpleNamespace(id=42)),
        db=object(),
        state=MemoryState(),
        product_session_factory=lambda: ProductSessionContext(),
    )

    issue_code.assert_not_awaited()
    callback.answer.assert_awaited_once()
    assert callback.answer.await_args.kwargs.get("show_alert") is True


@pytest.mark.asyncio
async def test_member_suspension_back_and_school_directory_routes_are_live():
    from app.bot.router import _member_suspend_callback_data

    token = "AbCdEf12"
    member_id = UUID("01234567-89ab-cdef-0123-456789abcdef")
    callback_data = _member_suspend_callback_data(token, member_id)
    assert len(callback_data.encode("utf-8")) <= 64
    assert callback_data.startswith("m:s:start:")




@pytest.mark.asyncio
async def test_schools_directory_offers_bulk_code_issuance_to_class_managers():
    from app.bot.product_router import _school_directory_keyboard

    keyboard = _school_directory_keyboard(
        [],
        can_create=False,
        can_manage_classes=True,
    )
    callback_data = {
        button.callback_data
        for row in keyboard.inline_keyboard
        for button in row
    }
    assert "product:classes:join-codes:missing" in callback_data


@pytest.mark.asyncio
async def test_bulk_class_code_action_displays_only_new_codes_in_private_chat(monkeypatch):
    async def require_private(_callback, _operation):
        return True

    async def has_permission(_db, _principal, permission_key):
        return permission_key == "platform:classes:manage"

    issued = [
        {
            "class_id": 31,
            "class_name": "دهم الف",
            "school_id": 7,
            "school_name": "دبیرستان نمونه",
            "join_code": "ABCD2345XY",
        }
    ]
    count_missing = AsyncMock(return_value=1)
    issue_service = AsyncMock(return_value=issued)
    audit = AsyncMock()
    store_secret = AsyncMock()
    monkeypatch.setattr(product_router, "_require_private_callback", require_private)
    monkeypatch.setattr(product_router, "_has_permission", has_permission)
    monkeypatch.setattr(product_router, "count_missing_product_class_join_codes", count_missing)
    monkeypatch.setattr(product_router, "issue_missing_product_class_join_codes", issue_service)
    monkeypatch.setattr(product_router, "store_class_join_code_secret", store_secret)
    monkeypatch.setattr(product_router, "record_event", audit)

    callback = _callback("product:classes:join-codes:missing")
    principal = SimpleNamespace(user=SimpleNamespace(id=42))
    db = SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock())
    state = MemoryState()

    await product_router.product_missing_class_join_codes_callback(
        callback,
        principal=principal,
        db=db,
        state=state,
        product_session_factory=lambda: ProductSessionContext(),
    )

    count_missing.assert_awaited_once()
    issue_service.assert_not_awaited()
    store_secret.assert_not_awaited()
    db.commit.assert_not_awaited()
    audit.assert_not_awaited()
    preview_text = callback.message.edit_text.await_args.args[0]
    assert "پیش‌نمایش صدور گروهی کد ورود" in preview_text
    assert "1" in preview_text
    markup = callback.message.edit_text.await_args.kwargs["reply_markup"]
    confirm_data = markup.inline_keyboard[0][0].callback_data
    assert confirm_data.startswith("product:classes:join-codes:confirm:")

    confirm_callback = _callback(confirm_data)
    await product_router.product_missing_class_join_codes_confirm_callback(
        confirm_callback,
        principal=principal,
        db=db,
        state=state,
        product_session_factory=lambda: ProductSessionContext(),
    )

    issue_service.assert_awaited_once()
    store_secret.assert_awaited_once_with(db, class_id=31, code="ABCD2345XY")
    db.commit.assert_awaited_once()
    audit.assert_awaited_once()
    body = confirm_callback.message.edit_text.await_args.args[0]
    assert "دهم الف" in body
    assert "ABCD2345XY" in body
    assert "کدهای قبلی دست‌نخورده باقی ماندند" in body


@pytest.mark.asyncio
async def test_bulk_class_code_action_is_not_available_in_group_chats(monkeypatch):
    from app.bot import product_router

    issue_service = AsyncMock()

    async def require_private(callback, _operation):
        await callback.answer("خصوصی", show_alert=True)
        return False

    monkeypatch.setattr(product_router, "_require_private_callback", require_private)
    monkeypatch.setattr(product_router, "issue_missing_product_class_join_codes", issue_service)

    callback = _callback("product:classes:join-codes:missing", chat_type="supergroup")
    await product_router.product_missing_class_join_codes_callback(
        callback,
        principal=SimpleNamespace(user=SimpleNamespace(id=42)),
        db=object(),
        state=MemoryState(),
        product_session_factory=lambda: ProductSessionContext(),
    )

    issue_service.assert_not_awaited()


def test_owner_class_shortcut_matches_persian_numbers_and_grade_aliases():
    matches = [
        {"name": "۱۰۴", "grade": "دهم", "section": None},
        {"name": "کلاس دهم ۱۰۴", "grade": "دهم", "section": None},
        {"name": "کلاس", "grade": "10", "section": "۱۰۴"},
    ]
    assert all(product_router._is_owner_class_shortcut_candidate(item) for item in matches)
    assert not product_router._is_owner_class_shortcut_candidate(
        {"name": "104", "grade": "یازدهم", "section": None}
    )


@pytest.mark.asyncio
async def test_owner_class_shortcut_opens_the_unique_class_detail_directly(monkeypatch):
    async def has_permission(_db, _principal, permission_key):
        return permission_key == "platform:classes:read"

    monkeypatch.setattr(product_router, "_has_permission", has_permission)
    monkeypatch.setattr(
        product_router,
        "list_product_class_shortcut_candidates",
        AsyncMock(return_value=[
            {
                "id": 104,
                "name": "۱۰۴",
                "grade": "دهم",
                "section": None,
                "school_name": "دبیرستان نمونه",
                "academic_year_name": "۱۴۰۵-۱۴۰۶",
                "is_current_academic_year": True,
            }
        ]),
    )
    panel_builder = AsyncMock(
        return_value=(
            "پنل کلاس دهم ۱۰۴",
            InlineKeyboardMarkup(inline_keyboard=[]),
        )
    )
    monkeypatch.setattr(product_router, "_build_product_class_detail_panel", panel_builder)

    carrier = SimpleNamespace(delete=AsyncMock())
    message = SimpleNamespace(
        chat=SimpleNamespace(type="private"),
        answer=AsyncMock(side_effect=[carrier, None]),
    )
    await product_router.owner_class_shortcut_handler(
        message,
        principal=SimpleNamespace(user=SimpleNamespace(id=42)),
        db=object(),
        product_session_factory=lambda: ProductSessionContext(),
    )

    panel_builder.assert_awaited_once()
    assert panel_builder.await_args.args[-1] == 104
    assert message.answer.await_args_list[-1].args[0] == "پنل کلاس دهم ۱۰۴"
