// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
import * as cdk from 'aws-cdk-lib';
import * as cloudfront from 'aws-cdk-lib/aws-cloudfront';
import * as lambda from 'aws-cdk-lib/aws-lambda';

/**
 * A function CloudFront can run at the edge: a numbered version, in
 * us-east-1. `$LATEST` and an alias have no number and are refused here, as
 * CloudFront refuses them at deploy.
 */
const EDGE_FUNCTION_VERSION_ARN = /^arn:aws:lambda:us-east-1:\d{12}:function:[A-Za-z0-9_-]{1,64}:[1-9]\d*$/;

/**
 * Context `edgeViewerRequestArn`: a Lambda@Edge function version of the
 * operator's own, run on every viewer request of the application
 * distribution's default behavior. Returns what the behavior's `edgeLambdas`
 * takes, or undefined when the setting is not given (no association).
 * Nothing is created for it: no function, no role, no statement.
 */
export function edgeViewerRequest(stack: cdk.Stack, arn: unknown): cloudfront.EdgeLambda[] | undefined {
  if (arn === undefined) return undefined;
  // From deploy.config.json the value can be any JSON: only a string is read.
  if (typeof arn !== 'string' || !EDGE_FUNCTION_VERSION_ARN.test(arn)) {
    throw new Error(
      'edgeViewerRequestArn must be a numbered version of a Lambda function in us-east-1 '
      + '(arn:aws:lambda:us-east-1:<account>:function:<name>:<version number>): CloudFront runs no other region\'s '
      + `function, no $LATEST and no alias. Got ${JSON.stringify(arn)}.`,
    );
  }
  // The request body is not handed to the function (CloudFront's default):
  // a viewer-request function that decides on headers and cookies needs none.
  return [{
    eventType: cloudfront.LambdaEdgeEventType.VIEWER_REQUEST,
    functionVersion: lambda.Version.fromVersionArn(stack, 'EdgeViewerRequest', arn),
  }];
}
