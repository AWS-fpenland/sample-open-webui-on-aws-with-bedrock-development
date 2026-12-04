// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * deploy.sh vendors the gateway functions' packages from their lock files.
 *
 * These tests run the script's own vendoring functions (the text of deploy.sh
 * from VENDOR_WHEELS to the vendoring step) against a stand-in for pip that
 * installs what the lock file names, and hold the two lock files to their shape.
 */
import { spawnSync } from 'child_process';
import { createHash } from 'crypto';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

const REPO = path.join(__dirname, '..', '..');
const SCRIPT = fs.readFileSync(path.join(REPO, 'deploy.sh'), 'utf-8');
const FUNCTIONS = SCRIPT.slice(SCRIPT.indexOf('VENDOR_WHEELS=('), SCRIPT.indexOf('if [[ "$SKIP_CDK_DEPLOY" != "true" ]]; then\n  header "Vendoring'));
const WHEELS = '--platform manylinux2014_x86_64 --implementation cp --python-version 3.12';
const PROVISIONER = 'gateway/provisioner';
const REFRESHER = 'gateway/refresher';

// Stands for pip: installs, into --target, a directory and its metadata for each
// `name==version` line of the -r file. STUB_PIP_RC is its exit status.
const PIP = `#!/bin/bash
echo "pip3 $*" >> "$STUB_LOG"
[ "\${STUB_PIP_RC:-0}" = 0 ] || exit "$STUB_PIP_RC"
target=""; req=""; prev=""
for a in "$@"; do
  [ "$prev" = "--target" ] && target="$a"
  [ "$prev" = "-r" ] && req="$a"
  prev="$a"
done
grep -E '^[a-z0-9-]+==' "$req" | while read -r line _; do
  name="\${line%%==*}"; version="\${line##*==}"
  mkdir -p "$target/$name" "$target/$name-$version.dist-info"
  echo "$version" > "$target/$name/version"
done
`;

interface Run { status: number | null; out: string; installs: string[]; dir: string }

/** One run of vendor_requirements for the provisioner, in a new directory or an earlier run's. */
function run(opts: { dir?: string; pipRc?: number } = {}): Run {
  const dir = opts.dir ?? fs.mkdtempSync(path.join(os.tmpdir(), 'deploy-vendoring-'));
  fs.mkdirSync(path.join(dir, 'bin'), { recursive: true });
  fs.mkdirSync(path.join(dir, PROVISIONER), { recursive: true });
  if (!opts.dir) {
    fs.copyFileSync(path.join(REPO, PROVISIONER, 'requirements.txt'), path.join(dir, PROVISIONER, 'requirements.txt'));
  }
  fs.writeFileSync(path.join(dir, 'bin', 'pip3'), PIP, { mode: 0o755 });
  const log = path.join(dir, 'calls.log');
  fs.rmSync(log, { force: true });
  const body = [
    'set -euo pipefail',
    'log() { echo "$*"; }; err() { echo "$*" >&2; }',
    'SCRIPT_DIR=$1; PIP=pip3',
    FUNCTIONS,
    'vendor_requirements "$SCRIPT_DIR/gateway/provisioner" "provisioner"',
    'echo "reached cdk deploy"',
  ].join('\n');
  const r = spawnSync('bash', ['-c', body, 'vendoring', dir], {
    encoding: 'utf-8',
    env: { PATH: `${path.join(dir, 'bin')}:${process.env.PATH}`, HOME: dir, STUB_LOG: log, STUB_PIP_RC: String(opts.pipRc ?? 0) },
  });
  return {
    status: r.status,
    out: `${r.stdout}\n${r.stderr}`,
    installs: fs.existsSync(log) ? fs.readFileSync(log, 'utf-8').split('\n').filter((c) => c.startsWith('pip3 install')) : [],
    dir,
  };
}

/** The first line of .vendored: the lock file's SHA-256 and the platform asked for. */
const key = (file: string) => `${createHash('sha256').update(fs.readFileSync(file)).digest('hex')} ${WHEELS}`;
const target = (call: string) => /--target (\S+)/.exec(call)![1];
const stamp = (r: Run) => fs.readFileSync(path.join(r.dir, PROVISIONER, '.vendored'), 'utf-8').split('\n').filter(Boolean);
const has = (r: Run, ...p: string[]) => fs.existsSync(path.join(r.dir, PROVISIONER, ...p));
const version = (r: Run) => fs.readFileSync(path.join(r.dir, PROVISIONER, 'boto3', 'version'), 'utf-8').trim();
const lock = (r: Run, text: string) => fs.writeFileSync(path.join(r.dir, PROVISIONER, 'requirements.txt'), text);
const pinned = (v: string) => `boto3==${v} \\\n    --hash=sha256:00\n`;

describe('deploy.sh vendors the gateway functions\' packages from their lock files', () => {
  test('the vendoring step is in the script, for both functions', () => {
    expect(FUNCTIONS).toContain('vendor_requirements()');
    expect(SCRIPT).toContain('vendor_requirements "$SCRIPT_DIR/gateway/provisioner" "provisioner"');
    expect(SCRIPT).toContain('vendor_requirements "$SCRIPT_DIR/gateway/refresher" "refresher"');
    expect(SCRIPT).not.toMatch(/pip3? install[^\n]*--target "\$(PROV|REFR)_DIR"/);
  });

  test('a first run installs the lock file, hashes required, as the function\'s platform', () => {
    const r = run();
    expect(r.status).toBe(0);
    expect(r.installs).toHaveLength(1);
    const call = r.installs[0];
    for (const flag of [
      '--require-hashes', '--only-binary=:all:', '--no-compile', WHEELS,
      `-r ${path.join(r.dir, PROVISIONER, 'requirements.txt')}`,
    ]) {
      expect(call).toContain(flag);
    }
    // pip writes to a directory of its own, outside the checkout; the script moves the
    // result beside the handler and removes the directory.
    expect(path.resolve(target(call)).startsWith(path.resolve(r.dir) + path.sep)).toBe(false);
    expect(fs.existsSync(target(call))).toBe(false);
    expect(has(r, 'boto3', 'version')).toBe(true);
    const [first, ...names] = stamp(r);
    expect(first).toBe(key(path.join(r.dir, PROVISIONER, 'requirements.txt')));
    expect(names).toContain('boto3');
    expect(names.every((n) => has(r, n))).toBe(true);
  });

  test('an unchanged lock file does not install again', () => {
    const again = run({ dir: run().dir });
    expect(again.status).toBe(0);
    expect(again.installs).toEqual([]);
    expect(again.out).toContain('already vendored');
  });

  test('a changed lock file installs again, and what the last one left is removed', () => {
    const first = run();
    lock(first, `${pinned('1.0.0')}left-behind==1.0.0 \\\n    --hash=sha256:00\n`);
    const one = run({ dir: first.dir });
    expect(one.installs).toHaveLength(1);
    expect(version(one)).toBe('1.0.0');
    expect(has(one, 'left-behind')).toBe(true);
    fs.writeFileSync(path.join(one.dir, PROVISIONER, 'index.py'), '# the handler\n');

    lock(one, pinned('2.0.0'));
    const two = run({ dir: one.dir });
    expect(two.status).toBe(0);
    expect(two.installs).toHaveLength(1);
    expect(version(two)).toBe('2.0.0');
    expect(has(two, 'boto3-2.0.0.dist-info')).toBe(true);
    expect(has(two, 'boto3-1.0.0.dist-info')).toBe(false);
    expect(has(two, 'left-behind')).toBe(false);
    expect(has(two, 'left-behind-1.0.0.dist-info')).toBe(false);
    expect(has(two, 'index.py')).toBe(true);
    expect(stamp(two)).toEqual([key(path.join(two.dir, PROVISIONER, 'requirements.txt')), 'boto3', 'boto3-2.0.0.dist-info']);
  });

  test('a vendored package that is gone installs again', () => {
    const first = run();
    fs.rmSync(path.join(first.dir, PROVISIONER, 'boto3'), { recursive: true });
    const again = run({ dir: first.dir });
    expect(again.installs).toHaveLength(1);
    expect(has(again, 'boto3', 'version')).toBe(true);
  });

  test('a tree vendored before the record existed is installed over, its older metadata removed', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'deploy-vendoring-'));
    for (const d of ['boto3', 'boto3-0.0.1.dist-info']) fs.mkdirSync(path.join(dir, PROVISIONER, d), { recursive: true });
    fs.writeFileSync(path.join(dir, PROVISIONER, 'boto3', 'version'), '0.0.1\n');
    fs.writeFileSync(path.join(dir, PROVISIONER, 'requirements.txt'), pinned('2.0.0'));
    const r = run({ dir });
    expect(r.status).toBe(0);
    expect(r.installs).toHaveLength(1);
    expect(version(r)).toBe('2.0.0');
    expect(has(r, 'boto3-0.0.1.dist-info')).toBe(false);
  });

  test('an install that fails stops the script and leaves the last tree and its record as they were', () => {
    const first = run();
    const before = stamp(first);
    const installed = version(first);
    lock(first, pinned('2.0.0'));
    const r = run({ dir: first.dir, pipRc: 1 });
    expect(r.status).not.toBe(0);
    expect(r.out).toContain('Failed to vendor the provisioner packages');
    expect(r.out).not.toContain('reached cdk deploy');
    expect(stamp(r)).toEqual(before);
    expect(version(r)).toBe(installed);
    expect(fs.existsSync(target(r.installs[0]))).toBe(false);
    // The next run, with pip working, installs: the record still names the old lock file.
    expect(run({ dir: first.dir }).installs).toHaveLength(1);
  });

  test('an install that leaves nothing stops the script and keeps the last tree and its record', () => {
    const first = run();
    const before = stamp(first);
    lock(first, '# no requirement\n');
    const r = run({ dir: first.dir });
    expect(r.status).not.toBe(0);
    expect(r.out).toContain('pip installed nothing for the provisioner');
    expect(r.out).not.toContain('reached cdk deploy');
    expect(stamp(r)).toEqual(before);
    expect(fs.existsSync(target(r.installs[0]))).toBe(false);
  });

  test.each([
    ['only the key, no name', (k: string) => `${k}\n`],
    ['a last name that is gone, on a line with no newline', (k: string) => `${k}\nboto3\ngone`],
    ['the key of another platform', (k: string) => `${k.replace('x86_64', 'aarch64')}\nboto3\n`],
  ])('a record holding %s is not "already vendored"', (_what, text) => {
    const first = run();
    const [k] = stamp(first);
    fs.writeFileSync(path.join(first.dir, PROVISIONER, '.vendored'), text(k));
    const again = run({ dir: first.dir });
    expect(again.status).toBe(0);
    expect(again.installs).toHaveLength(1);
    expect(stamp(again)[0]).toBe(k);
  });

  test.each([PROVISIONER, REFRESHER])('%s/requirements.txt is a lock file: every requirement exact, with a hash, compiled from requirements.in', (d) => {
    const text = fs.readFileSync(path.join(REPO, d, 'requirements.txt'), 'utf-8');
    expect(text).toContain(`uv pip compile --python-version 3.12 --generate-hashes ${d}/requirements.in -o ${d}/requirements.txt`);
    // A requirement starts in the first column; its hashes and "via" comments are indented.
    const requirements = text.split('\n').filter((l) => l && !l.startsWith('#') && !l.startsWith(' '));
    expect(requirements.length).toBeGreaterThan(0);
    for (const line of requirements) expect(line).toMatch(/^[A-Za-z0-9._-]+==[^\s=<>~!*]+ \\$/);
    const blocks = text.split(/\n(?=[A-Za-z0-9])/).filter((b) => !b.startsWith('#'));
    for (const block of blocks) expect(block).toMatch(/--hash=sha256:[0-9a-f]{64}/);
    const direct = fs.readFileSync(path.join(REPO, d, 'requirements.in'), 'utf-8')
      .split('\n').filter((l) => l && !l.startsWith('#')).map((l) => l.split(/[<>=~!]/)[0].trim());
    for (const name of direct) expect(requirements.some((l) => l.startsWith(`${name}==`))).toBe(true);
    // Each locked version is inside its range: the floor is why the package is vendored.
    const floors = fs.readFileSync(path.join(REPO, d, 'requirements.in'), 'utf-8').matchAll(/^([a-z0-9-]+)>=([0-9.]+)$/gm);
    for (const [, name, floor] of floors) {
      const locked = requirements.find((l) => l.startsWith(`${name}==`))!.slice(name.length + 2).replace(/ \\$/, '');
      const [a, b] = [locked, floor].map((v) => v.split('.').map(Number));
      const at = a.findIndex((n, i) => n !== (b[i] ?? 0));
      expect(at === -1 || a[at] > (b[at] ?? 0)).toBe(true);
    }
  });

  test('the wheels asked for are those of the functions as the stack declares them', () => {
    // --platform and --python-version in deploy.sh name x86_64 and Python 3.12. A function
    // moved to another runtime or to arm64 needs the install command moved with it.
    const stack = fs.readFileSync(path.join(REPO, 'infra', 'lib', 'gateway-stack.ts'), 'utf-8');
    for (const d of ['provisioner', 'refresher']) {
      const at = stack.indexOf(`'gateway', '${d}'`);
      expect(at).toBeGreaterThan(0);
      const props = stack.slice(stack.lastIndexOf('new lambda.Function', at), stack.indexOf('});', at));
      expect(props).toContain('lambda.Runtime.PYTHON_3_12');
      expect(props).not.toMatch(/architecture\s*:/);
    }
  });
});
