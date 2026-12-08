// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
import { placePlaceholders, removePlaceholders } from './gateway-packages-placeholder';

export default function globalSetup(): void {
  placePlaceholders();
  // A run that is interrupted never reaches the teardown.
  process.once('exit', removePlaceholders);
  for (const signal of ['SIGINT', 'SIGTERM'] as const) {
    process.once(signal, () => {
      removePlaceholders();
      process.exit(1);
    });
  }
}
