// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * The defaults of operator settings (config/app-settings.json,
 * `operatorDefaults`): given when `appEnv` leaves the name out, and only for
 * a name an operator may set. The synthesized task definition is read in
 * test/deploy-by-cloudformation.test.ts.
 */
import { AppSettings, loadAppSettings, operatorDefaultsFor } from '../lib/app-settings';

const settings = (operatorDefaults?: Record<string, unknown>): AppSettings => ({
  operatorSettings: ['WEBUI_NAME', 'DEFAULT_USER_ROLE'],
  operatorDefaults: operatorDefaults as Record<string, string> | undefined,
  setByStack: { WEBUI_AUTH: 'true' },
  derivedByStack: ['WEBUI_URL'],
});

describe('operatorDefaultsFor', () => {
  test('the file as committed: DEFAULT_USER_ROLE=pending when the operator gives none', () => {
    expect(operatorDefaultsFor({})).toEqual({ DEFAULT_USER_ROLE: 'pending' });
    expect(operatorDefaultsFor({ WEBUI_NAME: 'Team Chat' })).toEqual({ DEFAULT_USER_ROLE: 'pending' });
    expect(loadAppSettings().operatorSettings).toContain('DEFAULT_USER_ROLE');
  });

  test('a name the operator gave gets no default, whatever its value', () => {
    expect(operatorDefaultsFor({ DEFAULT_USER_ROLE: 'user' })).toEqual({});
    expect(operatorDefaultsFor({ DEFAULT_USER_ROLE: '' })).toEqual({});
  });

  test('a file without operatorDefaults gives none', () => {
    expect(operatorDefaultsFor({}, settings())).toEqual({});
  });

  test.each([
    ['a name the stack sets', { WEBUI_AUTH: 'false' }, 'WEBUI_AUTH'],
    ['a name the stack derives', { WEBUI_URL: 'https://other.example.com' }, 'WEBUI_URL'],
    ['a name on no list', { ENABLE_PERSISTENT_CONFIG: 'false' }, 'ENABLE_PERSISTENT_CONFIG'],
  ])('a default for %s is refused: appEnv could not replace it', (_what, defaults, name) => {
    expect(() => operatorDefaultsFor({}, settings(defaults))).toThrow(`operatorDefaults.${name} is not under operatorSettings`);
  });

  test('a default that is not a string is refused', () => {
    expect(() => operatorDefaultsFor({}, settings({ DEFAULT_USER_ROLE: true }))).toThrow('must be a string');
  });
});
