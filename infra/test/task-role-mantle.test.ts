// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// What the task role of a deployment may do in bedrock-mantle, read from the
// templates the REAL composition root (bin/app.ts) synthesizes, with metering
// off and with metering and the model refresher on.
//
// The role is allowed the one action the container calls with it, the Claude
// pipe's model list, on the account's projects in the Region the pipe lists,
// and it holds no bedrock-mantle action through a wildcard.
//
// Credential-free, the same way as `npm run synth:offline`.

import { useConsolePlaceholder } from './console-placeholder';
import { OFFLINE_ARGS, Template, appEnvironment, resourcesOfType, synthesize } from './offline';

const TIMEOUT = 240_000;

const METERING_OFF = ['-c', 'metering=off'];
const METERING_ON = ['-c', 'metering=on', '-c', 'enableModelRefresh=true'];
const CONFIGURATIONS: Array<[string, string[]]> = [
  ['metering off', METERING_OFF],
  ['metering and the model refresher on', METERING_ON],
];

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


type Statement = {
  Effect: string;
  Action?: string | string[];
  NotAction?: string | string[];
  Resource?: unknown;
  Principal?: unknown;
  Condition?: unknown;
};

const list = <T>(value: T | T[] | undefined): T[] => (value === undefined ? [] : Array.isArray(value) ? value : [value]);

/** Whether an IAM action pattern (`*` and `?` wildcards, any case) covers an action. */
function covers(pattern: string, action: string): boolean {
  const expression = pattern
    .replace(/[.+^${}()|[\]\\]/g, '\\$&')
    .replace(/\*/g, '.*')
    .replace(/\?/g, '.');
  return new RegExp(`^${expression}$`, 'i').test(action);
}

/** The statements of every policy of the stack that is attached to role `roleId`. */
function statementsOf(template: Template, roleId: string): Statement[] {
  const role = template.Resources[roleId];
  if (role?.Type !== 'AWS::IAM::Role') throw new Error(`${roleId} is not a role of the stack`);
  const statements: Statement[] = [];
  for (const inline of role.Properties.Policies ?? []) statements.push(...inline.PolicyDocument.Statement);
  for (const type of ['AWS::IAM::Policy', 'AWS::IAM::ManagedPolicy']) {
    for (const { resource } of resourcesOfType(template, type)) {
      const roles = (resource.Properties.Roles ?? []) as Array<{ Ref?: string }>;
      if (roles.some((r) => r.Ref === roleId)) statements.push(...resource.Properties.PolicyDocument.Statement);
    }
  }
  return statements;
}

function taskDefinition(compute: Template): Record<string, any> {
  const found = resourcesOfType(compute, 'AWS::ECS::TaskDefinition');
  if (found.length !== 1) throw new Error(`expected one task definition, found ${found.length}`);
  return found[0].resource.Properties;
}

const roleIdOf = (arn: any): string => {
  const id = arn?.['Fn::GetAtt']?.[0];
  if (typeof id !== 'string') throw new Error(`not a role of the stack: ${JSON.stringify(arn)}`);
  return id;
};

describe('what the task role may do in bedrock-mantle', () => {
  useConsolePlaceholder();

  const PROJECTS = {
    'Fn::Join': ['', [
      'arn:', { Ref: 'AWS::Partition' }, ':bedrock-mantle:', { Ref: 'AWS::Region' }, ':',
      { Ref: 'AWS::AccountId' }, ':project/*',
    ]],
  };
  const mantle = (statements: Statement[]) =>
    statements.filter((s) => s.Effect === 'Allow' && list(s.Action).some((a) => /^bedrock-mantle:/i.test(a)));

  describe.each(CONFIGURATIONS)('%s', (_name, configuration) => {
    let compute: Template;
    let taskRole: Statement[];
    beforeAll(() => {
      compute = templatesOf([...OFFLINE_ARGS, ...configuration])['OpenWebUI-Compute'];
      taskRole = statementsOf(compute, roleIdOf(taskDefinition(compute).TaskRoleArn));
    }, TIMEOUT);

    test('the task role: the model list alone', () => {
      expect(mantle(taskRole)).toEqual([
        { Effect: 'Allow', Action: 'bedrock-mantle:ListModels', Resource: PROJECTS },
      ]);
      // The Region of that allow is the one the pipe lists in: its
      // MANTLE_REGION valve defaults to this variable.
      expect(appEnvironment(compute).MANTLE_REGION).toEqual(PROJECTS['Fn::Join'][1][3]);
      expect(PROJECTS['Fn::Join'][1][3]).toEqual({ Ref: 'AWS::Region' });
    });

    test('no allow of the task role reaches bedrock-mantle through a wildcard', () => {
      // A pattern with a wildcard that names the service (`bedrock-mantle:*`, `bedrock-mantle:List*`,
      // `bedrock-mantle:Delete*`) or that covers one of its actions from outside (`*`, `bedrock-*:Create*`).
      const reached = [
        'ListModels', 'CreateInference', 'CreateProject', 'ArchiveProject', 'TagResource', 'GetProject',
        'CallWithBearerToken',
      ].map((a) => `bedrock-mantle:${a}`);
      const byWildcard = taskRole.filter((s) => s.Effect === 'Allow' && (
        s.NotAction !== undefined
        || list(s.Action).some((pattern) => /[*?]/.test(pattern)
          && (/^bedrock-mantle:/i.test(pattern) || reached.some((a) => covers(pattern, a))))
      ));
      expect(byWildcard).toEqual([]);
    });
  });
});
