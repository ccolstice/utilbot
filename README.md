# Telegram Utility Bot

**Раздельный запуск на Render** — [перенос Утиляшки и Secretary, переменные и проверка](docs/render-split.md).
По умолчанию действует прежний режим `BOT_ROLE=combined`. В раздельном режиме команды Telegram-аккаунтов и `/agentpoc` принимает Secretary.

Личный Telegram-архив на aiogram 3. Бот принимает текст, ссылки и Telegram-медиа в личном чате, сохраняет копию там же и даёт искать и разбирать сохранённое через одно редактируемое inline-меню.

## Запуск локально

1. Скопируй `.env.example` в `.env`.
2. Укажи `BOT_TOKEN`, свой Telegram ID в `ALLOWED_USER_IDS` и `OWNER_USER_IDS`.
3. Установи Python-зависимости: `pip install -r requirements.txt`.
4. Запусти `python main.py` или `Запустить бота.bat` в Windows.

## Развёртывание на Render

- Используй Web Service с runtime **Docker**; образ собирается из `Dockerfile` в корне проекта.
- Добавь значения из `.env` в Environment. Для безопасного доступа задай `ALLOWED_USER_IDS` и `OWNER_USER_IDS`.
- Мини‑приложение обслуживается тем же Web Service по `/miniapp/` и использует тот же SQLite‑каталог. Render автоматически передаёт публичный HTTPS‑адрес через `RENDER_EXTERNAL_URL`; отдельный сервис, домен или платный план не нужны.
- Для уже созданного Web Service используй Docker runtime и запусти deploy. Сохрани `BOT_TOKEN`, `ALLOWED_USER_IDS`, `OWNER_USER_IDS`, `RENDER_FREE_MODE`, `DATABASE_PATH`, `HOST`.
- `DATABASE_PATH` указывает на SQLite-файл. В бесплатном Web Service файловая система временная: Render стирает SQLite при redeploy, перезапуске и spin-down. UptimeRobot не делает диск постоянным. Для сохранения данных между деплоями нужен платный compute и Persistent Disk, см. инструкцию ниже.
- Для AI-обработки сохранённых материалов задай `CHATGPT_AI_URL=https://tgshoppe.onrender.com/internal/utilbot/process` и `CHATGPT_AI_TOKEN`. В SIWC-сервисе `tgshoppe` задай `UTILBOT_AI_TOKEN` с тем же секретом. Результат сначала показывается как предложение: описание и теги заменяются только после нажатия «Принять замену»; «Оставить как есть» закрывает предложение, «Попробовать ещё» генерирует новое, «Отменить анализ» восстанавливает предыдущее состояние. Для обычных записей краткое описание заменяет прежний текст в карточке. Для пересланных сообщений оригинал, ссылка и автор сохраняются, AI добавляет только короткую пометку.
- Для расшифровки голосовых добавь `GROQ_API_KEY` в Environment UtilBot. В карточке голосового появится кнопка «Расшифровать и добавить теги»: сначала будет показана полная расшифровка и новые теги, и только после подтверждения они применятся. Исходная голосовая запись останется в архиве.
- Бот сохраняет URL скрытых гиперссылок из Telegram entities и показывает ссылку в карточке; архивная Telegram-копия пересланного сообщения сохраняет исходные ссылки и подпись автора.
- Health endpoint: `/health`. UptimeRobot может раз в несколько минут обращаться к нему, чтобы будить бесплатный Web Service.

## Как работает архив

- Отправленный в личный чат материал бот копирует в тот же чат, затем удаляет исходное сообщение. Если сохранить не получилось, исходник остаётся. Команды и временный текстовый ввод (например, название папки, запрос поиска или тег) удаляются после обработки, чтобы в чате оставались архивные копии и интерфейс бота.
- Перед сохранением бот проверяет повтор: для файлов сравнивает Telegram `file_unique_id`, для текста — нормализованный текст или ссылку. При совпадении повторную копию не создаёт и предлагает открыть уже сохранённую запись.
- Telegram хранит сами копии и файлы; SQLite на хостинге хранит индекс, папки, статусы, напоминания и ссылки на сообщения.
- Главное меню и списки редактируют одну закреплённую по `message_id` панель. Для просмотра медиа используется одно заменяемое превью.
- После потери SQLite бот не умеет перечитать историю чата через Bot API. Ответь `/restore` на последнюю резервную копию, чтобы вернуть каталог и связи с файлами.

## Резервные копии

- Автоматический снимок SQLite отправляется владельцу в этот же Telegram-чат; интервал `BACKUP_INTERVAL_HOURS` ограничен 24–48 часами и по умолчанию равен 24 часам.
- Пустая база после перезапуска Render не затирает старую копию: сначала восстанови предыдущую командой `/restore`.
- Для ручного снимка отправь `/backup`. Не удаляй сообщение с файлом бэкапа.
- Для восстановления ответь `/restore` именно на сообщение бота с файлом снимка. Рабочая база будет заменена содержимым выбранного снимка.
- Это защищает каталог на момент последней копии. Записи, сделанные после неё, могут потребовать повторного сохранения, хотя сами сообщения с файлами остаются в чате.

### Постоянное хранение на Render

Бесплатный Web Service не поддерживает Persistent Disk. Для постоянной SQLite-базы:

1. До изменения тарифа отправь `/backup` и дождись файла бэкапа в Telegram.
2. Переведи Web Service на платный compute-план Render.
3. В Render открой **Disks** и добавь диск с mount path `/var/data`.
4. В **Environment** задай `DATABASE_PATH=/var/data/bot.sqlite3`.
5. После деплоя ответь `/restore` на сохранённый файл бэкапа, чтобы перенести текущий архив на новый диск.

Если остаёшься на бесплатном плане, проверь `/status`: автоматический backup должен быть включён и иметь получателя. Перед каждым ручным деплоем сначала отправляй `/backup`, а после него при необходимости делай `/restore`. Это снижает риск потери последних изменений, но не заменяет постоянный диск.

## Меню и функции

- **Входящие**: новые материалы до разбора; можно разобрать их по одному, сразу выбрать папку или удалить запись, после чего откроется следующий материал.
- **Поиск**: поиск по тексту и сохранённым метаданным; кнопку «Поделиться из архива» можно нажать в личном чате, выбрать собеседника и найти материал прямо в его чате.
- Для личного OCR картинок настрой `CHATGPT_OCR_URL` на HTTPS endpoint ChatGPT-бота `/internal/ocr/image` и одинаковый случайный секрет в `CHATGPT_OCR_TOKEN` UtilBot и `UTILBOT_OCR_TOKEN` ChatGPT-бота. Кнопка доступна только владельцу и только для фото или архивных JPEG/PNG/WebP; байты передаются на распознавание отдельным запросом и не добавляются в историю чата.
- **На потом**: отдельный список отложенных материалов.
- **Избранное**: быстрые закладки.
- **Папки**: создать папку кнопкой и разложить материалы.
- **Напоминания**: напомнить о материале позже. При повторе бот удаляет предыдущее уведомление и оставляет в чате только последнее; при завершении, удалении или переносе удаляет и его. Уведомления, отправленные до включения этого учёта, автоматически удалить не получится.
- **Случайная находка**: открыть случайный материал из архива.
- **Ещё**: список всех файлов, RSS-ленты и помощь.
- **Мини‑приложение**: визуальный архив с поиском и фильтрами; можно открыть материал, посмотреть фото и контекст, выбрать несколько записей и разом переместить их, изменить тег или статус, добавить/убрать избранное либо удалить с подтверждением.
- Карточка показывает основные действия: статус, избранное и «Ещё действия». В дополнительных действиях доступны тег, напоминание, контекст и inline-поделиться.
- Удаление материала удаляет запись каталога, её контекст и по возможности архивную копию в Telegram. Telegram ограничивает удаление сообщений по времени; если старую копию удалить нельзя, она может остаться в чате.
- У сохранённой копии фото/файла кнопки «Переместить» и «Добавить тег» доступны сразу, без открытия карточки.
- Кнопка «Добавить контекст» сохраняет короткую заметку ответом на архивную копию в чате; контекст отображается в карточке и участвует в поиске.
- RSS/Atom-ленты проверяются примерно раз в 15 минут; публикацию можно сохранить вручную.
- Inline-поиск настраивается в `@BotFather` командой `/setinline`. В меню архива кнопка «Поделиться из архива» сама открывает выбор собеседника, а в карточке материала кнопка «Отправить в другой чат» сразу предлагает именно этот материал. После выбора результата Telegram отправляет его в открытый чат.
- Кнопка «🗃 Открыть архив» появляется в меню, когда задан HTTPS `MINI_APP_URL` или Render установил `RENDER_EXTERNAL_URL`. Открывать приложение нужно из Telegram: API проверяет подпись `initData` и allow-list пользователя.
- UptimeRobot продолжает обращаться к `/health`; этот же web-сервис отдаёт мини‑приложение и API. На бесплатном Render первый запрос после простоя может ждать пробуждения сервиса.

## Команды

- `/start` — открыть меню.
- `/help` — подсказка.
- `/status` — состояние бота, каталога и бэкапа.
- `/backup` — сделать снимок сейчас.
- `/restore` — восстановить базу в ответ на сообщение с бэкапом.

## Ограничения

- Доступ ограничивается Telegram ID из `ALLOWED_USER_IDS`/`OWNER_USER_IDS`.
- Telegram-копии — источник файлов; SQLite — индекс. Bot API не позволяет боту автоматически пересканировать старую историю чата.
- Резервирование раз в сутки оставляет окно, в котором новый индекс может потеряться при аварии. Сразу после важной большой загрузки можно вручную вызвать `/backup`.

## Если `/start` молчит

- Проверь логи Render: если команда пришла от пользователя вне allow-list, бот теперь пишет предупреждение про `ALLOWED_USER_IDS` и `OWNER_USER_IDS`; если polling стартовал, будет строка `Starting Telegram polling`.
- Если команда вообще не появляется в логах, проверь, что Web Service запущен и что не запущена вторая копия бота с тем же токеном. Telegram допускает только один активный long-polling процесс на токен.
- При старте приложение удаляет настроенный webhook, сохраняя очередь обновлений, потому что этот проект работает через long polling.

## Turso Cloud

Turso can be used as the active database with `DATABASE_BACKEND=turso`. Set `TURSO_DATABASE_URL` and `TURSO_AUTH_TOKEN` in the environment. Use `scripts/import_sqlite_to_turso.py` to import an existing SQLite snapshot into a new, empty test database; the source snapshot is left unchanged. The importer refuses to overwrite a non-empty database unless `--replace-existing` is explicitly supplied.

## Telegram Secretary bot

The optional secretary bot runs beside UtilBot in this same Render service. In Render → `gembabot` → Environment, add `SECRETARY_BOT_TOKEN` with the token from BotFather for the new bot, and `SECRETARY_OWNER_USER_ID` with your numeric Telegram user ID (the same ID used in `OWNER_USER_IDS`). Keep the existing `BOT_TOKEN` unchanged. The secretary's recent-chat list and timed actions use the currently configured database, including Turso when `DATABASE_BACKEND=turso`.

The owner-only Secretary Mini App is served at `/secretary/` by this same Render service; it is separate from UtilBot's `/miniapp/`. It manages Business-chat modes, group monitoring/archive/analysis/memory, reaction pools and frequency, linked-account assignments, global agent controls, and manual agent tasks. The Secretary bot adds a “Панель управления” Web App button to its private `/start` keyboard and configures the chat menu button; its Telegram account menu is also available directly under Secretary Agent. Render's `RENDER_EXTERNAL_URL` supplies the default HTTPS address; set `SECRETARY_MINI_APP_URL` only when using a custom domain. The panel authenticates Telegram `initData` against the Secretary bot token and only permits `SECRETARY_OWNER_USER_ID`.

## Personal Telegram account and Secretary Agent (owner only)

This owner-only agent runs inside the existing Render service; it does not add another bot or service. The Telegram session is encrypted with AES-256-GCM before it is stored in the configured Turso database. Keep the encryption key only in Render Environment and a private owner-controlled backup. After the code is deployed, set these Render Environment values:

- `TELETHON_READONLY_POC_ENABLED=1`
- `TELETHON_API_ID` and `TELETHON_API_HASH` from your Telegram API application at [my.telegram.org](https://my.telegram.org)
- `AGENT_SESSION_ENCRYPTION_KEY` as URL-safe base64 for 32 random bytes
- `DATABASE_BACKEND=turso`, plus `TURSO_DATABASE_URL` and `TURSO_AUTH_TOKEN`
- `AGENT_ENABLED=1` to enable the agent, manual tasks, and separately opted-in group automation
- The internal request budget is off by default and can be toggled in the Secretary Agent menu. When enabled, it allows up to 5 requests per hour and 30 per day (20 automatic, 10 manual).
- `CHATGPT_AGENT_URL` and `CHATGPT_AGENT_TOKEN` for the existing C.C.earch SIWC endpoint
- `AGENT_ALLOW_REPLIES=1` and/or `AGENT_ALLOW_REACTIONS=1` only if you want to permit the matching per-group automation controls
- `SECRETARY_OWNER_USER_ID` must equal your numeric Telegram user ID, and that ID must also be in `OWNER_USER_IDS`

Generate a key once with Python using `python -c "import secrets; print(secrets.token_urlsafe(32))"`. Keep a private backup: changing or losing this key makes the stored session unreadable; the bot will not delete it automatically.

In a private chat with UtilBot, send `/telethonpoc`. Scan the temporary QR code using the official Telegram app on a device where your account is already signed in. If Telegram requests the account's two-step-verification password, the bot asks for it in that private chat, deletes the incoming password message before using it, and does not persist or log the password. The password still passes through Telegram; send `/cancel` if you do not want to enter it there. The owner can then choose a group, inspect its latest ten messages, and wait for one new message (up to two minutes). The owner can save groups to the agent's selection list; this does not start monitoring. Archiving, analysis, and replies use the selected-group controls. Automatic reactions are configured separately in Secretary → Agent → Reactions and observe new events across the connected Telegram account; `/telethonpocstop` disconnects the client and turns monitoring off while retaining the encrypted session in Turso.

After selecting groups, open the existing Secretary bot and use `/agent` → `Новая задача`, then send a normal text question. `/agentask <question>` also works in the Secretary bot's private chat. Tasks are stored in a bounded durable queue and retried only for transient network/server failures; `/agent` → `Задачи` shows recent work, lets the owner cancel active work, and retry failed work; task text and small control metadata are stored in Turso, not group history. SIWC tools can read selected-group history in pages of up to 100 messages across a 1–30 day window, continue older pages with message-ID cursors, search Telegram's group index, inspect a message plus its parent/direct replies, search archived source copies in the private Telegram archive, and search durable notes and digests. A manual query has at most four tool rounds (five SIWC HTTP requests) and eight function calls; sources carry original Telegram IDs and links when Telegram exposes a linkable group ID. In `/agent` → `Выбранные группы`, monitoring can be enabled separately; it records message IDs, dates, sender IDs, and media type for new messages and recovers missed updates in pages of up to 500 messages per group until it reaches the latest cursor. The inbox trims completed rows toward 5,000 and does not store group text; queued, uncertain, and pending digest work is retained for recovery, so the count can temporarily exceed that target. The owner can explicitly load history from a selected group using 24 hours, 7 days, 30 days, or a custom 1–30 day period and a limit of 100, 500, 1,000, or 3,000 messages. This is a queued, sequential archive copy; it does not start AI analysis, and its cursor and counts are persisted so a retry resumes after the last handled message. In that same group menu, the owner can switch each selected group's archive mode between off, important-only, and all new messages; both enabled modes require a configured private archive and the per-group monitor toggle. Important-only mode classifies batches of up to 30 messages as IGNORE/SAVE/DIGEST/HIGH using SIWC. A shared local request budget permits at most 30 SIWC HTTP requests per UTC day (20 automatic, 10 reserved for manual) and five per hour; this is an internal guard, not a report of OpenAI's remaining plan limits. Budget-exhausted automatic analyses are deferred until the next UTC day while Telegram monitoring continues. No more than five grouped HIGH notices are sent per group per day. SAVE, DIGEST, and HIGH messages are copied with source group/message metadata and a unique reconciliation marker. After an interrupted send, the worker searches that marker before deciding whether the copy succeeded; an ambiguous result is parked for review instead of blindly resent. Telegram media is copied sequentially only when its declared size is at most 15 MB, with temporary files removed afterward. Protected content is skipped; oversized or unknown-size media is represented by its text/source metadata only. HIGH notices go only to the owner's personal Secretary bot chat. DIGEST messages are archived individually; a daily UTC group digest can be enabled from `/agent` → `Автосводки` (off by default); it uses up to 30 classified messages and is stored as a group-memory revision. `/agent` → `Архив` lets the owner select a private group and sends one clearly labeled verification message. `/agentremember <group|user|topic|general> <key> | <note>` saves an owner-written durable note in Telegram and indexes its message pointer in Turso. `/agentinterests <topics>` saves up to 800 characters of owner-selected interests used as a light classification preference. For example: `/agentremember general default | Проект запускается в одном сервисе UtilBot.` Memory search returns indexed owner-written notes, automatic group/topic revisions, and archived group digests. Automatic memory updates can be enabled per group and store at most one compact revision per day in the Telegram archive with source message IDs; automatic user profiles are not created. Auto-analysis, memory updates, replies, and both reaction modes are off by default. Per-group analysis, memory, and reply modes require group monitoring; the reply mode also requires its global Render flag. Automatic replies are capped at five per group per UTC day with a ten-minute cooldown. `/telethonpocstop` disconnects and turns monitoring off for every group while retaining the encrypted session. QR images are sent only in the owner's private UtilBot chat and deleted after successful login or timeout.
Automatic replies are opt-in per selected group and require Telegram monitoring. `AGENT_ALLOW_REPLIES` and `AGENT_ALLOW_REACTIONS` are global Render safety switches and default to `0`. The `/agent` → `Реакции` screen has two independent options: randomly apply one of `🥰`, `😍`, `😘`, `💖`, `💕`, `🫶`, `✨` to the owner's new messages, or apply one of the existing four reactions `💩`, `💊`, `💀`, `🤮` only to a chosen user. Reaction events are observed across chats available to the connected Telegram account; the selected person is chosen from participants recently seen in monitored chats. The configured private archive is excluded. Historical messages and messages from other people are not queued for these features. The owner-confirmed manual reply/reaction flow remains available separately. Telegram sends with uncertain outcomes are never retried automatically.

When important-only classification is enabled, message updates are debounced for 15 seconds and analyzed in batches of at most 30; the existing SIWC client serializes all manual and automatic HTTP requests. At most one group digest is generated per UTC day from up to 30 messages classified as `DIGEST`, stored in the Telegram archive, and indexed as group memory. Digest IDs and interrupted sends have a durable reconciliation record. The Secretary menu includes a global emergency stop that pauses group monitoring, automatic analysis, and agent commands without stopping the existing bots. It defaults to off.

After deployment, start a private chat with the new bot and press Start. In Telegram's Chat Automation/Business settings, connect this bot and select the private chats it may manage; grant reply/edit and delete permissions. A private chat appears in `/chats` after the secretary receives a message from it.

For groups, leave `Allow Groups` enabled in BotFather, add the bot to the selected group, and promote it to admin with the permission to delete messages. Group commands are deleted and replaced by a message sent from the bot because Telegram does not let bots edit another user's messages. An admin bot receives group messages even while privacy mode remains enabled; the handler only runs dot commands sent by `SECRETARY_OWNER_USER_ID` and only deletes other users' messages while `.mute` is active. A group appears in `/chats` after the bot receives a group message. In a connected private chat or group, send `.mute`, `.typing 30min`, `.type текст`, `.del 100 текст`, `.spam 5 текст`, `.hack`, `.flip текст`, or `.tiny текст` directly. The command may remain visible briefly until Telegram processes its deletion. In the secretary bot's private chat, use `/chats` to choose a target and then send the same dot command as a fallback.

In a connected private chat, `.быдло`, `.троль`, `.офис`, and `.решала` enable automatic AI replies to the other person's new messages in that chat; `.все` turns the AI mode off there. The `.решала` mode responds seriously and tries to help solve the other person's question. The mode command is deleted from the conversation. AI replies use the existing `CHATGPT_AI_URL` / `CHATGPT_AI_TOKEN` connection to SIWC, so the SIWC service must also support the secretary response mode and the ChatGPT account must be connected. These modes are for private Business chats, not groups.

`.tiny` renders Latin text with small-cap characters and transliterates Russian Cyrillic to Latin small caps so Russian input changes visibly too.

The secretary uses a separate BotFather token and Telegram polling loop inside the existing UtilBot process. Its optional AI reply modes send a short chat context to the SIWC service; the bot answers only when one of the modes is enabled in that private chat.

### SIWC Function Calling proof of concept

The isolated `src/services/agent/agent_client.py` client talks to C.C.earch's owner-only `/internal/agent/respond` endpoint. It does not replace `ChatGptAiService` or change current Secretary behavior. Configure `CHATGPT_AGENT_URL` and `CHATGPT_AGENT_TOKEN` in this existing Render service only after the matching `UTILBOT_AGENT_TOKEN` exists in C.C.earch. For the Render-only live PoC, also set `SECRETARY_AGENT_POC_ENABLED=1`, wait for the deploy, then send `/agentpoc` to the existing UtilBot in a private chat as `SECRETARY_OWNER_USER_ID`. The command is owner-only, feature-flagged off by default, and exercises a harmless `agent_test_echo` through the full model → UtilBot function → model round trip. Disable the flag after the test. Do not run the standalone script locally for this workflow.

`/agent` → `Данные и Telegram-сессия` lets the owner remove an individual selected group's archived copies and memory, revoke the Telethon session while keeping archive and memory, or confirm a full cleanup. Telegram deletion targets only message IDs recorded as private archive copies; source group messages are never passed to the deletion call. Full cleanup turns the emergency stop on and removes the encrypted session from Turso. Telegram-reported session revocation is shown separately from local session removal.
