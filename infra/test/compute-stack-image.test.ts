// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// Image-selection contract tests. These run the REAL composition root
// (bin/app.ts) through `cdk synth` as a child process and assert on the
// emitted CloudFormation, so a broken context wire-up anywhere along
// deploy.sh -> -c openWebuiImage -> app.ts getConfig() -> ComputeStack prop
// fails loudly. There is no fallback image: the stack refuses to synthesize
// without a digest.

import { execFileSync } from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

import { ADDRESS_ARGS, BASE_ARGS, INFRA_DIR, appEnvironment, resourcesOfType, synthesize } from './offline';

const ARGS = [...BASE_ARGS, ...ADDRESS_ARGS, '-c', 'metering=off'];
const DIGEST = `ghcr.io/open-webui/open-webui@sha256:${'9f'.repeat(32)}`;

describe('Open WebUI image selection', () => {
  test(
    'a digest in -c openWebuiImage lands verbatim in the task definition and AppImageUri output',
    () => {
      const s = synthesize([...ARGS, '-c', `openWebuiImage=${DIGEST}`]);
      expect(s.output).toContain('Successfully synthesized');
      const compute = s.templates['OpenWebUI-Compute'];
      const taskDefs = resourcesOfType(compute, 'AWS::ECS::TaskDefinition');
      expect(taskDefs).toHaveLength(1);
      expect(taskDefs[0].resource.Properties.ContainerDefinitions[0].Image).toBe(DIGEST);
      const appImageUriKey = Object.keys(compute.Outputs ?? {}).find((k) => k.startsWith('AppImageUri'));
      expect(compute.Outputs![appImageUriKey!].Value).toBe(DIGEST);
      expect(Object.keys(appEnvironment(compute))).toContain('WEBUI_URL');
    },
    240_000,
  );

  // There is no default image: a deployment that names none would otherwise
  // move to whatever the code pinned at the time, on any redeploy.
  test(
    'without an image, synth refuses and says how to give one',
    () => {
      const s = synthesize(ARGS);
      expect(s.status).not.toBe(0);
      expect(s.output).toContain('No Open WebUI image given');
      expect(s.output).toContain('-c openWebuiImage=');
    },
    240_000,
  );

  // A tag can move: two tasks of one service could run different versions.
  test.each([
    ['a release tag', 'ghcr.io/open-webui/open-webui:v0.11.0'],
    ['a floating tag', 'ghcr.io/open-webui/open-webui:latest'],
    ['a short digest', 'ghcr.io/open-webui/open-webui@sha256:9fcea9c6'],
  ])(
    '%s is refused: only a digest pins the image',
    (_what, image) => {
      const s = synthesize([...ARGS, '-c', `openWebuiImage=${image}`]);
      expect(s.status).not.toBe(0);
      // The refusal itself, not cdk's echo of the command line.
      expect(s.output).toContain(`openWebuiImage must be pinned by digest (name@sha256:<64 hex>), got "${image}"`);
    },
    240_000,
  );
});
