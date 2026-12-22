import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { execFileSync } from 'node:child_process';
import path from 'node:path';

test('NullForge (rvb) integration: all required engine scripts, modules, and jars exist', () => {
  const required = [
    'scripts/build.sh',
    'scripts/utils.sh',
    'scripts/morpheflow_to_rvb.py',
    'scripts/apkmirror_search.py',
    'scripts/cf_get.py',
    'scripts/uptodown.py',
    '.github/scripts/generate_release_notes.py',
    '.github/scripts/patchers.py',
    '.github/scripts/patchers.sh',
    '.github/scripts/content_hash.py',
    '.github/scripts/channels.py',
    '.github/scripts/naming.py',
    'module/customize.sh',
    'bin/paccer.jar',
    'bin/apksigner.jar',
    'bin/dexlib2.jar',
  ];
  for (const rel of required) {
    assert.ok(fs.existsSync(rel), `Missing required rvb asset: ${rel}`);
  }
});

test('morpheflow_to_rvb.py: converts MorpheFlow config.yaml (including MorpheApp official apps & Chrome) to rvb JSON', () => {
  const outPath = '/tmp/morpheflow_rvb_unit_test.json';
  execFileSync('python3', [
    'scripts/morpheflow_to_rvb.py',
    '--config', 'defaults/config.yaml',
    '--sources', 'defaults/app_sources.yaml',
    '--out', outPath,
  ], { encoding: 'utf8' });

  const parsed = JSON.parse(fs.readFileSync(outPath, 'utf8'));
  assert.equal(parsed['patches-source'], 'MorpheApp/morphe-patches');
  assert.equal(parsed['cli-source'], 'MorpheApp/morphe-desktop');
  assert.equal(parsed['YouTube']?.['pkg-name'], 'com.google.android.youtube');
  assert.equal(parsed['YouTube-Music']?.['pkg-name'], 'com.google.android.apps.youtube.music');
  assert.equal(parsed['Reddit']?.['pkg-name'], 'com.reddit.frontpage');
  assert.equal(parsed['Chrome']?.['pkg-name'], 'com.android.chrome');
  fs.unlinkSync(outPath);
});

test('morpheflow_to_rvb.py: single-package filter isolates target_package cleanly', () => {
  const outPath = '/tmp/morpheflow_rvb_single_test.json';
  execFileSync('python3', [
    'scripts/morpheflow_to_rvb.py',
    '--config', 'defaults/config.yaml',
    '--target', 'com.android.chrome',
    '--out', outPath,
  ], { encoding: 'utf8' });

  const parsed = JSON.parse(fs.readFileSync(outPath, 'utf8'));
  const tables = Object.entries(parsed).filter(([, v]) => v && typeof v === 'object');
  assert.equal(tables.length, 1);
  assert.equal(tables[0][1]['pkg-name'], 'com.android.chrome');
  fs.unlinkSync(outPath);
});

test('morpheflow-cloud-builder.yaml: configures cf_solver, rvb signing identity, build.sh, release publish, and webhook report', () => {
  const wf = fs.readFileSync(path.resolve('.github/workflows/morpheflow-cloud-builder.yaml'), 'utf8');
  assert.ok(wf.includes('cloudflarebypassforscraping:latest'), 'Must include cf_solver service');
  assert.ok(wf.includes('RVB_KEYSTORE='), 'Must export RVB_KEYSTORE');
  assert.ok(wf.includes('RVB_KEYSTORE_P12='), 'Must export RVB_KEYSTORE_P12');
  assert.ok(wf.includes('scripts/morpheflow_to_rvb.py'), 'Must convert config via morpheflow_to_rvb.py');
  assert.ok(wf.includes('bash scripts/build.sh temp/morpheflow_build.json'), 'Must run rvb scripts/build.sh');
  assert.ok(wf.includes('scripts/normalize_rvb_outputs.py'), 'Must normalize build.json outputs');
  assert.ok(wf.includes('/api/webhook/report'), 'Must report builds back to Cloudflare Worker');
});

test('normalize_rvb_outputs.py: maps rvb write_build_info build.json schema into <pkg>_v<ver>_<arch>.apk', () => {
  const tmpDir = '/tmp/rvb_norm_test';
  fs.rmSync(tmpDir, { recursive: true, force: true });
  fs.mkdirSync(`${tmpDir}/build`, { recursive: true });
  const sampleApk = `${tmpDir}/build/youtube-arm64-v8a-v20.14.43-arm64-v8a.apk`;
  fs.writeFileSync(sampleApk, 'fake-apk-bytes');
  fs.writeFileSync(`${tmpDir}/build.json`, JSON.stringify({
    YouTube: {
      exts: ['arm64-v8a.apk'],
      name: 'youtube-arm64-v8a',
      arch: '',
      arch_token: 'arm64-v8a',
      file_kind: 'apk',
      version: '20.14.43',
      package_name: 'com.google.android.youtube',
      applied_patches: ['Hide ads', 'SponsorBlock'],
    },
  }));

  execFileSync('python3', [
    'scripts/normalize_rvb_outputs.py',
    '--build-json', `${tmpDir}/build.json`,
    '--build-dir', `${tmpDir}/build`,
    '--out-dir', `${tmpDir}/release_assets`,
    '--manifest-out', `${tmpDir}/normalized.json`,
  ]);

  const out = JSON.parse(fs.readFileSync(`${tmpDir}/normalized.json`, 'utf8'));
  assert.equal(out.length, 1);
  assert.equal(out[0].package, 'com.google.android.youtube');
  assert.equal(out[0].filename, 'com.google.android.youtube_v20.14.43_arm64-v8a.apk');
  assert.ok(fs.existsSync(`${tmpDir}/release_assets/com.google.android.youtube_v20.14.43_arm64-v8a.apk`));
  fs.rmSync(tmpDir, { recursive: true, force: true });
});
