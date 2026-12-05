// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * deploy.sh runs nothing of what it is told, installs the lock file and
 * bootstraps only when the account needs it; scripts/set-quota.sh shows what
 * the admin API answered.
 *
 * The deploy.sh tests run the script's own text (its helpers, and the part
 * from "CDK dependencies" to the console build) under bash against stand-ins
 * for aws, npm and npx that record their calls. The set-quota.sh tests run
 * the script with the real curl against a server on this machine.
 */
import { spawn, spawnSync } from 'child_process';
import * as fs from 'fs';
import * as http from 'http';
import * as os from 'os';
import * as path from 'path';

const REPO = path.join(__dirname, '..', '..');
const SCRIPT = fs.readFileSync(path.join(REPO, 'deploy.sh'), 'utf-8');
const CODE = SCRIPT.split('\n').filter((l) => !l.trimStart().startsWith('#')).join('\n');
const part = (from: string, to: string) => {
  const [a, b] = [SCRIPT.indexOf(from), SCRIPT.indexOf(to)];
  if (a < 0 || b < a) throw new Error(`deploy.sh has no text from "${from}" to "${to}"`);
  return SCRIPT.slice(a, b);
};
// aws_cmd, export_aws_credentials, prompt and prompt_select.
const HELPERS = part('aws_cmd() {', 'confirm() {');
// npm ci, the bootstrap functions and the bootstrap step.
const BOOTSTRAP = part('# ── CDK dependencies', '# ── Build the metering admin console SPA');
const REAL_TEMPLATE = path.join(REPO, 'infra', 'node_modules', 'aws-cdk', 'lib', 'api', 'bootstrap', 'bootstrap-template.yaml');

const STUBS: Record<string, string> = {
  aws: `#!/bin/bash
echo "aws $*" >> "$STUB_LOG"
case "$*" in
  # The real CLI prints lines of the form: export AWS_ACCESS_KEY_ID=value (no quotes).
  *"configure export-credentials"*) printf '%s' "$STUB_CREDS";;
  *"ssm get-parameter"*)
    case "\${STUB_BOOTSTRAP:-missing}" in
      missing) echo "An error occurred (ParameterNotFound) when calling the GetParameter operation" >&2; exit 254;;
      denied)  echo "An error occurred (AccessDeniedException) when calling the GetParameter operation" >&2; exit 254;;
      *)       echo "$STUB_BOOTSTRAP";;
    esac;;
  *) echo "unexpected aws call: $*" >&2; exit 97;;
esac
`,
  // The pinned CLI's bootstrap template, as far as the script reads it: the
  // version sits under the resource CdkBootstrapVersion, after another Value.
  npx: `#!/bin/bash
echo "npx $*" >> "$STUB_LOG"
if [ "$1" = "cdk" ] && [ "$2" = "bootstrap" ] && [ "$3" = "--show-template" ]; then
  [ "\${STUB_CLI_BOOTSTRAP:-34}" = none ] && exit 1
  [ "$STUB_CLI_BOOTSTRAP" = real ] && exec cat "$STUB_REAL_TEMPLATE"
  printf 'Resources:\\n  Other:\\n    Properties:\\n      Value: "7"\\n  CdkBootstrapVersion:\\n    Type: AWS::SSM::Parameter\\n    Properties:\\n      Type: String\\n      Value: "%s"\\nOutputs:\\n  BootstrapVersion:\\n    Value: "99"\\n' "\${STUB_CLI_BOOTSTRAP:-34}"
fi
exit 0
`,
  npm: '#!/bin/bash\necho "npm $*" >> "$STUB_LOG"\nexit "${STUB_NPM_RC:-0}"\n',
};

interface Run { status: number | null; out: string; calls: string[]; dir: string; stored: string; env: Record<string, string> }

/**
 * Runs `body` under bash after the script's helpers, in a new directory that
 * holds the stand-ins. `typed` is what the operator types, one answer a line.
 * What the body leaves in $VALUE comes back as `stored`, and its AWS_*
 * environment as `env`.
 */
function sh(body: string, opts: { typed?: string[]; env?: Record<string, string>; files?: Record<string, string> } = {}): Run {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'deploy-input-'));
  fs.mkdirSync(path.join(dir, 'bin'));
  fs.mkdirSync(path.join(dir, 'infra'));
  for (const [name, text] of Object.entries(STUBS)) fs.writeFileSync(path.join(dir, 'bin', name), text, { mode: 0o755 });
  for (const [name, text] of Object.entries(opts.files ?? {})) fs.writeFileSync(path.join(dir, name), text);
  const log = path.join(dir, 'calls.log');
  const text = [
    'set -euo pipefail',
    "RED=''; GREEN=''; YELLOW=''; CYAN=''; BOLD=''; NC=''",
    'log() { echo "$*"; }; info() { echo "$*"; }; warn() { echo "$*"; }; err() { echo "$*" >&2; }; header() { echo "== $*"; }',
    'SCRIPT_DIR=$1; INFRA_DIR=$1/infra; cd "$1"',
    'AWS_PROFILE=${TEST_PROFILE:-}; AWS_REGION=us-east-1; ACCOUNT_ID=111111111111',
    'SKIP_CONFIRM=${TEST_YES:-false}; CDK="npx cdk"; CDK_PROFILE_ARGS=()',
    'SKIP_CDK_BOOTSTRAP=${TEST_SKIP_BOOTSTRAP:-false}; SKIP_CDK_DEPLOY=${TEST_SKIP_DEPLOY:-false}; FORCE_CDK_BOOTSTRAP=${TEST_FORCE:-false}',
    'VALUE=${TEST_VALUE:-}',
    HELPERS,
    body,
    'printf "%s" "$VALUE" > "$SCRIPT_DIR/stored"',
    '{ env | grep "^AWS_" || true; } > "$SCRIPT_DIR/aws-env"',
    'echo "reached the end"',
  ].join('\n');
  const r = spawnSync('bash', ['-c', text, 'deploy-input', dir], {
    encoding: 'utf-8',
    input: (opts.typed ?? []).map((l) => `${l}\n`).join(''),
    env: { PATH: `${path.join(dir, 'bin')}:${process.env.PATH}`, HOME: dir, STUB_LOG: log, STUB_REAL_TEMPLATE: REAL_TEMPLATE, ...opts.env },
  });
  const read = (name: string) => (fs.existsSync(path.join(dir, name)) ? fs.readFileSync(path.join(dir, name), 'utf-8') : '');
  return {
    status: r.status,
    out: `${r.stdout}\n${r.stderr}`,
    calls: read('calls.log').split('\n').filter(Boolean),
    dir,
    stored: read('stored'),
    env: Object.fromEntries(read('aws-env').split('\n').filter(Boolean).map((l) => [l.slice(0, l.indexOf('=')), l.slice(l.indexOf('=') + 1)])),
  };
}
// Each hostile text would leave a file in the run's directory, or in infra, if any part of it ran.
const ran = (r: Run) => [r.dir, path.join(r.dir, 'infra')].flatMap((d) => fs.readdirSync(d)).filter((f) => f.startsWith('RAN'));
/** The real script, as far as it gets without AWS. */
const script = (...args: string[]) => {
  const r = spawnSync('bash', [path.join(REPO, 'deploy.sh'), ...args, '--env-file', path.join(os.tmpdir(), 'no-such-env-file')], {
    encoding: 'utf-8', env: { PATH: process.env.PATH, HOME: os.tmpdir() },
  });
  return { status: r.status, out: `${r.stdout}\n${r.stderr}` };
};

describe('deploy.sh runs nothing of what it is told: answers, values it was given and exported credentials are text', () => {
  const HOSTILE = [
    ['a command substitution', 'x$(touch RAN-1)y'],
    ['backticks', 'x`touch RAN-2`y'],
    ['a double quote that ends the assignment', 'x"; touch RAN-3; echo "y'],
    // Under the old eval this one ran nothing either; it lost its backslash, which the stored value shows.
    ['a single quote and a backslash', "x'; touch RAN-4; \\$(touch RAN-5) 'y"],
  ];
  const OPTIONS = 'us-east-1 us-east-2 us-west-1 us-west-2 eu-west-1 eu-central-1 ap-southeast-1';

  test('the script has no eval left', () => {
    expect(CODE).not.toMatch(/\beval\b/);
  });

  test.each(HOSTILE)('%s typed at a prompt with no value yet is stored as typed', (_what, text) => {
    const r = sh('prompt VALUE "Application domain" ""', { typed: [text] });
    expect(ran(r)).toEqual([]);
    expect(r.status).toBe(0);
    expect(r.stored).toBe(text);
  });

  test.each(HOSTILE)('%s typed at a prompt that shows a value is stored as typed', (_what, text) => {
    const r = sh('prompt VALUE "Fargate CPU" "512"', { typed: [text] });
    expect(ran(r)).toEqual([]);
    expect(r.status).toBe(0);
    expect(r.stored).toBe(text);
  });

  test('an empty answer keeps the value shown', () => {
    expect(sh('prompt VALUE "Fargate CPU" "512"', { typed: [''] }).stored).toBe('512');
  });

  test.each(HOSTILE)('%s as a value the script was given is kept as written when --yes answers for it', (_what, text) => {
    const env = { TEST_YES: 'true', TEST_VALUE: text };
    for (const body of ['prompt VALUE "Application domain" ""', `prompt_select VALUE "Region" ${OPTIONS}`]) {
      const r = sh(body, { env });
      expect(ran(r)).toEqual([]);
      expect(r.status).toBe(0);
      expect(r.stored).toBe(text);
    }
  });

  test.each([
    ['a command substitution', 'a[$(touch RAN-6)]'],
    ['text', 'us-east-1'],
    ['a number past the last choice', '8'],
    ['a number past the last choice that is no octal number', '08'],
    ['zero', '0'],
  ])('a choice from a list takes a number of the list: %s stops and runs nothing', (_what, choice) => {
    const r = sh(`prompt_select VALUE "Region" ${OPTIONS}`, { typed: [choice] });
    expect(ran(r)).toEqual([]);
    expect(r.status).not.toBe(0);
    expect(r.out).toContain('Not one of the choices 1 to 7');
    expect(r.out).not.toContain('reached the end');
  });

  test.each([['04', 'us-west-2'], ['7', 'ap-southeast-1'], ['', 'us-east-1']])(
    'a choice from a list is the option of that number: "%s"',
    (choice, option) => {
      const r = sh(`prompt_select VALUE "Region" ${OPTIONS}`, { typed: [choice] });
      expect(r.status).toBe(0);
      expect(r.stored).toBe(option);
    },
  );

  test('exported credentials are read as lines, not run: the three values are exported as written', () => {
    const creds = [
      'export AWS_ACCESS_KEY_ID=stand-in-key-id',
      'export AWS_SECRET_ACCESS_KEY=secret$(touch RAN-7)`touch RAN-8`"; touch RAN-9; "',
      'export AWS_SESSION_TOKEN=token=with=equals\r',
      'touch RAN-10',
      'export PATH=/nowhere',
      'export AWS_DEFAULT_REGION=$(touch RAN-11)',
      '',
    ].join('\n');
    const r = sh('export_aws_credentials', { env: { TEST_PROFILE: 'work', STUB_CREDS: creds } });
    expect(ran(r)).toEqual([]);
    expect(r.status).toBe(0);
    expect(r.calls).toEqual(['aws --profile work configure export-credentials --format env']);
    expect(r.env).toMatchObject({
      AWS_ACCESS_KEY_ID: 'stand-in-key-id',
      AWS_SECRET_ACCESS_KEY: 'secret$(touch RAN-7)`touch RAN-8`"; touch RAN-9; "',
      AWS_SESSION_TOKEN: 'token=with=equals',
      AWS_PROFILE: 'work',
    });
    // A name that is not a credential is not taken from that text.
    expect(r.env.AWS_DEFAULT_REGION).toBeUndefined();
  });

  test('credentials the shell already held do not outlive the profile\'s: a token it did not export is gone', () => {
    const r = sh('export_aws_credentials', {
      env: {
        TEST_PROFILE: 'work',
        STUB_CREDS: 'export AWS_ACCESS_KEY_ID=stand-in-key-id\nexport AWS_SECRET_ACCESS_KEY=stand-in-secret\n',
        AWS_SESSION_TOKEN: 'of-another-session', AWS_ACCESS_KEY_ID: 'of-another-session',
      },
    });
    expect(r.status).toBe(0);
    expect(r.env.AWS_ACCESS_KEY_ID).toBe('stand-in-key-id');
    expect(r.env.AWS_SESSION_TOKEN).toBeUndefined();
  });

  test('exported credentials with no access key stop the script', () => {
    const r = sh('export_aws_credentials', { env: { TEST_PROFILE: 'work', STUB_CREDS: 'export AWS_SESSION_TOKEN=only\n' } });
    expect(r.status).not.toBe(0);
    expect(r.out).toContain('hold no access key');
    expect(r.out).not.toContain('reached the end');
  });

  test('without a profile nothing is exported and the AWS CLI is not asked', () => {
    const r = sh('export_aws_credentials', { env: { AWS_ACCESS_KEY_ID: 'of-the-shell' } });
    expect(r.status).toBe(0);
    expect(r.calls).toEqual([]);
    expect(r.env.AWS_ACCESS_KEY_ID).toBe('of-the-shell');
  });
});

describe('deploy.sh installs the lock file and bootstraps only when the account needs it', () => {
  const boot = (env: Record<string, string> = {}, files: Record<string, string> = {}) => sh(BOOTSTRAP, { env, files });
  const bootstraps = (r: Run) => r.calls.filter((c) => c.startsWith('npx cdk bootstrap aws://'));
  const reads = (r: Run) => r.calls.filter((c) => c.includes('ssm get-parameter'));
  const QUALIFIER = '{"context": {"@aws-cdk/core:bootstrapQualifier": "team1"}}';

  test('the infra dependencies come from the lock file, once, before cdk bootstrap', () => {
    const r = boot();
    expect(r.status).toBe(0);
    expect(r.calls.filter((c) => c.startsWith('npm '))).toEqual(['npm ci --loglevel=error']);
    expect(r.calls.findIndex((c) => c.startsWith('npm ci'))).toBeLessThan(r.calls.findIndex((c) => c.startsWith('npx cdk')));
    // Nowhere in the script, the console's build included; and the install is before the deploy step.
    expect(CODE).not.toMatch(/\bnpm (install|i)\b/);
    expect(SCRIPT.indexOf('npm ci --loglevel=error')).toBeLessThan(SCRIPT.indexOf('header "CDK Deploy"'));
  });

  test('npm ci failing stops before any bootstrap', () => {
    const r = boot({ STUB_NPM_RC: '1' });
    expect(r.status).not.toBe(0);
    expect(r.out).toContain('npm ci failed');
    expect(r.calls.filter((c) => c.startsWith('npx') || c.startsWith('aws'))).toEqual([]);
    expect(r.out).not.toContain('reached the end');
  });

  test('a run that calls no CDK (--env-only) installs nothing, reads nothing and bootstraps nothing', () => {
    const r = boot({ TEST_SKIP_BOOTSTRAP: 'true', TEST_SKIP_DEPLOY: 'true' });
    expect(r.status).toBe(0);
    expect(r.calls).toEqual([]);
    expect(CODE).toMatch(/--env-only\)\s+ENV_ONLY=true; SKIP_CDK_DEPLOY=true; SKIP_CDK_BOOTSTRAP=true;/);
  });

  test('the version is read from the template of the CLI the lock file installs', () => {
    const real = /\n  CdkBootstrapVersion:\n(?: {4}.*\n)*? {6}Value: ['"](\d+)['"]/.exec(fs.readFileSync(REAL_TEMPLATE, 'utf-8'));
    expect(real).not.toBeNull();
    const r = boot({ STUB_CLI_BOOTSTRAP: 'real', STUB_BOOTSTRAP: '1' });
    expect(r.status).toBe(0);
    expect(r.out).toContain(`is at version 1; the pinned CLI brings ${real![1]}.`);
  });

  test.each([
    ['infra/cdk.json', 'infra/cdk.json', QUALIFIER],
    ['infra/cdk.context.json', 'infra/cdk.context.json', '{"@aws-cdk/core:bootstrapQualifier": "team1"}'],
    ['~/.cdk.json', '.cdk.json', QUALIFIER],
  ])('a qualifier set in %s is the one whose version is read', (_what, file, content) => {
    const r = boot({ STUB_BOOTSTRAP: '34' }, { [file]: content });
    expect(r.status).toBe(0);
    expect(reads(r)).toHaveLength(1);
    expect(reads(r)[0]).toContain('--name /cdk-bootstrap/team1/version ');
    expect(bootstraps(r)).toEqual([]);
  });

  test.each([
    ['two files that name different qualifiers', { 'infra/cdk.json': QUALIFIER, '.cdk.json': QUALIFIER.replace('team1', 'team2') }],
    ['a context file that is not JSON', { 'infra/cdk.context.json': '{' }],
    ['a qualifier that is not one', { 'infra/cdk.json': QUALIFIER.replace('team1', 'a/../b') }],
  ])('%s: no read, and the account is bootstrapped as before', (_what, files: Record<string, string>) => {
    const r = boot({ STUB_BOOTSTRAP: '34' }, files);
    expect(r.status).toBe(0);
    expect(reads(r)).toEqual([]);
    expect(bootstraps(r)).toHaveLength(1);
  });

  test.each([['at the version the pinned CLI brings', '34'], ['above it', '100']])(
    'an account %s is not bootstrapped: one read',
    (_what, account) => {
      const r = boot({ STUB_BOOTSTRAP: account });
      expect(r.status).toBe(0);
      expect(reads(r)).toEqual(['aws --region us-east-1 ssm get-parameter --name /cdk-bootstrap/hnb659fds/version --query Parameter.Value --output text']);
      expect(bootstraps(r)).toEqual([]);
      expect(r.out).toContain(`is at version ${account} (the pinned CLI brings 34): not run`);
      expect(r.out).toContain('reached the end');
    },
  );

  test('the read is made with the profile the script was given', () => {
    const r = boot({ STUB_BOOTSTRAP: '34', TEST_PROFILE: 'work' });
    expect(reads(r)).toHaveLength(1);
    expect(reads(r)[0]).toMatch(/^aws --profile work --region us-east-1 ssm get-parameter /);
  });

  test.each([
    ['below the version the pinned CLI brings', '33', '34'],
    ['below it by digits, not by text', '9', '34'],
    ['with no bootstrap version', 'missing', '34'],
    ['whose version cannot be read', 'denied', '34'],
    ['whose version is not a number', 'None', '34'],
    ['whose version is a number and more', '34 $(touch RAN-12)', '34'],
    ['read by a CLI that names no version', '34', 'none'],
    ['read by a CLI whose version is not a number', '34', 'x'],
  ])('an account %s is bootstrapped', (_what, account, cli) => {
    const r = boot({ STUB_BOOTSTRAP: account, STUB_CLI_BOOTSTRAP: cli });
    expect(ran(r)).toEqual([]);
    expect(r.status).toBe(0);
    expect(bootstraps(r)).toEqual(['npx cdk bootstrap aws://111111111111/us-east-1']);
    expect(r.out).toContain('reached the end');
  });

  test('--bootstrap runs it on an account that is up to date, without the read', () => {
    const r = boot({ TEST_FORCE: 'true', STUB_BOOTSTRAP: '34' });
    expect(r.status).toBe(0);
    expect(reads(r)).toEqual([]);
    expect(bootstraps(r)).toHaveLength(1);
  });

  test('--skip-bootstrap neither reads nor runs it, on an account that has none, and still installs for the deploy', () => {
    const r = boot({ TEST_SKIP_BOOTSTRAP: 'true', STUB_BOOTSTRAP: 'missing' });
    expect(r.status).toBe(0);
    expect(r.calls).toEqual(['npm ci --loglevel=error']);
  });

  test.each([['--skip-bootstrap'], ['--env-only'], ['--skip-cdk']])('--bootstrap and %s exclude each other', (flag) => {
    const r = script('--bootstrap', flag);
    expect(r.status).not.toBe(0);
    expect(r.out).toContain('--bootstrap excludes --skip-bootstrap, --env-only and --skip-cdk');
  });

  test('the commands printed at the end name --skip-bootstrap only when this run had it', () => {
    expect(CODE).not.toMatch(/deploy\.sh --skip-bootstrap/);
    expect(CODE).toContain('[[ "$SKIP_CDK_BOOTSTRAP" == "true" && "$ENV_ONLY" != "true" ]] && QUICK_BOOTSTRAP=(--skip-bootstrap)');
  });

  test('the guide and the help name what the script reads and both flags', () => {
    const guide = fs.readFileSync(path.join(REPO, 'docs', 'AWS_DEPLOYMENT_GUIDE.md'), 'utf-8');
    // The default qualifier and the context key are the script's own words.
    const qualifier = /print\("([a-z0-9]+)"\)/.exec(SCRIPT)![1];
    expect(SCRIPT).toContain('"/cdk-bootstrap/$1/version"');
    expect(guide).toContain(`/cdk-bootstrap/${qualifier}/version`);
    const key = /KEY = "([^"]+)"/.exec(SCRIPT)![1];
    expect(guide).toContain(key);
    const help = script('--help');
    expect(help.status).toBe(0);
    for (const flag of ['--bootstrap', '--skip-bootstrap']) {
      expect(guide).toContain(`\`${flag}\``);
      expect(help.out).toMatch(new RegExp(`^  ${flag} `, 'm'));
    }
    expect(guide).not.toContain('bootstraps the target account/region unless skipped');
  });
});

describe('scripts/set-quota.sh shows what the admin API answered', () => {
  // The real curl, kept to this machine: no proxy, and no ~/.curlrc of the person running the tests.
  const CURL_ENV = {
    ...process.env, NO_PROXY: '127.0.0.1', no_proxy: '127.0.0.1',
    HOME: fs.mkdtempSync(path.join(os.tmpdir(), 'set-quota-')),
  };
  // Stands for the admin API: answers every request with the status and body given.
  async function quota(status: number, body: string, args: string[]) {
    const seen: { method?: string; url?: string; auth?: string; sent: string }[] = [];
    const server = http.createServer((req, res) => {
      let sent = '';
      req.on('data', (d) => { sent += d; });
      req.on('end', () => {
        seen.push({ method: req.method, url: req.url, auth: req.headers.authorization, sent });
        res.writeHead(status, { 'Content-Type': 'application/json' });
        res.end(body);
      });
    });
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
    const { port } = server.address() as { port: number };
    try {
      return await new Promise<{ code: number | null; stdout: string; stderr: string; seen: typeof seen }>((resolve) => {
        const child = spawn('bash', [path.join(REPO, 'scripts', 'set-quota.sh'), ...args,
          '--api', `http://127.0.0.1:${port}`, '--token', 'stand-in-token'], { env: CURL_ENV });
        let stdout = ''; let stderr = '';
        child.stdout.on('data', (d) => { stdout += d; });
        child.stderr.on('data', (d) => { stderr += d; });
        child.on('close', (code) => resolve({ code, stdout, stderr, seen }));
      });
    } finally {
      server.close();
    }
  }
  const CALLS: [string, string[], string, string, string][] = [
    ['policy (write)', ['policy', 'GROUP#power-users', '--hard', '25'], 'PUT', '/policy/GROUP%23power-users', '{"hard_limit_usd": 25}'],
    ['policy (read)', ['policy', 'DEFAULT'], 'GET', '/policy/DEFAULT', ''],
    ['usage', ['usage', 'sub-1', '--window', '2026-01'], 'GET', '/usage/sub-1?window=2026-01', ''],
    ['override', ['override', 'sub-1', '--hard', '20'], 'POST', '/override', '{"sub": "sub-1", "hard_limit_usd": 20}'],
    ['reset', ['reset', 'sub-1'], 'POST', '/counter-reset', '{"sub": "sub-1"}'],
  ];

  test.each(CALLS)('%s: a 400 that names the field is printed on stderr, and the exit is not 0', async (_n, args, method, url, sent) => {
    const body = '{"error": "hard_limit_usd must be a number"}';
    const r = await quota(400, body, args);
    // The request is the one the script always sent.
    expect(r.seen).toEqual([{ method, url, auth: 'Bearer stand-in-token', sent }]);
    expect(r.code).toBe(22);
    expect(r.stderr).toContain('HTTP 400');
    expect(r.stderr).toContain(body);
    expect(r.stdout).toBe('');
    expect(r.stderr).not.toContain('stand-in-token');
  });

  test.each(CALLS)('%s: a 409 from a busy counter is printed with its estimates_closed', async (_n, args) => {
    const body = '{"error": "counter busy", "estimates_closed": 3}';
    const r = await quota(409, body, args);
    expect(r.code).toBe(22);
    expect(r.stderr).toContain('HTTP 409');
    expect(r.stderr).toContain(body);
    expect(r.stdout).toBe('');
  });

  test.each(CALLS)('%s: a 200 prints the answer on stdout as before, and nothing on stderr', async (_n, args) => {
    const body = '{"ok": true}';
    const r = await quota(200, body, args);
    expect(r.code).toBe(0);
    expect(r.stdout).toBe(`${body}\n`);
    expect(r.stderr).toBe('');
  });

  test('a 500 is printed the same way', async () => {
    const r = await quota(500, '{"message": "Internal Server Error"}', ['usage', 'sub-1']);
    expect(r.code).toBe(22);
    expect(r.stderr).toContain('HTTP 500\n{"message": "Internal Server Error"}');
  });

  test('no answer at all: curl\'s own message and status', async () => {
    // A port that was just open and is closed again.
    const closed = http.createServer();
    await new Promise<void>((resolve) => closed.listen(0, '127.0.0.1', resolve));
    const { port } = closed.address() as { port: number };
    await new Promise((resolve) => closed.close(resolve));
    const r = await new Promise<{ code: number | null; stderr: string }>((resolve) => {
      const child = spawn('bash', [path.join(REPO, 'scripts', 'set-quota.sh'), 'usage', 'sub-1',
        '--api', `http://127.0.0.1:${port}`, '--token', 'stand-in-token'], { env: CURL_ENV });
      let stderr = '';
      child.stderr.on('data', (d) => { stderr += d; });
      child.on('close', (code) => resolve({ code, stderr }));
    });
    expect(r.code).toBe(7);
    expect(r.stderr).toContain('curl');
  });
});

