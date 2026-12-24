// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
import * as cdk from 'aws-cdk-lib';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import { Construct } from 'constructs';

export interface NetworkExclusionsStackProps extends cdk.StackProps {
  /** The private subnets the internal load balancer is placed in. */
  subnets: ec2.ISubnet[];
}

/**
 * Opt-in (`vpcBlockPublicAccessExclusions`, lib/network-settings.ts): takes
 * the load balancer's private subnets out of VPC Block Public Access, one
 * exclusion for each. While the block is on, CloudFront refuses a VPC origin
 * in a subnet under it.
 *
 * A stack of its own, for the order: the Compute stack, which makes the VPC
 * origin, depends on it (bin/app.ts), so the exclusions are finished first.
 *
 * The exclusions are kept when the stack is deleted and when one is replaced:
 * a VPC origin that still serves loses its connections once its subnets come
 * under the block. They are deleted by hand, after the VPC origin (the
 * deployment guide, "Cleanup"). One made by a create that fails is not kept:
 * it would stand in the way of the next attempt.
 */
export class NetworkExclusionsStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: NetworkExclusionsStackProps) {
    super(scope, id, props);

    props.subnets.forEach((subnet, index) => {
      const exclusion = new ec2.CfnVPCBlockPublicAccessExclusion(this, `PrivateSubnet${index + 1}Exclusion`, {
        subnetId: subnet.subnetId,
        internetGatewayExclusionMode: 'allow-bidirectional',
      });
      exclusion.applyRemovalPolicy(cdk.RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE);
    });
  }
}
