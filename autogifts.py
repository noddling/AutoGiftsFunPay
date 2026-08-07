"""
FunPay Cardinal Plugin — TG Gift Sender v10.0.0

Мгновенная выдача Telegram-подарков после оплаты.

Ключевое отличие от прошлых версий — СКОРОСТЬ:
  • Постоянный Pyrogram-клиент. Раньше на каждый заказ создавалось новое
    подключение к дата-центру Telegram (3-6 секунд только на коннект).
    Теперь клиент поднимается один раз при старте и живёт всё время.
  • Постоянный event loop в фоновом потоке — нет пересоздания на каждую выдачу.
  • Баланс звёзд кэшируется в памяти и пересчитывается локально после каждой
    отправки, без лишнего запроса к Telegram перед выдачей.
  • Подтверждение покупателю уходит сразу после отправки подарка, ID транзакции
    догружается фоном.

Флоу:
  1. Покупатель оплатил лот.
  2. Username берётся из текста заказа или запрашивается у покупателя.
  3. Подарок улетает мгновенно, комментарий к подарку: "Спасибо за покупку! ❤️"
"""

from __future__ import annotations

import json
import logging
import os
import sys
import subprocess
import importlib
import asyncio
import threading
import re
import time
import traceback
from datetime import datetime
from typing import TYPE_CHECKING, Dict, List, Optional, Tuple

_boot_log = logging.getLogger("FPC.TGGiftSender.deps")


# ═══════════════════════════════════════════════════
#  АВТОУСТАНОВКА ЗАВИСИМОСТЕЙ
#
#  ВАЖНО про Pyrogram:
#  Официальный пакет `pyrogram` больше не развивается и НЕ умеет ни звёзды,
#  ни подарки — в нём нет payments.GetStarsStatus и send_gift.
#  Нужен форк `kurigram`: он ставится вместо pyrogram, импортируется так же
#  (import pyrogram) и поддерживает Gifts/Stars.
#  Поэтому проверяем не факт импорта, а наличие нужных возможностей.
#
#  sys.executable — интерпретатор, которым запущен Cardinal, поэтому
#  установка гарантированно уходит в его окружение.
# ═══════════════════════════════════════════════════
PYROGRAM_FORK = "kurigram"

_REQUIRED_EXTRA = [
    ("tgcrypto", "tgcrypto"),   # C-ускорение шифрования, опционально
]


def _pip(args: List[str], timeout: int = 300) -> Tuple[bool, str]:
    """Запускает pip в окружении Cardinal."""
    base = [sys.executable, "-m", "pip", "--no-input", "--disable-pip-version-check"]
    try:
        res = subprocess.run(base + args, capture_output=True, text=True, timeout=timeout)
        out = ((res.stdout or "") + (res.stderr or ""))[-800:]
        return res.returncode == 0, out
    except subprocess.TimeoutExpired:
        return False, f"истёк таймаут ({timeout}с)"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def _pip_install(pkg: str) -> Tuple[bool, str]:
    """Ставит пакет, перебирая варианты для разных окружений."""
    attempts = [
        ["install", "-U", pkg],
        ["install", "-U", "--break-system-packages", pkg],   # PEP 668
        ["install", "-U", "--user", pkg],                    # нет прав на запись
    ]
    last = ""
    for args in attempts:
        ok, out = _pip(args)
        last = out
        if ok:
            return True, out
        if not any(k in out for k in ("externally-managed", "Permission denied",
                                      "not writeable", "Read-only file system", "EACCES")):
            break
    return False, last


def _pyrogram_has_stars() -> bool:
    """Проверяет, умеет ли установленный pyrogram звёзды и подарки."""
    try:
        import pyrogram
        from pyrogram.raw.functions import payments
        if not hasattr(payments, "GetStarsStatus"):
            return False
        from pyrogram import Client
        if not hasattr(Client, "send_gift"):
            return False
        return True
    except Exception:
        return False


def _pyrogram_version() -> str:
    try:
        import pyrogram
        return getattr(pyrogram, "__version__", "?")
    except Exception:
        return "не установлен"


def _install_pyrogram_fork() -> Tuple[bool, str]:
    """Сносит официальный pyrogram (если стоит) и ставит форк с поддержкой подарков."""
    log = []

    # Оба пакета занимают один и тот же модуль `pyrogram` —официальную версию убираем
    ok, out = _pip(["uninstall", "-y", "pyrogram"], timeout=120)
    log.append(f"uninstall pyrogram: {'ок' if ok else 'пропущено'}")

    ok, out = _pip_install(PYROGRAM_FORK)
    log.append(f"install {PYROGRAM_FORK}: {'ок' if ok else 'ошибка'}")
    if not ok:
        return False, "\n".join(log) + f"\n{out[:400]}"

    importlib.invalidate_caches()
    for mod in [m for m in list(sys.modules) if m == "pyrogram" or m.startswith("pyrogram.")]:
        sys.modules.pop(mod, None)

    if _pyrogram_has_stars():
        return True, "\n".join(log)
    return False, "\n".join(log) + "\nустановлен, но звёзды всё ещё недоступны — нужен перезапуск Cardinal"


def _ensure_deps() -> Tuple[list, list]:
    """Проверяет и доустанавливает зависимости. Возвращает (установлено, ошибки)."""
    installed, failed = [], []

    # ── Pyrogram с поддержкой подарков ────────────────────────────────────────
    if not _pyrogram_has_stars():
        ver = _pyrogram_version()
        _boot_log.warning(
            f"[GiftSender] pyrogram {ver} не поддерживает звёзды/подарки — "
            f"ставлю форк {PYROGRAM_FORK} в {sys.executable}"
        )
        ok, out = _install_pyrogram_fork()
        if ok:
            installed.append(PYROGRAM_FORK)
            _boot_log.info(f"$GREEN[GiftSender] {PYROGRAM_FORK} установлен")
        else:
            failed.append((PYROGRAM_FORK, out))
            _boot_log.error(f"$RED[GiftSender] {PYROGRAM_FORK} не установился: {out[:300]}")

    # ── tgcrypto (опционально) ────────────────────────────────────────────────
    for module, pkg in _REQUIRED_EXTRA:
        try:
            importlib.import_module(module)
            continue
        except ImportError:
            pass
        ok, out = _pip_install(pkg)
        if ok:
            importlib.invalidate_caches()
            try:
                importlib.import_module(module)
                installed.append(pkg)
            except ImportError:
                pass
        else:
            _boot_log.warning(
                f"[GiftSender] tgcrypto не установился — плагин работает, "
                f"но шифрование медленнее. {out[:200]}"
            )

    return installed, failed


# Ставим зависимости ДО импорта всего, что от них зависит
_DEPS_INSTALLED, _DEPS_FAILED = _ensure_deps()

from FunPayAPI.updater.events import NewMessageEvent
from FunPayAPI.common.enums import MessageTypes
from tg_bot import CBT
from telebot.types import InlineKeyboardMarkup as K, InlineKeyboardButton as B
import telebot

if TYPE_CHECKING:
    from cardinal import Cardinal

NAME        = "TG Gift Sender"
VERSION     = "11.1.0"
DESCRIPTION = ("Мгновенная выдача Telegram-подарков. Пошаговый выбор варианта, анонимности и подписи. Параллельная отправка нескольких подарков.")
CREDITS     = "@noddling"
UUID        = "1e7d9caa-0670-4931-80e8-6b2ed1f3b6ab"
SETTINGS_PAGE  = True
BIND_TO_DELETE = None

_CFG_FILE = os.path.join("storage", "plugins", "tg_gift_sender.json")
_LOG_FILE = os.path.join("storage", "logs",    "tg_gift_sender.log")

os.makedirs(os.path.join("storage", "plugins"), exist_ok=True)
os.makedirs(os.path.join("storage", "logs"),    exist_ok=True)

MIN_STARS             = 15
USERNAME_WAIT_TIMEOUT = 300

logger = logging.getLogger("FPC.TGGiftSender")


# ═══════════════════════════════════════════════════
#  КОНФИГ
# ═══════════════════════════════════════════════════
DEFAULT_CFG: dict = {
    "api_id":          "",
    "api_hash":        "",
    "session_string":  "",
    # Новый формат:
    # { "lot_id": {"variants": [{"gift_id","emoji","name"}], "stars": 15} }
    # Старый формат {"lot_id": "gift_id"} читается и мигрируется автоматически.
    "lot_gifts":       {},
    "enabled":         True,
    # Пошаговый диалог с покупателем
    "ask_anonymous":   True,   # спрашивать про анонимность
    "ask_comment":     True,   # спрашивать про подпись
    "gift_comment":    "Спасибо за покупку! ❤️",
    # Сколько подарков слать одновременно
    "parallel":        3,
    # Сколько секунд ждать ответ покупателя на каждом шаге
    "step_timeout":    600,
}
_cfg: dict = {}
_cfg_lock  = threading.Lock()


def _load_cfg() -> dict:
    global _cfg
    with _cfg_lock:
        try:
            with open(_CFG_FILE, encoding="utf-8") as f:
                _cfg = {**DEFAULT_CFG, **json.load(f)}
        except Exception:
            _cfg = dict(DEFAULT_CFG)
        return dict(_cfg)


def _save_cfg() -> None:
    with _cfg_lock:
        with open(_CFG_FILE, "w", encoding="utf-8") as f:
            json.dump(_cfg, f, ensure_ascii=False, indent=2)


def _is_ready() -> bool:
    return bool(_cfg.get("api_id") and _cfg.get("api_hash") and _cfg.get("session_string"))


# ═══════════════════════════════════════════════════
#  ЛОТЫ И ВАРИАНТЫ ПОДАРКОВ
#  К одному лоту можно привязать несколько подарков за ту же цену —
#  покупатель сам выберет, какой хочет.
# ═══════════════════════════════════════════════════
# Канал с актуальными ID подарков Telegram
GIFT_IDS_CHANNEL = "https://t.me/GiftChangesIDs"

# ═══════════════════════════════════════════════════
#  ГОТОВЫЕ НАБОРЫ
#  Привязка популярных подарков в один тап — не нужно
#  искать и вручную вбивать длинные ID.
# ═══════════════════════════════════════════════════
_PRESETS = [
    {
        "key":   "bear_heart",
        "title": "Мишка + Сердце",
        "hint":  "выбор из двух, по 15 звёзд",
        "stars": 15,
        "variants": [
            {"gift_id": "5170233102089322756", "emoji": "🧸", "name": "Мишка"},
            {"gift_id": "5170145012310081615", "emoji": "💝", "name": "Сердце"},
        ],
    },
    {
        "key":   "bear",
        "title": "Только Мишка",
        "hint":  "один подарок, 15 звёзд",
        "stars": 15,
        "variants": [
            {"gift_id": "5170233102089322756", "emoji": "🧸", "name": "Мишка"},
        ],
    },
    {
        "key":   "heart",
        "title": "Только Сердце",
        "hint":  "один подарок, 15 звёзд",
        "stars": 15,
        "variants": [
            {"gift_id": "5170145012310081615", "emoji": "💝", "name": "Сердце"},
        ],
    },
]


def _get_preset(key: str) -> Optional[dict]:
    for p in _PRESETS:
        if p["key"] == key:
            return p
    return None


def _normalize_lot(raw) -> Optional[dict]:
    """Приводит запись лота к единому виду. Понимает старый формат."""
    # Старый формат: "lot_id": "gift_id"
    if isinstance(raw, str):
        if not raw.strip().isdigit():
            return None
        return {"variants": [{"gift_id": raw.strip(), "emoji": "🎁", "name": "Подарок"}]}

    if not isinstance(raw, dict):
        return None

    variants = []
    for v in (raw.get("variants") or []):
        if isinstance(v, str):
            v = {"gift_id": v}
        if not isinstance(v, dict):
            continue
        gid = str(v.get("gift_id") or "").strip()
        if not gid.isdigit():
            continue
        variants.append({
            "gift_id": gid,
            "emoji":   str(v.get("emoji") or "🎁")[:8],
            "name":    str(v.get("name") or "Подарок")[:40],
        })

    if not variants:
        return None
    return {"variants": variants[:6]}   # больше 6 вариантов покупателю неудобно


def _get_lots() -> Dict[str, dict]:
    """Все привязанные лоты в нормализованном виде."""
    out = {}
    for lot_id, raw in (_cfg.get("lot_gifts") or {}).items():
        norm = _normalize_lot(raw)
        if norm:
            out[str(lot_id)] = norm
    return out


def _get_lot(lot_id) -> Optional[dict]:
    return _get_lots().get(str(lot_id))


# ═══════════════════════════════════════════════════
#  ПОШАГОВЫЙ ДИАЛОГ С ПОКУПАТЕЛЕМ
#
#  Шаги идут по очереди, а не всё сразу — так покупателю понятнее
#  и меньше шансов ошибиться:
#    1. выбор подарка (если вариантов несколько)
#    2. username
#    3. анонимно или от вашего имени
#    4. с подписью или без
#  Ненужные шаги пропускаются автоматически.
# ═══════════════════════════════════════════════════
STEP_VARIANT = "variant"
STEP_USERNAME = "username"
STEP_ANON     = "anon"
STEP_COMMENT  = "comment"

# chat_id -> состояние диалога
_dialogs: Dict[int, dict] = {}
_dialog_lock = threading.Lock()


def _dialog_get(chat_id: int) -> Optional[dict]:
    with _dialog_lock:
        d = _dialogs.get(int(chat_id))
        if not d:
            return None
        if time.time() > d["expires_at"]:
            del _dialogs[int(chat_id)]
            return None
        return d


def _dialog_set(chat_id: int, data: dict) -> None:
    with _dialog_lock:
        _dialogs[int(chat_id)] = data


def _dialog_pop(chat_id: int) -> Optional[dict]:
    with _dialog_lock:
        return _dialogs.pop(int(chat_id), None)


def _dialog_touch(chat_id: int) -> None:
    """Продлевает жизнь диалога после каждого ответа покупателя."""
    with _dialog_lock:
        d = _dialogs.get(int(chat_id))
        if d:
            d["expires_at"] = time.time() + int(_cfg.get("step_timeout", 600))


def _cleanup_dialogs() -> None:
    now = time.time()
    with _dialog_lock:
        for c in [c for c, d in _dialogs.items() if now > d["expires_at"]]:
            del _dialogs[c]


def _dialog_cleanup_loop() -> None:
    while True:
        time.sleep(120)
        try:
            _cleanup_dialogs()
        except Exception:
            pass


def _log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


# ═══════════════════════════════════════════════════
#  ПОСТОЯННЫЙ EVENT LOOP + КЛИЕНТ PYROGRAM
#  Это главный источник скорости: клиент подключается один раз и живёт
#  всё время работы бота, вместо 3-6 секунд коннекта на каждый заказ.
# ═══════════════════════════════════════════════════
_loop: Optional[asyncio.AbstractEventLoop] = None
_loop_thread: Optional[threading.Thread]   = None
_app = None
_app_lock  = threading.Lock()
_app_ready = threading.Event()


def _ensure_loop() -> asyncio.AbstractEventLoop:
    """Поднимает постоянный event loop в фоновом потоке (один раз)."""
    global _loop, _loop_thread
    if _loop is not None and _loop.is_running():
        return _loop

    _loop = asyncio.new_event_loop()

    def _runner():
        asyncio.set_event_loop(_loop)
        _loop.run_forever()

    _loop_thread = threading.Thread(target=_runner, daemon=True, name="GiftSenderLoop")
    _loop_thread.start()

    # Ждём пока loop реально запустится
    for _ in range(50):
        if _loop.is_running():
            break
        time.sleep(0.02)
    return _loop


def _submit(coro, timeout: float = 120):
    """Отправляет корутину в постоянный loop и ждёт результат.

    Важно: сюда нужно передавать ТОЛЬКО собственные `async def`.
    Методы Pyrogram, вызванные напрямую из обычного потока, авто-оборачиваются
    библиотекой и возвращают готовый результат вместо корутины — оборачивайте
    их в свою корутину.
    """
    if not asyncio.iscoroutine(coro):
        raise TypeError(
            f"_submit ожидает корутину, получено {type(coro).__name__}. "
            f"Оберните вызов Pyrogram в собственный 'async def'."
        )
    loop = _ensure_loop()
    fut  = asyncio.run_coroutine_threadsafe(coro, loop)
    return fut.result(timeout=timeout)


def _submit_bg(coro) -> None:
    """Отправляет корутину в loop и НЕ ждёт (fire-and-forget)."""
    if not asyncio.iscoroutine(coro):
        _log(f"_submit_bg: ожидалась корутина, получено {type(coro).__name__}")
        return
    loop = _ensure_loop()
    asyncio.run_coroutine_threadsafe(coro, loop)


async def _start_client():
    """Создаёт и запускает постоянный клиент. Вызывается один раз."""
    global _app
    from pyrogram import Client
    _app = Client(
        "tgs",
        api_id=int(_cfg["api_id"]),
        api_hash=_cfg["api_hash"],
        session_string=_cfg["session_string"],
        no_updates=True,        # не слушаем апдейты — нам нужна только отправка
        sleep_threshold=10,     # короткие флуд-вейты Pyrogram переживает сам
    )
    await _app.start()
    me = await _app.get_me()
    return me


def _get_app(force_restart: bool = False):
    """Возвращает готовый постоянный клиент, поднимая его при первом обращении."""
    global _app
    with _app_lock:
        if _app is not None and not force_restart:
            return _app
        if _app is not None and force_restart:
            old = _app

            async def _stop_old():
                try:
                    await old.stop()
                except Exception:
                    pass

            try:
                _submit(_stop_old(), timeout=20)
            except Exception:
                pass
            _app = None
            _app_ready.clear()

        me = _submit(_start_client(), timeout=90)
        _app_ready.set()
        _log(f"Клиент подключён | @{getattr(me, 'username', '?')} | "
             f"{getattr(me, 'first_name', '')}")
        logger.info(f"$GREEN[GiftSender] Постоянное подключение установлено: "
                    f"@{getattr(me, 'username', '?')}")
        return _app


def _warmup(cardinal=None) -> None:
    """Прогрев при старте плагина — чтобы первый же заказ выдался мгновенно."""
    if not _is_ready():
        return
    try:
        _get_app()
        # Сразу подтягиваем баланс в кэш
        _submit(_refresh_balance(), timeout=30)
    except Exception as e:
        _log(f"WARMUP_FAIL | {type(e).__name__}: {e}")
        logger.error(f"[GiftSender] Прогрев не удался: {e}")


# ═══════════════════════════════════════════════════
#  КЭШ БАЛАНСА ЗВЁЗД
#  Баланс меняется предсказуемо (мы сами тратим), поэтому держим в памяти
#  и не дёргаем Telegram перед каждой выдачей.
# ═══════════════════════════════════════════════════
_balance_cache: Optional[int] = None
_balance_lock = threading.Lock()


async def _fetch_balance(app) -> int:
    if hasattr(app, "get_stars_balance"):
        try:
            val = await app.get_stars_balance()
            if val is not None:
                return int(val)
        except Exception:
            pass

    from pyrogram.raw import functions
    me   = await app.get_me()
    peer = await app.resolve_peer(me.id)
    res  = await app.invoke(functions.payments.GetStarsStatus(peer=peer))
    bal  = getattr(res, "balance", None)
    if bal is None:
        raise RuntimeError("Поле balance отсутствует в ответе GetStarsStatus")
    return int(getattr(bal, "amount", bal))


async def _refresh_balance() -> int:
    """Обновляет кэш баланса из Telegram."""
    global _balance_cache
    app = _app
    if app is None:
        raise RuntimeError("Клиент не подключён")
    val = await _fetch_balance(app)
    with _balance_lock:
        _balance_cache = val
    return val


def _get_cached_balance() -> Optional[int]:
    with _balance_lock:
        return _balance_cache


def _spend_from_cache(stars: int) -> None:
    """Локально вычитаем потраченное — без запроса к Telegram."""
    global _balance_cache
    with _balance_lock:
        if _balance_cache is not None:
            _balance_cache -= stars


# ═══════════════════════════════════════════════════
#  ЗАЩИТА ОТ ДУБЛЕЙ ЗАКАЗОВ
# ═══════════════════════════════════════════════════
_processed      = set()
_processed_lock = threading.Lock()


def _mark_processed(order_id: str) -> bool:
    with _processed_lock:
        if order_id in _processed:
            return False
        _processed.add(order_id)
        if len(_processed) > 2000:
            _processed.clear()
            _processed.add(order_id)
        return True


# ═══════════════════════════════════════════════════
#  ОЖИДАНИЕ USERNAME ОТ ПОКУПАТЕЛЯ
# ═══════════════════════════════════════════════════
# ═══════════════════════════════════════════════════
#  УВЕДОМЛЕНИЯ ВЛАДЕЛЬЦУ
# ═══════════════════════════════════════════════════
def _get_owners() -> list:
    try:
        with open(os.path.join("storage", "cache", "tg_authorized_users.json"),
                  encoding="utf-8") as f:
            return [int(k) for k in json.load(f).keys()]
    except Exception:
        return []


def _notify(bot: telebot.TeleBot, text: str) -> None:
    for uid in _get_owners():
        try:
            bot.send_message(uid, text)
        except Exception:
            pass


# ═══════════════════════════════════════════════════
#  USERNAME
# ═══════════════════════════════════════════════════
_LINE = "━━━━━━━━━━━━━━━"


def _fmt_variants(variants: List[dict]) -> str:
    rows = []
    for i, v in enumerate(variants, 1):
        rows.append(f"  {i} — {v['emoji']}  {v['name']}")
    return "\n".join(rows)


def _step_text(step: str, dialog: dict) -> str:
    """Текст очередного вопроса покупателю."""
    if step == STEP_VARIANT:
        variants = dialog["variants"]
        return (
            f"🎁  ВЫБЕРИТЕ ПОДАРОК\n{_LINE}\n\n"
            f"{_fmt_variants(variants)}\n\n"
            f"Отправьте номер варианта: "
            f"{' или '.join(str(i) for i in range(1, len(variants) + 1))}"
        )

    if step == STEP_USERNAME:
        qty = dialog.get("count", 1)
        what = f"{qty} подарков" if qty > 1 else "подарка"
        return (
            f"👤  ПОЛУЧАТЕЛЬ\n{_LINE}\n\n"
            f"Отправьте Telegram username для {what}.\n\n"
            f"Например:  @durov\n\n"
            f"Где взять: Telegram — Настройки — Имя пользователя.\n"
            f"Можно прислать и ссылку вида t.me/durov"
        )

    if step == STEP_ANON:
        return (
            f"🕶  КАК ОТПРАВИТЬ\n{_LINE}\n\n"
            f"  1 — Анонимно\n"
            f"      получатель не увидит, от кого подарок\n\n"
            f"  2 — От вашего имени\n"
            f"      получатель увидит ваш профиль\n\n"
            f"Отправьте 1 или 2"
        )

    if step == STEP_COMMENT:
        comment = _cfg.get("gift_comment") or "Спасибо за покупку! ❤️"
        return (
            f"💬  ПОДПИСЬ К ПОДАРКУ\n{_LINE}\n\n"
            f"  1 — С подписью\n"
            f"      «{comment}»\n\n"
            f"  2 — Без подписи\n\n"
            f"  Либо просто отправьте свой текст —\n"
            f"  он станет подписью к подарку.\n\n"
            f"Отправьте 1, 2 или свой текст"
        )

    return ""


def _next_step(dialog: dict) -> Optional[str]:
    """Определяет следующий незаполненный шаг. None — всё готово."""
    if dialog.get("variant_index") is None and len(dialog["variants"]) > 1:
        return STEP_VARIANT
    if not dialog.get("username"):
        return STEP_USERNAME
    if dialog.get("anonymous") is None and _cfg.get("ask_anonymous", True):
        return STEP_ANON
    if dialog.get("comment") is None and _cfg.get("ask_comment", True):
        return STEP_COMMENT
    return None


def _finalize_dialog(dialog: dict) -> dict:
    """Проставляет значения для пропущенных шагов."""
    if dialog.get("variant_index") is None:
        dialog["variant_index"] = 0
    if dialog.get("anonymous") is None:
        dialog["anonymous"] = False
    if dialog.get("comment") is None:
        dialog["comment"] = _cfg.get("gift_comment") or ""
    return dialog


def _summary(dialog: dict) -> str:
    v = dialog["variants"][dialog["variant_index"]]
    qty = dialog.get("count", 1)
    lines = [
        f"✅  ВСЁ ГОТОВО\n{_LINE}\n",
        f"Подарок:    {v['emoji']} {v['name']}" + (f"  ×{qty}" if qty > 1 else ""),
        f"Получатель: @{dialog['username'].lstrip('@')}",
        f"Отправка:   {'анонимно' if dialog['anonymous'] else 'от вашего имени'}",
    ]
    if dialog.get("comment"):
        lines.append(f"Подпись:    «{dialog['comment']}»")
    else:
        lines.append("Подпись:    без подписи")
    lines.append("\nОтправляю...")
    return "\n".join(lines)


def _ask_step(cardinal, chat_id, chat_name: str, dialog: dict, step: str) -> None:
    dialog["step"] = step
    dialog["expires_at"] = time.time() + int(_cfg.get("step_timeout", 600))
    _dialog_set(chat_id, dialog)
    cardinal.send_message(chat_id, _step_text(step, dialog), chat_name)


def _advance(cardinal, chat_id, chat_name: str, dialog: dict) -> None:
    """Двигает диалог: спрашивает следующее или запускает отправку."""
    step = _next_step(dialog)
    if step is not None:
        _ask_step(cardinal, chat_id, chat_name, dialog, step)
        return

    _dialog_pop(chat_id)
    dialog = _finalize_dialog(dialog)
    cardinal.send_message(chat_id, _summary(dialog), chat_name)

    variant = dialog["variants"][dialog["variant_index"]]
    threading.Thread(
        target=_send_gift_thread,
        args=(cardinal, chat_id, chat_name, dialog["username"],
              dialog["order_id"], variant["gift_id"], dialog.get("count", 1)),
        kwargs={"anonymous": dialog["anonymous"],
                "comment":   dialog["comment"],
                "variant":   variant},
        daemon=True,
    ).start()


def _start_dialog(cardinal, chat_id, chat_name: str, order_id: str,
                  lot: dict, count: int, username: Optional[str] = None) -> None:
    """Начинает пошаговый диалог после оплаты."""
    dialog = {
        "order_id":      order_id,
        "variants":      lot["variants"],
        "variant_index": 0 if len(lot["variants"]) == 1 else None,
        "username":      username,
        "anonymous":     None,
        "comment":       None,
        "count":         count,
        "chat_name":     chat_name,
        "expires_at":    time.time() + int(_cfg.get("step_timeout", 600)),
        "step":          None,
    }
    _advance(cardinal, chat_id, chat_name, dialog)



    if not username or not username.startswith("@"):
        return False
    return bool(re.match(r"^[a-zA-Z][a-zA-Z0-9_]{4,31}$", username[1:]))


def _validate_username(username: str) -> bool:
    if not username or not username.startswith("@"):
        return False
    return bool(re.match(r"^[a-zA-Z][a-zA-Z0-9_]{4,31}$", username[1:]))


def _normalize_username(raw: str) -> str:
    raw = (raw or "").strip()
    raw = re.sub(r"[.,!?;:]+$", "", raw)
    # Покупатель может прислать ссылку t.me/name — вытаскиваем ник
    m = re.search(r"(?:t\.me/|telegram\.me/)([A-Za-z0-9_]{5,32})", raw, re.IGNORECASE)
    if m:
        return "@" + m.group(1)
    if not raw.startswith("@"):
        raw = "@" + raw.lstrip("@")
    return raw


# ═══════════════════════════════════════════════════
#  ЛОТЫ
# ═══════════════════════════════════════════════════
def _set_lot_active(lot_id: str, cardinal, active: bool) -> bool:
    try:
        lf = cardinal.account.get_lot_fields(int(lot_id))
        if lf.active != active:
            lf.active = active
            lf.renew_fields()
            cardinal.account.save_lot(lf)
            return True
    except Exception as e:
        logger.error(f"[GiftSender] set lot {lot_id} active={active}: {e}")
    return False


def _deactivate_lots(cardinal) -> None:
    for lot_id in _cfg.get("lot_gifts", {}).keys():
        if _set_lot_active(lot_id, cardinal, False):
            logger.warning(f"$YELLOW[GiftSender] Лот {lot_id} деактивирован")


# ═══════════════════════════════════════════════════
#  ID ТРАНЗАКЦИИ (догружается фоном, покупателя не задерживает)
# ═══════════════════════════════════════════════════
async def _fetch_tx_proof(app, recipient_user_id: int, sent_gift_id: int) -> Optional[str]:
    from pyrogram.raw import functions
    me   = await app.get_me()
    peer = await app.resolve_peer(me.id)

    for delay in (1.0, 2.0, 3.0):
        await asyncio.sleep(delay)
        try:
            status  = await app.invoke(functions.payments.GetStarsStatus(peer=peer))
            history = getattr(status, "history", []) or []
        except Exception:
            continue

        for tx in history:
            amount = getattr(tx, "amount", None)
            if amount is None or getattr(amount, "amount", 0) >= 0:
                continue
            tx_peer  = getattr(tx, "peer", None)
            peer_obj = getattr(tx_peer, "peer", None) if tx_peer else None
            if getattr(peer_obj, "user_id", None) != recipient_user_id:
                continue
            stargift = getattr(tx, "stargift", None)
            tx_gid   = getattr(stargift, "id", None) if stargift else None
            if tx_gid is not None and int(tx_gid) != int(sent_gift_id):
                continue
            return str(tx.id)
    return None


async def _tx_followup(cardinal, chat_id, chat_name: str, order_id: str,
                       user_id: int, gift_id: int, count: int) -> None:
    """Фоном достаёт ID транзакции и досылает его покупателю отдельным сообщением.
    Покупатель уже получил подтверждение — это просто чек для его спокойствия."""
    try:
        app = _app
        if app is None:
            return
        tx = await _fetch_tx_proof(app, user_id, gift_id)
        if not tx:
            _log(f"TX_NOT_FOUND | order={order_id}")
            return
        _log(f"TX | order={order_id} | {tx}")
        word = "транзакции" if count == 1 else "транзакций"
        cardinal.send_message(
            chat_id,
            f"Чек {word} по вашему заказу:\n{tx}",
            chat_name,
        )
    except Exception as e:
        _log(f"TX_FOLLOWUP_ERR | order={order_id} | {type(e).__name__}: {e}")


# ═══════════════════════════════════════════════════
#  ОТПРАВКА ПОДАРКА
# ═══════════════════════════════════════════════════
MAX_SEND_RETRIES = 2
RETRY_DELAY_SEC  = 2

# Имя параметра анонимности в send_gift отличается между версиями форка.
# Определяем один раз через интроспекцию, чтобы не гадать.
_anon_param: Optional[str] = None
_anon_checked = False


def _detect_anon_param(app) -> Optional[str]:
    global _anon_param, _anon_checked
    if _anon_checked:
        return _anon_param
    _anon_checked = True
    try:
        import inspect
        params = inspect.signature(app.send_gift).parameters
        for name in ("is_private", "hide_my_name", "hide_name",
                     "anonymous", "is_anonymous"):
            if name in params:
                _anon_param = name
                _log(f"Параметр анонимности: {name}")
                break
        else:
            _log(f"Анонимность не поддерживается. Параметры send_gift: "
                 f"{list(params.keys())}")
    except Exception as e:
        _log(f"ANON_DETECT_FAIL | {e}")
    return _anon_param


def _supports_anonymous() -> bool:
    return _anon_param is not None


async def _send_one(app, user_id: int, gift_id: int, comment: str,
                    anonymous: bool, order_id: str, idx: int, total: int):
    """Отправляет один подарок. Возвращает True при успехе."""
    skip_comment = False

    for attempt in range(1, MAX_SEND_RETRIES + 2):
        kwargs = {"chat_id": user_id, "gift_id": gift_id}

        if comment and not skip_comment:
            kwargs["text"] = comment
            kwargs["entities"] = []      # без этого парсер форка отдаёт None

        if anonymous and _anon_param:
            kwargs[_anon_param] = True

        try:
            await app.send_gift(**kwargs)
            return True
        except TypeError as e:
            # Версия форка не знает какой-то параметр — убираем и пробуем снова
            msg = str(e)
            dropped = False
            for key in list(kwargs.keys()):
                if key in ("chat_id", "gift_id"):
                    continue
                if key in msg:
                    kwargs.pop(key, None)
                    dropped = True
            if dropped:
                _log(f"Убрал неподдерживаемый параметр | order={order_id} | {msg[:120]}")
                continue
            _log(f"TypeError | order={order_id} | {msg[:200]}")
            return False
        except Exception as e:
            err = str(e)

            if comment and not skip_comment and "NoneType' has no len()" in err:
                skip_comment = True
                _log(f"entities-баг, шлём без подписи | order={order_id}")
                continue

            fw = re.search(r"FLOOD_WAIT_(\d+)", err, re.IGNORECASE)
            if fw:
                wait = int(fw.group(1))
                if wait <= 30:
                    await asyncio.sleep(wait + 1)
                    continue
                _log(f"FLOOD_WAIT {wait}s | order={order_id}")
                return False

            if attempt <= MAX_SEND_RETRIES:
                await asyncio.sleep(RETRY_DELAY_SEC)
                continue

            _log(f"Подарок {idx}/{total} НЕ отправлен | order={order_id} | {err[:200]}")
            return False

    return False


async def _send_gifts(username: str, gift_id: int, count: int, order_id: str,
                      comment: str = "", anonymous: bool = False):
    """
    Отправляет подарки. Несколько штук — параллельно, но не лавиной:
    одновременность ограничена, иначе Telegram выдаст FLOOD_WAIT
    и мы потеряем больше времени, чем выиграли.
    """
    app = _app
    if app is None:
        return "no_client", None

    _detect_anon_param(app)

    clean = username.lstrip("@")
    try:
        user = await app.get_users(clean)
        if not user:
            return "invalid_username", None
    except Exception:
        return "invalid_username", None

    parallel = max(1, min(10, int(_cfg.get("parallel", 3))))

    if count == 1:
        ok = await _send_one(app, user.id, gift_id, comment, anonymous,
                             order_id, 1, 1)
        success = 1 if ok else 0
    else:
        sem = asyncio.Semaphore(parallel)

        async def worker(i: int):
            async with sem:
                return await _send_one(app, user.id, gift_id, comment,
                                       anonymous, order_id, i + 1, count)

        results = await asyncio.gather(*(worker(i) for i in range(count)),
                                       return_exceptions=True)
        success = sum(1 for r in results if r is True)

    _log(f"SEND_DONE | order={order_id} | {success}/{count} | "
         f"anon={anonymous} | comment={'да' if comment else 'нет'}")

    if success > 0:
        try:
            await app.archive_chats(user.id)
        except Exception:
            pass

    if success == count:
        return "ok", (success, user.id)
    if success > 0:
        return "partial", (success, count, user.id)
    return "failed", "не удалось отправить ни одного подарка"


def _send_gift_thread(
    cardinal, chat_id, chat_name: str, username: str,
    order_id: str, gift_id: str, count: int = 1, is_auto: bool = False,
    anonymous: bool = False, comment: str = "", variant: dict = None,
) -> None:
    t0 = time.time()

    try:
        # — Клиент —
        try:
            _get_app()
        except Exception as e:
            _log(f"CLIENT_FAIL | order={order_id} | {type(e).__name__}: {e}")
            cardinal.send_message(
                chat_id, "Система временно недоступна. Продавец свяжется с вами.", chat_name
            )
            _notify(cardinal.telegram.bot,
                    f"Не удалось подключиться к Telegram!\nЗаказ #{order_id}\n{e}")
            return

        # — Баланс из кэша, без лишнего запроса —
        need = count * MIN_STARS
        bal  = _get_cached_balance()
        if bal is None:
            try:
                bal = _submit(_refresh_balance(), timeout=30)
            except Exception:
                bal = None

        if bal is not None and bal < need:
            _log(f"LOW_STARS | order={order_id} | balance={bal} | need={need}")
            cardinal.send_message(
                chat_id,
                "Подарок временно недоступен — недостаточно звёзд.\n"
                "Продавец свяжется с вами.",
                chat_name,
            )
            _notify(cardinal.telegram.bot,
                    f"Мало звёзд! Баланс: {bal}, нужно {need}\nЛоты деактивированы!")
            _deactivate_lots(cardinal)
            return

        # — Отправка —
        status, payload = _submit(
            _send_gifts(username, int(gift_id), count, order_id,
                        comment=comment, anonymous=anonymous),
            timeout=240,
        )
        elapsed = round(time.time() - t0, 2)
        clean_u = username.lstrip("@")

        # ── OK ────────────────────────────────────────────────────────────────
        if status == "ok":
            sent_cnt, user_id = payload
            _spend_from_cache(sent_cnt * MIN_STARS)
            bal_now = _get_cached_balance()

            _log(f"OK | order={order_id} | to={username} | gift={gift_id} | "
                 f"count={sent_cnt} | {elapsed}s")

            gift_line = ""
            if variant:
                gift_line = f"Подарок:    {variant['emoji']} {variant['name']}\n"

            head = ("🎉  ПОДАРОК ОТПРАВЛЕН" if sent_cnt == 1
                    else f"🎉  ОТПРАВЛЕНО ПОДАРКОВ: {sent_cnt}")

            cardinal.send_message(
                chat_id,
                f"{head}\n{_LINE}\n\n"
                f"{gift_line}"
                f"Получатель: @{clean_u}\n"
                f"Отправлено: {'анонимно' if anonymous else 'от вашего имени'}\n"
                + (f"Подпись:    «{comment}»\n" if comment else "")
                + f"\nПроверить: https://t.me/{clean_u}\n\n"
                f"Подарок уже в разделе «Мои подарки» вашего профиля Telegram.\n\n"
                f"Пожалуйста, подтвердите выполнение заказа и оставьте отзыв!",
                chat_name,
            )

            _notify(
                cardinal.telegram.bot,
                f"Выдано x{sent_cnt}  ({elapsed}s)\n{username}\nЗаказ #{order_id}\n"
                + (f"{variant['emoji']} {variant['name']}\n" if variant else "")
                + f"{'анонимно' if anonymous else 'от имени'}"
                + (", с подписью" if comment else ", без подписи") + "\n"
                f"Звёзд осталось: {bal_now if bal_now is not None else '?'}",
            )

            # ID транзакции догружаем фоном — покупатель уже всё получил
            _submit_bg(_tx_followup(
                cardinal, chat_id, chat_name, order_id, user_id, int(gift_id), sent_cnt
            ))

            # Баланс сверяем с Telegram фоном
            _submit_bg(_refresh_balance())

            if bal_now is not None and bal_now < MIN_STARS:
                _deactivate_lots(cardinal)
                _notify(cardinal.telegram.bot,
                        f"Мало звёзд: {bal_now} (нужно {MIN_STARS})\nЛоты деактивированы!")

        # ── PARTIAL ───────────────────────────────────────────────────────────
        elif status == "partial":
            sent_cnt, total, user_id = payload
            _spend_from_cache(sent_cnt * MIN_STARS)
            _log(f"PARTIAL | order={order_id} | {sent_cnt}/{total} | {elapsed}s")
            cardinal.send_message(
                chat_id,
                f"Отправлено {sent_cnt} из {total} подарков на @{clean_u}.\n\n"
                f"Свяжитесь с продавцом — оставшиеся отправим вручную.",
                chat_name,
            )
            _notify(cardinal.telegram.bot,
                    f"Частичная выдача: {sent_cnt}/{total}\n{username}\nЗаказ #{order_id}")
            _submit_bg(_refresh_balance())

        # ── INVALID USERNAME ──────────────────────────────────────────────────
        elif status == "invalid_username":
            _log(f"INVALID_USERNAME | order={order_id} | {username}")
            cardinal.send_message(
                chat_id,
                f"Пользователь {username} не найден в Telegram.\n\n"
                f"Проверьте написание и отправьте username ещё раз в формате @username",
                chat_name,
            )
            # Переспрашиваем ТОЛЬКО username — остальные ответы покупателя
            # уже получены, заставлять проходить всё заново незачем.
            variant = variant or {"gift_id": str(gift_id),
                                  "emoji": "🎁", "name": "Подарок"}
            retry = {
                "order_id":      order_id,
                "variants":      [variant],
                "variant_index": 0,
                "username":      None,
                "anonymous":     anonymous,
                "comment":       comment,
                "count":         count,
                "chat_name":     chat_name,
                "expires_at":    time.time() + int(_cfg.get("step_timeout", 600)),
                "step":          None,
            }
            _ask_step(cardinal, chat_id, chat_name, retry, STEP_USERNAME)

        # ── NO CLIENT ─────────────────────────────────────────────────────────
        elif status == "no_client":
            cardinal.send_message(
                chat_id, "Система временно недоступна. Продавец свяжется с вами.", chat_name
            )
            _notify(cardinal.telegram.bot, f"Клиент Telegram не поднят!\nЗаказ #{order_id}")

        # ── FAILED ────────────────────────────────────────────────────────────
        else:
            err = payload or "неизвестная ошибка"
            _log(f"FAILED | order={order_id} | {username} | gift={gift_id} | {err}")

            # Сессия могла отвалиться — пробуем переподнять клиент к следующему разу
            if any(k in str(err).upper() for k in
                   ("AUTH_KEY", "SESSION", "UNAUTHORIZED", "CONNECTION")):
                _log("Похоже на обрыв сессии — переподключаюсь")
                try:
                    _get_app(force_restart=True)
                except Exception:
                    pass

            cardinal.send_message(
                chat_id,
                "Произошла ошибка при отправке подарка.\nПродавец свяжется с вами.",
                chat_name,
            )
            _notify(cardinal.telegram.bot,
                    f"Ошибка выдачи!\nЗаказ #{order_id}\n{username}\ngift={gift_id}\n{err}")

    except Exception as e:
        elapsed = round(time.time() - t0, 2)
        _log(f"ERROR | order={order_id} | {type(e).__name__}: {e} | {elapsed}s\n"
             f"{traceback.format_exc()}")
        logger.error(f"$RED[GiftSender] {e}")
        cardinal.send_message(
            chat_id,
            "Произошла ошибка при отправке подарка. Свяжитесь с продавцом.",
            chat_name,
        )
        _notify(cardinal.telegram.bot, f"Ошибка выдачи\nЗаказ #{order_id}\n{e}")


# ═══════════════════════════════════════════════════
#  ПРОВЕРКА СЕССИИ
# ═══════════════════════════════════════════════════
def _test_session_thread(bot, chat_id: int) -> None:
    t0 = time.time()

    # Ловим главную причину сбоя до попытки подключения
    if not _pyrogram_has_stars():
        bot.send_message(
            chat_id,
            f"Сессия не проверена!\n\n"
            f"Установлен pyrogram {_pyrogram_version()} — это официальная версия, "
            f"в ней нет поддержки звёзд и подарков.\n\n"
            f"Нужен форк {PYROGRAM_FORK}. Откройте «Библиотеки» и нажмите "
            f"«Поставить {PYROGRAM_FORK}», затем перезапустите Cardinal.\n\n"
            f"Вручную:\n"
            f"{sys.executable} -m pip uninstall -y pyrogram\n"
            f"{sys.executable} -m pip install -U {PYROGRAM_FORK}",
        )
        return

    try:
        _get_app()

        # Pyrogram авто-оборачивает методы: вызванные из обычного потока они
        # выполняются синхронно и возвращают готовый результат, а не корутину.
        # Поэтому все обращения к клиенту заворачиваем в собственную корутину.
        async def _check():
            me  = await _app.get_me()
            bal = await _fetch_balance(_app)
            return me, bal

        me, bal = _submit(_check(), timeout=45)

        with _balance_lock:
            global _balance_cache
            _balance_cache = bal

        name = f"{me.first_name or ''} {me.last_name or ''}".strip()
        bot.send_message(
            chat_id,
            f"Сессия работает!\n\n"
            f"Аккаунт: {name}\n"
            f"Username: @{me.username or '—'}\n"
            f"Баланс звёзд: {bal}\n"
            f"Отклик: {round(time.time() - t0, 2)}s\n\n"
            f"Подключение постоянное — выдача идёт мгновенно.",
        )
    except Exception as e:
        bot.send_message(chat_id, f"Сессия не работает!\n\nОшибка: {e}")


# ═══════════════════════════════════════════════════
#  ЗАПРОС USERNAME
# ═══════════════════════════════════════════════════
# ═══════════════════════════════════════════════════
#  ПАРСИНГ ЗАКАЗА
# ═══════════════════════════════════════════════════
def _parse_order_info(text: str) -> Tuple[Optional[str], int]:
    if not text:
        return None, 1

    count = 1
    cm = re.search(r"Подарком,\s*(\d+)\s*шт\.", text)
    if cm:
        count = int(cm.group(1))
        um = re.search(r"шт\.\s*,\s*(@\S+)", text)
        if um:
            return _normalize_username(um.group(1)), count

    um = re.search(r"Подарком,\s*(@?\S+)", text)
    if um:
        return _normalize_username(um.group(1)), count

    return None, count


# ═══════════════════════════════════════════════════
#  CALLBACK-КОНСТАНТЫ
# ═══════════════════════════════════════════════════
CBT_TOGGLE       = "GS_Toggle"
CBT_SET_API      = "GS_SetApi"
CBT_API_DONE     = "GS_ApiDone"
CBT_SET_SESSION  = "GS_SetSession"
CBT_SESSION_DONE = "GS_SessionDone"
CBT_TEST_SESSION = "GS_TestSession"
CBT_RECONNECT    = "GS_Reconnect"
CBT_DEPS         = "GS_Deps"
CBT_DEPS_FIX     = "GS_DepsFix"
CBT_LOTS         = "GS_Lots"
CBT_ADD_LOT      = "GS_AddLot"
CBT_ADD_LOT_D    = "GS_AddLotDone"
CBT_ADD_LOT_GIFT = "GS_AddLotGift"
CBT_LOT_VIEW     = "GS_LotView"
CBT_VAR_ADD      = "GS_VarAdd"
CBT_VAR_ADD_D    = "GS_VarAddD"
CBT_VAR_DEL      = "GS_VarDel"
CBT_PRESETS      = "GS_Presets"
CBT_PRESET_PICK  = "GS_PresetPick"
CBT_PRESET_D     = "GS_PresetDone"
CBT_DIALOG       = "GS_Dialog"
CBT_ASK_ANON     = "GS_AskAnon"
CBT_ASK_COMMENT  = "GS_AskComment"
CBT_COMMENT_TEXT = "GS_CommentText"
CBT_COMMENT_D    = "GS_CommentD"
CBT_PARALLEL     = "GS_Parallel"
CBT_PARALLEL_D   = "GS_ParallelD"
CBT_TIMEOUT      = "GS_Timeout"
CBT_TIMEOUT_D    = "GS_TimeoutD"
CBT_DEL_LOT      = "GS_DelLot"


def _deps_line() -> str:
    """Строка статуса библиотек для меню."""
    ver   = _pyrogram_version()
    stars = _pyrogram_has_stars()

    if ver == "не установлен":
        pyro = "❌ pyrogram не установлен"
    elif stars:
        pyro = f"✅ pyrogram {ver} (подарки и звёзды доступны)"
    else:
        pyro = (f"❌ pyrogram {ver} — это официальная версия,\n"
                f"     она НЕ умеет подарки и звёзды.\n"
                f"     Нужен форк {PYROGRAM_FORK} — нажмите «Переустановить».")

    try:
        import tgcrypto  # noqa: F401
        tgc = "✅ tgcrypto"
    except ImportError:
        tgc = "⚠️ tgcrypto нет (работает, но медленнее)"
    return f"{pyro}\n{tgc}"


def _main_text() -> str:
    cfg    = _load_cfg()
    api_ok = bool(cfg.get("api_id") and cfg.get("api_hash"))
    sess   = bool(cfg.get("session_string"))
    en     = cfg.get("enabled")
    lots   = _get_lots()
    online = _app is not None
    bal    = _get_cached_balance()

    if lots:
        rows = []
        for lid, lot in lots.items():
            vs = "  ".join(f"{v['emoji']}{v['name']}" for v in lot["variants"])
            rows.append(f"  {lid}  ·  {vs}")
        lots_block = "\n".join(rows)
    else:
        lots_block = "  не привязаны — плагин НЕ работает"

    steps = []
    if cfg.get("ask_anonymous", True):
        steps.append("анонимность")
    if cfg.get("ask_comment", True):
        steps.append("подпись")
    steps_line = ", ".join(steps) if steps else "только username"

    deps_warn = ""
    if _DEPS_FAILED:
        names = ", ".join(p for p, _ in _DEPS_FAILED)
        deps_warn = f"\n\n⚠️ Не установились: {names}\nОткройте «Библиотеки»."

    return (
        f"🎁  TG GIFT SENDER  v{VERSION}\n"
        f"      автор {CREDITS}\n"
        f"{_LINE}\n\n"
        f"СОСТОЯНИЕ\n"
        f"  {'🟢 Активен' if (en and api_ok and sess) else '🔴 Выключен'}\n"
        f"  API: {'✅' if api_ok else '❌'}   "
        f"Сессия: {'✅' if sess else '❌'}   "
        f"Связь: {'✅' if online else '🔴'}\n"
        f"  Звёзд: {bal if bal is not None else '?'}\n\n"
        f"ЛОТЫ ({len(lots)})\n"
        f"{lots_block}\n\n"
        f"ДИАЛОГ С ПОКУПАТЕЛЕМ\n"
        f"  Спрашиваем: {steps_line}\n"
        f"  Подпись по умолчанию: {cfg.get('gift_comment') or '—'}\n"
        f"  Параллельно: {cfg.get('parallel', 3)} подарка\n"
        f"{deps_warn}"
    )


def _kb_main() -> K:
    cfg  = _load_cfg()
    lots = _get_lots()
    kb   = K(row_width=1)
    kb.add(B("🟢 Плагин включён" if cfg.get("enabled") else "🔴 Плагин выключен",
             callback_data=CBT_TOGGLE))
    kb.add(B(f"📦 Лоты и подарки  ·  {len(lots)}" if lots
             else "📦 Лоты и подарки  ·  пусто!", callback_data=CBT_LOTS))
    kb.add(B("💬 Диалог с покупателем", callback_data=CBT_DIALOG))
    kb.row(B("🔑 API", callback_data=CBT_SET_API),
           B("🔗 Session", callback_data=CBT_SET_SESSION))
    kb.row(B("🧪 Проверить", callback_data=CBT_TEST_SESSION),
           B("🔄 Переподключить", callback_data=CBT_RECONNECT))
    kb.add(B("🧩 Библиотеки", callback_data=CBT_DEPS))
    kb.add(B("◀️ Назад", callback_data=f"{CBT.EDIT_PLUGIN}:{UUID}:0"))
    return kb


def _kb_back() -> K:
    return K().add(B("🔙 Назад", callback_data=f"{CBT.PLUGIN_SETTINGS}:{UUID}"))


def _lots_text() -> str:
    lots = _get_lots()
    if not lots:
        return (
            f"📦  ЛОТЫ И ПОДАРКИ\n{_LINE}\n\n"
            f"Пока ничего не привязано.\n\n"
            f"К одному лоту можно привязать несколько подарков —\n"
            f"покупатель сам выберет, какой хочет получить.\n\n"
            f"«Готовый набор» — привязать Мишку и Сердце в один тап.\n"
            f"«Добавить вручную» — любой подарок по его ID.\n\n"
            f"Актуальные ID подарков:\n{GIFT_IDS_CHANNEL}"
        )
    rows = []
    for lid, lot in lots.items():
        vs = "\n".join(f"     {v['emoji']}  {v['name']}  ·  {v['gift_id']}"
                       for v in lot["variants"])
        rows.append(f"  ЛОТ {lid}\n{vs}")
    return (f"📦  ЛОТЫ И ПОДАРКИ  ·  {len(lots)}\n{_LINE}\n\n"
            + "\n\n".join(rows))


def _kb_lots() -> K:
    lots = _get_lots()
    kb   = K(row_width=1)
    kb.add(B("⚡ Готовый набор", callback_data=CBT_PRESETS))
    kb.add(B("➕ Добавить вручную", callback_data=CBT_ADD_LOT))
    for lid, lot in lots.items():
        emojis = "".join(v["emoji"] for v in lot["variants"])
        kb.add(B(f"⚙️ Лот {lid}  ·  {emojis}", callback_data=f"{CBT_LOT_VIEW}:{lid}"))
    kb.add(B("🔙 Назад", callback_data=f"{CBT.PLUGIN_SETTINGS}:{UUID}"))
    return kb


def _lot_text(lot_id: str) -> str:
    lot = _get_lot(lot_id)
    if not lot:
        return "Лот не найден."
    rows = "\n".join(
        f"  {i}.  {v['emoji']}  {v['name']}\n      ID: {v['gift_id']}"
        for i, v in enumerate(lot["variants"], 1))
    tail = ("\n\nПокупатель увидит выбор из этих вариантов."
            if len(lot["variants"]) > 1
            else "\n\nОдин вариант — выбор покупателю не предлагается.")
    return f"⚙️  ЛОТ {lot_id}\n{_LINE}\n\n{rows}{tail}"


def _kb_lot(lot_id: str) -> K:
    lot = _get_lot(lot_id) or {"variants": []}
    kb  = K(row_width=1)
    kb.add(B("➕ Добавить вариант подарка", callback_data=f"{CBT_VAR_ADD}:{lot_id}"))
    for i, v in enumerate(lot["variants"]):
        kb.add(B(f"🗑 {v['emoji']} {v['name'][:20]}",
                 callback_data=f"{CBT_VAR_DEL}:{lot_id}:{i}"))
    kb.add(B("🗑 Удалить лот целиком", callback_data=f"{CBT_DEL_LOT}:{lot_id}"))
    kb.add(B("🔙 Назад", callback_data=CBT_LOTS))
    return kb


def _presets_text() -> str:
    rows = []
    for p in _PRESETS:
        vs = "  ".join(f"{v['emoji']} {v['name']}" for v in p["variants"])
        rows.append(f"  {p['title']}\n     {vs}\n     {p['hint']}")
    return (
        f"⚡  ГОТОВЫЕ НАБОРЫ\n{_LINE}\n\n"
        + "\n\n".join(rows) +
        f"\n\n{_LINE}\n"
        f"Выберите набор — и укажите ID лота.\n"
        f"Подарки привяжутся сразу, без ручного ввода ID.\n\n"
        f"Актуальные ID всех подарков:\n{GIFT_IDS_CHANNEL}"
    )


def _kb_presets() -> K:
    kb = K(row_width=1)
    for p in _PRESETS:
        emojis = "".join(v["emoji"] for v in p["variants"])
        kb.add(B(f"{emojis}  {p['title']}",
                 callback_data=f"{CBT_PRESET_PICK}:{p['key']}"))
    kb.add(B("🔙 Назад", callback_data=CBT_LOTS))
    return kb


def _dialog_text() -> str:
    cfg = _load_cfg()
    return (
        f"💬  ДИАЛОГ С ПОКУПАТЕЛЕМ\n{_LINE}\n\n"
        f"После оплаты бот задаёт вопросы по очереди —\n"
        f"так покупателю понятнее, чем всё сразу.\n\n"
        f"ШАГИ\n"
        f"  1. Выбор подарка — если вариантов больше одного\n"
        f"  2. Username получателя\n"
        f"  3. Анонимно или от своего имени "
        f"{'✅' if cfg.get('ask_anonymous', True) else '— выключено'}\n"
        f"  4. Подпись к подарку "
        f"{'✅' if cfg.get('ask_comment', True) else '— выключено'}\n\n"
        f"Подпись по умолчанию:\n  «{cfg.get('gift_comment') or '—'}»\n\n"
        f"Ожидание ответа: {cfg.get('step_timeout', 600) // 60} мин.\n"
        f"Параллельная отправка: {cfg.get('parallel', 3)} подарка разом"
    )


def _kb_dialog() -> K:
    cfg = _load_cfg()
    return K(row_width=1) \
        .add(B(f"{'✅' if cfg.get('ask_anonymous', True) else '❌'} Спрашивать про анонимность",
               callback_data=CBT_ASK_ANON)) \
        .add(B(f"{'✅' if cfg.get('ask_comment', True) else '❌'} Спрашивать про подпись",
               callback_data=CBT_ASK_COMMENT)) \
        .add(B("✏️ Подпись по умолчанию", callback_data=CBT_COMMENT_TEXT)) \
        .add(B(f"⚡ Параллельно: {cfg.get('parallel', 3)}", callback_data=CBT_PARALLEL)) \
        .add(B(f"⏱ Ожидание: {cfg.get('step_timeout', 600) // 60} мин.",
               callback_data=CBT_TIMEOUT)) \
        .add(B("🔙 Назад", callback_data=f"{CBT.PLUGIN_SETTINGS}:{UUID}"))


# ═══════════════════════════════════════════════════
#  INIT
# ═══════════════════════════════════════════════════
def init(cardinal) -> None:
    _load_cfg()
    tg  = cardinal.telegram
    bot: telebot.TeleBot = tg.bot

    # Прогрев подключения в фоне — первый заказ выдастся так же быстро, как сотый
    threading.Thread(target=_warmup, daemon=True).start()
    threading.Thread(target=_dialog_cleanup_loop, daemon=True,
                     name="GiftDialogCleanup").start()

    # Если при загрузке что-то не установилось — сообщаем владельцу сразу
    if _DEPS_FAILED:
        names = ", ".join(p for p, _ in _DEPS_FAILED)
        _notify(
            bot,
            f"TG Gift Sender: не удалось установить {names}\n\n"
            f"Окружение: {sys.executable}\n\n"
            f"Поставьте вручную:\n{sys.executable} -m pip install {names}\n\n"
            f"Или нажмите «Библиотеки» в настройках плагина.",
        )
    elif _DEPS_INSTALLED:
        _notify(bot, f"TG Gift Sender: доустановлено — {', '.join(_DEPS_INSTALLED)}")

    def open_settings(call: telebot.types.CallbackQuery):
        bot.edit_message_text(_main_text(), call.message.chat.id, call.message.id,
                              reply_markup=_kb_main())
        bot.answer_callback_query(call.id)

    def toggle(call: telebot.types.CallbackQuery):
        _load_cfg()
        _cfg["enabled"] = not _cfg.get("enabled", True)
        _save_cfg()
        open_settings(call)

    def reconnect(call: telebot.types.CallbackQuery):
        bot.answer_callback_query(call.id, "Переподключаюсь...")

        def _do():
            try:
                _get_app(force_restart=True)
                _submit(_refresh_balance(), timeout=30)
                bot.send_message(call.message.chat.id, "Подключение восстановлено!",
                                 reply_markup=_kb_back())
            except Exception as e:
                bot.send_message(call.message.chat.id, f"Не удалось: {e}",
                                 reply_markup=_kb_back())

        threading.Thread(target=_do, daemon=True).start()

    # ── API ──
    def show_deps(call: telebot.types.CallbackQuery):
        fails = ""
        if _DEPS_FAILED:
            fails = "\n\nОшибки установки:\n" + "\n".join(
                f"{p}: {err[:250]}" for p, err in _DEPS_FAILED
            )
        bot.edit_message_text(
            f"Библиотеки\n\n"
            f"{_deps_line()}\n\n"
            f"Окружение Cardinal:\n{sys.executable}\n\n"
            f"Официальный pyrogram больше не развивается и не поддерживает "
            f"подарки. Плагину нужен форк {PYROGRAM_FORK} — он ставится "
            f"вместо pyrogram и работает так же."
            f"{fails}",
            call.message.chat.id, call.message.id,
            reply_markup=K(row_width=1)
                .add(B(f"🔄 Поставить {PYROGRAM_FORK}", callback_data=CBT_DEPS_FIX))
                .add(B("🔙 Назад", callback_data=f"{CBT.PLUGIN_SETTINGS}:{UUID}")),
        )
        bot.answer_callback_query(call.id)

    def fix_deps(call: telebot.types.CallbackQuery):
        bot.answer_callback_query(call.id, "Устанавливаю, до минуты...")

        def _do():
            ok, out = _install_pyrogram_fork()
            lines = [f"{'✅' if ok else '❌'} {PYROGRAM_FORK}", out[:600]]

            for module, pkg in _REQUIRED_EXTRA:
                ok2, out2 = _pip_install(pkg)
                lines.append(f"{'✅' if ok2 else '⚠️'} {pkg}")

            lines.append("")
            if ok:
                lines.append("Готово! Перезапустите Cardinal, "
                             "затем нажмите «Проверить сессию».")
            else:
                lines.append("Не получилось. Установите вручную:")
                lines.append(f"{sys.executable} -m pip uninstall -y pyrogram")
                lines.append(f"{sys.executable} -m pip install -U {PYROGRAM_FORK}")

            bot.send_message(call.message.chat.id, "\n".join(lines),
                             reply_markup=_kb_back())

        threading.Thread(target=_do, daemon=True).start()

    def set_api(call: telebot.types.CallbackQuery):
        res = bot.send_message(call.message.chat.id,
                               "Введите API ID (my.telegram.org):")
        tg.set_state(call.message.chat.id, res.id, call.from_user.id,
                     CBT_API_DONE, {"step": "api_id"})
        bot.answer_callback_query(call.id)

    def api_done(message: telebot.types.Message):
        state = tg.get_state(message.chat.id, message.from_user.id)
        step  = state["data"].get("step")
        if step == "api_id":
            if not message.text.strip().isdigit():
                bot.send_message(message.chat.id, "Только цифры. Попробуйте снова:")
                return
            tg.set_state(message.chat.id, message.id, message.from_user.id,
                         CBT_API_DONE, {"step": "api_hash", "api_id": message.text.strip()})
            bot.send_message(message.chat.id, "Принято. Введите API Hash:")
        elif step == "api_hash":
            api_id = state["data"]["api_id"]
            tg.clear_state(message.chat.id, message.from_user.id, True)
            _load_cfg()
            _cfg["api_id"]   = api_id
            _cfg["api_hash"] = message.text.strip()
            _save_cfg()
            bot.send_message(message.chat.id,
                             "API сохранён! Теперь добавьте String Session.",
                             reply_markup=_kb_back())

    # ── Session ──
    def set_session(call: telebot.types.CallbackQuery):
        res = bot.send_message(
            call.message.chat.id,
            "Отправьте String Session.\n\n"
            "Сгенерировать на ПК:\n"
            "pip install pyrogram tgcrypto\n\n"
            "python3 -c \"\n"
            "from pyrogram import Client\n"
            "with Client('s', api_id=ВАШ_ID, api_hash='ВАШ_HASH') as app:\n"
            "    print(app.export_session_string())\n\""
        )
        tg.set_state(call.message.chat.id, res.id, call.from_user.id, CBT_SESSION_DONE, {})
        bot.answer_callback_query(call.id)

    def session_done(message: telebot.types.Message):
        tg.clear_state(message.chat.id, message.from_user.id, True)
        s = message.text.strip()
        if len(s) < 50:
            bot.send_message(message.chat.id, "Слишком короткая строка.")
            return
        _load_cfg()
        _cfg["session_string"] = s
        _save_cfg()
        bot.send_message(message.chat.id, "Сессия сохранена! Подключаюсь...",
                         reply_markup=_kb_back())
        threading.Thread(target=lambda: _warmup(), daemon=True).start()

    def test_session(call: telebot.types.CallbackQuery):
        if not _is_ready():
            bot.answer_callback_query(call.id, "Заполните API и Session!", show_alert=True)
            return
        bot.answer_callback_query(call.id)
        threading.Thread(target=_test_session_thread,
                         args=(bot, call.message.chat.id), daemon=True).start()

    # ── Лоты ──
    # ── Лоты и варианты подарков ─────────────────────────────────────────────
    def show_lots(call: telebot.types.CallbackQuery):
        bot.edit_message_text(_lots_text(), call.message.chat.id, call.message.id,
                              reply_markup=_kb_lots())
        bot.answer_callback_query(call.id)

    def view_lot(call: telebot.types.CallbackQuery):
        lot_id = call.data.split(":", 1)[1]
        bot.edit_message_text(_lot_text(lot_id), call.message.chat.id,
                              call.message.id, reply_markup=_kb_lot(lot_id))
        bot.answer_callback_query(call.id)

    def add_lot(call: telebot.types.CallbackQuery):
        res = bot.send_message(
            call.message.chat.id,
            f"➕  НОВЫЙ ЛОТ\n{_LINE}\n\n"
            f"Отправьте ID лота и подарок одной строкой:\n\n"
            f"58627935 5170233102089322756 🧸 Мишка\n\n"
            f"Формат:  ID_лота  ID_подарка  эмодзи  название\n"
            f"Эмодзи и название можно не указывать.\n\n"
            f"Чтобы сразу дать выбор из двух подарков —\n"
            f"вторую строку с тем же ID лота:\n\n"
            f"58627935 5170233102089322756 🧸 Мишка\n"
            f"58627935 5170145012310081615 💝 Сердце\n\n"
            f"Актуальные ID подарков:\n{GIFT_IDS_CHANNEL}",
        )
        tg.set_state(call.message.chat.id, res.id, call.from_user.id,
                     CBT_ADD_LOT_D, {})
        bot.answer_callback_query(call.id)

    def _parse_variant_line(line: str):
        """Разбирает строку: ID_лота ID_подарка [эмодзи] [название]."""
        parts = line.split()
        if len(parts) < 2:
            return None, None, "нужны ID лота и ID подарка"
        raw_lot = parts[0]
        lot_id = raw_lot.split("id=")[-1].split("&")[0] if "id=" in raw_lot else raw_lot
        lot_id = re.sub(r"\D", "", lot_id)
        gift_id = re.sub(r"\D", "", parts[1])
        if not lot_id:
            return None, None, "не понял ID лота"
        if not gift_id:
            return None, None, "не понял ID подарка"

        emoji, name = "🎁", "Подарок"
        rest = parts[2:]
        if rest:
            # Первый токен считаем эмодзи, если в нём нет букв/цифр
            if not re.search(r"[\w]", rest[0]):
                emoji = rest[0][:8]
                rest  = rest[1:]
            if rest:
                name = " ".join(rest)[:40]
        return lot_id, {"gift_id": gift_id, "emoji": emoji, "name": name}, ""

    def add_lot_done(message: telebot.types.Message):
        tg.clear_state(message.chat.id, message.from_user.id, True)
        _load_cfg()
        raw_lots = dict(_cfg.get("lot_gifts") or {})
        added, bad = [], []

        for line in (message.text or "").splitlines():
            line = line.strip()
            if not line:
                continue
            lot_id, variant, err = _parse_variant_line(line)
            if not lot_id:
                bad.append(f"{line[:30]} — {err}")
                continue
            cur = _normalize_lot(raw_lots.get(lot_id)) or {"variants": []}
            if any(v["gift_id"] == variant["gift_id"] for v in cur["variants"]):
                bad.append(f"{lot_id} — подарок уже привязан")
                continue
            cur["variants"].append(variant)
            raw_lots[lot_id] = cur
            added.append(f"{lot_id}  {variant['emoji']} {variant['name']}")

        _cfg["lot_gifts"] = raw_lots
        _save_cfg()

        out = []
        if added:
            out.append("Привязано:")
            out += [f"  ✅ {a}" for a in added]
        if bad:
            if out: out.append("")
            out.append("Не добавлено:")
            out += [f"  ❌ {b}" for b in bad]
        if not out:
            out = ["Ничего не добавлено — не нашёл подходящих строк."]

        one = added[0].split()[0] if len(added) == 1 else None
        bot.send_message(message.chat.id, "\n".join(out),
                         reply_markup=_kb_lot(one) if one else _kb_back())

    def show_presets(call: telebot.types.CallbackQuery):
        bot.edit_message_text(_presets_text(), call.message.chat.id,
                              call.message.id, reply_markup=_kb_presets())
        bot.answer_callback_query(call.id)

    def preset_pick(call: telebot.types.CallbackQuery):
        key = call.data.split(":", 1)[1]
        p   = _get_preset(key)
        if not p:
            bot.answer_callback_query(call.id, "Набор не найден", show_alert=True)
            return
        vs = "\n".join(f"     {v['emoji']}  {v['name']}" for v in p["variants"])
        res = bot.send_message(
            call.message.chat.id,
            f"⚡  {p['title'].upper()}\n{_LINE}\n\n"
            f"{vs}\n\n"
            f"Цена подарка: {p['stars']} звёзд\n\n"
            f"Отправьте ID лота или ссылку на него:\n\n"
            f"58627935\n"
            f"https://funpay.com/lots/offer?id=58627935",
        )
        tg.set_state(call.message.chat.id, res.id, call.from_user.id,
                     CBT_PRESET_D, {"preset": key})
        bot.answer_callback_query(call.id)

    def preset_done(message: telebot.types.Message):
        state = tg.get_state(message.chat.id, message.from_user.id)
        tg.clear_state(message.chat.id, message.from_user.id, True)
        key = (state.get("data") or {}).get("preset") if state else None
        p   = _get_preset(key or "")
        if not p:
            return

        raw    = (message.text or "").strip()
        lot_id = raw.split("id=")[-1].split("&")[0] if "id=" in raw else raw
        lot_id = re.sub(r"\D", "", lot_id)
        if not lot_id:
            bot.send_message(message.chat.id,
                             "Не понял ID лота. Отправьте число или ссылку.",
                             reply_markup=_kb_back())
            return

        _load_cfg()
        raw_lots = dict(_cfg.get("lot_gifts") or {})
        existed  = _normalize_lot(raw_lots.get(lot_id))
        raw_lots[lot_id] = {"variants": [dict(v) for v in p["variants"]]}
        _cfg["lot_gifts"] = raw_lots
        saved = _save_cfg()

        vs = "\n".join(f"  {v['emoji']}  {v['name']}  ·  {v['gift_id']}"
                       for v in p["variants"])
        note = ""
        if existed:
            note = "\n\nПрежние подарки этого лота заменены."
        if len(p["variants"]) > 1:
            note += "\n\nПокупателю будет предложен выбор из двух вариантов."
        if not saved:
            note += "\n\n⚠️ Настройки не записались на диск!"

        bot.send_message(message.chat.id,
                         f"✅  ЛОТ {lot_id} НАСТРОЕН\n{_LINE}\n\n{vs}{note}",
                         reply_markup=_kb_lot(lot_id))

    def var_add(call: telebot.types.CallbackQuery):
        lot_id = call.data.split(":", 1)[1]
        res = bot.send_message(
            call.message.chat.id,
            f"➕ Ещё один подарок к лоту {lot_id}.\n\n"
            f"Отправьте:  ID_подарка  эмодзи  название\n\n"
            f"Например:\n5170145012310081615 💝 Сердце\n\n"
            f"ID подарков: {GIFT_IDS_CHANNEL}",
        )
        tg.set_state(call.message.chat.id, res.id, call.from_user.id,
                     CBT_VAR_ADD_D, {"lot_id": lot_id})
        bot.answer_callback_query(call.id)

    def var_add_done(message: telebot.types.Message):
        state  = tg.get_state(message.chat.id, message.from_user.id)
        tg.clear_state(message.chat.id, message.from_user.id, True)
        lot_id = (state.get("data") or {}).get("lot_id") if state else None
        if not lot_id:
            return

        lot_id2, variant, err = _parse_variant_line(f"{lot_id} {message.text or ''}")
        if not variant:
            bot.send_message(message.chat.id, f"Не понял: {err}",
                             reply_markup=_kb_lot(lot_id))
            return

        _load_cfg()
        raw_lots = dict(_cfg.get("lot_gifts") or {})
        cur = _normalize_lot(raw_lots.get(lot_id)) or {"variants": []}
        if any(v["gift_id"] == variant["gift_id"] for v in cur["variants"]):
            bot.send_message(message.chat.id, "Такой подарок уже привязан.",
                             reply_markup=_kb_lot(lot_id))
            return
        if len(cur["variants"]) >= 6:
            bot.send_message(message.chat.id,
                             "Больше 6 вариантов покупателю неудобно выбирать.",
                             reply_markup=_kb_lot(lot_id))
            return
        cur["variants"].append(variant)
        raw_lots[lot_id] = cur
        _cfg["lot_gifts"] = raw_lots
        _save_cfg()

        bot.send_message(message.chat.id,
                         f"Добавлено: {variant['emoji']} {variant['name']}",
                         reply_markup=_kb_lot(lot_id))

    def var_del(call: telebot.types.CallbackQuery):
        _, lot_id, idx = call.data.split(":", 2)
        _load_cfg()
        raw_lots = dict(_cfg.get("lot_gifts") or {})
        cur = _normalize_lot(raw_lots.get(lot_id))
        if not cur:
            bot.answer_callback_query(call.id, "Лот не найден")
            return
        try:
            i = int(idx)
            removed = cur["variants"].pop(i)
        except (ValueError, IndexError):
            bot.answer_callback_query(call.id, "Вариант не найден")
            return

        if cur["variants"]:
            raw_lots[lot_id] = cur
        else:
            raw_lots.pop(lot_id, None)     # последний вариант — убираем лот
        _cfg["lot_gifts"] = raw_lots
        _save_cfg()

        bot.answer_callback_query(call.id, f"Удалено: {removed['name']}")
        if lot_id in _get_lots():
            bot.edit_message_text(_lot_text(lot_id), call.message.chat.id,
                                  call.message.id, reply_markup=_kb_lot(lot_id))
        else:
            bot.edit_message_text(_lots_text(), call.message.chat.id,
                                  call.message.id, reply_markup=_kb_lots())

    def del_lot(call: telebot.types.CallbackQuery):
        lot_id = call.data.split(":", 1)[1]
        _load_cfg()
        raw_lots = dict(_cfg.get("lot_gifts") or {})
        raw_lots.pop(lot_id, None)
        _cfg["lot_gifts"] = raw_lots
        _save_cfg()
        bot.answer_callback_query(call.id, f"Лот {lot_id} удалён")
        bot.edit_message_text(_lots_text(), call.message.chat.id,
                              call.message.id, reply_markup=_kb_lots())

    # ── Диалог с покупателем ─────────────────────────────────────────────────
    def show_dialog(call: telebot.types.CallbackQuery):
        bot.edit_message_text(_dialog_text(), call.message.chat.id,
                              call.message.id, reply_markup=_kb_dialog())
        bot.answer_callback_query(call.id)

    def toggle_anon(call: telebot.types.CallbackQuery):
        _load_cfg()
        _cfg["ask_anonymous"] = not _cfg.get("ask_anonymous", True)
        _save_cfg()
        show_dialog(call)

    def toggle_comment(call: telebot.types.CallbackQuery):
        _load_cfg()
        _cfg["ask_comment"] = not _cfg.get("ask_comment", True)
        _save_cfg()
        show_dialog(call)

    def set_comment(call: telebot.types.CallbackQuery):
        res = bot.send_message(
            call.message.chat.id,
            f"✏️ Подпись к подарку по умолчанию.\n\n"
            f"Сейчас: «{_cfg.get('gift_comment') or '—'}»\n\n"
            f"Отправьте новый текст (до 120 символов).\n"
            f"Чтобы убрать подпись совсем — отправьте минус: -",
        )
        tg.set_state(call.message.chat.id, res.id, call.from_user.id,
                     CBT_COMMENT_D, {})
        bot.answer_callback_query(call.id)

    def comment_done(message: telebot.types.Message):
        tg.clear_state(message.chat.id, message.from_user.id, True)
        txt = (message.text or "").strip()
        _load_cfg()
        _cfg["gift_comment"] = "" if txt == "-" else txt[:120]
        _save_cfg()
        bot.send_message(message.chat.id,
                         f"Подпись: «{_cfg['gift_comment'] or '—'}»",
                         reply_markup=_kb_back())

    def set_parallel(call: telebot.types.CallbackQuery):
        res = bot.send_message(
            call.message.chat.id,
            f"⚡ Сколько подарков отправлять одновременно?\n\n"
            f"От 1 до 10. Больше — быстрее, но выше риск\n"
            f"получить временное ограничение от Telegram.\n"
            f"Оптимально 3.\n\nСейчас: {_cfg.get('parallel', 3)}",
        )
        tg.set_state(call.message.chat.id, res.id, call.from_user.id,
                     CBT_PARALLEL_D, {})
        bot.answer_callback_query(call.id)

    def parallel_done(message: telebot.types.Message):
        tg.clear_state(message.chat.id, message.from_user.id, True)
        try:
            v = max(1, min(10, int((message.text or "").strip())))
        except ValueError:
            bot.send_message(message.chat.id, "Нужно число от 1 до 10.",
                             reply_markup=_kb_back()); return
        _load_cfg(); _cfg["parallel"] = v; _save_cfg()
        bot.send_message(message.chat.id, f"Параллельно: {v}",
                         reply_markup=_kb_back())

    def set_timeout(call: telebot.types.CallbackQuery):
        res = bot.send_message(
            call.message.chat.id,
            f"⏱ Сколько минут ждать ответ покупателя на каждом шаге?\n\n"
            f"От 1 до 60.\n\nСейчас: {_cfg.get('step_timeout', 600) // 60}",
        )
        tg.set_state(call.message.chat.id, res.id, call.from_user.id,
                     CBT_TIMEOUT_D, {})
        bot.answer_callback_query(call.id)

    def timeout_done(message: telebot.types.Message):
        tg.clear_state(message.chat.id, message.from_user.id, True)
        try:
            v = max(1, min(60, int((message.text or "").strip()))) * 60
        except ValueError:
            bot.send_message(message.chat.id, "Нужно число от 1 до 60.",
                             reply_markup=_kb_back()); return
        _load_cfg(); _cfg["step_timeout"] = v; _save_cfg()
        bot.send_message(message.chat.id, f"Ожидание: {v // 60} мин.",
                         reply_markup=_kb_back())

    # ── Регистрация ───────────────────────────────────────────────────────────
    tg.cbq_handler(open_settings,   lambda c: f"{CBT.PLUGIN_SETTINGS}:{UUID}" in c.data)
    tg.cbq_handler(toggle,          lambda c: c.data == CBT_TOGGLE)
    tg.cbq_handler(reconnect,       lambda c: c.data == CBT_RECONNECT)
    tg.cbq_handler(show_deps,       lambda c: c.data == CBT_DEPS)
    tg.cbq_handler(fix_deps,        lambda c: c.data == CBT_DEPS_FIX)
    tg.cbq_handler(set_api,         lambda c: c.data == CBT_SET_API)
    tg.cbq_handler(set_session,     lambda c: c.data == CBT_SET_SESSION)
    tg.cbq_handler(test_session,    lambda c: c.data == CBT_TEST_SESSION)

    tg.cbq_handler(show_lots,       lambda c: c.data == CBT_LOTS)
    tg.cbq_handler(add_lot,         lambda c: c.data == CBT_ADD_LOT)
    tg.cbq_handler(show_presets,    lambda c: c.data == CBT_PRESETS)
    tg.cbq_handler(preset_pick,     lambda c: c.data.startswith(f"{CBT_PRESET_PICK}:"))
    tg.cbq_handler(view_lot,        lambda c: c.data.startswith(f"{CBT_LOT_VIEW}:"))
    tg.cbq_handler(var_add,         lambda c: c.data.startswith(f"{CBT_VAR_ADD}:"))
    tg.cbq_handler(var_del,         lambda c: c.data.startswith(f"{CBT_VAR_DEL}:"))
    tg.cbq_handler(del_lot,         lambda c: c.data.startswith(f"{CBT_DEL_LOT}:"))

    tg.cbq_handler(show_dialog,     lambda c: c.data == CBT_DIALOG)
    tg.cbq_handler(toggle_anon,     lambda c: c.data == CBT_ASK_ANON)
    tg.cbq_handler(toggle_comment,  lambda c: c.data == CBT_ASK_COMMENT)
    tg.cbq_handler(set_comment,     lambda c: c.data == CBT_COMMENT_TEXT)
    tg.cbq_handler(set_parallel,    lambda c: c.data == CBT_PARALLEL)
    tg.cbq_handler(set_timeout,     lambda c: c.data == CBT_TIMEOUT)

    st = lambda k: (lambda m: tg.check_state(m.chat.id, m.from_user.id, k))
    tg.msg_handler(api_done,        func=st(CBT_API_DONE))
    tg.msg_handler(session_done,    func=st(CBT_SESSION_DONE))
    tg.msg_handler(add_lot_done,    func=st(CBT_ADD_LOT_D))
    tg.msg_handler(preset_done,     func=st(CBT_PRESET_D))
    tg.msg_handler(var_add_done,    func=st(CBT_VAR_ADD_D))
    tg.msg_handler(comment_done,    func=st(CBT_COMMENT_D))
    tg.msg_handler(parallel_done,   func=st(CBT_PARALLEL_D))
    tg.msg_handler(timeout_done,    func=st(CBT_TIMEOUT_D))

    logger.info(f"$GREEN[GiftSender] v{VERSION} загружен ({CREDITS})")


# ═══════════════════════════════════════════════════
#  ХУКИ
# ═══════════════════════════════════════════════════
def message_hook(cardinal, event: NewMessageEvent) -> None:
    """Оплата заказа — запускаем пошаговый диалог."""
    try:
        _load_cfg()
        if not _cfg.get("enabled"):
            return

        msg = event.message
        if getattr(msg, "type", None) != MessageTypes.ORDER_PURCHASED:
            return
        if getattr(msg, "i_am_buyer", False):
            return

        order = cardinal.get_order_from_object(msg)
        if order is None:
            logger.warning("[GiftSender] Не удалось получить заказ")
            return

        chat_id   = int(msg.chat_id)
        chat_name = msg.chat_name or ""
        text      = msg.text or ""
        order_id  = order.id

        if not _mark_processed(order_id):
            return

        lots = _get_lots()
        if not lots:
            return

        # Определяем лот
        lot_id = ""
        bv = getattr(order, "buyer_viewing", None)
        if bv and getattr(bv, "lot_id", None) is not None:
            lot_id = str(bv.lot_id)

        if not lot_id and getattr(order, "subcategory", None):
            try:
                mine = cardinal.account.get_my_subcategory_lots(order.subcategory.id)
                for lot in mine:
                    if str(lot.id) in lots:
                        lot_id = str(lot.id)
                        break
            except Exception as e:
                logger.error(f"[GiftSender] get_my_subcategory_lots: {e}")

        lot = lots.get(str(lot_id))
        if not lot:
            logger.info(f"[GiftSender] Лот {lot_id} не привязан")
            return

        if not _is_ready():
            logger.error("[GiftSender] Сессия не настроена!")
            cardinal.send_message(chat_id,
                                  "Система недоступна. Свяжитесь с продавцом.",
                                  chat_name)
            _notify(cardinal.telegram.bot,
                    f"Заказ #{order_id}: сессия не настроена!")
            return

        username, count = _parse_order_info(text)
        if username and not _validate_username(username):
            username = None

        logger.info(f"$GREEN[GiftSender] Заказ #{order_id} | лот {lot_id} | "
                    f"вариантов {len(lot['variants'])} | ×{count}")

        _start_dialog(cardinal, chat_id, chat_name, order_id, lot, count, username)

    except Exception as e:
        _log(f"MESSAGE_HOOK_ERR | {e}\n{traceback.format_exc()}")


def dialog_hook(cardinal, event: NewMessageEvent) -> None:
    """Ответы покупателя на шаги диалога."""
    try:
        _load_cfg()
        if not _cfg.get("enabled"):
            return

        msg = event.message
        if getattr(msg, "type", None) is not MessageTypes.NON_SYSTEM:
            return

        # Свои исходящие пропускаем
        try:
            me_name = cardinal.account.username or ""
        except Exception:
            me_name = ""
        author = getattr(msg, "author", "") or ""
        if me_name and author.lower() == me_name.lower():
            return

        chat_id = int(msg.chat_id)
        dialog  = _dialog_get(chat_id)
        if dialog is None:
            return

        chat_name = dialog.get("chat_name") or msg.chat_name or ""
        text      = (msg.text or "").strip()
        step      = dialog.get("step")

        # ── Выбор варианта подарка ────────────────────────────────────────────
        if step == STEP_VARIANT:
            variants = dialog["variants"]
            choice   = None
            m = re.match(r"^\s*(\d{1,2})\s*$", text)
            if m:
                idx = int(m.group(1)) - 1
                if 0 <= idx < len(variants):
                    choice = idx
            if choice is None:
                # Может, написали эмодзи или название
                low = text.lower()
                for i, v in enumerate(variants):
                    if v["emoji"] in text or (v["name"] and v["name"].lower() in low):
                        choice = i
                        break
            if choice is None:
                cardinal.send_message(
                    chat_id,
                    f"Не понял выбор.\n\n{_fmt_variants(variants)}\n\n"
                    f"Отправьте номер: "
                    f"{' или '.join(str(i) for i in range(1, len(variants) + 1))}",
                    chat_name)
                _dialog_touch(chat_id)
                return

            dialog["variant_index"] = choice
            v = variants[choice]
            cardinal.send_message(chat_id,
                                  f"Выбрано: {v['emoji']} {v['name']}", chat_name)
            _advance(cardinal, chat_id, chat_name, dialog)
            return

        # ── Username ──────────────────────────────────────────────────────────
        if step == STEP_USERNAME:
            username = _normalize_username(text)
            if not _validate_username(username):
                cardinal.send_message(
                    chat_id,
                    "Не похоже на username.\n\n"
                    "Он начинается с @, содержит латиницу, цифры и _, "
                    "длина 5–32 символа.\n\n"
                    "Попробуйте ещё раз, например: @durov",
                    chat_name)
                _dialog_touch(chat_id)
                return
            dialog["username"] = username
            _advance(cardinal, chat_id, chat_name, dialog)
            return

        # ── Анонимность ───────────────────────────────────────────────────────
        if step == STEP_ANON:
            low = text.lower()
            if re.match(r"^\s*1\s*$", text) or "аноним" in low:
                dialog["anonymous"] = True
            elif re.match(r"^\s*2\s*$", text) or "имен" in low or "себя" in low:
                dialog["anonymous"] = False
            else:
                cardinal.send_message(
                    chat_id,
                    "Отправьте 1 — анонимно, или 2 — от вашего имени.",
                    chat_name)
                _dialog_touch(chat_id)
                return
            _advance(cardinal, chat_id, chat_name, dialog)
            return

        # ── Подпись ───────────────────────────────────────────────────────────
        if step == STEP_COMMENT:
            default = _cfg.get("gift_comment") or ""
            if re.match(r"^\s*1\s*$", text):
                dialog["comment"] = default
            elif re.match(r"^\s*2\s*$", text):
                dialog["comment"] = ""
            else:
                # Любой другой текст становится подписью
                custom = text[:120]
                if not custom:
                    cardinal.send_message(chat_id,
                                          "Отправьте 1, 2 или свой текст подписи.",
                                          chat_name)
                    _dialog_touch(chat_id)
                    return
                dialog["comment"] = custom
            _advance(cardinal, chat_id, chat_name, dialog)
            return

    except Exception as e:
        _log(f"DIALOG_HOOK_ERR | {e}\n{traceback.format_exc()}")


BIND_TO_PRE_INIT    = [init]
BIND_TO_NEW_MESSAGE = [message_hook, dialog_hook]
