const path = require('node:path');
const os = require('node:os');
const { spawnSync } = require('node:child_process');

if (!['darwin', 'win32'].includes(process.platform)) {
  throw new Error(`Desktop runtime builds require macOS or Windows (current: ${os.platform()})`);
}
const root = path.resolve(__dirname, '..');
const result = spawnSync('uv', [
  'run', '--project', 'backend', '--locked', '--no-dev', '--python', '3.12',
  '--with-requirements', 'desktop/runtime-requirements.txt',
  'pyinstaller', '--noconfirm', '--clean', '--distpath', 'desktop/runtime',
  '--workpath', 'desktop/build/pyinstaller', 'desktop/backend.spec',
], {
  cwd: root,
  stdio: 'inherit',
  env: { ...process.env, PYINSTALLER_CONFIG_DIR: path.join(__dirname, 'build', 'cache') },
});
if (result.error) throw result.error;
process.exitCode = result.status ?? 1;
