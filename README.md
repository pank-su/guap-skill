# GUAP Skills

Skills для работы с личным кабинетом ГУАП и подготовки учебных работ в Hermes,
Claude Code, Codex CLI и OpenCode.

![guap-skill](banner.jpg)

## Возможности

- Задания, дедлайны, материалы и статусы отчётов.
- Предметы, преподаватели, оценки, расписание и объявления.
- Подготовка лабораторных и курсовых: от методички до отчёта и презентации.
- Шаблон отчёта с защищённым титульником ГУАП.

## Установка

```bash
npx skills add pank-su/guap-skill --copy
```

Выбери нужные skills:

- **guap-pro** — личный кабинет, задания и материалы.
- **labflow-guap** — преподаватели, требования к работам и защите, генератор шаблона ГУАП.
- **guap-coursework-artifacts** — оформление курсовых, диаграмм и презентаций.

Для подготовки учебных работ также установи [Labflow](https://github.com/pank-su/labflow):

```bash
npx skills add pank-su/labflow --copy
```

Для глобальной установки добавь `--global`.

## Личный кабинет

```bash
python3 skills/guap-pro/scripts/guap.py pro check
python3 skills/guap-pro/scripts/guap.py pro tasks --format json
```

В Telegram вход выполняется через временную HTTPS-ссылку после твоего разрешения.
Пароль вводится на странице входа, а не в чате; галочка «Запомнить меня» сохраняется
как явный выбор пользователя. Отправка отчётов и другие изменения требуют отдельного
подтверждения.

### MCP и Алиса AI

[Запуск MCP и добавление личного плагина](integrations/alice/README.md).
Сервер показывает задания, дедлайны и расписание, только на чтение. По умолчанию
он работает на вымышленных данных без доступа к кабинету.

### Тихое продление сессии

Linux/macOS: после отдельного разрешения можно включить восстановление ЛК через
существующую SSO-сессию и редкое фоновое продление **без хранения пароля**.
Cookies сохраняются с исходными доменами, путями и сроками действия в приватном
`cookies.json`; `cookie.txt` остаётся совместимым экспортом только для ЛК.

```bash
python3 skills/guap-pro/scripts/guap.py pro renew
python3 skills/guap-pro/scripts/guap.py pro renew --background
```

Нужен отдельный приватный `renewal-permit.json` с точным scope
`["silent_sso", "background_sso"]`; разрешения на чтение заданий недостаточно.
Фоновый entrypoint `renew_background.py` работает без LLM, молчит при успехе и
повторяющихся ошибках и не обращается к ГУАПу ночью. Если сервер требует пароль,
2FA, CAPTCHA или согласие, продление останавливается и нужен новый разрешённый вход.
Это не обход максимального срока сессии на сервере.

[Scope, отзыв разрешения и безопасная настройка](skills/guap-pro/SKILL.md#silent-session-renewal).

## Шаблон лабораторной

Для сборки PDF нужен [Typst](https://typst.app/).

```bash
python3 skills/labflow-guap/scripts/guap_template.py init ./my-lab
python3 skills/labflow-guap/scripts/guap_template.py title ./my-lab --data ./title-data.json
python3 skills/labflow-guap/scripts/guap_template.py check ./my-lab
python3 skills/labflow-guap/scripts/guap_template.py build ./my-lab
```

Редактируй текст отчёта в `my-lab/index.typ`. Реквизиты титульника задаются командой
`title` через JSON. Ручные изменения защищённых файлов блокируют сборку.
Готовый отчёт появится в `my-lab/report.pdf`.

[Поля JSON и правила работы с шаблоном](skills/labflow-guap/references/protected-template.md).

## Профили работ

`labflow-guap` компилирует отдельные контракты для физлабы, краткой расчётной,
курсового проекта и конспекта. Текущая методичка и явно принятые пользовательские
поправки имеют приоритет над defaults; конфликты остаются видимыми.

```bash
python3 skills/labflow-guap/scripts/work_profiles.py list
python3 skills/labflow-guap/scripts/work_profiles.py compile --profile physics --output-dir ./my-lab/context/profile
```

[Правила применения, атрибуция и интеграция с Labflow](skills/labflow-guap/references/work-profiles.md).
Профили не изменяют защищённый шаблон, авторизацию или фоновые задания.

## Разработка

```bash
uv run --python 3.11 --with pymupdf --with-requirements integrations/alice/requirements.lock python -m unittest discover -s tests -v
```

Проверки сборки PDF используют Typst, PyMuPDF и `pdftotext` из Poppler.

## Лицензия

MIT
