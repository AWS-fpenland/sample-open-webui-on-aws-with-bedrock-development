// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// Two settings of the metering stack, held on the template the REAL
// composition root (bin/app.ts) synthesizes with metering on:
//
//  1. A group counter does not get a ledger row twice when a stream batch
//     fails part-way: the rollup's mapping reports batch item failures.
//  2. The reconciler is told which Region's billed usage it compares.
//
// Credential-free: lookups are off and the one value the network stack would
// look up, the CloudFront prefix list id, is passed as context (cdk.json).

import { execFileSync } from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

import { useConsolePlaceholder } from './console-placeholder';

const INFRA_DIR = path.join(__dirname, '..');
const OFFLINE_ARGS = [
  '--no-lookups',
  '-c', 'cloudfrontPrefixListId=pl-3b927c52',
];

type Resource = {
  Type: string;
  Properties: Record<string, any>;
};

function synthMetering(): Record<string, Resource> {
  const outDir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-metering-test-'));
  try {
    execFileSync(
      'npx',
      ['cdk', 'synth', '--quiet', '--output', outDir, ...OFFLINE_ARGS, '-c', 'metering=on'],
      { cwd: INFRA_DIR, stdio: ['ignore', 'pipe', 'pipe'], timeout: 180_000 },
    );
    return JSON.parse(fs.readFileSync(path.join(outDir, 'OpenWebUI-Metering.template.json'), 'utf-8')).Resources;
  } finally {
    fs.rmSync(outDir, { recursive: true, force: true });
  }
}

describe('the rollup mapping and the reconciler environment', () => {
  useConsolePlaceholder();

  let resources: Record<string, Resource>;
  beforeAll(() => {
    resources = synthMetering();
  }, 240_000);

  const ofType = (type: string) => Object.entries(resources).filter(([, r]) => r.Type === type);

  // A ledger row is added to its group counter once when a batch fails
  // part-way: the mapping takes the handler's first failed record and
  // retries from it (metering/rollup/index.py returns batchItemFailures).
  test('the rollup mapping retries from the first failed record, not the whole batch', () => {
    const rollup = ofType('AWS::Lambda::Function').filter(
      ([, r]) => r.Properties.FunctionName === 'open-webui-metering-rollup',
    );
    expect(rollup).toHaveLength(1);
    const mappings = ofType('AWS::Lambda::EventSourceMapping').filter(
      ([, r]) => r.Properties.FunctionName?.Ref === rollup[0][0],
    );
    expect(mappings).toHaveLength(1);
    const mapping = mappings[0][1].Properties;
    expect(mapping.FunctionResponseTypes).toEqual(['ReportBatchItemFailures']);
    // A batch whose invocation ends without an answer is still halved.
    expect(mapping.BisectBatchOnFunctionError).toBe(true);
    expect(mapping.MaximumRetryAttempts).toBe(3);
  });

  // The reconciler is told the Region whose usage it compares.
  test('the reconciler compares the usage of the stack Region', () => {
    const reconciler = ofType('AWS::Lambda::Function').filter(
      ([, r]) => r.Properties.FunctionName === 'open-webui-metering-reconciler',
    );
    expect(reconciler).toHaveLength(1);
    expect(reconciler[0][1].Properties.Environment.Variables.MANTLE_REGION).toEqual({ Ref: 'AWS::Region' });
  });
});
