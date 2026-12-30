import hashlib, hmac, json, time, secrets, os, asyncio
from aiohttp import ClientSession, ClientTimeout
from urllib.parse import parse_qsl
from aiohttp import web

def validate_init_data(raw, token):
    if not raw or len(raw)>10000: return None
    data=dict(parse_qsl(raw,keep_blank_values=True))
    received=data.pop("hash",None)
    if not received: return None
    check="\n".join(f"{k}={v}" for k,v in sorted(data.items()))
    secret=hmac.new(b"WebAppData",token.encode(),hashlib.sha256).digest()
    expected=hmac.new(secret,check.encode(),hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected,received): return None
    try:
        if abs(time.time()-int(data.get("auth_date","0")))>86400: return None
        user=json.loads(data["user"])
        return user if isinstance(user,dict) and user.get("id") else None
    except Exception: return None

def create_app(db, token, fx, bot=None):
    @web.middleware
    async def cors(req, handler):
        if req.method == "OPTIONS":
            resp = web.Response(status=204)
        else:
            try:
                resp = await handler(req)
            except web.HTTPException as exc:
                resp = exc
        origin = req.headers.get("Origin")
        if origin == "https://shadowcheatcs.github.io":
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Vary"] = "Origin"
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
            resp.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
            resp.headers["Access-Control-Max-Age"] = "86400"
        return resp

    app=web.Application(middlewares=[cors])
    db.execute("CREATE TABLE IF NOT EXISTS soft_status(product TEXT PRIMARY KEY, status TEXT NOT NULL)")
    token_cols=[r["name"] for r in db.execute("PRAGMA table_info(api_tokens)")] if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='api_tokens'").fetchone() else []
    if token_cols and "product" not in token_cols:
        db.execute("ALTER TABLE api_tokens RENAME TO api_tokens_legacy")
        db.execute("CREATE TABLE api_tokens(uid INTEGER NOT NULL, product TEXT NOT NULL, digest TEXT NOT NULL, created INTEGER NOT NULL, PRIMARY KEY(uid,product))")
        db.execute("INSERT OR IGNORE INTO api_tokens(uid,product,digest,created) SELECT uid,'counterflame',digest,created FROM api_tokens_legacy")
        db.execute("DROP TABLE api_tokens_legacy")
    else:
        db.execute("CREATE TABLE IF NOT EXISTS api_tokens(uid INTEGER NOT NULL, product TEXT NOT NULL, digest TEXT NOT NULL, created INTEGER NOT NULL, PRIMARY KEY(uid,product))")
    db.commit()
    reset_lock=asyncio.Lock()
    def auth(req):
        raw=req.headers.get("Authorization","")
        if not raw.startswith("tma "): return None
        return validate_init_data(raw[4:],token)
    def token_auth(req):
        raw=req.headers.get("Authorization","")
        if not raw.startswith("Bearer "): return None
        digest=hashlib.sha256(raw[7:].encode()).hexdigest()
        row=db.execute("SELECT t.uid,t.product FROM api_tokens t JOIN users u ON u.uid=t.uid WHERE t.digest=? AND u.access=1",(digest,)).fetchone()
        return {"id":row["uid"],"product":row["product"]} if row else None

    async def rotate_token(req):
        u=auth(req)
        if not u: raise web.HTTPUnauthorized()
        row=db.execute("SELECT access FROM users WHERE uid=?",(int(u["id"]),)).fetchone()
        if not row or not row["access"]: raise web.HTTPForbidden()
        body=await req.json()
        product=body.get("product")
        if product not in ("counterflame","oxide_lite"): raise web.HTTPBadRequest(text="Invalid product")
        if body.get("revoke"):
            db.execute("DELETE FROM api_tokens WHERE uid=? AND product=?",(u["id"],product))
            db.commit()
            return web.json_response({"ok":True,"revoked":True})
        value="sc_"+secrets.token_urlsafe(32)
        digest=hashlib.sha256(value.encode()).hexdigest()
        db.execute("INSERT OR REPLACE INTO api_tokens(uid,product,digest,created) VALUES(?,?,?,?)",(u["id"],product,digest,int(time.time())))
        db.commit()
        return web.json_response({"ok":True,"token":value,"product":product},headers={"Cache-Control":"no-store"})

    async def token_status(req):
        u=auth(req)
        if not u: raise web.HTTPUnauthorized()
        product=req.query.get("product","")
        if product not in ("counterflame","oxide_lite"): raise web.HTTPBadRequest(text="Specify product")
        row=db.execute("SELECT created FROM api_tokens WHERE uid=? AND product=?",(u["id"],product)).fetchone()
        return web.json_response({"active":bool(row),"created":row["created"] if row else None,"product":product})

    async def api_purchase(req):
        u=token_auth(req)
        if not u: raise web.HTTPUnauthorized()
        req["api_user"]=u
        return await purchase(req)

    async def api_reset(req):
        u=token_auth(req)
        if not u: raise web.HTTPUnauthorized()
        try:
            body=await req.json()
            key=body["key"]
            if not isinstance(key,str) or not key or len(key)>200: raise ValueError()
        except (ValueError,KeyError,TypeError):
            raise web.HTTPBadRequest(text="Invalid key")
        # Only keys issued to this account may be reset.
        owned=any(key in row["keys"].splitlines() for row in db.execute("SELECT keys FROM issued WHERE uid=?",(u["id"],)))
        if not owned: raise web.HTTPForbidden(text="Key does not belong to this account")
        api_key=os.getenv("MODKEY_API_KEY","").strip()
        soft_id=os.getenv("MODKEY_SOFT_ID","24").strip()
        if not api_key or not soft_id.isdigit(): raise web.HTTPServiceUnavailable(text="ModKey not configured")
        async with reset_lock:
            try:
                async with ClientSession(timeout=ClientTimeout(total=20)) as session:
                    async with session.post("https://mod.wtf/api/v2/action",json={"api_key":api_key,"method":"reset-key-hwid","soft_id":int(soft_id),"key":key}) as response:
                        data=await response.json(content_type=None)
                        if response.status!=200 or not isinstance(data,dict) or data.get("ok") is False or data.get("success") is False or data.get("error"):
                            raise web.HTTPBadGateway(text="ModKey rejected reset")
            except web.HTTPException: raise
            except Exception: raise web.HTTPBadGateway(text="ModKey unavailable; reset result may be unknown")
        return web.json_response({"ok":True})

    async def me(req):
        u=auth(req)
        if not u: raise web.HTTPUnauthorized(text="Invalid Telegram session")
        row=db.execute("SELECT uid,username,first_name,access,role,balance,currency FROM users WHERE uid=?",(int(u["id"]),)).fetchone()
        if not row or not row["access"]: raise web.HTTPForbidden(text="Access not granted")
        return web.json_response({"id":row["uid"],"name":row["first_name"] or u.get("first_name",""),"username":row["username"] or u.get("username",""),"balance":round(row["balance"]/(fx if row["currency"]=="USD" else 1),2),"currency":row["currency"],"access":bool(row["access"])})
    async def catalog(req):
        u=auth(req)
        if not u: raise web.HTTPUnauthorized(text="Telegram authorization missing or expired")
        user=db.execute("SELECT access,currency FROM users WHERE uid=?",(int(u["id"]),)).fetchone()
        if not user or not user["access"]: raise web.HTTPForbidden(text="Access not granted")
        try:
            items=[]
            divisor=fx if user["currency"]=="USD" else 1
            for p in db.execute("SELECT days,rub FROM prices ORDER BY days").fetchall():
                count=db.execute("SELECT COUNT(*) AS n FROM stock WHERE days=?",(p["days"],)).fetchone()["n"]
                items.append({"days":int(p["days"]),"price":round(float(p["rub"])/divisor,2),"stock":int(count),"product":"counterflame"})
            for p in db.execute("SELECT days,rub FROM oxide_prices ORDER BY days").fetchall():
                d=int(p["days"]); rub=float(p["rub"])
                count=db.execute("SELECT COUNT(*) n FROM oxide_stock WHERE days=?",(d,)).fetchone()["n"]
                items.append({"days":d,"price":round(rub/divisor,2),"stock":count,"product":"oxide_lite"})
            return web.json_response({"items":items})
        except Exception as e:
            print("MINIAPP CATALOG ERROR:",repr(e),flush=True)
            raise web.HTTPInternalServerError(text="Catalog error: "+str(e)[:300])
    async def history(req):
        u=auth(req)
        if not u: raise web.HTTPUnauthorized()
        uid=int(u["id"]); row=db.execute("SELECT access FROM users WHERE uid=?",(uid,)).fetchone()
        if not row or not row["access"]: raise web.HTTPForbidden()
        out=[]
        for p in db.execute("SELECT id,days,qty,total,created FROM purchases WHERE uid=? ORDER BY id DESC LIMIT 50",(uid,)):
            keys=db.execute("SELECT keys FROM issued WHERE uid=? ORDER BY id DESC LIMIT 50",(uid,)).fetchall()
            out.append({"id":p["id"],"days":p["days"],"qty":p["qty"],"total":round(p["total"]/fx,2),"date":p["created"]})
        return web.json_response({"items":out})
    async def purchase(req):
        u=req.get("api_user") or auth(req)
        if not u: raise web.HTTPUnauthorized()
        uid=int(u["id"]); row=db.execute("SELECT * FROM users WHERE uid=?",(uid,)).fetchone()
        if not row or not row["access"]: raise web.HTTPForbidden()
        try:
            body=await req.json(); days=int(body.get("days")); qty=int(body.get("qty")); product=body.get("product","counterflame")
        except Exception: raise web.HTTPBadRequest(text="Invalid request")
        if days not in (1,7,14,30,60) or not 1<=qty<=100: raise web.HTTPBadRequest(text="Invalid quantity or period")
        if product not in ("counterflame","oxide_lite"): raise web.HTTPBadRequest(text="Unknown product")
        if req.get("api_user") and req["api_user"]["product"] != product: raise web.HTTPForbidden(text="This API token is not authorized for this product")
        if product=="oxide_lite":
            cur=db.execute("SELECT rub FROM oxide_prices WHERE days=?",(days,)).fetchone()
        else: cur=db.execute("SELECT rub FROM prices WHERE days=?",(days,)).fetchone()
        if not cur: raise web.HTTPBadRequest(text="Unknown tariff")
        discount=db.execute("SELECT percent FROM discounts WHERE uid=?",(uid,)).fetchone()
        unit=cur["rub"]*(1-discount["percent"]/100) if discount else cur["rub"]
        total=unit*qty
        db.execute("BEGIN IMMEDIATE")
        try:
            fresh=db.execute("SELECT balance,currency,access FROM users WHERE uid=?",(uid,)).fetchone()
            stock_table="oxide_stock" if product=="oxide_lite" else "stock"
            stock=db.execute("SELECT id,key FROM "+stock_table+" WHERE days=? ORDER BY id LIMIT ?",(days,qty)).fetchall()
            if not fresh or not fresh["access"]: raise ValueError("Access denied")
            if len(stock)<qty: raise ValueError("Not enough keys in stock")
            if fresh["balance"]<total: raise ValueError("Insufficient balance")
            keys=[x["key"] for x in stock]
            db.execute("DELETE FROM "+stock_table+" WHERE id IN (%s)" % ",".join("?"*qty),[x["id"] for x in stock])
            db.execute("UPDATE users SET balance=balance-? WHERE uid=?",(total,uid))
            db.execute("INSERT INTO purchases(uid,days,qty,total,created) VALUES(?,?,?,?,?)",(uid,days,qty,total,__import__("datetime").datetime.utcnow().isoformat()))
            db.execute("INSERT INTO issued(uid,keys) VALUES(?,?)",(uid,"\n".join(keys)))
            if discount:
                db.execute("UPDATE promos SET uses=uses-1 WHERE code=?",(discount["code"],))
                db.execute("DELETE FROM discounts WHERE uid=?",(uid,))
            db.commit()
            if bot is not None:
                try:
                    import html
                    key_lines="\n".join(f"{i}. <code>{html.escape(str(key))}</code>" for i,key in enumerate(keys,1))
                    charged=round(total/(fx if fresh["currency"]=="USD" else 1),2)
                    currency=fresh["currency"]
                    amount=f"{charged:.2f} ₽" if currency=="RUB" else f"${charged:.2f}"
                    notice=(f"🎉 <b>Покупка через Mini App оформлена!</b>\n\n"
                            f"🔥 {'Oxide Android • Lite' if product=='oxide_lite' else 'CounterFlame'}\n⏳ Срок: {days} дней\n🔢 Количество: {qty}\n"
                            f"💳 Списано: <b>{amount}</b>\n\n🔑 <b>Ваши ключи:</b>\n{key_lines}")
                    await bot.send_message(uid,notice)

                    # Notify every configured owner about the completed sale.
                    owner_ids = {
                        int(value.strip())
                        for value in os.getenv("OWNER_IDS", "6780071717").split(",")
                        if value.strip().isdigit()
                    }
                    buyer_name = html.escape(str(row["first_name"] or "Без имени"))
                    buyer_username = str(row["username"] or "").strip()
                    buyer_label = f"@{html.escape(buyer_username)}" if buyer_username else "не указан"
                    category = "Oxide Android • Lite" if product == "oxide_lite" else "CounterFlame"
                    owner_notice = (
                        "🛒 <b>Новая покупка ключей!</b>\n\n"
                        f"👤 Покупатель: <b>{buyer_name}</b>\n"
                        f"🔗 Username: {buyer_label}\n"
                        f"🆔 Telegram ID: <code>{uid}</code>\n"
                        f"📦 Категория: <b>{category}</b>\n"
                        f"⏳ Период: <b>{days} дн.</b>\n"
                        f"🔢 Количество ключей: <b>{qty}</b>\n"
                        f"💳 Сумма: <b>{amount}</b>"
                    )
                    for owner_id in owner_ids:
                        try:
                            await bot.send_message(owner_id, owner_notice)
                        except Exception as owner_notify_error:
                            print(f"OWNER SALE NOTIFICATION ERROR ({owner_id}):", repr(owner_notify_error), flush=True)
                except Exception as notify_error:
                    print("MINIAPP BOT NOTIFICATION ERROR:",repr(notify_error),flush=True)
            return web.json_response({"ok":True,"days":days,"qty":qty,"charged":round(total/(fx if fresh["currency"]=="USD" else 1),2),"currency":fresh["currency"],"keys":keys})
        except ValueError as e:
            db.rollback(); raise web.HTTPConflict(text=str(e))
        except Exception:
            db.rollback(); raise
    async def software_status(req):
        user=auth(req)
        if not user:
            raise web.HTTPUnauthorized()
        row=db.execute("SELECT access FROM users WHERE uid=?",(int(user["id"]),)).fetchone()
        if not row or not row["access"]:
            raise web.HTTPForbidden()
        rows=db.execute("SELECT product,status FROM soft_status").fetchall()
        return web.json_response({"statuses":{item["product"]:item["status"] for item in rows}})

    app.router.add_get("/api/token",token_status)
    app.router.add_post("/api/token",rotate_token)
    app.router.add_post("/v1/keys",api_purchase)
    app.router.add_post("/v1/keys/reset",api_reset)
    app.router.add_get("/api/me",me)
    app.router.add_get("/api/software-status",software_status)
    app.router.add_get("/api/catalog",catalog)
    app.router.add_get("/api/purchases",history)
    app.router.add_post("/api/purchase",purchase)
    return app
