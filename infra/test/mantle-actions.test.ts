// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// What each role of a deployment may do in bedrock-mantle, read from the
// templates the REAL composition root (bin/app.ts) synthesizes, with metering
// off and with metering and the model refresher on.
//
// Each role that calls bedrock-mantle is allowed the actions it calls, on the
// account's projects, and outside the task role no statement of any stack
// reaches the service through a wildcard.
//
// Credential-free, the same way as `npm run synth:offline`.

import { useConsolePlaceholder } from './console-placeholder';
import { OFFLINE_ARGS, Template, resourcesOfType, synthesize } from './offline';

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


describe('what each role may do in bedrock-mantle', () => {
  useConsolePlaceholder();

  const PROJECTS = {
    'Fn::Join': ['', [
      'arn:', { Ref: 'AWS::Partition' }, ':bedrock-mantle:', { Ref: 'AWS::Region' }, ':',
      { Ref: 'AWS::AccountId' }, ':project/*',
    ]],
  };
  const LIST_AND_INFER = ['bedrock-mantle:ListModels', 'bedrock-mantle:CreateInference'];
  const mantle = (statements: Statement[]) =>
    statements.filter((s) => s.Effect === 'Allow' && list(s.Action).some((a) => /^bedrock-mantle:/i.test(a)));
  /** The bedrock-mantle allows of the role of the one function or gateway whose logical id starts with `prefix`. */
  const allowsOf = (template: Template, type: string, prefix: string): Statement[] => {
    const found = resourcesOfType(template, type).filter(({ id }) => id.startsWith(prefix));
    if (found.length !== 1) throw new Error(`expected one ${type} ${prefix}*, found ${found.length}`);
    const properties = found[0].resource.Properties;
    return mantle(statementsOf(template, roleIdOf(properties.Role ?? properties.RoleArn)));
  };

  describe.each(CONFIGURATIONS)('%s', (name, configuration) => {
    let templates: Record<string, Template>;
    beforeAll(() => {
      templates = templatesOf([...OFFLINE_ARGS, ...configuration]);
    }, TIMEOUT);

    test('the gateway role: the model list and inference', () => {
      expect(allowsOf(templates['OpenWebUI-Gateway'], 'AWS::BedrockAgentCore::Gateway', '')).toEqual([
        { Effect: 'Allow', Action: LIST_AND_INFER, Resource: PROJECTS },
      ]);
    });

    test('outside the task role, no allow reaches bedrock-mantle through a wildcard, and each is on the projects', () => {
      const compute = templates['OpenWebUI-Compute'];
      const taskRole = statementsOf(compute, roleIdOf(taskDefinition(compute).TaskRoleArn));
      const seen: Statement[] = [];
      for (const template of Object.values(templates)) {
        for (const type of ['AWS::IAM::Policy', 'AWS::IAM::ManagedPolicy']) {
          for (const { resource } of resourcesOfType(template, type)) seen.push(...resource.Properties.PolicyDocument.Statement);
        }
        for (const { resource } of resourcesOfType(template, 'AWS::IAM::Role')) {
          for (const inline of resource.Properties.Policies ?? []) seen.push(...inline.PolicyDocument.Statement);
        }
      }
      // A pattern with a wildcard that covers an action of the service: `bedrock-mantle:*`, `*`, `bedrock-mantle:Create*`.
      const reached = ['ListModels', 'CreateInference', 'CreateProject', 'ArchiveProject', 'TagResource', 'GetProject']
        .map((a) => `bedrock-mantle:${a}`);
      const byWildcard = (statements: Statement[]) => statements.filter((s) => s.Effect === 'Allow' && (
        s.NotAction !== undefined
        || list(s.Action).some((pattern) => /[*?]/.test(pattern) && reached.some((a) => covers(pattern, a)))
      ));
      expect(byWildcard(taskRole)).toHaveLength(1);
      expect(byWildcard(seen)).toEqual(byWildcard(taskRole));
      expect(mantle(seen).length).toBeGreaterThan(1);
      const notOnProjects = mantle(seen).filter((s) => JSON.stringify(s.Resource) !== JSON.stringify(PROJECTS));
      expect(notOnProjects).toEqual(mantle(taskRole));
    });

    if (name !== 'metering off') {
      test('the projects provisioner: list, create with tags, archive', () => {
        expect(allowsOf(templates['OpenWebUI-Gateway'], 'AWS::Lambda::Function', 'ProjectsProvisioner')).toEqual([{
          Effect: 'Allow',
          Action: [
            'bedrock-mantle:ListProjects', 'bedrock-mantle:ListTagsForResource', 'bedrock-mantle:CreateProject',
            'bedrock-mantle:TagResource', 'bedrock-mantle:ArchiveProject',
          ],
          Resource: PROJECTS,
        }]);
      });

      test('the model refresher: the model list and inference', () => {
        expect(allowsOf(templates['OpenWebUI-Gateway'], 'AWS::Lambda::Function', 'ModelRefresher')).toEqual([
          { Effect: 'Allow', Action: LIST_AND_INFER, Resource: PROJECTS },
        ]);
      });

      test('the pricing refresher: the model list alone', () => {
        expect(allowsOf(templates['OpenWebUI-Metering'], 'AWS::Lambda::Function', 'PricingRefresherFn')).toEqual([
          { Effect: 'Allow', Action: 'bedrock-mantle:ListModels', Resource: PROJECTS },
        ]);
      });
    }
  });
});
