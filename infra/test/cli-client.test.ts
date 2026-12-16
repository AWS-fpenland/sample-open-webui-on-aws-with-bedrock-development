// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// The command-line client is a setting, `cliClient`
// (lib/cli-client-settings.ts), held on the synthesized templates of the
// REAL composition root (bin/app.ts):
//
//  1. Not given, and `off`: every template is what it is without the
//     setting.
//  2. `on`: the Auth stack gains one app client, its managed login branding
//     and one output, and nothing else differs in any stack. Every property
//     of the client is pinned: no secret, the code grant, one loopback
//     callback, `openid`, the refresh token flow alone, the lifetimes.
//  3. Its providers are the application's own list unless
//     `cliClientIdentityProviders` names others.
//  4. A value neither setting takes stops the synthesis and names it.
//
// The provider names here are invented: the sample creates no provider.

import { CLI_CLIENT_CALLBACK, checkedCliClient } from '../lib/cli-client-settings';
import { useConsolePlaceholder } from './console-placeholder';
import { OFFLINE_ARGS, Synthesis, Template, resourcesOfType, synthesize } from './offline';

const CLIENT = 'AWS::Cognito::UserPoolClient';
const AUTH = 'OpenWebUI-Auth';

function succeeded(synthesis: Synthesis): Record<string, Template> {
  if (synthesis.status !== 0) throw new Error(`cdk synth failed:\n${synthesis.output}`);
  return synthesis.templates;
}

function cliClients(templates: Record<string, Template>) {
  return resourcesOfType(templates[AUTH], CLIENT).filter((c) => c.id.startsWith('CliClient'));
}

describe('cliClient: the checks', () => {
  test('not given and off make no client', () => {
    expect(checkedCliClient({})).toEqual({ enabled: false, identityProviders: undefined });
    expect(checkedCliClient({ cliClient: 'off' })).toEqual({ enabled: false, identityProviders: undefined });
  });

  test('on, with and without a provider list', () => {
    expect(checkedCliClient({ cliClient: 'on' })).toEqual({ enabled: true, identityProviders: undefined });
    expect(checkedCliClient({ cliClient: 'on', cliClientIdentityProviders: '["COGNITO","MyProvider"]' }))
      .toEqual({ enabled: true, identityProviders: ['COGNITO', 'MyProvider'] });
  });

  test.each([true, 'ON', 'yes', 1, ['on']])('%j is refused', (value) => {
    expect(() => checkedCliClient({ cliClient: value })).toThrow(/cliClient must be 'on' or 'off'/);
  });

  test('a provider list without the client is refused', () => {
    for (const cliClient of [undefined, 'off']) {
      expect(() => checkedCliClient({ cliClient, cliClientIdentityProviders: ['COGNITO'] }))
        .toThrow(/cliClientIdentityProviders is given and cliClient is not 'on'/);
    }
  });

  test('a bad provider list names this setting, not the application\'s', () => {
    expect(() => checkedCliClient({ cliClient: 'on', cliClientIdentityProviders: [] }))
      .toThrow(/^cliClientIdentityProviders is an empty list/);
    expect(() => checkedCliClient({ cliClient: 'on', cliClientIdentityProviders: ['a', 'a'] }))
      .toThrow(/^cliClientIdentityProviders names "a" twice/);
  });
});

describe('cliClient: the templates', () => {
  useConsolePlaceholder();
  let base: Record<string, Template>;
  let on: Record<string, Template>;

  beforeAll(() => {
    base = succeeded(synthesize(OFFLINE_ARGS));
    on = succeeded(synthesize([...OFFLINE_ARGS, '-c', 'cliClient=on']));
  }, 600_000);

  test('not given: no command-line client', () => {
    expect(cliClients(base)).toEqual([]);
    expect(base[AUTH].Outputs).not.toHaveProperty('CliClientId');
  });

  test('off: every template is the one without the setting', () => {
    expect(succeeded(synthesize([...OFFLINE_ARGS, '-c', 'cliClient=off']))).toEqual(base);
  }, 600_000);

  test('on: exactly this client', () => {
    const clients = cliClients(on);
    expect(clients).toHaveLength(1);
    expect(clients[0].resource.Properties).toEqual({
      AccessTokenValidity: 60,
      AllowedOAuthFlows: ['code'],
      AllowedOAuthFlowsUserPoolClient: true,
      AllowedOAuthScopes: ['openid'],
      CallbackURLs: [CLI_CLIENT_CALLBACK],
      ClientName: 'open-webui-cli',
      EnableTokenRevocation: true,
      ExplicitAuthFlows: ['ALLOW_REFRESH_TOKEN_AUTH'],
      GenerateSecret: false,
      IdTokenValidity: 60,
      PreventUserExistenceErrors: 'ENABLED',
      RefreshTokenValidity: 720,
      SupportedIdentityProviders: ['COGNITO'],
      TokenValidityUnits: { AccessToken: 'minutes', IdToken: 'minutes', RefreshToken: 'minutes' },
      UserPoolId: { Ref: 'OpenWebUIUserPoolFE4CF4A0' },
    });
    expect(CLI_CLIENT_CALLBACK).toBe('http://localhost:8976/callback');
  });

  test('on: the Auth stack gains the client, its branding and one output, and nothing else differs', () => {
    const clientId = cliClients(on)[0].id;
    const added = Object.keys(on[AUTH].Resources).filter((id) => !(id in base[AUTH].Resources));
    expect(added.sort()).toEqual([clientId, 'CliClientManagedLoginBranding'].sort());
    expect(on[AUTH].Resources.CliClientManagedLoginBranding).toMatchObject({
      Type: 'AWS::Cognito::ManagedLoginBranding',
      Properties: { ClientId: { Ref: clientId }, UseCognitoProvidedValues: true },
    });
    expect(on[AUTH].Outputs!.CliClientId.Value).toEqual({ Ref: clientId });

    const without: Record<string, Template> = JSON.parse(JSON.stringify(on));
    for (const id of added) delete without[AUTH].Resources[id];
    delete without[AUTH].Outputs!.CliClientId;
    expect(without).toEqual(base);
  });

  test('on: nothing outside the Auth stack names the client', () => {
    const clientId = cliClients(on)[0].id;
    for (const [name, template] of Object.entries(on)) {
      if (name === AUTH) continue;
      expect(JSON.stringify(template)).not.toContain(clientId);
      expect(JSON.stringify(template)).not.toContain('CliClientId');
    }
  });

  test('its providers are the application\'s list, or its own', () => {
    const app = ['-c', 'appClientIdentityProviders=["MyProvider"]'];
    const same = succeeded(synthesize([...OFFLINE_ARGS, ...app, '-c', 'cliClient=on']));
    expect(cliClients(same)[0].resource.Properties.SupportedIdentityProviders).toEqual(['MyProvider']);
    const own = succeeded(synthesize([
      ...OFFLINE_ARGS, ...app, '-c', 'cliClient=on', '-c', 'cliClientIdentityProviders=["MyProvider","COGNITO"]',
    ]));
    expect(cliClients(own)[0].resource.Properties.SupportedIdentityProviders).toEqual(['MyProvider', 'COGNITO']);
    const appClient = resourcesOfType(own[AUTH], CLIENT).find((c) => c.id.startsWith('OpenWebUIClient'))!;
    expect(appClient.resource.Properties.SupportedIdentityProviders).toEqual(['MyProvider']);
  }, 600_000);

  test('a value the setting does not take stops the synthesis and names it', () => {
    const bad = synthesize([...OFFLINE_ARGS, '-c', 'cliClient=yes']);
    expect(bad.status).not.toBe(0);
    expect(bad.output).toContain("cliClient must be 'on' or 'off'");
    const alone = synthesize([...OFFLINE_ARGS, '-c', 'cliClientIdentityProviders=["COGNITO"]']);
    expect(alone.status).not.toBe(0);
    expect(alone.output).toContain("cliClientIdentityProviders is given and cliClient is not 'on'");
  }, 600_000);
});
