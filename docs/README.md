# Документация проекта

## С чего начать

| Вопрос | Файл |
|--------|------|
| Что сейчас работает, а что нет | [`STATUS.md`](STATUS.md) |
| Что было сделано 08.08.2026 | [`RESULT-2026-08-08.md`](RESULT-2026-08-08.md) |
| Как загрузить счёт из 1С и завести сделку | [`INVOICE-IMPORT.md`](INVOICE-IMPORT.md) |
| Как запустить локально | [`deployment/QUICK_START.txt`](deployment/QUICK_START.txt) |
| Как развернуть на сервере | [`deployment/DEPLOYMENT.md`](deployment/DEPLOYMENT.md) |

## Структура

```
docs/
├── README.md                  ← этот файл
├── RESULT-2026-08-08.md       ← отчёт о работах
├── deployment/                ← как деплоить и обслуживать
│   ├── QUICK_START.txt
│   ├── DEPLOYMENT.md
│   ├── DEPLOYMENT_SECURITY.md
│   └── README_DEPLOYMENT.md
├── phases/                    ← планы этапов (см. предупреждение ниже)
│   ├── PHASES_COMPLETE_MAP.md
│   ├── PHASE1_COMPLETION.md
│   ├── PHASE2_IDOR_AUDIT.md
│   └── COMPLETION_SUMMARY.md
├── audits/                    ← аудиты и отчёты по проекту
│   ├── SECURITY.md
│   ├── PROJECT_REPORT.md
│   └── INDEX.md
└── prompts/                   ← контекст для ИИ-ассистентов
    └── project-context.md → симлинк на server_snapshot/PROMPT.md
```

В корне проекта остаётся только `README.md`; статус и дневники живут здесь, в `docs/`.

## Предупреждение по `phases/`

Документы в этой папке написаны до фактической проверки и местами расходятся
с действительностью. Приоритет всегда у [`STATUS.md`](STATUS.md).

Конкретно:

- **Phase 1 «завершена»** — на момент написания приложение через порт 80 не
  работало вообще. Реально закрыта 08.08.2026, см. `RESULT-2026-08-08.md`.
- **Phase 2, патч IDOR** — применять нельзя. Проверка
  `if card.tenant_id != current_user.tenant_id` при `tenant_id = NULL` у всех
  497 карточек даёт 403 на каждой. Изоляция арендаторов здесь реализована
  отдельными файлами БД, а не колонкой `tenant_id`.
- **Phase 3, очистка git от `.secret_key`** — не требуется, файла в истории
  никогда не было (`git log --all -- '*.secret_key'` → 0 коммитов).
- **Метрики** в этих файлах устарели: образы 320/93 MB (не 150/50), база
  1.7 MB (не 1.7 GB).

## Промпты

`prompts/project-context.md` — **симлинк** на `server_snapshot/PROMPT.md`,
контекст проекта для ИИ-ассистентов.

Оригинал остаётся рядом с кодом — он уходит на сервер вместе с бэкендом.
Симлинк вместо копии выбран сознательно: две копии неизбежно разошлись бы.
Правьте любой из путей — это один и тот же файл.
