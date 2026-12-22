import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { execFileSync } from 'node:child_process';

const ROOT = process.cwd();

test('mac_cloud_runner.py exists, compiles, and supports --help', () => {
  const runnerPath = path.join(ROOT, 'scripts', 'mac_cloud_runner.py');
  assert.ok(fs.existsSync(runnerPath), 'scripts/mac_cloud_runner.py must exist');

  execFileSync('python3', ['-m', 'py_compile', runnerPath], { stdio: 'pipe' });
  const helpOut = execFileSync('python3', [runnerPath, '--help'], { encoding: 'utf8' });
  assert.match(helpOut, /--target/);
  assert.match(helpOut, /--worker-url/);
  assert.match(helpOut, /--webhook-secret/);
  assert.match(helpOut, /--repo/);
});

test('mac_cloud_runner.py uses TemporaryDirectory and cleanup_repo_artifacts', () => {
  const src = fs.readFileSync(path.join(ROOT, 'scripts', 'mac_cloud_runner.py'), 'utf8');
  assert.match(src, /tempfile\.TemporaryDirectory/);
  assert.match(src, /cleanup_repo_artifacts/);
  assert.match(src, /--continue-on-error/);
  assert.match(src, /\/api\/webhook\/report/);
});
