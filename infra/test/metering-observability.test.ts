// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// What an operator of the metering module is shown and told, held on the
// template the REAL composition root (bin/app.ts) synthesizes with metering on:
//
// the dashboard reads the two metrics the interceptor publishes only with
// dimensions (DenyDecisions by Mode, DegradedChecks by Reason) by a search
// over the dimension names. A query without dimensions gets nothing from
// CloudWatch, and one that lists reasons misses the next one.
//
// Credential-free: the app is synthesized with no lookups (test/offline.ts).

import { useConsolePlaceholder } from './console-placeholder';
import { OFFLINE_ARGS, Resource, synthesize } from './offline';

/** A template value with its Fn::Join and references flattened to text. */
function text(value: any): string {
  if (typeof value === 'string') return value;
  if (Array.isArray(value)) return value.map(text).join('');
  if (value && typeof value === 'object') {
    if ('Fn::Join' in value) return value['Fn::Join'][1].map(text).join(value['Fn::Join'][0]);
    return '<ref>';
  }
  return String(value);
}

describe('what the metering stack shows and tells its operator', () => {
  useConsolePlaceholder();

  let resources: Record<string, Resource>;
  beforeAll(() => {
    const s = synthesize([...OFFLINE_ARGS, '-c', 'metering=on']);
    if (s.status !== 0) throw new Error(s.output);
    resources = s.templates['OpenWebUI-Metering'].Resources;
  }, 240_000);

  const ofType = (type: string) => Object.entries(resources).filter(([, r]) => r.Type === type);

  test('the dashboard reads denies and degraded checks by their dimensions', () => {
    const dashboards = ofType('AWS::CloudWatch::Dashboard');
    expect(dashboards).toHaveLength(1);
    const body = JSON.parse(text(dashboards[0][1].Properties.DashboardBody));
    const widgets: { properties: { title: string; metrics: any[][] } }[] = body.widgets;
    const metricsOf = (title: string) => {
      const w = widgets.filter((x) => x.properties.title === title);
      expect(w).toHaveLength(1);
      return w[0].properties.metrics;
    };

    expect(metricsOf('Over a limit: refused (ENFORCE) or would have been (OBSERVE)')).toEqual([[{
      expression: `SEARCH('{Metering,Mode} MetricName="DenyDecisions"', 'Sum', 900)`,
      label: "${PROP('Dim.Mode')}",
      period: 900,
    }]]);
    expect(metricsOf('Degraded checks, by reason')).toEqual([[{
      expression: `SEARCH('{Metering,Reason} MetricName="DegradedChecks"', 'Sum', 900)`,
      label: "${PROP('Dim.Reason')}",
      period: 900,
    }]]);

    // Nowhere on the dashboard is either asked as a plain metric: without
    // its dimensions that line is always empty.
    const plain = widgets.flatMap((w) => w.properties.metrics).filter((row) => typeof row[0] === 'string');
    expect(plain.length).toBeGreaterThan(0);
    expect(plain.filter((row) => ['DenyDecisions', 'DegradedChecks'].includes(row[1]))).toEqual([]);
  });
});
