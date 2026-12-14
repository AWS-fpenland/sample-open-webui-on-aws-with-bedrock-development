// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * Opt-in: connections for an Amazon Bedrock Gateway the operator already
 * has, beside the connections of the sample's own gateway. Read from CDK
 * context or deploy.config.json (bin/app.ts) and checked here, before any
 * stack is made.
 *
 * The sample makes no Bedrock Gateway and gives no role a permission for
 * one: the setting is the gateway's id, and from it come the two addresses
 * the application's people call with their own sign-in token
 * (https://docs.aws.amazon.com/bedrock/latest/userguide/gateway-send-requests.html):
 *
 *   https://bedrock-runtime.<region>.amazonaws.com/gateway/<id>/openai/v1
 *   https://bedrock-runtime.<region>.amazonaws.com/gateway/<id>/anthropic
 *
 * Not given, nothing of it is in any template.
 */
import { absent } from './data-settings';

/** A gateway id as the service writes it: `gw_` and letters and digits. */
const GATEWAY_ID = /^gw_[A-Za-z0-9]+$/;
/** A Region name: `us-east-1`, `ap-southeast-2`. */
const REGION_NAME = /^[a-z]{2}(-[a-z]+)+-[0-9]+$/;
/**
 * Region names of the other partitions. The address above is the only one
 * the service documents, and it is the `aws` partition's.
 */
const OTHER_PARTITION = /^(cn-|us-gov-|us-iso|eu-iso|eusc-)/;

export interface BedrockGatewaySettings {
  /** `…/gateway/<id>/openai/v1`: the model list and, for the seeded connection, the Responses API. */
  openAiUrl: string;
  /** `…/gateway/<id>/anthropic`: `/v1/messages` and `/v1/models` under it. */
  anthropicUrl: string;
}

/**
 * The two addresses, or undefined when `bedrockGatewayId` is not given.
 * `stackRegion` is the Region the deployment is in: the gateway's Region
 * when `bedrockGatewayRegion` names no other.
 */
export function checkedBedrockGatewaySettings(
  raw: { bedrockGatewayId?: unknown; bedrockGatewayRegion?: unknown },
  stackRegion: string,
): BedrockGatewaySettings | undefined {
  const id = raw.bedrockGatewayId;
  const region = raw.bedrockGatewayRegion;
  if (absent(id)) {
    if (!absent(region)) {
      throw new Error(
        `bedrockGatewayRegion is given (${JSON.stringify(region)}) and bedrockGatewayId is not: `
        + 'the Region is that of the gateway bedrockGatewayId names. Give the id too, or remove the Region.',
      );
    }
    return undefined;
  }
  if (typeof id !== 'string' || !GATEWAY_ID.test(id)) {
    throw new Error(
      `bedrockGatewayId must be a gateway's id, gw_ and letters and digits (not its ARN or its address), got ${JSON.stringify(id)}.`,
    );
  }
  const given = !absent(region);
  const name = given ? region : stackRegion;
  if (typeof name !== 'string' || !REGION_NAME.test(name) || OTHER_PARTITION.test(name)) {
    throw new Error(
      given
        ? `bedrockGatewayRegion must be the name of a Region of the aws partition (us-east-1), got ${JSON.stringify(region)}.`
        : `bedrockGatewayId needs bedrockGatewayRegion in this deployment: its own Region, ${JSON.stringify(stackRegion)}, `
          + 'is not a Region of the aws partition, where the gateway\'s address is.',
    );
  }
  const base = `https://bedrock-runtime.${name}.amazonaws.com/gateway/${id}`;
  return { openAiUrl: `${base}/openai/v1`, anthropicUrl: `${base}/anthropic` };
}
