# Монитор графика отключений ДТЭК → Telegram

Каждые 10 минут GitHub Actions запрашивает у Yasno график ДТЕК Дніпровські електромережі
для очереди, указанной в `.github/workflows/dtek.yml` (`DTEK_GROUP`), и присылает
сообщение в Telegram, когда график на сегодня/завтра меняется или публикуется новый.

Сам сайт ДТЭК с 29.12.2026 не пускает серверы GitHub, поэтому данные берутся из открытого API
приложения Yasno. Он неофициальный: если его изменят, бот сообщит об ошибке в Telegram.

Адрес нигде не используется — только номер очереди. Токен бота и chat_id хранятся
в зашифрованных секретах репозитория и в логах заменяются на `***`.
Последний увиденный график сохраняется в `state/ci-state.json`.

## Установка

### 1. Telegram-бот
1. В Telegram: **@BotFather** → `/newbot` → скопируйте токен.
2. Напишите своему боту `/start`.
3. Откройте в браузере `https://api.telegram.org/bot<ТОКЕН>/getUpdates` (вместо `<ТОКЕН>` — ваш токен)
   и найдите `"chat":{"id":123456789` — это ваш chat_id.

### 2. Репозиторий
1. Зарегистрируйтесь на https://github.com.
2. **New repository** → имя любое нейтральное (не адрес!) → **Public** → **Create repository**.
3. На странице репозитория нажмите **uploading an existing file** и перетащите **всё содержимое**
   этой папки, включая папку `.github`. Нажмите **Commit changes**.
4. Проверьте, что в репозитории есть файл `.github/workflows/dtek.yml`. Если папка `.github`
   не загрузилась: **Add file → Create new file**, в имя впишите `.github/workflows/dtek.yml`,
   вставьте содержимое файла и сохраните.

### 3. Секреты
**Settings → Secrets and variables → Actions → New repository secret**, создайте два:

| Name | Secret |
|---|---|
| `TG_BOT_TOKEN` | токен бота |
| `TG_CHAT_ID` | chat_id (несколько — через запятую) |

### 4. Первый запуск
**Actions** → (если попросит — включите workflows) → **DTEK monitor** → **Run workflow**.
Через минуту в Telegram придёт «Мониторинг графика запущен» с текущим графиком.
Дальше проверки идут сами каждые 10 минут, сообщения — только при изменениях.

Если сообщение не пришло — откройте запуск в **Actions** и посмотрите лог шага *Check schedule*.

## Точное время (по желанию)

Расписание GitHub иногда опаздывает на 5–15 минут. Чтобы запуски были ровно раз в 10 минут:

1. GitHub → аватар → **Settings → Developer settings → Personal access tokens → Fine-grained tokens →
   Generate new token**: доступ только к этому репозиторию, право **Actions: Read and write**.
2. На https://cron-job.org создайте задание:
   - URL: `https://api.github.com/repos/<логин>/<репозиторий>/actions/workflows/dtek.yml/dispatches`
   - расписание: каждые 10 минут
   - метод **POST**, тело: `{"ref":"main"}`
   - заголовки: `Authorization: Bearer <токен>`, `Accept: application/vnd.github+json`
3. В `.github/workflows/dtek.yml` замените строку `cron` на `"7 * * * *"` — это запасной запуск раз в час.

## Настройки

В `.github/workflows/dtek.yml`, блок `env` шага *Check schedule*:
- `DTEK_GROUP` — очередь, например `"8.1"`;
- остальное менять не нужно.

Остановить мониторинг: **Actions → DTEK monitor → ⋯ → Disable workflow**.
