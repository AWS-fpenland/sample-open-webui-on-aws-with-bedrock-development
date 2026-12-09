// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// Run with: node --test scripts/source-headers.test.mjs

import assert from 'node:assert/strict';
import { test } from 'node:test';
import { copyFileSync, existsSync, mkdirSync, mkdtempSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';
import {
  checkTrackedFiles,
  commentPrefixFor,
  commentPrefixes,
  hasHeader,
  headerLines,
  knownWithoutHeader,
} from './source-headers.mjs';

const repo = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const header = (prefix) => headerLines.map((line) => `${prefix}${line}\n`).join('');

// Git settings of whoever runs the tests (a hook, a rebase) must not point the
// temporary repositories at the real one.
const env = Object.fromEntries(Object.entries(process.env).filter(([name]) => !name.startsWith('GIT_')));

function git(cwd, ...args) {
  const result = spawnSync('git', args, { cwd, env, encoding: 'utf8' });
  assert.equal(result.status, 0, `git ${args.join(' ')}: ${result.stderr}`);
  return result.stdout;
}

// A temporary repository that tracks `files` ({ path: text }).
function withRepo(files, run) {
  const dir = mkdtempSync(join(tmpdir(), 'source-headers-'));
  try {
    git(dir, 'init', '-q');
    for (const [path, text] of Object.entries(files)) {
      mkdirSync(dirname(join(dir, path)), { recursive: true });
      writeFileSync(join(dir, path), text);
    }
    git(dir, 'add', '-A');
    return run(dir);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

const paths = (findings) => findings.map(({ path }) => path).sort();

test('the header is the first two lines, or follows a #! line', () => {
  assert.equal(hasHeader(`${header('# ')}\nimport os\n`, '# '), true);
  assert.equal(hasHeader(`#!/usr/bin/env bash\n${header('# ')}set -e\n`, '# '), true);
  assert.equal(hasHeader(header('// '), '// '), true);
  assert.equal(hasHeader(header('# ').replaceAll('\n', '\r\n'), '# '), true);
  assert.equal(hasHeader(`\uFEFF${header('// ')}`, '// '), true);
});

test('a missing, partial, late, or altered header is not a header', () => {
  const [copyright, spdx] = headerLines;
  for (const text of [
    '',
    '"""Docstring first."""\n',
    `# ${copyright}\n`,
    `# ${spdx}\n# ${copyright}\n`,
    `# ${copyright}\n\n# ${spdx}\n`,
    `\n${header('# ')}`,
    `"""Docstring first."""\n${header('# ')}`,
    `# a comment\n${header('# ')}`,
    `#!/bin/sh\n\n${header('# ')}`,
    `// ${copyright}\n// ${spdx}\n`,
    `# ${copyright}\n# SPDX-License-Identifier: Apache-2.0\n`,
    `# ${copyright.replace(' All Rights Reserved.', '')}\n# ${spdx}\n`,
    `#${copyright}\n#${spdx}\n`,
    `# ${copyright} \n# ${spdx}\n`,
  ]) {
    assert.equal(hasHeader(text, '# '), false, JSON.stringify(text));
  }
});

test('source kinds have a comment prefix; other kinds are outside the check', () => {
  assert.equal(commentPrefixFor('metering/tests/test_x.py'), '# ');
  assert.equal(commentPrefixFor('deploy.sh'), '# ');
  assert.equal(commentPrefixFor('.github/workflows/checks.yml'), '# ');
  assert.equal(commentPrefixFor('infra/lib/stack.ts'), '// ');
  assert.equal(commentPrefixFor('console/src/App.TSX'), '// ');
  assert.equal(commentPrefixFor('scripts/check.mjs'), '// ');
  assert.equal(commentPrefixFor('docs/diagrams/flow.mmd'), '%% ');
  for (const path of ['README.md', 'package.json', 'package-lock.json', 'requirements.txt', 'a.svg', 'LICENSE', 'index.html']) {
    assert.equal(commentPrefixFor(path), undefined, path);
  }
});

test('a tracked source file added without the header is found; others are not', () => {
  const files = {
    'README.md': '# Title\n',
    'data.json': '{}\n',
    'requirements.txt': 'boto3==1.0.0\n',
    'pkg/__init__.py': '',
    'pkg/blank.py': '\n\n',
    'pkg/good.py': `${header('# ')}\nimport os\n`,
    'tool.sh': `#!/usr/bin/env bash\n${header('# ')}`,
    'lib/good.ts': `${header('// ')}export {};\n`,
    'docs/flow.mmd': `${header('%% ')}flowchart LR\n`,
    'pkg/test_new.py': '"""A test added without the header."""\n',
    'lib/new.ts': 'export const value = 1;\n',
    'lib/wrong-comment.ts': `${header('# ')}export {};\n`,
    '.github/workflows/new.yml': 'name: New\n',
    'run.sh': '#!/usr/bin/env bash\nset -e\n',
  };
  withRepo(files, (dir) => {
    writeFileSync(join(dir, 'untracked.py'), 'import os\n');
    const { findings, files: count } = checkTrackedFiles(dir, new Set());
    assert.deepEqual(paths(findings), [
      '.github/workflows/new.yml',
      'lib/new.ts',
      'lib/wrong-comment.ts',
      'pkg/test_new.py',
      'run.sh',
    ]);
    assert.equal(count, 11);
    for (const { problem } of findings) assert.match(problem, /^must begin with the lines /);
    assert.match(findings.find(({ path }) => path === 'lib/new.ts').problem, /"\/\/ Copyright Amazon\.com/);
  });
});

test('a file on the known list passes without the header and fails once it has it or is gone', () => {
  const files = {
    'old/without.py': 'import os\n',
    'old/fixed.py': `${header('# ')}import os\n`,
    'new/without.py': 'import os\n',
  };
  withRepo(files, (dir) => {
    const known = new Set(['old/without.py', 'old/fixed.py', 'old/removed.py', 'old/notes.md']);
    const { findings } = checkTrackedFiles(dir, known);
    assert.deepEqual(paths(findings), ['new/without.py', 'old/fixed.py', 'old/notes.md', 'old/removed.py']);
    const problem = (path) => findings.find((finding) => finding.path === path).problem;
    assert.match(problem('old/fixed.py'), /^has the header now; remove it from knownWithoutHeader/);
    assert.match(problem('old/removed.py'), /^is not a tracked source file; remove it from knownWithoutHeader/);
    assert.match(problem('old/notes.md'), /^is not a tracked source file/);
  });
});

test('a symlink and a file deleted from the working tree are not read', { skip: process.platform === 'win32' }, () => {
  withRepo({ 'good.py': header('# '), 'gone.py': 'import os\n' }, (dir) => {
    symlinkSync('good.py', join(dir, 'link.py'));
    git(dir, 'add', '-A');
    rmSync(join(dir, 'gone.py'));
    assert.deepEqual(checkTrackedFiles(dir, new Set()), { findings: [], files: 1 });
  });
});

test('a directory that is not a repository throws instead of passing', () => {
  const dir = mkdtempSync(join(tmpdir(), 'source-headers-'));
  try {
    const saved = process.env.GIT_CEILING_DIRECTORIES;
    process.env.GIT_CEILING_DIRECTORIES = dirname(dir);
    try {
      assert.throws(() => checkTrackedFiles(dir), /unable to enumerate tracked files/);
    } finally {
      if (saved === undefined) delete process.env.GIT_CEILING_DIRECTORIES;
      else process.env.GIT_CEILING_DIRECTORIES = saved;
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('every prefix ends with one space, and the known list names only source kinds', () => {
  for (const [extension, prefix] of commentPrefixes) {
    assert.match(extension, /^\.[a-z]+$/);
    assert.match(prefix, /^\S+ $/);
  }
  for (const path of knownWithoutHeader) assert.ok(commentPrefixFor(path), path);
});

test('this repository passes, and its known list is exact', () => {
  const { findings, files } = checkTrackedFiles(repo);
  assert.deepEqual(findings, []);
  assert.ok(files > knownWithoutHeader.size);
});

test('docs-integrity fails on a source file added without the header, and names it', () => {
  withRepo({}, (dir) => {
    // A copy of the tree (tracked files, and new ones not yet added), so that
    // docs-integrity's other checks pass.
    const listed = spawnSync('git', ['ls-files', '-z', '--cached', '--others', '--exclude-standard'], {
      cwd: repo,
      env,
      encoding: 'utf8',
      maxBuffer: 64 * 1024 * 1024,
    });
    assert.equal(listed.status, 0, listed.stderr);
    for (const path of listed.stdout.split('\0').filter(Boolean)) {
      if (!existsSync(join(repo, path))) continue;
      mkdirSync(dirname(join(dir, path)), { recursive: true });
      copyFileSync(join(repo, path), join(dir, path));
    }
    git(dir, 'add', '-A');
    const run = () => spawnSync(process.execPath, ['scripts/docs-integrity.mjs'], { cwd: dir, env, encoding: 'utf8' });
    const before = run();
    assert.equal(before.status, 0, before.stderr);
    assert.match(before.stdout, /\d+ source files checked for headers/);

    writeFileSync(join(dir, 'metering/tests/test_added.py'), '"""Added without the header."""\n');
    git(dir, 'add', '-A');
    const after = run();
    assert.equal(after.status, 1);
    assert.match(after.stderr, /docs-integrity: FAILED \(1 issue\)/);
    assert.match(after.stderr, /  - metering\/tests\/test_added\.py: source file must begin with the lines /);
  });
});
