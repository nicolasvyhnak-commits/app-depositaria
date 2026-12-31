"""Cartera PPI: servicio de SOLO LECTURA. Las credenciales vienen de variables de entorno."""
import os, secrets, time, threading, traceback, logging, hmac, hashlib
from typing import Optional
from fastapi import FastAPI, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, FileResponse, Response
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from ppi_client.ppi import PPI

HERE = os.path.dirname(os.path.abspath(__file__))
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
basic = HTTPBasic(auto_error=False)
COOKIE = "cartera_sesion"
_fails = []
lock = threading.Lock()
_ppi = {"c": None, "t": 0}

log = logging.getLogger("uvicorn.error")

def safe(e):
    t = f"{type(e).__name__}: {e}"
    for k in ("PPI_PUBLIC_KEY", "PPI_PRIVATE_KEY", "APP_PASSWORD"):
        v = os.environ.get(k)
        if v: t = t.replace(v, "***")
    return t[:300]

def need(name):
    v = os.environ.get(name)
    if not v:
        raise HTTPException(500, f"Falta la variable {name} en Render")
    return v

def token():
    return hmac.new(need("APP_PASSWORD").encode(), b"cartera-ppi-sesion", hashlib.sha256).hexdigest()

def is_authed(request: Request, cred=None):
    c = request.cookies.get(COOKIE)
    if c and hmac.compare_digest(c.encode("utf-8", "ignore"), token().encode()):
        return True
    if cred is not None:
        return secrets.compare_digest(cred.password.encode(), need("APP_PASSWORD").encode())
    return False

def auth(request: Request, cred: Optional[HTTPBasicCredentials] = Depends(basic)):
    if not is_authed(request, cred):
        raise HTTPException(401, "Necesitás iniciar sesión")

@app.post("/login")
async def login(request: Request):
    now = time.time()
    _fails[:] = [t for t in _fails if now - t < 60]
    if len(_fails) >= 8:
        raise HTTPException(429, "Demasiados intentos. Esperá un minuto.")
    try:
        body = await request.json()
        pw = str(body.get("password", ""))
    except Exception:
        pw = ""
    if not secrets.compare_digest(pw.encode(), need("APP_PASSWORD").encode()):
        _fails.append(now)
        raise HTTPException(401, "Contraseña incorrecta")
    r = JSONResponse({"ok": True})
    r.set_cookie(COOKIE, token(), max_age=60*60*24*365, httponly=True, secure=True, samesite="lax")
    return r

@app.get("/manifest.webmanifest")
def manifest():
    return JSONResponse({"name": "Mi Cartera PPI", "short_name": "Cartera", "start_url": "/", "display": "standalone",
        "background_color": "#F2F4F7", "theme_color": "#1B4FD6",
        "icons": [{"src": "/icon.png", "sizes": "512x512", "type": "image/png"}]},
        media_type="application/manifest+json")

@app.get("/icon.png")
def icon():
    return FileResponse(os.path.join(HERE, "icon.png"), media_type="image/png")

def client():
    with lock:
        if _ppi["c"] is None or time.time() - _ppi["t"] > 40 * 60:
            c = PPI(sandbox=False)
            c.account.login_api(need("PPI_PUBLIC_KEY"), need("PPI_PRIVATE_KEY"))
            _ppi["c"], _ppi["t"] = c, time.time()
        return _ppi["c"]

def jsonable(o):
    if isinstance(o, dict): return {k: jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)): return [jsonable(v) for v in o]
    if hasattr(o, "__dict__"): return jsonable(vars(o))
    return o

@app.get("/health")
def health(): return {"ok": True}

@app.get("/api/posiciones", dependencies=[Depends(auth)])
def posiciones():
    try:
        d = jsonable(client().account.get_balance_and_positions(need("PPI_ACCOUNT")))
        threading.Thread(target=tj_publicar, args=(d,), daemon=True).start()
        return d
    except HTTPException: raise
    except Exception as e:
        _ppi["c"] = None
        log.error("PPI error: %s\n%s", safe(e), "".join(traceback.format_exc().splitlines(True)[-6:]))
        raise HTTPException(502, "PPI respondió con error: " + safe(e))

@app.get("/api/saldos", dependencies=[Depends(auth)])
def saldos():
    try:
        return jsonable(client().account.get_available_balance(need("PPI_ACCOUNT")))
    except HTTPException: raise
    except Exception as e:
        _ppi["c"] = None
        log.error("PPI error: %s\n%s", safe(e), "".join(traceback.format_exc().splitlines(True)[-6:]))
        raise HTTPException(502, "PPI respondió con error: " + safe(e))

import re
from datetime import datetime, timedelta

@app.get("/api/movimientos", dependencies=[Depends(auth)])
def movimientos():
    try:
        from ppi_client.models.account_movements import AccountMovements
        hoy = datetime.now()
        res = jsonable(client().account.get_movements(AccountMovements(need("PPI_ACCOUNT"), hoy - timedelta(days=365), hoy, None)))
        first = res[0] if isinstance(res, list) and res else (res if isinstance(res, dict) else None)
        log.info("movimientos: tipo=%s n=%s claves=%s", type(res).__name__, len(res) if hasattr(res, "__len__") else "?", sorted(first.keys()) if isinstance(first, dict) else None)
        return res
    except HTTPException: raise
    except Exception as e:
        log.error("PPI movimientos error: %s", safe(e))
        raise HTTPException(502, "PPI respondió con error: " + safe(e))

@app.get("/api/precio/{ticker}", dependencies=[Depends(auth)])
def precio(ticker: str):
    if not re.fullmatch(r"[A-Za-z0-9.\-]{1,12}", ticker):
        raise HTTPException(400, "Código inválido")
    try:
        return jsonable(client().marketdata.current(ticker.upper(), "CEDEARS", "A-48HS"))
    except HTTPException: raise
    except Exception as e:
        raise HTTPException(502, "PPI respondió con error: " + safe(e))

@app.get("/api/analisis/{ticker}", dependencies=[Depends(auth)])
def analisis(ticker: str):
    if not re.fullmatch(r"[A-Za-z0-9.\-]{1,10}", ticker):
        raise HTTPException(400, "Código inválido")
    try:
        import analisis as an
        return an.analizar(ticker)
    except Exception as e:
        log.error("analisis %s: %s", ticker, safe(e))
        raise HTTPException(502, "No pude traer datos de " + ticker.upper() + " ahora (" + type(e).__name__ + "). Si sigue pasando, avisale a Claude.")

def _probe():
    """Al arrancar, anota en el log qué fuentes de datos responden desde este servidor."""
    time.sleep(5)
    try:
        import analisis as an
        for nombre, fn in (("yahoo-precios", an._yahoo_history), ("stooq-precios", an._stooq_history)):
            try:
                h = fn("NVDA"); log.info("PROBE %s OK (%d ruedas, ultimo %.2f)", nombre, len(h["close"]), h["close"][-1])
            except Exception as e:
                log.info("PROBE %s FALLA: %s", nombre, safe(e))
        if an._fmp_key():
            for nombre, fn in (("fmp-precios", an._fmp_history), ("fmp-fundamentales", an._fmp_fundamentals)):
                try:
                    r = fn("NVDA"); log.info("PROBE %s OK %s", nombre, {k: v for k, v in r.items() if k not in ("ts", "close", "vol")} if "close" in r else {k: v for k, v in r.items() if v is not None})
                except Exception as e:
                    log.info("PROBE %s FALLA: %s", nombre, safe(e))
        try:
            f = an.fetch_fundamentals("NVDA"); log.info("PROBE fundamentales OK (%s)", {k: v for k, v in f.items() if v is not None and k in ("fpe", "margin", "rev_g")})
        except Exception as e:
            log.info("PROBE yahoo-fundamentales FALLA: %s", safe(e))
    except Exception as e:
        log.info("PROBE error: %s", safe(e))

threading.Thread(target=_probe, daemon=True).start()

# ===== Resumen para Mis tarjetas =====
# Deja en la base de Mis tarjetas una foto de lo invertido (sin claves ni números de cuenta).
# Solo escribe si está la variable TJ_CLAVE; el pedido público no devuelve datos, solo actualiza la foto.
import json, urllib.request
TJ_URL = "https://irvvdmsvksjfojtwegff.supabase.co/rest/v1/rpc/tj_guardar_inversiones"
TJ_KEY = "sb_publishable_n2UGf82BOx_fAf4ZEp7E6A_Kmr5xBya"
TJ_ORIGEN = "https://mis-tarjetas.onrender.com"
_tj = {"t": 0, "res": None}

def _foto(d):
    def es_usd(c): c = str(c or "").lower(); return "dolar" in c or "usd" in c
    items = []
    for g in (d.get("groupedInstruments") or []):
        for i in (g.get("instruments") or []):
            if not (i.get("quantity") or 0) and not (i.get("amount") or 0): continue
            items.append({"ticker": i.get("ticker"), "desc": i.get("description") or "", "grupo": g.get("name") or "",
                          "moneda": "USD" if es_usd(i.get("currency")) else "ARS",
                          "cantidad": i.get("quantity") or 0, "monto": i.get("amount") or 0})
    efectivo = []
    for g in (d.get("groupedAvailability") or []):
        for a in (g.get("availability") or []):
            if a.get("settlement") == "INMEDIATA" and (a.get("amount") or 0) > 0:
                efectivo.append({"moneda": "USD" if a.get("symbol") == "USD" else "ARS", "monto": a.get("amount")})
    return {"items": items, "efectivo": efectivo, "fuente": "PPI"}

def tj_publicar(d=None):
    clave = os.environ.get("TJ_CLAVE")
    if not clave: return "sin_clave"
    with lock:
        if time.time() - _tj["t"] < 10 * 60: return _tj["res"] or "reciente"
        _tj["t"] = time.time()
    try:
        if d is None: d = jsonable(client().account.get_balance_and_positions(need("PPI_ACCOUNT")))
        body = json.dumps({"p_clave": clave, "p_datos": _foto(d)}).encode()
        req = urllib.request.Request(TJ_URL, data=body, method="POST", headers={"apikey": TJ_KEY, "Authorization": "Bearer " + TJ_KEY, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            res = json.loads(r.read().decode() or '""')
        _tj["res"] = res
        log.info("Mis tarjetas: foto de inversiones %s", res)
        return res
    except Exception as e:
        _tj["t"] = 0
        log.error("Mis tarjetas: no pude guardar la foto: %s", safe(e))
        return "error"

def _cors(r):
    r.headers["Access-Control-Allow-Origin"] = TJ_ORIGEN
    r.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
    return r

@app.options("/api/publicar-ahorros")
def publicar_opt(): return _cors(Response(status_code=204))

@app.post("/api/publicar-ahorros")
def publicar_ahorros():
    return _cors(JSONResponse({"resultado": tj_publicar()}))

LOGIN = """<!doctype html><html lang=es><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name=apple-mobile-web-app-capable content=yes><meta name=mobile-web-app-capable content=yes><meta name=apple-mobile-web-app-title content="Mi Cartera">
<link rel=manifest href=/manifest.webmanifest><link rel=apple-touch-icon href=/icon.png><meta name=theme-color content="#1B4FD6"><title>Mi Cartera PPI</title>
<style>:root{--bg:#F2F4F7;--ink:#101A24;--s:#fff;--line:#D7DDE5;--acc:#1B4FD6}@media(prefers-color-scheme:dark){:root{--bg:#0C1218;--ink:#E7EDF3;--s:#141C25;--line:#25303C;--acc:#7AA2FF}}
body{margin:0;background:var(--bg);color:var(--ink);font:16px system-ui,-apple-system,sans-serif;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:16px}
form{width:100%;max-width:360px;background:var(--s);border:1px solid var(--line);border-radius:12px;padding:20px;display:flex;flex-direction:column;gap:12px}
h1{margin:0;font-size:22px}input,button{font:inherit;font-size:16px;padding:12px;border-radius:8px;border:1px solid var(--line);min-height:44px;background:var(--bg);color:var(--ink)}
button{background:var(--acc);color:#fff;border-color:var(--acc);font-weight:600}#e{color:#BF3126;min-height:20px;margin:0;font-size:14px}</style>
<form id=f><h1>Mi Cartera PPI</h1><input id=p type=password placeholder="Contraseña" autocomplete=current-password autofocus><p id=e></p><button>Entrar</button></form>
<script>f.onsubmit=function(ev){ev.preventDefault();e.textContent='';fetch('/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:p.value})})
.then(function(r){if(r.ok)location.reload();else return r.json().then(function(d){e.textContent=d.detail||'Error'})}).catch(function(){e.textContent='No hay conexión'})}</script></html>"""

@app.get("/", response_class=HTMLResponse)
def home(request: Request, cred: Optional[HTTPBasicCredentials] = Depends(basic)):
    if not is_authed(request, cred):
        return LOGIN
    return open(os.path.join(HERE, "index.html"), encoding="utf-8").read()
