// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// What may invalidate a CloudFront distribution, read from the templates the
// REAL composition root (bin/app.ts) synthesizes, with metering off and with
// metering and the model refresher on.
//
// The function that copies the console's files may create and read
// invalidations of the console's distribution, and no policy of any stack
// allows a role a CloudFront action on a resource with a wildcard.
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

const roleIdOf = (arn: any): string => {
  const id = arn?.['Fn::GetAtt']?.[0];
  if (typeof id !== 'string') throw new Error(`not a role of the stack: ${JSON.stringify(arn)}`);
  return id;
};

describe('what may invalidate a distribution', () => {
  useConsolePlaceholder();

  const INVALIDATION = ['cloudfront:CreateInvalidation', 'cloudfront:GetInvalidation'];
  /** The allows that reach a CloudFront action, by name or through a wildcard. */
  const cloudfront = (statements: Statement[]) => statements.filter((s) => s.Effect === 'Allow' && (
    s.NotAction !== undefined
    || list(s.Action).some((pattern) => /^cloudfront:/i.test(pattern) || INVALIDATION.some((a) => covers(pattern, a)))
  ));
  /** Every identity policy statement of the stack: inline in a role, or in a policy of its own. */
  const everyStatement = (template: Template): Statement[] => [
    ...resourcesOfType(template, 'AWS::IAM::Role')
      .flatMap(({ resource }) => (resource.Properties.Policies ?? []) as any[])
      .flatMap((inline) => inline.PolicyDocument.Statement as Statement[]),
    ...['AWS::IAM::Policy', 'AWS::IAM::ManagedPolicy', 'AWS::IAM::RolePolicy']
      .flatMap((type) => resourcesOfType(template, type))
      .flatMap(({ resource }) => resource.Properties.PolicyDocument.Statement as Statement[]),
  ];
  /** The managed policies the stack attaches by ARN, which this file cannot read. */
  const attached = (template: Template): string[] => resourcesOfType(template, 'AWS::IAM::Role')
    .flatMap(({ resource }) => (resource.Properties.ManagedPolicyArns ?? []) as unknown[])
    .map((arn) => JSON.stringify(arn));

  describe.each(CONFIGURATIONS)('%s', (name, configuration) => {
    let templates: Record<string, Template>;
    beforeAll(() => {
      templates = templatesOf([...OFFLINE_ARGS, ...configuration]);
    }, TIMEOUT);

    test('no policy of any stack allows a role a CloudFront action on a resource with a wildcard', () => {
      const wide = Object.entries(templates).flatMap(([stack, template]) => cloudfront(everyStatement(template))
        .filter((s) => s.Resource === undefined || /[*?]/.test(JSON.stringify(s.Resource)))
        .map((s) => ({ stack, ...s })));
      expect(wide).toEqual([]);
      // Nor does a managed policy attached by ARN, which would not be read above.
      const named = Object.entries(templates).flatMap(([stack, template]) => attached(template)
        .filter((arn) => /cloudfront|AdministratorAccess|PowerUserAccess/i.test(arn))
        .map((arn) => `${stack}: ${arn}`));
      expect(named).toEqual([]);
    });

    if (name !== 'metering off') {
      test('the function that copies the console\'s files: invalidations of the console\'s distribution alone', () => {
        const metering = templates['OpenWebUI-Metering'];
        const deployments = resourcesOfType(metering, 'Custom::CDKBucketDeployment');
        expect(deployments).toHaveLength(1);
        const { DistributionId, ServiceToken } = deployments[0].resource.Properties;
        // The distribution the function is told to invalidate is one of the stack.
        expect(metering.Resources[DistributionId?.Ref]?.Type).toBe('AWS::CloudFront::Distribution');
        const roleId = roleIdOf(metering.Resources[roleIdOf(ServiceToken)].Properties.Role);
        expect(cloudfront(statementsOf(metering, roleId))).toEqual([{
          Effect: 'Allow',
          Action: ['cloudfront:GetInvalidation', 'cloudfront:CreateInvalidation'],
          Resource: { 'Fn::Join': ['', ['arn:aws:cloudfront::111111111111:distribution/', DistributionId]] },
        }]);
      });
    }
  });
});
