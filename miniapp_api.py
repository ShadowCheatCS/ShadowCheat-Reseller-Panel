import hashlib, hmac, json, time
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
            resp = await handler(req)
        origin = req.headers.get("Origin")
        if origin == "https://shadowcheatcs.github.io":
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Vary"] = "Origin"
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
            resp.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
            resp.headers["Access-Control-Max-Age"] = "86400"
        return resp

    app=web.Application(middlewares=[cors])
    def auth(req):
        raw=req.headers.get("Authorization","")
        if not raw.startswith("tma "): return None
        return validate_init_data(raw[4:],token)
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
                items.append({"days":int(p["days"]),"price":round(float(p["rub"])/divisor,2),"stock":int(count)})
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
        u=auth(req)
        if not u: raise web.HTTPUnauthorized()
        uid=int(u["id"]); row=db.execute("SELECT * FROM users WHERE uid=?",(uid,)).fetchone()
        if not row or not row["access"]: raise web.HTTPForbidden()
        try:
            body=await req.json(); days=int(body.get("days")); qty=int(body.get("qty"))
        except Exception: raise web.HTTPBadRequest(text="Invalid request")
        if days not in (1,7,14,30,60) or not 1<=qty<=100: raise web.HTTPBadRequest(text="Invalid quantity or period")
        cur=db.execute("SELECT rub FROM prices WHERE days=?",(days,)).fetchone()
        if not cur: raise web.HTTPBadRequest(text="Unknown tariff")
        discount=db.execute("SELECT percent FROM discounts WHERE uid=?",(uid,)).fetchone()
        unit=cur["rub"]*(1-discount["percent"]/100) if discount else cur["rub"]
        total=unit*qty
        db.execute("BEGIN IMMEDIATE")
        try:
            fresh=db.execute("SELECT balance,currency,access FROM users WHERE uid=?",(uid,)).fetchone()
            stock=db.execute("SELECT id,key FROM stock WHERE days=? ORDER BY id LIMIT ?",(days,qty)).fetchall()
            if not fresh or not fresh["access"]: raise ValueError("Access denied")
            if len(stock)<qty: raise ValueError("Not enough keys in stock")
            if fresh["balance"]<total: raise ValueError("Insufficient balance")
            keys=[x["key"] for x in stock]
            db.execute("DELETE FROM stock WHERE id IN (%s)" % ",".join("?"*qty),[x["id"] for x in stock])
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
                            f"🔥 ShadowCheat\n⏳ Срок: {days} дней\n🔢 Количество: {qty}\n"
                            f"💳 Списано: <b>{amount}</b>\n\n🔑 <b>Ваши ключи:</b>\n{key_lines}")
                    await bot.send_message(uid,notice)
                except Exception as notify_error:
                    print("MINIAPP BOT NOTIFICATION ERROR:",repr(notify_error),flush=True)
            return web.json_response({"ok":True,"days":days,"qty":qty,"charged":round(total/(fx if fresh["currency"]=="USD" else 1),2),"currency":fresh["currency"],"keys":keys})
        except ValueError as e:
            db.rollback(); raise web.HTTPConflict(text=str(e))
        except Exception:
            db.rollback(); raise
    app.router.add_get("/api/me",me)
    app.router.add_get("/api/catalog",catalog)
    app.router.add_get("/api/purchases",history)
    app.router.add_post("/api/purchase",purchase)
    return app
