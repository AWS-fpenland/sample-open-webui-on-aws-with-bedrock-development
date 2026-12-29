// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// How the usage of a reply reaches the function that charges it, held on the
// templates the REAL composition root (bin/app.ts) synthesizes:
//
//  1. With metering on the gateway calls the interceptor with the request and
//     with the reply, a stream in batches of three events. With metering off
//     it calls it with the request alone, as before.
//  2. The interceptor hands the usage to the debit function by name, may
//     invoke that function and no other, and has ten seconds.
//  3. Nothing on the application's event bus reaches a function: the bus
//     takes the filter's events and no rule reads them.
//  4. One reply that is not charged by its usage raises an alarm.
//  5. The sweeper charges a stopped reply through the debit function: it may
//     invoke that function and no other.

import { useConsolePlaceholder } from './console-placeholder';
import { OFFLINE_ARGS, Synthesis, Template, resourcesOfType, synthesize } from './offline';

const TIMEOUT = 240_000;
const ENV = 'dev';

function synthesized(...args: string[]): Synthesis {
  const s = synthesize([...OFFLINE_ARGS, ...args]);
  if (s.status !== 0) throw new Error(s.output);
  return s;
}

/** The one resource of a type. */
function one(template: Template, type: string) {
  const found = resourcesOfType(template, type);
  expect(found).toHaveLength(1);
  return found[0];
}

const interceptors = (gateway: Template) =>
  one(gateway, 'AWS::BedrockAgentCore::Gateway').resource.Properties.InterceptorConfigurations;

describe.each([
  ['the default deployment', '', []],
  ['a named environment', `${ENV}-`, ['-c', `environment=${ENV}`]],
])('with metering on, %s', (_what, prefix, args) => {
  useConsolePlaceholder();
  let gateway: Template;
  let metering: Template;
  beforeAll(() => {
    const s = synthesized('-c', 'metering=on', ...args);
    const named = (suffix: string) => {
      const found = Object.keys(s.templates).filter((name) => name.endsWith(suffix));
      expect(found).toHaveLength(1);
      return s.templates[found[0]];
    };
    gateway = named('-Gateway');
    metering = named('-Metering');
  }, TIMEOUT);

  const debit = `${prefix}open-webui-metering-debit`;

  test('the gateway calls the interceptor with the request and with the reply, three events of a stream at a time', () => {
    expect(interceptors(gateway)).toEqual([expect.objectContaining({
      InterceptionPoints: ['REQUEST', 'RESPONSE'],
      ResponseInterceptionMode: 'STREAM',
      ResponseStreamingConfiguration: { MaxEventsPerInvocation: 3 },
      InputConfiguration: { PassRequestHeaders: true },
    })]);
  });

  test('the interceptor names the debit function the metering stack makes, may invoke it and no other, and has 10 s', () => {
    expect(resourcesOfType(metering, 'AWS::Lambda::Function')
      .filter((f) => f.resource.Properties.FunctionName === debit)).toHaveLength(1);
    const own = resourcesOfType(gateway, 'AWS::Lambda::Function')
      .filter((f) => f.resource.Properties.Environment?.Variables?.DEBIT_FUNCTION !== undefined);
    expect(own).toHaveLength(1);
    expect(own[0].resource.Properties.Environment.Variables.DEBIT_FUNCTION).toBe(debit);
    expect(own[0].resource.Properties.Timeout).toBe(10);

    const role = own[0].resource.Properties.Role['Fn::GetAtt'][0];
    const invokes = resourcesOfType(gateway, 'AWS::IAM::Policy')
      .filter((p) => p.resource.Properties.Roles.some((r: any) => r.Ref === role))
      .flatMap((p) => p.resource.Properties.PolicyDocument.Statement as any[])
      .filter((s) => JSON.stringify(s.Action).includes('lambda:'));
    expect(invokes).toHaveLength(1);
    expect(invokes[0]).toMatchObject({ Effect: 'Allow', Action: 'lambda:InvokeFunction' });
    const resource = invokes[0].Resource['Fn::Join'][1];
    expect(resource[resource.length - 1]).toBe(`:function:${debit}`);
  });

  test('the sweeper may invoke the debit function and no other, and charges a stopped reply\'s input at the cache-read rate', () => {
    const [sweeper, ...more] = resourcesOfType(metering, 'AWS::Lambda::Function')
      .filter((f) => f.resource.Properties.Environment?.Variables?.SWEEPER_MODE !== undefined);
    expect(more).toEqual([]);
    const debitId = resourcesOfType(metering, 'AWS::Lambda::Function')
      .filter((f) => f.resource.Properties.FunctionName === debit)[0].id;
    expect(sweeper.resource.Properties.Environment.Variables).toMatchObject({
      DEBIT_FUNCTION: { Ref: debitId }, SWEEPER_MODE: 'refund', STOPPED_INPUT_RATE: 'cache_read',
    });
    const role = sweeper.resource.Properties.Role['Fn::GetAtt'][0];
    const invokes = resourcesOfType(metering, 'AWS::IAM::Policy')
      .filter((p) => p.resource.Properties.Roles.some((r: any) => r.Ref === role))
      .flatMap((p) => p.resource.Properties.PolicyDocument.Statement as any[])
      .filter((s) => JSON.stringify(s.Action).includes('lambda:'));
    expect(invokes).toEqual([
      { Effect: 'Allow', Action: 'lambda:InvokeFunction', Resource: { 'Fn::GetAtt': [debitId, 'Arn'] } },
    ]);
  });

  test('no rule reads the application\'s bus, and a debit that fails is kept', () => {
    const bus = one(metering, 'AWS::Events::EventBus').id;
    const rules = resourcesOfType(metering, 'AWS::Events::Rule');
    expect(rules.length).toBeGreaterThan(0);
    expect(rules.filter((r) => JSON.stringify(r.resource.Properties.EventBusName ?? '').includes(bus))).toEqual([]);
    const fn = resourcesOfType(metering, 'AWS::Lambda::Function')
      .filter((f) => f.resource.Properties.FunctionName === debit)[0];
    expect(rules.filter((r) => JSON.stringify(r.resource.Properties.Targets).includes(`"${fn.id}"`))).toEqual([]);
    expect(fn.resource.Properties.DeadLetterConfig).toBeDefined();
  });

  test('one reply that is not matched raises an alarm, and the dashboard shows them', () => {
    const alarms = resourcesOfType(metering, 'AWS::CloudWatch::Alarm')
      .filter((a) => a.resource.Properties.AlarmName === `${prefix}open-webui-metering-unmatched-replies`);
    expect(alarms).toHaveLength(1);
    expect(alarms[0].resource.Properties).toMatchObject({
      Namespace: 'Metering',
      MetricName: 'UnmatchedReplies',
      Statistic: 'Sum',
      Period: 900,
      EvaluationPeriods: 1,
      Threshold: 1,
      ComparisonOperator: 'GreaterThanOrEqualToThreshold',
      TreatMissingData: 'notBreaching',
      AlarmActions: [{ Ref: one(metering, 'AWS::SNS::Topic').id }],
    });
    // It has no dimensions: both functions write the metric without any.
    expect(alarms[0].resource.Properties.Dimensions).toBeUndefined();
    expect(JSON.stringify(one(metering, 'AWS::CloudWatch::Dashboard').resource)).toContain('UnmatchedReplies');
  });
});

describe('with metering off', () => {
  test('the gateway calls its interceptor with the request alone', () => {
    const { templates } = synthesized('-c', 'metering=off');
    const [config, ...more] = interceptors(templates['OpenWebUI-Gateway']);
    expect(more).toEqual([]);
    expect(Object.keys(config).sort()).toEqual(['InputConfiguration', 'InterceptionPoints', 'Interceptor']);
    expect(config.InterceptionPoints).toEqual(['REQUEST']);
  }, TIMEOUT);
});
