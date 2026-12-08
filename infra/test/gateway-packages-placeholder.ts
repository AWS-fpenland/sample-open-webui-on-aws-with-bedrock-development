// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// The Gateway stack refuses to package gateway/provisioner and
// gateway/refresher until scripts/vendor-gateway-packages.sh has installed
// their lock files (lib/vendored-packages.ts). The tests synthesize the real
// app and read templates, not the functions' packages, and must not need pip
// or the package index: for the length of a test run, a directory the command
// has not filled gets a record that matches its lock file and names one
// placeholder file. A directory with a record of its own is left as it is,
// whether it matches or not.
//
// Only what the run put there is taken away, when it ends or is interrupted,
// and a placeholder that a killed run left behind is removed by the next one.
// Until then the command would read that record as "already vendored": after
// a test run that was killed, run the tests again or delete the two files
// named below before deploying from the same checkout.

import { createHash } from 'crypto';
import * as fs from 'fs';
import * as path from 'path';

import { VENDOR_WHEELS } from '../lib/vendored-packages';

const REPO = path.join(__dirname, '..', '..');
export const VENDORED_DIRS = ['provisioner', 'refresher'].map((d) => path.join(REPO, 'gateway', d));
export const PLACEHOLDER_NAME = 'vendored-placeholder-written-by-the-tests';

/** The first line of a directory's record: its lock file's SHA-256 and the wheels asked for. */
export function recordKey(dir: string): string {
  return `${createHash('sha256').update(fs.readFileSync(path.join(dir, 'requirements.txt'))).digest('hex')} ${VENDOR_WHEELS}`;
}

function isPlaceholder(dir: string): boolean {
  const record = path.join(dir, '.vendored');
  return fs.existsSync(record) && fs.readFileSync(record, 'utf-8').split('\n')[1] === PLACEHOLDER_NAME;
}

export function removePlaceholders(): void {
  for (const dir of VENDORED_DIRS) {
    if (isPlaceholder(dir)) fs.rmSync(path.join(dir, '.vendored'));
    fs.rmSync(path.join(dir, PLACEHOLDER_NAME), { force: true });
  }
}

export function placePlaceholders(): void {
  removePlaceholders();
  for (const dir of VENDORED_DIRS) {
    if (fs.existsSync(path.join(dir, '.vendored'))) continue;
    fs.writeFileSync(path.join(dir, PLACEHOLDER_NAME), 'Stands for the vendored packages during a test run.\n');
    fs.writeFileSync(path.join(dir, '.vendored'), `${recordKey(dir)}\n${PLACEHOLDER_NAME}\n`);
  }
}
