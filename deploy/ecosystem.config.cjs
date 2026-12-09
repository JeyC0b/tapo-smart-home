// pm2 alternative to deploy/tapo.service:
//   pm2 start deploy/ecosystem.config.cjs && pm2 save
//
// The scheduler (polling, rules, timers) runs inside this process: keep exactly one
// instance, and stop the old Node.js app ("tapo-heating-dev") before starting this one.
module.exports = {
  apps: [
    {
      name: 'tapo',
      cwd: '/data/tapo/app',
      script: '.venv/bin/python',
      args: '-m tapo serve',
      interpreter: 'none',
      instances: 1,
      exec_mode: 'fork',
      autorestart: true,
      watch: false,
      restart_delay: 5000,
      kill_timeout: 20000,
      env: {
        PYTHONUNBUFFERED: '1',
      },
    },
  ],
};
