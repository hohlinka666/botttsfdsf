"""
agency.py — Telegram-слой доработки V5: баланс и вывод средств, реферальные ссылки, наставники,
личная и общая статистика, публикация одобренных заявок, настройки в админ-панели.

Подключается из bot_fixed.py (init_agency_db(), dp.include_router(agency.router)) и встраивается
в teams.py через HOOKS — старые хендлеры не переписываются. Если хук падает, старый сценарий всё равно работает.
Вся бизнес-логика и деньги — в agency_core.py.
"""
import asyncio
import logging
import re
from typing import Optional

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

import agency_core as C
import teams as T
from teams import btn, kb, show

log = logging.getLogger("agency.tg")
esc = C.esc

router = Router(name="agency")
router.message.filter(F.chat.type == "private")
admin_router = Router(name="agency_admin")
admin_router.message.filter(F.chat.type == "private", F.from_user.id.in_(T.ADMIN_IDS))
admin_router.callback_query.filter(F.from_user.id.in_(T.ADMIN_IDS))
router.include_router(admin_router)

PAGE = 8


# ======================= FSM =======================
class WdFSM(StatesGroup):
    amount = State()
    address = State()
    confirm = State()


class FinFSM(StatesGroup):
    ident = State()
    amount = State()
    reason = State()
    confirm = State()


class WdAdmFSM(StatesGroup):
    txid = State()
    reason = State()
    msg = State()


class MentorFSM(StatesGroup):
    ident = State()
    name = State()
    bio = State()
    edit = State()
    assign = State()


class SetFSM(StatesGroup):
    welcome = State()
    training = State()
    btn = State()
    group = State()


class StatFSM(StatesGroup):
    value = State()


class FsFSM(StatesGroup):          # админ: личная/командная финансовая статистика пользователя
    ident = State()
    value = State()
    reason = State()


class WhFSM(StatesGroup):          # админ: история выплат (поиск/фильтр, ручная смена статуса)
    query = State()
    txid = State()
    reason = State()


# ======================= УТИЛИТЫ =======================
def is_adm(uid: int) -> bool:
    return uid in T.ADMIN_IDS


def uname_of(u) -> str:
    return C.display_name(u)


def link_for(code: str) -> str:
    return f"https://t.me/{T._BOT_USERNAME}?start={C.ref_payload(code)}"


def rank_of(uid: int) -> Optional[str]:
    u = T.get_user(uid)
    return u["rank"] if u else None


def today_str() -> str:
    return C.msk_now().strftime("%d.%m.%Y")


async def send_user(bot: Bot, uid: int, text: str, **kw) -> bool:
    return await T.safe_send(bot, uid, text, **kw)


async def notify_admins(bot: Bot, text: str, markup=None):
    for aid in T.ADMIN_IDS:
        await T.safe_send(bot, aid, text, reply_markup=markup)


# ======================= УВЕДОМЛЕНИЯ О БАЛАНСЕ =======================
async def notify_tx(bot: Bot, tx_id: int) -> bool:
    """Одно личное уведомление на одну транзакцию (at-most-once). Ошибка доставки деньги не откатывает."""
    t = C.get_tx(tx_id)
    if not t:
        return False
    if t["kind"] in C.SILENT_KINDS:
        C.claim_notify(tx_id)
        return True
    if not C.claim_notify(tx_id):
        return False                                   # уже отправляли — дубль не шлём
    if t["kind"] == "referral_bonus":
        text = (f"🎉 <b>Вам начислено реферальное вознаграждение!</b>\n\nВаш приглашённый сотрудник приступил к работе.\n\n"
                f"💰 На ваш баланс зачислено: <b>{C.fmt_usd(t['amount_cents'], True)} USD</b>.\n\n"
                f"Баланс: <b>{C.fmt_usd(t['balance_after_cents'])} USD</b>.")
    else:
        text = C.balance_notice_text(t["amount_cents"], t["reason"], t["balance_after_cents"])
    ok = await T.safe_send(bot, t["user_id"], text)
    if not ok:
        C.mark_notify_failed(tx_id, "не доставлено (бот заблокирован или чат недоступен)")
        log.warning("balance notice not delivered: tx=%s user=%s", tx_id, t["user_id"])
    return ok


# ======================= ПУБЛИКАЦИЯ ОДОБРЕННЫХ ЗАЯВОК =======================
async def send_publication(bot: Bot, pid: int):
    """-> (ok, message). Повторные вызовы безопасны: отправляется только pending/failed, ровно один раз."""
    gid = C.applications_group_id()
    pub = C.get_publication(pid)
    if not pub:
        return False, "Публикация не найдена."
    if pub["status"] == "sent":
        return False, "Уже опубликовано."
    if not gid:
        C.claim_publication(pid)
        C.finish_publication(pid, False, error="APPLICATIONS_GROUP_ID не задан")
        log.error("publication %s: APPLICATIONS_GROUP_ID не задан", pid)
        return False, "ID группы не задан (APPLICATIONS_GROUP_ID или «Настройки» в админке)."
    if not C.claim_publication(pid):
        return False, "Уже отправляется или отправлена."
    for attempt in (1, 2):
        try:
            m = await bot.send_message(gid, pub["text"], disable_web_page_preview=True)
            C.finish_publication(pid, True, message_id=m.message_id)
            return True, "Опубликовано ✅"
        except TelegramRetryAfter as e:
            if attempt == 2:
                C.finish_publication(pid, False, error=f"flood: {e}")
                return False, "Telegram просит подождать, повторите позже."
            await asyncio.sleep(getattr(e, "retry_after", 1) + 1)
        except TelegramAPIError as e:
            C.finish_publication(pid, False, error=str(e))
            log.error("publication %s failed: %s", pid, e)
            return False, f"Ошибка Telegram: {esc(str(e))[:200]}"
        except Exception as e:                       # noqa: BLE001 — публикация не должна ломать одобрение
            C.finish_publication(pid, False, error=repr(e))
            log.exception("publication %s crashed", pid)
            return False, "Внутренняя ошибка, см. лог."
    return False, "Не удалось."


def _admin_name(admin_id: int) -> str:
    u = T.get_user(admin_id)
    return uname_of(u) if u else f"ID {admin_id}"


def _user_view(row) -> dict:
    return {"user_id": row["user_id"], "first_name": row["first_name"], "username": row["username"],
            "created_at": row["created_at"]}


async def on_decision(bot: Bot, source: str, source_id: int, admin_id: int, approved: bool):
    """Единая точка «заявку одобрили/отклонили»: обновляет реферальный статус и публикует одобренное.
    Вызывается из teams.py (бот и Mini App). Любая ошибка здесь не должна влиять на само решение."""
    uid, kind, lines, extra = None, None, [], ""
    user = None
    if source == "application":
        with T.db() as con:
            a = con.execute("SELECT * FROM applications WHERE id=?", (source_id,)).fetchone()
        if not a:
            return
        uid, kind = a["user_id"], a["kind"]
        lines = C.public_answer_lines(a["answers"])
    elif source == "worker_profile":
        p = T.worker_profile_get(source_id)
        if not p:
            return
        uid, kind = p["user_id"], p["kind"]
        lines = [f"ФИО: {p['full_name']}", f"Telegram: @{p['tg_username']}" if p["tg_username"] else "Telegram: —",
                 f"Английский: {p['english'] or '—'}", f"Опыт: {p['experience'] or '—'}",
                 f"Наушники: {'есть' if p['headphones'] else 'нет'}", f"Страна: {p['country'] or '—'}"]
        user = {"user_id": uid or 0, "first_name": p["full_name"], "username": p["tg_username"], "created_at": p["created_at"]}
    elif source == "model":
        uid, kind = source_id, "model"
    elif source == "role_change":
        with T.db() as con:
            r = con.execute("SELECT * FROM role_change_requests WHERE id=?", (source_id,)).fetchone()
        if not r:
            return
        uid, kind = r["user_id"], "role_change"
        lines = [f"Было: {T.KIND_TITLES.get(r['old_role'], r['old_role'] or '—')}",
                 f"Стало: {T.KIND_TITLES.get(r['new_role'], r['new_role'])}"]
    elif source == "team":
        r = T.team_request_by_id(source_id)
        if not r:
            return
        uid, kind, extra = r["user_id"], "team", r["name"]
        lines = ["Должность: Младший тимлид (создана команда)"]
    else:
        return
    # --- реферальный статус (только для зарегистрированных по реф. ссылке; kind роли смены/команды не трогаем) ---
    if uid and source in ("application", "worker_profile", "model"):
        try:
            if approved:
                C.referral_approved(uid)
            else:
                C.referral_rejected(uid)
        except Exception:                                  # noqa: BLE001
            log.exception("referral status update failed")
    if not approved:
        return
    # --- публикация в закрытый чат ---
    try:
        if user is None:
            row = T.get_user(uid) if uid else None
            if not row:
                return
            user = _user_view(row)
        text = C.build_publication(kind, user, lines, _admin_name(admin_id), extra)
        pid = C.queue_publication(source, source_id, uid or 0, kind, text, admin_id)
        if pid is None:
            return                                          # уже отправлена — защита от повторов
        ok, msg = await send_publication(bot, pid)
        if not ok:
            await notify_admins(bot, f"⚠️ Заявка одобрена, но публикация в закрытый чат не удалась: {msg}\n"
                                     f"Повторить: «🛠 Админ-панель → 💼 Агентство → 📤 Публикации».")
    except Exception:                                      # noqa: BLE001
        log.exception("publication flow failed (%s #%s)", source, source_id)


# ======================= РЕФЕРАЛЫ: вход по ссылке =======================
async def on_start(message: Message, args: Optional[str], user) -> Optional[bool]:
    """Хук для handle_start_payload. True — payload обработан. Заодно фиксирует источник регистрации."""
    args = (args or "").strip()
    if not args:
        C.set_reg_source(user.id, "direct")
        return None
    if args.startswith("ref_"):
        C.set_reg_source(user.id, "team_link")
        return None
    if args.startswith("inv_"):
        C.set_reg_source(user.id, "invite_link")
        return None
    if not args.startswith("ar_"):
        return None
    T.touch_user(user)
    res = C.bind_referral(user.id, args[3:], is_admin_invitee=is_adm(user.id))
    st = res["status"]
    markup = T.main_menu_kb(user.id)
    if st == "bad_link":
        await message.answer("Ссылка недействительна или устарела.", reply_markup=markup)
    elif st in ("self", "admin"):
        await message.answer("По этой ссылке зарегистрироваться нельзя: она принадлежит вам." if st == "self"
                             else "Администраторам реферальные ссылки не нужны.", reply_markup=markup)
    elif st == "already_registered":
        await message.answer("Вы уже зарегистрированы в боте — реферальная ссылка для новых сотрудников вам не нужна.",
                             reply_markup=markup)
    elif st == "already_bound":
        who_ = "этим же" if res.get("same") else "другим"
        await message.answer(f"Вы уже закреплены за {who_} пригласившим — изменить это нельзя.", reply_markup=markup)
    else:
        kind = res["target_kind"]
        inviter = T.get_user(res["inviter_id"])
        rows = []
        if kind in ("scout", "operator"):
            rows.append([btn(f"📝 Подать заявку: {T.KIND_TITLES[kind]}", f"apply:{kind}")])
        else:
            rows.append([btn("🙋 Мне есть 18, хочу в модели", "model:interest")])
        await message.answer(
            f"👋 Вас пригласил(а) {esc(uname_of(inviter))}.\nВы регистрируетесь как <b>{esc(C.REF_KIND_ONE[kind])}</b>. "
            f"Нажмите кнопку ниже, чтобы продолжить" + (" — вопросов будет немного." if kind == "scout" else "."),
            reply_markup=kb(rows))
        await message.answer("Главное меню 👇", reply_markup=markup)
    return True


async def on_registered(bot: Bot, uid: int):
    """Человек подал заявку/зарегистрировался. Если он пришёл по реф. ссылке — пригласившему уходит одно уведомление."""
    C.set_reg_source(uid, "direct")
    try:
        row = C.referral_registered(uid)
    except Exception:                                      # noqa: BLE001
        log.exception("referral_registered failed")
        return
    if not row:
        return
    u = T.get_user(uid)
    text = (f"🤝 <b>По вашей реферальной ссылке зарегистрирован новый сотрудник!</b>\n\n"
            f"👤 Пользователь: {esc(uname_of(u))}\n\n📅 Дата регистрации: {today_str()}")
    amt = C.referral_reward_cents(row["target_kind"])
    if row["inviter_rank"] == "scout" and amt:
        text += (f"\n\n💰 Когда приглашённый приступит к работе, вам будет начислено "
                 f"{C.usd_short(amt)} USD на баланс (после подтверждения администратором).")
    await send_user(bot, row["inviter_id"], text)


# ======================= ПРОФИЛЬ: хуки для teams.py =======================
def profile_top_lines(uid: int, show_private: bool) -> list:
    u = T.get_user(uid)
    if not u:
        return []
    L = []
    m = C.mentor_of(uid)
    if m:
        L.append(f"🧑‍🏫 Наставник: {esc(m['display_name'] or uname_of(m))}")
    if show_private and (u["rank"] or C.has_wallet(uid) or C.get_balance(uid)):
        held = C.pending_withdraw_sum(uid)
        L.append(f"💰 Баланс: <b>{C.fmt_usd(C.get_balance(uid))} USD</b>" + (f" (в выводе {C.fmt_usd(held)})" if held else ""))
    return L


def profile_bottom_lines(uid: int) -> list:
    ov = C.fin_overview(uid)
    line = f"💵 Заработок: <b>{C.fmt_usd(ov[('personal', 'all')]['final'])} USD</b>"
    if ov[("team", "all")]["has_team"]:
        line += f" · команда 7 дн.: <b>{C.fmt_usd(ov[('team', 'week')]['final'])} USD</b>"
    return ["", line]


def profile_rows(uid: int) -> list:
    u = T.get_user(uid)
    row = []
    if u and (u["rank"] or C.has_wallet(uid) or C.get_balance(uid)):
        row.append(btn("💰 Баланс", "ag:bal"))
    row.append(btn("⚙️ Ещё", "ag:more"))
    return [row]


def user_card_extra(uid: int):
    """Для админской карточки пользователя: баланс, источник, пригласивший, наставник."""
    u = T.get_user(uid)
    L = [""]
    src = (u["reg_source"] if u and "reg_source" in u.keys() else None) or "—"
    L.append(f"🔗 Источник регистрации: {esc(src)}")
    ref = C.get_referral(uid)
    if ref:
        inv = T.get_user(ref["inviter_id"])
        L.append(f"👤 Пригласил: {esc(uname_of(inv))} (<code>{ref['inviter_id']}</code>) · {C.REF_STATUS.get(ref['status'], ref['status'])}")
    m = C.mentor_of(uid)
    L.append(f"🧑‍🏫 Наставник: {esc(m['display_name'] or uname_of(m)) if m else '—'}")
    rows = [[btn("💰 Баланс и история", f"ax:fin:u:{uid}"), btn("🧑‍🏫 Наставник", f"ax:mn:pick:{uid}")],
            [btn("💵 Статистика", f"ax:fs:{uid}:personal:all"), btn("🧾 Выплаты", f"ax:wh:u:{uid}")]]
    return L, rows


def admin_rows() -> list:
    n_wd = C.count_withdrawals("pending")
    n_pub = C.count_failed_publications()
    label = "💼 Агентство" + (f" ({n_wd + n_pub})" if n_wd + n_pub else "")
    return [[btn(label, "ax:home")]]


def admin_pending_lines() -> list:
    L = []
    n = C.count_withdrawals("pending")
    if n:
        L.append(f"💸 заявок на вывод — <b>{n}</b>")
    f = C.count_failed_publications()
    if f:
        L.append(f"📤 не опубликовано в закрытый чат — <b>{f}</b>")
    return L


# ======================= ПОЛЬЗОВАТЕЛЬ: «Ещё», история, статистика =======================
def balance_view(uid: int):
    held = C.pending_withdraw_sum(uid)
    text = f"💰 <b>Баланс: {C.fmt_usd(C.get_balance(uid))} USD</b>"
    if held:
        text += f"\n⏳ В выводе: {C.fmt_usd(held)} USD"
    rows = [[btn("💸 Вывести", "ag:wd"), btn("📜 Операции", "ag:hist:0")],
            [btn("💵 Заработок", "ag:fd:personal:all"), btn("🧾 Мои выводы", "ag:wdh:0")],
            [btn("📊 Статистика", "ag:stats:7d"), btn("🔗 Реф. ссылки", "ag:links")]]
    return text, rows


@router.message(F.text == T.BTN_BALANCE)
async def msg_balance(message: Message, state: FSMContext):
    """Кнопка главного меню «💰 Баланс»: всё про деньги на одном экране."""
    await state.clear()
    uid = message.from_user.id
    u = T.get_user(uid)
    if not (u and u["rank"]) and not T.is_admin(uid):
        await message.answer("💰 Баланс появится после одобрения заявки.")
        return
    text, rows = balance_view(uid)
    await message.answer(text, reply_markup=kb(rows))


@router.callback_query(F.data == "ag:bal")
async def ag_bal(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    text, rows = balance_view(cb.from_user.id)
    rows.append([btn("⬅️ Профиль", "prof:me")])
    await show(cb, text, kb(rows))
    await cb.answer()


@router.message(F.text == T.BTN_TRAIN)
async def msg_training(message: Message, state: FSMContext):
    await state.clear()
    url = C.training_url()
    if not url.startswith("http"):
        await message.answer("📚 Ссылка на обучение пока не задана. Спросите администратора.")
        return
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    await message.answer("📚 <b>Обучение</b>\nМатериалы и чат обучения — по кнопке ниже.",
                         reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                             InlineKeyboardButton(text=C.training_button_text(), url=url)]]))


@router.callback_query(F.data == "ag:more")
async def ag_more(cb: CallbackQuery):
    u = T.get_user(cb.from_user.id)
    rows = []
    if u and u["rank"]:
        rows.append([btn("🪪 Анкета", "my:profile"), btn("👥 Приглашённые", "ag:invited:0")])
        rows.append([btn("👨‍🏫 Наставники", "ag:mentors"), btn("🔄 Смена роли", "my:role")])
    else:
        rows.append([btn("📋 Мои заявки", "my:apps"), btn("👨‍🏫 Наставники", "ag:mentors")])
    url = C.training_url()
    if url.startswith("http"):
        from aiogram.types import InlineKeyboardButton
        rows.append([InlineKeyboardButton(text=C.training_button_text(), url=url)])
    rows.append([btn("⬅️ Баланс", "ag:bal")])
    await show(cb, "⚙️ <b>Ещё</b>", kb(rows))
    await cb.answer()


@router.callback_query(F.data == "my:profile")
async def ag_my_profile(cb: CallbackQuery):
    p = T.profile_of(cb.from_user.id)
    text = T.profile_card(p) if p else "Анкеты пока нет. Подать заявку можно в «📋 Мои заявки»."
    await show(cb, text, kb([[btn("⬅️ Ещё", "ag:more")]]))
    await cb.answer()


@router.callback_query(F.data == "my:role")
async def ag_my_role(cb: CallbackQuery):
    from_app = "в Кабинете (📱 Mini App)" if T.os.getenv("WEBAPP_URL") else "у администратора"
    await show(cb, f"🔄 Заявку на смену роли можно подать {from_app}. Решение принимает администрация.",
               kb([[btn("⬅️ Ещё", "ag:more")]]))
    await cb.answer()


@router.callback_query(F.data.regexp(r"^ag:hist:\d+$"))
async def ag_hist(cb: CallbackQuery):
    uid, off = cb.from_user.id, int(cb.data.split(":")[2])
    rows_, total = C.tx_history(uid, PAGE, off)
    L = [f"📜 <b>История операций</b> · баланс <b>{C.fmt_usd(C.get_balance(uid))} USD</b>", ""]
    L += [C.tx_line(t) + "\n" for t in rows_] or ["Операций пока нет."]
    nav = []
    if off > 0:
        nav.append(btn("◀️", f"ag:hist:{max(0, off - PAGE)}"))
    if off + PAGE < total:
        nav.append(btn("▶️", f"ag:hist:{off + PAGE}"))
    await show(cb, "\n".join(L)[:4000], kb(([nav] if nav else []) + [[btn("⬅️ Баланс", "ag:bal")]]))
    await cb.answer()


def stats_text(uid: int, period: str) -> str:
    s = C.user_stats(uid, period)
    L = [f"📊 <b>Моя статистика · {C.PERIOD_TITLES[period]}</b>", "",
         "<b>Приведено людей</b> (по отчётам)",
         f"📸 моделей: <b>{s['models']}</b> · 🔎 скаутов: <b>{s['scouts']}</b> · 🎧 операторов: <b>{s['operators']}</b>", "",
         "<b>Приглашённые по ссылкам</b>",
         f"👥 приглашено сотрудников: <b>{s['invited']}</b>",
         f"📝 зарегистрировались: <b>{s['registered']}</b> · ✅ одобрены: <b>{s['approved']}</b> · 🛠 приступили: <b>{s['started']}</b>", "",
         "<b>Деньги</b>",
         f"💵 заработок: <b>{C.fmt_usd(s['earn'])} USD</b>",
         f"🤝 реферальные вознаграждения: <b>{C.fmt_usd(s['ref_sum'])} USD</b>",
         f"➕ всего начислено: <b>{C.fmt_usd(s['all_credits'])} USD</b>"]
    if rank_of(uid) == "scout":
        L += ["", "🔎 <b>Скаут · рефералы</b>",
              f"Приглашено сотрудников всего: <b>{s['invited']}</b>", f"Зарегистрировались: <b>{s['registered']}</b>",
              f"Одобрены: <b>{s['approved']}</b>", f"Приступили к работе: <b>{s['started']}</b>",
              f"Ожидают вознаграждения: <b>{s['awaiting_reward']}</b>",
              f"Уже заработано на рефералах: <b>{C.fmt_usd(s['ref_sum'])} USD</b>",
              f"Начислено бонусов: <b>{s['bonus_count']}</b>"]
    return "\n".join(L)


@router.callback_query(F.data.regexp(r"^ag:stats:(today|7d|30d|all)$"))
async def ag_stats(cb: CallbackQuery):
    period = cb.data.split(":")[2]
    row = [btn(("• " if p == period else "") + t, f"ag:stats:{p}") for p, t in C.PERIOD_TITLES.items()]
    await show(cb, stats_text(cb.from_user.id, period), kb([row[:2], row[2:], [btn("⬅️ Баланс", "ag:bal")]]))
    await cb.answer()


# ======================= ПОЛЬЗОВАТЕЛЬ: реферальные ссылки и приглашённые =======================
@router.callback_query(F.data == "ag:links")
async def ag_links(cb: CallbackQuery):
    uid = cb.from_user.id
    if not (rank_of(uid) or is_adm(uid)):
        await cb.answer("Реферальные ссылки доступны сотрудникам.", show_alert=True)
        return
    text = ("🔗 <b>Реферальные ссылки</b>\n\nВыберите, кого хотите привлекать. Каждый, кто зарегистрируется по вашей ссылке, "
            "навсегда закрепится за вами.")
    if rank_of(uid) == "scout":
        text += (f"\n\n💰 За приглашённого скаута — {C.usd_short(C.REFERRAL_BONUS_CENTS)} USD, "
                 f"за оператора — {C.usd_short(C.OPERATOR_BONUS_CENTS)} USD, когда он приступил к работе "
                 f"(после подтверждения администратором).")
    rows = [[btn("🔎 Привлекать скаутов", "ag:link:scout")], [btn("🎧 Привлекать операторов", "ag:link:operator")],
            [btn("📸 Привлекать моделей", "ag:link:model")],
            [btn("👥 Мои приглашённые", "ag:invited:0"), btn("⬅️ Баланс", "ag:bal")]]
    await show(cb, text, kb(rows))
    await cb.answer()


@router.callback_query(F.data.regexp(r"^ag:link:(scout|operator|model)$"))
async def ag_link(cb: CallbackQuery):
    uid, kind = cb.from_user.id, cb.data.split(":")[2]
    if not (rank_of(uid) or is_adm(uid)):
        await cb.answer("Нет доступа.", show_alert=True)
        return
    code = C.get_or_create_link(uid, kind, rank_of(uid))
    text = (f"🔗 <b>Ваша реферальная ссылка для привлечения {C.REF_KINDS[kind]}</b>\n\n<code>{link_for(code)}</code>\n\n"
            f"Человек, перешедший по ней, регистрируется как <b>{C.REF_KIND_ONE[kind]}</b> и закрепляется за вами. "
            f"Сменить пригласившего повторным переходом по другой ссылке нельзя.")
    await show(cb, text, kb([[btn("⬅️ Ссылки", "ag:links")]]))
    await cb.answer()


@router.callback_query(F.data.regexp(r"^ag:invited:\d+$"))
async def ag_invited(cb: CallbackQuery):
    uid, off = cb.from_user.id, int(cb.data.split(":")[2])
    rows_ = C.list_referrals(inviter_id=uid, limit=PAGE + 1, offset=off)
    L = ["👥 <b>Мои приглашённые</b>", ""]
    for r in rows_[:PAGE]:
        name = f"@{r['iu']}" if r["iu"] else (r["ifn"] or r["invitee_id"])
        L.append(f"{esc(name)} · {C.REF_KIND_ONE.get(r['target_kind'], r['target_kind'])} · {C.REF_STATUS.get(r['status'], r['status'])}")
    if len(L) == 2:
        L.append("Пока никого. Создайте ссылку в разделе «🔗 Реф. ссылки».")
    nav = []
    if off > 0:
        nav.append(btn("◀️", f"ag:invited:{max(0, off - PAGE)}"))
    if len(rows_) > PAGE:
        nav.append(btn("▶️", f"ag:invited:{off + PAGE}"))
    await show(cb, "\n".join(L)[:4000], kb(([nav] if nav else []) + [[btn("⬅️ Ещё", "ag:more")]]))
    await cb.answer()


# ======================= ПОЛЬЗОВАТЕЛЬ: наставники =======================
@router.callback_query(F.data == "ag:mentors")
async def ag_mentors(cb: CallbackQuery):
    ms = C.list_mentors()
    rows = [[btn(f"{m['display_name'] or uname_of(m)} · {T.rank_label(m['rank'], m['level'])}"[:60], f"ag:mentor:{m['id']}")] for m in ms]
    rows.append([btn("⬅️ Ещё", "ag:more")])
    await show(cb, "👨‍🏫 <b>Наставники</b>\n" + ("Выберите, чей профиль открыть:" if ms else "Пока никого нет."), kb(rows))
    await cb.answer()


def mentor_public_text(m) -> str:
    st = C.mentor_stats(m["user_id"])
    a, w, mo = st["all"], st["7d"], st["30d"]
    head = f"👨‍🏫 <b>{esc(m['display_name'] or uname_of(m))}</b>"
    if m["username"]:
        head += f" · @{esc(m['username'])}"
    L = [head, esc(T.rank_label(m["rank"], m["level"]))]
    if m["bio"]:
        L += ["", esc(m["bio"])]
    tot = a["models"] + a["scouts"] + a["operators"]
    f = lambda x: f"📸{x['models']} 🔎{x['scouts']} 🎧{x['operators']}"
    L += ["", f"👥 Привёл: <b>{tot}</b> ({f(a)}) · учеников: <b>{st['students']}</b>",
          f"7 дн.: {f(w)} · 30 дн.: {f(mo)}",
          f"💵 Неделя <b>{C.fmt_usd(w['earn'])}</b> · месяц <b>{C.fmt_usd(mo['earn'])}</b> · всего <b>{C.fmt_usd(a['earn'])}</b> USD"]
    return "\n".join(L)[:4000]


@router.callback_query(F.data.regexp(r"^ag:mentor:\d+$"))
async def ag_mentor(cb: CallbackQuery):
    m = C.get_mentor(int(cb.data.split(":")[2]))
    if not m or not m["active"]:
        await cb.answer("Наставник не найден.", show_alert=True)
        return
    rows = []
    if m["username"]:
        from aiogram.types import InlineKeyboardButton
        rows.append([InlineKeyboardButton(text="💬 Написать", url=f"https://t.me/{m['username']}")])
    rows.append([btn("⬅️ Наставники", "ag:mentors")])
    await show(cb, mentor_public_text(m), kb(rows))
    await cb.answer()


# ======================= ПОЛЬЗОВАТЕЛЬ: вывод средств =======================
WD_WARN = ("⚠️ Никогда не отправляйте в бот seed-фразу, приватные ключи или пароли от кошелька — "
           "нужен только публичный адрес USDT (TRC20).")


def _wd_cancel_kb():
    return kb([[btn("❌ Отмена", "ag:wdx")]])


@router.callback_query(F.data == "ag:wdx")
async def ag_wd_cancel(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(cb, "Заявка на вывод отменена.", kb([[btn("⬅️ Баланс", "ag:bal")]]))
    await cb.answer()


@router.callback_query(F.data == "ag:wd")
async def ag_wd_start(cb: CallbackQuery, state: FSMContext):
    uid = cb.from_user.id
    await state.clear()
    bal = C.get_balance(uid)
    if bal < C.MIN_WITHDRAW_CENTS:
        await cb.answer("На балансе нет доступных средств.", show_alert=True)
        return
    await state.set_state(WdFSM.amount)
    await cb.message.answer(f"💸 <b>Вывод средств</b>\n\nДоступно: <b>{C.fmt_usd(bal)} USD</b>\nСеть: TRC20 (USDT)\n\n"
                            f"Введите сумму вывода в USD (например, <code>25</code> или <code>12.50</code>).\n\n{WD_WARN}",
                            reply_markup=_wd_cancel_kb())
    await cb.answer()


@router.message(WdFSM.amount, F.text, ~F.text.startswith("/"))
async def ag_wd_amount(message: Message, state: FSMContext):
    bal = C.get_balance(message.from_user.id)
    amt = C.parse_usd(message.text)
    if amt is None:
        await message.answer("Введите положительную сумму не более чем с двумя знаками после точки, например 25 или 12.50.",
                             reply_markup=_wd_cancel_kb())
        return
    if amt > bal:
        await message.answer(f"Сумма больше доступного баланса ({C.fmt_usd(bal)} USD). Введите меньшую.", reply_markup=_wd_cancel_kb())
        return
    if amt < C.MIN_WITHDRAW_CENTS:
        await message.answer(f"Минимальная сумма — {C.fmt_usd(C.MIN_WITHDRAW_CENTS)} USD.", reply_markup=_wd_cancel_kb())
        return
    await state.update_data(amount=amt)
    await state.set_state(WdFSM.address)
    await message.answer(f"Сумма: <b>{C.fmt_usd(amt)} USD</b>.\n\nТеперь отправьте адрес кошелька <b>USDT TRC20</b> "
                         f"(начинается с «T», 34 символа).\n\n{WD_WARN}", reply_markup=_wd_cancel_kb())


@router.message(WdFSM.address, F.text, ~F.text.startswith("/"))
async def ag_wd_address(message: Message, state: FSMContext):
    addr = message.text.strip()
    if not C.validate_trc20(addr):
        await message.answer("❌ Это не похоже на корректный адрес TRC20 (формат или контрольная сумма неверны). "
                             "Проверьте адрес и отправьте ещё раз.\n\n" + WD_WARN, reply_markup=_wd_cancel_kb())
        return
    data = await state.get_data()
    token = C.new_op_token()
    await state.update_data(address=addr, token=token)
    await state.set_state(WdFSM.confirm)
    await message.answer(f"📋 <b>Проверьте заявку</b>\n\n💰 Сумма: <b>{C.fmt_usd(data['amount'])} USD</b>\n🌐 Сеть: TRC20\n"
                         f"📬 Адрес: <code>{esc(addr)}</code>\n\nСумма будет зарезервирована на вашем балансе до решения администратора. "
                         f"Формат адреса проверен, но существование кошелька бот проверить не может — убедитесь, что адрес верный.",
                         reply_markup=kb([[btn("✅ Создать заявку", f"ag:wdok:{token}")], [btn("❌ Отмена", "ag:wdx")]]))


@router.callback_query(WdFSM.confirm, F.data.regexp(r"^ag:wdok:[0-9a-f]{16}$"))
async def ag_wd_confirm(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    token = cb.data.split(":")[2]
    if data.get("token") != token:
        await cb.answer("Эта заявка устарела.", show_alert=True)
        return
    await state.clear()                       # второй клик по кнопке упадёт в «устарела»; в БД защищает UNIQUE(op_token)
    res = C.create_withdrawal(cb.from_user.id, data["amount"], data["address"], token)
    if not res["ok"]:
        msg = {"insufficient": "Недостаточно средств на балансе.", "bad_address": "Некорректный адрес.",
               "too_small": "Сумма слишком мала."}.get(res.get("error"), "Не удалось создать заявку.")
        await show(cb, f"❌ {msg}", kb([[btn("⬅️ Баланс", "ag:bal")]]))
        await cb.answer()
        return
    await show(cb, f"✅ <b>Заявка на вывод средств успешно отправлена администратору.</b>\n\n"
                   f"💰 Сумма: <b>{C.fmt_usd(res['amount'])} USD</b>\n🌐 Сеть: TRC20\n\nОжидайте обработки заявки.\n"
                   f"Текущий баланс: <b>{C.fmt_usd(res['balance'])} USD</b>", kb([[btn("⬅️ Баланс", "ag:bal")]]))
    await cb.answer("Заявка создана ✅")
    if not res.get("duplicate"):
        C.claim_notify(res["tx_id"])           # резерв — без отдельного уведомления, баланс показан выше
        await notify_admins(cb.bot, wd_card_text(C.get_withdrawal(res["id"]), short=True),
                            kb([[btn("📂 Открыть заявку", f"ax:wd:c:{res['id']}")]]))


@router.callback_query(F.data.regexp(r"^ag:wdok:"))
async def ag_wd_confirm_stale(cb: CallbackQuery):
    await cb.answer("Эта заявка уже обработана или устарела.", show_alert=True)


def wd_card_text(w, short: bool = False) -> str:
    name = f"@{w['username']}" if w["username"] else (w["first_name"] or "—")
    L = [f"💸 <b>Заявка на вывод #{w['id']}</b> · {C.WD_STATUS.get(w['status'], w['status'])}",
         f"👤 {esc(name)} · {esc(w['first_name'] or '—')} · ID <code>{w['user_id']}</code>",
         f"💰 Сумма: <b>{C.fmt_usd(w['amount_cents'])} USD</b> · сеть {esc(w['network'])}",
         f"📬 Адрес: <code>{esc(w['address'])}</code>", f"🕒 Создана: {C.fmt_dt(w['created_at'])} МСК"]
    if not short:
        L.append(f"💼 Баланс сейчас: {C.fmt_usd(C.get_balance(w['user_id']))} USD")
        if w["txid"]:
            L.append(f"🔗 TXID: <code>{esc(w['txid'])}</code>")
        if w["reject_reason"]:
            L.append(f"Причина отказа: {esc(w['reject_reason'])}")
        if w["reviewed_by"]:
            L.append(f"Решение: админ <code>{w['reviewed_by']}</code> · {C.fmt_dt(w['reviewed_at'])}")
        if w["paid_at"]:
            L.append(f"Выплачено: {C.fmt_dt(w['paid_at'])} · админ <code>{w['paid_by']}</code>")
    return "\n".join(L)


# ======================= АДМИН: главное меню «Агентство» =======================
def home_text() -> str:
    L = ["💼 <b>Агентство</b>", ""]
    pend = admin_pending_lines()
    L += (["<b>Ждёт решения:</b>"] + pend) if pend else ["✅ Очередей нет."]
    return "\n".join(L)


def home_kb():
    n_wd = C.count_withdrawals("pending")
    n_pub = C.count_failed_publications()
    return kb([
        [btn("💰 Финансы", "ax:fin"), btn(f"💸 Вывод средств{f' ({n_wd})' if n_wd else ''}", "ax:wd")],
        [btn("🧾 История выплат", "ax:wh"), btn("💵 Статистика пользователя", "ax:fsfind")],
        [btn("🔗 Рефералы", "ax:ref"), btn("👨‍🏫 Наставники", "ax:mn")],
        [btn("📊 Статистика агентства", "ax:st"), btn(f"📤 Публикации{f' ({n_pub})' if n_pub else ''}", "ax:pub")],
        [btn("🔎 Заявки по должности", "ax:appsf"), btn("⚙️ Настройки", "ax:set")],
        [btn("⬅️ Админ-панель", "adm:home")],
    ])


@admin_router.callback_query(F.data == "ax:home")
async def ax_home(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(cb, home_text(), home_kb())
    await cb.answer()


# ======================= АДМИН: финансы =======================
def fin_text() -> str:
    f = C.finance_totals()
    return "\n".join(["💰 <b>Финансы</b>", "",
                      f"Балансы пользователей (сумма): <b>{C.fmt_usd(f['balances'])} USD</b>",
                      f"Всего начислено: <b>{C.fmt_usd(f['credits'])} USD</b>",
                      f"Ручных списаний: <b>{C.fmt_usd(f['debits'])} USD</b>",
                      f"В заявках на вывод: <b>{C.fmt_usd(f['in_work'])} USD</b> · выплачено: <b>{C.fmt_usd(f['paid'])} USD</b>"])


@admin_router.callback_query(F.data == "ax:fin")
async def ax_fin(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(cb, fin_text(), kb([
        [btn("➕ Начислить", "ax:fin:add"), btn("➖ Списать", "ax:fin:sub")],
        [btn("🔎 Баланс пользователя", "ax:fin:find"), btn("🏦 Топ балансов", "ax:fin:top")],
        [btn("📜 Последние операции", "ax:fin:log")], [btn("⬅️ Назад", "ax:home")]]))
    await cb.answer()


@admin_router.callback_query(F.data == "ax:fin:top")
async def ax_fin_top(cb: CallbackQuery):
    rows_ = C.top_balances()
    L = ["🏦 <b>Балансы пользователей</b>", ""] + [f"{esc(C.display_name(r))} (<code>{r['user_id']}</code>) — <b>{C.fmt_usd(r['balance_cents'])} USD</b>"
                                              for r in rows_] if rows_ else ["Ненулевых балансов нет."]
    btns = [[btn(f"{C.display_name(r)} · {C.fmt_usd(r['balance_cents'])}"[:60], f"ax:fin:u:{r['user_id']}")] for r in rows_[:10]]
    await show(cb, "\n".join(L)[:4000], kb(btns + [[btn("⬅️ Финансы", "ax:fin")]]))
    await cb.answer()


@admin_router.callback_query(F.data == "ax:fin:log")
async def ax_fin_log(cb: CallbackQuery):
    L = ["📜 <b>Последние операции</b>", ""]
    for t in C.recent_tx():
        L.append(f"{esc(C.display_name(t))} · " + C.tx_line(t, with_admin=True) + "\n")
    if len(L) == 2:
        L.append("Операций ещё не было.")
    await show(cb, "\n".join(L)[:4000], kb([[btn("⬅️ Финансы", "ax:fin")]]))
    await cb.answer()


def fin_user_text(uid: int) -> str:
    u = T.get_user(uid)
    hist, total = C.tx_history(uid, 8)
    L = [f"💰 <b>Баланс</b> · {T.who(u, uid)}", f"Должность: {esc(T.rank_label(u['rank'], u['level'])) if u else '—'}",
         f"Баланс: <b>{C.fmt_usd(C.get_balance(uid))} USD</b>"]
    held = C.pending_withdraw_sum(uid)
    if held:
        L.append(f"В заявках на вывод: {C.fmt_usd(held)} USD")
    L += ["", f"<b>История</b> (последние 8 из {total})"] + ([C.tx_line(t, with_admin=True) + "\n" for t in hist] or ["Операций нет."])
    return "\n".join(L)[:4000]


@admin_router.callback_query(F.data.regexp(r"^ax:fin:u:\d+$"))
async def ax_fin_user(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    uid = int(cb.data.split(":")[3])
    if not T.get_user(uid):
        await cb.answer("Пользователь не найден.", show_alert=True)
        return
    await show(cb, fin_user_text(uid), kb([[btn("➕ Начислить", f"ax:fin:add:{uid}"), btn("➖ Списать", f"ax:fin:sub:{uid}")],
                                          [btn("🙍 Профиль", f"adm:u:{uid}"), btn("⬅️ Финансы", "ax:fin")]]))
    await cb.answer()


@admin_router.callback_query(F.data == "ax:fin:find")
async def ax_fin_find(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(FinFSM.ident)
    await state.update_data(sign=0)
    await cb.message.answer("Отправьте @username или Telegram ID пользователя. /cancel — отмена.")
    await cb.answer()


@admin_router.callback_query(F.data.regexp(r"^ax:fin:(add|sub)(:\d+)?$"))
async def ax_fin_op(cb: CallbackQuery, state: FSMContext):
    parts = cb.data.split(":")
    sign = 1 if parts[2] == "add" else -1
    await state.clear()
    await state.update_data(sign=sign)
    if len(parts) == 4:
        u = T.get_user(int(parts[3]))
        if not u:
            await cb.answer("Пользователь не найден.", show_alert=True)
            return
        await state.update_data(uid=u["user_id"])
        await state.set_state(FinFSM.amount)
        await cb.message.answer(f"{'➕ Начисление' if sign > 0 else '➖ Списание'}: {T.who(u)}\nБаланс: <b>{C.fmt_usd(C.get_balance(u['user_id']))} USD</b>\n\n"
                                f"Введите сумму в USD (например, 10 или 2.50). /cancel — отмена.")
    else:
        await state.set_state(FinFSM.ident)
        await cb.message.answer(f"{'➕ Начисление' if sign > 0 else '➖ Списание'}. Отправьте @username или Telegram ID. /cancel — отмена.")
    await cb.answer()


@admin_router.message(FinFSM.ident, F.text, ~F.text.startswith("/"))
async def ax_fin_ident(message: Message, state: FSMContext):
    u = C.find_user(message.text)
    if not u:
        await message.answer("Не нашёл (человек должен был запускать бота). Ещё раз или /cancel.")
        return
    data = await state.get_data()
    if data.get("sign", 0) == 0:
        await state.clear()
        uid = u["user_id"]
        await message.answer(fin_user_text(uid), reply_markup=kb([[btn("➕ Начислить", f"ax:fin:add:{uid}"), btn("➖ Списать", f"ax:fin:sub:{uid}")],
                                                                  [btn("⬅️ Финансы", "ax:fin")]]))
        return
    await state.update_data(uid=u["user_id"])
    await state.set_state(FinFSM.amount)
    await message.answer(f"{T.who(u)} · {esc(T.rank_label(u['rank'], u['level']))}\nБаланс: <b>{C.fmt_usd(C.get_balance(u['user_id']))} USD</b>\n\n"
                         f"Введите сумму в USD (например, 10 или 2.50).")


@admin_router.message(FinFSM.amount, F.text, ~F.text.startswith("/"))
async def ax_fin_amount(message: Message, state: FSMContext):
    amt = C.parse_usd(message.text)
    if amt is None:
        await message.answer("Нужна положительная сумма с максимум двумя знаками, например 10 или 2.50.")
        return
    data = await state.get_data()
    if data["sign"] < 0 and amt > C.get_balance(data["uid"]):
        await message.answer(f"Нельзя списать больше баланса ({C.fmt_usd(C.get_balance(data['uid']))} USD). Введите меньшую сумму.")
        return
    await state.update_data(amount=amt)
    await state.set_state(FinFSM.reason)
    await message.answer("Укажите причину (она увидит пользователь и сохранится в истории).")


@admin_router.message(FinFSM.reason, F.text, ~F.text.startswith("/"))
async def ax_fin_reason(message: Message, state: FSMContext):
    reason = message.text.strip()[:200]
    if len(reason) < 2:
        await message.answer("Причина обязательна. Напишите хотя бы пару слов.")
        return
    data = await state.get_data()
    token = C.new_op_token()
    await state.update_data(reason=reason, token=token)
    await state.set_state(FinFSM.confirm)
    u = T.get_user(data["uid"])
    signed = data["amount"] * data["sign"]
    await message.answer(f"📋 <b>Подтвердите операцию</b>\n\nПользователь: {T.who(u)}\nТекущий баланс: {C.fmt_usd(C.get_balance(data['uid']))} USD\n"
                         f"Операция: <b>{C.fmt_usd(signed, True)} USD</b>\nБаланс после: <b>{C.fmt_usd(C.get_balance(data['uid']) + signed)} USD</b>\n"
                         f"Причина: {esc(reason)}\nИсполнитель: {esc(_admin_name(message.from_user.id))}",
                         reply_markup=kb([[btn("✅ Подтвердить", f"ax:finok:{token}")], [btn("❌ Отмена", "ax:home")]]))


@admin_router.callback_query(FinFSM.confirm, F.data.regexp(r"^ax:finok:[0-9a-f]{16}$"))
async def ax_fin_confirm(cb: CallbackQuery, state: FSMContext):
    if not is_adm(cb.from_user.id):
        await cb.answer("Нет доступа.", show_alert=True)
        return
    data = await state.get_data()
    token = cb.data.split(":")[2]
    if data.get("token") != token:
        await cb.answer("Операция устарела.", show_alert=True)
        return
    await state.clear()
    res = C.manual_adjust(cb.from_user.id, data["uid"], data["amount"] * data["sign"], data["reason"], token)
    if not res["ok"]:
        msg = {"insufficient": "Недостаточно средств для списания.", "no_user": "Пользователь не найден."}.get(res["error"], "Не удалось провести операцию.")
        await show(cb, f"❌ {msg}", kb([[btn("⬅️ Финансы", "ax:fin")]]))
        await cb.answer()
        return
    await show(cb, f"✅ {'Уже проведено ранее' if res.get('duplicate') else 'Готово'}: {C.fmt_usd(res['amount'], True)} USD · "
                   f"{T.who(T.get_user(data['uid']))}\nБаланс: <b>{C.fmt_usd(res['balance'])} USD</b>",
               kb([[btn("💰 Баланс и история", f"ax:fin:u:{data['uid']}"), btn("⬅️ Финансы", "ax:fin")]]))
    await cb.answer("Проведено ✅")
    if not res.get("duplicate"):
        await notify_tx(cb.bot, res["tx_id"])


@admin_router.callback_query(F.data.regexp(r"^ax:finok:"))
async def ax_fin_confirm_stale(cb: CallbackQuery):
    await cb.answer("Операция уже выполнена или устарела.", show_alert=True)


# ======================= АДМИН: заявки на вывод =======================
def wd_kb(w):
    rows = []
    wid = w["id"]
    if w["status"] == "pending":
        rows.append([btn("✅ Одобрить (TXID)", f"ax:wd:ap:{wid}"), btn("❌ Отклонить", f"ax:wd:rj:{wid}")])
    if w["status"] == "approved":
        rows.append([btn("💸 Отметить выполненной", f"ax:wd:pd:{wid}")])
    if C.WD_MANUAL.get(w["status"]):
        rows.append([btn("✏️ Изменить статус (с причиной)", f"ax:wd:st:{wid}")])
    rows.append([btn("✉️ Написать пользователю", f"ax:wd:msg:{wid}")])
    rows.append([btn("🙍 Профиль", f"adm:u:{w['user_id']}"), btn("💰 История", f"ax:fin:u:{w['user_id']}")])
    rows.append([btn("⬅️ Очередь", "ax:wd")])
    return kb(rows)


@admin_router.callback_query(F.data.regexp(r"^ax:wd(:(pending|approved|paid|rejected))?$"))
async def ax_wd(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    parts = cb.data.split(":")
    status = parts[2] if len(parts) == 3 else "pending"
    ws = C.list_withdrawals(status, 15)
    rows = [[btn(f"#{w['id']} · {C.fmt_usd(w['amount_cents'])} USD · {C.display_name(w)}"[:60], f"ax:wd:c:{w['id']}")] for w in ws]
    tabs = [btn((("• " if s == status else "") + t.split(' ', 1)[0] + f" {C.count_withdrawals(s)}"), f"ax:wd:{s}")
            for s, t in C.WD_STATUS.items()]
    rows.append(tabs[:2])
    rows.append(tabs[2:])
    rows.append([btn("⬅️ Назад", "ax:home")])
    await show(cb, f"💸 <b>Заявки на вывод — {C.WD_STATUS[status]}</b>" + ("" if ws else "\n\nПусто."), kb(rows))
    await cb.answer()


@admin_router.callback_query(F.data.regexp(r"^ax:wd:c:\d+$"))
async def ax_wd_card(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    w = C.get_withdrawal(int(cb.data.split(":")[3]))
    if not w:
        await cb.answer("Заявка не найдена.", show_alert=True)
        return
    hist, _ = C.tx_history(w["user_id"], 4)
    text = wd_card_text(w) + "\n\n<b>Последние операции</b>\n" + ("\n".join(C.tx_line(t) for t in hist) or "—")
    lg = C.wd_log_entries(w["id"], 6)
    if lg:
        text += "\n\n<b>История статусов</b>\n" + "\n".join(
            f"{C.fmt_dt(x['created_at'])} · {C.WD_STATUS_SHORT.get(x['old_status'], x['old_status'] or '—')} → "
            f"{C.WD_STATUS_SHORT.get(x['new_status'], x['new_status'])} · {esc(x['reason'] or '')} · админ <code>{x['admin_id']}</code>"
            for x in lg)
    await show(cb, text[:4000], wd_kb(w))
    await cb.answer()


@admin_router.callback_query(F.data.regexp(r"^ax:wd:(ap|rj|msg):\d+$"))
async def ax_wd_ask(cb: CallbackQuery, state: FSMContext):
    _, _, act, raw = cb.data.split(":")
    wid = int(raw)
    w = C.get_withdrawal(wid)
    if not w:
        await cb.answer("Заявка не найдена.", show_alert=True)
        return
    if act == "ap" and w["status"] != "pending" or act == "rj" and w["status"] != "pending":
        await cb.answer("Заявка уже обработана.", show_alert=True)
        return
    await state.clear()
    await state.update_data(wid=wid)
    prompts = {"ap": ("Отправьте <b>TXID</b> перевода (64 hex-символа). Деньги нужно отправить вручную до этого шага.", WdAdmFSM.txid),
               "rj": ("Напишите причину отказа — пользователь её увидит. Резерв вернётся на его баланс.", WdAdmFSM.reason),
               "msg": ("Напишите сообщение пользователю.", WdAdmFSM.msg)}
    text, st = prompts[act]
    await state.set_state(st)
    await cb.message.answer(f"Заявка #{wid}: {text}\n/cancel — отмена.")
    await cb.answer()


@admin_router.message(WdAdmFSM.txid, F.text, ~F.text.startswith("/"))
async def ax_wd_txid(message: Message, state: FSMContext):
    wid = (await state.get_data())["wid"]
    if not C.valid_txid(message.text):
        await message.answer("TXID сети TRON — 64 шестнадцатеричных символа. Проверьте и отправьте ещё раз.")
        return
    res = C.approve_withdrawal(wid, message.from_user.id, message.text)
    await state.clear()
    if not res["ok"]:
        await message.answer("Заявка уже обработана — ничего не изменено.")
        return
    w = C.get_withdrawal(wid)
    await send_user(message.bot, w["user_id"], f"✅ Ваша заявка на вывод #{wid} одобрена.\n💰 Сумма: <b>{C.fmt_usd(w['amount_cents'])} USD</b>\n"
                                               f"🔗 TXID: <code>{esc(w['txid'])}</code>")
    await message.answer(f"✅ Заявка #{wid} одобрена, пользователь уведомлён. После фактической выплаты нажмите «Отметить выполненной».",
                         reply_markup=wd_kb(w))


@admin_router.message(WdAdmFSM.reason, F.text, ~F.text.startswith("/"))
async def ax_wd_reject(message: Message, state: FSMContext):
    wid = (await state.get_data())["wid"]
    res = C.reject_withdrawal(wid, message.from_user.id, message.text)
    await state.clear()
    if not res["ok"]:
        await message.answer("Не удалось отклонить: заявка уже обработана или причина пуста.")
        return
    w = C.get_withdrawal(wid)
    await send_user(message.bot, w["user_id"], f"❌ Заявка на вывод #{wid} отклонена.\nПричина: {esc(w['reject_reason'])}\n"
                                               f"Сумма {C.fmt_usd(w['amount_cents'])} USD возвращена на ваш баланс.")
    if res["tx"].get("ok") and not res["tx"].get("duplicate"):
        C.claim_notify(res["tx"]["tx_id"])      # об отказе и возврате пользователь уже получил одно сообщение выше
    await message.answer(f"❌ Заявка #{wid} отклонена, резерв возвращён.", reply_markup=wd_kb(w))


@admin_router.message(WdAdmFSM.msg, F.text, ~F.text.startswith("/"))
async def ax_wd_msg(message: Message, state: FSMContext):
    wid = (await state.get_data())["wid"]
    w = C.get_withdrawal(wid)
    await state.clear()
    ok = await send_user(message.bot, w["user_id"], f"✉️ <b>Сообщение по заявке на вывод #{wid}:</b>\n\n{esc(message.text)}")
    C.audit(message.from_user.id, "withdraw_message", wid)
    await message.answer("✅ Отправлено." if ok else "⚠️ Не удалось доставить (пользователь заблокировал бота).", reply_markup=wd_kb(w))


@admin_router.callback_query(F.data.regexp(r"^ax:wd:pd:\d+$"))
async def ax_wd_paid(cb: CallbackQuery):
    wid = int(cb.data.split(":")[3])
    res = C.complete_withdrawal(wid, cb.from_user.id)
    if not res["ok"]:
        await cb.answer("Отметить можно только одобренную заявку (один раз).", show_alert=True)
        return
    w = C.get_withdrawal(wid)
    await send_user(cb.bot, w["user_id"], f"💸 Выплата по заявке #{wid} выполнена: <b>{C.fmt_usd(w['amount_cents'])} USD</b> (TRC20).")
    await show(cb, wd_card_text(w), wd_kb(w))
    await cb.answer("Готово ✅")


# ======================= АДМИН: рефералы =======================
@admin_router.callback_query(F.data == "ax:ref")
async def ax_ref(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    counts = {s: len(C.list_referrals(status=s, limit=1000)) for s in C.REF_STATUS}
    L = ["🔗 <b>Реферальная система</b>", ""] + [f"{t}: <b>{counts[s]}</b>" for s, t in C.REF_STATUS.items()]
    await show(cb, "\n".join(L), kb([
        [btn("👤 По пригласившим", "ax:ref:inv"), btn("🔗 Все ссылки", "ax:ref:links")],
        [btn("🕓 Ожидают начала работы", "ax:ref:l:awaiting_start:0"), btn("🛠 Приступили (ждут 10 USD)", "ax:ref:l:working:0")],
        [btn("📝 Заявка ждёт одобрения", "ax:ref:l:pending:0"), btn("🧾 Все приглашённые", "ax:ref:l:all:0")],
        [btn("⬅️ Назад", "ax:home")]]))
    await cb.answer()


@admin_router.callback_query(F.data == "ax:ref:inv")
async def ax_ref_inv(cb: CallbackQuery):
    rows_ = C.inviters_overview()
    rows = [[btn(f"{C.display_name(r)} · всего {r['total']} · работают {r['working'] or 0} · награды {r['rewarded'] or 0}"[:60],
                 f"ax:ref:of:{r['inviter_id']}:0")] for r in rows_]
    rows.append([btn("⬅️ Назад", "ax:ref")])
    await show(cb, "👤 <b>Кто сколько пригласил</b>" + ("" if rows_ else "\n\nПока никого."), kb(rows))
    await cb.answer()


@admin_router.callback_query(F.data == "ax:ref:links")
async def ax_ref_links(cb: CallbackQuery):
    L = ["🔗 <b>Реферальные ссылки</b>", ""]
    for l in C.links_overview():
        L.append(f"{esc(C.display_name(l))} · {C.REF_KIND_ONE[l['target_kind']]} · переходов/регистраций: <b>{l['uses']}</b> · "
                 f"<code>{l['code']}</code>")
    if len(L) == 2:
        L.append("Ссылок ещё не создавали.")
    await show(cb, "\n".join(L)[:4000], kb([[btn("⬅️ Назад", "ax:ref")]]))
    await cb.answer()


async def _ref_list(cb: CallbackQuery, inviter: Optional[int], status: Optional[str], off: int, back: str, title: str):
    rows_ = C.list_referrals(inviter_id=inviter, status=status, limit=PAGE + 1, offset=off)
    rows = []
    for r in rows_[:PAGE]:
        nm = f"@{r['iu']}" if r["iu"] else (r["ifn"] or r["invitee_id"])
        rows.append([btn(f"{nm} ← {r['inv_u'] or r['inv_fn'] or r['inviter_id']} · {C.REF_STATUS.get(r['status'], r['status']).split(' ', 1)[0]}"[:60],
                         f"ax:ref:c:{r['invitee_id']}")])
    nav = []
    base = f"ax:ref:of:{inviter}" if inviter else f"ax:ref:l:{status or 'all'}"
    if off > 0:
        nav.append(btn("◀️", f"{base}:{max(0, off - PAGE)}"))
    if len(rows_) > PAGE:
        nav.append(btn("▶️", f"{base}:{off + PAGE}"))
    if nav:
        rows.append(nav)
    rows.append([btn("⬅️ Назад", back)])
    await show(cb, f"{title}" + ("" if rows_ else "\n\nПусто."), kb(rows))
    await cb.answer()


@admin_router.callback_query(F.data.regexp(r"^ax:ref:of:\d+:\d+$"))
async def ax_ref_of(cb: CallbackQuery):
    _, _, _, inv, off = cb.data.split(":")
    u = T.get_user(int(inv))
    await _ref_list(cb, int(inv), None, int(off), "ax:ref:inv", f"👥 <b>Приглашённые пользователем {esc(C.display_name(u))}</b>")


@admin_router.callback_query(F.data.regexp(r"^ax:ref:l:(all|clicked|registered|pending|awaiting_start|working|rewarded|rejected):\d+$"))
async def ax_ref_l(cb: CallbackQuery):
    _, _, _, status, off = cb.data.split(":")
    await _ref_list(cb, None, None if status == "all" else status, int(off), "ax:ref",
                    f"🧾 <b>Приглашённые — {'все' if status == 'all' else C.REF_STATUS[status]}</b>")


def _ref_amount(r) -> int:
    """Сумма к начислению по фактической роли приглашённого (как в agency_core)."""
    u = T.get_user(r["invitee_id"])
    role = u["rank"] if u and u["rank"] in ("scout", "operator", "model") else r["target_kind"]
    return C.referral_reward_cents(role)


def ref_card(invitee: int):
    r = C.get_referral(invitee)
    if not r:
        return "Запись не найдена.", kb([[btn("⬅️ Назад", "ax:ref")]])
    iu, inv = T.get_user(invitee), T.get_user(r["inviter_id"])
    L = [f"🔗 <b>Приглашённый</b> · {T.who(iu, invitee)}",
         f"Пригласил: {T.who(inv, r['inviter_id'])} · {esc(T.rank_label(inv['rank'], inv['level'])) if inv else '—'}",
         f"Тип ссылки: {C.REF_KIND_ONE.get(r['target_kind'], r['target_kind'])}", f"Статус: <b>{C.REF_STATUS.get(r['status'], r['status'])}</b>", "",
         f"Перешёл: {C.fmt_dt(r['clicked_at'])}", f"Зарегистрировался: {C.fmt_dt(r['registered_at']) if r['registered_at'] else '—'}",
         f"Одобрен: {C.fmt_dt(r['approved_at']) if r['approved_at'] else '—'}",
         f"Приступил к работе: {C.fmt_dt(r['started_at']) if r['started_at'] else '—'}",
         f"Вознаграждение: {C.fmt_dt(r['rewarded_at']) if r['rewarded_at'] else '—'}"]
    amt = _ref_amount(r)
    if r["inviter_rank"] != "scout":
        L += ["", "ℹ️ Пригласил не скаут — вознаграждение не предусмотрено."]
    elif not amt:
        L += ["", "ℹ️ За этого типа сотрудника реферальное вознаграждение не предусмотрено "
                  "(за модель — 6 USD в «Разослать модель»)."]
    rows = []
    st = r["status"]
    if st in ("clicked", "registered", "pending"):
        with T.db() as con:
            a = con.execute("SELECT id FROM applications WHERE user_id=? ORDER BY id DESC LIMIT 1", (invitee,)).fetchone()
        if a:
            rows.append([btn("📥 Открыть заявку", f"adm:app:{a['id']}")])
        rows.append([btn("✅ Отметить одобренным", f"ax:ref:ok:{invitee}")])
    if st == "awaiting_start":
        rows.append([btn("🛠 Приступил к работе", f"ax:ref:go:{invitee}")])
    if st == "working" and r["inviter_rank"] == "scout" and amt:
        rows.append([btn(f"💰 Начислить {C.usd_short(amt)} USD", f"ax:ref:pay:{invitee}")])
    rows.append([btn("🙍 Приглашённый", f"adm:u:{invitee}"), btn("🙍 Пригласивший", f"adm:u:{r['inviter_id']}")])
    rows.append([btn("⬅️ Назад", "ax:ref")])
    return "\n".join(L), kb(rows)


@admin_router.callback_query(F.data.regexp(r"^ax:ref:c:\d+$"))
async def ax_ref_card(cb: CallbackQuery):
    text, markup = ref_card(int(cb.data.split(":")[3]))
    await show(cb, text, markup)
    await cb.answer()


@admin_router.callback_query(F.data.regexp(r"^ax:ref:ok:\d+$"))
async def ax_ref_ok(cb: CallbackQuery):
    inv = int(cb.data.split(":")[3])
    ok = C.referral_force_approve(inv, cb.from_user.id)
    await cb.answer("Одобрен ✅" if ok else "Статус уже изменён.", show_alert=not ok)
    text, markup = ref_card(inv)
    await show(cb, text, markup)


@admin_router.callback_query(F.data.regexp(r"^ax:ref:go:\d+$"))
async def ax_ref_go(cb: CallbackQuery):
    inv = int(cb.data.split(":")[3])
    ok = C.mark_started(inv, cb.from_user.id)
    await cb.answer("Отмечено: приступил к работе ✅" if ok else "Статус уже изменён.", show_alert=not ok)
    text, markup = ref_card(inv)
    await show(cb, text, markup)


@admin_router.callback_query(F.data.regexp(r"^ax:ref:pay:\d+$"))
async def ax_ref_pay(cb: CallbackQuery):
    inv = int(cb.data.split(":")[3])
    r = C.get_referral(inv)
    if not r or r["status"] != "working":
        await cb.answer("Начисление сейчас недоступно (статус изменился).", show_alert=True)
        return
    await show(cb, f"💰 <b>Подтвердите начисление</b>\n\n+{C.usd_short(_ref_amount(r))} USD пользователю "
                   f"{T.who(T.get_user(r['inviter_id']), r['inviter_id'])}\nза приглашённого {T.who(T.get_user(inv), inv)}, который приступил к работе.\n\n"
                   f"Один приглашённый приносит максимум одно вознаграждение.",
               kb([[btn("✅ Начислить", f"ax:ref:payok:{inv}")], [btn("❌ Отмена", f"ax:ref:c:{inv}")]]))
    await cb.answer()


@admin_router.callback_query(F.data.regexp(r"^ax:ref:payok:\d+$"))
async def ax_ref_payok(cb: CallbackQuery):
    if not is_adm(cb.from_user.id):
        await cb.answer("Нет доступа.", show_alert=True)
        return
    inv = int(cb.data.split(":")[3])
    res = C.grant_referral_reward(inv, cb.from_user.id)
    if not res["ok"]:
        msg = {"not_working": "Сначала отметьте, что сотрудник приступил к работе.",
               "inviter_not_scout": "Пригласил не скаут — вознаграждение не предусмотрено.",
               "no_reward_for_role": "За эту роль реферальное вознаграждение не предусмотрено."}.get(res["error"], "Не удалось начислить.")
        await cb.answer(msg, show_alert=True)
    else:
        await cb.answer("Уже начислено ранее." if res.get("duplicate") else "Начислено ✅", show_alert=bool(res.get("duplicate")))
        if not res.get("duplicate"):
            await notify_tx(cb.bot, res["tx_id"])
    text, markup = ref_card(inv)
    await show(cb, text, markup)


# ======================= АДМИН: наставники =======================
@admin_router.callback_query(F.data == "ax:mn")
async def ax_mn(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    ms = C.list_mentors()
    rows = [[btn(f"{m['display_name'] or uname_of(m)} · учеников {m['students']}"[:60], f"ax:mn:c:{m['id']}")] for m in ms]
    rows += [[btn("➕ Добавить наставника", "ax:mn:add")], [btn("⬅️ Назад", "ax:home")]]
    await show(cb, "👨‍🏫 <b>Наставники</b>" + ("" if ms else "\n\nПока никого."), kb(rows))
    await cb.answer()


@admin_router.callback_query(F.data.regexp(r"^ax:mn:c:\d+$"))
async def ax_mn_card(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    m = C.get_mentor(int(cb.data.split(":")[3]))
    if not m or not m["active"]:
        await cb.answer("Наставник не найден.", show_alert=True)
        return
    mid = m["id"]
    await show(cb, mentor_public_text(m) + f"\n\n<i>ID {m['user_id']}</i>",
               kb([[btn("✏️ Имя", f"ax:mn:e:name:{mid}"), btn("✏️ Описание", f"ax:mn:e:bio:{mid}")],
                   [btn("👥 Назначить сотруднику", f"ax:mn:as:{mid}"), btn("🗑 Удалить", f"ax:mn:del:{mid}")],
                   [btn("⬅️ Наставники", "ax:mn")]]))
    await cb.answer()


@admin_router.callback_query(F.data == "ax:mn:add")
async def ax_mn_add(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(MentorFSM.ident)
    await cb.message.answer("Отправьте @username или Telegram ID пользователя, которого нужно сделать наставником "
                            "(он должен был запускать бота). /cancel — отмена.")
    await cb.answer()


@admin_router.message(MentorFSM.ident, F.text, ~F.text.startswith("/"))
async def ax_mn_ident(message: Message, state: FSMContext):
    u = C.find_user(message.text)
    if not u:
        await message.answer("Не нашёл. Ещё раз или /cancel.")
        return
    await state.update_data(uid=u["user_id"])
    await state.set_state(MentorFSM.name)
    await message.answer(f"{T.who(u)}\nКак показывать имя наставника? Отправьте имя или «-», чтобы взять имя из Telegram.")


@admin_router.message(MentorFSM.name, F.text, ~F.text.startswith("/"))
async def ax_mn_name(message: Message, state: FSMContext):
    await state.update_data(name="" if message.text.strip() == "-" else message.text.strip()[:60])
    await state.set_state(MentorFSM.bio)
    await message.answer("Короткое описание (опыт, чем может помочь) или «-» без описания.")


@admin_router.message(MentorFSM.bio, F.text, ~F.text.startswith("/"))
async def ax_mn_bio(message: Message, state: FSMContext):
    d = await state.get_data()
    await state.clear()
    res = C.add_mentor(d["uid"], message.from_user.id, d.get("name", ""), "" if message.text.strip() == "-" else message.text.strip()[:500])
    if not res["ok"]:
        await message.answer("Этот пользователь уже наставник." if res["error"] == "exists" else "Пользователь не найден.",
                             reply_markup=kb([[btn("⬅️ Наставники", "ax:mn")]]))
        return
    await message.answer("✅ Наставник добавлен.", reply_markup=kb([[btn("📂 Открыть", f"ax:mn:c:{res['id']}"), btn("⬅️ Наставники", "ax:mn")]]))


@admin_router.callback_query(F.data.regexp(r"^ax:mn:e:(name|bio):\d+$"))
async def ax_mn_edit(cb: CallbackQuery, state: FSMContext):
    _, _, _, field, mid = cb.data.split(":")
    await state.clear()
    await state.update_data(mid=int(mid), field="display_name" if field == "name" else "bio")
    await state.set_state(MentorFSM.edit)
    await cb.message.answer("Отправьте новое значение. /cancel — отмена.")
    await cb.answer()


@admin_router.message(MentorFSM.edit, F.text, ~F.text.startswith("/"))
async def ax_mn_edit_val(message: Message, state: FSMContext):
    d = await state.get_data()
    await state.clear()
    ok = C.edit_mentor(d["mid"], d["field"], message.text, message.from_user.id)
    await message.answer("✅ Сохранено." if ok else "Наставник не найден.", reply_markup=kb([[btn("📂 Открыть", f"ax:mn:c:{d['mid']}")]]))


@admin_router.callback_query(F.data.regexp(r"^ax:mn:del:\d+$"))
async def ax_mn_del(cb: CallbackQuery):
    mid = int(cb.data.split(":")[3])
    await show(cb, "Удалить наставника? Назначения сотрудникам будут сняты. Статистика сотрудников не пострадает.",
               kb([[btn("🗑 Да, удалить", f"ax:mn:delok:{mid}"), btn("Отмена", f"ax:mn:c:{mid}")]]))
    await cb.answer()


@admin_router.callback_query(F.data.regexp(r"^ax:mn:delok:\d+$"))
async def ax_mn_delok(cb: CallbackQuery):
    ok = C.remove_mentor(int(cb.data.split(":")[3]), cb.from_user.id)
    await cb.answer("Удалён" if ok else "Уже удалён")
    await ax_mn(cb, FSMStub())


class FSMStub:
    async def clear(self):
        return None


@admin_router.callback_query(F.data.regexp(r"^ax:mn:as:\d+$"))
async def ax_mn_assign(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.update_data(mid=int(cb.data.split(":")[3]))
    await state.set_state(MentorFSM.assign)
    await cb.message.answer("Отправьте @username или ID сотрудника, которому назначить этого наставника. /cancel — отмена.")
    await cb.answer()


@admin_router.message(MentorFSM.assign, F.text, ~F.text.startswith("/"))
async def ax_mn_assign_in(message: Message, state: FSMContext):
    u = C.find_user(message.text)
    if not u:
        await message.answer("Не нашёл. Ещё раз или /cancel.")
        return
    d = await state.get_data()
    await state.clear()
    res = C.assign_mentor(u["user_id"], d["mid"], message.from_user.id)
    await message.answer("✅ Назначен." if res["ok"] else {"self": "Нельзя назначить человека самому себе."}.get(res["error"], "Не удалось назначить."),
                         reply_markup=kb([[btn("⬅️ Наставники", "ax:mn")]]))
    if res["ok"]:
        m = C.get_mentor(d["mid"])
        await send_user(message.bot, u["user_id"], f"🧑‍🏫 Вам назначен наставник: {esc(m['display_name'] or uname_of(m))}"
                                                   + (f" (@{esc(m['username'])})" if m["username"] else ""))


@admin_router.callback_query(F.data.regexp(r"^ax:mn:pick:\d+$"))
async def ax_mn_pick(cb: CallbackQuery):
    uid = int(cb.data.split(":")[3])
    cur = C.mentor_of(uid)
    rows = [[btn(f"{m['display_name'] or uname_of(m)}"[:60], f"ax:mn:set:{uid}:{m['id']}")] for m in C.list_mentors() if m["user_id"] != uid]
    if cur:
        rows.append([btn("❎ Снять наставника", f"ax:mn:unset:{uid}")])
    rows.append([btn("⬅️ Профиль", f"adm:u:{uid}")])
    await show(cb, f"🧑‍🏫 Наставник для {T.who(T.get_user(uid), uid)}\nСейчас: {esc(cur['display_name'] or uname_of(cur)) if cur else '—'}", kb(rows))
    await cb.answer()


@admin_router.callback_query(F.data.regexp(r"^ax:mn:set:\d+:\d+$"))
async def ax_mn_set(cb: CallbackQuery):
    _, _, _, uid, mid = cb.data.split(":")
    res = C.assign_mentor(int(uid), int(mid), cb.from_user.id)
    await cb.answer("Назначен ✅" if res["ok"] else "Не удалось назначить", show_alert=not res["ok"])
    if res["ok"]:
        m = C.get_mentor(int(mid))
        await send_user(cb.bot, int(uid), f"🧑‍🏫 Вам назначен наставник: {esc(m['display_name'] or uname_of(m))}"
                                          + (f" (@{esc(m['username'])})" if m["username"] else ""))
    text, markup = T.admin_user_card(int(uid))
    await show(cb, text, markup)


@admin_router.callback_query(F.data.regexp(r"^ax:mn:unset:\d+$"))
async def ax_mn_unset(cb: CallbackQuery):
    uid = int(cb.data.split(":")[3])
    C.unassign_mentor(uid, cb.from_user.id)
    await cb.answer("Снят")
    text, markup = T.admin_user_card(uid)
    await show(cb, text, markup)


# ======================= АДМИН: статистика агентства =======================
def stat_overview_text() -> str:
    L = ["📊 <b>Статистика агентства</b>", "<i>авто / вручную → итог (ручное значение заменяет авто, не прибавляется)</i>", ""]
    for key, label, auto, manual, final in C.stat_rows():
        f = (lambda v: C.fmt_usd(v) + " USD") if key in C.MONEY_STATS else str
        L.append(f"{label}: {f(auto)}" + (f" → <b>{f(final)}</b> ✏️" if manual is not None else f" → <b>{f(final)}</b>"))
    return "\n".join(L)


@admin_router.callback_query(F.data == "ax:st")
async def ax_st(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    rows = [[btn("📸 Модели", "ax:st:grp:models"), btn("💵 Заработок", "ax:st:grp:earn")],
            [btn("👥 Сотрудники", "ax:st:grp:emp")],
            [btn("🔎 Скауты", "ax:st:r:scout"), btn("🎧 Операторы", "ax:st:r:operator")],
            [btn("📸 Модели (сотрудники)", "ax:st:r:model"), btn("🏅 Тимлиды+", "ax:st:r:leaders")],
            [btn("⬅️ Назад", "ax:home")]]
    await show(cb, stat_overview_text(), kb(rows))
    await cb.answer()


@admin_router.callback_query(F.data.regexp(r"^ax:st:grp:(models|earn|emp)$"))
async def ax_st_grp(cb: CallbackQuery):
    g = cb.data.split(":")[3]
    rows = [[btn(f"✏️ {lbl}"[:60], f"ax:st:k:{k}")] for k, lbl in C.STAT_KEYS if k.startswith(g)]
    rows.append([btn("⬅️ Назад", "ax:st")])
    await show(cb, stat_overview_text() + "\n\nВыберите показатель для корректировки:", kb(rows))
    await cb.answer()


def stat_key_card(key: str):
    row = next(r for r in C.stat_rows() if r[0] == key)
    _, label, auto, manual, final = row
    f = (lambda v: "—" if v is None else C.fmt_usd(v) + " USD") if key in C.MONEY_STATS else (lambda v: "—" if v is None else str(v))
    text = (f"✏️ <b>{label}</b>\n\nАвтоматически: <b>{f(auto)}</b>\nВручную: <b>{f(manual)}</b>\nИтог (показывается всем): <b>{f(final)}</b>")
    rows = [[btn("✏️ Задать значение", f"ax:st:set:{key}")]]
    if manual is not None:
        rows.append([btn("♻️ Сбросить на авто", f"ax:st:rst:{key}")])
    rows.append([btn("⬅️ Назад", "ax:st")])
    return text, kb(rows)


@admin_router.callback_query(F.data.regexp(r"^ax:st:k:[a-z_]+$"))
async def ax_st_key(cb: CallbackQuery, state: FSMContext):
    key = cb.data.split(":")[3]
    if key not in C.STAT_LABEL:
        await cb.answer("Неизвестный показатель.", show_alert=True)
        return
    await state.clear()
    text, markup = stat_key_card(key)
    await show(cb, text, markup)
    await cb.answer()


@admin_router.callback_query(F.data.regexp(r"^ax:st:set:[a-z_]+$"))
async def ax_st_set(cb: CallbackQuery, state: FSMContext):
    key = cb.data.split(":")[3]
    if key not in C.STAT_LABEL:
        await cb.answer("Неизвестный показатель.", show_alert=True)
        return
    await state.clear()
    await state.update_data(key=key)
    await state.set_state(StatFSM.value)
    hint = "сумму в USD, например 120 или 99.50" if key in C.MONEY_STATS else "целое число"
    await cb.message.answer(f"Введите итоговое значение для «{C.STAT_LABEL[key]}»: {hint}. /cancel — отмена.")
    await cb.answer()


@admin_router.message(StatFSM.value, F.text, ~F.text.startswith("/"))
async def ax_st_value(message: Message, state: FSMContext):
    key = (await state.get_data())["key"]
    v = C.parse_override_value(key, message.text)
    if v is None:
        await message.answer("Не понял значение. Нужно целое число" + (" или сумма в USD." if key in C.MONEY_STATS else "."))
        return
    await state.clear()
    C.set_override(key, v, message.from_user.id)
    text, markup = stat_key_card(key)
    await message.answer("✅ Сохранено.\n\n" + text, reply_markup=markup)


@admin_router.callback_query(F.data.regexp(r"^ax:st:rst:[a-z_]+$"))
async def ax_st_reset(cb: CallbackQuery):
    key = cb.data.split(":")[3]
    ok = key in C.STAT_LABEL and C.reset_override(key, cb.from_user.id)
    await cb.answer("Возвращён автоматический расчёт ✅" if ok else "Ручного значения нет.")
    if key in C.STAT_LABEL:
        text, markup = stat_key_card(key)
        await show(cb, text, markup)


@admin_router.callback_query(F.data.regexp(r"^ax:st:r:(scout|operator|model|leaders)$"))
async def ax_st_role(cb: CallbackQuery):
    g = cb.data.split(":")[3]
    L = [f"📊 <b>{C.ROLE_TITLES[g]}</b>", ""]
    for p, t in (("7d", "7 дней"), ("30d", "30 дней"), ("all", "Всё время")):
        s = C.role_stats(g, p)
        L += [f"<b>{t}</b>", f"активных (сдавали отчёты): {s['active']} из {s['count']} · часов: {s['hours']:g}",
              f"привели: 🔎 {s['scouts']} · 📸 {s['models']} · 🎧 {s['operators']} · приглашено по ссылкам: {s['invited']}",
              f"заработок: {C.fmt_usd(s['earn'])} USD", ""]
    await show(cb, "\n".join(L)[:4000], kb([[btn("⬅️ Назад", "ax:st")]]))
    await cb.answer()


# ======================= АДМИН: публикации в закрытый чат =======================
@admin_router.callback_query(F.data.regexp(r"^ax:pub(:(failed|pending|sent))?$"))
async def ax_pub(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    parts = cb.data.split(":")
    status = parts[2] if len(parts) == 3 else "failed"
    ps = C.list_publications(status, 12)
    rows = [[btn(f"#{p['id']} · {C.PUB_KIND_TITLES.get(p['kind'], p['kind'])} · {p['source']} {p['source_id']}"[:60], f"ax:pub:c:{p['id']}")] for p in ps]
    rows.append([btn(("• " if s == status else "") + t, f"ax:pub:{s}") for s, t in (("failed", "❗ Ошибки"), ("pending", "⏳ Ожидают"), ("sent", "✅ Отправлены"))])
    rows.append([btn("⬅️ Назад", "ax:home")])
    gid = C.applications_group_id()
    head = f"📤 <b>Публикации заявок</b> · чат: {'<code>' + str(gid) + '</code>' if gid else '<b>не задан</b> (Настройки)'}"
    await show(cb, head + ("" if ps else "\n\nПусто."), kb(rows))
    await cb.answer()


@admin_router.callback_query(F.data.regexp(r"^ax:pub:c:\d+$"))
async def ax_pub_card(cb: CallbackQuery):
    p = C.get_publication(int(cb.data.split(":")[3]))
    if not p:
        await cb.answer("Не найдено.", show_alert=True)
        return
    text = (f"📤 <b>Публикация #{p['id']}</b> · {p['status']} · попыток: {p['attempts']}\n"
            + (f"Ошибка: {esc(p['error'])}\n" if p["error"] else "") + "\n" + p["text"])
    rows = [[btn("🔁 Опубликовать повторно", f"ax:pub:retry:{p['id']}")]] if p["status"] in ("failed", "pending") else []
    rows.append([btn("⬅️ Назад", "ax:pub")])
    await show(cb, text[:4000], kb(rows))
    await cb.answer()


@admin_router.callback_query(F.data.regexp(r"^ax:pub:retry:\d+$"))
async def ax_pub_retry(cb: CallbackQuery):
    pid = int(cb.data.split(":")[3])
    ok, msg = await send_publication(cb.bot, pid)
    C.audit(cb.from_user.id, "publication_retry", pid, msg)
    await cb.answer(msg.replace("&lt;", "<")[:180], show_alert=True)
    p = C.get_publication(pid)
    if p:
        await show(cb, f"📤 <b>Публикация #{pid}</b> · {p['status']} · попыток: {p['attempts']}\n" + (f"Ошибка: {esc(p['error'])}\n" if p["error"] else ""),
                   kb([[btn("⬅️ Назад", "ax:pub")]]))


@admin_router.callback_query(F.data.regexp(r"^ax:pubsrc:(application|worker_profile|model|role_change|team):\d+$"))
async def ax_pub_src(cb: CallbackQuery):
    """Повторная публикация из карточки заявки (в том числе одобренной до обновления бота)."""
    _, _, source, sid = cb.data.split(":")
    sid = int(sid)
    p = None
    with C.ro() as con:
        p = con.execute("SELECT id,status FROM app_publications WHERE source=? AND source_id=?", (source, sid)).fetchone()
    if p and p["status"] == "sent":
        await cb.answer("Уже опубликовано — повтор не нужен.", show_alert=True)
        return
    if not p:
        await on_decision(cb.bot, source, sid, cb.from_user.id, True)
        await cb.answer("Отправлено (см. «📤 Публикации», если не дошло).", show_alert=True)
        return
    ok, msg = await send_publication(cb.bot, p["id"])
    await cb.answer(msg.replace("&lt;", "<")[:180], show_alert=True)


# ======================= АДМИН: заявки по должности =======================
@admin_router.callback_query(F.data == "ax:appsf")
async def ax_appsf(cb: CallbackQuery):
    await show(cb, "🔎 <b>Заявки по должности</b>\nВыберите должность:",
               kb([[btn("🔎 Скаут", "ax:appsf:scout:pending"), btn("🎧 Оператор", "ax:appsf:operator:pending")],
                   [btn("⬅️ Назад", "ax:home")]]))
    await cb.answer()


@admin_router.callback_query(F.data.regexp(r"^ax:appsf:(scout|operator):(pending|approved|rejected)$"))
async def ax_appsf_list(cb: CallbackQuery):
    _, _, kind, status = cb.data.split(":")
    with T.db() as con:
        apps = con.execute("""SELECT a.*,u.username,u.first_name FROM applications a LEFT JOIN users u ON u.user_id=a.user_id
                              WHERE a.kind=? AND a.status=? ORDER BY a.id DESC LIMIT 15""", (kind, status)).fetchall()
    rows = [[btn(f"#{a['id']} · {C.display_name(a)}"[:60], f"adm:app:{a['id']}")] for a in apps]
    rows.append([btn(("• " if s == status else "") + t, f"ax:appsf:{kind}:{s}") for s, t in T.APP_STATUS_TITLES.items()])
    rows.append([btn("⬅️ Назад", "ax:appsf")])
    await show(cb, f"📥 <b>{T.APP_KIND_TITLES[kind]} — {T.APP_STATUS_TITLES[status]}</b>" + ("" if apps else "\n\nПусто."), kb(rows))
    await cb.answer()


# ======================= АДМИН: настройки =======================
def settings_text() -> str:
    tpl = C.welcome_template()
    gid = C.applications_group_id()
    return "\n".join(["⚙️ <b>Настройки</b>", "",
                      f"👋 Приветствие: {'своё (изменено в админке)' if tpl else 'стандартное'}",
                      f"📚 Ссылка «Обучение»: {esc(C.training_url()) or '<b>не задана</b> — кнопка скрыта'}",
                      f"🔘 Текст кнопки обучения: {esc(C.training_button_text())}",
                      f"📤 Чат публикации заявок (chat_id): {'<code>' + str(gid) + '</code>' if gid else '<b>не задан</b>'}"])


@admin_router.callback_query(F.data == "ax:set")
async def ax_set(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(cb, settings_text(), kb([
        [btn("👋 Приветствие", "ax:set:welcome"), btn("📚 Ссылка обучения", "ax:set:training")],
        [btn("🔘 Текст кнопки обучения", "ax:set:btn"), btn("📤 ID чата заявок", "ax:set:group")],
        [btn("⬅️ Назад", "ax:home")]]))
    await cb.answer()


@admin_router.callback_query(F.data == "ax:set:welcome")
async def ax_set_welcome(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(SetFSM.welcome)
    cur = C.welcome_template()
    await cb.message.answer("👋 <b>Приветствие</b>\n\nОтправьте новый текст. Можно HTML (<code>&lt;b&gt;</code>, <code>&lt;i&gt;</code>, "
                            "<code>&lt;a href=\"...\"&gt;</code>), переносы строк и переменную <code>{name}</code> — имя пользователя.\n"
                            "«-» — вернуть стандартное приветствие. /cancel — отмена."
                            + (f"\n\nСейчас:\n<pre>{esc(cur)}</pre>" if cur else ""))
    await cb.answer()


@admin_router.message(SetFSM.welcome, F.text, ~F.text.startswith("/"))
async def ax_set_welcome_in(message: Message, state: FSMContext):
    raw = message.html_text if getattr(message, "html_text", None) else message.text
    if message.text.strip() == "-":
        C.del_setting("welcome_text")
        C.audit(message.from_user.id, "welcome_reset")
        await state.clear()
        await message.answer("✅ Возвращено стандартное приветствие.", reply_markup=kb([[btn("⚙️ Настройки", "ax:set")]]))
        return
    if len(raw) > 3500:
        await message.answer("Слишком длинно (максимум ~3500 символов).")
        return
    try:                                                    # проверка: Telegram должен принять HTML
        await message.answer(C.render_welcome(raw, message.from_user.first_name or "друг"))
    except TelegramBadRequest as e:
        await message.answer(f"❌ Telegram не принял разметку: {esc(str(e))[:200]}\nИсправьте HTML и отправьте снова.")
        return
    C.set_setting("welcome_text", raw, message.from_user.id)
    C.audit(message.from_user.id, "welcome_set")
    await state.clear()
    await message.answer("✅ Приветствие сохранено (выше — как оно выглядит).", reply_markup=kb([[btn("⚙️ Настройки", "ax:set")]]))


@admin_router.callback_query(F.data == "ax:set:training")
async def ax_set_training(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(SetFSM.training)
    await cb.message.answer("📚 Отправьте ссылку на чат с обучением (https://t.me/...). «-» — убрать кнопку. /cancel — отмена.\n\n"
                            "⚠️ Это должен быть отдельный чат для обучения, не тот, куда публикуются заявки.")
    await cb.answer()


@admin_router.message(SetFSM.training, F.text, ~F.text.startswith("/"))
async def ax_set_training_in(message: Message, state: FSMContext):
    t = message.text.strip()
    if t == "-":
        C.set_setting("training_url", "", message.from_user.id)
    elif re.match(r"^https?://\S+$", t):
        C.set_setting("training_url", t, message.from_user.id)
    else:
        await message.answer("Нужна ссылка, начинающаяся с https://")
        return
    C.audit(message.from_user.id, "training_url_set", t[:100])
    await state.clear()
    await message.answer("✅ Сохранено.", reply_markup=kb([[btn("⚙️ Настройки", "ax:set")]]))


@admin_router.callback_query(F.data == "ax:set:btn")
async def ax_set_btn(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(SetFSM.btn)
    await cb.message.answer("🔘 Отправьте новый текст кнопки обучения (до 30 символов, можно с эмодзи). /cancel — отмена.")
    await cb.answer()


@admin_router.message(SetFSM.btn, F.text, ~F.text.startswith("/"))
async def ax_set_btn_in(message: Message, state: FSMContext):
    t = message.text.strip()
    if not 1 <= len(t) <= 30:
        await message.answer("От 1 до 30 символов.")
        return
    C.set_setting("training_btn", t, message.from_user.id)
    C.audit(message.from_user.id, "training_btn_set", t)
    await state.clear()
    await message.answer("✅ Сохранено.", reply_markup=kb([[btn("⚙️ Настройки", "ax:set")]]))


@admin_router.callback_query(F.data == "ax:set:group")
async def ax_set_group(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(SetFSM.group)
    await cb.message.answer("📤 Отправьте числовой <b>chat_id</b> закрытого чата для публикации одобренных заявок "
                            "(например, <code>-1001234567890</code>). Пригласительная ссылка (t.me/+...) не подходит — это не ID. "
                            "Бот должен быть добавлен в группу и иметь право писать. «-» — сбросить на значение из .env. /cancel — отмена.")
    await cb.answer()


@admin_router.message(SetFSM.group, F.text, ~F.text.startswith("/"))
async def ax_set_group_in(message: Message, state: FSMContext):
    t = message.text.strip()
    if t == "-":
        C.del_setting("applications_group_id")
        C.audit(message.from_user.id, "applications_group_reset")
        await state.clear()
        await message.answer("✅ Сброшено: используется APPLICATIONS_GROUP_ID из .env.", reply_markup=kb([[btn("⚙️ Настройки", "ax:set")]]))
        return
    ok, val = C.parse_group_id(t)
    if not ok:
        await message.answer(f"❌ {val}")
        return
    C.set_setting("applications_group_id", str(val), message.from_user.id)
    C.audit(message.from_user.id, "applications_group_set", str(val))
    await state.clear()
    try:
        chat = await message.bot.get_chat(val)
        note = f"✅ Чат найден: «{esc(getattr(chat, 'title', '') or val)}»."
    except TelegramAPIError as e:
        note = f"⚠️ Сохранено, но бот не смог получить доступ к чату ({esc(str(e))[:120]}). Проверьте, что бот добавлен в группу."
    await message.answer(f"✅ ID сохранён: <code>{val}</code>\n{note}", reply_markup=kb([[btn("⚙️ Настройки", "ax:set")]]))


# ======================= +6 USD ЗА НОВУЮ МОДЕЛЬ (хук для сценария «Разослать модель») =======================
async def pay_model_bonus(bot: Bot, user_id: int, alert_id: int, admin_id: int) -> str:
    """Вызывается ТОЛЬКО после явного подтверждения отправки админом. Событие уникально по alert_id."""
    res = C.credit_model_bonus(user_id, alert_id, admin_id)
    if not res["ok"]:
        return f"⚠️ Начисление не выполнено ({res.get('error')})."
    if res.get("duplicate"):
        return "ℹ️ Вознаграждение за это событие уже было начислено."
    await notify_tx(bot, res["tx_id"])
    return f"💵 Начислено {C.fmt_usd(res['amount'], True)} USD · баланс {C.fmt_usd(res['balance'])} USD."


# ======================= СБОРКА =======================
def setup(dp=None):
    """Регистрирует хуки в teams.py. Вызывать один раз в main() после setup_teams()."""
    T.HOOKS.update({
        "start": on_start, "decision": on_decision,
        "profile_top": profile_top_lines, "profile_bottom": profile_bottom_lines, "profile_rows": profile_rows,
        "user_card": user_card_extra, "model_bonus": pay_model_bonus,
        "bonus_label": lambda: f"{C.usd_short(C.MODEL_BONUS_CENTS)} USD", "admin_rows": admin_rows, "admin_pending": admin_pending_lines,
    })



# =====================================================================================
# ДОПОЛНЕНИЕ: заработок в профиле, история выводов, управление статистикой и выплатами (админ)
# =====================================================================================
WH_PAGE = 5


def _tabs(prefix_fn, cur_scope, cur_period):
    sc = [btn(("• " if k == cur_scope else "") + t, prefix_fn(k, cur_period)) for k, t in C.FIN_SCOPES.items()]
    pr = [btn(("• " if k == cur_period else "") + t, prefix_fn(cur_scope, k)) for k, t in C.FIN_PERIODS.items()]
    return [sc, pr]


def fd_text(uid: int, scope: str, period: str, admin_view: bool = False) -> str:
    b = C.fin_breakdown(uid, scope, period)
    st = b["stat"]
    L = [f"💵 <b>Заработок · {C.FIN_SCOPES[scope]} · {C.FIN_PERIODS[period]}</b>", "",
         f"Итого: <b>{C.fmt_usd(st['final'])} USD</b>"]
    if scope == "team" and not st["has_team"]:
        L += ["", "Команды пока нет — показатель появится, когда вы вступите в команду или создадите её."]
    adj = st["adj"]
    if adj:
        if admin_view:
            how = "заменено на" if adj["mode"] == "set" else "добавлено"
            L += ["", f"✏️ Ручная корректировка админа: {how} <b>{C.fmt_usd(adj['value_cents'], adj['mode'] == 'add')} USD</b>",
                  f"Причина: {esc(adj['reason'])} · {C.fmt_dt(adj['set_at'])} · админ <code>{adj['set_by']}</code>",
                  f"Автоматический расчёт: {C.fmt_usd(st['auto'])} USD"]
        else:
            L += ["", f"ℹ️ По операциям: {C.fmt_usd(st['auto'])} USD · показатель скорректирован администратором."]
    L += ["", "<b>Из чего сложилась сумма</b>"]
    if b["by_kind"]:
        L += [f"• {esc(C.KIND_TITLES.get(k, k))}: <b>{C.fmt_usd(v)}</b> · {n} шт." for k, v, n in b["by_kind"]]
    else:
        L.append("• подтверждённых начислений за период нет")
    if scope == "team" and b["by_member"]:
        L += ["", "<b>Кто принёс доход</b>"]
        for m in b["by_member"][:15]:
            nm = f"@{m['username']}" if m["username"] else (m["first_name"] or f"ID {m['user_id']}")
            L.append(f"• {esc(nm)}{' (вы)' if m['user_id'] == uid else ''}: <b>{C.fmt_usd(m['s'])}</b> · {m['n']} шт.")
    L += ["", "<i>Учитываются только подтверждённые начисления. Резервы и возвраты вывода не считаются доходом.</i>"]
    return "\n".join(L)


@router.callback_query(F.data.regexp(r"^ag:fd:(personal|team):(week|month|all)$"))
async def ag_fd(cb: CallbackQuery):
    _, _, scope, period = cb.data.split(":")
    rows = _tabs(lambda sc, pr: f"ag:fd:{sc}:{pr}", scope, period) + [[btn("⬅️ Баланс", "ag:bal")]]
    await show(cb, fd_text(cb.from_user.id, scope, period)[:4000], kb(rows))
    await cb.answer()


@router.callback_query(F.data.regexp(r"^ag:wdh:\d+$"))
async def ag_wdh(cb: CallbackQuery):
    page = int(cb.data.split(":")[2])
    f = {"user_id": cb.from_user.id}
    ws = C.search_withdrawals(f, WH_PAGE + 1, page * WH_PAGE)
    sm = C.wd_summary(f)
    L = ["🧾 <b>История выводов</b>", f"Выплачено: <b>{C.fmt_usd(sm['paid_sum'])} USDT</b> · заявок: {sm['total']}", ""]
    L += ["\n\n".join(C.wd_entry_text(w) for w in ws[:WH_PAGE])] if ws else ["Выводов пока не было."]
    nav = []
    if page > 0:
        nav.append(btn("⬅️", f"ag:wdh:{page - 1}"))
    if len(ws) > WH_PAGE:
        nav.append(btn("➡️", f"ag:wdh:{page + 1}"))
    rows = ([nav] if nav else []) + [[btn("💸 Вывести средства", "ag:wd"), btn("⬅️ Баланс", "ag:bal")]]
    await show(cb, "\n".join(L)[:4000], kb(rows))
    await cb.answer()


# ---------------- АДМИН: статистика пользователя ----------------
def fs_text(uid: int, scope: str, period: str) -> str:
    u = T.get_user(uid)
    st = C.fin_stat(uid, scope, period)
    adj = st["adj"]
    L = [f"💵 <b>Статистика · {esc(C.display_name(u))}</b> · ID <code>{uid}</code>", "",
         f"Показатель: <b>{C.FIN_SCOPES[scope]} · {C.FIN_PERIODS[period]}</b>",
         f"🤖 Автоматически: <b>{C.fmt_usd(st['auto'])} USD</b>"]
    if adj:
        how = "заменяет значение" if adj["mode"] == "set" else "добавляется к расчёту"
        L += [f"✏️ Вручную: <b>{C.fmt_usd(adj['value_cents'], adj['mode'] == 'add')} USD</b> ({how})",
              f"   Причина: {esc(adj['reason'])} · {C.fmt_dt(adj['set_at'])} · админ <code>{adj['set_by']}</code>"]
    else:
        L.append("✏️ Вручную: — (действует автоматический расчёт)")
    L.append(f"✅ Видит пользователь: <b>{C.fmt_usd(st['final'])} USD</b>")
    ov = C.fin_overview(uid)
    L += ["", "<b>Все показатели (итог / ручной)</b>"]
    for sc, sct in C.FIN_SCOPES.items():
        L.append(sct + ": " + " · ".join(
            f"{C.FIN_PERIODS[pr]} <b>{C.fmt_usd(ov[(sc, pr)]['final'])}</b>{'✏️' if ov[(sc, pr)]['adj'] else ''}" for pr in C.FIN_PERIODS))
    return "\n".join(L)


def fs_kb(uid: int, scope: str, period: str):
    base = f"{uid}:{scope}:{period}"
    rows = _tabs(lambda sc, pr: f"ax:fs:{uid}:{sc}:{pr}", scope, period)
    rows += [[btn("✏️ Изменить значение", f"ax:fsa:set:{base}"), btn("➕ Корректировка (+/−)", f"ax:fsa:add:{base}")],
             [btn("♻️ Вернуть авто-расчёт", f"ax:fsa:reset:{base}"), btn("🔍 Детали", f"ax:fsd:{base}")],
             [btn("📜 История изменений", f"ax:fsl:{uid}:0"), btn("🧾 Выплаты", f"ax:wh:u:{uid}")],
             [btn("🙍 Профиль", f"adm:u:{uid}"), btn("⬅️ Агентство", "ax:home")]]
    return kb(rows)


@admin_router.callback_query(F.data == "ax:fsfind")
async def ax_fs_find(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(FsFSM.ident)
    await cb.message.answer("Отправьте @username или Telegram ID пользователя. /cancel — отмена.")
    await cb.answer()


@admin_router.message(FsFSM.ident, F.text, ~F.text.startswith("/"))
async def ax_fs_ident(message: Message, state: FSMContext):
    u = C.find_user(message.text)
    if not u:
        await message.answer("Не нашёл (человек должен был запускать бота). Ещё раз или /cancel.")
        return
    await state.clear()
    uid = u["user_id"]
    await message.answer(fs_text(uid, "personal", "all"), reply_markup=fs_kb(uid, "personal", "all"))


@admin_router.callback_query(F.data.regexp(r"^ax:fs:\d+:(personal|team):(week|month|all)$"))
async def ax_fs(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    _, _, raw, scope, period = cb.data.split(":")
    uid = int(raw)
    if not T.get_user(uid):
        await cb.answer("Пользователь не найден.", show_alert=True)
        return
    await show(cb, fs_text(uid, scope, period)[:4000], fs_kb(uid, scope, period))
    await cb.answer()


@admin_router.callback_query(F.data.regexp(r"^ax:fsd:\d+:(personal|team):(week|month|all)$"))
async def ax_fs_details(cb: CallbackQuery):
    _, _, raw, scope, period = cb.data.split(":")
    uid = int(raw)
    await show(cb, fd_text(uid, scope, period, admin_view=True)[:4000],
               kb([[btn("⬅️ Статистика", f"ax:fs:{uid}:{scope}:{period}")]]))
    await cb.answer()


@admin_router.callback_query(F.data.regexp(r"^ax:fsl:\d+:\d+$"))
async def ax_fs_log(cb: CallbackQuery):
    _, _, raw, pg = cb.data.split(":")
    uid, page = int(raw), int(pg)
    rows_ = C.fin_adjust_log(uid, WH_PAGE + 1, page * WH_PAGE)
    L = [f"📜 <b>История изменений статистики</b> · ID <code>{uid}</code>", ""]
    acts = {"set": "заменено", "add": "корректировка", "reset": "возврат к авто"}
    for r in rows_[:WH_PAGE]:
        L.append(f"{C.fmt_dt(r['created_at'])} · {C.FIN_SCOPES[r['scope']]} · {C.FIN_PERIODS[r['period']]} · {acts.get(r['action'], r['action'])}"
                 + (f" {C.fmt_usd(r['value_cents'], r['action'] == 'add')}" if r["value_cents"] is not None else "")
                 + f"\n   было {C.fmt_usd(r['old_final_cents'])} → стало {C.fmt_usd(r['new_final_cents'])} USD · {esc(r['reason'])} · админ <code>{r['admin_id']}</code>")
    if not rows_:
        L.append("Изменений не было.")
    nav = []
    if page > 0:
        nav.append(btn("⬅️", f"ax:fsl:{uid}:{page - 1}"))
    if len(rows_) > WH_PAGE:
        nav.append(btn("➡️", f"ax:fsl:{uid}:{page + 1}"))
    await show(cb, "\n".join(L)[:4000], kb(([nav] if nav else []) + [[btn("⬅️ Статистика", f"ax:fs:{uid}:personal:all")]]))
    await cb.answer()


@admin_router.callback_query(F.data.regexp(r"^ax:fsa:(set|add|reset):\d+:(personal|team):(week|month|all)$"))
async def ax_fs_act(cb: CallbackQuery, state: FSMContext):
    _, _, mode, raw, scope, period = cb.data.split(":")
    uid = int(raw)
    if not T.get_user(uid):
        await cb.answer("Пользователь не найден.", show_alert=True)
        return
    st = C.fin_stat(uid, scope, period)
    await state.clear()
    await state.update_data(uid=uid, scope=scope, period=period, mode=mode)
    title = f"{C.FIN_SCOPES[scope]} · {C.FIN_PERIODS[period]}"
    if mode == "reset":
        if not st["adj"]:
            await cb.answer("Ручной корректировки нет — уже автоматический расчёт.", show_alert=True)
            return
        await state.set_state(FsFSM.reason)
        await cb.message.answer(f"♻️ {title}: вернуть автоматический расчёт ({C.fmt_usd(st['auto'])} USD).\nНапишите <b>причину</b>. /cancel — отмена.")
    else:
        await state.set_state(FsFSM.value)
        hint = ("Введите новое значение в USD (например, 150 или 2.50; 0 — обнулить). Оно ЗАМЕНИТ автоматический расчёт."
                if mode == "set" else
                "Введите поправку в USD: +25 или -10.50. Она прибавится к автоматическому расчёту.")
        await cb.message.answer(f"✏️ {title}\nСейчас: авто {C.fmt_usd(st['auto'])} · итог {C.fmt_usd(st['final'])} USD.\n{hint}\n/cancel — отмена.")
    await cb.answer()


@admin_router.message(FsFSM.value, F.text, ~F.text.startswith("/"))
async def ax_fs_value(message: Message, state: FSMContext):
    data = await state.get_data()
    t = message.text.strip().replace("−", "-")
    neg = t.startswith("-")
    body = t.lstrip("+-").strip()
    cents = 0 if body == "0" else C.parse_usd(body)
    if cents is None or (data["mode"] == "set" and (neg or t.startswith("+"))) or (data["mode"] == "add" and cents == 0):
        await message.answer("Не понял сумму. Пример: 150 или 2.50" + (" (для поправки — со знаком: +25 / -10)." if data["mode"] == "add" else "."))
        return
    await state.update_data(cents=-cents if neg else cents)
    await state.set_state(FsFSM.reason)
    await message.answer("Напишите <b>причину</b> изменения (обязательно, попадёт в журнал). /cancel — отмена.")


@admin_router.message(FsFSM.reason, F.text, ~F.text.startswith("/"))
async def ax_fs_reason(message: Message, state: FSMContext):
    d = await state.get_data()
    if d["mode"] == "reset":
        res = C.reset_fin_adjust(d["uid"], d["scope"], d["period"], message.text, message.from_user.id)
    else:
        res = C.set_fin_adjust(d["uid"], d["scope"], d["period"], d["mode"], d["cents"], message.text, message.from_user.id)
    await state.clear()
    if not res["ok"]:
        msg = {"no_reason": "Причина обязательна.", "nothing": "Ручной корректировки уже нет.", "bad_value": "Недопустимое значение."}
        await message.answer("❌ " + msg.get(res["error"], "Не удалось применить."))
        return
    await message.answer(f"✅ Готово: было {C.fmt_usd(res['old'])} → стало <b>{C.fmt_usd(res['new'])} USD</b>. Записано в журнал.",
                         reply_markup=fs_kb(d["uid"], d["scope"], d["period"]))


# ---------------- АДМИН: история выплат ----------------
_WH: dict = {}            # фильтры админа (в памяти процесса): {admin_id: {...}}


def _wh_desc(f: dict) -> str:
    parts = []
    if f.get("status"):
        parts.append(C.WD_STATUS_SHORT[f["status"]])
    if f.get("user_id"):
        u = T.get_user(f["user_id"])
        parts.append("скаут " + (C.display_name(u) if u else f"ID {f['user_id']}"))
    if f.get("q"):
        parts.append(f"поиск «{f['q']}»")
    if f.get("date_from"):
        parts.append("с " + f["date_from"].strftime("%d.%m.%Y"))
    if f.get("date_to"):
        parts.append("по " + f["date_to"].strftime("%d.%m.%Y"))
    if f.get("min_cents") is not None:
        parts.append(f"от {C.fmt_usd(f['min_cents'])}")
    if f.get("max_cents") is not None:
        parts.append(f"до {C.fmt_usd(f['max_cents'])}")
    return " · ".join(parts) or "без фильтров"


def wh_view(admin_id: int, page: int = 0):
    f = _WH.setdefault(admin_id, {})
    sm = C.wd_summary(f)
    ws = C.search_withdrawals(f, WH_PAGE * 2 + 1, page * WH_PAGE * 2)
    L = ["🧾 <b>История выплат</b>", f"Фильтр: <i>{esc(_wh_desc(f))}</i>", "",
         f"Всего заявок: <b>{sm['total']}</b> · выплачено: <b>{C.fmt_usd(sm['paid_sum'])} USDT</b> ({sm['paid_n']} шт.)",
         f"⏳ ожидают: <b>{sm['pend_n']}</b> ({C.fmt_usd(sm['pend_sum'])}) · ✅ одобрены: <b>{sm['appr_n']}</b> · "
         f"❌ отклонены: <b>{sm['rej_n']}</b> ({C.fmt_usd(sm['rej_sum'])})"]
    if not ws:
        L += ["", "Ничего не найдено."]
    rows = [[btn(f"#{w['id']} · {('@' + w['username']) if w['username'] else (w['first_name'] or w['user_id'])} · "
                 f"{C.usd_short(w['amount_cents'])} · {C.WD_STATUS_SHORT[w['status']]} · {C.fmt_date(w['created_at'])}"[:62],
                 f"ax:wd:c:{w['id']}")] for w in ws[:WH_PAGE * 2]]
    nav = []
    if page > 0:
        nav.append(btn("⬅️", f"ax:wh:p:{page - 1}"))
    if len(ws) > WH_PAGE * 2:
        nav.append(btn("➡️", f"ax:wh:p:{page + 1}"))
    if nav:
        rows.append(nav)
    cur = f.get("status")
    rows.append([btn(("• " if cur == s else "") + t, f"ax:wh:s:{s or 'all'}")
                 for s, t in ((None, "Все"), ("pending", "⏳"), ("approved", "✅"), ("paid", "💸"), ("rejected", "❌"))])
    rows.append([btn("🔎 Поиск / фильтр", "ax:wh:q"), btn("🧹 Сбросить", "ax:wh:clr")])
    rows.append([btn("📥 Выгрузка в Excel", "ax:wh:xl"), btn("⬅️ Агентство", "ax:home")])
    return "\n".join(L)[:4000], kb(rows)


@admin_router.callback_query(F.data == "ax:wh")
async def ax_wh(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    text, markup = wh_view(cb.from_user.id)
    await show(cb, text, markup)
    await cb.answer()


@admin_router.callback_query(F.data.regexp(r"^ax:wh:u:\d+$"))
async def ax_wh_user(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    _WH[cb.from_user.id] = {"user_id": int(cb.data.split(":")[3])}
    text, markup = wh_view(cb.from_user.id)
    await show(cb, text, markup)
    await cb.answer()


@admin_router.callback_query(F.data.regexp(r"^ax:wh:p:\d+$"))
async def ax_wh_page(cb: CallbackQuery):
    text, markup = wh_view(cb.from_user.id, int(cb.data.split(":")[3]))
    await show(cb, text, markup)
    await cb.answer()


@admin_router.callback_query(F.data.regexp(r"^ax:wh:s:(all|pending|approved|paid|rejected)$"))
async def ax_wh_status(cb: CallbackQuery):
    st = cb.data.split(":")[3]
    f = _WH.setdefault(cb.from_user.id, {})
    if st == "all":
        f.pop("status", None)
    else:
        f["status"] = st
    text, markup = wh_view(cb.from_user.id)
    await show(cb, text, markup)
    await cb.answer()


@admin_router.callback_query(F.data == "ax:wh:clr")
async def ax_wh_clear(cb: CallbackQuery):
    _WH[cb.from_user.id] = {}
    text, markup = wh_view(cb.from_user.id)
    await show(cb, text, markup)
    await cb.answer("Фильтры сброшены")


@admin_router.callback_query(F.data == "ax:wh:q")
async def ax_wh_q(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(WhFSM.query)
    await cb.message.answer("🔎 Отправьте поиск одной строкой, например:\n<code>@username с 01.11.2026 по 30.11.2026 &gt;100 &lt;500</code>\n"
                            "• @username (или имя, ID, часть адреса/TXID)\n• с/по — даты (МСК)\n• &gt;сумма / &lt;сумма — диапазон в USDT\n"
                            "Статус выбирается кнопками под списком. /cancel — отмена.")
    await cb.answer()


@admin_router.message(WhFSM.query, F.text, ~F.text.startswith("/"))
async def ax_wh_query(message: Message, state: FSMContext):
    f = C.parse_wh_query(message.text)
    if f is None:
        await message.answer("Не разобрал даты или суммы. Формат: @username с 01.11.2026 по 30.11.2026 >100 <500. Ещё раз или /cancel.")
        return
    keep = {k: v for k, v in _WH.get(message.from_user.id, {}).items() if k in ("status", "user_id")}
    _WH[message.from_user.id] = {**keep, **f}
    await state.clear()
    text, markup = wh_view(message.from_user.id)
    await message.answer(text, reply_markup=markup)


@admin_router.callback_query(F.data == "ax:wh:xl")
async def ax_wh_export(cb: CallbackQuery):
    from aiogram.types import BufferedInputFile
    f = _WH.get(cb.from_user.id, {})
    data, name, _mime = C.export_withdrawals(f)
    C.audit(cb.from_user.id, "withdraw_export", name, _wh_desc(f)[:120])
    await cb.message.answer_document(BufferedInputFile(data, filename=name), caption=f"🧾 История выплат · {_wh_desc(f)}")
    await cb.answer("Файл отправлен")


# ---- ручная смена статуса выплаты (с обязательной причиной) ----
@admin_router.callback_query(F.data.regexp(r"^ax:wd:st:\d+$"))
async def ax_wd_status_pick(cb: CallbackQuery):
    wid = int(cb.data.split(":")[3])
    w = C.get_withdrawal(wid)
    if not w:
        await cb.answer("Заявка не найдена.", show_alert=True)
        return
    opts = C.WD_MANUAL.get(w["status"], ())
    if not opts:
        await cb.answer("У отклонённой заявки статус менять нельзя — создайте новую.", show_alert=True)
        return
    rows = [[btn(f"→ {C.WD_STATUS_SHORT[o]}" + (" (вернёт резерв)" if o == "rejected" else ""), f"ax:wd:sn:{wid}:{o}")] for o in opts]
    rows.append([btn("⬅️ К заявке", f"ax:wd:c:{wid}")])
    await show(cb, f"✏️ <b>Заявка #{wid}</b> · сейчас: {C.WD_STATUS_SHORT[w['status']]}\nВыберите новый статус. Причина обязательна и попадёт в журнал.\n"
                   "Отклонение возвращает резерв на баланс — ровно один раз.", kb(rows))
    await cb.answer()


@admin_router.callback_query(F.data.regexp(r"^ax:wd:sn:\d+:(pending|approved|paid|rejected)$"))
async def ax_wd_status_ask(cb: CallbackQuery, state: FSMContext):
    _, _, _, raw, new = cb.data.split(":")
    wid = int(raw)
    w = C.get_withdrawal(wid)
    if not w or new not in C.WD_MANUAL.get(w["status"], ()):
        await cb.answer("Переход недоступен (статус уже изменён).", show_alert=True)
        return
    await state.clear()
    await state.update_data(wid=wid, new=new)
    if new == "approved" and not w["txid"]:
        await state.set_state(WhFSM.txid)
        await cb.message.answer(f"Заявка #{wid}: отправьте <b>TXID</b> (64 hex-символа). /cancel — отмена.")
    else:
        await state.set_state(WhFSM.reason)
        await cb.message.answer(f"Заявка #{wid}: {C.WD_STATUS_SHORT[w['status']]} → <b>{C.WD_STATUS_SHORT[new]}</b>.\nНапишите причину. /cancel — отмена.")
    await cb.answer()


@admin_router.message(WhFSM.txid, F.text, ~F.text.startswith("/"))
async def ax_wh_txid(message: Message, state: FSMContext):
    if not C.valid_txid(message.text):
        await message.answer("TXID сети TRON — 64 шестнадцатеричных символа. Ещё раз или /cancel.")
        return
    await state.update_data(txid=message.text.strip())
    await state.set_state(WhFSM.reason)
    await message.answer("Теперь напишите причину изменения статуса (обязательно).")


@admin_router.message(WhFSM.reason, F.text, ~F.text.startswith("/"))
async def ax_wh_reason(message: Message, state: FSMContext):
    d = await state.get_data()
    res = C.admin_set_withdrawal_status(d["wid"], d["new"], message.from_user.id, message.text, d.get("txid"))
    await state.clear()
    if not res["ok"]:
        msg = {"no_reason": "Причина обязательна.", "wrong_status": "Статус уже изменился — ничего не сделано.",
               "bad_txid": "Нужен корректный TXID.", "not_found": "Заявка не найдена."}
        await message.answer("❌ " + msg.get(res["error"], "Не удалось изменить статус."))
        return
    w = C.get_withdrawal(d["wid"])
    note = f"ℹ️ Статус вашей заявки на вывод #{w['id']} изменён: <b>{C.WD_STATUS_SHORT[res['new']]}</b>."
    if res["new"] == "rejected":
        note += f"\nСумма {C.fmt_usd(w['amount_cents'])} USD возвращена на ваш баланс."
    elif res["new"] in ("approved", "paid") and w["txid"]:
        note += f"\n🔗 TXID: <code>{esc(w['txid'])}</code>"
    await send_user(message.bot, w["user_id"], note)
    tx = res.get("tx")
    if tx and tx.get("ok") and not tx.get("duplicate"):
        C.claim_notify(tx["tx_id"])
    await message.answer(f"✅ Статус заявки #{w['id']}: {C.WD_STATUS_SHORT[res['old']]} → {C.WD_STATUS_SHORT[res['new']]}. Записано в журнал.",
                         reply_markup=wd_kb(w))
