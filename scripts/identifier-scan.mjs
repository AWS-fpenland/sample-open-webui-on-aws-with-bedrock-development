// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// Dependency-free scan for accidental deployment identifiers. It reads every
// file git tracks, whatever its type: documentation, code, JSON, YAML, lock
// files, scripts, and assets.
//
// Every pattern is anchored on its context (an ARN, an account field, a
// service hostname, a Region). There is deliberately no bare "12 digits"
// pattern: hashes, timestamps, and SVG coordinates hold such runs.

import { lstatSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { spawnSync } from 'node:child_process';

// Account IDs the sample uses in examples, tests, and offline synthesis.
export const placeholderAccountIds = ['000000000000', '111111111111', '123456789012'];

const notPlaceholderAccount = `(?!${placeholderAccountIds.join('|')})`;
// An optional quote, also as \" inside a JSON string.
const quote = '(?:\\\\?["\'`])?';
// A literal Region, as in us-east-1, eu-central-1, us-gov-west-1, cn-north-1.
const region = '(?:af|ap|ca|cn|eu|il|me|mx|sa|us)(?:-gov|-iso[a-z]?)?-[a-z]+-\\d';
// An interpolation that stands for one ARN field: ${AWS::Partition},
// ${Aws.PARTITION}, ${partition}, {partition}, $PARTITION.
const variable = '(?:\\$?\\{[^}\\n]*\\}|\\$\\w+)';
// The start of a DNS label. Not \b: a hyphen is a word boundary, and a
// pattern tried again after every hyphen of a long name is quadratic.
const labelStart = '(?<![a-z0-9-])';
// One ARN field: literal text and interpolations, in any mix.
const arnField = '(?:\\{[^}\\n]*\\}|[^:\\s{}])*';

// What follows a field that holds account IDs: one ID, or a list of them
// (JSON, YAML dashes, a shell array, space- or comma-separated), in which any
// ID that is not a placeholder is a finding.
const accountValue =
  '(?:'
  // 1234…, "1234…", and lists of nothing but IDs: [ "1234…", "1234…" ],
  // "- 1234…" lines, "1234… 1234…"
  + `(?:[\\[(]\\s*|-\\s+)?(?:${quote}\\d{12}${quote}(?:\\s*,\\s*|\\s+)(?:-\\s+)?)*?${quote}`
  // a bracketed list that also holds other values, such as ARNs
  + '|[\\[(][^\\])]{0,2000}?(?<=["\'`\\s,\\[(])'
  + `)${notPlaceholderAccount}\\d{12}(?![\\w.-])`;

export const identifierPatterns = [
  [
    'AWS account ID in an ARN/account field',
    new RegExp(
      '(?:'
        // arn:partition:service:region:account, each field literal or a variable
        + `arn:(?:aws[\\w-]*|${variable}):${arnField}:${arnField}:${notPlaceholderAccount}\\d{12}\\b`
        // account 1234…, account id: 1234…, "account": "1234…", ACCOUNT_ID='1234…',
        // \"Account\":\"1234…\" inside a JSON string, aws:SourceAccount, and the
        // other names such a field has: accounts, account_ids, OwnerId, owners
        + `|(?:account|owner)s?(?:[\\s_-]*ids?)?${quote}\\s*(?:[:=]\\s*)?${accountValue}`
        // an IAM principal: "AWS": "1234…", AWS: [ … ], new AccountPrincipal('1234…')
        + `|(?<![\\w.$-])${quote}AWS${quote}\\s*[:=]\\s*${accountValue}`
        + `|AccountPrincipal\\(\\s*${quote}${notPlaceholderAccount}\\d{12}\\b`
        + ')',
      'gi',
    ),
  ],
  [
    'AWS account ID in a service hostname',
    // An ECR registry, the account's console sign-in page, S3 Control.
    new RegExp(`(?<![A-Za-z0-9])${notPlaceholderAccount}\\d{12}\\.(?:dkr\\.ecr|signin\\.aws|s3-control)\\b`, 'gi'),
  ],
  [
    'AWS account ID in a resource name',
    // name-1234…-us-east-1, as CDK and many templates name a bucket.
    new RegExp(
      `(?<![A-Za-z0-9])${notPlaceholderAccount}\\d{12}-(?:${region}\\b|\\$?\\{[^}\\n]*region[^}\\n]*\\}|\\$\\w*region)`,
      'gi',
    ),
  ],
  ['CloudFront deployment hostname', /\b[a-z0-9]{10,}\.cloudfront\.net\b/gi],
  ['API Gateway deployment hostname', /\b[a-z0-9]{8,}\.execute-api\.[a-z0-9-]+\.amazonaws\.com\b/gi],
  [
    'Load balancer deployment hostname',
    // name-id.region.elb.amazonaws.com and name-id.elb.region.amazonaws.com; the
    // ID is 6 to 10 digits or 16 hexadecimal characters.
    new RegExp(
      `${labelStart}[a-z0-9][a-z0-9-]*-(?:\\d{6,10}|[0-9a-f]{16})\\.(?:${region}\\.elb|elb\\.${region})\\.amazonaws\\.com\\b`,
      'gi',
    ),
  ],
  [
    'Cognito hosted domain',
    new RegExp(`${labelStart}[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\\.auth(?:-fips)?\\.${region}\\.amazoncognito\\.com\\b`, 'gi'),
  ],
  [
    'AgentCore gateway hostname',
    // {gateway-id}.gateway.bedrock-agentcore.{region}.amazonaws.com
    new RegExp(`${labelStart}[a-z0-9][a-z0-9-]*\\.gateway\\.bedrock-agentcore\\.${region}\\.amazonaws\\.com\\b`, 'gi'),
  ],
  [
    'Cognito user-pool ID',
    // A Region, an underscore, and the nine letters and digits Cognito
    // generates. Generated IDs mix case and digits; a lower-case word after a
    // Region and an underscore (us-east-1_something) is not one.
    new RegExp(`\\b${region}_(?=[a-z]*[A-Z0-9])[A-Za-z0-9]{9}(?![A-Za-z0-9_])`, 'g'),
  ],
  [
    'Cognito app client ID',
    // On its field name only: clientId, client_id, OAUTH_CLIENT_ID, --client-id.
    // A generated ID is 26 lower-case letters and digits.
    /(?:client|CLIENT|Client)[\s_-]?(?:id|ID|Id)(?:\\?["'`])?(?:\s*[:=]\s*|\s+)(?:\\?["'`])?(?=[a-z]*\d)(?=\d*[a-z])[a-z0-9]{26}(?![A-Za-z0-9_-])/g,
  ],
];

// Values that are visibly not real: masked, redacted, or an alphabet run in
// place of a generated ID (name-abcdefghij).
function isPlaceholder(match) {
  return /(?:X{4,}|REDACTED|abcdefghij)/i.test(match);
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
