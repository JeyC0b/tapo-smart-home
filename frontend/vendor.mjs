// Copies the browser build of Alpine.js into tapo/static/vendor (no CDN at runtime).
import { copyFileSync, mkdirSync } from 'node:fs';
import { createRequire } from 'node:module';
import path from 'node:path';

const require = createRequire(import.meta.url);
const src = require.resolve('alpinejs/dist/cdn.min.js');
const dest = path.resolve(import.meta.dirname, '../tapo/static/vendor/alpine.min.js');
mkdirSync(path.dirname(dest), { recursive: true });
copyFileSync(src, dest);
console.log(`vendored ${path.relative(process.cwd(), src)} → ${path.relative(process.cwd(), dest)}`);
