// Конфиг PM2.
//
// Расширение .cjs — НЕ косметика (FIX 2026-11-24). Пока файл назывался
// ecosystem.config.js, его модуль определялся по package.json рядом: на проде
// в каталоге приложения лежит package.json с "type": "module" (остаток от
// сборки фронта vite), и pm2 грузил конфиг как ES-модуль — падало
// «module is not defined in ES module scope», и `pm2 start ecosystem.config.js`
// не поднимал приложение. Восстановление CRM после падения не работало.
//
// .cjs — это CommonJS по определению, независимо от package.json рядом.
// CommonJS-синтаксис (module.exports) оставлен: переписывать конфиг в ESM
// нельзя — тогда он, наоборот, сломался бы там, где package.json нет.
//
// Запуск: pm2 start ecosystem.config.cjs (так его зовёт watchdog).
module.exports = {
  apps: [{
    name: "crm",
    script: "server.py",
    interpreter: "/var/www/h212005/data/www/cmr-svetvdome.online/.venv/bin/python",
    cwd: "/var/www/h212005/data/www/cmr-svetvdome.online",
    max_restarts: 10,
    restart_delay: 3000,
    max_memory_restart: "512M",
    env: {
      PORT: "20008",
      PYTHONUNBUFFERED: "1"
    },
    autorestart: true,
    watch: false,
    wait_ready: false,
    listen_timeout: 30000
  }]
};
