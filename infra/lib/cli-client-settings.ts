// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * The two settings of the command-line client (CDK context or
 * deploy.config.json, bin/app.ts), checked here before any stack is made.
 *
 * `cliClient`: `on` or `off`. Not given is `off`, and then no template
 * differs from a deployment that never had the setting. On, the Auth stack
 * makes a second app client, `open-webui-cli`, for a program on a person's
 * own machine (a terminal client with a sign-in helper) that sends the
 * person's access token to an Amazon Bedrock Gateway the operator already
 * has (docs/AWS_DEPLOYMENT_GUIDE.md, "A client for command-line tools"):
 *
 *  - no secret: a program on a person's machine cannot keep one;
 *  - the authorization code grant, which Cognito holds to PKCE's rules when
 *    the program sends a challenge, and no other grant;
 *  - one callback, on the loopback interface: CLI_CLIENT_CALLBACK;
 *  - the scope `openid` alone;
 *  - no sign-in by API (no password or SRP flow): a person signs in on the
 *    pool's page in their browser. The refresh token flow alone is on;
 *  - access and ID tokens of 60 minutes, a refresh token of 12 hours, and
 *    token revocation.
 *
 * Nothing the sample runs uses the client or admits it: the sample's own
 * gateway names its clients one by one, and this one is not among them.
 *
 * `cliClientIdentityProviders`: the providers a person may sign in with
 * through this client, by the rules of `appClientIdentityProviders`
 * (lib/app-client-settings.ts). Not given: the application's own list.
 * Refused while `cliClient` is not on.
 */
import { absent } from './data-settings';
import { checkedAppClientIdentityProviders } from './app-client-settings';

/** The one callback of the command-line client. `localhost` with `http` is what Cognito allows off HTTPS. */
export const CLI_CLIENT_CALLBACK = 'http://localhost:8976/callback';
/** The client's name, after the environment's prefix. */
export const CLI_CLIENT_NAME = 'open-webui-cli';
export const CLI_CLIENT_ACCESS_TOKEN_MINUTES = 60;
export const CLI_CLIENT_REFRESH_TOKEN_HOURS = 12;

export interface CliClientSettings {
  /** Whether the Auth stack makes the client. */
  enabled: boolean;
  /** The client's providers; undefined: the application's own list. */
  identityProviders?: string[];
}

export function checkedCliClient(raw: {
  cliClient?: unknown;
  cliClientIdentityProviders?: unknown;
}): CliClientSettings {
  let enabled = false;
  if (!absent(raw.cliClient)) {
    if (raw.cliClient !== 'on' && raw.cliClient !== 'off') {
      throw new Error(`cliClient must be 'on' or 'off', got ${JSON.stringify(raw.cliClient)}.`);
    }
    enabled = raw.cliClient === 'on';
  }
  const identityProviders = checkedAppClientIdentityProviders(
    raw.cliClientIdentityProviders,
    'cliClientIdentityProviders',
  );
  if (identityProviders && !enabled) {
    throw new Error(
      "cliClientIdentityProviders is given and cliClient is not 'on': there is no client to set them on. "
      + "Set cliClient to 'on', or take cliClientIdentityProviders out.",
    );
  }
  return { enabled, identityProviders };
}
