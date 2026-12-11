# Open WebUI upgrade and rollback runbook

[Documentation home](README.md) · [Deployment guide](AWS_DEPLOYMENT_GUIDE.md) ·
[Gateway integration](GATEWAY_INTEGRATION_GUIDE.md)

This repository vendors no Open WebUI source and builds no application image.
A supported deployment runs an official `ghcr.io/open-webui/open-webui` release
and installs the AWS integration at runtime. An upgrade therefore changes the
selected image while preserving and revalidating the database and integration
contracts.

> [!CAUTION]
> Open WebUI is a separately licensed third-party application. Review its
> release notes and license, test the target release in an isolated environment,
> and own the database migration/rollback outcome. This sample does not certify
> an upstream release.

## Image-selection contract

The deployed image is a digest, pinned in the ignored
`infra/deploy.config.json` (`openWebuiImage`). It changes only when a deploy
names another image: `OPEN_WEBUI_IMAGE` in the ignored root `.env` file,
`./deploy.sh --image <reference>`, or `./deploy.sh --image-latest`. There is no
default; a deploy with no pin and no image named stops.

| Selection | Supported deploy behavior |
|---|---|
| Nothing named | The digest pinned by the last deploy is deployed again. A redeploy never moves the version. |
| `--image-latest` | `deploy.sh` discovers the latest official release tag and resolves its multi-architecture GHCR index to a digest. The deploy stops if either step fails. |
| Official release tag | The resolver replaces the tag with its immutable digest. If registry access fails, the deploy stops: a tag is never deployed. A tag left in `.env` is resolved again at each deploy. |
| Official digest | The exact reference is used without registry resolution. This is the most reproducible selection and the rollback format to record. |
| Custom registry/reference | Accepted only as a digest; the repository cannot claim official provenance for it. |

Do not set `:latest`; upstream uses it for a main-branch image rather than a
release. Bare CDK has no fallback image either: synthesis refuses a missing
image and a reference that is not a digest.

A named environment (`./deploy.sh --environment dev`) has a pin of its own
(`devOpenWebuiImage`, `prodOpenWebuiImage`): upgrading one deployment does not
move another. `--image` or `--image-latest` beside an `OPEN_WEBUI_IMAGE` line
in `.env` is refused, because the line is read on every deploy and the next
one would go back to it.

## 1. Record the running state

Confirm the account and region first:

```bash
aws sts get-caller-identity --profile YOUR_PROFILE
```

Record the image reference CloudFormation knows (the stack is
`OpenWebUI-Dev-Compute` or `OpenWebUI-Prod-Compute` for a named environment):

```bash
aws cloudformation describe-stacks \
  --stack-name OpenWebUI-Compute \
  --profile YOUR_PROFILE --region us-east-1 \
  --query "Stacks[0].Outputs[?OutputKey=='AppImageUri'].OutputValue" \
  --output text
```

It is a digest, and the same one as `openWebuiImage` in
`infra/deploy.config.json` on the machine that deployed it. Also record:

- current task-definition revision;
- current application URL;
- whether metering and scheduled model refresh are enabled;
- Aurora cluster identifier and latest restorable time;
- current stack status and any active alarms; and
- the image line in `.env`, if there is one, without copying secrets into the
  change record.

## 2. Select and inspect the target

Release notes are published at
<https://github.com/open-webui/open-webui/releases>. Choose an official release
that you have reviewed rather than asserting that the newest release is safe.

Preview resolution without changing AWS resources:

```bash
# Resolve the current latest official release
python3 scripts/resolve-owui-image.py

# Resolve a chosen official tag
python3 scripts/resolve-owui-image.py \
  ghcr.io/open-webui/open-webui:vX.Y.Z
```

Record the returned digest. If resolution warns and returns a tag, the registry
could not be reached: `deploy.sh` stops on that reference.

### Known integration contracts to compare

This list is not exhaustive; it identifies repository-specific seams that need
explicit attention:

- container startup command and `bash start.sh`;
- `/health` behavior and startup timing;
- supported environment variables for OIDC, S3, Redis/WebSocket state, and
  pgvector;
- database migration compatibility and whether mixed old/new tasks are allowed;
- `config`, `function`, and OAuth-session database models used by the seeders
  and Claude pipe;
- OpenAI connection configuration (`auth_type: system_oauth`, headers,
  `api_type: responses`, prefixes, model IDs);
- OAuth manager/session access used to obtain the user's token;
- global filter inlet/outlet hooks and persisted assistant-message usage shape;
- streaming, tool, image, and usage conventions used by the Claude pipe; and
- Python/boto3 availability used by the runtime bootstrap.

Review upstream source/release changes for each seam. Database, auth, startup,
and usage-persistence changes deserve an isolated deployment even if the UI
looks unchanged.

## 3. Protect the database

Upstream migrations run when the new container starts. There is no separate
migration step in this repository and no guaranteed schema downgrade.

Before deploying:

1. create an Aurora cluster snapshot with a unique, compliant identifier;
2. wait for the snapshot to become `available`;
3. verify point-in-time restore state and retention;
4. record how a restored cluster would be connected to a replacement stack; and
5. read the upstream release's mixed-version guidance.

Example after substituting the verified cluster identifier:

```bash
SNAP="pre-owui-vX-Y-Z-$(date +%Y%m%d-%H%M%S)"

aws rds create-db-cluster-snapshot \
  --db-cluster-identifier YOUR_CLUSTER_ID \
  --db-cluster-snapshot-identifier "$SNAP" \
  --profile YOUR_PROFILE --region us-east-1

aws rds wait db-cluster-snapshot-available \
  --db-cluster-snapshot-identifier "$SNAP" \
  --profile YOUR_PROFILE --region us-east-1
```

A successful image rollback does not reverse a schema migration. The snapshot
or point-in-time restore plan is the database rollback.

The default upgrade is a rolling one: the new task starts and migrates the
database while the old task still runs on it. The old task goes on until the
new one is healthy, and for the load balancer's deregistration delay (300
seconds) after that. Where the release notes forbid mixed versions, or a
migration removes or renames something the running release reads, a snapshot
taken now is taken with the old release still writing. Take it inside
[A release that forbids mixed versions](#a-release-that-forbids-mixed-versions)
instead, after the service has stopped.

## 4. Test outside the main environment

Deploy the target digest to an isolated account/environment with representative
configuration and non-sensitive data. Verify:

- Cognito sign-in, sign-out, group/role mapping, and callback URLs;
- upstream migrations and application health;
- startup seeding of `gw`, `gwr`, the Claude pipe, and the metering filter when
  enabled;
- model discovery and one real streamed response in each non-empty lane;
- WebSocket behavior with more than one task if scale-out matters;
- uploads, retrieval/pgvector, Redis-backed shared state, and application
  restart;
- admin actions and ordinary-user restrictions;
- provider usage persistence and metering settlement when enabled; and
- rollback to the recorded prior digest against an appropriate database copy.

Do not use a model-list HTTP 200 as the only inference check.

**Time the migration.** Run the target on a copy of the main database (a
cluster restored from its snapshot) and read the new task's log: from
Alembic's first `Running upgrade` line to the server's first line. A new
task has the health check grace period (`healthCheckGraceSeconds`, 180
seconds by default) to become healthy; past it the service stops the task, in
the middle of the migration if that is where it is. If the migration's time
plus 240 seconds is more than the grace, set the grace to that sum before
the upgrade
([the grace period](#the-grace-period-covers-the-migration)).

## 5. Deploy the target

Name the reviewed digest: add `--image <reference>` to the command below, or
set it in `.env` (not both):

```bash
OPEN_WEBUI_IMAGE=ghcr.io/open-webui/open-webui@sha256:YOUR_TARGET_DIGEST
```

Run the supported path with every feature flag the deployment already uses:

```bash
./deploy.sh --profile YOUR_PROFILE --region us-east-1

# Metering-enabled deployment:
./deploy.sh --metering --profile YOUR_PROFILE --region us-east-1
```

A deployment that lets people register their own account passes
`--self-signup` (or `SELF_SIGNUP=on` in `.env`) on every deploy; without
it the deploy closes registration
([deployment guide](AWS_DEPLOYMENT_GUIDE.md#4-review-registration-and-groups)).
The same holds for `--waf` (`WAF=on`): a deploy without it takes the web
ACL off the distribution and deletes it
([deployment guide](AWS_DEPLOYMENT_GUIDE.md#web-acl-aws-waf)).

If scheduled capability refresh is enabled, retain
`ENABLE_MODEL_REFRESH=true` in `.env`. Omitting `--metering` de-wires capture
and admission from newly synthesized Gateway/Compute resources even though an
older Metering stack may remain.

The script prints the selected image. Compare it to the approved digest before
accepting the deployment. The ECS service uses a circuit breaker, healthy-host
alarm, and bake time, but those controls detect deployment health—not every
functional regression.

### A release that forbids mixed versions

The command above replaces tasks one after another, so for some minutes the
old release runs on the schema the new one has migrated. On one measured
rolling upgrade (v0.11.3 to v0.14.0, 27 revisions) the old task ran on the new
schema for 8 minutes 18 seconds and logged a failed query once a second all
that time. It ran 5 minutes 22 seconds past the service's event
`has stopped 1 running tasks`.

For a release that must not run beside the one before it, the path is two
deploys with the snapshot between them: stop the service, wait until the old
tasks have ended, take the snapshot, then run the upgrade. The application is
down from the first deploy until the new task is healthy.

> [!NOTE]
> This path was read from the templates and from AWS's documentation, and its
> parts were measured on the rolling upgrade above. It has not been run from
> end to end. Run it in the isolated environment of section 4 first.

**1. Record the tasks that run now.** The cluster is `open-webui-cluster`
(`dev-open-webui-cluster`, `prod-…` for a named environment), and the service
is the Compute stack's output `ServiceName`. With no deployment in progress:

```bash
aws ecs list-tasks --cluster open-webui-cluster \
  --service-name YOUR_SERVICE_NAME \
  --profile YOUR_PROFILE --region us-east-1 \
  --query 'taskArns' --output text > owui-tasks.txt
cat owui-tasks.txt
```

The file holds one ARN for each running task. Keep it for step 3.

**2. Stop the service.** The usual command with the deployment's flags, and
`--stopped`:

```bash
./deploy.sh --stopped --profile YOUR_PROFILE --region us-east-1
```

- It names no image, so it deploys the pinned digest. With the flags and
  the `.env` of the last deploy, the stop is the only change. A run with
  `--stopped` that names another image is refused.
- `--stopped` (`SERVICE_STOPPED=on`; bare CDK: `-c serviceStopped=on`) sets
  the service's desired count to 0, and the scaling minimum to 0 where the
  service scales. CloudFormation changes the count first and the minimum
  only once the service has settled, so for those minutes the count is
  below the minimum. [Amazon ECS says of that state](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/service-auto-scaling.html):
  if "an alarm initiates a scale-out activity, Service Auto Scaling scales
  the desired count up to the minimum capacity value", while "a scale-in
  activity does not adjust the desired count". A service busy enough to
  scale out can so be started again in those minutes; an idle one should
  not be. Step 3 reads the count either way. The stop holds for that run
  only and is refused in `infra/deploy.config.json`: the next deploy without
  it starts the service again. Do not leave `SERVICE_STOPPED=on` in `.env`.
- From here a person who opens the application gets an error, HTTP 503 from
  the load balancer, which has no task to send the request to. An open chat
  loses its connection. Announce the window before this step.
- The alarm `owui-open-webui-5xx` goes to `ALARM`, and notifies where
  `alarmNotification` is set, if 10 or more requests arrive in each of two
  consecutive 5-minute periods. Nothing else of the deployment alarms on a
  stopped service: with metering on, the block and capture canaries call
  the gateway and not the application, and keep reporting.

**3. Check that the service stayed stopped, and wait until each recorded
task has ended.** First the count, once the deploy has returned. The second
command prints nothing where the service does not scale (the environment
`dev`):

```bash
aws ecs describe-services --cluster open-webui-cluster \
  --services YOUR_SERVICE_NAME \
  --profile YOUR_PROFILE --region us-east-1 \
  --query 'services[0].desiredCount' --output text
aws application-autoscaling describe-scalable-targets --service-namespace ecs \
  --resource-ids service/open-webui-cluster/YOUR_SERVICE_NAME \
  --profile YOUR_PROFILE --region us-east-1 \
  --query 'ScalableTargets[].MinCapacity' --output text
```

Both must read `0`. A minimum that is not 0 means the deploy did not finish:
read its error and run step 2 again. A count that is not 0 with the minimum
at 0 means a scale-out alarm raised it between the deploy's two changes, and
the service has started a task of the old release. Another `--stopped` deploy
changes nothing then, because the template is the same. Set the count
yourself; with the minimum at 0, scaling does not raise it again:

```bash
aws ecs update-service --cluster open-webui-cluster \
  --service YOUR_SERVICE_NAME --desired-count 0 \
  --profile YOUR_PROFILE --region us-east-1 \
  --query 'service.desiredCount' --output text
```

Then the tasks. The deploy may return before they have ended: each one is
first taken off the load balancer, for the deregistration delay of 300
seconds.

```bash
aws ecs describe-tasks --cluster open-webui-cluster \
  --tasks $(cat owui-tasks.txt) \
  --profile YOUR_PROFILE --region us-east-1 \
  --query '{tasks: tasks[].[taskArn,lastStatus,stoppedAt], gone: failures[].[arn,reason]}'
```

Go on when every task reads `STOPPED` with a time in `stoppedAt`. ECS returns
a stopped task for at least an hour; after that it is under `gone` with the
reason `MISSING`, which is ended too. (An empty file in step 1 means no task
ran: there is nothing to wait for.)

Then check that the service started no other task after step 1:

```bash
aws ecs list-tasks --cluster open-webui-cluster \
  --service-name YOUR_SERVICE_NAME \
  --profile YOUR_PROFILE --region us-east-1 \
  --query 'taskArns' --output text
```

It must print nothing. If it prints a task, read the count again as at the
top of this step, and set it to 0 if it is not; then add the task to the
file and wait for it in the same way. This command alone is not the wait, and neither
is the service's running count: `list-tasks` returns tasks whose desired
status is `RUNNING` unless asked otherwise, and a task that is being stopped
no longer has that desired status while its process still runs and writes.

**4. Take the snapshot** with the commands of
[section 3](#3-protect-the-database), and wait until it is `available`. No
task of the service is connected to the database now, so the snapshot is the
state the old release left.

**5. Check the deployment alarm.** `owui-open-webui-no-healthy-hosts`
(`<environment>-open-webui-no-healthy-hosts`) must read `OK`:

```bash
aws cloudwatch describe-alarms --alarm-names owui-open-webui-no-healthy-hosts \
  --profile YOUR_PROFILE --region us-east-1 \
  --query 'MetricAlarms[0].StateValue' --output text
```

A target group with no target publishes no datapoint and the alarm does not
count missing data, so a stop should leave it `OK`. It matters because of
what [Amazon ECS does with an alarm that is already in `ALARM`](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/deployment-alarm-failure.html)
when a deployment starts: it does not monitor alarms for that deployment.
Only the circuit breaker would then end a failed upgrade. If it reads
`ALARM`, read its state reason
([deployment guide](AWS_DEPLOYMENT_GUIDE.md#compute-stack-fails-with-ecs-deployment-alarm-detected))
and go on only once it is `OK`.

**6. Run the upgrade.** The command at the top of
[section 5](#5-deploy-the-target), with the target digest and without
`--stopped`. It puts the count and the scaling
minimum back with the new image, in one CloudFormation update. Then validate
as in section 6.

#### The grace period covers the migration

`healthCheckGraceSeconds` is how long a new task has before health checks
count against it: 180 seconds by default, up to 3600. On the measured upgrade
the migration took 3.6 seconds, the server started 22 seconds after the task,
and the target turned healthy between 134 and 182 seconds after it (the
metric has one point a minute, so the moment is known no closer). Start-up
and the load balancer's checks take nearly all of the default. Where the
migration on the copy of the database (section 4) takes longer than a few
seconds, set the grace to the migration's time plus 240 seconds (the
measured 182 and a margin), in
`infra/deploy.config.json` (`devHealthCheckGraceSeconds`,
`prodHealthCheckGraceSeconds` for a named environment) before the upgrade:

```json
{ "healthCheckGraceSeconds": 900 }
```

The alarm that gates the deployment follows it: it waits the larger of 15
minutes and the grace in whole minutes plus 5, so it does not roll back a
migration the grace allows. A long grace also means that a task which never
becomes healthy is found that much later. Take the key out again once the
upgrade is validated; the next deploy puts the default back.

#### When the upgrade fails

A task that does not become healthy within the grace is stopped and replaced;
after repeated failures the circuit breaker, or the alarm, fails the
deployment and CloudFormation rolls the Compute stack back (a stack the
deploy updated before Compute stays updated). The template it rolls back to
is the stopped one: the old image with a desired count of 0. The service
ends stopped, and nothing restarts against the migrated database in a loop.
While the rollback is under way, ECS may start the old image once or more,
until the rollback's count of 0 ends that. What such a task does is in
[section 7](#when-the-previous-image-cannot-start-on-the-migrated-database);
the snapshot of step 4 is from before any of it.

Read the stopped task's log (`/ecs/open-webui`; `/ecs/dev-open-webui`,
`/ecs/prod-…` for a named environment) before the next step. The database
may be migrated in full, in part or not at all.

- **The migration ran out of time:** set a longer grace (above) and run the
  upgrade again. `deploy.sh` saved the target digest as the pin before the
  failed deploy, so the same command without an image deploys the target.
- **Anything else:** [roll back](#7-roll-back) to the snapshot of step 4.

## 6. Validate after deployment

- [ ] CloudFormation and ECS deployment report complete/stable.
- [ ] Running tasks use the approved image digest.
- [ ] ALB targets remain healthy through the bake window.
- [ ] Cognito login/logout and role/group mapping work.
- [ ] The seeder reports success without blocking application startup.
- [ ] Chat Completions lane lists and streams a response.
- [ ] Responses lane lists and streams a response.
- [ ] Claude discovery and Messages translation work in a region where Claude
      is available.
- [ ] Uploads, retrieval, WebSocket updates, and restart persistence work.
- [ ] If metering is enabled: a representative request creates/settles usage,
      pricing remains fresh, admin/self-service authorization works, and no new
      DLQ/alarm condition appears.
- [ ] Logs contain no new migration, auth, schema, or integration errors.

Record the new digest and validation evidence in the change record.

## 7. Roll back

If the target is unhealthy, the deployment controls may return ECS to the prior
task definition. For a regression discovered later, name the digest recorded in
step 1 (`--image`, or the `.env` line) and run the same supported deployment
command/feature flags.

```bash
OPEN_WEBUI_IMAGE=ghcr.io/open-webui/open-webui@sha256:PREVIOUS_DIGEST
./deploy.sh --profile YOUR_PROFILE --region us-east-1
# include --metering, --self-signup and --waf when applicable
```

Then repeat the validation checklist. If the prior application cannot use the
new schema, do not repeatedly restart it against that database. Execute the
predefined Aurora restore/replacement plan and preserve the failed environment
for diagnosis if policy allows.

### When the previous image cannot start on the migrated database

Open WebUI migrates the schema forward only. A release started on a database
that a later release has migrated finds a revision it does not have
(Alembic's `Can't locate revision`). At v0.11.3 and at v0.14.0 the start-up
code raises that error again (`run_migrations` in
`backend/open_webui/config.py`), so the process exits: deploying the previous
digest onto that database gives a service whose tasks start and exit, and the
deploy fails. This was read in the source and not run. Read the same function
in the release you would go back to: one that only logs the error starts and
runs on the newer schema, which is the mixed state this path avoids. The
order is:

1. Stop the service if it runs: `./deploy.sh --stopped`, then read the
   count and wait for the tasks as in
   [A release that forbids mixed versions](#a-release-that-forbids-mixed-versions).
   The stop keeps the pinned image, which after an upgrade is the target.
2. Restore the database: the snapshot taken with the service stopped, or a
   point in time before the new release's first task started. Connect the
   restored cluster as recorded in section 3. What people wrote after that
   point is lost.
3. Deploy the previous digest (`--image`, or the `.env` line) without
   `--stopped`, with the deployment's flags.

## Capability refresh is a separate change

An Open WebUI upgrade does not require a model-capability refresh. Keep image
and model-menu changes separate when possible so failures have one cause.

To update the checked-in snapshot deliberately:

```bash
aws sts get-caller-identity --profile YOUR_PROFILE
python3 scripts/probe-model-capabilities.py \
  --profile YOUR_PROFILE \
  --region us-east-1 \
  --out config/model-capabilities.json \
  --yes

git diff -- config/model-capabilities.json
./deploy.sh --profile YOUR_PROFILE --region us-east-1
```

See the [gateway guide](GATEWAY_INTEGRATION_GUIDE.md#operating-the-model-catalog).

## Historical metering migrations

Older installations may predate the current pricing catalog or console GSIs.
Their migration rationale and one-time procedures are preserved under the
[historical plans index](plans/README.md). Treat those records as version-bound
history: inspect the live table/schema and current CDK before applying a
historical command.

## Change-record minimum

For each upgrade, retain:

- old and new image digests;
- upstream release link and reviewed integration changes;
- database snapshot/restore identifiers;
- enabled deployment flags;
- test environment and results;
- production/evaluation deployment result and alarms;
- post-deploy lane and metering evidence; and
- rollback decision/result, if used.
