// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// The optional viewer-request function of the application's distribution
// (lib/edge-function.ts): what a distribution's default behavior gets with
// and without the setting, and which values are refused.

import * as cdk from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import * as cloudfront from 'aws-cdk-lib/aws-cloudfront';
import * as origins from 'aws-cdk-lib/aws-cloudfront-origins';

import { edgeViewerRequest } from '../lib/edge-function';

// An invented function of the operator's: the sample makes none.
const EDGE_FUNCTION = 'arn:aws:lambda:us-east-1:111111111111:function:example-viewer-request';
const EDGE_FUNCTION_VERSION = `${EDGE_FUNCTION}:7`;

/** A distribution whose default behavior is built as Compute builds it. */
function synthesize(arn: unknown): Record<string, any> {
  const stack = new cdk.Stack(new cdk.App(), 'Test', { env: { account: '111111111111', region: 'eu-west-1' } });
  const edgeLambdas = edgeViewerRequest(stack, arn);
  new cloudfront.Distribution(stack, 'Distribution', {
    defaultBehavior: {
      origin: new origins.HttpOrigin('origin.example.com'),
      ...(edgeLambdas ? { edgeLambdas } : {}),
    },
  });
  return Template.fromStack(stack).toJSON();
}

function behavior(template: Record<string, any>): Record<string, any> {
  const found = Object.values(template.Resources as Record<string, any>)
    .filter((r) => r.Type === 'AWS::CloudFront::Distribution');
  expect(found).toHaveLength(1);
  return found[0].Properties.DistributionConfig.DefaultCacheBehavior;
}

test('without the setting the default behavior has no LambdaFunctionAssociations key', () => {
  const template = synthesize(undefined);
  expect(behavior(template)).not.toHaveProperty('LambdaFunctionAssociations');
  expect(JSON.stringify(template)).not.toContain('LambdaFunctionAssociations');
});

test('with the setting: exactly that version on viewer requests, and no other resource', () => {
  const template = synthesize(EDGE_FUNCTION_VERSION);
  // The whole association: no IncludeBody, so the function is not handed request bodies.
  expect(behavior(template).LambdaFunctionAssociations).toEqual([
    { EventType: 'viewer-request', LambdaFunctionARN: EDGE_FUNCTION_VERSION },
  ]);
  // No function, role or statement comes with it.
  delete behavior(template).LambdaFunctionAssociations;
  expect(template.Resources).toEqual(synthesize(undefined).Resources);
});

test.each([
  ['$LATEST', `${EDGE_FUNCTION}:$LATEST`],
  ['an alias', `${EDGE_FUNCTION}:live`],
  ['a function with no version', EDGE_FUNCTION],
  ['a version of another region', EDGE_FUNCTION_VERSION.replace('us-east-1', 'eu-west-1')],
  ['a version number with something after it', `${EDGE_FUNCTION_VERSION}:live`],
  ['version 0', `${EDGE_FUNCTION}:0`],
  ['something that is not a function', 'arn:aws:wafv2:us-east-1:111111111111:global/webacl/example/00000000-0000-0000-0000-000000000000'],
  ['an empty value', ''],
  ['a list holding a version', [EDGE_FUNCTION_VERSION]],
])('%s is refused, and the message says what CloudFront takes', (_what, arn) => {
  expect(() => synthesize(arn)).toThrow('edgeViewerRequestArn must be a numbered version of a Lambda function in us-east-1');
  expect(() => synthesize(arn)).toThrow(`Got ${JSON.stringify(arn)}.`);
});
