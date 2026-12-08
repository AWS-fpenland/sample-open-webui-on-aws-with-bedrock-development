// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
import { createHash } from 'crypto';
import * as fs from 'fs';
import * as path from 'path';

/**
 * The wheels scripts/vendor-gateway-packages.sh asks pip for: those of the
 * functions as gateway-stack.ts declares them (CPython 3.12 on x86_64 Linux).
 * The command writes this text into each directory's record, after the lock
 * file's SHA-256.
 */
export const VENDOR_WHEELS = '--platform manylinux2014_x86_64 --implementation cp --python-version 3.12';

const REPO_DIR = path.join(__dirname, '..', '..');

/**
 * Why `dir` does not hold the packages of its lock file, or undefined when it
 * does. The same reading of `.vendored` as the command's own: the first line
 * is the SHA-256 of requirements.txt with the platform asked for, every line
 * after it names something the install left in the directory, and there is at
 * least one.
 */
export function vendoredPackagesProblem(dir: string): string | undefined {
  const lockFile = path.join(dir, 'requirements.txt');
  if (!fs.existsSync(lockFile)) return 'it has no requirements.txt';
  const record = path.join(dir, '.vendored');
  if (!fs.existsSync(record)) return 'it has no .vendored record: the packages were never installed';
  const want = `${createHash('sha256').update(fs.readFileSync(lockFile)).digest('hex')} ${VENDOR_WHEELS}`;
  const lines = fs.readFileSync(record, 'utf-8').split('\n');
  if (lines[lines.length - 1] === '') lines.pop();
  const [have, ...names] = lines.map((l) => l.trim());
  if (have !== want) return 'its .vendored record is of another requirements.txt or platform: the packages are stale';
  if (names.length === 0) return 'its .vendored record names no package';
  for (const name of names) {
    if (name === '' || !fs.existsSync(path.join(dir, name))) {
      return `its .vendored record names ${name === '' ? 'an empty line' : `${name}, which is not there`}`;
    }
  }
  return undefined;
}

/**
 * `dir`, once it holds the packages of its lock file. The synthesis stops
 * here otherwise: the packages are not in git, and a function packaged
 * without them deploys with no error and fails when it runs.
 */
export function vendoredPackagesDir(dir: string, command: string): string {
  const problem = vendoredPackagesProblem(dir);
  if (problem) {
    throw new Error(
      `${path.relative(REPO_DIR, dir)} cannot be packaged: ${problem}. ` +
      `Run ${command} from the repository root, then synthesize again. deploy.sh runs it itself.`,
    );
  }
  return dir;
}
