// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// Dependency-free check that every authored source file git tracks begins
// with the copyright line and the SPDX line (CONTRIBUTING.md, "Pull-request
// expectations"). docs-integrity.mjs runs it.
//
// What it reads is a tracked file of a kind listed in `commentPrefixes`:
// code, shell, workflows, and diagram sources, all of which take a line
// comment. Every other kind is outside the check, and nothing else checks a
// header there: Markdown and HTML (the header is a block comment), JSON, lock
// files, requirement files (`.in`, and the `.txt` files compiled from them),
// files without one of the listed extensions (`.gitignore`, `.env.example`),
// images, and licence texts. An empty file has nothing to license and passes.

import { lstatSync, readFileSync } from 'node:fs';
import { extname, resolve } from 'node:path';
import { spawnSync } from 'node:child_process';

export const headerLines = [
  'Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.',
  'SPDX-License-Identifier: MIT-0',
];

// File extension -> the line-comment prefix its header uses.
export const commentPrefixes = new Map([
  ['.py', '# '],
  ['.sh', '# '],
  ['.bash', '# '],
  ['.yml', '# '],
  ['.yaml', '# '],
  ['.ts', '// '],
  ['.tsx', '// '],
  ['.mts', '// '],
  ['.cts', '// '],
  ['.js', '// '],
  ['.jsx', '// '],
  ['.mjs', '// '],
  ['.cjs', '// '],
  ['.mmd', '%% '],
]);

// Files that were added without the header before this check existed. The
// list only shrinks: a file here that gains the header, is emptied, or is no
// longer tracked fails the check until its line is removed. Never add a new
// file.
export const knownWithoutHeader = new Set([
  '.github/workflows/external-search.yml',
  'integrations/agentcore-external-search/bin/external-search.ts',
  'integrations/agentcore-external-search/build.sh',
  'integrations/agentcore-external-search/lib/asset.ts',
  'integrations/agentcore-external-search/lib/external-search-stack.ts',
  'integrations/agentcore-external-search/provisioner/index.py',
  'integrations/agentcore-external-search/runtime/__init__.py',
  'integrations/agentcore-external-search/runtime/gateway.py',
  'integrations/agentcore-external-search/runtime/handler.py',
  'integrations/agentcore-external-search/runtime/search.py',
  'integrations/agentcore-external-search/tests/stack.test.ts',
  'integrations/agentcore-external-search/tests/test_gateway.py',
  'integrations/agentcore-external-search/tests/test_owui_contract.py',
  'integrations/agentcore-external-search/tests/test_provisioner.py',
  'integrations/agentcore-external-search/tests/test_runtime.py',
]);

// The comment prefix of an authored source file, or undefined for any other.
export function commentPrefixFor(path) {
  return commentPrefixes.get(extname(path).toLowerCase());
}

// Whether `text` begins with the two header lines, in order and whole, as its
// first two lines or right after a `#!` line.
export function hasHeader(text, prefix) {
  const lines = text.replace(/^\uFEFF/, '').split('\n', 3).map((line) => line.replace(/\r$/, ''));
  const start = lines[0].startsWith('#!') ? 1 : 0;
  return headerLines.every((line, index) => lines[start + index] === `${prefix}${line}`);
}

// Every tracked file under `root`. Returns { findings, files }: `findings` is
// [{ path, problem }], `files` the number of authored source files read.
// Throws when git cannot list the files, so a check that read nothing never
// passes.
export function checkTrackedFiles(root, known = knownWithoutHeader) {
  const tracked = spawnSync('git', ['ls-files', '-z'], {
    cwd: root,
    encoding: 'utf8',
    maxBuffer: 64 * 1024 * 1024,
  });
  if (tracked.status !== 0) {
    throw new Error(`unable to enumerate tracked files: ${(tracked.stderr || tracked.error?.message || '').trim()}`);
  }
  const findings = [];
  const seen = new Set();
  let files = 0;
  for (const path of tracked.stdout.split('\0').filter(Boolean)) {
    const prefix = commentPrefixFor(path);
    if (!prefix) continue;
    seen.add(path);
    // Tracked but deleted in the working tree, a symlink, or a submodule:
    // there is no file content of this repository to read.
    const stat = lstatSync(resolve(root, path), { throwIfNoEntry: false });
    if (!stat?.isFile()) continue;
    files += 1;
    const text = readFileSync(resolve(root, path), 'utf8');
    const empty = text.trim() === '';
    const present = empty || hasHeader(text, prefix);
    if (known.has(path)) {
      if (present) {
        findings.push({
          path,
          problem: `${empty ? 'is empty' : 'has the header'} now; remove it from knownWithoutHeader in scripts/source-headers.mjs`,
        });
      }
    } else if (!present) {
      findings.push({
        path,
        problem: `must begin with the lines "${prefix}${headerLines[0]}" and "${prefix}${headerLines[1]}" (a #! line may come first)`,
      });
    }
  }
  for (const path of known) {
    if (!seen.has(path)) {
      findings.push({ path, problem: 'is not a tracked source file; remove it from knownWithoutHeader in scripts/source-headers.mjs' });
    }
  }
  return { findings, files };
}
