const fs = require('node:fs');
const path = require('node:path');
const { parseEnv } = require('node:util');
const { loadEnvConfig } = require('@next/env');

const workerRoot = path.resolve(__dirname, '..');
const envPath = path.join(workerRoot, '.env');
const local = fs.existsSync(envPath) ? parseEnv(fs.readFileSync(envPath, 'utf8').replace(/^\uFEFF/, '')) : {};
const websiteRoot = path.resolve(workerRoot, process.env.WEBSITE_DIR || local.WEBSITE_DIR || '../sdd-performance-project');

for (const name of [
  'NEXT_PUBLIC_SUPABASE_URL', 'SUPABASE_SERVICE_ROLE_KEY', 'SUPABASE_ARCHIVE_URL', 'SUPABASE_ARCHIVE_KEY',
  'GOOGLE_SERVICE_ACCOUNT_EMAIL', 'GOOGLE_SERVICE_ACCOUNT_PRIVATE_KEY', 'WH_SUPABASE_ARCHIVE_ENABLED',
  'LOST_SPX_WORKER_ROOT', 'LOST_SPX_PYTHON',
]) {
  if (process.env[name] === undefined && local[name]) process.env[name] = local[name];
}
loadEnvConfig(websiteRoot, true);

module.exports = { workerRoot, websiteRoot };
