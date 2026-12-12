// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * The data layer's settings, read from CDK context or deploy.config.json
 * (bin/app.ts) and checked here, before any stack is made: a value that is
 * not what the setting takes stops the synthesis and names the setting.
 */
export interface DataSettings {
  /** Days Aurora keeps its automated backups (point-in-time restore window). */
  auroraBackupRetentionDays: number;
  /** Days ElastiCache keeps each daily snapshot of the Redis node; 0 takes none. */
  redisSnapshotRetentionDays: number;
  /** A second Redis node in another Availability Zone, with automatic failover. */
  redisFailover: boolean;
  /**
   * Redis access control, by a user group on the replication group:
   * `off`, `attached`, `optional` or `required` (REDIS_ACCESS_CONTROL below).
   */
  redisAccessControl: RedisAccessControl;
  /**
   * Which generated password the application's Redis user has: 1, 2, 3, ….
   * Raising it by one makes a new password; the one before stays valid until
   * the next raise. Refused while `redisAccessControl` is `off`.
   */
  redisPasswordSerial: number;
}

/**
 * The four values of `redisAccessControl`. Each step between neighbours
 * changes one stack, so the tasks never hold a credential the group does not
 * take, nor lack one it asks for:
 *
 *   off       no user group; the tasks send no password.
 *   attached  a user group of ElastiCache's own open `default` user and the
 *             application's user; the tasks send no password. (Data changes.)
 *   optional  the same group; the tasks sign in as the application's user.
 *             (Compute changes.)
 *   required  the open `default` is replaced by a closed one; only the
 *             application's user gets in. (Data changes.)
 *
 * `attached` and `optional` protect nothing: a client with no password is
 * still let in. They are the steps on the way.
 */
export const REDIS_ACCESS_CONTROL = ['off', 'attached', 'optional', 'required'] as const;
export type RedisAccessControl = typeof REDIS_ACCESS_CONTROL[number];

/** The name the application signs in to Redis with (`redisAccessControl`). */
export const REDIS_APPLICATION_USER = 'openwebui';

export const DATA_SETTING_DEFAULTS: DataSettings = {
  auroraBackupRetentionDays: 7,
  redisSnapshotRetentionDays: 1,
  redisFailover: false,
  redisAccessControl: 'off',
  redisPasswordSerial: 1,
};

/** What Amazon RDS and ElastiCache accept. */
const AURORA_BACKUP_DAYS = { min: 1, max: 35 };
const REDIS_SNAPSHOT_DAYS = { min: 0, max: 35 };

/** Not given: the next source, or the default, applies. */
export function absent(value: unknown): boolean {
  return value === undefined || value === null || value === '';
}

function wholeDays(name: string, value: unknown, range: { min: number; max: number }, fallback: number): number {
  if (absent(value)) return fallback;
  // Context gives a string, the config file a number or a string.
  const text = typeof value === 'number' ? String(value) : value;
  if (typeof text !== 'string' || !/^(0|[1-9][0-9]*)$/.test(text)) {
    throw new Error(`${name} must be a whole number of days from ${range.min} to ${range.max}, got ${JSON.stringify(value)}.`);
  }
  const days = Number(text);
  if (days < range.min || days > range.max) {
    throw new Error(`${name} must be a whole number of days from ${range.min} to ${range.max}, got ${JSON.stringify(value)}.`);
  }
  return days;
}

function onOff(name: string, value: unknown, fallback: boolean): boolean {
  if (absent(value)) return fallback;
  if (value === 'on') return true;
  if (value === 'off') return false;
  throw new Error(`${name} must be 'on' or 'off', got ${JSON.stringify(value)}.`);
}

function accessControl(value: unknown): RedisAccessControl {
  if (absent(value)) return DATA_SETTING_DEFAULTS.redisAccessControl;
  if (typeof value === 'string' && (REDIS_ACCESS_CONTROL as readonly string[]).includes(value)) {
    return value as RedisAccessControl;
  }
  throw new Error(
    `redisAccessControl must be one of ${REDIS_ACCESS_CONTROL.map((v) => `'${v}'`).join(', ')}, `
    + `got ${JSON.stringify(value)}.`,
  );
}

/** The highest serial taken: the secret's name ends with it. */
const PASSWORD_SERIAL_MAX = 9999;

function passwordSerial(value: unknown, control: RedisAccessControl): number {
  if (absent(value)) return DATA_SETTING_DEFAULTS.redisPasswordSerial;
  const text = typeof value === 'number' ? String(value) : value;
  if (typeof text !== 'string' || !/^[1-9][0-9]*$/.test(text) || Number(text) > PASSWORD_SERIAL_MAX) {
    throw new Error(
      `redisPasswordSerial must be a whole number from 1 to ${PASSWORD_SERIAL_MAX}, got ${JSON.stringify(value)}.`,
    );
  }
  // With no user there is no password to number, and a setting that does
  // nothing is refused, not passed over.
  if (control === 'off') {
    throw new Error(
      `redisPasswordSerial is ${JSON.stringify(value)} and redisAccessControl is 'off': `
      + 'there is no Redis user and no password. '
      + 'Set redisAccessControl, or take redisPasswordSerial out.',
    );
  }
  return Number(text);
}

export function checkedDataSettings(raw: {
  auroraBackupRetentionDays?: unknown;
  redisSnapshotRetentionDays?: unknown;
  redisFailover?: unknown;
  redisAccessControl?: unknown;
  redisPasswordSerial?: unknown;
}): DataSettings {
  const redisAccessControl = accessControl(raw.redisAccessControl);
  return {
    auroraBackupRetentionDays: wholeDays(
      'auroraBackupRetentionDays', raw.auroraBackupRetentionDays, AURORA_BACKUP_DAYS,
      DATA_SETTING_DEFAULTS.auroraBackupRetentionDays,
    ),
    redisSnapshotRetentionDays: wholeDays(
      'redisSnapshotRetentionDays', raw.redisSnapshotRetentionDays, REDIS_SNAPSHOT_DAYS,
      DATA_SETTING_DEFAULTS.redisSnapshotRetentionDays,
    ),
    redisFailover: onOff('redisFailover', raw.redisFailover, DATA_SETTING_DEFAULTS.redisFailover),
    redisAccessControl,
    redisPasswordSerial: passwordSerial(raw.redisPasswordSerial, redisAccessControl),
  };
}
