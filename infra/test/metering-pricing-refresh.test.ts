// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// One setting of the metering stack, held on the template the REAL
// composition root (bin/app.ts) synthesizes with metering on: a pricing
// refresh the admin API starts is one run, because the refresher's
// asynchronous invocations are not retried.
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

describe('the pricing refresher asynchronous invocation', () => {
  useConsolePlaceholder();

  let resources: Record<string, Resource>;
  beforeAll(() => {
    resources = synthMetering();
  }, 240_000);

  const ofType = (type: string) => Object.entries(resources).filter(([, r]) => r.Type === type);

  test('a pricing refresh asked for once runs once', () => {
    const refresher = ofType('AWS::Lambda::Function').filter(
      ([, r]) => r.Properties.FunctionName === 'open-webui-metering-pricing-refresher',
    );
    expect(refresher).toHaveLength(1);
    const configs = ofType('AWS::Lambda::EventInvokeConfig')
      .map(([, r]) => r.Properties)
      .filter((c) => c.FunctionName?.Ref === refresher[0][0]);
    expect(configs).toEqual([
      { FunctionName: { Ref: refresher[0][0] }, MaximumRetryAttempts: 0, Qualifier: '$LATEST' },
    ]);
  });
});
