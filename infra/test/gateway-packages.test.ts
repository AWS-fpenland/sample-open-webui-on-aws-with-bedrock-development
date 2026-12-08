// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * The two gateway functions that carry their own Python packages are never
 * packaged without them.
 *
 * The packages are not in git. scripts/vendor-gateway-packages.sh installs
 * them from each directory's lock file and records what it installed in
 * `.vendored`; the Gateway stack reads that record and refuses to synthesize
 * a function whose directory has none, or one of another lock file
 * (lib/vendored-packages.ts). These tests run the real command against a
 * stand-in for pip, hold the stack's reading of the record to the command's,
 * and synthesize the real app with the record absent, stale and in place.
 */
import { spawnSync } from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

import { VENDOR_WHEELS, vendoredPackagesDir, vendoredPackagesProblem } from '../lib/vendored-packages';
import { VENDORED_DIRS, recordKey } from './gateway-packages-placeholder';
import { OFFLINE_ARGS, resourcesOfType, synthesize } from './offline';

const REPO = path.join(__dirname, '..', '..');
const COMMAND = 'scripts/vendor-gateway-packages.sh';
const [PROVISIONER, REFRESHER] = VENDORED_DIRS;

// Stands for pip, as in deploy-script.test.ts: a directory and its metadata
// for each `name==version` line of the -r file, into --target.
const PIP_STUB = `#!/bin/bash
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
// Anything that would reach AWS is recorded, and fails.
const AWS_STUB = '#!/bin/bash\necho "aws $*" >> "$STUB_LOG"\nexit 1\n';

interface Run { status: number | null; out: string; calls: string[]; dir: string }

/** The real command in a copy of the repository that holds the two lock files and nothing else. */
function vendor(args: string[] = [], opts: { dir?: string; pipRc?: number; pip?: boolean } = {}): Run {
  const dir = opts.dir ?? fs.mkdtempSync(path.join(os.tmpdir(), 'vendor-command-'));
  if (!opts.dir) {
    for (const d of ['bin', 'scripts', 'gateway/provisioner', 'gateway/refresher']) {
      fs.mkdirSync(path.join(dir, d), { recursive: true });
    }
    for (const d of ['gateway/provisioner', 'gateway/refresher']) {
      fs.copyFileSync(path.join(REPO, d, 'requirements.txt'), path.join(dir, d, 'requirements.txt'));
    }
    fs.copyFileSync(path.join(REPO, COMMAND), path.join(dir, COMMAND));
    fs.writeFileSync(path.join(dir, 'bin', 'aws'), AWS_STUB, { mode: 0o755 });
  }
  const pip = path.join(dir, 'bin', 'pip3');
  if (opts.pip === false) fs.rmSync(pip, { force: true });
  else fs.writeFileSync(pip, PIP_STUB, { mode: 0o755 });
  const log = path.join(dir, 'calls.log');
  fs.rmSync(log, { force: true });
  const r = spawnSync('bash', [path.join(dir, COMMAND), ...args], {
    encoding: 'utf-8',
    // Not the repository: the command finds its directories from its own path.
    cwd: os.tmpdir(),
    // No AWS_ variable, no profile and an empty home: nothing to sign a call with.
    env: {
      PATH: `${path.join(dir, 'bin')}:${process.env.PATH}`,
      HOME: dir,
      STUB_LOG: log,
      STUB_PIP_RC: String(opts.pipRc ?? 0),
    },
  });
  return {
    status: r.status,
    out: `${r.stdout}\n${r.stderr}`,
    calls: fs.existsSync(log) ? fs.readFileSync(log, 'utf-8').split('\n').filter(Boolean) : [],
    dir,
  };
}

describe('scripts/vendor-gateway-packages.sh installs the lock files beside the handlers', () => {
  const dirOf = (r: Run, d: string) => path.join(r.dir, 'gateway', d);

  test('with no argument: the provisioner only, hashes required, wheels only, as the function\'s platform', () => {
    const r = vendor();
    expect(r.status).toBe(0);
    expect(r.calls).toHaveLength(1);
    for (const flag of [
      'pip3 install', '--require-hashes', '--only-binary=:all:', '--no-compile', VENDOR_WHEELS,
      `-r ${path.join(dirOf(r, 'provisioner'), 'requirements.txt')}`,
    ]) {
      expect(r.calls[0]).toContain(flag);
    }
    expect(fs.existsSync(path.join(dirOf(r, 'provisioner'), 'boto3', 'version'))).toBe(true);
    expect(fs.existsSync(path.join(dirOf(r, 'refresher'), '.vendored'))).toBe(false);
  });

  test('--refresher: both, and a second run installs nothing', () => {
    const r = vendor(['--refresher']);
    expect(r.status).toBe(0);
    expect(r.calls).toHaveLength(2);
    expect(r.calls[1]).toContain(`-r ${path.join(dirOf(r, 'refresher'), 'requirements.txt')}`);
    expect(fs.existsSync(path.join(dirOf(r, 'refresher'), 'requests', 'version'))).toBe(true);
    const again = vendor(['--refresher'], { dir: r.dir });
    expect(again.status).toBe(0);
    expect(again.calls).toEqual([]);
    expect(again.out).toContain('already vendored');
  });

  test('it calls pip and nothing of AWS, with no credentials to call with', () => {
    const r = vendor(['--refresher']);
    expect(r.status).toBe(0);
    expect(r.calls.every((c) => c.startsWith('pip3 install'))).toBe(true);
    const text = fs.readFileSync(path.join(REPO, COMMAND), 'utf-8');
    const code = text.split('\n').filter((l) => !l.trimStart().startsWith('#')).join('\n');
    expect(code).not.toMatch(/\baws\b|\bnpx\b|\bcdk\b|\bcurl\b|AWS_/);
  });

  test('an argument it does not know stops it before any install', () => {
    const r = vendor(['--refesher']);
    expect(r.status).toBe(2);
    expect(r.out).toContain('Unknown argument: --refesher');
    expect(r.calls).toEqual([]);
  });

  test('a failed install stops it, and the record is not written', () => {
    const r = vendor([], { pipRc: 1 });
    expect(r.status).toBe(1);
    expect(r.out).toContain('Failed to vendor the provisioner packages');
    expect(fs.existsSync(path.join(dirOf(r, 'provisioner'), '.vendored'))).toBe(false);
    expect(vendoredPackagesProblem(dirOf(r, 'provisioner'))).toContain('no .vendored record');
  });

  test('the wheels it asks for are the ones the stack\'s check expects in the record', () => {
    const text = fs.readFileSync(path.join(REPO, COMMAND), 'utf-8');
    expect(text).toContain(`VENDOR_WHEELS=(${VENDOR_WHEELS})`);
  });

  test('deploy.sh calls it and holds no install of its own', () => {
    const text = fs.readFileSync(path.join(REPO, 'deploy.sh'), 'utf-8');
    expect(text).toContain(`"$SCRIPT_DIR/${COMMAND}"`);
    expect(text).not.toMatch(/pip3? install|--require-hashes|\.vendored/);
  });
});

describe('the stack reads the record as the command wrote it', () => {
  test('what the command left is accepted, for each directory', () => {
    const r = vendor(['--refresher']);
    for (const d of ['provisioner', 'refresher']) {
      const dir = path.join(r.dir, 'gateway', d);
      expect(vendoredPackagesProblem(dir)).toBeUndefined();
      expect(vendoredPackagesDir(dir, COMMAND)).toBe(dir);
    }
  });

  test('a lock file changed since is refused, until the command has run again', () => {
    const r = vendor();
    const dir = path.join(r.dir, 'gateway', 'provisioner');
    fs.writeFileSync(path.join(dir, 'requirements.txt'), 'boto3==2.0.0 \\\n    --hash=sha256:00\n');
    expect(vendoredPackagesProblem(dir)).toContain('another requirements.txt or platform');
    expect(vendor([], { dir: r.dir }).status).toBe(0);
    expect(vendoredPackagesProblem(dir)).toBeUndefined();
  });

  // The command installs again on each of these (deploy-script.test.ts): the stack refuses them.
  test.each([
    ['no record', null, 'no .vendored record'],
    ['only the key, no name', (k: string) => `${k}\n`, 'names no package'],
    ['a name that is gone, on a line with no newline', (k: string) => `${k}\nboto3\ngone`, 'gone, which is not there'],
    ['an empty line among the names', (k: string) => `${k}\n\nboto3\n`, 'an empty line'],
    ['the key of another platform', (k: string) => `${k.replace('x86_64', 'aarch64')}\nboto3\n`, 'another requirements.txt or platform'],
    ['the key of another lock file', (k: string) => `${'0'.repeat(64)}${k.slice(64)}\nboto3\n`, 'another requirements.txt or platform'],
    ['an empty record', () => '', 'another requirements.txt or platform'],
  ] as Array<[string, ((k: string) => string) | null, string]>)('a directory with %s is refused, and the message names the command', (_what, text, why) => {
    const r = vendor();
    const dir = path.join(r.dir, 'gateway', 'provisioner');
    const record = path.join(dir, '.vendored');
    const key = fs.readFileSync(record, 'utf-8').split('\n')[0];
    expect(key).toBe(recordKey(dir));
    if (text) fs.writeFileSync(record, text(key));
    else fs.rmSync(record);
    expect(vendoredPackagesProblem(dir)).toContain(why);
    expect(() => vendoredPackagesDir(dir, `${COMMAND} --refresher`)).toThrow(`Run ${COMMAND} --refresher from the repository root`);
  });

  test('a record with no newline after its last name is accepted, as the command accepts it', () => {
    const r = vendor();
    const dir = path.join(r.dir, 'gateway', 'provisioner');
    const record = path.join(dir, '.vendored');
    fs.writeFileSync(record, fs.readFileSync(record, 'utf-8').trimEnd());
    expect(vendoredPackagesProblem(dir)).toBeUndefined();
    expect(vendor([], { dir: r.dir }).calls).toEqual([]);
  });

  test('a directory with no lock file is refused', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'vendor-command-'));
    expect(vendoredPackagesProblem(dir)).toContain('no requirements.txt');
  });
});

describe('the synthesis refuses a function it would package without its packages', () => {
  /** Runs `during` with the directory's record replaced (or absent, for null), then puts it back. */
  function withRecord<T>(dir: string, text: string | null, during: () => T): T {
    const record = path.join(dir, '.vendored');
    const kept = fs.readFileSync(record, 'utf-8');
    try {
      if (text === null) fs.rmSync(record);
      else fs.writeFileSync(record, text);
      return during();
    } finally {
      fs.writeFileSync(record, kept);
    }
  }
  const REFRESH = ['-c', 'enableModelRefresh=true'];
  const functionsOf = (handlerDir: string, s: ReturnType<typeof synthesize>) =>
    resourcesOfType(s.templates['OpenWebUI-Gateway'], 'AWS::Lambda::Function')
      .filter(({ id }) => id.startsWith(handlerDir));

  test('no record in gateway/provisioner: refused, and the message names the command', () => {
    const s = withRecord(PROVISIONER, null, () => synthesize(OFFLINE_ARGS));
    expect(s.status).not.toBe(0);
    expect(s.output).toContain('gateway/provisioner cannot be packaged');
    expect(s.output).toContain('no .vendored record');
    expect(s.output).toContain(`Run ${COMMAND} from the repository root`);
    expect(s.templates).toEqual({});
  }, 240_000);

  test('a record of another lock file in gateway/provisioner: refused', () => {
    const stale = `${'0'.repeat(64)} ${VENDOR_WHEELS}\nboto3\n`;
    const s = withRecord(PROVISIONER, stale, () => synthesize(OFFLINE_ARGS));
    expect(s.status).not.toBe(0);
    expect(s.output).toContain('gateway/provisioner cannot be packaged');
    expect(s.output).toContain('the packages are stale');
    expect(s.output).toContain(`Run ${COMMAND} from the repository root`);
  }, 240_000);

  test('the refresher on and no record in gateway/refresher: refused, and the message names the command with --refresher', () => {
    const s = withRecord(REFRESHER, null, () => synthesize([...OFFLINE_ARGS, ...REFRESH]));
    expect(s.status).not.toBe(0);
    expect(s.output).toContain('gateway/refresher cannot be packaged');
    expect(s.output).toContain(`Run ${COMMAND} --refresher from the repository root`);
  }, 240_000);

  test('the refresher off: its directory is not packaged, so its record is not asked for', () => {
    const s = withRecord(REFRESHER, null, () => synthesize(OFFLINE_ARGS));
    expect(s.status).toBe(0);
    expect(functionsOf('TargetProvisioner', s)).toHaveLength(1);
    expect(functionsOf('ModelRefresher', s)).toHaveLength(0);
  }, 240_000);

  test('both records in place, the refresher on: synthesizes, with both functions', () => {
    const s = synthesize([...OFFLINE_ARGS, ...REFRESH]);
    expect(s.output).toContain('Successfully synthesized');
    expect(s.status).toBe(0);
    expect(functionsOf('TargetProvisioner', s)).toHaveLength(1);
    expect(functionsOf('ModelRefresher', s)).toHaveLength(1);
  }, 240_000);
});
