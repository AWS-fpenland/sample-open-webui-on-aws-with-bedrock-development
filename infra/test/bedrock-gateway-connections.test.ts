// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// The opt-in connections for an Amazon Bedrock Gateway
// (lib/bedrock-gateway-settings.ts), read from the templates the REAL
// composition root (bin/app.ts) synthesizes:
//
//  - `bedrockGatewayId` not given, no template says anything of it.
//  - Given, one resource of one stack differs: the application's task
//    definition, in its command (one more seeder, after the present ones)
//    and its environment (two more values, the gateway's two addresses).
//    Every role, policy, security group and network resource is what it was,
//    with metering off and with metering on.
//  - A value that is not a gateway's id, or a Region that cannot hold the
//    gateway's address, stops the synthesis and names the setting.
//
// The id is made up. Credential-free, the same way as `npm run synth:offline`.

import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

import { checkedBedrockGatewaySettings } from '../lib/bedrock-gateway-settings';
import { useConsolePlaceholder } from './console-placeholder';
import {
  ADDRESS_ARGS, CREDENTIAL_FREE_ARGS, IMAGE_ARGS, OFFLINE_ARGS, Template, appEnvironment, resourcesOfType, synthesize,
} from './offline';

const TIMEOUT = 240_000;

const GATEWAY_ID = 'gw_EXAMPLE1234567890abcd';
const SETTING = ['-c', `bedrockGatewayId=${GATEWAY_ID}`];
const OPENAI_URL = `https://bedrock-runtime.us-east-1.amazonaws.com/gateway/${GATEWAY_ID}/openai/v1`;
const ANTHROPIC_URL = `https://bedrock-runtime.us-east-1.amazonaws.com/gateway/${GATEWAY_ID}/anthropic`;

describe('bedrockGatewayId and bedrockGatewayRegion', () => {
  test('not given, there is no gateway', () => {
    for (const value of [undefined, null, '']) {
      expect(checkedBedrockGatewaySettings({ bedrockGatewayId: value }, 'us-east-1')).toBeUndefined();
      expect(checkedBedrockGatewaySettings({ bedrockGatewayId: value, bedrockGatewayRegion: value }, 'cn-north-1')).toBeUndefined();
    }
  });

  test('the two addresses are made of the id and the deployment\'s Region, or the Region the setting names', () => {
    expect(checkedBedrockGatewaySettings({ bedrockGatewayId: GATEWAY_ID }, 'us-east-1'))
      .toEqual({ openAiUrl: OPENAI_URL, anthropicUrl: ANTHROPIC_URL });
    expect(checkedBedrockGatewaySettings({ bedrockGatewayId: GATEWAY_ID, bedrockGatewayRegion: 'ap-southeast-2' }, 'us-east-1'))
      .toEqual({
        openAiUrl: `https://bedrock-runtime.ap-southeast-2.amazonaws.com/gateway/${GATEWAY_ID}/openai/v1`,
        anthropicUrl: `https://bedrock-runtime.ap-southeast-2.amazonaws.com/gateway/${GATEWAY_ID}/anthropic`,
      });
  });

  test('an id is gw_ and letters and digits: an ARN, an address, a path or anything else is refused', () => {
    for (const value of [
      `arn:aws:bedrock:us-east-1:111111111111:gateway/${GATEWAY_ID}`,
      OPENAI_URL,
      `https://bedrock-runtime.us-east-1.amazonaws.com/gateway/${GATEWAY_ID}`,
      `gateway/${GATEWAY_ID}`,
      `${GATEWAY_ID}/openai/v1`,
      `${GATEWAY_ID}?x=1`,
      `${GATEWAY_ID} `,
      `${GATEWAY_ID}\n`,
      'gw_',
      'gw_abc-def',
      'EXAMPLE1234567890abcd',
      'on',
      true,
      7,
    ]) {
      expect(() => checkedBedrockGatewaySettings({ bedrockGatewayId: value }, 'us-east-1'))
        .toThrow(`bedrockGatewayId must be a gateway's id, gw_ and letters and digits (not its ARN or its address), got ${JSON.stringify(value)}.`);
    }
  });

  test('a Region without an id is refused', () => {
    expect(() => checkedBedrockGatewaySettings({ bedrockGatewayRegion: 'us-west-2' }, 'us-east-1'))
      .toThrow('bedrockGatewayRegion is given ("us-west-2") and bedrockGatewayId is not');
  });

  test('the Region is the name of a Region of the aws partition', () => {
    for (const value of [
      'cn-north-1', 'us-gov-west-1', 'us-iso-east-1', 'us-isob-east-1', 'eu-isoe-west-1', 'eusc-de-east-1',
      'US-EAST-1', 'us-east-1a', 'us-east-1.evil.example', 'us-east-1/..', 'us-east-1 ', 'useast1', 'global', 1,
    ]) {
      expect(() => checkedBedrockGatewaySettings({ bedrockGatewayId: GATEWAY_ID, bedrockGatewayRegion: value }, 'us-east-1'))
        .toThrow(`bedrockGatewayRegion must be the name of a Region of the aws partition (us-east-1), got ${JSON.stringify(value)}.`);
    }
  });

  test('a deployment in another partition names the gateway\'s Region', () => {
    expect(() => checkedBedrockGatewaySettings({ bedrockGatewayId: GATEWAY_ID }, 'cn-north-1'))
      .toThrow('bedrockGatewayId needs bedrockGatewayRegion in this deployment: its own Region, "cn-north-1", is not a Region of the aws partition');
    expect(checkedBedrockGatewaySettings({ bedrockGatewayId: GATEWAY_ID, bedrockGatewayRegion: 'us-east-1' }, 'cn-north-1'))
      .toEqual({ openAiUrl: OPENAI_URL, anthropicUrl: ANTHROPIC_URL });
  });
});

const synthesized: Record<string, Record<string, Template>> = {};
/** The templates of one synthesis, made once for the file. */
function templatesOf(args: string[]): Record<string, Template> {
  const key = args.join(' ');
  if (!synthesized[key]) {
    const s = synthesize(args);
    if (s.status !== 0) throw new Error(s.output);
    synthesized[key] = s.templates;
  }
  return synthesized[key];
}

/** The application's container: one task definition, one container. */
function appContainer(compute: Template): { id: string; container: Record<string, any> } {
  const taskDefs = resourcesOfType(compute, 'AWS::ECS::TaskDefinition');
  expect(taskDefs).toHaveLength(1);
  const containers = taskDefs[0].resource.Properties.ContainerDefinitions as any[];
  expect(containers).toHaveLength(1);
  return { id: taskDefs[0].id, container: containers[0] };
}

/** The container's command as one string: `/bin/sh -lc <script>`, the script literal or a join of literals and references. */
function script(container: Record<string, any>): string {
  expect(container.Command.slice(0, 2)).toEqual(['/bin/sh', '-lc']);
  return JSON.stringify(container.Command[2]);
}

describe('the templates', () => {
  useConsolePlaceholder();

  const CONFIGURATIONS: Array<[string, string[]]> = [
    ['metering off', ['-c', 'metering=off']],
    ['metering on', ['-c', 'metering=on']],
  ];

  describe.each(CONFIGURATIONS)('%s', (_name, metering) => {
    const off = () => templatesOf([...OFFLINE_ARGS, ...metering]);
    const on = () => templatesOf([...OFFLINE_ARGS, ...metering, ...SETTING]);

    test('the setting not given: no template names a Bedrock Gateway, its seeder or its function', () => {
      for (const [stack, template] of Object.entries(off())) {
        const text = JSON.stringify(template);
        expect({ stack, found: /bedrock_gateway|\/gateway\/gw_|BedrockGateway/i.exec(text)?.[0] }).toEqual({ stack, found: undefined });
      }
    }, TIMEOUT);

    test('the setting given: the same stacks and resources, and only the application\'s task definition differs', () => {
      expect(Object.keys(on()).sort()).toEqual(Object.keys(off()).sort());
      const different: string[] = [];
      for (const stack of Object.keys(off())) {
        const { Resources: before, ...restBefore } = off()[stack];
        const { Resources: after, ...restAfter } = on()[stack];
        // Parameters, outputs, conditions, rules, mappings.
        expect(restAfter).toEqual(restBefore);
        expect(Object.keys(after).sort()).toEqual(Object.keys(before).sort());
        for (const id of Object.keys(before)) {
          if (JSON.stringify(after[id]) !== JSON.stringify(before[id])) different.push(`${stack}/${before[id].Type}`);
        }
      }
      const compute = Object.keys(off()).find((stack) => stack.endsWith('Compute'));
      expect(different).toEqual([`${compute}/AWS::ECS::TaskDefinition`]);
    }, TIMEOUT);

    test('the setting given: every role, policy, security group and network resource is what it was', () => {
      // Held by the test above for every resource; said here for the kinds a
      // reviewer of this setting asks about, so that a later change that
      // gives the gateway a statement or a rule fails under this name.
      const KINDS = /^AWS::(IAM::|EC2::|ElasticLoadBalancingV2::|WAFv2::|KMS::|S3::BucketPolicy$)/;
      let compared = 0;
      for (const stack of Object.keys(off())) {
        for (const [id, resource] of Object.entries(off()[stack].Resources)) {
          if (!KINDS.test(resource.Type)) continue;
          expect({ stack, id, resource: on()[stack].Resources[id] }).toEqual({ stack, id, resource });
          compared += 1;
        }
      }
      expect(compared).toBeGreaterThan(20);
      // Statement for statement, and so no action for a Bedrock Gateway.
      const statements = (templates: Record<string, Template>) => Object.entries(templates).flatMap(([stack, t]) =>
        [...resourcesOfType(t, 'AWS::IAM::Policy'), ...resourcesOfType(t, 'AWS::IAM::ManagedPolicy')]
          .flatMap((p) => (p.resource.Properties.PolicyDocument.Statement as any[]).map((st) => JSON.stringify([stack, p.id, st]))));
      expect(statements(on())).toEqual(statements(off()));
      expect(statements(on()).length).toBeGreaterThan(5);
    }, TIMEOUT);

    test('the setting given: the task definition differs in its command and its environment only', () => {
      const compute = Object.keys(off()).find((stack) => stack.endsWith('Compute'))!;
      const before = appContainer(off()[compute]);
      const after = appContainer(on()[compute]);
      expect(after.id).toBe(before.id);
      const { ContainerDefinitions: _b, ...propsBefore } = off()[compute].Resources[before.id].Properties;
      const { ContainerDefinitions: _a, ...propsAfter } = on()[compute].Resources[after.id].Properties;
      expect(propsAfter).toEqual(propsBefore);
      const { Command: _cb, Environment: envBefore, ...containerBefore } = before.container;
      const { Command: _ca, Environment: envAfter, ...containerAfter } = after.container;
      expect(containerAfter).toEqual(containerBefore);

      // The environment: what it was, and the gateway's two addresses.
      const added = (envAfter as any[]).filter((e) => !(envBefore as any[]).some((b) => b.Name === e.Name));
      expect(added).toEqual([
        { Name: 'BEDROCK_GATEWAY_OPENAI_URL', Value: OPENAI_URL },
        { Name: 'BEDROCK_GATEWAY_ANTHROPIC_URL', Value: ANTHROPIC_URL },
      ]);
      expect((envAfter as any[]).filter((e) => !added.includes(e))).toEqual(envBefore);
      expect(appEnvironment(on()[compute])).toMatchObject(appEnvironment(off()[compute]));
      // deploy.sh tells a name the stack owns from one an operator may set by
      // config/app-settings.json: the two are the stack's there.
      const settings = JSON.parse(fs.readFileSync(path.join(__dirname, '..', '..', 'config', 'app-settings.json'), 'utf8'));
      for (const { Name } of added) {
        expect(settings.derivedByStack).toContain(Name);
        expect(settings.operatorSettings).not.toContain(Name);
      }
    }, TIMEOUT);

    test('the setting given: the command is the one it was with one more seeder before the application starts', () => {
      const compute = Object.keys(off()).find((stack) => stack.endsWith('Compute'))!;
      const before = script(appContainer(off()[compute]).container);
      const after = script(appContainer(on()[compute]).container);
      const START = 'exec bash start.sh';
      expect(before.split(START)).toHaveLength(2);
      const [head, tail] = before.split(START);
      // Everything the command did, in the same order, is still there.
      expect(after.startsWith(head)).toBe(true);
      expect(after.endsWith(START + tail)).toBe(true);
      const more = after.slice(head.length, after.length - (START + tail).length);
      // One group: three files to paths of its own, then the seeder in the
      // background with its output on the container's, as the others are run.
      expect(more).toMatch(/^\(python -c \\"import boto3; s3 = boto3\.client\('s3'\); /);
      expect(more.endsWith('&& (python /tmp/bedrock_gateway_seed.py >/proc/1/fd/1 2>&1 &)) ; ')).toBe(true);
      expect(more.match(/s3\.download_file\(/g)).toHaveLength(3);
      expect(more.match(/'\/tmp\/[A-Za-z0-9_.]+'/g)).toEqual([
        "'/tmp/bedrock_gateway_base_pipe.py'", "'/tmp/bedrock_gateway_anthropic_pipe.py'", "'/tmp/bedrock_gateway_seed.py'",
      ]);
      // No path the present seeders write or run is written again.
      for (const present of ['/tmp/gateway_anthropic_pipe.py', '/tmp/seed.py', '/tmp/metering_filter.py', '/tmp/metering_seed.py']) {
        expect(more).not.toContain(`'${present}'`);
      }
      // The first of the three is the Claude pipe the command fetches already: the same object.
      const key = /download_file\((.*?), '\/tmp\/gateway_anthropic_pipe\.py'\)/.exec(before)![1];
      expect(more).toContain(`s3.download_file(${key}, '/tmp/bedrock_gateway_base_pipe.py')`);
    }, TIMEOUT);
  });
});

describe('the setting as a synthesis reads it', () => {
  test('a value that is not an id stops the synthesis and names the setting', () => {
    const s = synthesize([...OFFLINE_ARGS, '-c', `bedrockGatewayId=arn:aws:bedrock:us-east-1:111111111111:gateway/${GATEWAY_ID}`]);
    expect(s.status).not.toBe(0);
    expect(s.output).toContain('bedrockGatewayId must be a gateway\'s id');
  }, TIMEOUT);

  test('the config file\'s key, a named environment\'s own key, and the Region beside it', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-bedrock-gateway-'));
    try {
      const file = path.join(dir, 'deploy.config.json');
      const env = (config: Record<string, unknown>, extra: string[] = []) => {
        fs.writeFileSync(file, JSON.stringify(config));
        const s = synthesize([...CREDENTIAL_FREE_ARGS, ...IMAGE_ARGS, ...ADDRESS_ARGS, '-c', `deployConfig=${file}`, ...extra]);
        if (s.status !== 0) throw new Error(s.output);
        const compute = Object.keys(s.templates).find((stack) => stack.endsWith('Compute'))!;
        const all = appEnvironment(s.templates[compute]);
        return Object.fromEntries(Object.entries(all).filter(([name]) => name.startsWith('BEDROCK_GATEWAY_')));
      };
      expect(env({ bedrockGatewayId: GATEWAY_ID, bedrockGatewayRegion: 'us-west-2' })).toEqual({
        BEDROCK_GATEWAY_OPENAI_URL: `https://bedrock-runtime.us-west-2.amazonaws.com/gateway/${GATEWAY_ID}/openai/v1`,
        BEDROCK_GATEWAY_ANTHROPIC_URL: `https://bedrock-runtime.us-west-2.amazonaws.com/gateway/${GATEWAY_ID}/anthropic`,
      });
      // dev takes devBedrockGatewayId: the default deployment's key says nothing to it.
      expect(env({ bedrockGatewayId: GATEWAY_ID }, ['-c', 'environment=dev'])).toEqual({});
      expect(env({ devBedrockGatewayId: GATEWAY_ID }, ['-c', 'environment=dev'])).toEqual({
        BEDROCK_GATEWAY_OPENAI_URL: OPENAI_URL,
        BEDROCK_GATEWAY_ANTHROPIC_URL: ANTHROPIC_URL,
      });
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  }, 3 * TIMEOUT);
});
