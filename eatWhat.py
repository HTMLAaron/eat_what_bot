import os
import re
import random
import logging
from logging.handlers import RotatingFileHandler
import tempfile
from urllib.parse import quote, quote_plus, urlparse
import html
import json

import requests
from telegram import (
    Update,
    BotCommand,
    KeyboardButton,
    ReplyKeyboardMarkup,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
    ContextTypes,
)

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
DEEPSEEK_API_URL = "https://api.deepseek.com/chat/completions"
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")

LOG_DIRECTORY = os.getenv(
    "EATWHAT_LOG_DIRECTORY",
    os.path.join(tempfile.gettempdir(), "EatWhatLog"),
)
LOG_FILE = os.path.join(LOG_DIRECTORY, "eatWhat.log")

os.makedirs(LOG_DIRECTORY, exist_ok=True)
formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
console_handler = logging.StreamHandler()
console_handler.setLevel(logging.INFO)
console_handler.setFormatter(formatter)
file_handler = RotatingFileHandler(LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8")
file_handler.setLevel(logging.DEBUG)
file_handler.setFormatter(formatter)
logging.basicConfig(level=logging.INFO, handlers=[console_handler, file_handler])
logger = logging.getLogger("eatWhat")
logger.setLevel(logging.INFO)

# --- 完整選項常數 ---
RADIUS_OPTIONS = [
    ("500 米", 500),
    ("1 公里", 1000),
    ("1.5 公里", 1500),
    ("3 公里", 3000),
]

WANT_TAGS = [
    "乜都得", "茶餐廳", "日本菜", "韓國菜", "泰國菜",
    "西餐", "中菜", "粉麵", "壽司", "燒肉",
    "火鍋", "甜品", "咖啡",
]

AVOID_TAGS = [
    "牛肉", "海鮮", "辣", "炸嘢",
    "麺食", "飯類", "火鍋", "快餐店",
]

PARTY_OPTIONS = ["1 人獨食", "2–4 人", "5 人以上"]
BUDGET_OPTIONS = ["不限", "$50 以下", "$50–100", "$100–200", "$200 以上"]
RATING_OPTIONS = ["不限", "3.5 分以上", "4 分以上", "4.5 分以上"]
COUNT_OPTIONS = [1, 2, 3, 5]

QUESTION_STEPS = [
    "location",
    "radius",
    "want",
    "avoid",
    "party",
    "budget",
    "rating",
    "open_only",
    "count",
    "mode",
    "review",
]

BOT_COMMANDS = [
    BotCommand("start", "開始問卷搵食（逐步設定）"),
    BotCommand("panel", "打開完整搵食設定面板"),
    BotCommand("search", "立即按目前設定搵餐廳"),
    BotCommand("reroll", "再抽過（用上次搜尋結果）"),
    BotCommand("reset", "重設所有搵食條件"),
    BotCommand("help", "查看定位及使用說明"),
]


def get_default_prefs() -> dict:
    return {
        "loc_mode": "gps",          # "gps" (📍 目前定位) 或 "station" (🚇 地區／港鐵站)
        "location_label": "目前定位",
        "gps_area": "",             # 透過 GPS 反查出的地區名
        "station_area": "",         # 用戶輸入的地區／港鐵站
        "radius_idx": 1,            # 預設 1 公里
        "want_selected": ["乜都得"], # 支援多選標籤
        "avoid_selected": [],       # 支援多選排除標籤
        "party": "2–4 人",
        "budget": "不限",
        "rating": "不限",
        "open_only": True,
        "count": 1,
        "mode": "fast",             # "fast" (⚡ 快速模式) 或 "full" (🍽 完整模式)
        "addon_img": False,
        "addon_openrice": False,
        "addon_social": False,
        "awaiting_input": None,     # "station" | "want_custom" | "avoid_custom" | None
        "active_subpanel": None,    # None | "want" | "avoid"
        "question_step": "location",
    }


def get_prefs(context: ContextTypes.DEFAULT_TYPE) -> dict:
    if "prefs" not in context.user_data:
        context.user_data["prefs"] = get_default_prefs()
    return context.user_data["prefs"]


def reverse_geocode_area(lat: float, lng: float) -> str:
    """免 API Key 將 GPS 座標轉為香港地區／街道名稱"""
    locality = ""
    try:
        resp = requests.get(
            "https://api.bigdatacloud.net/data/reverse-geocode-client",
            params={"latitude": lat, "longitude": lng, "localityLanguage": "zh"},
            headers={"Accept": "application/json", "User-Agent": "EatWhatBot/1.0"},
            timeout=10,
        )
        resp.raise_for_status()
        try:
            data = resp.json()
        except requests.exceptions.JSONDecodeError:
            logger.warning(
                "Reverse geocoder returned non-JSON (HTTP %s, content-type=%r)",
                resp.status_code,
                resp.headers.get("Content-Type", ""),
            )
            data = {}
        locality_info = data.get("localityInfo") or {}
        administrative = locality_info.get("administrative") or []
        administrative_name = (
            administrative[0].get("name", "")
            if administrative and isinstance(administrative[0], dict)
            else ""
        )
        locality = (
            data.get("locality")
            or data.get("city")
            or administrative_name
            or data.get("principalSubdivision")
            or ""
        )
        locality = str(locality).strip()
        if "tsuen wan" in locality.casefold() or "荃灣" in locality:
            return "荃灣"
    except Exception as exc:
        logger.warning("Reverse geocode failed: %s", exc)

    if 22.35 <= lat <= 22.40 and 114.09 <= lng <= 114.14:
        logger.info("Using Tsuen Wan coordinate fallback")
        return "荃灣"
    return locality


def get_effective_area(prefs: dict) -> str:
    if prefs["loc_mode"] == "gps":
        return prefs["gps_area"]
    return prefs["station_area"]


def build_summary_line(prefs: dict) -> str:
    if prefs["loc_mode"] == "gps":
        loc_txt = f"目前定位（{prefs['gps_area']}）" if prefs["gps_area"] else "目前定位"
    else:
        loc_txt = prefs["station_area"] if prefs["station_area"] else "地區／港鐵站（未輸入）"
    mode_txt = "⚡ 快速模式" if prefs["mode"] == "fast" else "🍽 完整模式"
    return f"📍 {loc_txt} · 出 {prefs['count']} 間 · {mode_txt}"


def get_count_hint(count: int) -> str:
    if count == 1:
        return "只搵最啱嗰 1 間，最快有得食。"
    return f"一次過精選 {count} 間餐廳畀你揀。"


def build_main_panel(prefs: dict, history: list) -> tuple[str, InlineKeyboardMarkup]:
    radius_label, _ = RADIUS_OPTIONS[prefs["radius_idx"]]
    want_str = "、".join(prefs["want_selected"]) if prefs["want_selected"] else "乜都得"
    avoid_str = "、".join(prefs["avoid_selected"]) if prefs["avoid_selected"] else "無"

    mode_is_fast = prefs["mode"] == "fast"
    img_txt = "唔要" if mode_is_fast else ("✅ 要" if prefs["addon_img"] else "唔要")
    or_txt = "唔要" if mode_is_fast else ("✅ 要" if prefs["addon_openrice"] else "唔要")
    soc_txt = "唔要" if mode_is_fast else ("✅ 要" if prefs["addon_social"] else "唔要")

    hist_block = "未有紀錄" if not history else "\n".join(f"• {h}" for h in history[-3:][::-1])

    loc_status_note = (
        f"✅ 已定位：**{prefs['gps_area']}**"
        if (prefs["loc_mode"] == "gps" and prefs["gps_area"])
        else (
            f"✅ 已選地區：**{prefs['station_area']}**"
            if (prefs["loc_mode"] == "station" and prefs["station_area"])
            else "⚠️ 尚未取得位置（請按下方「📍 取得目前定位」或輸入地區）"
        )
    )

    text = (
        f"📍 **搜尋地點**（用手機即時 GPS 搜尋，唔使地圖 API key）\n"
        f"{loc_status_note}\n"
        f"_撳「取得目前定位」或下方鍵盤傳送位置即可開始。_\n\n"
        f"🚶 **步行距離**：搜尋半徑 **{radius_label}**\n"
        f"🍜 **想食咩菜式？**：**{want_str}**\n"
        f"🚫 **唔想食咩？**：**{avoid_str}**\n"
        f"👥 **用餐人數**：**{prefs['party']}**\n"
        f"💰 **人均預算**：**{prefs['budget']}**\n"
        f"⭐ **評分下限**：**{prefs['rating']}**\n"
        f"🕒 **營業狀態**：**{'只睇開緊嘅' if prefs['open_only'] else '不限'}**\n"
        f"🔢 **出幾多間？**：**{prefs['count']} 間{' ⚡' if prefs['count'] == 1 else ''}**（{get_count_hint(prefs['count'])}）\n\n"
        f"⚙️ **完整模式加料**\n"
        f"• 模式：**{'⚡ 快速模式' if mode_is_fast else '🍽 完整模式'}**\n"
        f"• 🖼 餐廳圖片：**{img_txt}** ｜ 🍚 OpenRice 食評：**{or_txt}** ｜ 🧵 Threads／IG 食評：**{soc_txt}**\n"
        f"_(⚡ 快速模式：直接由 DeepSeek AI 推薦餐廳，最快有結果。)_\n\n"
        f"📌 **{build_summary_line(prefs)}**\n"
        f"🕘 **最近搵過**\n{hist_block}"
    )

    keyboard = [
        [
            InlineKeyboardButton(
                ("🔘 " if prefs["loc_mode"] == "gps" else "") + "📍 目前定位",
                callback_data="loc_mode:gps",
            ),
            InlineKeyboardButton(
                ("🔘 " if prefs["loc_mode"] == "station" else "") + "🚇 地區／港鐵站",
                callback_data="loc_mode:station",
            ),
        ],
        [
            InlineKeyboardButton("📍 取得目前定位", callback_data="ask_gps"),
            InlineKeyboardButton("❓ 定位唔到？睇指引", callback_data="gps_help"),
        ],
        [
            InlineKeyboardButton(
                ("✓ " if i == prefs["radius_idx"] else "") + lbl,
                callback_data=f"set_radius:{i}",
            )
            for i, (lbl, _) in enumerate(RADIUS_OPTIONS)
        ],
        [
            InlineKeyboardButton(f"🍜 想食 ({len(prefs['want_selected'])}) ✎", callback_data="subpanel:want"),
            InlineKeyboardButton(f"🚫 唔食 ({len(prefs['avoid_selected'])}) ✎", callback_data="subpanel:avoid"),
        ],
        [
            InlineKeyboardButton(
                ("✓ " if p == prefs["party"] else "") + p,
                callback_data=f"set_party:{p}",
            )
            for p in PARTY_OPTIONS
        ],
        [
            InlineKeyboardButton(f"💰 預算: {prefs['budget']}", callback_data="cycle:budget"),
            InlineKeyboardButton(f"⭐ 評分: {prefs['rating']}", callback_data="cycle:rating"),
        ],
        [
            InlineKeyboardButton(
                "✅ 營業狀態：只睇開緊嘅" if prefs["open_only"] else "⬜ 營業狀態：不限",
                callback_data="toggle:open_only",
            )
        ],
        [
            InlineKeyboardButton(
                ("✓ " if c == prefs["count"] else "") + f"{c} 間" + (" ⚡" if c == 1 else ""),
                callback_data=f"set_count:{c}",
            )
            for c in COUNT_OPTIONS
        ],
        [
            InlineKeyboardButton(
                ("✓ " if not mode_is_fast else "") + "🍽 完整模式",
                callback_data="set_mode:full",
            ),
            InlineKeyboardButton(
                ("✓ " if mode_is_fast else "") + "⚡ 快速模式",
                callback_data="set_mode:fast",
            ),
        ],
        [
            InlineKeyboardButton(f"🖼 餐廳圖片:{img_txt}", callback_data="toggle:addon_img"),
            InlineKeyboardButton(f"🍚 OpenRice:{or_txt}", callback_data="toggle:addon_openrice"),
            InlineKeyboardButton(f"🧵 Threads/IG:{soc_txt}", callback_data="toggle:addon_social"),
        ],
        [InlineKeyboardButton("🔍 幫我搵餐廳", callback_data="run_search")],
    ]
    return text, InlineKeyboardMarkup(keyboard)


def build_want_subpanel(prefs: dict) -> tuple[str, InlineKeyboardMarkup]:
    selected = prefs["want_selected"]
    text = (
        f"🍜 想食咩菜式？（可多選，再撳一次取消）\n\n"
        f"目前已選：{'、'.join(selected) if selected else '乜都得'}"
    )
    rows = []
    chunk = []
    for tag in WANT_TAGS:
        mark = "✓ " if tag in selected else ""
        chunk.append(InlineKeyboardButton(f"{mark}{tag}", callback_data=f"toggle_want:{tag}"))
        if len(chunk) == 3:
            rows.append(chunk)
            chunk = []
    if chunk:
        rows.append(chunk)
    rows.append([InlineKeyboardButton("✎ 編輯標籤（自行輸入菜式）", callback_data="input:want_custom")])
    rows.append([InlineKeyboardButton("⬅️ 完成並返回主面板", callback_data="back_main")])
    return text, InlineKeyboardMarkup(rows)


def build_avoid_subpanel(prefs: dict) -> tuple[str, InlineKeyboardMarkup]:
    selected = prefs["avoid_selected"]
    text = (
        f"🚫 唔想食咩？（可多選排除，再撳一次取消）\n\n"
        f"目前已排除：{'、'.join(selected) if selected else '無'}"
    )
    rows = []
    chunk = []
    for tag in AVOID_TAGS:
        mark = "✕ " if tag in selected else ""
        chunk.append(InlineKeyboardButton(f"{mark}{tag}", callback_data=f"toggle_avoid:{tag}"))
        if len(chunk) == 4:
            rows.append(chunk)
            chunk = []
    if chunk:
        rows.append(chunk)
    rows.append(
        [
            InlineKeyboardButton("➕ 加入自訂排除標籤", callback_data="input:avoid_custom"),
            InlineKeyboardButton("🗑 全部清除", callback_data="clear_avoid"),
        ]
    )
    rows.append([InlineKeyboardButton("⬅️ 完成並返回主面板", callback_data="back_main")])
    return text, InlineKeyboardMarkup(rows)


def safe_http_url(url: str) -> str:
    """Return a Telegram-safe absolute HTTP/HTTPS URL, or an empty string."""
    if not url or not isinstance(url, str):
        return ""
    candidate = url.strip()
    if any(char.isspace() or ord(char) < 32 for char in candidate):
        return ""
    try:
        parsed = urlparse(candidate)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return ""
        if parsed.username or parsed.password:
            return ""
        parsed.port
    except ValueError:
        return ""
    if parsed.hostname.lower() == "localhost":
        return ""
    return candidate


def deepseek_search_restaurants(area: str, prefs: dict) -> list:
    if not DEEPSEEK_API_KEY:
        logger.error("Missing DEEPSEEK_API_KEY environment variable")
        return []
    wants = [c for c in prefs["want_selected"] if c != "乜都得"]
    avoids = prefs["avoid_selected"]
    radius_label, _ = RADIUS_OPTIONS[prefs["radius_idx"]]
    target_count = max(prefs["count"] * 4, 8)
    logger.info(
        "Querying DeepSeek API directly (model=%s) for area=%r, wants=%r",
        DEEPSEEK_MODEL, area, wants,
    )
    prompt = {
        "task": "Recommend real, currently operating restaurants in Hong Kong matching the user's criteria.",
        "area": area,
        "location_context": (
            "The area value is the user's intended Hong Kong neighborhood. "
            "If it contains GPS coordinates, treat them as the search center and identify the nearby Hong Kong district; "
            "do not recommend restaurants in another district."
        ),
        "search_radius": radius_label,
        "cuisines": wants if wants else ["Any"],
        "avoid_ingredients_or_types": avoids,
        "party_size": prefs["party"],
        "budget_per_person": prefs["budget"],
        "rating_minimum": prefs["rating"],
        "open_only": prefs["open_only"],
        "candidate_count": target_count,
        "requirements": [
            "Only suggest real, well-known or verifiable restaurants located in or within the requested radius of the Hong Kong area.",
            "Strictly exclude any restaurant that conflicts with avoid_ingredients_or_types or permanently closed places.",
            "Write 'cuisine' and 'description' in natural Hong Kong Cantonese / Traditional Chinese.",
            "If exact street address or rating is uncertain, set them to null instead of guessing.",
            "Set source_url to null unless you are completely certain of an official URL.",
            f"Provide up to {target_count} distinct restaurant candidates so the user can reroll.",
        ],
    }
    system_message = (
        "You are a knowledgeable Hong Kong local food guide and restaurant recommendation assistant. "
        "Recommend real, accurate Hong Kong restaurants matching the user's location and preferences. "
        "The requested area is a strict geographic constraint, not a broad city-level hint. "
        "Respond strictly in valid JSON format. Never invent fake restaurant names or fabricated addresses."
    )
    payload = {
        "model": DEEPSEEK_MODEL,
        "messages": [
            {"role": "system", "content": system_message},
            {
                "role": "user",
                "content": (
                    "Process this JSON request and return JSON only:\n"
                    + json.dumps(prompt, ensure_ascii=False)
                    + '\n\nJSON shape: {"restaurants":[{"name":"...","address":null,"district":"...",'
                    '"rating":null,"open_now":null,"cuisine":"...","description":"...","source_url":null}]}'
                ),
            },
        ],
        "temperature": 0.4,
        "response_format": {"type": "json_object"},
    }
    try:
        response = requests.post(
            DEEPSEEK_API_URL,
            headers={
                "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=45,
        )
        logger.info("DeepSeek API responded with HTTP %s", response.status_code)
        response.raise_for_status()
        result = response.json()
        content = result["choices"][0]["message"]["content"]
        logger.debug("DeepSeek returned response content (%d characters)", len(content))
        data = json.loads(content)
        restaurants = data.get("restaurants", [])
        if not isinstance(restaurants, list):
            logger.warning("DeepSeek response returned a non-list restaurants field")
            return []
        places = []
        seen_names = set()
        for restaurant in restaurants:
            if not isinstance(restaurant, dict):
                continue
            name = str(restaurant.get("name", "") or "").strip()
            if len(name) < 2 or len(name) > 40 or name in seen_names:
                continue
            source_url = safe_http_url(str(restaurant.get("source_url", "") or ""))
            district = str(restaurant.get("district", "") or area).strip()
            address = restaurant.get("address")
            address = str(address).strip() if isinstance(address, str) and address.strip() else ""
            description = str(restaurant.get("description", "") or "").strip()
            cuisine = str(restaurant.get("cuisine", "") or "").strip()
            rating = restaurant.get("rating")
            try:
                rating = float(rating) if rating is not None else None
            except (TypeError, ValueError):
                rating = None
            seen_names.add(name)
            places.append(
                {
                    "name": name,
                    "area": district,
                    "address": address,
                    "cuisine": cuisine,
                    "source_platform": "DeepSeek AI",
                    "source_url": source_url,
                    "snippet": description,
                    "rating": rating,
                    "open_now": restaurant.get("open_now"),
                    "image_url": None,
                }
            )
        logger.info("DeepSeek returned %d valid restaurant candidates", len(places))
        return places[: prefs["count"] * 4]
    except requests.RequestException as exc:
        logger.error("DeepSeek API request failed: %s", exc)
        return []
    except (KeyError, json.JSONDecodeError, TypeError) as exc:
        logger.error("DeepSeek API returned invalid JSON/content: %s", exc)
        return []


def build_platform_urls(name: str, area: str, source_platform: str, source_url: str) -> dict:
    valid_source = safe_http_url(source_url)
    encoded_name = quote_plus(name.strip())
    encoded_area = quote_plus(area.strip())
    encoded_query = quote_plus(f"{name.strip()} {area.strip()}".strip())
    google_maps_url = (
        valid_source
        if source_platform == "Google Maps" and valid_source
        else f"https://www.google.com/maps/search/?api=1&query={encoded_query}"
    )
    openrice_url = (
        valid_source
        if source_platform == "OpenRice" and valid_source
        else f"https://www.openrice.com/zh/hongkong/restaurants?what={encoded_name}&where={encoded_area}"
    )
    hashtag = quote("".join(ch for ch in name if ch.isalnum()), safe="")
    instagram_url = (
        valid_source
        if source_platform == "Instagram" and valid_source
        else (f"https://www.instagram.com/explore/tags/{hashtag}/" if hashtag else "https://www.instagram.com/")
    )
    threads_url = (
        valid_source
        if source_platform == "Threads" and valid_source
        else f"https://www.threads.net/search?q={encoded_name}&serp_type=default"
    )
    return {
        "valid_source": valid_source,
        "google_maps": google_maps_url,
        "openrice": openrice_url,
        "instagram": instagram_url,
        "threads": threads_url,
    }


def format_single_pick(pick: dict, prefs: dict) -> tuple[str, InlineKeyboardMarkup]:
    name = pick["name"]
    area = pick["area"]
    source_platform = pick["source_platform"]
    source_url = pick["source_url"]
    snippet = pick["snippet"]
    cuisine = pick.get("cuisine", "")
    radius_label, _ = RADIUS_OPTIONS[prefs["radius_idx"]]
    platform_urls = build_platform_urls(name, area, source_platform, source_url)
    rating = pick.get("rating")
    rating_text = f"{rating:.1f} 分" if isinstance(rating, (int, float)) else "未提供"
    address = pick.get("address", "")
    address_text = address if address else area
    text = (
        f"🍽️ 一陣食呢間！\n\n"
        f"🏠 {name}\n"
        f"📍 地點：{address_text}（搜尋範圍 {radius_label}）\n"
    )
    if cuisine:
        text += f"🍜 菜式：{cuisine}\n"
    text += f"⭐ 評分：{rating_text}\n"
    if snippet:
        text += f"📝 餐廳資料：{snippet}\n"
    buttons = []
    if platform_urls["valid_source"]:
        buttons.append([InlineKeyboardButton(f"🔗 開啟原始來源 ({source_platform})", url=platform_urls["valid_source"])])
    buttons.extend(
        [
            [
                InlineKeyboardButton("🗺️ Google Maps", url=platform_urls["google_maps"]),
                InlineKeyboardButton("🍚 OpenRice", url=platform_urls["openrice"]),
            ],
            [
                InlineKeyboardButton("📸 Instagram", url=platform_urls["instagram"]),
                InlineKeyboardButton("🧵 Threads", url=platform_urls["threads"]),
            ],
            [
                InlineKeyboardButton("🔄 再抽過", callback_data="reroll"),
                InlineKeyboardButton("🎛️ 返回設定面板", callback_data="back_main_new"),
            ],
        ]
    )
    return text, InlineKeyboardMarkup(buttons)


async def send_results(chat_id: int, context: ContextTypes.DEFAULT_TYPE, places: list, prefs: dict) -> None:
    count = min(prefs["count"], len(places))
    chosen = random.sample(places, count)
    for pick in chosen:
        text, keyboard = format_single_pick(pick, prefs)
        if pick.get("image_url"):
            try:
                await context.bot.send_photo(
                    chat_id=chat_id,
                    photo=pick["image_url"],
                    caption=text,
                    reply_markup=keyboard,
                    parse_mode="Markdown",
                )
                continue
            except Exception as exc:
                logger.warning("Photo send failed for %s: %s", pick["name"], exc)
        await context.bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=keyboard,
            parse_mode="Markdown",
        )


def get_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("📍 取得目前定位", request_location=True)],
            [KeyboardButton("🎛️ 打開搵食設定面板")],
        ],
        resize_keyboard=True,
    )


async def execute_search_for_message(message, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Shared search runner for both /search command and inline buttons."""
    prefs = get_prefs(context)
    history = context.user_data.setdefault("history", [])
    area = get_effective_area(prefs)
    if not area:
        if prefs["loc_mode"] == "gps":
            await message.reply_text(
                "📍 尚未取得目前定位！請按下方 「📍 取得目前定位」 傳送位置，或直接輸入地區／港鐵站（例如：荃灣）。",
                reply_markup=get_reply_keyboard(),
                parse_mode="Markdown",
            )
        else:
            prefs["awaiting_input"] = "station"
            await message.reply_text("🚇 請先輸入地區或港鐵站名（例如：荃灣）：", parse_mode="Markdown")
        return
    summary = build_summary_line(prefs)
    if not history or history[-1] != summary:
        history.append(summary)
    status_msg = await message.reply_text(f"🔍 搜尋中...\n{summary}")
    places = deepseek_search_restaurants(area, prefs)
    if not places:
        await status_msg.edit_text("😢 根據你嘅條件暫時搵唔到匹配餐廳，試下放寬距離、預算或「唔想食」條件？")
        return
    context.user_data["last_places"] = places
    await status_msg.delete()
    await send_results(message.chat_id, context, places, prefs)


# --- Slash Command Handlers ---


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    prefs = get_prefs(context)
    prefs["question_step"] = "location"
    prefs["awaiting_input"] = None
    text, inline_kb = build_question_panel(prefs)
    await update.message.reply_text(
        text,
        reply_markup=inline_kb,
        parse_mode="Markdown",
    )


async def panel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    prefs = get_prefs(context)
    prefs["awaiting_input"] = None
    history = context.user_data.setdefault("history", [])
    text, inline_kb = build_main_panel(prefs, history)
    await update.message.reply_text(
        text,
        reply_markup=inline_kb,
        parse_mode="Markdown",
    )


async def search_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await execute_search_for_message(update.message, context)


async def reroll_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    prefs = get_prefs(context)
    places = context.user_data.get("last_places", [])
    if not places:
        await update.message.reply_text("⚠️ 未有上次搜尋紀錄，請先用 /start 或 /panel 搜尋餐廳。")
        return
    await send_results(update.message.chat_id, context, places, prefs)


async def reset_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data["prefs"] = get_default_prefs()
    context.user_data.pop("last_places", None)
    prefs = get_prefs(context)
    text, inline_kb = build_question_panel(prefs)
    await update.message.reply_text(
        "🔄 已重設所有搵食條件！\n\n" + text,
        reply_markup=inline_kb,
        parse_mode="Markdown",
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "🍽️ 一陣食咩好 (EatWhat) 使用指南\n\n"
        "常用指令：\n"
        "• /start — 逐步問卷設定搵食條件\n"
        "• /panel — 一次過睇晒並修改所有條件\n"
        "• /search — 立即按目前設定搵餐廳\n"
        "• /reroll — 用上次搜尋結果再抽一間\n"
        "• /reset — 清除條件並重新開始\n\n"
        "📍 定位小貼士：\n"
        "1️⃣ 手機版可按鍵盤下方「📍 取得目前定位」，或按訊息框左下角 📎 → 位置傳送 GPS。\n"
        "2️⃣ 桌面版 Telegram 不支援 GPS，請直接輸入地區或港鐵站名（例如：荃灣、旺角站、銅鑼灣）。",
        reply_markup=get_reply_keyboard(),
        parse_mode="Markdown",
    )


async def handle_location(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.location:
        return
    loc = update.message.location
    prefs = get_prefs(context)
    area = reverse_geocode_area(loc.latitude, loc.longitude)
    prefs["loc_mode"] = "gps"
    prefs["gps_area"] = area if area else f"{loc.latitude:.4f},{loc.longitude:.4f}"
    prefs["question_step"] = "radius"
    prefs["awaiting_input"] = None
    text, inline_kb = build_question_panel(prefs)
    await update.message.reply_text(text, reply_markup=inline_kb, parse_mode="Markdown")


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_text = update.message.text.strip()
    prefs = get_prefs(context)
    history = context.user_data.setdefault("history", [])
    if user_text == "🎛️ 打開搵食設定面板":
        prefs["awaiting_input"] = None
        text, inline_kb = build_main_panel(prefs, history)
        await update.message.reply_text(text, reply_markup=inline_kb, parse_mode="Markdown")
        return
    awaiting = prefs.get("awaiting_input")
    if awaiting == "want_custom":
        custom_tags = [t.strip() for t in re.split(r"[,，、\s]+", user_text) if t.strip()]
        if "乜都得" in prefs["want_selected"]:
            prefs["want_selected"].remove("乜都得")
        for t in custom_tags:
            if t not in prefs["want_selected"]:
                prefs["want_selected"].append(t)
        prefs["awaiting_input"] = None
        text, inline_kb = build_want_subpanel(prefs)
        await update.message.reply_text(text, reply_markup=inline_kb, parse_mode="Markdown")
        return
    if awaiting == "avoid_custom":
        custom_tags = [t.strip() for t in re.split(r"[,，、\s]+", user_text) if t.strip()]
        for t in custom_tags:
            if t not in prefs["avoid_selected"]:
                prefs["avoid_selected"].append(t)
        prefs["awaiting_input"] = None
        text, inline_kb = build_avoid_subpanel(prefs)
        await update.message.reply_text(text, reply_markup=inline_kb, parse_mode="Markdown")
        return
    # 預設直接輸入文字視為設定「地區／港鐵站」
    prefs["loc_mode"] = "station"
    prefs["station_area"] = user_text
    prefs["awaiting_input"] = None
    prefs["question_step"] = "radius"
    text, inline_kb = build_question_panel(prefs)
    await update.message.reply_text(text, reply_markup=inline_kb, parse_mode="Markdown")


async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    data = query.data
    prefs = get_prefs(context)
    history = context.user_data.setdefault("history", [])
    if data.startswith("loc_mode:"):
        mode = data.split(":", 1)[1]
        prefs["loc_mode"] = mode
        if mode == "station" and not prefs["station_area"]:
            prefs["awaiting_input"] = "station"
            await query.message.reply_text("🚇 請直接輸入地區或港鐵站名（例如：荃灣、旺角站）：", parse_mode="Markdown")
            return
    elif data == "ask_gps":
        prefs["loc_mode"] = "gps"
        await query.message.reply_text(
            "📍 請按鍵盤下方 「📍 取得目前定位」 傳送你嘅 GPS 位置：",
            reply_markup=get_reply_keyboard(),
            parse_mode="Markdown",
        )
        return
    elif data == "gps_help":
        await query.message.reply_text(
            "❓ 定位唔到？睇指引\n\n"
            "1️⃣ 確認手機已開啟「定位服務 (GPS)」，並允許 Telegram 存取位置權限。\n"
            "2️⃣ 桌面版 Telegram 唔支援 GPS 定位，請改用手機版，或直接切換去 「🚇 地區／港鐵站」 輸入站名（例如：荃灣）。\n"
            "3️⃣ 亦可以按訊息框左下角 📎 附件圖示 → 位置 (Location) 手動揀選地點。",
            parse_mode="Markdown",
        )
        return
    elif data.startswith("set_radius:"):
        prefs["radius_idx"] = int(data.split(":", 1)[1])
    elif data == "subpanel:want":
        text, inline_kb = build_want_subpanel(prefs)
        await query.edit_message_text(text, reply_markup=inline_kb, parse_mode="Markdown")
        return
    elif data == "subpanel:avoid":
        text, inline_kb = build_avoid_subpanel(prefs)
        await query.edit_message_text(text, reply_markup=inline_kb, parse_mode="Markdown")
        return
    elif data.startswith("toggle_want:"):
        tag = data.split(":", 1)[1]
        sel = prefs["want_selected"]
        if tag == "乜都得":
            prefs["want_selected"] = ["乜都得"]
        else:
            if "乜都得" in sel:
                sel.remove("乜都得")
            if tag in sel:
                sel.remove(tag)
            else:
                sel.append(tag)
        if not sel:
            prefs["want_selected"] = ["乜都得"]
        text, inline_kb = build_want_subpanel(prefs)
        await query.edit_message_text(text, reply_markup=inline_kb, parse_mode="Markdown")
        return
    elif data.startswith("toggle_avoid:"):
        tag = data.split(":", 1)[1]
        sel = prefs["avoid_selected"]
        if tag == "clear":
            prefs["avoid_selected"] = []
        else:
            if tag in sel:
                sel.remove(tag)
            else:
                sel.append(tag)
        text, inline_kb = build_avoid_subpanel(prefs)
        await query.edit_message_text(text, reply_markup=inline_kb, parse_mode="Markdown")
        return
    elif data == "clear_avoid":
        prefs["avoid_selected"] = []
        text, inline_kb = build_avoid_subpanel(prefs)
        await query.edit_message_text(text, reply_markup=inline_kb, parse_mode="Markdown")
        return
    elif data == "input:want_custom":
        prefs["awaiting_input"] = "want_custom"
        await query.message.reply_text("✎ 請輸入你想食嘅菜式標籤（可用空格分隔多個，例如：點心 越南菜）：")
        return
    elif data == "input:avoid_custom":
        prefs["awaiting_input"] = "avoid_custom"
        await query.message.reply_text("➕ 請輸入你想加入排除嘅食物標籤（例如：內臟 羊肉）：")
        return
    elif data == "back_main":
        text, inline_kb = build_main_panel(prefs, history)
        await query.edit_message_text(text, reply_markup=inline_kb, parse_mode="Markdown")
        return
    elif data == "back_main_new":
        text, inline_kb = build_main_panel(prefs, history)
        await query.message.reply_text(text, reply_markup=inline_kb, parse_mode="Markdown")
        return
    elif data.startswith("set_party:"):
        prefs["party"] = data.split(":", 1)[1]
    elif data == "cycle:budget":
        idx = BUDGET_OPTIONS.index(prefs["budget"])
        prefs["budget"] = BUDGET_OPTIONS[(idx + 1) % len(BUDGET_OPTIONS)]
    elif data == "cycle:rating":
        idx = RATING_OPTIONS.index(prefs["rating"])
        prefs["rating"] = RATING_OPTIONS[(idx + 1) % len(RATING_OPTIONS)]
    elif data == "toggle:open_only":
        prefs["open_only"] = not prefs["open_only"]
    elif data.startswith("set_count:"):
        prefs["count"] = int(data.split(":", 1)[1])
    elif data.startswith("set_mode:"):
        new_mode = data.split(":", 1)[1]
        prefs["mode"] = new_mode
        if new_mode == "fast":
            prefs["addon_img"] = False
            prefs["addon_openrice"] = False
            prefs["addon_social"] = False
        else:
            prefs["addon_openrice"] = True
            prefs["addon_social"] = True
    elif data.startswith("toggle:addon_"):
        addon_key = data.split(":", 1)[1]
        if prefs["mode"] == "fast":
            prefs["mode"] = "full"
            prefs[addon_key] = True
        else:
            prefs[addon_key] = not prefs[addon_key]
    elif data == "run_search":
        await execute_search_for_message(query.message, context)
        return
    elif data == "reroll":
        places = context.user_data.get("last_places", [])
        if not places:
            await query.message.reply_text("⚠️ 搜尋紀錄已過期，請按「🔍 幫我搵餐廳」重新搜尋。")
            return
        await send_results(query.message.chat_id, context, places, prefs)
        return
    text, inline_kb = build_main_panel(prefs, history)
    await query.edit_message_text(text, reply_markup=inline_kb, parse_mode="Markdown")


def next_question_step(prefs: dict, direction: int = 1) -> None:
    current = prefs.get("question_step", "location")
    index = QUESTION_STEPS.index(current) if current in QUESTION_STEPS else 0
    index = max(0, min(len(QUESTION_STEPS) - 1, index + direction))
    prefs["question_step"] = QUESTION_STEPS[index]


def build_question_panel(prefs: dict) -> tuple[str, InlineKeyboardMarkup]:
    step = prefs.get("question_step", "location")
    index = QUESTION_STEPS.index(step) if step in QUESTION_STEPS else 0
    progress = f"第 {index + 1}/{len(QUESTION_STEPS)} 題"
    rows = []
    if step == "location":
        text = f"{progress}\n📍 第 1 步：揀位置\n\n你想用目前定位，定係輸入地區／港鐵站？"
        rows = [
            [InlineKeyboardButton("📍 目前定位", callback_data="q_answer:loc:gps")],
            [InlineKeyboardButton("🚇 地區／港鐵站", callback_data="q_answer:loc:station")],
            [InlineKeyboardButton("📍 傳送目前位置", callback_data="ask_gps")],
        ]
    elif step == "radius":
        text = f"{progress}\n🚶 第 2 步：步行距離"
        rows = [[InlineKeyboardButton(lbl, callback_data=f"q_answer:radius:{i}")] for i, (lbl, _) in enumerate(RADIUS_OPTIONS)]
    elif step == "want":
        selected = prefs["want_selected"]
        text = f"{progress}\n🍜 第 3 步：想食咩？\n目前：{'、'.join(selected)}"
        chunk = []
        for tag in WANT_TAGS:
            chunk.append(
                InlineKeyboardButton(
                    ("✓ " if tag in selected else "") + tag,
                    callback_data=f"q_answer:want:{tag}",
                )
            )
            if len(chunk) == 2:
                rows.append(chunk)
                chunk = []
        if chunk:
            rows.append(chunk)
        rows.append([InlineKeyboardButton("下一題 ➡️", callback_data="q_done")])
    elif step == "avoid":
        selected = prefs["avoid_selected"]
        text = f"{progress}\n🚫 第 4 步：唔想食咩？\n目前排除：{'、'.join(selected) if selected else '無'}"
        chunk = []
        for tag in AVOID_TAGS:
            chunk.append(
                InlineKeyboardButton(
                    ("✕ " if tag in selected else "") + tag,
                    callback_data=f"q_answer:avoid:{tag}",
                )
            )
            if len(chunk) == 2:
                rows.append(chunk)
                chunk = []
        if chunk:
            rows.append(chunk)
        rows.append([InlineKeyboardButton("無任何排除 ✅", callback_data="q_answer:avoid_clear"), InlineKeyboardButton("下一題 ➡️", callback_data="q_done")])
    elif step == "party":
        text = f"{progress}\n👥 第 5 步：幾多人食？"
        rows = [[InlineKeyboardButton(("✓ " if value == prefs["party"] else "") + value, callback_data=f"q_answer:party:{value}")] for value in PARTY_OPTIONS]
    elif step == "budget":
        text = f"{progress}\n💰 第 6 步：人均預算？"
        rows = [[InlineKeyboardButton(("✓ " if value == prefs["budget"] else "") + value, callback_data=f"q_answer:budget:{value}")] for value in BUDGET_OPTIONS]
    elif step == "rating":
        text = f"{progress}\n⭐ 第 7 步：最低評分？"
        rows = [[InlineKeyboardButton(("✓ " if value == prefs["rating"] else "") + value, callback_data=f"q_answer:rating:{value}")] for value in RATING_OPTIONS]
    elif step == "open_only":
        text = f"{progress}\n🕒 第 8 步：營業狀態？"
        rows = [
            [InlineKeyboardButton(("✓ " if prefs["open_only"] else "") + "只揀開緊嘅", callback_data="q_answer:open:yes")],
            [InlineKeyboardButton(("✓ " if not prefs["open_only"] else "") + "唔限營業狀態", callback_data="q_answer:open:no")],
        ]
    elif step == "count":
        text = f"{progress}\n🔢 第 9 步：想出幾多間？"
        rows = [[InlineKeyboardButton(("✓ " if value == prefs["count"] else "") + f"{value} 間", callback_data=f"q_answer:count:{value}")] for value in COUNT_OPTIONS]
    elif step == "mode":
        text = f"{progress}\n⚙️ 第 10 步：揀搜尋模式"
        rows = [
            [InlineKeyboardButton(("✓ " if prefs["mode"] == "fast" else "") + "⚡ 快速模式", callback_data="q_answer:mode:fast")],
            [InlineKeyboardButton(("✓ " if prefs["mode"] == "full" else "") + "🍽 完整模式", callback_data="q_answer:mode:full")],
        ]
    else:
        text = f"第 {len(QUESTION_STEPS)}/{len(QUESTION_STEPS)} 題\n✅ 確認你的選擇\n\n{build_summary_line(prefs)}\n🍜 想食：{'、'.join(prefs['want_selected'])}\n🚫 排除：{'、'.join(prefs['avoid_selected']) if prefs['avoid_selected'] else '無'}\n👥 {prefs['party']} · 💰 {prefs['budget']} · ⭐ {prefs['rating']}"
        rows = [[InlineKeyboardButton("🔍 幫我搵餐廳", callback_data="run_search")]]
        if index > 0:
            rows.append([InlineKeyboardButton("⬅️ 上一題 / 更改答案", callback_data="q_back")])
        else:
            rows.append([InlineKeyboardButton("重新開始", callback_data="q_restart")])
    return text, InlineKeyboardMarkup(rows)


async def questionnaire_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    data = query.data
    prefs = get_prefs(context)
    history = context.user_data.setdefault("history", [])
    if data.startswith("q_answer:"):
        _, answer_type, answer_value = data.split(":", 2)
        if answer_type == "loc":
            if answer_value == "gps":
                prefs["loc_mode"] = "gps"
                prefs["awaiting_input"] = None
                if not prefs["gps_area"]:
                    await query.message.reply_text(
                        "📍 請按鍵盤下方「📍 取得目前定位」傳送位置；亦可直接輸入地區／港鐵站。",
                        reply_markup=get_reply_keyboard(),
                        parse_mode="Markdown",
                    )
                    return
            elif answer_value == "station":
                prefs["loc_mode"] = "station"
                prefs["awaiting_input"] = "station"
                await query.message.reply_text("🚇 請輸入地區或港鐵站名（例如：荃灣、旺角站）：")
                return
        elif answer_type == "radius":
            prefs["radius_idx"] = int(answer_value)
        elif answer_type == "want":
            tag = answer_value
            sel = prefs["want_selected"]
            if tag == "乜都得":
                prefs["want_selected"] = ["乜都得"]
            else:
                if "乜都得" in sel:
                    sel.remove("乜都得")
                if tag in sel:
                    sel.remove(tag)
                else:
                    sel.append(tag)
            if not sel:
                prefs["want_selected"] = ["乜都得"]
            text, inline_kb = build_question_panel(prefs)
            await query.edit_message_text(text, reply_markup=inline_kb, parse_mode="Markdown")
            return
        elif answer_type == "avoid":
            tag = answer_value
            if tag == "clear":
                prefs["avoid_selected"] = []
            else:
                sel = prefs["avoid_selected"]
                if tag in sel:
                    sel.remove(tag)
                else:
                    sel.append(tag)
            text, inline_kb = build_question_panel(prefs)
            await query.edit_message_text(text, reply_markup=inline_kb, parse_mode="Markdown")
            return
        elif answer_type == "party":
            prefs["party"] = answer_value
        elif answer_type == "budget":
            prefs["budget"] = answer_value
        elif answer_type == "rating":
            prefs["rating"] = answer_value
        elif answer_type == "open":
            prefs["open_only"] = (answer_value == "yes")
        elif answer_type == "count":
            prefs["count"] = int(answer_value)
        elif answer_type == "mode":
            prefs["mode"] = answer_value
        next_question_step(prefs)
        text, inline_kb = build_question_panel(prefs)
        await query.edit_message_text(text, reply_markup=inline_kb, parse_mode="Markdown")
        return
    elif data == "q_back":
        next_question_step(prefs, -1)
        text, inline_kb = build_question_panel(prefs)
        await query.edit_message_text(text, reply_markup=inline_kb, parse_mode="Markdown")
        return
    elif data == "q_restart":
        prefs.update(get_default_prefs())
        text, inline_kb = build_question_panel(prefs)
        await query.edit_message_text(text, reply_markup=inline_kb, parse_mode="Markdown")
        return
    elif data == "q_done":
        next_question_step(prefs, 1)
        text, inline_kb = build_question_panel(prefs)
        await query.edit_message_text(text, reply_markup=inline_kb, parse_mode="Markdown")
        return
    text, inline_kb = build_main_panel(prefs, history)
    await query.edit_message_text(text, reply_markup=inline_kb, parse_mode="Markdown")


async def post_init(application: Application) -> None:
    """Register the slash command menu in Telegram automatically on startup."""
    await application.bot.set_my_commands(BOT_COMMANDS)
    logger.info("Registered %d Telegram bot menu commands", len(BOT_COMMANDS))


def main() -> None:
    if not TELEGRAM_TOKEN:
        logger.error("Missing TELEGRAM_BOT_TOKEN environment variable")
        raise SystemExit("Missing TELEGRAM_BOT_TOKEN environment variable")
    if not DEEPSEEK_API_KEY:
        logger.warning("DEEPSEEK_API_KEY is not set; restaurant searches will return empty results")

    async def telegram_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        logger.error("Telegram update failed: %r", context.error)

    app = Application.builder().token(TELEGRAM_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("panel", panel_cmd))
    app.add_handler(CommandHandler("search", search_cmd))
    app.add_handler(CommandHandler("reroll", reroll_cmd))
    app.add_handler(CommandHandler("reset", reset_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(MessageHandler(filters.LOCATION, handle_location))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(CallbackQueryHandler(questionnaire_handler, pattern=r"^q_"))
    app.add_handler(CallbackQueryHandler(callback_router))
    app.add_error_handler(telegram_error_handler)
    logger.info("EatWhat bot is starting; log file=%s", LOG_FILE)
    try:
        app.run_polling()
    except Exception:
        logger.exception("Bot stopped due to unexpected error")
        raise
    finally:
        logger.info("Bot has stopped")


if __name__ == "__main__":
    main()
