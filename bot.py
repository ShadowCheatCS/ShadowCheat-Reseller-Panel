import asyncio, os, sqlite3, secrets, string
from datetime import datetime
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

load_dotenv()
TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNERS = {int(x) for x in os.getenv("OWNER_IDS", "6780071717").split(",") if x.strip()}
DB = sqlite3.connect(os.getenv("DB_PATH", "shadowcheat.sqlite3"))
DB.row_factory = sqlite3.Row
FX = 85
DEFAULT = {1: 50, 7: 200, 14: 350, 30: 500, 60: 900}

def init():
    DB.executescript("""
    CREATE TABLE IF NOT EXISTS users(uid INTEGER PRIMARY KEY, username TEXT, access INTEGER DEFAULT 0, role TEXT DEFAULT 'user', rights TEXT DEFAULT '', balance REAL DEFAULT 0, currency TEXT DEFAULT 'RUB');
    CREATE TABLE IF NOT EXISTS prices(days INTEGER PRIMARY KEY, rub REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS stock(id INTEGER PRIMARY KEY AUTOINCREMENT, days INTEGER, key TEXT UNIQUE, added_by INTEGER);
    CREATE TABLE IF NOT EXISTS promos(code TEXT PRIMARY KEY, kind TEXT, amount REAL, uses INTEGER);
    CREATE TABLE IF NOT EXISTS promo_used(code TEXT, uid INTEGER, PRIMARY KEY(code,uid));
    CREATE TABLE IF NOT EXISTS discounts(uid INTEGER PRIMARY KEY, code TEXT, percent REAL);
    CREATE TABLE IF NOT EXISTS purchases(id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER, days INTEGER, qty INTEGER, total REAL, created TEXT);
    CREATE TABLE IF NOT EXISTS issued(id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER, keys TEXT);
    """)
    for d,p in DEFAULT.items(): DB.execute("INSERT OR IGNORE INTO prices VALUES(?,?)",(d,p))
    for uid in OWNERS:
        DB.execute("INSERT INTO users(uid,access,role,rights) VALUES(?,1,'owner','all') ON CONFLICT(uid) DO UPDATE SET access=1,role='owner',rights='all'",(uid,))
    DB.commit()

def get_user(uid, username=None):
    u=DB.execute("SELECT * FROM users WHERE uid=?",(uid,)).fetchone()
    if not u:
        DB.execute("INSERT INTO users(uid,username) VALUES(?,?)",(uid,username)); DB.commit()
        u=DB.execute("SELECT * FROM users WHERE uid=?",(uid,)).fetchone()
    elif username != u["username"]:
        DB.execute("UPDATE users SET username=? WHERE uid=?",(username,uid)); DB.commit()
        u=DB.execute("SELECT * FROM users WHERE uid=?",(uid,)).fetchone()
    return u

def allowed(uid, right):
    u=get_user(uid)
    return u["role"]=="owner" or (u["role"]=="admin" and ("all" in u["rights"].split(",") or right in u["rights"].split(",")))

def fmt(rub, cur): return f"{rub:.2f} ₽" if cur=="RUB" else f"${rub/FX:.2f}"
def kb(rows): return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t,callback_data=d)] for t,d in rows])
def menu(uid):
    rows=[("Категории","cats"),("Профиль","profile"),("Настройки","settings")]
    if get_user(uid)["role"] in ("admin","owner"): rows.append(("Админ-панель","admin"))
    return kb(rows)
def admin_kb():
    return kb([("Рассылка","a:broadcast"),("Изменить цену","a:price"),("Выдать/забрать доступ","a:access"),("Выдать баланс","a:balance"),("Создать промокод","a:promo"),("Пополнить ключи","a:stock"),("Выдать администратора","a:admin"),("Настроить права","a:rights"),("Статистика продаж","stats"),("В меню","menu")])

class S(StatesGroup):
    qty=State(); promo=State(); broadcast=State(); price=State(); access=State(); balance=State(); createpromo=State(); stock=State(); admin=State(); rights=State()

async def main():
    if not TOKEN: raise RuntimeError("Заполните BOT_TOKEN в .env")
    init()
    bot=Bot(TOKEN,default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp=Dispatcher()

    @dp.message(CommandStart())
    async def start(m:Message):
        u=get_user(m.from_user.id,m.from_user.username)
        if not u["access"]:
            await m.answer("⛔ Доступ к панели запрещён. Дождитесь, пока администратор выдаст вам доступ.")
        else: await m.answer("Добро пожаловать в ShadowCheat.",reply_markup=menu(m.from_user.id))

    @dp.callback_query(F.data=="menu")
    async def go_menu(c:CallbackQuery):
        if not get_user(c.from_user.id)["access"]: return await c.answer("Доступ запрещён",show_alert=True)
        await c.message.edit_text("Главное меню ShadowCheat",reply_markup=menu(c.from_user.id)); await c.answer()

    @dp.callback_query(F.data=="cats")
    async def cats(c:CallbackQuery):
        await c.message.edit_text("Категории:",reply_markup=kb([("ShadowCheat","product"),("Назад","menu")])); await c.answer()

    @dp.callback_query(F.data=="product")
    async def product(c:CallbackQuery):
        u=get_user(c.from_user.id); rows=[]
        for p in DB.execute("SELECT * FROM prices ORDER BY days"):
            n=DB.execute("SELECT COUNT(*) n FROM stock WHERE days=?",(p["days"],)).fetchone()["n"]
            rows.append((f'{p["days"]} дней — {fmt(p["rub"],u["currency"])} (остаток {n})',f'p:{p["days"]}'))
        rows.append(("Назад","cats"))
        await c.message.edit_text("ShadowCheat. Выберите период:",reply_markup=kb(rows)); await c.answer()

    @dp.callback_query(F.data.startswith("p:"))
    async def choose(c:CallbackQuery,state:FSMContext):
        d=int(c.data.split(":")[1]); p=DB.execute("SELECT rub FROM prices WHERE days=?",(d,)).fetchone()
        await state.update_data(days=d); await state.set_state(S.qty)
        await c.message.answer(f"ShadowCheat • {d} дней\nЦена: {fmt(p['rub'],get_user(c.from_user.id)['currency'])}\nВведите количество ключей:")
        await c.answer()

    @dp.message(S.qty)
    async def buy(m:Message,state:FSMContext):
        try: q=int(m.text)
        except: return await m.answer("Введите целое число.")
        if not 1<=q<=500: return await m.answer("Количество: от 1 до 500.")
        d=(await state.get_data())["days"]; u=get_user(m.from_user.id)
        p=DB.execute("SELECT rub FROM prices WHERE days=?",(d,)).fetchone()["rub"]
        discount=DB.execute("SELECT * FROM discounts WHERE uid=?",(m.from_user.id,)).fetchone()
        total=p*q*(1-discount["percent"]/100) if discount else p*q
        stock=DB.execute("SELECT id,key FROM stock WHERE days=? ORDER BY id LIMIT ?",(d,q)).fetchall()
        if len(stock)<q: return await m.answer(f"Недостаточно ключей. В наличии: {len(stock)}.")
        if u["balance"]<total: return await m.answer(f"Недостаточно средств. Требуется {fmt(total,u['currency'])}; баланс {fmt(u['balance'],u['currency'])}.")
        DB.execute("DELETE FROM stock WHERE id IN (%s)" % ",".join("?"*q),[x["id"] for x in stock])
        DB.execute("UPDATE users SET balance=balance-? WHERE uid=?",(total,m.from_user.id))
        DB.execute("INSERT INTO purchases(uid,days,qty,total,created) VALUES(?,?,?,?,?)",(m.from_user.id,d,q,total,datetime.utcnow().isoformat()))
        if discount:
            DB.execute("UPDATE promos SET uses=uses-1 WHERE code=?",(discount["code"],))
            DB.execute("INSERT OR IGNORE INTO promo_used VALUES(?,?)",(discount["code"],m.from_user.id))
            DB.execute("DELETE FROM discounts WHERE uid=?",(m.from_user.id,))
        keys="\n".join(x["key"] for x in stock)
        DB.execute("INSERT INTO issued(uid,keys) VALUES(?,?)",(m.from_user.id,keys)); DB.commit(); await state.clear()
        await m.answer(f"✅ Покупка выполнена\nShadowCheat • {d} дней\nКоличество: {q}\nСписано: {fmt(total,u['currency'])}\n\nКлючи:\n<code>{keys}</code>",
          reply_markup=kb([("📋 Скопировать все ключи","copy"),("Вернуться в меню","menu")]))

    @dp.callback_query(F.data=="copy")
    async def copy(c:CallbackQuery):
        r=DB.execute("SELECT keys FROM issued WHERE uid=? ORDER BY id DESC LIMIT 1",(c.from_user.id,)).fetchone()
        if r: await c.message.answer(f"<code>{r['keys']}</code>")
        await c.answer("Ключи отправлены.")

    @dp.callback_query(F.data=="profile")
    async def profile(c:CallbackQuery):
        u=get_user(c.from_user.id,c.from_user.username)
        await c.message.edit_text(f"👤 Профиль\nЮзернейм: @{u['username'] or 'не указан'}\nTelegram ID: <code>{u['uid']}</code>\nБаланс: {fmt(u['balance'],u['currency'])}",
          reply_markup=kb([("Ввести промокод","enterpromo"),("В меню","menu")])); await c.answer()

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
        if not allowed(c.from_user.id,"broadcast"): return await c.answer("Нет прав",show_alert=True)
        await c.message.edit_text("Админ-панель ShadowCheat:",reply_markup=admin_kb()); await c.answer()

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
          "access":"Telegram ID и grant или revoke. Пример: 123456789 grant",
          "balance":"Telegram ID и сумма в рублях (можно отрицательную). Пример: 123456789 500",
          "promo":"balance сумма число_активаций [код] ИЛИ discount процент число_активаций [код]",
          "stock":"Первая строка — период (1/7/14/30/60), далее ключи по одному на строку.",
          "admin":"Telegram ID пользователя для выдачи роли администратора.",
          "rights":"Telegram ID и права через запятую: broadcast,price,access,balance,promo,stock,admins или all."
        }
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

    @dp.message(S.price)
    async def price(m:Message,state:FSMContext):
        if not allowed(m.from_user.id,"price"): return
        try:
            d,v=m.text.split(); d=int(d); v=float(v)
            if d not in DEFAULT or v<=0: raise ValueError()
            DB.execute("UPDATE prices SET rub=? WHERE days=?",(v,d)); DB.commit(); await m.answer("Цена обновлена.")
        except: await m.answer("Формат: 30 550. Доступные периоды: 1, 7, 14, 30, 60.")
        await state.clear()

    @dp.message(S.access)
    async def access(m:Message,state:FSMContext):
        if not allowed(m.from_user.id,"access"): return
        try:
            uid,act=m.text.split(); uid=int(uid)
            if act not in ("grant","revoke"): raise ValueError()
            DB.execute("INSERT INTO users(uid,access) VALUES(?,?) ON CONFLICT(uid) DO UPDATE SET access=excluded.access",(uid,1 if act=="grant" else 0)); DB.commit()
            await m.answer("Доступ обновлён.")
            if act=="grant": await bot.send_message(uid,"Вам выдан доступ к ShadowCheat.",reply_markup=menu(uid))
            else: await bot.send_message(uid,"Доступ к панели отозван.")
        except: await m.answer("Формат: TelegramID grant или TelegramID revoke.")
        await state.clear()

    @dp.message(S.balance)
    async def balance(m:Message,state:FSMContext):
        if not allowed(m.from_user.id,"balance"): return
        try:
            uid,amount=m.text.split(); uid=int(uid); amount=float(amount)
            DB.execute("INSERT INTO users(uid,balance) VALUES(?,?) ON CONFLICT(uid) DO UPDATE SET balance=balance+excluded.balance",(uid,amount)); DB.commit()
            await m.answer("Баланс обновлён.")
            try: await bot.send_message(uid,f"Баланс панели изменён на {amount:g} ₽.")
            except Exception: pass
        except: await m.answer("Формат: TelegramID сумма_в_рублях.")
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
            lines=m.text.strip().splitlines(); d=int(lines[0]); keys=[x.strip() for x in lines[1:] if x.strip()]
            if d not in DEFAULT or not keys: raise ValueError()
            added=0
            for key in keys:
                try: DB.execute("INSERT INTO stock(days,key,added_by) VALUES(?,?,?)",(d,key,m.from_user.id)); added+=1
                except sqlite3.IntegrityError: pass
            DB.commit(); await m.answer(f"Добавлено ключей: {added}, период {d} дней.")
        except: await m.answer("Первая строка — 1/7/14/30/60, далее каждый ключ с новой строки.")
        await state.clear()

    @dp.message(S.admin)
    async def add_admin(m:Message,state:FSMContext):
        if not allowed(m.from_user.id,"admins"): return
        try:
            uid=int(m.text.strip())
            DB.execute("INSERT INTO users(uid,access,role,rights) VALUES(?,1,'admin','broadcast,price,access,balance,promo,stock') ON CONFLICT(uid) DO UPDATE SET access=1,role='admin',rights='broadcast,price,access,balance,promo,stock'",(uid,)); DB.commit()
            await m.answer(f"Пользователь {uid} назначен администратором.")
        except: await m.answer("Введите корректный Telegram ID.")
        await state.clear()

    @dp.message(S.rights)
    async def set_rights(m:Message,state:FSMContext):
        if not allowed(m.from_user.id,"admins"): return
        try:
            uid,rights=m.text.split(maxsplit=1); uid=int(uid)
            DB.execute("UPDATE users SET role='admin',rights=? WHERE uid=?",(rights.replace(" ",""),uid)); DB.commit()
            await m.answer("Права администратора обновлены.")
        except: await m.answer("Формат: TelegramID broadcast,price,stock")
        await state.clear()

    await dp.start_polling(bot)

if __name__=="__main__":
    asyncio.run(main())
