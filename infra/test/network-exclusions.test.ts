// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// `vpcBlockPublicAccessExclusions` (lib/network-settings.ts): off, the
// application has no stack of exclusions; on, it has one that excludes the
// load balancer's private subnets, keeps the exclusions, and is deployed
// before the stack that makes the CloudFront VPC origin. Read from the REAL
// composition root (bin/app.ts) and from the manifest `cdk deploy` takes its
// order from.

import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

import { checkedVpcBlockPublicAccessExclusions } from '../lib/network-settings';
import { ADDRESS_ARGS, CREDENTIAL_FREE_ARGS, IMAGE_ARGS, OFFLINE_ARGS, Synthesis, resourcesOfType, synthesize } from './offline';

const ARGS = [...OFFLINE_ARGS, '-c', 'metering=off'];
const ON = ['-c', 'vpcBlockPublicAccessExclusions=on'];
const TIMEOUT = 240_000;

function synth(args: string[]): Synthesis {
  const s = synthesize(args);
  if (s.status !== 0) throw new Error(s.output);
  return s;
}

/** Synthesizes with a deploy.config.json of this content. */
function withConfigFile(content: Record<string, unknown>, extra: string[]): Synthesis {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-exclusions-test-'));
  try {
    const file = path.join(dir, 'deploy.config.json');
    fs.writeFileSync(file, JSON.stringify(content));
    return synth([...CREDENTIAL_FREE_ARGS, ...IMAGE_ARGS, ...ADDRESS_ARGS,
      '-c', `deployConfig=${file}`, '-c', 'metering=off', ...extra]);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

describe.each([
  ['the default deployment', 'OpenWebUI-', [] as string[]],
  ['a named environment', 'OpenWebUI-Dev-', ['-c', 'environment=dev']],
])('%s', (_name, prefix, environment) => {
  let off: Synthesis;
  let on: Synthesis;
  beforeAll(() => {
    off = synth([...ARGS, ...environment]);
    on = synth([...ARGS, ...environment, ...ON]);
  }, 2 * TIMEOUT);

  test('off by default: no stack of exclusions, and no exclusion in any other', () => {
    expect(Object.keys(off.templates)).not.toContain(`${prefix}NetworkExclusions`);
    expect(JSON.stringify(off.templates)).not.toContain('AWS::EC2::VPCBlockPublicAccessExclusion');
    expect(JSON.stringify(off.dependencies)).not.toContain('NetworkExclusions');
  });

  test('on: one stack more, and every other stack is what it was', () => {
    const { [`${prefix}NetworkExclusions`]: added, ...rest } = on.templates;
    expect(added).toBeDefined();
    expect(rest).toEqual(off.templates);
  });

  test('the stack with the VPC origin is deployed after the stack of exclusions, and that one after the network', () => {
    const compute = `${prefix}Compute`;
    const exclusions = `${prefix}NetworkExclusions`;
    const holding = (type: string) => Object.keys(on.templates).filter((name) => resourcesOfType(on.templates[name], type).length > 0);
    expect(holding('AWS::CloudFront::VpcOrigin')).toEqual([compute]);
    expect(holding('AWS::EC2::VPCBlockPublicAccessExclusion')).toEqual([exclusions]);
    expect(on.dependencies[compute]).toContain(exclusions);
    expect(on.dependencies[exclusions]).toEqual([`${prefix}Network`]);
    // Nothing else about the order changed.
    expect(on.dependencies[compute].filter((name) => name !== exclusions)).toEqual(off.dependencies[compute]);
  });

  test('it holds one allow-bidirectional exclusion for each of the load balancer\'s subnets, and nothing else', () => {
    const template = on.templates[`${prefix}NetworkExclusions`];
    const exclusions = resourcesOfType(template, 'AWS::EC2::VPCBlockPublicAccessExclusion');
    // The CDK CLI adds its own metadata resource to every stack.
    expect(Object.values(template.Resources).filter((r) => r.Type !== 'AWS::CDK::Metadata')).toHaveLength(exclusions.length);
    for (const { resource } of exclusions) {
      expect(Object.keys(resource.Properties).filter((name) => name !== 'Tags').sort()).toEqual(['InternetGatewayExclusionMode', 'SubnetId']);
      expect(resource.Properties.InternetGatewayExclusionMode).toBe('allow-bidirectional');
    }
    const [balancer] = resourcesOfType(on.templates[`${prefix}Compute`], 'AWS::ElasticLoadBalancingV2::LoadBalancer');
    expect(balancer.resource.Properties.Scheme).toBe('internal');
    expect(balancer.resource.Properties.Subnets).toHaveLength(2);
    expect(exclusions.map((e) => e.resource.Properties.SubnetId)).toEqual(balancer.resource.Properties.Subnets);
  });

  test('an exclusion is kept when the stack is deleted and when it is replaced; a failed create leaves none', () => {
    const exclusions = resourcesOfType(on.templates[`${prefix}NetworkExclusions`], 'AWS::EC2::VPCBlockPublicAccessExclusion');
    expect(exclusions).toHaveLength(2);
    for (const { resource } of exclusions) {
      expect(resource.DeletionPolicy).toBe('RetainExceptOnCreate');
      expect(resource.UpdateReplacePolicy).toBe('Retain');
    }
  });
});

describe('the setting', () => {
  test('in deploy.config.json: a named environment reads its own key and not the plain one', () => {
    const own = withConfigFile({ devVpcBlockPublicAccessExclusions: 'on' }, ['-c', 'environment=dev']);
    expect(Object.keys(own.templates)).toContain('OpenWebUI-Dev-NetworkExclusions');
    const plain = withConfigFile({ vpcBlockPublicAccessExclusions: 'on' }, ['-c', 'environment=dev']);
    expect(Object.keys(plain.templates)).not.toContain('OpenWebUI-Dev-NetworkExclusions');
    const standard = withConfigFile({ vpcBlockPublicAccessExclusions: 'on' }, []);
    expect(Object.keys(standard.templates)).toContain('OpenWebUI-NetworkExclusions');
  }, 3 * TIMEOUT);

  test('on, off or not given; anything else is refused', () => {
    expect(checkedVpcBlockPublicAccessExclusions(undefined)).toBe(false);
    expect(checkedVpcBlockPublicAccessExclusions('')).toBe(false);
    expect(checkedVpcBlockPublicAccessExclusions('off')).toBe(false);
    expect(checkedVpcBlockPublicAccessExclusions('on')).toBe(true);
    for (const value of [true, false, 'true', 'ON', 'yes', 1, 0]) {
      expect(() => checkedVpcBlockPublicAccessExclusions(value))
        .toThrow(`vpcBlockPublicAccessExclusions must be 'on' or 'off', got ${JSON.stringify(value)}.`);
    }
  });

  test('a value it does not take stops the synthesis', () => {
    const s = synthesize([...ARGS, '-c', 'vpcBlockPublicAccessExclusions=true']);
    expect(s.status).not.toBe(0);
    expect(s.output).toContain("vpcBlockPublicAccessExclusions must be 'on' or 'off', got \"true\".");
  }, TIMEOUT);
});
