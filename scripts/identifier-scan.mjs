// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// Dependency-free scan for accidental deployment identifiers. It reads every
// file git tracks, whatever its type: documentation, code, JSON, YAML, lock
// files, scripts, and assets.
//
// Every pattern is anchored on its context (an ARN, an account field, a
// service hostname, a Region prefix). There is deliberately no bare
// "12 digits" pattern: hashes, timestamps, and SVG coordinates hold such runs.

import { lstatSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { spawnSync } from 'node:child_process';

// Account IDs the sample uses in examples, tests, and offline synthesis.
export const placeholderAccountIds = ['000000000000', '111111111111', '123456789012'];

const notPlaceholderAccount = `(?!${placeholderAccountIds.join('|')})`;

export const identifierPatterns = [
  [
    'AWS account ID in an ARN/account field',
    new RegExp(
      '(?:'
        // arn:partition:service:region:account
        + 'arn:aws[^:\\s]*:[^:\\s]*:[^:\\s]*:'
        // account 1234…, account id: 1234…, "account": "1234…", ACCOUNT_ID='1234…',
        // and \"Account\":\"1234…\" inside a JSON string
        + '|account(?:[\\s_-]*id)?(?:\\\\?["\'`])?\\s*[:=]?\\s*(?:\\\\?["\'`])?'
        + `)${notPlaceholderAccount}\\d{12}\\b`,
      'gi',
    ),
  ],
  ['CloudFront deployment hostname', /\b[a-z0-9]{10,}\.cloudfront\.net\b/gi],
  ['API Gateway deployment hostname', /\b[a-z0-9]{8,}\.execute-api\.[a-z0-9-]+\.amazonaws\.com\b/gi],
  ['Cognito user-pool ID', /\b(?:af|ap|ca|eu|il|me|mx|sa|us)-[a-z]+-\d_[A-Za-z0-9]+\b/g],
];

// Values that are visibly not real: masked, redacted, or named as an example.
function isPlaceholder(match) {
  return /(?:X{4,}|REDACTED)/i.test(match) || /_(?:test|example)$/i.test(match);
}

// Findings in one file's text: [{ path, line, label, match }].
export function identifierFindings(path, text) {
  const findings = [];
  for (const [label, regex] of identifierPatterns) {
    for (const match of text.matchAll(regex)) {
      if (isPlaceholder(match[0])) continue;
      const line = text.slice(0, match.index).split('\n').length;
      findings.push({ path, line, label, match: match[0] });
    }
  }
  return findings;
}

// Binary files are decoded too: the patterns are ASCII, and a file is not
// exempt because it holds a byte that is not text. UTF-16 is recognized by its
// byte-order mark; everything else is read as UTF-8.
function decode(buffer) {
  if (buffer.length >= 2 && buffer[0] === 0xff && buffer[1] === 0xfe) return buffer.toString('utf16le');
  if (buffer.length >= 2 && buffer[0] === 0xfe && buffer[1] === 0xff) {
    return Buffer.from(buffer.subarray(0, buffer.length - (buffer.length % 2))).swap16().toString('utf16le');
  }
  return buffer.toString('utf8');
}

// Every tracked file under `root`. Returns { findings, files }; throws when
// git cannot list the files, so a scan that read nothing never passes.
export function scanTrackedFiles(root) {
  const tracked = spawnSync('git', ['ls-files', '-z'], {
    cwd: root,
    encoding: 'utf8',
    maxBuffer: 64 * 1024 * 1024,
  });
  if (tracked.status !== 0) {
    throw new Error(`unable to enumerate tracked files: ${(tracked.stderr || tracked.error?.message || '').trim()}`);
  }
  const findings = [];
  let files = 0;
  for (const path of tracked.stdout.split('\0').filter(Boolean)) {
    const absolute = resolve(root, path);
    // Tracked but deleted in the working tree, a symlink, or a submodule:
    // there is no file content of this repository to read.
    const stat = lstatSync(absolute, { throwIfNoEntry: false });
    if (!stat?.isFile()) continue;
    findings.push(...identifierFindings(path, decode(readFileSync(absolute))));
    files += 1;
  }
  return { findings, files };
}
