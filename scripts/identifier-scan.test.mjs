// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// Run with: node --test scripts/identifier-scan.test.mjs
//
// Identifiers that must be found are assembled at run time, so this file
// itself stays clean under the scan it tests.

import assert from 'node:assert/strict';
import { test } from 'node:test';
import { cpSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';
import { identifierFindings, placeholderAccountIds, scanTrackedFiles } from './identifier-scan.mjs';

const repo = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const account = ['4071', '8829', '3356'].join('');
const arn = ['arn', 'aws', 'iam', '', account, 'role/deploy'].join(':');
const poolId = ['us-east-1', 'a1B2c3D4e'].join('_');
const cloudFrontHost = ['d3k9x7q2m4n8p1', 'cloudfront', 'net'].join('.');
const apiHost = ['a1b2c3d4e5', 'execute-api', 'eu-west-1', 'amazonaws', 'com'].join('.');

function git(cwd, ...args) {
  const result = spawnSync('git', args, { cwd, encoding: 'utf8', maxBuffer: 64 * 1024 * 1024 });
  assert.equal(result.status, 0, `git ${args.join(' ')}: ${result.stderr}`);
  return result.stdout;
}

function withTempDir(run) {
  const dir = mkdtempSync(join(tmpdir(), 'identifier-scan-'));
  try {
    return run(dir);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

function labels(text) {
  return identifierFindings('file', text).map((finding) => finding.label);
}

test('an account ID is found in an ARN and in account fields, as code writes them', () => {
  const cases = [
    `const role = '${arn}';`,
    `{"Resource": "arn:aws-cn:s3:cn-north-1:${account}:accesspoint/x"}`,
    `account: '${account}'`,
    `"account": "${account}"`,
    `AWS_ACCOUNT_ID=${account}`,
    `accountId = \`${account}\``,
    `Account ID: ${account}`,
    `CDK_DEFAULT_ACCOUNT: "${account}"`,
  ];
  for (const text of cases) {
    assert.deepEqual(labels(text), ['AWS account ID in an ARN/account field'], text);
  }
});

test('the placeholder account IDs are exempt in every form', () => {
  assert.deepEqual(placeholderAccountIds, ['000000000000', '111111111111', '123456789012']);
  for (const id of placeholderAccountIds) {
    for (const text of [`arn:aws:iam::${id}:role/x`, `account: '${id}'`, `-c account=${id}`, `"account": "${id}"`]) {
      assert.deepEqual(labels(text), [], text);
    }
  }
});

test('only the exact placeholders are exempt', () => {
  // Twelve digits that differ from a placeholder in the last one are a real ID;
  // thirteen digits are no account ID at all.
  assert.deepEqual(labels(`account=${placeholderAccountIds[1].slice(0, 11)}2`).length, 1);
  assert.deepEqual(labels(`account=${account}7`), []);
});

test('there is no bare 12-digit pattern', () => {
  const run = account;
  for (const text of [
    `<path d="M${run} 12.5L${run},4"/>`,
    `--hash=sha256:62698275682bf${run}c9181e789030a2d516071f5b8f3c23c170cd0fc`,
    `const epochMillis = ${run};`,
    `"version": "${run}"`,
  ]) {
    assert.deepEqual(labels(text), [], text);
  }
});

test('deployment hostnames and a Cognito pool ID are found', () => {
  assert.deepEqual(labels(`origin: 'https://${cloudFrontHost}/'`), ['CloudFront deployment hostname']);
  assert.deepEqual(labels(`fetch("https://${apiHost}/prod")`), ['API Gateway deployment hostname']);
  assert.deepEqual(labels(`USER_POOL_ID=${poolId}`), ['Cognito user-pool ID']);
});

test('masked and example values are exempt, a real value beside them is not', () => {
  for (const text of [
    'cognito-idp.us-east-1.amazonaws.com/us-east-1_XXXXXXX/.well-known',
    '"USER_POOL_ID": "us-east-1_EXAMPLE"',
    '"USER_POOL_ID": "us-east-1_test"',
    'account: REDACTED',
    'https://example.cloudfront.net',
  ]) {
    assert.deepEqual(labels(text), [], text);
  }
  assert.deepEqual(labels(`us-east-1_EXAMPLE ${poolId}`), ['Cognito user-pool ID']);
  assert.deepEqual(labels(['us-east-1', 'test1'].join('_')).length, 1);
});

test('a finding names its file, line, and match', () => {
  assert.deepEqual(identifierFindings('infra/lib/a.ts', `// one\n// two\nconst a = '${arn}';\n`), [
    {
      path: 'infra/lib/a.ts',
      line: 3,
      label: 'AWS account ID in an ARN/account field',
      match: `arn:aws:iam::${account}`,
    },
  ]);
});

test('every tracked file is read, whatever its type; untracked files are not', () => {
  withTempDir((dir) => {
    git(dir, 'init', '-q');
    const planted = {
      'lib/stack.ts': `export const role = '${arn}';\n`,
      'config/settings.json': `${JSON.stringify({ roleArn: arn })}\n`,
      '.github/workflows/ci.yml': `env:\n  CDK_DEFAULT_ACCOUNT: '${account}'\n`,
      'deploy.sh': `#!/bin/sh\nexport POOL=${poolId}\n`,
      'handler.py': `HOST = "${apiHost}"\n`,
      'Dockerfile': `ENV ORIGIN=${cloudFrontHost}\n`,
      'docs/guide.md': `Role: ${arn}\n`,
    };
    for (const [path, text] of Object.entries(planted)) {
      mkdirSync(dirname(join(dir, path)), { recursive: true });
      writeFileSync(join(dir, path), text);
    }
    // A file with bytes that are not text is read like any other.
    writeFileSync(join(dir, 'blob.bin'), Buffer.concat([Buffer.from([0, 255, 0, 137]), Buffer.from(arn), Buffer.from([0])]));
    writeFileSync(join(dir, 'clean.ts'), `export const role = 'arn:aws:iam::${placeholderAccountIds[2]}:role/x';\n`);
    git(dir, 'add', '-A');
    writeFileSync(join(dir, 'untracked.ts'), `export const role = '${arn}';\n`);
    // Tracked, then deleted from the working tree: nothing to read, no crash.
    writeFileSync(join(dir, 'gone.ts'), 'export {};\n');
    git(dir, 'add', 'gone.ts');
    rmSync(join(dir, 'gone.ts'));

    const { findings, files } = scanTrackedFiles(dir);
    assert.deepEqual(
      findings.map((finding) => finding.path).sort(),
      [...Object.keys(planted), 'blob.bin'].sort(),
    );
    assert.equal(files, Object.keys(planted).length + 2);
  });
});

test('a directory git cannot list is an error, not a clean scan', () => {
  withTempDir((dir) => {
    assert.throws(() => scanTrackedFiles(dir), /unable to enumerate tracked files/);
  });
});

// The documented command itself, on a copy of this repository's tracked files.
function integrityOnCopy(plant) {
  return withTempDir((dir) => {
    for (const path of git(repo, 'ls-files', '-z').split('\0').filter(Boolean)) {
      mkdirSync(dirname(join(dir, path)), { recursive: true });
      cpSync(join(repo, path), join(dir, path));
    }
    // This test may run before its own files are tracked.
    for (const path of ['scripts/identifier-scan.mjs', 'scripts/docs-integrity.mjs']) {
      cpSync(join(repo, path), join(dir, path));
    }
    for (const [path, text] of Object.entries(plant)) {
      mkdirSync(dirname(join(dir, path)), { recursive: true });
      writeFileSync(join(dir, path), text);
    }
    git(dir, 'init', '-q');
    git(dir, 'add', '-A');
    return spawnSync(process.execPath, ['scripts/docs-integrity.mjs'], { cwd: dir, encoding: 'utf8' });
  });
}

test('docs-integrity passes on the repository as it is', () => {
  const result = integrityOnCopy({});
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /docs-integrity: OK .*\d+ tracked files scanned for identifiers/);
});

test('docs-integrity fails on a real-looking ARN planted in a .ts and in a .json file', () => {
  for (const [path, text] of [
    ['infra/lib/planted-stack.ts', `export const deployRole = '${arn}';\n`],
    ['infra/planted.json', `{\n  "roleArn": "${arn}"\n}\n`],
  ]) {
    const result = integrityOnCopy({ [path]: text });
    assert.equal(result.status, 1, `${path}: ${result.stdout}${result.stderr}`);
    const line = text.split('\n').findIndex((value) => value.includes(arn)) + 1;
    assert.ok(
      result.stderr.includes(`${path}:${line}: tracked file contains AWS account ID in an ARN/account field: arn:aws:iam::${account}`),
      result.stderr,
    );
    assert.match(result.stderr, /docs-integrity: FAILED \(1 issue\)/);
  }
});
