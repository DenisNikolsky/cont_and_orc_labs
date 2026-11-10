from fastapi import FastAPI
from pydantic import BaseModel
import os
import json
import httpx
import redis

app = FastAPI(title="Personal Assistant")

# --- Персональные параметры из окружения ---
OWNER = os.getenv("APP_OWNER", "anonymous")
SECRET_KEY = os.getenv("APP_SECRET", "default_secret")

# --- Redis ---
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
CACHE_TTL = int(os.getenv("CACHE_TTL", "120"))
redis_client = redis.from_url(REDIS_URL, decode_responses=True)


class Note(BaseModel):
    text: str


notes: list[str] = []


# ---------- Базовые эндпоинты ----------

@app.get("/")
async def root():
    return {
        "message": f"👋 Привет, {OWNER}!",
        "service": "personal-assistant",
        "version": "1.0",
        "endpoints": [
            "/me",
            "/notes",
            "/weather/{city}",
            "/secret/{key}",
            "/cache/stats",
        ],
    }


@app.get("/health")
async def health():
    redis_status = "ok"
    try:
        redis_client.ping()
    except Exception as e:
        redis_status = f"unavailable: {type(e).__name__}"
    return {
        "status": "healthy",
        "owner": OWNER,
        "redis": redis_status,
    }


@app.get("/me")
async def me():
    return {
        "owner": OWNER,
        "secret_prefix": SECRET_KEY[:6]
        if SECRET_KEY != "default_secret"
        else "NOT_SET",
    }


@app.get("/secret/{key}")
async def secret(key: str):
    if key == SECRET_KEY:
        return {
            "flag": f"LAB2_SUCCESS_{OWNER.upper()}",
            "message": "The secret key is correct!",
        }
    return {
        "error": "The secret key is incorrect",
        "hint": "Check the APP_SECRET environment variable",
    }


# ---------- Погода через wttr.in с кэшированием в Redis ----------

# Коды World Weather Online (WWO), которые использует wttr.in.
# Нужны как fallback, если weatherDesc придёт на английском.
WWO_CODES: dict[int, str] = {
    113: "☀️ Ясно",
    116: "🌤 Переменная облачность",
    119: "☁️ Облачно",
    122: "☁️ Пасмурно",
    143: "🌫 Туман",
    176: "🌦 Возможен дождь",
    179: "🌨 Возможен снег",
    182: "🌨 Возможен мокрый снег",
    185: "🌧 Возможна морось",
    200: "⛈ Возможна гроза",
    227: "🌨 Метель",
    230: "❄️ Сильная метель",
    248: "🌫 Туман",
    260: "🌫 Ледяной туман",
    263: "🌦 Слабая морось",
    266: "🌦 Морось",
    281: "🌧 Ледяная морось",
    284: "🌧 Сильная ледяная морось",
    293: "🌦 Небольшой дождь",
    296: "🌦 Лёгкий дождь",
    299: "🌧 Умеренный дождь",
    302: "🌧 Дождь",
    305: "🌧 Сильный дождь",
    308: "🌧 Очень сильный дождь",
    311: "🌧 Ледяной дождь",
    314: "🌧 Сильный ледяной дождь",
    317: "🌨 Мокрый снег",
    320: "🌨 Сильный мокрый снег",
    323: "🌨 Небольшой снег",
    326: "🌨 Лёгкий снег",
    329: "❄️ Умеренный снег",
    332: "❄️ Снег",
    335: "❄️ Сильный снег",
    338: "❄️ Очень сильный снег",
    350: "🌧 Ледяной град",
    353: "🌦 Небольшой ливень",
    356: "🌧 Сильный ливень",
    359: "⛈ Проливной ливень",
    362: "🌨 Слабый мокрый снег",
    365: "🌨 Сильный мокрый снег",
    368: "🌨 Небольшой снегопад",
    371: "❄️ Сильный снегопад",
    374: "🌧 Небольшой град",
    377: "🌧 Сильный град",
    386: "⛈ Гроза с дождём",
    389: "⛈ Сильная гроза с дождём",
    392: "⛈ Гроза со снегом",
    395: "⛈ Сильная гроза со снегом",
}


def _wttr_value(obj, key: str, default=None):
    """Утилита для безопасного извлечения из структур wttr.in.

    wttr.in часто возвращает поля-массивы: {"areaName": [{"value": "Moscow"}]}.
    """
    try:
        value = obj.get(key, default)
        if isinstance(value, list) and value:
            value = value[0]
        if isinstance(value, dict):
            value = value.get("value", default)
        return value
    except Exception:
        return default


@app.get("/weather/{city}")
async def weather(city: str):
    cache_key = f"weather:{OWNER}:{city.lower()}"

    # 1. Пробуем отдать из кэша
    try:
        cached = redis_client.get(cache_key)
        if cached:
            data = json.loads(cached)
            data["source"] = "cache"
            return data
    except Exception:
        # Redis недоступен — молча идём в API
        pass

    # 2. Кэша нет — идём в wttr.in
    try:
        transport = httpx.AsyncHTTPTransport(local_address="0.0.0.0")
        async with httpx.AsyncClient(
            timeout=15.0,
            transport=transport,
            follow_redirects=True,
        ) as client:
            resp = await client.get(
                f"https://wttr.in/{city}",
                params={"format": "j1", "lang": "ru"},
            )

            if resp.status_code != 200:
                return {
                    "error": f"wttr.in returned HTTP {resp.status_code} for «{city}»"
                }

            data = resp.json()

            current_list = data.get("current_condition") or []
            area_list = data.get("nearest_area") or []

            if not current_list:
                return {"error": f"No weather data for city «{city}»"}

            current = current_list[0]
            area = area_list[0] if area_list else {}

            # Название города и страна — из nearest_area
            city_name = _wttr_value(area, "areaName", city) or city
            country = _wttr_value(area, "country", "") or ""

            # Координаты
            try:
                lat = float(area.get("latitude", 0))
                lon = float(area.get("longitude", 0))
            except (TypeError, ValueError):
                lat, lon = 0.0, 0.0

            # Описание погоды: пробуем weatherDesc (русский при lang=ru),
            # иначе — по коду WWO из словаря
            condition = _wttr_value(current, "weatherDesc", None)
            if not condition:
                try:
                    code_int = int(current.get("weatherCode", -1))
                except (TypeError, ValueError):
                    code_int = -1
                condition = WWO_CODES.get(code_int, f"Code {code_int}")

            # Числовые поля (wttr.in отдаёт их строками)
            try:
                temp_c = float(current.get("temp_C", 0))
            except (TypeError, ValueError):
                temp_c = 0.0
            try:
                humidity = int(current.get("humidity", 0))
            except (TypeError, ValueError):
                humidity = 0
            try:
                wind = float(current.get("windspeedKmph", 0))
            except (TypeError, ValueError):
                wind = 0.0

            result = {
                "city": city_name,
                "country": country,
                "coordinates": {"lat": lat, "lon": lon},
                "temperature_c": temp_c,
                "humidity_pct": humidity,
                "wind_km_h": wind,
                "condition": condition,
                "source": "api",
            }

            # 3. Сохраняем в кэш
            try:
                redis_client.setex(
                    cache_key,
                    CACHE_TTL,
                    json.dumps(result, ensure_ascii=False),
                )
            except Exception:
                pass

            return result

    except Exception as e:
        return {"error": f"Failed to get weather: {type(e).__name__}: {e}"}


# ---------- Статистика кэша ----------

@app.get("/cache/stats")
async def cache_stats():
    keys = redis_client.keys(f"weather:{OWNER}:*")
    return {
        "owner": OWNER,
        "ttl_seconds": CACHE_TTL,
        "cached_count": len(keys),
        "cached_cities": sorted(k.split(":")[-1] for k in keys),
    }


# ---------- Заметки ----------

@app.post("/notes")
async def create_note(note: Note):
    notes.append(note.text)
    return {"status": "saved", "note_id": len(notes) - 1, "total": len(notes)}


@app.get("/notes")
async def list_notes():
    return {"notes": notes, "count": len(notes)}
