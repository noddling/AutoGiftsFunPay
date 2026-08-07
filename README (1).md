<div align="center">

# 🎁 AutoGifts

**Автовыдача подарков Telegram за звёзды на FunPay**

Плагин для [FunPayCardinal](https://github.com/sidor0912/FunPayCardinal)

[![Version](https://img.shields.io/badge/version-11.1.0-blue)](https://github.com/noddling/AutoGiftsFunPay/releases)
[![Python](https://img.shields.io/badge/python-3.9%2B-3776AB?logo=python&logoColor=white)](https://www.python.org)
[![License](https://img.shields.io/badge/license-MIT-green)](https://github.com/noddling/AutoGiftsFunPay/blob/main/LICENSE)
[![Stars](https://img.shields.io/github/stars/noddling/AutoGiftsFunPay?style=flat&logo=github&color=yellow)](https://github.com/noddling/AutoGiftsFunPay/stargazers)
[![Telegram](https://img.shields.io/badge/dev-%40noddling-26A5E4?logo=telegram&logoColor=white)](https://t.me/noddling)

[Скачать](https://raw.githubusercontent.com/noddling/AutoGiftsFunPay/main/autogifts.py) · [Проблемы](https://github.com/noddling/AutoGiftsFunPay/issues) · [Автор](https://t.me/noddling)

</div>

---

## Как работает

```
Покупатель оплатил заказ
        ↓
🎁  Выбор подарка          ← если к лоту привязано несколько
        ↓
👤  Username получателя
        ↓
🕶  Анонимно или от своего имени
        ↓
💬  С подписью или без
        ↓
✅  Подарок отправлен + чек транзакции
```

Вопросы задаются по очереди, а не пачкой. Лишние шаги пропускаются: один вариант подарка — выбор не предлагается, username есть в тексте заказа — не спрашиваем.

---

## Возможности

**Быстро.** Подключение к Telegram поднимается один раз при старте и живёт всё время работы бота. Без этого клиент пересоздаётся на каждый заказ — 3–6 секунд впустую перед каждой выдачей. Здесь подарок уходит за доли секунды.

**Выбор подарка.** К лоту привязывается до 6 вариантов с эмодзи. Покупатель выбирает сам, цена одна.

**Параллельная отправка.** Несколько подарков за заказ уходят одновременно, с ограничением, чтобы не поймать `FLOOD_WAIT`.

**Анонимность и подпись.** Покупатель решает, показывать ли ваш профиль и что написать на карточке подарка — можно свой текст.

**Контроль баланса.** Звёзд не хватает — лоты деактивируются сами, чтобы не набрать заказов, которые вы не выполните.

**Чек транзакции.** ID из истории Stars догружается фоном и приходит покупателю отдельным сообщением, не задерживая выдачу.

---

## Установка

**1.** Скачайте [`autogifts.py`](https://raw.githubusercontent.com/noddling/AutoGiftsFunPay/main/autogifts.py) в папку `plugins/` вашего FunPayCardinal.

Или прямо на сервере:

```bash
cd /путь/к/FunPayCardinal/plugins
wget https://raw.githubusercontent.com/noddling/AutoGiftsFunPay/main/autogifts.py
```

**2.** Перезапустите Cardinal.

Зависимости плагин поставит сам, в то же окружение, где запущен бот.

> [!IMPORTANT]
> Официальный пакет `pyrogram` **не поддерживает звёзды и подарки** — он не развивается с 2023 года. Нужен форк [Kurigram](https://github.com/KurimuzonAkuma/kurigram). Плагин определяет это и заменяет пакет автоматически.

Если автоустановка не прошла — вручную тем Python, которым запущен Cardinal:

```bash
python -m pip uninstall -y pyrogram
python -m pip install -U kurigram tgcrypto
```

---

## Настройка

### 1. API Telegram

Получите `api_id` и `api_hash` на [my.telegram.org](https://my.telegram.org) → API development tools.

### 2. String Session

На своём компьютере:

```bash
pip install kurigram tgcrypto
```

```python
from pyrogram import Client

with Client("s", api_id=ВАШ_API_ID, api_hash="ВАШ_API_HASH") as app:
    print(app.export_session_string())
```

> [!WARNING]
> String session — **полный доступ к аккаунту Telegram**: переписка, отправка сообщений, трата звёзд. Не публикуйте её, не показывайте на скриншотах, не пересылайте.

### 3. Внесите в плагин

Настройки плагина в Telegram-боте Cardinal:

| Кнопка | Что вводить |
|---|---|
| 🔑 API | `api_id`, затем `api_hash` |
| 🔗 Session | string session |
| 🧪 Проверить | покажет аккаунт, баланс и отклик |

### 4. Привяжите лоты

**Готовым набором** — `📦 Лоты и подарки` → `⚡ Готовый набор` → выбрать → отправить ID лота:

| Набор | Подарки | Цена |
|---|---|---|
| Мишка + Сердце | 🧸 💝 | 15 ⭐ каждый |
| Только Мишка | 🧸 | 15 ⭐ |
| Только Сердце | 💝 | 15 ⭐ |

**Вручную** — `➕ Добавить вручную`:

```
ID_лота  ID_подарка  эмодзи  название
```

```
58627935 5170233102089322756 🧸 Мишка
58627935 5170145012310081615 💝 Сердце
```

Две строки с одним ID лота дают покупателю выбор из двух подарков.

ID подарков: [@GiftChangesIDs](https://t.me/GiftChangesIDs)

---

## Настройки диалога

Раздел `💬 Диалог с покупателем`:

| Параметр | По умолчанию | Описание |
|---|---|---|
| Спрашивать про анонимность | вкл | шаг выбора анонимной отправки |
| Спрашивать про подпись | вкл | шаг выбора подписи |
| Подпись по умолчанию | `Спасибо за покупку! ❤️` | что предлагается покупателю |
| Параллельно | 3 | подарков одновременно |
| Ожидание ответа | 10 мин | таймаут на каждом шаге |

> [!NOTE]
> Параллельность выше 5 повышает риск `FLOOD_WAIT` — потеряете больше времени, чем выиграете.

---

## Что видит покупатель

**Выбор подарка**

```
🎁  ВЫБЕРИТЕ ПОДАРОК
━━━━━━━━━━━━━━━

  1 — 🧸  Мишка
  2 — 💝  Сердце

Отправьте номер варианта: 1 или 2
```

**Результат**

```
🎉  ПОДАРОК ОТПРАВЛЕН
━━━━━━━━━━━━━━━

Подарок:    🧸 Мишка
Получатель: @durov
Отправлено: анонимно
Подпись:    «Спасибо за покупку! ❤️»

Проверить: https://t.me/durov
```

Отвечать можно номером, эмодзи или названием. На шаге подписи вместо `1`/`2` можно прислать свой текст — он станет подписью.

---

## Решение проблем

<details>
<summary><b>Сессия не работает: has no attribute GetStarsStatus</b></summary>

<br>

Установлен официальный `pyrogram` вместо форка.

`🧩 Библиотеки` → `Поставить kurigram` → **перезапустить Cardinal**.

Перезапуск обязателен: модуль `pyrogram` уже в памяти, подменить его на лету нельзя.

</details>

<details>
<summary><b>Мало звёзд, лоты деактивированы</b></summary>

<br>

Баланс упал ниже 15 звёзд. Пополните и включите лоты обратно. Деактивация намеренная — чтобы не набрать заказов, которые нечем выполнить.

</details>

<details>
<summary><b>Подарок не отправился</b></summary>

<br>

Смотрите `storage/logs/tg_gift_sender.log`, строки `НЕ отправлен` и `TRACEBACK` рядом с номером заказа — там полная причина.

Частое: подарок распродан, лимит на конкретный подарок, длинный `FLOOD_WAIT`.

</details>

<details>
<summary><b>Покупатель не отвечает на шаг</b></summary>

<br>

Через 10 минут диалог закроется сам, заказ не потеряется — выдадите вручную.

</details>

<details>
<summary><b>Где взять ID подарка</b></summary>

<br>

Канал [@GiftChangesIDs](https://t.me/GiftChangesIDs) — актуальные ID всех подарков Telegram.

</details>

---

## Требования

- Python 3.9+
- [FunPayCardinal](https://github.com/sidor0912/FunPayCardinal)
- [Kurigram](https://pypi.org/project/Kurigram/) — ставится автоматически

---

## Безопасность

Никогда не выкладывайте эти файлы:

```
storage/plugins/tg_gift_sender.json   api_hash и session string
storage/logs/tg_gift_sender.log       username покупателей
*.session                             сессии Telegram
```

Session string утекла — Telegram → Настройки → Устройства → Завершить все сеансы, затем сгенерируйте новую.

---

## Лицензия

[MIT](https://github.com/noddling/AutoGiftsFunPay/blob/main/LICENSE) — используйте, изменяйте, распространяйте свободно.

Плагин предоставляется как есть, без гарантий. Автоматизация пользовательского аккаунта — серая зона по правилам Telegram, аккаунт может получить ограничения. Ответственность за использование на вас.

---

<div align="center">

**Нашли баг или есть идея?** [Откройте issue](https://github.com/noddling/AutoGiftsFunPay/issues/new)

Разработчик — [@noddling](https://t.me/noddling)

Если плагин пригодился — поставьте ⭐ репозиторию

</div>
