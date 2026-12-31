#!/usr/bin/env python3
"""
Мониторинг графика отключений света ДТЭК (Дніпровські електромережі)
с уведомлениями в Telegram.

Сайт https://www.dtek-dnem.com.ua/ua/shutdowns закрыт защитой Incapsula,
поэтому страница открывается в настоящем браузере через Playwright
(по умолчанию — установленный в Windows Microsoft Edge), а график читается
из данных страницы.

Второй источник — открытые данные Yasno (source = "yasno"): те же очереди ДТЕК Дніпровські
електромережі, но обычным запросом, без браузера и без украинского IP. Он используется в
GitHub Actions, потому что сайт ДТЭК не пускает серверы GitHub. Работает только по очереди.

Два режима сайта ДТЭК:
  * по адресу (city/street/house) — адрес выбирается в форме, как это делает
    человек; очередь определяется сама, видны аварийные отключения по дому;
  * только очередь (group, например "8.1") — адрес никуда не вводится.

Настройки берутся из config.json и/или переменных окружения
(TG_BOT_TOKEN, TG_CHAT_ID, DTEK_SOURCE, DTEK_GROUP, DTEK_BROWSER, DTEK_HEADLESS,
DTEK_STATE, DTEK_CONFIG) — так скрипт запускается в GitHub Actions.

Запуск:
    python dtek_monitor.py               # проверять постоянно (раз в N минут)
    python dtek_monitor.py --once        # одна проверка (для Планировщика задач)
    python dtek_monitor.py --show        # показать текущий график в консоли
    python dtek_monitor.py --test        # отправить текущий график в Telegram
    python dtek_monitor.py --get-chat-id # узнать chat_id после /start боту
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path

try:
    from zoneinfo import ZoneInfo

    KYIV = ZoneInfo("Europe/Kyiv")
except Exception:  # нет tzdata — используем локальное время компьютера
    KYIV = None

URL = "https://www.dtek-dnem.com.ua/ua/shutdowns"
# регион 3 — Днепр, оператор 301 — ДТЕК Дніпровські електромережі
YASNO_URL = "https://app.yasno.ua/api/blackout-service/public/shutdowns/regions/3/dsos/301/planned-outages"
BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("DTEK_CONFIG") or BASE_DIR / "config.json")
STATE_PATH = Path(os.environ.get("DTEK_STATE") or BASE_DIR / "state.json")
LOG_PATH = BASE_DIR / "dtek_monitor.log"
ERROR_SCREENSHOT = BASE_DIR / "last_error.png"

DEFAULT_CONFIG = {
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "city": "",
    "street": "",
    "house": "",
    "group": "",
    "source": "dtek",
    "check_interval_minutes": 10,
    "browser_channel": "msedge",
    "headless": True,
    "notify_after_failures": 6,
}

WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]

log = logging.getLogger("dtek")


# --------------------------------------------------------------------------- #
# Общие утилиты
# --------------------------------------------------------------------------- #
def setup_logging() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    log.setLevel(logging.INFO)
    if sys.stdout is not None:  # при запуске через pythonw консоли нет
        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(fmt)
        log.addHandler(console)
    file_handler = RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    file_handler.setFormatter(fmt)
    log.addHandler(file_handler)


def now_kyiv() -> datetime:
    return datetime.now(KYIV) if KYIV else datetime.now()


def ts_to_date(ts: int | str) -> datetime:
    return datetime.fromtimestamp(int(ts), KYIV) if KYIV else datetime.fromtimestamp(int(ts))


ENV_MAP = {
    "TG_BOT_TOKEN": "telegram_bot_token",
    "TG_CHAT_ID": "telegram_chat_id",
    "DTEK_GROUP": "group",
    "DTEK_SOURCE": "source",
    "DTEK_CITY": "city",
    "DTEK_STREET": "street",
    "DTEK_HOUSE": "house",
    "DTEK_BROWSER": "browser_channel",
    "DTEK_HEADLESS": "headless",
}


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    elif not any(os.environ.get(k) for k in ENV_MAP):
        CONFIG_PATH.write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info("Создан %s — впишите туда токен бота, chat_id и адрес или очередь.", CONFIG_PATH.name)
    for env, key in ENV_MAP.items():
        val = os.environ.get(env, "").strip()
        if val:
            cfg[key] = val
    if isinstance(cfg.get("headless"), str):
        cfg["headless"] = cfg["headless"].lower() not in ("0", "false", "no")
    return cfg


def use_address(cfg: dict) -> bool:
    return all(str(cfg.get(k) or "").strip() for k in ("city", "street", "house"))


def normalize_group(raw: str) -> str:
    """'8.1', 'GPV8.1', 'Черга 8.1' -> 'GPV8.1'."""
    m = re.search(r"\d+(?:\.\d+)?", str(raw or ""))
    return f"GPV{m.group(0)}" if m else ""


def load_state() -> dict | None:
    if not STATE_PATH.exists():
        return None
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        log.warning("state.json повреждён — начинаю с чистого листа")
        return None


def save_state(state: dict) -> None:
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_PATH)


def norm(s: str) -> str:
    return " ".join(str(s).lower().split())


# --------------------------------------------------------------------------- #
# Telegram
# --------------------------------------------------------------------------- #
def chat_ids(cfg: dict) -> list[str]:
    raw = cfg.get("telegram_chat_id")
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    return [x.strip() for x in str(raw or "").split(",") if x.strip()]


def telegram_configured(cfg: dict) -> bool:
    return bool(cfg.get("telegram_bot_token")) and bool(chat_ids(cfg))


def tg_request(token: str, method: str, params: dict | None = None) -> dict:
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = urllib.parse.urlencode(params or {}).encode()
    try:
        with urllib.request.urlopen(url, data=data, timeout=30) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        raise RuntimeError(f"Telegram {method}: HTTP {e.code}: {body}") from None


def tg_send(cfg: dict, text: str) -> None:
    for chat_id in chat_ids(cfg):
        tg_request(
            cfg["telegram_bot_token"],
            "sendMessage",
            {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true"},
        )
    log.info("Сообщение отправлено в Telegram (%d чат.)", len(chat_ids(cfg)))


def print_chat_ids(cfg: dict) -> None:
    token = cfg.get("telegram_bot_token")
    if not token:
        print("Сначала впишите telegram_bot_token в config.json")
        return
    updates = tg_request(token, "getUpdates").get("result", [])
    chats = {}
    for upd in updates:
        for key in ("message", "channel_post", "my_chat_member", "edited_message"):
            chat = (upd.get(key) or {}).get("chat")
            if chat:
                name = chat.get("title") or chat.get("username") or chat.get("first_name") or ""
                chats[chat["id"]] = f"{chat.get('type')}: {name}"
    if not chats:
        print("Бот ещё не получил сообщений. Напишите боту /start в Telegram и запустите снова.")
        return
    print("Найденные чаты (впишите нужный id в telegram_chat_id):")
    for cid, desc in chats.items():
        print(f"  {cid}   ({desc})")


# --------------------------------------------------------------------------- #
# Получение графика с сайта
# --------------------------------------------------------------------------- #
def launch_browser(p, cfg: dict):
    headless = bool(cfg.get("headless", True))
    channel = (cfg.get("browser_channel") or "").strip()
    if channel:
        try:
            browser = p.chromium.launch(channel=channel, headless=headless)
            log.info("Браузер: %s %s", channel, browser.version)
            return browser
        except Exception as e:
            log.warning("Не удалось запустить браузер '%s' (%s), пробую встроенный Chromium", channel, e)
    browser = p.chromium.launch(headless=headless)
    log.info("Браузер: chromium %s", browser.version)
    return browser


def dismiss_popups(page) -> None:
    try:
        page.keyboard.press("Escape")
    except Exception:
        pass
    for btn in page.locator(".modal__close:visible").all():
        try:
            btn.click(timeout=2000)
        except Exception:
            pass


def pick_option(page, field_id: str, value: str) -> dict:
    """Вводит текст в поле формы и выбирает точное совпадение из выпадающего списка."""
    page.wait_for_function(
        "id => { const e = document.querySelector('#discon_form #' + id); return e && !e.disabled; }",
        arg=field_id,
        timeout=30_000,
    )
    inp = page.locator(f"#discon_form #{field_id}")
    try:
        inp.click(timeout=5000)
    except Exception:
        dismiss_popups(page)
        inp.click(timeout=10_000)
    inp.fill("")
    inp.press_sequentially(value, delay=30)

    items = page.locator(f"#{field_id}autocomplete-list > div")
    items.first.wait_for(state="visible", timeout=20_000)
    options = page.eval_on_selector_all(
        f"#{field_id}autocomplete-list > div",
        "divs => divs.map(d => { const i = d.querySelector('input[type=hidden]');"
        " return {value: i ? i.value : d.textContent, group: i ? (i.dataset.keyGroup || '') : ''}; })",
    )
    target = norm(value)
    for idx, opt in enumerate(options):
        if norm(opt["value"]) == target:
            items.nth(idx).click()
            return opt
    variants = ", ".join(repr(o["value"]) for o in options[:20])
    raise LookupError(f"'{value}' не найдено в списке поля {field_id}. Варианты: {variants}")


def use_yasno(cfg: dict) -> bool:
    return str(cfg.get("source") or "").strip().lower() == "yasno"


def source_name(cfg: dict) -> str:
    return "Yasno" if use_yasno(cfg) else "ДТЭК"


def yasno_statuses(slots: list[dict]) -> list[str]:
    """Интервалы Yasno (минуты от полуночи) -> 24 почасовых статуса, как на сайте ДТЭК."""
    half = ["on"] * 48
    for slot in slots:
        kind = {"NotPlanned": "on", "Definite": "off"}.get(slot["type"], "maybe")
        if kind == "on":
            continue
        for i in range(slot["start"] // 30, min(48, -(-slot["end"] // 30))):
            if half[i] != "off":
                half[i] = kind
    names = {pair: name for name, pair in HALF.items()}
    # пары вида off+maybe в HALF нет — считаем весь час отключением
    return [names.get((half[h * 2], half[h * 2 + 1]), "no") for h in range(24)]


def fetch_yasno(cfg: dict) -> dict:
    group = normalize_group(cfg.get("group"))
    if not group:
        raise RuntimeError("Не задана очередь (group) — проверьте настройки")
    for attempt in range(3):
        try:
            with urllib.request.urlopen(YASNO_URL, timeout=30) as resp:
                raw = json.loads(resp.read().decode())
            break
        except (OSError, ValueError) as e:
            if attempt == 2:
                raise
            log.warning("Yasno не ответил (%s), пробую ещё раз", e)
            time.sleep(5)

    queue = group.replace("GPV", "")
    if queue not in raw:
        raise RuntimeError(f"Очередь {queue} не найдена в данных Yasno. Есть: {', '.join(raw)}")
    info = raw[queue]
    days, emergency = {}, False
    for name in ("today", "tomorrow"):
        day = info.get(name) or {}
        status = day.get("status") or ""
        if "emergency" in status.lower():
            emergency = True
        elif status == "ScheduleApplies" and day.get("slots"):
            days[str(int(datetime.fromisoformat(day["date"]).timestamp()))] = yasno_statuses(day["slots"])
        else:
            log.info("Графика на %s пока нет (статус %r)", name, status)

    updated = info.get("updatedOn")
    return {
        "address": "",
        "group": group,
        "group_name": f"Черга {queue}",
        "days": days,
        "outage": None,
        "emergency": emergency,
        "source": "Yasno",
        "site_update": f"{datetime.fromisoformat(updated).astimezone(KYIV):%d.%m.%Y %H:%M}" if updated else "",
    }


def fetch_schedule(cfg: dict) -> dict:
    return fetch_yasno(cfg) if use_yasno(cfg) else fetch_dtek(cfg)


def fetch_dtek(cfg: dict) -> dict:
    from playwright.sync_api import sync_playwright

    by_address = use_address(cfg)
    if not by_address and not normalize_group(cfg.get("group")):
        raise RuntimeError("Не задан ни адрес (city/street/house), ни очередь (group) — проверьте настройки")

    with sync_playwright() as p:
        browser = launch_browser(p, cfg)
        page = None
        try:
            context = browser.new_context(
                locale="uk-UA", timezone_id="Europe/Kyiv", viewport={"width": 1280, "height": 900}
            )
            page = context.new_page()
            page.goto(URL, wait_until="domcontentloaded", timeout=90_000)
            page.wait_for_function(
                "() => typeof DisconSchedule !== 'undefined' && DisconSchedule.fact && DisconSchedule.fact.data",
                timeout=90_000,
            )
            home, house_opt = {}, None
            if by_address:
                page.wait_for_timeout(1500)
                dismiss_popups(page)
                pick_option(page, "city", cfg["city"])
                with page.expect_response(
                    lambda r: r.url.endswith("/ajax") and "getHomeNum" in (r.request.post_data or ""),
                    timeout=30_000,
                ) as resp_info:
                    pick_option(page, "street", cfg["street"])
                home = resp_info.value.json()
                page.wait_for_timeout(700)
                house_opt = pick_option(page, "house_num", cfg["house"])
                page.wait_for_timeout(1000)

            js = page.evaluate(
                "() => ({fact: DisconSchedule.fact, schNames: DisconSchedule.preset.sch_names || {}})"
            )
        except Exception:
            if page is not None:
                try:
                    body = " ".join(page.inner_text("body", timeout=3000).split())[:300]
                    log.error("Страница при ошибке: %s | заголовок: %r | текст: %r", page.url, page.title(), body)
                except Exception:
                    pass
                try:
                    page.screenshot(path=str(ERROR_SCREENSHOT), full_page=True)
                    log.info("Скриншот ошибки сохранён: %s", ERROR_SCREENSHOT.name)
                except Exception:
                    pass
            raise
        finally:
            browser.close()

    fact = js["fact"] or {}
    manual_group = normalize_group(cfg.get("group"))
    house_info: dict = {}
    address = ""

    if by_address:
        house_key = house_opt["value"]
        address = f"{cfg['city']}, {cfg['street']}, {house_key}"
        house_info = (home.get("data") or {}).get(house_key) or {}
        groups = [g for g in (house_opt.get("group") or "").split(",") if g]
        if not groups:
            groups = list(house_info.get("sub_type_reason") or [])
        group = manual_group or (groups[0] if groups else "")
        if not group:
            raise RuntimeError(f"Для дома '{house_key}' сайт не вернул группу (очередь) отключений")
        if len(groups) > 1 and not manual_group:
            log.warning("У дома несколько групп %s, использую %s (можно задать 'group' в config.json)", groups, group)
    else:
        group = manual_group
        known = set()
        for by_group in (fact.get("data") or {}).values():
            known.update((by_group or {}).keys())
        if known and group not in known:
            raise RuntimeError(f"Очередь {group} не найдена на сайте. Есть: {', '.join(sorted(known))}")

    days = {}
    for ts, by_group in (fact.get("data") or {}).items():
        hours = (by_group or {}).get(group)
        if hours:
            days[str(ts)] = [hours.get(str(h), "yes") for h in range(1, 25)]

    outage = None
    if any(house_info.get(k) for k in ("type", "sub_type", "start_date", "end_date")):
        outage = {k: house_info.get(k) or "" for k in ("type", "sub_type", "start_date", "end_date")}

    return {
        "address": address,
        "group": group,
        "group_name": js["schNames"].get(group) or group.replace("GPV", "Черга "),
        "days": days,
        "outage": outage,
        "site_update": fact.get("update") or "",
    }


# --------------------------------------------------------------------------- #
# Форматирование
# --------------------------------------------------------------------------- #
HALF = {
    "yes": ("on", "on"),
    "no": ("off", "off"),
    "first": ("off", "on"),
    "second": ("on", "off"),
    "maybe": ("maybe", "maybe"),
    "mfirst": ("maybe", "on"),
    "msecond": ("on", "maybe"),
}


def half_slots(statuses: list[str]) -> list[str]:
    slots: list[str] = []
    for st in statuses:
        slots.extend(HALF.get(st, ("on", "on")))
    return slots


def intervals(slots: list[str], kind: str) -> list[tuple[int, int]]:
    res, start = [], None
    for i, s in enumerate(slots + ["end"]):
        if s == kind and start is None:
            start = i
        elif s != kind and start is not None:
            res.append((start, i))
            start = None
    return res


def slot_time(i: int) -> str:
    return f"{i // 2:02d}:{'30' if i % 2 else '00'}"


def hours_str(n_slots: int) -> str:
    h = n_slots / 2
    return f"{int(h)} ч" if h == int(h) else f"{h:.1f}".replace(".", ",") + " ч"


def day_label(ts: str) -> str:
    d = ts_to_date(ts).date()
    today = now_kyiv().date()
    base = f"{d:%d.%m} ({WEEKDAYS[d.weekday()]})"
    if d == today:
        return f"Сегодня, {base}"
    if d == today + timedelta(days=1):
        return f"Завтра, {base}"
    return base


def short_summary(statuses: list[str]) -> str:
    slots = half_slots(statuses)
    parts = [f"{slot_time(a)}–{slot_time(b)}" for a, b in intervals(slots, "off")]
    maybe = [f"{slot_time(a)}–{slot_time(b)}?" for a, b in intervals(slots, "maybe")]
    return ", ".join(parts + maybe) or "без отключений"


KIND_ICON = {"off": "🔴", "on": "🟢", "maybe": "🟡"}


def segments(slots: list[str]) -> list[tuple[str, int, int]]:
    """Подряд идущие получасы одного вида: [(вид, начало, конец), ...]."""
    res, start = [], 0
    for i in range(1, len(slots) + 1):
        if i == len(slots) or slots[i] != slots[start]:
            res.append((slots[start], start, i))
            start = i
    return res


def format_day_body(ts: str, statuses: list[str]) -> str:
    """Весь день по порядку: когда свет есть, когда нет, сколько длится, где мы сейчас."""
    slots = half_slots(statuses)
    segs = segments(slots)
    total = {k: sum(b - a for kind, a, b in segs if kind == k) for k in KIND_ICON}
    if total["off"] == 0 and total["maybe"] == 0:
        return "🟢 Отключений нет — свет весь день"

    now = now_kyiv()
    is_today = ts_to_date(ts).date() == now.date()
    now_slot = now.hour * 2 + (1 if now.minute >= 30 else 0)
    lines = []
    for kind, a, b in segs:
        maybe = "  возможно" if kind == "maybe" else ""
        mark = "  ◀ сейчас" if is_today and a <= now_slot < b else ""
        lines.append(f"{KIND_ICON[kind]} {slot_time(a)}–{slot_time(b)}  {hours_str(b - a)}{maybe}{mark}")

    summary = f"Без света {hours_str(total['off'])} · со светом {hours_str(total['on'])}"
    if total["maybe"]:
        summary += f" · возможно {hours_str(total['maybe'])}"
    return "\n".join(lines) + "\n\n" + summary


def format_day(ts: str, statuses: list[str]) -> str:
    return f"📅 <b>{day_label(ts)}</b>\n{format_day_body(ts, statuses)}"


def place_line(data: dict) -> str:
    return "📍 " + " · ".join(html.escape(x) for x in (data.get("address"), data["group_name"]) if x)


def footer_line(data: dict) -> str:
    upd = f"🕓 {data.get('source') or 'ДТЭК'} обновил: {html.escape(data['site_update'])} · " if data.get("site_update") else ""
    return f'{upd}<a href="{URL}">сайт ДТЭК</a>'


def format_day_message(data: dict, kind: str, ts: str, old_statuses: list[str] | None) -> str:
    """Одно сообщение — один день: только новый или изменённый график."""
    label = day_label(ts)
    label = label[0].lower() + label[1:]
    title = f"🆕 График на {label}" if kind == "new" else f"✏️ Изменён график на {label}"
    parts = [f"<b>{title}</b>\n{place_line(data)}", format_day_body(ts, data["days"][ts])]
    if old_statuses is not None:
        parts.append(f"<i>Было: {short_summary(old_statuses)}</i>")
    parts.append(footer_line(data))
    return "\n\n".join(parts)


def format_notes_message(data: dict, notes: list[str]) -> str:
    parts = [f"⚡ <b>{html.escape(data['group_name'])}</b>", "\n".join(notes)]
    outage = format_outage(data.get("outage"))
    if outage:
        parts.append(outage)
    parts.append(footer_line(data))
    return "\n\n".join(parts)


def format_outage(outage: dict | None) -> str:
    if not outage:
        return ""
    text = html.escape(outage.get("sub_type") or "Отключение по адресу")
    period = " ".join(
        x for x in (
            f"с {outage['start_date']}" if outage.get("start_date") else "",
            f"до {outage['end_date']}" if outage.get("end_date") else "",
        ) if x
    )
    return f"⚠️ <b>{text}</b>" + (f"\n{html.escape(period)}" if period else "")


def format_message(data: dict, title: str, notes: list[str] | None = None) -> str:
    """Полный снимок (первый запуск, --show, --test): все опубликованные дни."""
    parts = [f"⚡ <b>{title}</b>\n{place_line(data)}"]
    if notes:
        parts.append("\n".join(notes))
    outage = format_outage(data.get("outage"))
    if outage:
        parts.append(outage)
    days = data["days"]
    if days:
        parts.extend(format_day(ts, days[ts]) for ts in sorted(days, key=int))
    else:
        parts.append("Графика на сайте сейчас нет.")
    parts.append(footer_line(data))
    return "\n\n".join(parts)


# --------------------------------------------------------------------------- #
# Сравнение
# --------------------------------------------------------------------------- #
def today_start() -> datetime:
    return now_kyiv().replace(hour=0, minute=0, second=0, microsecond=0)


def find_day_changes(old: dict, new: dict) -> list[tuple[str, str, list[str] | None]]:
    """[('new' | 'changed', ts, старый график или None), ...] — только сегодня и дальше."""
    start = today_start()
    old_days, new_days = old.get("days") or {}, new["days"]
    res = []
    for ts in sorted(new_days, key=int):
        if ts_to_date(ts) < start:
            continue
        if ts not in old_days:
            res.append(("new", ts, None))
        elif old_days[ts] != new_days[ts]:
            res.append(("changed", ts, old_days[ts]))
    return res


def find_other_changes(old: dict, new: dict) -> list[str]:
    notes: list[str] = []
    if old.get("group") != new["group"]:
        notes.append(f"🔁 Сменилась очередь: {old.get('group_name') or old.get('group')} → {new['group_name']}")
    old_days, new_days = old.get("days") or {}, new["days"]
    for ts in sorted(old_days, key=int):
        if ts not in new_days and ts_to_date(ts) >= today_start() and not new.get("emergency"):
            label = day_label(ts)
            notes.append(f"❌ График на {label[0].lower() + label[1:]} убран с сайта")
    if bool(old.get("emergency")) != bool(new.get("emergency")):
        notes.append("🚨 Экстренные отключения — графики не действуют" if new.get("emergency")
                     else "✅ Экстренные отключения отменены")
    if (old.get("outage") or None) != (new.get("outage") or None):
        notes.append("⚠️ Появилась информация об отключении по адресу" if new.get("outage")
                     else "✅ Отключение по адресу снято")
    return notes


# --------------------------------------------------------------------------- #
# Основная логика
# --------------------------------------------------------------------------- #
def run_check(cfg: dict) -> bool:
    """Одна проверка. Возвращает False, если что-то требует внимания (для кода выхода --once)."""
    state = load_state() or {}
    in_ci = bool(os.environ.get("GITHUB_ACTIONS"))
    if in_ci and not telegram_configured(cfg):
        log.error("Не заданы секреты TG_BOT_TOKEN и/или TG_CHAT_ID в настройках репозитория")
        return False

    try:
        data = fetch_schedule(cfg)
    except Exception as e:
        never_ok = not state.get("group")  # ещё ни одной удачной проверки — это настройка
        state["fail_count"] = state.get("fail_count", 0) + 1
        log.error("Ошибка получения графика (%d подряд): %s", state["fail_count"], e)
        err = html.escape(str(e).strip().splitlines()[0][:300] if str(e).strip() else type(e).__name__)
        limit = int(cfg.get("notify_after_failures") or 0)
        text = None
        if never_ok and not state.get("setup_notified"):
            text = f"⚠️ Мониторинг не смог получить график ({source_name(cfg)}).\nОшибка: {err}"
            state["setup_notified"] = True
        elif limit and state["fail_count"] >= limit and not state.get("fail_notified"):
            text = f"⚠️ Не удаётся получить график ({source_name(cfg)}) уже {state['fail_count']} раз подряд.\nОшибка: {err}"
            state["fail_notified"] = True
        if text and telegram_configured(cfg):
            try:
                tg_send(cfg, text)
            except Exception as te:
                log.error("Не удалось отправить в Telegram: %s", te)
        save_state(state)
        return not never_ok

    log.info("Очередь %s, дни: %s, обновлено: %s",
             data["group"], {day_label(ts): short_summary(v) for ts, v in data["days"].items()},
             data["site_update"])

    messages: list[str] = []
    if not state.get("days") and not state.get("group"):
        messages.append(format_message(data, "Мониторинг графика запущен"))
    else:
        for kind, ts, old_statuses in find_day_changes(state, data):
            messages.append(format_day_message(data, kind, ts, old_statuses))
        notes = find_other_changes(state, data)
        if notes:
            messages.append(format_notes_message(data, notes))
    if state.get("fail_notified") and not messages:
        messages.append(format_notes_message(data, ["✅ График снова доступен"]))

    if messages:
        if not telegram_configured(cfg):
            log.warning("Telegram не настроен (config.json) — сообщения только в консоли:\n%s",
                        "\n\n— — —\n\n".join(messages))
        else:
            try:
                for msg in messages:
                    tg_send(cfg, msg)
            except Exception as e:
                # состояние не сохраняем, чтобы повторить отправку при следующей проверке
                log.error("Не удалось отправить в Telegram: %s", e)
                return False
    else:
        log.info("Изменений нет")

    data.update(fail_count=0, fail_notified=False)
    save_state(data)
    return True


def main() -> None:
    setup_logging()
    ap = argparse.ArgumentParser(description="Уведомления об изменении графика отключений ДТЭК в Telegram")
    ap.add_argument("--once", action="store_true", help="одна проверка и выход")
    ap.add_argument("--show", action="store_true", help="показать текущий график в консоли")
    ap.add_argument("--test", action="store_true", help="отправить текущий график в Telegram")
    ap.add_argument("--get-chat-id", action="store_true", help="показать chat_id чатов, писавших боту")
    args = ap.parse_args()
    cfg = load_config()

    if args.get_chat_id:
        print_chat_ids(cfg)
        return
    if args.show or args.test:
        data = fetch_schedule(cfg)
        msg = format_message(data, "Текущий график отключений")
        print(msg)
        if args.test:
            if not telegram_configured(cfg):
                print("\nTelegram не настроен: заполните telegram_bot_token и telegram_chat_id в config.json")
            else:
                tg_send(cfg, msg)
        return
    if args.once:
        sys.exit(0 if run_check(cfg) else 1)

    interval = max(1, int(cfg.get("check_interval_minutes") or 10))
    target = (f"{cfg['city']}, {cfg['street']}, {cfg['house']}" if use_address(cfg)
              else f"очередь {normalize_group(cfg.get('group'))}")
    log.info("Мониторинг запущен: %s — проверка каждые %d мин. (Ctrl+C — выход)", target, interval)
    while True:
        try:
            run_check(cfg)
        except Exception:
            log.exception("Неожиданная ошибка")
        time.sleep(interval * 60)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("Остановлено")
