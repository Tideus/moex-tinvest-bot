# Локальный MOEX MCP: фиксированный runtime

Это инструмент аналитика Codex, **не исполнитель бота на vivek**.
В T-Invest бот обращается непосредственно по REST; удалённый официальный
T-Invest MCP не имеет локального npm/Python-пакета для обновления.

Node.js 24.x. Установка из этого каталога:

```text
npm ci --ignore-scripts
npm rebuild sqlite3 --foreground-scripts
npm audit
node smoke.mjs
node probe-public.mjs 2026-12-03
```

Сначала отключены lifecycle-скрипты всех пакетов; затем отдельно устанавливается
нативный SQLite binding. package-lock.json фиксирует версии и integrity.
Upstream @ru-financial-tools/moex-mcp остаётся 1.0.1: более новой версии нет.
Overrides SDK/axios/debug/sqlite3/zod/tar проверены stdio smoke-тестом,
включая tools/list, аргументы, ответ и SQLite-кэш. Это проверенная конфигурация
зависимостей, не официальный новый релиз upstream.

В конфигурации Codex: command — абсолютный путь к node, args — абсолютный путь
к node_modules/@ru-financial-tools/moex-mcp/dist/cli.js этого runtime.
Используются **MOEX_ISS_BASE_URL** и **MOEX_CACHE_DISABLED=1**.
NODE_EXTRA_CA_CERTS указывает на уже проверенный публичный сертификат
deploy/ubuntu/certificates/russian_trusted_root_ca.crt; проверка TLS включена.
Старые MOEX_BASE_URL/MOEX_CACHE_ENABLED upstream не читает.
При необходимости кэша вместо DISABLED задайте MOEX_CACHE_PATH в writable-каталог.
Не передавайте брокерские токены этому публичному MCP.

После изменения конфигурации нужно переподключить MCP/перезапустить Codex.
Старый npx runtime не удалён: для отката можно вернуть прежние command/args.
Обновление бота на сервере не устанавливает Node.js или этот MCP.
