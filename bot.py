import asyncio, os, sqlite3, secrets, string, html
from datetime import datetime
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardMarkup, ReplyKeyboardRemove, KeyboardButton, CopyTextButton, WebAppInfo
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiohttp import web, ClientSession, ClientTimeout
from miniapp_api import create_app

load_dotenv()
TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNERS = {int(x) for x in os.getenv("OWNER_IDS", "6780071717").split(",") if x.strip()}
DB = sqlite3.connect(os.getenv("DB_PATH", "shadowcheat.sqlite3"))
DB.row_factory = sqlite3.Row
FX = 85
DEFAULT = {1: 50, 7: 200, 14: 350, 30: 500, 60: 900}

def init():
    DB.executescript("""
    CREATE TABLE IF NOT EXISTS soft_status(product TEXT PRIMARY KEY, status TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS oxide_stock(id INTEGER PRIMARY KEY AUTOINCREMENT, days INTEGER NOT NULL, key TEXT UNIQUE NOT NULL, added_by INTEGER);
    
    CREATE TABLE IF NOT EXISTS users(uid INTEGER PRIMARY KEY, username TEXT, first_name TEXT, access INTEGER DEFAULT 0, role TEXT DEFAULT 'user', rights TEXT DEFAULT '', balance REAL DEFAULT 0, currency TEXT DEFAULT 'USD');
    CREATE TABLE IF NOT EXISTS prices(days INTEGER PRIMARY KEY, rub REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS oxide_prices(days INTEGER PRIMARY KEY, rub REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS stock(id INTEGER PRIMARY KEY AUTOINCREMENT, days INTEGER, key TEXT UNIQUE, added_by INTEGER);
    CREATE TABLE IF NOT EXISTS promos(code TEXT PRIMARY KEY, kind TEXT, amount REAL, uses INTEGER);
    CREATE TABLE IF NOT EXISTS promo_used(code TEXT, uid INTEGER, PRIMARY KEY(code,uid));
    CREATE TABLE IF NOT EXISTS discounts(uid INTEGER PRIMARY KEY, code TEXT, percent REAL);
    CREATE TABLE IF NOT EXISTS purchases(id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER, days INTEGER, qty INTEGER, total REAL, created TEXT);
    CREATE TABLE IF NOT EXISTS issued(id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER, keys TEXT);
    """)
    columns={r["name"] for r in DB.execute("PRAGMA table_info(users)")}
    if "first_name" not in columns: DB.execute("ALTER TABLE users ADD COLUMN first_name TEXT")
    for d,p in DEFAULT.items(): DB.execute("INSERT OR IGNORE INTO prices VALUES(?,?)",(d,p))
    for d,p in {1:50,7:300,30:600}.items(): DB.execute("INSERT OR IGNORE INTO oxide_prices VALUES(?,?)",(d,p))
    DB.execute("UPDATE users SET currency='USD' WHERE currency='RUB'")
    for uid in OWNERS:
        DB.execute("INSERT INTO users(uid,access,role,rights) VALUES(?,1,'owner','all') ON CONFLICT(uid) DO UPDATE SET access=1,role='owner',rights='all'",(uid,))
    DB.commit()

def get_user(uid, username=None, first_name=None):
    u=DB.execute("SELECT * FROM users WHERE uid=?",(uid,)).fetchone()
    if not u:
        DB.execute("INSERT INTO users(uid,username,first_name) VALUES(?,?,?)",(uid,username,first_name))
    else:
        DB.execute(
            "UPDATE users SET username=COALESCE(?,username), first_name=COALESCE(?,first_name) WHERE uid=?",
            (username,first_name,uid)
        )
    DB.commit()
    return DB.execute("SELECT * FROM users WHERE uid=?",(uid,)).fetchone()

def allowed(uid, right):
    u=get_user(uid)
    return u["role"]=="owner" or (u["role"]=="admin" and ("all" in u["rights"].split(",") or right in u["rights"].split(",")))

def fmt(rub, cur): return f"{rub:.2f} ₽" if cur=="RUB" else f"${rub/FX:.2f}"
def kb(rows, columns=1):
    buttons=[InlineKeyboardButton(text=t,callback_data=d) for t,d in rows]
    return InlineKeyboardMarkup(inline_keyboard=[buttons[i:i+columns] for i in range(0,len(buttons),columns)])
def menu(uid):
    rows=[("🛍️ Категории","cats"),("👤 Профиль","profile"),("⚙️ Настройки","settings")]
    if get_user(uid)["role"] in ("admin","owner"): rows.append(("🛠️ Админ-панель","admin"))
    buttons=[InlineKeyboardButton(text=t,callback_data=d) for t,d in rows]
    return InlineKeyboardMarkup(inline_keyboard=[[b] for b in buttons])
def bottom_menu(uid):
    rows=[[KeyboardButton(text="🌐 Веб-приложение")],
          [KeyboardButton(text="🔄 Сброс устройства")],
          [KeyboardButton(text="🛍️ Категории"),KeyboardButton(text="👤 Профиль")],
          [KeyboardButton(text="⚙️ Настройки")]]
    if get_user(uid)["role"] in ("admin","owner"): rows.append([KeyboardButton(text="🛠️ Админ-панель")])
    return ReplyKeyboardMarkup(keyboard=rows,resize_keyboard=True,is_persistent=True)
def admin_kb():
    return kb([("📣 Рассылка","a:broadcast"),("💸 Цены","a:price"),("🔐 Доступ","a:access"),("💰 Баланс","a:balance"),("🎟️ Промокоды","a:promo"),("📦 Склад ключей","a:stock"),("📡 Статус софтов","a:softstatus"),("👑 Администраторы","a:admin"),("🧩 Права","a:rights"),("📊 Статистика","stats"),("👥 Пользователи","users:0"),("🏠 Главное меню","menu")],columns=2)
def resolve_user(identifier):
    value=(identifier or "").strip()
    if value.startswith("@"): value=value[1:]
    value=value.strip()
    if not value: return None
    if value.isdigit():
        return DB.execute("SELECT * FROM users WHERE uid=?",(int(value),)).fetchone()
    # Usernames are case-insensitive; tolerate legacy rows stored with an @ prefix/spaces.
    return DB.execute(
        "SELECT * FROM users WHERE lower(trim(username))=lower(?) "
        "OR lower(trim(username))=lower(?) "
        "OR lower(ltrim(trim(username),'@'))=lower(?) LIMIT 1",
        (value,"@"+value,value)
    ).fetchone()
async def notify_owners(bot, text, reply_markup=None):
    for owner_id in OWNERS:
        try: await bot.send_message(owner_id,text,reply_markup=reply_markup)
        except Exception: pass

class S(StatesGroup):
    hwid_key=State(); qty=State(); custom_qty=State(); promo=State(); broadcast=State(); price=State(); access=State(); balance=State(); createpromo=State(); stock=State(); admin=State(); rights=State()

async def main():
    if not TOKEN: raise RuntimeError("Заполните BOT_TOKEN в .env")
    init()
    bot=Bot(TOKEN,default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp=Dispatcher()

    @dp.message(CommandStart())
    async def start(m:Message):
        existing=DB.execute("SELECT uid FROM users WHERE uid=?",(m.from_user.id,)).fetchone()
        u=get_user(m.from_user.id,m.from_user.username,m.from_user.first_name)
        notice=("🆕 <b>Новый пользователь запустил ShadowCheat</b>" if not existing else "👋 <b>Пользователь открыл ShadowCheat</b>")
        notice += f"\n👤 @{m.from_user.username or 'без username'}\n🆔 <code>{m.from_user.id}</code>\n🔐 Доступ: {'есть' if u['access'] else 'не выдан'}"
        owner_markup=None
        if not u["access"]:
            owner_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="✅ Выдать доступ",callback_data=f"ownergrant:{m.from_user.id}")
            ]])
        await notify_owners(bot,notice,owner_markup)
        if not u["access"]:
            await m.answer("⛔ <b>Доступ пока не открыт</b>\n\nОжидайте, пока владелец панели выдаст вам разрешение.")
        else:
            await m.answer("♻️ Обновляю меню…",reply_markup=ReplyKeyboardRemove())
            await m.answer("✨ <b>Добро пожаловать в ShadowCheat!</b>\n\nНажмите «🌐 Веб-приложение» под строкой ввода, затем кнопку «🛍️ Открыть магазин». Остальные разделы доступны на клавиатуре ниже.",
                           reply_markup=bottom_menu(m.from_user.id))


    MODKEY_API_KEY=os.getenv("MODKEY_API_KEY","").strip()
    MODKEY_SOFT_ID=os.getenv("MODKEY_SOFT_ID","24").strip()

    async def modkey_action(method, key):
        if not MODKEY_API_KEY:
            return None, "Владелец ещё не настроил MODKEY_API_KEY в Bothost."
        try:
            soft_id=int(MODKEY_SOFT_ID)
        except ValueError:
            return None, "Неверный MODKEY_SOFT_ID в настройках Bothost."
        payload={"api_key":MODKEY_API_KEY,"method":method,"soft_id":soft_id,"key":key}
        timeout=ClientTimeout(total=20)
        async with ClientSession(timeout=timeout) as session:
            async with session.post("https://mod.wtf/api/v2/action",json=payload) as resp:
                try: data=await resp.json(content_type=None)
                except Exception: data={"error":(await resp.text())[:300]}
                if resp.status != 200 or (isinstance(data,dict) and data.get("error")):
                    err=data.get("error","HTTP "+str(resp.status)) if isinstance(data,dict) else "HTTP "+str(resp.status)
                    return None, str(err)
                return data, None

    def key_info_text(data, key):
        # ModKey get-key response: {"ok": true, "data": {...}}
        obj = data.get("data", data.get("key", data)) if isinstance(data, dict) else {}
        if isinstance(obj, list):
            obj = obj[0] if obj else {}
        if not isinstance(obj, dict):
            obj = {}

        def value(name, default="не указано"):
            v = obj.get(name)
            return default if v is None or v == "" else v

        game_names = {"standoff2": "Standoff 2"}
        game = value("game")
        game = game_names.get(str(game).lower(), str(game)) if game != "не указано" else game

        duration = value("duration")
        duration = f"{duration} дн." if duration != "не указано" else duration
        expiry = value("expired_date")
        devices = obj.get("devices")
        if isinstance(devices, list):
            if devices:
                device_lines = []
                for i, device in enumerate(devices, 1):
                    if isinstance(device, dict):
                        label = device.get("name") or device.get("device") or device.get("hwid") or device.get("id") or str(device)
                    else:
                        label = str(device)
                    device_lines.append(f"{i}. {html.escape(str(label))}")
                devices_text = "\n".join(device_lines)
            else:
                devices_text = "Нет привязанных устройств"
        else:
            devices_text = html.escape(str(value("devices")))

        status = value("status")
        active = value("active")
        status_labels = {"1": "Активен", "0": "Неактивен", "2": "Заблокирован"}
        status_text = status_labels.get(str(status), str(status))
        if str(active) == "0":
            status_text += " (выключен)"
        elif str(active) == "1" and status_text == "не указано":
            status_text = "Активен"

        resets_used = value("hwid_resets_used")
        reset_limit = value("hwid_reset_limit")
        resets_text = f"{resets_used} из {reset_limit}" if reset_limit != "не указано" else str(resets_used)
        max_devices = value("max_devices")
        unlimited = obj.get("unlimited_devices") is True
        device_limit = "Без ограничений" if unlimited else str(max_devices)

        return ("🔑 <b>Информация о ключе</b>\n\n"
                f"Ключ: <code>{html.escape(key)}</code>\n"
                f"Тип ключа: {html.escape(str(value('key_type')))}\n"
                f"Статус: <b>{html.escape(status_text)}</b>\n"
                f"Срок действия: {html.escape(str(duration))}\n"
                f"Дата окончания: {html.escape(str(expiry))}\n"
                f"Устройства: {html.escape(str(value('devices_used', 0)))}/{html.escape(device_limit)}\n"
                f"Привязанные устройства:\n{devices_text}\n"
                f"Сбросов HWID: {html.escape(resets_text)}\n"
                f"Создан: {html.escape(str(value('created_at')))}\n"
                f"Регистратор: {html.escape(str(value('registrator')))}")

    @dp.message(F.text=="🔄 Сброс устройства")
    async def begin_hwid_reset(m:Message,state:FSMContext):
        u=get_user(m.from_user.id,m.from_user.username,m.from_user.first_name)
        if not u["access"]: return await m.answer("⛔ Доступ не выдан.")
        await state.set_state(S.hwid_key)
        await m.answer("🔑 Введите ключ одной строкой:",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад",callback_data="hwid:cancel")]]))

    @dp.message(S.hwid_key)
    async def lookup_hwid_key(m:Message,state:FSMContext):
        key=(m.text or "").strip()
        if not key or len(key)>200 or any(ch.isspace() for ch in key):
            return await m.answer("Некорректный формат ключа. Отправьте ключ одной строкой.",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад",callback_data="hwid:cancel")]]))
        u=get_user(m.from_user.id,m.from_user.username,m.from_user.first_name)
        if not u["access"]:
            await state.clear()
            return await m.answer("⛔ Доступ не выдан.")
        data,error=await modkey_action("get-key",key)
        if error:
            await state.clear()
            return await m.answer("Не удалось проверить ключ в ModKey: "+html.escape(error),reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад",callback_data="hwid:cancel")]]))
        # Сохраняем ключ в FSM: Telegram возвращает текст сообщения без HTML-тегов,
        # поэтому извлекать ключ регулярным выражением из c.message.text нельзя.
        await state.update_data(hwid_key_value=key)
        await m.answer(key_info_text(data,key),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔄 Сбросить устройство",callback_data="hwid:confirm")],
                [InlineKeyboardButton(text="⬅️ Назад",callback_data="hwid:cancel")]
            ]))

    @dp.callback_query(F.data=="hwid:cancel")
    async def cancel_hwid_reset(c:CallbackQuery,state:FSMContext):
        await state.clear()
        await c.message.edit_text("🏠 Возврат в главное меню.")
        await c.message.answer("Выберите раздел 👇",reply_markup=bottom_menu(c.from_user.id))
        await c.answer()

    @dp.callback_query(F.data=="hwid:confirm")
    async def confirm_hwid_reset(c:CallbackQuery,state:FSMContext):
        u=get_user(c.from_user.id,c.from_user.username,c.from_user.first_name)
        if not u["access"]:
            return await c.answer("Доступ не выдан.",show_alert=True)
        saved=await state.get_data()
        key=saved.get("hwid_key_value")
        if not key:
            return await c.answer("Ключ не найден в сессии. Введите его заново.",show_alert=True)
        await state.clear()
        await c.answer("Выполняю сброс…")
        data,error=await modkey_action("reset-key-hwid",key)
        if error:
            await c.message.edit_text("❌ Сброс не выполнен: "+html.escape(error))
        else:
            await c.message.edit_text("✅ <b>Устройства сброшены.</b> Теперь ключ можно использовать на новом устройстве.")

    @dp.callback_query(F.data.startswith("ownergrant:"))
    async def owner_grant(c:CallbackQuery):
        if c.from_user.id not in OWNERS: return await c.answer("Только владелец может выдавать доступ.",show_alert=True)
        uid=int(c.data.split(":")[1])
        if not DB.execute("SELECT uid FROM users WHERE uid=?",(uid,)).fetchone(): return await c.answer("Пользователь не найден.",show_alert=True)
        DB.execute("UPDATE users SET access=1 WHERE uid=?",(uid,)); DB.commit()
        try: await bot.send_message(uid,"🎉 <b>Вам открыт доступ к ShadowCheat!</b>",reply_markup=bottom_menu(uid))
        except Exception: pass
        await c.message.edit_reply_markup(reply_markup=None)
        await c.answer("Доступ выдан.")

    @dp.message(F.text=="🌐 Веб-приложение")
    async def show_webapp_button(m:Message):
        if not get_user(m.from_user.id,m.from_user.username,m.from_user.first_name)["access"]:
            return await m.answer("⛔ Доступ не выдан.")
        await m.answer("🌐 <b>Веб-приложение ShadowCheat</b>\nНажмите кнопку ниже, чтобы открыть магазин.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🛍️ Открыть магазин",web_app=WebAppInfo(url="https://shadowcheatcs.github.io/ShadowCheat-Reseller-Panel/"))
            ]]))

    @dp.message(F.text.in_({"🛍️ Категории","👤 Профиль","⚙️ Настройки","🛠️ Админ-панель"}))
    async def bottom_navigation(m:Message):
        if not get_user(m.from_user.id,m.from_user.username,m.from_user.first_name)["access"]:
            return await m.answer("⛔ Доступ не выдан.")
        routes={"🛍️ Категории":"cats","👤 Профиль":"profile","⚙️ Настройки":"settings","🛠️ Админ-панель":"admin"}
        action=routes[m.text]
        if action=="admin" and get_user(m.from_user.id,m.from_user.username,m.from_user.first_name)["role"] not in ("admin","owner"):
            return await m.answer("⛔ Нет доступа к админ-панели.")
        if action=="cats": await m.answer("🛍️ <b>Категории</b>",reply_markup=kb([("🔥 CounterFlame","product"),("🌿 Oxide Android","category:oxide_android"),]))
        elif action=="profile":
            u=get_user(m.from_user.id,m.from_user.username,m.from_user.first_name)
            await m.answer(f"👤 <b>Твой профиль</b>\n\n🪪 @{u['username'] or 'не указан'}\n🆔 <code>{u['uid']}</code>\n💰 Баланс: <b>{fmt(u['balance'],u['currency'])}</b>",
                           reply_markup=kb([("🔑 API-токен","profile_api"),("🎟️ Ввести промокод","enterpromo")]))
        elif action=="settings":
            u=get_user(m.from_user.id)
            await m.answer(f"⚙️ <b>Настройки</b>\nВалюта: {u['currency']}\nКурс: 1$ = 85₽",
                           reply_markup=kb([("₽ RUB","cur:RUB"),("$ USD","cur:USD")]))
        else: await m.answer("🛠️ <b>Админ-панель</b>",reply_markup=admin_kb())

    @dp.callback_query(F.data=="menu")
    async def go_menu(c:CallbackQuery):
        if not get_user(c.from_user.id,c.from_user.username,c.from_user.first_name)["access"]: return await c.answer("Доступ запрещён",show_alert=True)
        await c.message.answer("🏠 <b>Главное меню ShadowCheat</b>",reply_markup=bottom_menu(c.from_user.id))
        await c.message.answer("Выберите раздел 👇",reply_markup=menu(c.from_user.id)); await c.answer()

    @dp.callback_query(F.data=="cats")
    async def cats(c:CallbackQuery):
        await c.message.edit_text("🛍️ <b>Категории</b>\n\nВыберите продукт:",reply_markup=kb([("🔥 CounterFlame","product"),("🌿 Oxide Android","category:oxide_android"),("⬅️ Назад","menu")])); await c.answer()

    OXIDE_LITE={1:50,7:300,30:600}
    status_names={"updated":"🟢 Обновлён","updating":"🟡 На обновлении","maintenance":"🛠 На тех. работах"}
    soft_names={"counterflame":"🔥 CounterFlame","oxide_android":"🌿 Oxide Android","oxide_lite":"🌿 Oxide Android • Lite","oxide_vip":"🌿 Oxide Android • Vip"}
    def get_soft_status(product):
        row=DB.execute("SELECT status FROM soft_status WHERE product=?",(product,)).fetchone()
        return status_names.get(row["status"] if row else "updated","Неизвестно")

    @dp.callback_query(F.data=="a:softstatus")
    async def soft_status_menu(c:CallbackQuery):
        if not allowed(c.from_user.id,"softstatus"): return await c.answer("Недостаточно прав",show_alert=True)
        await c.message.edit_text("📡 <b>Статус софтов</b>\n\nВыберите продукт:",reply_markup=kb([(name,"softpick:"+key) for key,name in soft_names.items()]+[("⬅️ Назад","admin")]))
        await c.answer()

    @dp.callback_query(F.data.startswith("softpick:"))
    async def soft_status_pick(c:CallbackQuery):
        if not allowed(c.from_user.id,"softstatus"): return await c.answer("Недостаточно прав",show_alert=True)
        product=c.data.split(":")[1]
        if product not in soft_names: return await c.answer("Неизвестный продукт",show_alert=True)
        await c.message.edit_text(f"{soft_names[product]}\nТекущий статус: {get_soft_status(product)}\n\nВыберите новый статус:",reply_markup=kb([(name,f"softset:{product}:{key}") for key,name in status_names.items()]+[("⬅️ Назад","a:softstatus")]))
        await c.answer()

    @dp.callback_query(F.data.startswith("softset:"))
    async def soft_status_set(c:CallbackQuery):
        if not allowed(c.from_user.id,"softstatus"): return await c.answer("Недостаточно прав",show_alert=True)
        _,product,status=c.data.split(":")
        if product not in soft_names or status not in status_names: return await c.answer("Неизвестный статус",show_alert=True)
        DB.execute("INSERT OR REPLACE INTO soft_status(product,status) VALUES(?,?)",(product,status))
        DB.commit()
        await c.message.edit_text(f"✅ {soft_names[product]}\nСтатус: {status_names[status]}",reply_markup=kb([("⬅️ К статусам","a:softstatus"),("🛠 Админ-панель","admin")]))
        await c.answer("Статус сохранён")

    @dp.callback_query(F.data=="category:oxide_android")
    async def oxide_category(c:CallbackQuery):
        await c.message.edit_text(f"🌿 Oxide Android\n\nСтатус: {get_soft_status('oxide_android')}",reply_markup=kb([("Lite","oxide:lite"),("Vip","oxide:vip"),("⬅️ Назад","cats")])); await c.answer()

    @dp.callback_query(F.data=="oxide:vip")
    async def oxide_vip(c:CallbackQuery):
        await c.message.edit_text(f"Oxide Android • Vip\nСтатус: {get_soft_status('oxide_vip')}\n\nТарифы пока не добавлены.",reply_markup=kb([("⬅️ Назад","category:oxide_android")])); await c.answer()

    @dp.callback_query(F.data=="oxide:lite")
    async def oxide_lite(c:CallbackQuery):
        u=get_user(c.from_user.id); rows=[]
        for d,rub in OXIDE_LITE.items():
            rub=DB.execute("SELECT rub FROM oxide_prices WHERE days=?",(d,)).fetchone()["rub"]
            n=DB.execute("SELECT COUNT(*) n FROM oxide_stock WHERE days=?",(d,)).fetchone()["n"]
            rows.append((f"{d} дней — {fmt(rub,u['currency'])} (остаток {n})",f"oxidebuy:{d}"))
        rows.append(("⬅️ Назад","category:oxide_android"))
        await c.message.edit_text(f"🌿 Oxide Android • Lite\nСтатус: {get_soft_status('oxide_lite')}",reply_markup=kb(rows)); await c.answer()

    @dp.callback_query(F.data.startswith("oxidebuy:"))
    async def oxide_buy(c:CallbackQuery,state:FSMContext):
        d=int(c.data.split(":")[1]); u=get_user(c.from_user.id,c.from_user.username,c.from_user.first_name)
        if not u["access"] or d not in OXIDE_LITE: return await c.answer("Доступ запрещён",show_alert=True)
        p=DB.execute("SELECT rub FROM oxide_prices WHERE days=?",(d,)).fetchone()
        if not p: return await c.answer("Тариф не найден",show_alert=True)
        unit=float(p["rub"])
        discount=DB.execute("SELECT percent FROM discounts WHERE uid=?",(c.from_user.id,)).fetchone()
        if discount: unit*=1-discount["percent"]/100
        available=DB.execute("SELECT COUNT(*) n FROM oxide_stock WHERE days=?",(d,)).fetchone()["n"]
        affordable=int(u["balance"]//unit) if unit>0 else 0
        maximum=min(available,affordable,100)
        await state.update_data(days=d,product="oxide_lite")
        await state.set_state(S.qty)
        choices=[]
        for amount,label in ((1,"🔑 1 ключ"),(5,"🔑 5 ключей"),(10,"🔑 10 ключей")):
            if amount<=maximum: choices.append((label,f"qty:{amount}"))
        if maximum>=1:
            choices.extend([("💰 На весь баланс","qty:max"),("✏️ Другое количество","qty:custom")])
            message=f"🌿 <b>Oxide Android • Lite • {d} дней</b>\n💵 Цена за ключ: <b>{fmt(unit,u['currency'])}</b>\n💰 Ваш баланс: <b>{fmt(u['balance'],u['currency'])}</b>\n📦 Доступно ключей: <b>{available}</b>\n\nВыберите количество:"
        else:
            reasons=[]
            if available<1: reasons.append("На складе пока нет ключей этого срока.")
            if affordable<1: reasons.append(f"Недостаточно баланса даже на один ключ. Нужно {fmt(unit,u['currency'])}, у вас {fmt(u['balance'],u['currency'])}.")
            message=f"🌿 <b>Oxide Android • Lite • {d} дней</b>\n\n"+"\n".join(reasons)+"\n\nПополните баланс или выберите другой срок."
        choices.append(("⬅️ Назад к тарифам","oxide:lite"))
        await c.message.answer(message,reply_markup=kb(choices))
        await c.answer()

    @dp.callback_query(F.data.startswith("stockpick:"))
    async def stock_pick(c:CallbackQuery,state:FSMContext):
        if not allowed(c.from_user.id,"stock"): return await c.answer("Недостаточно прав",show_alert=True)
        part=c.data.split(":")[1]
        if part=="categories":
            await c.message.edit_text("Выберите категорию",reply_markup=kb([("CounterFlame","stockpick:counter"),("Oxide Android","stockpick:oxide"),("⬅️ Назад","admin")]))
        elif part=="oxide":
            await c.message.edit_text("Oxide Android",reply_markup=kb([("Lite","stockpick:lite"),("Vip (пока недоступно)","stockpick:vip"),("⬅️ Назад","stockpick:categories")]))
        elif part in ("counter","lite"):
            await state.update_data(stock_product=part)
            await c.message.edit_text("Выберите период",reply_markup=kb([(str(d)+" дней",f"stockperiod:{d}") for d in (DEFAULT if part=="counter" else OXIDE_LITE)]+[("⬅️ Назад","stockpick:categories")]))
        else: return await c.answer("Тарифы Vip пока не заданы",show_alert=True)
        await c.answer()

    @dp.callback_query(F.data.startswith("stockperiod:"))
    async def stock_period(c:CallbackQuery,state:FSMContext):
        if not allowed(c.from_user.id,"stock"): return await c.answer("Недостаточно прав",show_alert=True)
        d=int(c.data.split(":")[1]); data=await state.get_data(); product=data.get("stock_product")
        if product not in ("counter","lite") or d not in (DEFAULT if product=="counter" else OXIDE_LITE): return await c.answer("Выберите категорию заново",show_alert=True)
        await state.update_data(stock_days=d); await state.set_state(S.stock)
        await c.message.answer(f"📦 {product} • {d} дней. Отправьте ключи по одному на строку.",reply_markup=kb([("⬅️ Назад","stockpick:categories")]))
        await c.answer()
    @dp.callback_query(F.data=="product")
    async def product(c:CallbackQuery):
        u=get_user(c.from_user.id,c.from_user.username,c.from_user.first_name); rows=[]
        for p in DB.execute("SELECT * FROM prices ORDER BY days"):
            n=DB.execute("SELECT COUNT(*) n FROM stock WHERE days=?",(p["days"],)).fetchone()["n"]
            rows.append((f'{p["days"]} дней — {fmt(p["rub"],u["currency"])} (остаток {n})',f'p:{p["days"]}'))
        rows.append(("⬅️ Назад","cats"))
        await c.message.edit_text(f"🔥 <b>CounterFlame</b>\n\nСтатус: {get_soft_status('counterflame')}\n\nВыберите срок действия ключа:",reply_markup=kb(rows)); await c.answer()

    @dp.callback_query(F.data.startswith("p:"))
    async def choose(c:CallbackQuery,state:FSMContext):
        d=int(c.data.split(":")[1]); p=DB.execute("SELECT rub FROM prices WHERE days=?",(d,)).fetchone()
        u=get_user(c.from_user.id)
        await state.update_data(days=d); await state.set_state(S.qty)
        discount=DB.execute("SELECT percent FROM discounts WHERE uid=?",(c.from_user.id,)).fetchone()
        unit=p["rub"]*(1-discount["percent"]/100) if discount else p["rub"]
        available=DB.execute("SELECT COUNT(*) n FROM stock WHERE days=?",(d,)).fetchone()["n"]
        affordable=int(u["balance"]//unit) if unit>0 else 0
        maximum=min(available,affordable,100)
        choices=[]
        for amount,label in ((1,"🔑 1 ключ"),(5,"🔑 5 ключей"),(10,"🔑 10 ключей")):
            if amount<=maximum: choices.append((label,f"qty:{amount}"))
        if maximum>=1:
            choices.extend([("💰 На весь баланс","qty:max"),("✏️ Другое количество","qty:custom")])
            message=f"🔥 <b>CounterFlame • {d} дней</b>\n💵 Цена за ключ: <b>{fmt(unit,u['currency'])}</b>\n💰 Ваш баланс: <b>{fmt(u['balance'],u['currency'])}</b>\n📦 Доступно ключей: <b>{available}</b>\n\nВыберите количество:"
        else:
            reasons=[]
            if available<1: reasons.append("На складе пока нет ключей этого срока.")
            if affordable<1: reasons.append(f"Недостаточно баланса даже на один ключ. Нужно {fmt(unit,u['currency'])}, у вас {fmt(u['balance'],u['currency'])}.")
            message=f"🔥 <b>CounterFlame • {d} дней</b>\n\n"+"\n".join(reasons)+"\n\nПополните баланс или выберите другой срок."
        choices.append(("⬅️ Назад к тарифам","product"))
        await c.message.answer(message,reply_markup=kb(choices))
        await c.answer()

    async def deliver_purchase(m:Message,state:FSMContext,q:int,uid:int=None):
        uid=uid or m.from_user.id
        if not 1<=q<=100: return await m.answer("Количество должно быть от 1 до 100.")
        data=await state.get_data(); d=data.get("days"); product=data.get("product","counterflame")
        if not d: return await m.answer("Выберите срок покупки заново.")
        if product not in ("counterflame","oxide_lite"): return await m.answer("Неизвестный товар.")
        u=get_user(uid)
        price_table="oxide_prices" if product=="oxide_lite" else "prices"
        stock_table="oxide_stock" if product=="oxide_lite" else "stock"
        p=DB.execute(f"SELECT rub FROM {price_table} WHERE days=?",(d,)).fetchone()
        if not p: return await m.answer("Тариф не найден.")
        discount=DB.execute("SELECT * FROM discounts WHERE uid=?",(uid,)).fetchone()
        unit=p["rub"]*(1-discount["percent"]/100) if discount else p["rub"]
        total=unit*q
        try:
            DB.execute("BEGIN IMMEDIATE")
            u=get_user(uid)
            stock=DB.execute(f"SELECT id,key FROM {stock_table} WHERE days=? ORDER BY id LIMIT ?",(d,q)).fetchall()
            if len(stock)<q: raise ValueError(f"Недостаточно ключей. В наличии: {len(stock)}.")
            if u["balance"]<total: raise ValueError(f"Недостаточно средств. Нужно {fmt(total,u['currency'])}; баланс {fmt(u['balance'],u['currency'])}.")
            keys=[x["key"] for x in stock]
            lines="\n".join(f"{i}. <code>{html.escape(key.strip())}</code>" for i,key in enumerate(keys,1))
            if len(lines)>3700: raise ValueError("Ключи слишком длинные для одного сообщения. Уменьшите количество.")
            DB.execute(f"DELETE FROM {stock_table} WHERE id IN (%s)" % ",".join("?"*q),[x["id"] for x in stock])
            DB.execute("UPDATE users SET balance=balance-? WHERE uid=?",(total,uid))
            DB.execute("INSERT INTO purchases(uid,days,qty,total,created) VALUES(?,?,?,?,?)",(uid,d,q,total,datetime.utcnow().isoformat()))
            if discount:
                DB.execute("UPDATE promos SET uses=uses-1 WHERE code=?",(discount["code"],))
                DB.execute("INSERT OR IGNORE INTO promo_used VALUES(?,?)",(discount["code"],uid))
                DB.execute("DELETE FROM discounts WHERE uid=?",(uid,))
            DB.execute("INSERT INTO issued(uid,keys) VALUES(?,?)",(uid,"\n".join(keys)))
            DB.commit()
        except ValueError as e:
            DB.rollback(); return await m.answer(str(e))
        except Exception:
            DB.rollback(); return await m.answer("Ошибка покупки. Попробуйте позже.")
        await state.clear()
        title="Oxide Android • Lite" if product=="oxide_lite" else "CounterFlame"
        text=f"🎉 <b>Покупка оформлена!</b>\n\n{title}\n⏳ Срок: {d} дней\n🔢 Количество: {q}\n💳 Списано: <b>{fmt(total,u['currency'])}</b>\n\n🔑 <b>Ваши ключи:</b>\n{lines}"
        all_keys="\n".join(key.strip() for key in keys)
        if len(all_keys)<=256:
            buttons=[[InlineKeyboardButton(text="📋 Скопировать все ключи",copy_text=CopyTextButton(text=all_keys))]]
            await m.answer(text,reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
        else:
            await m.answer(text+"\n\n<i>Все ключи показаны выше. Ограничение Telegram не позволяет поместить их все в одну кнопку копирования.</i>")
        buyer=get_user(uid)
        username=("@"+buyer["username"].lstrip("@")) if buyer and buyer["username"] else "не указан"
        owner_text=(
            "🛒 <b>Новая покупка ключей в боте</b>\n\n"
            f"👤 Покупатель: {html.escape(username)}\n"
            f"🆔 Telegram ID: <code>{uid}</code>\n"
            f"📦 Товар: {title}\n"
            f"⏳ Срок: {d} дней\n"
            f"🔢 Количество: {q}\n"
            f"💳 Сумма: <b>{fmt(total,u['currency'])}</b>"
        )
        await notify_owners(bot,owner_text)

    @dp.message(S.qty)
    async def buy(m:Message,state:FSMContext):
        try: q=int(m.text)
        except (ValueError,TypeError): return await m.answer("Выберите кнопку или введите количество числом.")
        await deliver_purchase(m,state,q)

    @dp.callback_query(F.data.startswith("qty:"))
    async def quantity_choice(c:CallbackQuery,state:FSMContext):
        if not get_user(c.from_user.id,c.from_user.username,c.from_user.first_name)["access"]: return await c.answer("Доступ запрещён.",show_alert=True)
        value=c.data.split(":",1)[1]
        data=await state.get_data(); d=data.get("days")
        if not d: return await c.answer("Сначала выберите период.",show_alert=True)
        if value=="custom":
            u=get_user(c.from_user.id,c.from_user.username,c.from_user.first_name)
            product=data.get("product","counterflame")
            price_table="oxide_prices" if product=="oxide_lite" else "prices"
            stock_table="oxide_stock" if product=="oxide_lite" else "stock"
            p=DB.execute(f"SELECT rub FROM {price_table} WHERE days=?",(d,)).fetchone()
            disc=DB.execute("SELECT percent FROM discounts WHERE uid=?",(c.from_user.id,)).fetchone()
            unit=p["rub"]*(1-disc["percent"]/100) if disc else p["rub"]
            available=DB.execute(f"SELECT COUNT(*) n FROM {stock_table} WHERE days=?",(d,)).fetchone()["n"]
            maximum=min(available,int(u["balance"]//unit) if unit>0 else 0,100)
            if maximum<1: return await c.answer("Недостаточно баланса или ключей.",show_alert=True)
            await state.set_state(S.custom_qty)
            await c.message.answer(f"✏️ Введите количество от 1 до {maximum}:")
            return await c.answer()
        if value=="max":
            u=get_user(c.from_user.id)
            product=data.get("product","counterflame")
            price_table="oxide_prices" if product=="oxide_lite" else "prices"
            stock_table="oxide_stock" if product=="oxide_lite" else "stock"
            p=DB.execute(f"SELECT rub FROM {price_table} WHERE days=?",(d,)).fetchone()
            disc=DB.execute("SELECT percent FROM discounts WHERE uid=?",(c.from_user.id,)).fetchone()
            unit=p["rub"]*(1-disc["percent"]/100) if disc else p["rub"]
            available=DB.execute(f"SELECT COUNT(*) n FROM {stock_table} WHERE days=?",(d,)).fetchone()["n"]
            q=min(available,int(u["balance"]//unit)) if unit>0 else 0
            if q<1: return await c.answer("Недостаточно баланса или ключей на складе.",show_alert=True)
        else: q=int(value)
        await c.answer()
        await deliver_purchase(c.message,state,q,uid=c.from_user.id)

    @dp.message(S.custom_qty)
    async def custom_quantity(m:Message,state:FSMContext):
        try: q=int(m.text)
        except (ValueError,TypeError): return await m.answer("Введите количество целым числом.")
        await deliver_purchase(m,state,q)

    @dp.callback_query(F.data=="copy")
    async def copy(c:CallbackQuery):
        # Direct clipboard copy is provided by Telegram's CopyTextButton on the purchase message.
        await c.answer("Нажмите кнопку «Скопировать все ключи» — Telegram скопирует их без нового сообщения.")

    @dp.callback_query(F.data=="profile")
    async def profile(c:CallbackQuery):
        u=get_user(c.from_user.id,c.from_user.username,c.from_user.first_name)
        await c.message.edit_text(f"👤 Профиль\nЮзернейм: @{u['username'] or 'не указан'}\nTelegram ID: <code>{u['uid']}</code>\nБаланс: {fmt(u['balance'],u['currency'])}",
          reply_markup=kb([("🔑 API-токен","profile_api"),("Ввести промокод","enterpromo"),("В меню","menu")])); await c.answer()

    @dp.callback_query(F.data=="profile_api")
    async def profile_api(c:CallbackQuery):
        u=get_user(c.from_user.id,c.from_user.username,c.from_user.first_name)
        if not u["access"]: return await c.answer("Доступ запрещён",show_alert=True)
        rows=[]
        for product,label in (("counterflame","🔥 CounterFlame"),("oxide_lite","🌿 Oxide Android • Lite")):
            row=DB.execute("SELECT created FROM api_tokens WHERE uid=? AND product=?",(c.from_user.id,product)).fetchone()
            rows.append((f"{label} — {'Активен' if row else 'Не создан'}",f"profile_api:{product}"))
        await c.message.answer("🔑 <b>API-токены по категориям</b>\n\nУ каждой категории свой независимый токен. Создание или отзыв одного не влияет на другой.",
            reply_markup=kb(rows+[("⬅️ Назад","profile")]))
        await c.answer()

    @dp.callback_query(F.data.startswith("profile_api:"))
    async def profile_api_category(c:CallbackQuery):
        product=c.data.split(":",1)[1]
        if product not in ("counterflame","oxide_lite"): return await c.answer("Неизвестная категория",show_alert=True)
        label="CounterFlame" if product=="counterflame" else "Oxide Android • Lite"
        row=DB.execute("SELECT created FROM api_tokens WHERE uid=? AND product=?",(c.from_user.id,product)).fetchone()
        status="Активен" if row else "Не создан"
        await c.message.answer(f"🔑 <b>{label} API</b>\nСтатус: {status}\nТокен показывается только при создании.",
            reply_markup=kb([("🔄 Создать / обновить",f"profile_api_rotate:{product}"),("🗑 Отозвать",f"profile_api_revoke:{product}"),("⬅️ К категориям","profile_api")]))
        await c.answer()

    @dp.callback_query(F.data.startswith("profile_api_rotate:") | F.data.startswith("profile_api_revoke:"))
    async def profile_api_change(c:CallbackQuery):
        u=get_user(c.from_user.id,c.from_user.username,c.from_user.first_name)
        if not u["access"]: return await c.answer("Доступ запрещён",show_alert=True)
        action,product=c.data.split(":",1)
        if product not in ("counterflame","oxide_lite"): return await c.answer("Неизвестная категория",show_alert=True)
        if action=="profile_api_revoke":
            DB.execute("DELETE FROM api_tokens WHERE uid=? AND product=?",(c.from_user.id,product))
            message="🗑 Токен категории отозван."
        else:
            import secrets, hashlib, time
            value="sc_"+secrets.token_urlsafe(32)
            digest=hashlib.sha256(value.encode()).hexdigest()
            DB.execute("INSERT OR REPLACE INTO api_tokens(uid,product,digest,created) VALUES(?,?,?,?)",(c.from_user.id,product,digest,int(time.time())))
            message=f"🔑 <b>Ваш токен ({'CounterFlame' if product=='counterflame' else 'Oxide Lite'})</b>\n\n<code>{html.escape(value)}</code>\n\nСохраните его сейчас: повторно показать токен нельзя."
        DB.commit()
        await c.message.answer(message,reply_markup=kb([("⬅️ К категориям","profile_api")]))
        await c.answer()

    @dp.callback_query(F.data=="enterpromo")
    async def enterpromo(c:CallbackQuery,state:FSMContext):
        await state.set_state(S.promo); await c.message.answer("Введите промокод:"); await c.answer()

    @dp.message(S.promo)
    async def applypromo(m:Message,state:FSMContext):
        code=m.text.strip().upper(); p=DB.execute("SELECT * FROM promos WHERE code=?",(code,)).fetchone()
        used=DB.execute("SELECT 1 FROM promo_used WHERE code=? AND uid=?",(code,m.from_user.id)).fetchone()
        if not p or p["uses"]<1 or used: return await m.answer("Промокод недействителен или уже использован.")
        if p["kind"]=="balance":
            DB.execute("UPDATE users SET balance=balance+? WHERE uid=?",(p["amount"],m.from_user.id))
            DB.execute("UPDATE promos SET uses=uses-1 WHERE code=?",(code,))
            DB.execute("INSERT INTO promo_used VALUES(?,?)",(code,m.from_user.id)); msg="Баланс пополнен."
        else:
            if p["amount"]>=100: return await m.answer("Скидка должна быть меньше 100%.")
            DB.execute("INSERT OR REPLACE INTO discounts VALUES(?,?,?)",(m.from_user.id,code,p["amount"])); msg=f"Скидка {p['amount']:g}% применится к следующей покупке."
        DB.commit(); await state.clear(); await m.answer(msg,reply_markup=menu(m.from_user.id))

    @dp.callback_query(F.data=="settings")
    async def settings(c:CallbackQuery):
        u=get_user(c.from_user.id)
        await c.message.edit_text(f"Валюта сейчас: {u['currency']}\nКурс: 1 USD = 85 RUB.",reply_markup=kb([("₽ Рубли","cur:RUB"),("$ Доллары","cur:USD"),("Назад","menu")])); await c.answer()

    @dp.callback_query(F.data.startswith("cur:"))
    async def currency(c:CallbackQuery):
        cur=c.data.split(":")[1]; DB.execute("UPDATE users SET currency=? WHERE uid=?",(cur,c.from_user.id)); DB.commit()
        await c.answer("Валюта изменена. Баланс хранится в рублях и пересчитывается по курсу 85 ₽/$.",show_alert=True)
        await settings(c)

    @dp.callback_query(F.data=="admin")
    async def admin(c:CallbackQuery):
        if not (allowed(c.from_user.id,"broadcast") or allowed(c.from_user.id,"softstatus")): return await c.answer("Нет прав",show_alert=True)
        await c.message.edit_text("🛡️ <b>SHADOWCHEAT • ADMIN PANEL</b>\n<i>Управление пользователями, продажами и складом</i>\n━━━━━━━━━━━━━━━━━━\nВыберите нужный раздел:",reply_markup=admin_kb()); await c.answer()

    @dp.callback_query(F.data.startswith("users:"))
    async def users_list(c:CallbackQuery):
        if not allowed(c.from_user.id,"broadcast"): return await c.answer("Нет прав",show_alert=True)
        try: page=max(0,int(c.data.split(":")[1]))
        except (ValueError,IndexError): page=0
        per_page=8
        total=DB.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
        rows=DB.execute("SELECT uid,username,first_name,balance,currency FROM users ORDER BY uid LIMIT ? OFFSET ?",(per_page,page*per_page)).fetchall()
        if not rows:
            page=max(0,(total-1)//per_page)
            rows=DB.execute("SELECT uid,username,first_name,balance,currency FROM users ORDER BY uid LIMIT ? OFFSET ?",(per_page,page*per_page)).fetchall()
        lines=[f"<b>{page*per_page+i+1}. {html.escape(x['first_name'] or 'Не указано')}</b>\nЮзер: @{html.escape(x['username'] or 'не указан')}\nID: <code>{x['uid']}</code>\nБаланс: {fmt(x['balance'],x['currency'])}" for i,x in enumerate(rows)]
        text=f"👥 <b>Пользователи бота</b>\nВсего: {total}\nСтраница {page+1}/{max(1,(total+per_page-1)//per_page)}\n\n"+("\n\n".join(lines) if lines else "Пользователей пока нет.")
        buttons=[]
        if page>0: buttons.append(("⬅️ Назад",f"users:{page-1}"))
        if (page+1)*per_page<total: buttons.append(("➡️ Далее",f"users:{page+1}"))
        buttons.append(("🛠️ Админ-панель","admin"))
        await c.message.edit_text(text,reply_markup=kb(buttons)); await c.answer()

    @dp.callback_query(F.data=="stats")
    async def stats(c:CallbackQuery):
        if not allowed(c.from_user.id,"broadcast"): return await c.answer("Нет прав",show_alert=True)
        t=DB.execute("SELECT COUNT(*) n,COALESCE(SUM(qty),0) q,COALESCE(SUM(total),0) rub FROM purchases").fetchone()
        active=DB.execute("SELECT COUNT(*) n FROM users WHERE access=1").fetchone()["n"]
        stock=DB.execute("SELECT COUNT(*) n FROM stock").fetchone()["n"]
        top=DB.execute("SELECT p.uid,u.username,COUNT(*) orders,SUM(p.qty) qty,SUM(p.total) rub FROM purchases p LEFT JOIN users u ON u.uid=p.uid GROUP BY p.uid ORDER BY rub DESC LIMIT 10").fetchall()
        lines=[f'@{x["username"] or x["uid"]}: {x["orders"]} покупок, {x["qty"]} ключей, {x["rub"]:.2f} ₽' for x in top]
        text=f"📊 <b>Статистика</b>\nАктивных реселлеров: {active}\nПокупок: {t['n']}\nПродано ключей: {t['q']}\nОборот: {t['rub']:.2f} ₽\nКлючей на складе: {stock}\n\n<b>Топ реселлеров:</b>\n"+("\n".join(lines) if lines else "Пока нет продаж.")
        await c.message.edit_text(text,reply_markup=kb([("Обновить","stats"),("Админ-панель","admin")])); await c.answer()

    @dp.callback_query(F.data.startswith("a:"))
    async def admin_action(c:CallbackQuery,state:FSMContext):
        action=c.data.split(":")[1]
        rights={"broadcast":"broadcast","price":"price","access":"access","balance":"balance","promo":"promo","stock":"stock","admin":"admins","rights":"admins"}
        if not allowed(c.from_user.id,rights[action]): return await c.answer("Недостаточно прав",show_alert=True)
        states={"promo":S.createpromo,"admin":S.admin}
        prompts={
          "broadcast":"Отправьте текст рассылки.",
          "price":"Период и цена в рублях через пробел. Пример: 30 550",
          "access":"Укажите @username или Telegram ID и действие grant/revoke. Пример: @username grant",
          "balance":"Укажите @username или Telegram ID и сумму для начисления в долларах. Например: @username 20. Положительная сумма начисляет, отрицательная списывает. Пример: @username -5.",
          "promo":"balance сумма число_активаций [код] ИЛИ discount процент число_активаций [код]",
          "stock":"Первая строка — период (1/7/14/30/60), далее ключи по одному на строку.",
          "admin":"Укажите @username или Telegram ID пользователя для выдачи роли администратора.",
          "rights":"Укажите @username или Telegram ID и права через запятую: broadcast,price,access,balance,promo,stock,softstatus,admins или all."
        }
        if action=="price":
            await state.clear()
            await c.message.answer("Выберите категорию:",reply_markup=kb([("🔥 CounterFlame","pricecat:counter"),("🌿 Oxide Android • Lite","pricecat:lite"),("⬅️ Назад","admin")]))
            return await c.answer()
        if action=="stock":
            await state.clear(); await c.message.answer("Выберите категорию",reply_markup=kb([("CounterFlame","stockpick:counter"),("Oxide Android","stockpick:oxide"),("⬅️ Назад","admin")])); return await c.answer()
        await state.set_state(states.get(action,getattr(S,action)))
        await c.message.answer(prompts[action]); await c.answer()

    @dp.message(S.broadcast)
    async def broadcast(m:Message,state:FSMContext):
        if not allowed(m.from_user.id,"broadcast"): return
        ids=[r["uid"] for r in DB.execute("SELECT uid FROM users WHERE access=1")]
        sent=0
        for uid in ids:
            try: await bot.send_message(uid,m.text); sent+=1
            except Exception: pass
        await state.clear(); await m.answer(f"Рассылка завершена. Доставлено: {sent}.")

    @dp.callback_query(F.data.startswith("pricecat:"))
    async def price_category(c:CallbackQuery):
        if not allowed(c.from_user.id,"price"): return await c.answer("Недостаточно прав",show_alert=True)
        product=c.data.split(":")[1]
        if product not in ("counter","lite"): return await c.answer("Неизвестная категория",show_alert=True)
        periods=DEFAULT if product=="counter" else OXIDE_LITE
        table="prices" if product=="counter" else "oxide_prices"
        rows=[]
        for d in periods:
            p=DB.execute(f"SELECT rub FROM {table} WHERE days=?",(d,)).fetchone()
            rows.append((f"{d} дней — {p['rub']:g} ₽",f"priceperiod:{product}:{d}"))
        rows.append(("⬅️ Назад","a:price"))
        await c.message.edit_text("Выберите товар / период для изменения цены:",reply_markup=kb(rows)); await c.answer()

    @dp.callback_query(F.data.startswith("priceperiod:"))
    async def price_period(c:CallbackQuery,state:FSMContext):
        if not allowed(c.from_user.id,"price"): return await c.answer("Недостаточно прав",show_alert=True)
        _,product,days=c.data.split(":"); d=int(days)
        if product not in ("counter","lite") or d not in (DEFAULT if product=="counter" else OXIDE_LITE): return await c.answer("Некорректный период",show_alert=True)
        await state.update_data(price_product=product,price_days=d)
        await state.set_state(S.price)
        await c.message.answer(f"Введите новую цену в рублях для {'CounterFlame' if product=='counter' else 'Oxide Android • Lite'}, {d} дней:")
        await c.answer()

    @dp.message(S.price)
    async def price(m:Message,state:FSMContext):
        if not allowed(m.from_user.id,"price"): return
        try:
            data=await state.get_data(); product=data.get("price_product"); d=int(data.get("price_days")); v=float(m.text.replace(",","."))
            if product not in ("counter","lite") or d not in (DEFAULT if product=="counter" else OXIDE_LITE) or v<=0: raise ValueError()
            table="prices" if product=="counter" else "oxide_prices"
            DB.execute(f"UPDATE {table} SET rub=? WHERE days=?",(v,d)); DB.commit()
            await m.answer(f"✅ Цена обновлена: {'CounterFlame' if product=='counter' else 'Oxide Android • Lite'} • {d} дней — {v:g} ₽")
        except Exception:
            await m.answer("Некорректная цена. Введите положительное число, например 550.")
            return
        await state.clear()

    @dp.message(S.access)
    async def access(m:Message,state:FSMContext):
        if not allowed(m.from_user.id,"access"): return
        try:
            identifier,act=m.text.split(); target=resolve_user(identifier)
            if not target or act not in ("grant","revoke"): raise ValueError()
            uid=target["uid"]
            DB.execute("UPDATE users SET access=? WHERE uid=?",(1 if act=="grant" else 0,uid)); DB.commit()
            await m.answer(f"✅ Доступ {'выдан' if act=='grant' else 'отозван'} пользователю @{target['username'] or uid}.")
            if act=="grant": await bot.send_message(uid,"🎉 <b>Вам открыт доступ к ShadowCheat!</b>\nДобро пожаловать.",reply_markup=bottom_menu(uid))
            else: await bot.send_message(uid,"⛔ Доступ к панели ShadowCheat отозван.")
        except: await m.answer("Не найден пользователь. Он должен хотя бы один раз запустить бота. Формат: @username grant или @username revoke.")
        await state.clear()

    @dp.message(S.balance)
    async def balance(m:Message,state:FSMContext):
        if not allowed(m.from_user.id,"balance"): return
        try:
            identifier,amount=m.text.split(); target=resolve_user(identifier); amount=float(amount)
            if not target or amount==0: raise ValueError()
            uid=target["uid"]; rub_amount=amount*FX
            old_balance=float(target["balance"]); new_balance=old_balance+rub_amount
            if new_balance<0: raise ValueError("Недостаточно баланса для списания")
            DB.execute("UPDATE users SET balance=balance+? WHERE uid=?",(rub_amount,uid)); DB.commit()
            await m.answer(f"✅ Начислено @{target['username'] or uid}: +${amount:.2f}.\nБыло: ${old_balance/FX:.2f}\nСтало: ${new_balance/FX:.2f}.")
            try: await bot.send_message(uid,f"💰 Вам начислено ${amount:.2f}. Текущий баланс: ${new_balance/FX:.2f}.")
            except Exception: pass
        except: await m.answer("Пользователь не найден или неверный формат. Пример: @username 20. Сумма прибавится к текущему балансу. Пользователь должен запустить бота.")
        await state.clear()

    @dp.message(S.createpromo)
    async def createpromo(m:Message,state:FSMContext):
        if not allowed(m.from_user.id,"promo"): return
        try:
            a=m.text.split(); kind=a[0]; amount=float(a[1]); uses=int(a[2]); code=a[3].upper() if len(a)>3 else "".join(secrets.choice(string.ascii_uppercase+string.digits) for _ in range(8))
            if kind not in ("balance","discount") or amount<=0 or uses<1: raise ValueError()
            DB.execute("INSERT INTO promos VALUES(?,?,?,?)",(code,kind,amount,uses)); DB.commit()
            await m.answer(f"Промокод создан: <code>{code}</code>")
        except: await m.answer("Формат: balance 500 10 BONUS500 или discount 10 5 SALE10.")
        await state.clear()

    @dp.message(S.stock)
    async def stock(m:Message,state:FSMContext):
        if not allowed(m.from_user.id,"stock"): return
        try:
            data=await state.get_data(); product=data.get("stock_product"); d=data.get("stock_days"); keys=[x.strip() for x in m.text.splitlines() if x.strip()]
            if product not in ("counter","lite") or d not in (DEFAULT if product=="counter" else OXIDE_LITE) or not keys: raise ValueError()
            added=0
            for key in keys:
                try:
                    if DB.execute("SELECT 1 FROM stock WHERE key=? UNION ALL SELECT 1 FROM oxide_stock WHERE key=?",(key,key)).fetchone(): continue
                    DB.execute("INSERT INTO "+("stock" if product=="counter" else "oxide_stock")+"(days,key,added_by) VALUES(?,?,?)",(d,key,m.from_user.id)); added+=1
                except sqlite3.IntegrityError: pass
            DB.commit(); await state.clear(); await m.answer(f"Добавлено ключей: {added}, период {d} дней.")
        except: await m.answer("Первая строка — 1/7/14/30/60, далее каждый ключ с новой строки.")
        await state.clear()

    @dp.message(S.admin)
    async def add_admin(m:Message,state:FSMContext):
        if not allowed(m.from_user.id,"admins"): return
        try:
            target=resolve_user(m.text.strip())
            if not target: raise ValueError()
            uid=target["uid"]
            DB.execute("UPDATE users SET access=1,role='admin',rights='broadcast,price,access,balance,promo,stock' WHERE uid=?",(uid,)); DB.commit()
            await m.answer(f"👑 @{target['username'] or uid} назначен администратором.")
            try: await bot.send_message(uid,"👑 Вам выданы права администратора ShadowCheat.",reply_markup=bottom_menu(uid))
            except Exception: pass
        except: await m.answer("Не найден пользователь. Он должен запустить бота. Укажите @username или Telegram ID.")
        await state.clear()

    @dp.message(S.rights)
    async def set_rights(m:Message,state:FSMContext):
        if not allowed(m.from_user.id,"admins"): return
        try:
            identifier,rights=m.text.split(maxsplit=1); target=resolve_user(identifier)
            if not target: raise ValueError()
            uid=target["uid"]
            DB.execute("UPDATE users SET role='admin',rights=? WHERE uid=?",(rights.replace(" ",""),uid)); DB.commit()
            await m.answer(f"🧩 Права @{target['username'] or uid} обновлены.")
        except: await m.answer("Формат: @username broadcast,price,stock. Пользователь должен запустить бота.")
        await state.clear()

    runner=web.AppRunner(create_app(DB,TOKEN,FX,bot))
    await runner.setup()
    site=web.TCPSite(runner,'0.0.0.0',int(os.getenv('PORT','8080')))
    await site.start()
    await dp.start_polling(bot)

if __name__=="__main__":
    asyncio.run(main())
