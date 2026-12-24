// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// The application's edge, read from the templates of the REAL composition
// root (bin/app.ts): what its CloudFront distribution carries (response
// headers, an access log, a TLS floor, a web ACL only when asked for) and
// what may reach the internal load balancer (CloudFront's origin-facing
// prefix list, nothing else).

import { KeyPairKeyObjectResult, generateKeyPairSync } from 'crypto';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

import { ADDRESS_ARGS, CREDENTIAL_FREE_ARGS, IMAGE_ARGS, OFFLINE_ARGS, Resource, Synthesis, Template, resourcesOfType, synthesize } from './offline';

const ARGS = [...OFFLINE_ARGS, '-c', 'metering=off'];
const PREFIX_LIST = 'pl-3b927c52'; // test/offline.ts
// AWS managed response headers policy "SecurityHeadersPolicy".
const MANAGED_SECURITY_HEADERS = '67f7725c-6f97-4210-82d7-5512b31e9d03';
const CERTIFICATE = 'arn:aws:acm:us-east-1:111111111111:certificate/00000000-0000-0000-0000-000000000000';
const WEB_ACL = 'arn:aws:wafv2:us-east-1:111111111111:global/webacl/example/00000000-0000-0000-0000-000000000000';
// An invented function of the operator's: the sample makes none.
const EDGE_FUNCTION = 'arn:aws:lambda:us-east-1:111111111111:function:example-viewer-request';
const EDGE_FUNCTION_VERSION = `${EDGE_FUNCTION}:7`;
const TIMEOUT = 240_000;

// Key pairs made for each test: none is written down here.
const pem = ({ publicKey, privateKey }: KeyPairKeyObjectResult) => ({
  publicKey: publicKey.export({ type: 'spki', format: 'pem' }) as string,
  privateKey: privateKey.export({ type: 'pkcs8', format: 'pem' }) as string,
});
const rsaKey = (modulusLength: number) => pem(generateKeyPairSync('rsa', { modulusLength }));
const ecKey = (namedCurve: string) => pem(generateKeyPairSync('ec', { namedCurve }));

function distribution(compute: Template): Record<string, any> {
  const found = resourcesOfType(compute, 'AWS::CloudFront::Distribution');
  if (found.length !== 1) throw new Error(`expected one distribution in Compute, found ${found.length}`);
  return found[0].resource.Properties.DistributionConfig;
}

/** A synthesis that reads its settings from a deploy.config.json of its own; the last deployConfig given wins. */
function withConfigFile(settings: Record<string, unknown>, args: string[]): Synthesis {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-edge-test-'));
  try {
    const file = path.join(dir, 'deploy.config.json');
    fs.writeFileSync(file, JSON.stringify(settings));
    return synthesize([...args, '-c', `deployConfig=${file}`]);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

function refused(args: string[]): string {
  const s = synthesize(args);
  expect(s.status).not.toBe(0);
  return s.output;
}

describe('the application\'s distribution, as deployed by default', () => {
  let s: Synthesis;
  let compute: Template;
  let config: Record<string, any>;
  beforeAll(() => {
    s = synthesize(ARGS);
    if (s.status !== 0) throw new Error(s.output);
    compute = s.templates['OpenWebUI-Compute'];
    config = distribution(compute);
  }, TIMEOUT);

  test('every response goes through the managed security headers policy', () => {
    expect(config.DefaultCacheBehavior.ResponseHeadersPolicyId).toBe(MANAGED_SECURITY_HEADERS);
    // One behavior: nothing is served past the policy.
    expect(config.CacheBehaviors ?? []).toEqual([]);
  });

  test('no function runs at the edge: the default behavior has no LambdaFunctionAssociations key', () => {
    expect(config.DefaultCacheBehavior).not.toHaveProperty('LambdaFunctionAssociations');
    expect(JSON.stringify(s.templates)).not.toContain('LambdaFunctionAssociations');
  });

  test('-c edgeViewerRequestArn puts exactly that version on viewer requests, and changes nothing else in any stack', () => {
    const withFunction = synthesize([...ARGS, '-c', `edgeViewerRequestArn=${EDGE_FUNCTION_VERSION}`]);
    if (withFunction.status !== 0) throw new Error(withFunction.output);
    const behavior = distribution(withFunction.templates['OpenWebUI-Compute']).DefaultCacheBehavior;
    // The whole association: no IncludeBody, so the function is not handed request bodies.
    expect(behavior.LambdaFunctionAssociations).toEqual([
      { EventType: 'viewer-request', LambdaFunctionARN: EDGE_FUNCTION_VERSION },
    ]);
    // No function, role or statement comes with it: without that one key
    // the templates are the default deployment's, resource for resource.
    // (CDKMetadata is CDK's own list of the construct types in use, which
    // the imported version adds to; it is no resource of the deployment.)
    delete behavior.LambdaFunctionAssociations;
    const resources = (synthesis: Synthesis) => Object.fromEntries(
      Object.entries(synthesis.templates).map(([name, template]) => {
        const { CDKMetadata: _metadata, ...rest } = template.Resources;
        return [name, { ...template, Resources: rest }];
      }),
    );
    expect(resources(withFunction)).toEqual(resources(s));
  }, TIMEOUT);

  test('requests are logged to a bucket of the stack that is private, TLS only, and expires what it holds', () => {
    expect(config.Logging.Prefix).toBe('cloudfront/');
    // No cookies in the log: the session is one.
    expect(config.Logging.IncludeCookies ?? false).toBe(false);
    const bucketId: string = config.Logging.Bucket['Fn::GetAtt'][0];
    const bucket = compute.Resources[bucketId];
    expect(bucket.Type).toBe('AWS::S3::Bucket');
    expect(bucket.Properties.PublicAccessBlockConfiguration).toEqual({
      BlockPublicAcls: true, BlockPublicPolicy: true, IgnorePublicAcls: true, RestrictPublicBuckets: true,
    });
    expect(bucket.Properties.BucketEncryption.ServerSideEncryptionConfiguration[0].ServerSideEncryptionByDefault.SSEAlgorithm).toBe('AES256');
    // Standard logging writes through the bucket's ACL.
    expect(bucket.Properties.OwnershipControls.Rules).toEqual([{ ObjectOwnership: 'BucketOwnerPreferred' }]);
    expect(bucket.Properties.LifecycleConfiguration.Rules).toEqual([{ ExpirationInDays: 90, Status: 'Enabled' }]);
    // The log outlives the stack, and nothing is made to empty it.
    expect(bucket.DeletionPolicy).toBe('Retain');
    expect(bucket.UpdateReplacePolicy).toBe('Retain');

    // The bucket's policy is one statement, and it only refuses.
    const policies = resourcesOfType(compute, 'AWS::S3::BucketPolicy')
      .filter((p) => p.resource.Properties.Bucket.Ref === bucketId);
    expect(policies).toHaveLength(1);
    const statements = policies[0].resource.Properties.PolicyDocument.Statement as any[];
    expect(statements).toHaveLength(1);
    expect(statements[0]).toMatchObject({
      Effect: 'Deny', Action: 's3:*', Principal: { AWS: '*' },
      Condition: { Bool: { 'aws:SecureTransport': 'false' } },
    });

    const output = Object.entries(compute.Outputs ?? {}).find(([k]) => k.startsWith('EdgeAccessLogBucket'));
    expect(output?.[1].Value).toEqual({ Ref: bucketId });
  });

  test('the access log adds no function to the stack', () => {
    // autoDeleteObjects would add one, with a role (a custom resource that empties the bucket).
    const ids = Object.keys(compute.Resources).join(' ');
    expect(ids).not.toMatch(/AutoDeleteObjects/i);
    expect(resourcesOfType(compute, 'AWS::Lambda::Function')).toEqual([]);
  });

  test('no web ACL unless asked for', () => {
    expect(config.WebACLId).toBeUndefined();
    for (const template of Object.values(s.templates)) {
      expect(resourcesOfType(template, 'AWS::WAFv2::WebACL')).toEqual([]);
    }
  });

  test('on the distribution\'s own name there is no certificate setting to carry a TLS floor', () => {
    // CloudFront fixes the policy for *.cloudfront.net; the floor needs a
    // custom domain (next block). If CDK ever writes one here, read it.
    expect(config.ViewerCertificate).toBeUndefined();
    expect(config.Aliases).toBeUndefined();
    // And the stack does not ask for one CloudFront would ignore.
    expect(s.warnings.filter((w) => w.includes('minimumProtocolVersion'))).toEqual([]);
  });

  test('viewers are still sent to HTTPS and nothing is cached', () => {
    expect(config.DefaultCacheBehavior.ViewerProtocolPolicy).toBe('redirect-to-https');
    expect(config.DefaultCacheBehavior.CachePolicyId).toBe('4135ea2d-6df8-44a3-9df3-4b5a84be39ad');
  });

  describe('the internal load balancer', () => {
    // Every rule that lets something in to a security group, inline or as a
    // resource of its own, in any stack.
    function ingressOf(groupId: string): Array<Record<string, any>> {
      const rules: Array<Record<string, any>> = [];
      for (const template of Object.values(s.templates)) {
        for (const [id, r] of Object.entries(template.Resources) as Array<[string, Resource]>) {
          if (r.Type === 'AWS::EC2::SecurityGroup' && id === groupId) {
            rules.push(...(r.Properties.SecurityGroupIngress ?? []));
          }
          if (r.Type === 'AWS::EC2::SecurityGroupIngress') {
            const target = JSON.stringify(r.Properties.GroupId);
            if (target.includes(groupId)) rules.push(r.Properties);
          }
        }
      }
      return rules;
    }

    function albGroupId(): string {
      const network = s.templates['OpenWebUI-Network'];
      const albs = resourcesOfType(compute, 'AWS::ElasticLoadBalancingV2::LoadBalancer');
      expect(albs).toHaveLength(1);
      expect(albs[0].resource.Properties.Scheme).toBe('internal');
      const groups = albs[0].resource.Properties.SecurityGroups as any[];
      expect(groups).toHaveLength(1);
      // An import of the Network stack's export of the group's id.
      const imported = JSON.stringify(groups[0]);
      const ids = Object.keys(network.Resources)
        .filter((id) => network.Resources[id].Type === 'AWS::EC2::SecurityGroup' && imported.includes(id));
      expect(ids).toHaveLength(1);
      return ids[0];
    }

    test('port 80 is open to CloudFront\'s origin-facing prefix list and to nothing else', () => {
      const rules = ingressOf(albGroupId());
      expect(rules).toHaveLength(1);
      expect(rules[0]).toMatchObject({ IpProtocol: 'tcp', FromPort: 80, ToPort: 80, SourcePrefixListId: PREFIX_LIST });
      for (const key of ['CidrIp', 'CidrIpv6', 'SourceSecurityGroupId']) {
        expect(rules[0][key]).toBeUndefined();
      }
    });

    test('the listener is still the one the VPC origin reaches: HTTP on port 80', () => {
      const listeners = resourcesOfType(compute, 'AWS::ElasticLoadBalancingV2::Listener');
      expect(listeners).toHaveLength(1);
      expect(listeners[0].resource.Properties).toMatchObject({ Port: 80, Protocol: 'HTTP' });
    });

    test('no security group in the deployment lets the whole internet in', () => {
      for (const [stack, template] of Object.entries(s.templates)) {
        for (const [id, r] of Object.entries(template.Resources) as Array<[string, Resource]>) {
          const rules = r.Type === 'AWS::EC2::SecurityGroup' ? (r.Properties.SecurityGroupIngress ?? [])
            : r.Type === 'AWS::EC2::SecurityGroupIngress' ? [r.Properties] : [];
          for (const rule of rules) {
            expect({ stack, id, cidr: rule.CidrIp }).not.toEqual({ stack, id, cidr: '0.0.0.0/0' });
            expect({ stack, id, cidr: rule.CidrIpv6 }).not.toEqual({ stack, id, cidr: '::/0' });
          }
        }
      }
    });
  });
});

describe('the TLS floor', () => {
  test('with a custom domain the distribution refuses anything older than TLS 1.2 (policy TLSv1.2_2021)', () => {
    const s = synthesize([...ARGS, '-c', 'domainName=chat.example.com', '-c', `certificateArn=${CERTIFICATE}`]);
    expect(s.status).toBe(0);
    const config = distribution(s.templates['OpenWebUI-Compute']);
    expect(config.Aliases).toEqual(['chat.example.com']);
    expect(config.ViewerCertificate).toEqual({
      AcmCertificateArn: CERTIFICATE, MinimumProtocolVersion: 'TLSv1.2_2021', SslSupportMethod: 'sni-only',
    });
    // The other edge settings do not depend on the domain.
    expect(config.DefaultCacheBehavior.ResponseHeadersPolicyId).toBe(MANAGED_SECURITY_HEADERS);
    expect(config.Logging.Bucket).toBeDefined();
  }, TIMEOUT);
});

describe('the web ACL option', () => {
  test('-c waf=on: one CloudFront web ACL in Compute, on the distribution, that allows by default', () => {
    const s = synthesize([...ARGS, '-c', 'waf=on']);
    expect(s.status).toBe(0);
    const compute = s.templates['OpenWebUI-Compute'];
    const acls = resourcesOfType(compute, 'AWS::WAFv2::WebACL');
    expect(acls).toHaveLength(1);
    const acl = acls[0].resource.Properties;
    expect(acl.Scope).toBe('CLOUDFRONT');
    expect(acl.DefaultAction).toEqual({ Allow: {} });
    expect(distribution(compute).WebACLId).toEqual({ 'Fn::GetAtt': [acls[0].id, 'Arn'] });

    // Three rules: the README's price counts them.
    const rules = acl.Rules as any[];
    expect(rules.map((r) => [r.Priority, r.Name])).toEqual([
      [0, 'AWSManagedRulesAmazonIpReputationList'],
      [1, 'AWSManagedRulesKnownBadInputsRuleSet'],
      [2, 'RateLimitByAddress'],
    ]);
    for (const rule of rules.slice(0, 2)) {
      expect(rule.Statement.ManagedRuleGroupStatement).toEqual({ VendorName: 'AWS', Name: rule.Name });
      // The group's own actions apply: not switched to count.
      expect(rule.OverrideAction).toEqual({ None: {} });
    }
    expect(rules[2].Action).toEqual({ Block: {} });
    expect(rules[2].Statement.RateBasedStatement).toEqual({ Limit: 3000, AggregateKeyType: 'IP' });
    // The common rule set blocks long request bodies: a chat cannot take it.
    expect(JSON.stringify(acl)).not.toContain('AWSManagedRulesCommonRuleSet');
  }, TIMEOUT);

  test('-c webAclArn names an existing web ACL: it goes on the distribution and none is created', () => {
    // With waf=off beside it, as deploy.sh always passes one or the other.
    const s = synthesize([...ARGS, '-c', 'waf=off', '-c', `webAclArn=${WEB_ACL}`]);
    expect(s.status).toBe(0);
    const compute = s.templates['OpenWebUI-Compute'];
    expect(distribution(compute).WebACLId).toBe(WEB_ACL);
    expect(resourcesOfType(compute, 'AWS::WAFv2::WebACL')).toEqual([]);
  }, TIMEOUT);

  test('a named environment reads its own key in the config file, not the default deployment\'s', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-edge-test-'));
    try {
      const file = path.join(dir, 'deploy.config.json');
      fs.writeFileSync(file, JSON.stringify({ waf: 'on', devWebAclArn: WEB_ACL }));
      const args = [...CREDENTIAL_FREE_ARGS, ...IMAGE_ARGS, ...ADDRESS_ARGS,
        '-c', `deployConfig=${file}`, '-c', 'metering=off', '-c', 'environment=dev'];
      const s = synthesize(args);
      expect(s.status).toBe(0);
      const compute = s.templates['OpenWebUI-Dev-Compute'];
      expect(distribution(compute).WebACLId).toBe(WEB_ACL);
      expect(resourcesOfType(compute, 'AWS::WAFv2::WebACL')).toEqual([]);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  }, TIMEOUT);

  test.each([
    ['a value that is neither on nor off', ['-c', 'waf=true'], 'waf must be "on" or "off", got "true"'],
    ['both ways at once', ['-c', 'waf=on', '-c', `webAclArn=${WEB_ACL}`], 'give one of them'],
    ['a regional web ACL', ['-c', `webAclArn=${WEB_ACL.replace('global', 'regional')}`], 'webAclArn must be a CloudFront web ACL'],
    ['a web ACL of another region', ['-c', `webAclArn=${WEB_ACL.replace('us-east-1', 'eu-west-1')}`], 'webAclArn must be a CloudFront web ACL'],
  ])('%s is refused', (_what, extra, message) => {
    expect(refused([...ARGS, ...extra])).toContain(message);
  }, TIMEOUT);

  test.each([
    ['$LATEST', `${EDGE_FUNCTION}:$LATEST`],
    ['an alias', `${EDGE_FUNCTION}:live`],
    ['a function with no version', EDGE_FUNCTION],
    ['a version of another region', EDGE_FUNCTION_VERSION.replace('us-east-1', 'eu-west-1')],
    ['a version number with something after it', `${EDGE_FUNCTION_VERSION}:live`],
    ['version 0', `${EDGE_FUNCTION}:0`],
    ['something that is not a function', WEB_ACL],
  ])('edgeViewerRequestArn: %s is refused, and the message says what CloudFront takes', (_what, arn) => {
    const output = refused([...ARGS, '-c', `edgeViewerRequestArn=${arn}`]);
    expect(output).toContain('edgeViewerRequestArn must be a numbered version of a Lambda function in us-east-1');
    expect(output).toContain(`Got ${JSON.stringify(arn)}.`);
  }, TIMEOUT);

  test('edgeViewerRequestArn given empty is refused: an empty value must not take the function off', () => {
    expect(refused([...ARGS, '-c', 'edgeViewerRequestArn='])).toContain('edgeViewerRequestArn is empty');
  }, TIMEOUT);

  test('edgeViewerRequestArn in the config file: a named environment reads its own key, and only a string is taken', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-edge-test-'));
    try {
      const file = path.join(dir, 'deploy.config.json');
      const args = [...CREDENTIAL_FREE_ARGS, ...IMAGE_ARGS, ...ADDRESS_ARGS,
        '-c', `deployConfig=${file}`, '-c', 'metering=off', '-c', 'environment=dev'];
      // The plain key is the default deployment's: the dev deployment does not take it.
      fs.writeFileSync(file, JSON.stringify({
        edgeViewerRequestArn: `${EDGE_FUNCTION}:1`, devEdgeViewerRequestArn: EDGE_FUNCTION_VERSION,
      }));
      const s = synthesize(args);
      if (s.status !== 0) throw new Error(s.output);
      expect(distribution(s.templates['OpenWebUI-Dev-Compute']).DefaultCacheBehavior.LambdaFunctionAssociations).toEqual([
        { EventType: 'viewer-request', LambdaFunctionARN: EDGE_FUNCTION_VERSION },
      ]);

      fs.writeFileSync(file, JSON.stringify({ devEdgeViewerRequestArn: [EDGE_FUNCTION_VERSION] }));
      expect(refused(args)).toContain('edgeViewerRequestArn must be a numbered version');
      fs.writeFileSync(file, JSON.stringify({ devEdgeViewerRequestArn: '' }));
      expect(refused(args)).toContain('devEdgeViewerRequestArn is empty');
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  }, TIMEOUT);

  test('signedHealthPublicKey: /health alone gets a behavior that needs a signature and runs no function of the operator\'s', () => {
    const functionArgs = [...ARGS, '-c', `edgeViewerRequestArn=${EDGE_FUNCTION_VERSION}`];
    const without = synthesize(functionArgs);
    const given = withConfigFile({ signedHealthPublicKey: rsaKey(2048).publicKey }, functionArgs);
    if (given.status !== 0) throw new Error(given.output);
    const compute = given.templates['OpenWebUI-Compute'];
    const config = distribution(compute);
    const [keyId] = Object.keys(compute.Resources).filter((id) => compute.Resources[id].Type === 'AWS::CloudFront::PublicKey');
    const [groupId] = Object.keys(compute.Resources).filter((id) => compute.Resources[id].Type === 'AWS::CloudFront::KeyGroup');

    expect(config.CacheBehaviors).toHaveLength(1);
    const [behavior] = config.CacheBehaviors;
    expect(behavior.PathPattern).toBe('/health');
    expect(behavior.TrustedKeyGroups).toEqual([{ Ref: groupId }]);
    expect(behavior.LambdaFunctionAssociations).toBeUndefined();
    expect(behavior.AllowedMethods).toEqual(['GET', 'HEAD']);
    expect(behavior.ViewerProtocolPolicy).toBe('https-only');
    // The same way to the application as every other path, and never from a cache.
    for (const key of ['TargetOriginId', 'CachePolicyId', 'OriginRequestPolicyId', 'ResponseHeadersPolicyId']) {
      expect(behavior[key]).toEqual(config.DefaultCacheBehavior[key]);
    }
    expect(compute.Resources[groupId].Properties.KeyGroupConfig.Items).toEqual([{ Ref: keyId }]);
    // Names are the whole account's in CloudFront: the Region tells two deployments apart.
    expect(compute.Resources[groupId].Properties.KeyGroupConfig.Name).toBe('OpenWebUI-Compute-signed-health-us-east-1');
    expect(compute.Outputs?.SignedHealthKeyPairId.Value).toEqual({ Ref: keyId });

    // Nothing else changes: every other path keeps the function and needs no signature.
    const before = distribution(without.templates['OpenWebUI-Compute']);
    expect(before.CacheBehaviors).toBeUndefined();
    expect({ ...config, CacheBehaviors: undefined }).toEqual({ ...before, CacheBehaviors: undefined });
    expect(config.DefaultCacheBehavior.TrustedKeyGroups).toBeUndefined();
  }, TIMEOUT);

  test('signedHealthPublicKey: another key is another resource; an ECDSA P-256 key and a file\'s named key are taken', () => {
    const args = [...ARGS, '-c', 'environment=dev'];
    const keyIds = [rsaKey(2048).publicKey, ecKey('P-256').publicKey].map((publicKey) => {
      const s = withConfigFile({ devSignedHealthPublicKey: publicKey }, args);
      if (s.status !== 0) throw new Error(s.output);
      const keys = Object.entries(s.templates['OpenWebUI-Dev-Compute'].Resources as Record<string, any>)
        .filter(([, r]) => r.Type === 'AWS::CloudFront::PublicKey');
      expect(keys).toHaveLength(1);
      expect(keys[0][1].Properties.PublicKeyConfig.EncodedKey).toBe(publicKey);
      return keys[0][0];
    });
    expect(new Set(keyIds).size).toBe(2);

    // The plain key is the default deployment's: the dev deployment does not take it.
    const s = withConfigFile({ signedHealthPublicKey: rsaKey(2048).publicKey }, args);
    if (s.status !== 0) throw new Error(s.output);
    expect(distribution(s.templates['OpenWebUI-Dev-Compute']).CacheBehaviors).toBeUndefined();
  }, TIMEOUT);

  test('signedHealthPublicKey given empty is refused: an empty value must not take the behavior off', () => {
    const args = [...ARGS, '-c', 'environment=dev'];
    expect(withConfigFile({ signedHealthPublicKey: '' }, ARGS).output).toContain('signedHealthPublicKey is empty');
    expect(withConfigFile({ devSignedHealthPublicKey: '' }, args).output).toContain('devSignedHealthPublicKey is empty');
  }, TIMEOUT);

  test.each([
    ['a private key', () => rsaKey(2048).privateKey],
    ['a public key with the private key after it', () => { const k = rsaKey(2048); return k.publicKey + k.privateKey; }],
    ['an RSA key of 3072 bits', () => rsaKey(3072).publicKey],
    ['an ECDSA key on another curve', () => ecKey('P-384').publicKey],
    ['text that only looks like a key', () => '-----BEGIN PUBLIC KEY-----\nAAAA\n-----END PUBLIC KEY-----\n'],
  ])('signedHealthPublicKey: %s is refused, and the message does not repeat it', (_what, make) => {
    const value = make();
    const { status, output } = withConfigFile({ signedHealthPublicKey: value }, ARGS);
    expect(status).not.toBe(0);
    expect(output).toContain('signedHealthPublicKey must be one public key in PEM');
    for (const line of value.split('\n').filter((l) => l && !l.startsWith('-----'))) expect(output).not.toContain(line);
  }, TIMEOUT);

  test('waf=on outside us-east-1 is refused and says what to do instead', () => {
    const args = ARGS.map((a) => (a === 'region=us-east-1' ? 'region=eu-west-1' : a));
    const output = refused([...args, '-c', 'waf=on']);
    expect(output).toContain('a web ACL for CloudFront exists only in us-east-1 (this stack: eu-west-1)');
    expect(output).toContain('-c webAclArn=');
  }, TIMEOUT);
});
