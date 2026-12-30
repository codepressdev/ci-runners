# EC2 spot instances

The `ec2_spot` provider runs each GitHub Actions job of its classes on its own single-use EC2 instance. It launches spot capacity and falls back to on-demand. It is ordinary ci-runners software: it needs no third-party runner service and no license. It is an optional capacity provider plugin (`linux/providers.py`), and nothing uses it until config names it.

- `linux/ec2_spot/provider.py`: the provider, its override hooks and the `/host/*` routes.
- `linux/ec2_spot/aws.py`: a stdlib AWS client (Signature Version 4, the EC2 Query API and Service Quotas).
- `linux/ec2_spot/vcpu_pool.py`: the numbers behind the shared vCPU pool (see Shared vCPU pool).
- `linux/ec2_spot/settings.schema.json`: every setting, its default and its meaning.
- `linux/ec2_spot/agent/agent.py` and `ci-spot-agent.service`: the agent that runs on each instance.
- `linux/ec2_spot/build_ami.py` and `ami-setup.sh`: the image builder, which bakes the image from a toolchain profile (see Building the image).

## How a job runs

1. A trusted job of an `ec2_spot` class is queued. The scheduler wants a runner for it.
2. In webhook mode, the provider first reads the job back from GitHub (`GET /repos/{owner}/{repo}/actions/jobs/{job_id}`). The job must exist, be queued and ask for the class's labels; otherwise nothing is launched (`confirm_webhook_jobs`). This defends against a leaked webhook secret. The webhook's HMAC check is unchanged. GitHub's job API can lag the webhook by a second or two, so a job it does not find yet is read again 1, 2, 4 and 8 s later (`confirm_rechecks`, log `ec2_confirm_recheck`) before it is refused and held for `launch_backoff_s` (`confirm_refused`). A job that is not queued or asks for other labels is refused at once.
3. The provider launches one instance for the job: a `CreateFleet` of type `instant` for one instance, spot with `price-capacity-optimized` over every instance type and subnet of the class. When no spot pool has capacity, it repeats the launch on-demand. A class with `type_order` `"strict"` asks for its types on spot one at a time instead (see Instance type order). The instance's user data carries a random per-instance token; the controller keeps only its SHA-256, as an instance tag.
   GitHub gives a runner any queued job whose labels match, so the runner of the instance launched for one job may take another. The job it was launched for is then unserved again (log `ec2_job_instance_moved`) and gets a launch of its own. A second launch for a job whose instance still serves it is surplus: it gets no runner config and the reaper takes it (`surplus_launches`). One job causes at most 2 surplus launches while it is queued (`surplus_capped`).
4. The instance becomes one capacity provider, `<provider>:<instance id>`, with one VM slot. The scheduler mints a just-in-time runner config for it.
5. The agent on the instance posts `/host/hello` with its token and receives the runner config, once. It runs the runner as an unprivileged user.
6. If AWS schedules a spot reclaim, the agent posts `/host/interrupt` once. The provider records the notice with the job and instance (`fleet.interrupts`, the `on_interrupt` hook) and hands it to the scheduler, which re-runs the job on-demand if it fails (see Re-running jobs lost to a reclaim). A notice that arrives while the runner has no job yet is handed over again for the job GitHub gives that runner afterwards (see Notices before a job is bound).
7. When the runner exits, the agent posts `/host/exit` and powers off. The launch sets `InstanceInitiatedShutdownBehavior=terminate`, so powering off terminates the instance. The scheduler retires the VM and terminates the instance too.

On every tick the reaper terminates:

- an instance that has had no runner config `hello_timeout_s` after launch (a boot that hung, or a second launch for one job);
- an instance still running `exit_grace_s` after its job ended;
- an instance tagged for this deployment that the provider neither launched nor re-adopted, unless it is running a job (see Replacing the controller);
- an adopted instance whose runner GitHub has listed as idle (registered, not busy) for `hello_timeout_s`;
- an instance found stopped;
- an instance that got a spot notice before it had its runner config, at once (`reaped_interrupted_unconfigured`);
- an idle warm instance `max_idle_s` after its launch, or at once after a spot notice (see Warm pool).

Every `template_sweep_s` it also deletes this deployment's per-launch launch template versions that are older than `template_version_max_age_s` (see Launch template). Each one holds an instance token in its user data. It is normally deleted as soon as its launch is answered; the sweep catches the ones a failed delete or a controller that stopped between create and delete left behind.

After a scheduler restart, the provider re-adopts the instances the scheduler saved and reads their state back from their tags. It terminates the rest of the deployment's instances. A re-adopted instance is never reaped for `hello_timeout_s`, because a lost "configured" tag would not prove it never got its runner config. The scheduler retires one whose runner never comes online.

### Replacing the controller

A new controller instance (an Auto Scaling group's instance refresh after a launch template change, say) starts with no `state.json`, so the scheduler re-adopts nothing. The provider's first sweep then finds the previous controller's instances, and sorts each live one by its tags and by GitHub:

- **Running a job: adopted.** An instance tagged `ci-runners:configured` had its runner config, so its runner has or is about to have a job. So does one whose runner GitHub's runner listing (`GET /repos/{owner}/{repo}/actions/runners`, the primary repository) shows busy, when the previous controller died before it could write that tag. The provider keeps such an instance, with the token hash from its tag, so the agent's `/host/exit` and `/host/interrupt` are still accepted. It is never handed to the scheduler, which has no VM for it, so the job runs to the end untouched. The provider finds the job by its runner's name (`fc-ci-<instance id>`) in the scheduler's job view, to fill in a spot notice's run and to see the job end. It terminates the instance `exit_grace_s` after the job ends (the agent's exit, or GitHub's `completed` event), if the agent has not powered it off by then. It also terminates one whose runner GitHub has listed as idle (registered, not busy) for `hello_timeout_s`. A runner GitHub does not list proves nothing, because it may be registered in another repository.
- **Booting or idle: terminated.** An instance without the configured tag, whose runner GitHub does not list as busy, has no job running: it is booting, idle, or (in the few seconds between a hello and its runner taking a job, when the previous controller died before it could tag it) about to start one. It is a stray and is terminated at once. Its job is still queued, and the new controller launches an instance of its own for it. Its agent would get 403 from the new controller's `/host/hello` and power off anyway.
- **GitHub not answering.** Adoption by the configured tag needs nothing from GitHub. When the runner listing fails (an outage or a rate limit, logged as `ec2_runner_list_failed`), an instance without the tag is left alone for that sweep (`adoption_deferred`). It is decided at the first sweep the listing answers, or taken for a stray once `hello_timeout_s` has passed since its launch.

The journal logs `ec2_adopted` for each adopted instance (instance, class, job, `configured_at`, `runner_busy`). `/status.json` shows the live ones under `remote.adopted`, and the counters `adopted`, `reaped_adopted_idle`, `adoption_deferred` and `runner_list_failed`. The agent needs nothing from the controller while its runner runs: it only posts a spot notice and its exit. So a replacement that keeps `controller_url` lets an adopted job report both. Where `controller_url` is the controller's own private address and the new controller has a new one, the agent's exit and spot notice go nowhere. The job still finishes, and the agent powers off after its exit retries run out. The new controller terminates the instance `exit_grace_s` after GitHub reports the job completed. But a spot reclaim in that window is not re-run automatically, because the notice never arrives. Give the controller a stable address (a fixed private IP on its network interface, or a private DNS name) to keep it.

While two controllers overlap, each terminates the other's launches that have not had their runner config yet, as strays. Their jobs stay queued and get new instances.

A job whose instance dies before its runner takes the job (a crash at boot, say) gets a new instance on a later pass. Each job has at most one live instance at a time, and the scheduler's never-online hold slows launches for a class whose runners keep failing to come online.

## Enabling it

The scheduler runs on a controller: any small Linux instance in the same VPC as the runners. In config.json, add the plugin and mark its classes with its provider name:

```json
{
  "providers": {
    "plugins": [
      {
        "module": "ec2_spot",
        "provider": "ec2",
        "settings": {
          "region": "us-east-1",
          "deployment": "acme-ci",
          "controller_url": "http://192.0.2.10:8788",
          "launch_template_id": "lt-0123456789abcdef0",
          "subnets": ["subnet-0aaa", "subnet-0bbb", "subnet-0ccc"],
          "image_id": "ami-0123456789abcdef0",
          "tags": { "cost-center": "ci" },
          "classes": {
            "spot-4": {
              "max_instances": 20,
              "instance_types": ["m7i.xlarge", "m6i.xlarge", "m7a.xlarge"]
            },
            "spot-16": { "max_instances": 5, "vcpus": 16, "memory_mib": 65536 }
          }
        }
      }
    ]
  },
  "classes": [
    {
      "name": "spot-4",
      "provider": "ec2",
      "labels": ["self-hosted", "linux", "x64", "spot-4"]
    },
    {
      "name": "spot-16",
      "provider": "ec2",
      "labels": ["self-hosted", "linux", "x64", "spot-16"]
    }
  ]
}
```

`linux/install-scheduler.sh` installs `ec2_spot`'s runtime modules beside the scheduler (`<root>/sched/bin/ec2_spot/`), so the entry needs no `path`, and an override module (see Override hooks) imports `ec2_spot.provider` from there too. `settings.schema.json` documents every setting. `settings.classes` must name exactly the classes of this provider. A class names either `instance_types` or `vcpus` (and optionally `memory_mib`) for attribute-based selection. `192.0.2.10` here stands for the controller's private address.

### arm64 (AWS Graviton) classes

A deployment can run arm64 classes next to its x86_64 ones. Graviton spot capacity often costs less per size, and each vCPU is a full core. Build an arm64 image (`build_ami.py --arch arm64`, see Building the image), then give each arm64 class its own `image_id` and `"arch": "arm64"`:

```json
"classes": {
  "spot-4": {"instance_types": ["m8a.xlarge", "m7a.xlarge", "m6a.xlarge"]},
  "spot-arm-4": {
    "arch": "arm64",
    "image_id": "ami-0fedcba9876543210",
    "instance_types": ["m8g.xlarge", "m7g.xlarge", "c8g.xlarge", "c7g.xlarge"]
  }
}
```

A class without `image_id` or `arch` uses the top-level ones, and the top-level `arch` defaults to x86_64. Each job launches with its class's image and instance types. Give an arm64 class `labels` of its own (for example `arm64` in place of `x64`), so that only jobs built for arm64 ask for it. When the settings load, the provider checks every class's `instance_types` by family name: a `g` after the generation number is Graviton (`m8g`, `c7gn`, `m7gd`, `im4gn`, `g5g`, ...), and every other family of a known series is x86_64 (`m8a`, `m7a`, `m6a`, `c7a`, `c7i`, `m7i`, `g5`, `inf2`, ...). It refuses to start (`plugin_invalid`), naming the class and the type, when:

- a type does not run the class's `arch`, or the top-level `arch` for a class with none (`ec2_arch_mismatch`);
- a class with no `arch` anywhere mixes types of both architectures, because one image runs on one architecture (`ec2_arch_mismatch`);
- a class's `arch` differs from the top-level one, and it has no `image_id` of its own while the top level names one (`ec2_arch_mismatch`);
- a type's family is one it cannot read, such as a Mac family or a typo (`ec2_arch_unknown`).

A config that sets no `arch` loads and launches as before. A class sized by `vcpus` gets instance types of its image's architecture from EC2.

Like every plugin class, these classes serve only trusted jobs of the primary repository, and only while the repository refuses fork pull request workflows (see `untrusted_hold` and `remote_starts_allowed` in `linux/scheduler.py`).

### Instance type order

By default (`"type_order": "any"`) a launch sends all of a class's `instance_types` in one `CreateFleet` with `price-capacity-optimized`, so AWS picks the type: whichever is cheapest or has the most capacity at that moment. When the listed types differ in speed, for example a newer CPU generation listed ahead of an older one as a fallback, a class can rank them instead:

```json
"classes": {
  "spot-4": {"type_order": "strict", "instance_types": ["m8a.xlarge", "m7a.xlarge"]}
}
```

With `"strict"`:

- **Spot, one type at a time.** A launch sends one spot `CreateFleet` for the first type, over every subnet of the class. Only when that answers with nothing but capacity errors (`InsufficientInstanceCapacity` and the others the provider treats as "no capacity in this pool") does it send the next type, and so on down the list. When a type launches, no later type is asked for. Any other error (for example `UnauthorizedOperation`, or an invalid parameter) fails the launch at once, as it does today: neither the next type nor on-demand is tried.
- **On-demand, in list order.** Only after every listed type had no spot capacity does the on-demand fallback (`on_demand_fallback`, on by default) run, once: one `CreateFleet` over every type and subnet with `OnDemandOptions.AllocationStrategy` `prioritized`, each type's `Priority` its place in the list (0 for the first). For on-demand EC2 follows the priorities, so it launches the first type it has capacity for. An on-demand launch that `market_for` picks, such as the reclaim retry, is the same single prioritized request. With `on_demand_fallback` false, a launch whose every type had no spot capacity is a `capacity_miss`, as before.
- **More `CreateFleet` calls.** A launch makes at most one spot `CreateFleet` per listed type, plus one on-demand, each with a per-launch template version of its own. The first type usually answers, so most launches make one call, as before. The calls count against the account's EC2 API rate limits; no new IAM permission is needed.
- **Logs.** Each type that had no spot capacity logs one `ec2_type_capacity_miss` line with the class (`kind`), the `type` and the `job` (`demand` and `"warm": true` for a warm launch), and counts in the `type_capacity_misses` counter, so a deployment can see how often it falls back. The type that launched is in `ec2_launched` (`type`).
- **Idempotency.** Each `CreateFleet` of one launch has its own `ClientToken`: 48 hex digits of the instance token's hash, then `-sp0`, `-sp1`, ... for the spot requests and `-od` for on-demand (at most 64 characters). A retried call for one type (a lost answer) reuses its token, so EC2 answers with the same fleet and never launches a second instance. A class with `"any"` keeps the tokens it had (`-sp`, `-od`).

A warm launch (`min_idle`) goes through the same launch and follows the same order. `"strict"` needs `instance_types`: a class sized by `vcpus` and `memory_mib` with `"strict"`, or any other value than `"any"` or `"strict"`, is refused when the settings load (`ec2_invalid_setting`). AWS's own `capacity-optimized-prioritized` spot strategy does not do this: it treats the priorities as best effort and still favours capacity, so the provider runs the fallback itself.

### Shared vCPU pool

By default each class has a machine count of its own, `max_instances`. AWS limits something else: the vCPUs an account runs in a Region, with one quota for spot and one for on-demand instances of the Standard families. With `vcpu_pool` set, every class draws on those two quotas instead, and the launcher follows them as AWS changes them:

```json
"vcpu_pool": {"on_demand_reserve_vcpus": 32},
"classes": {
  "spot-4": {"type_order": "strict", "instance_types": ["m8a.xlarge", "m7a.xlarge"]},
  "spot-16": {"type_order": "strict", "instance_types": ["m8a.4xlarge", "m7a.4xlarge"]}
}
```

`vcpu_pool` goes beside `classes` in the plugin's `settings`. `{}` turns it on with the defaults, and `null` (the default) leaves it off. The controller's role needs one more action, `servicequotas:GetServiceQuota` (see IAM); without it the pool still works, but learns the limits only from AWS's refusals.

| Setting                   | Default      | Meaning                                                                                                                       |
| ------------------------- | ------------ | ----------------------------------------------------------------------------------------------------------------------------- |
| `on_demand_reserve_vcpus` | 8            | on-demand vCPUs never used, so that a replacement controller, an image build or another server in the account can still start |
| `quota_refresh_s`         | 180          | how often both quotas are read                                                                                                |
| `spot_quota_code`         | `L-34B43A08` | All Standard (A, C, D, H, I, M, R, T, Z) Spot Instance Requests                                                               |
| `on_demand_quota_code`    | `L-1216C47A` | Running On-Demand Standard (A, C, D, H, I, M, R, T, Z) instances                                                              |
| `endpoint_url`            | null         | the Service Quotas endpoint, for a VPC interface endpoint                                                                     |

- **`max_instances` is optional.** A class without it is limited only by the pool. One that sets it keeps it as a cap of its own.
- **Limits.** Both applied quotas are read with `GetServiceQuota`. A raised quota is used within `quota_refresh_s`, with no restart. A lowered one stops no running job. A failed read keeps the last good value and is tried again within 60 s. Before any read has worked, the launcher launches and lets AWS refuse.
- **Usage.** The sweep's `DescribeInstances` lists the whole account and Region instead of this deployment's instances only, in the same call, so there is no extra request. It counts the vCPUs of every Standard instance that is pending, running or shutting down, by market, whoever launched it, plus the launches not answered yet and those that may have run although no answer came. Such a launch keeps its vCPUs until a listing shows its instance, or for `describe_grace_s`, because EC2's listings can lag. Instances of other deployments are only counted, never touched. An instance whose vCPUs neither EC2 nor its type's name gives counts for 192. While a job waits for the vCPUs of machines that have ended, or after a refusal, the listing is read up to every 10 s instead of every `sweep_s`. A controller that has just started launches nothing until the first listing has answered or failed.
- **Which market.** Spot while it has room, then on-demand without asking spot first. A spot launch that finds no capacity falls back only if on-demand has room at that moment, the reserve left out. A reclaim retry goes straight to on-demand. When neither has room, the job waits: no launch, no backoff, no failure.
- **AWS has the last word.** `MaxSpotInstanceCountExceeded` skips the class's other spot types, because they share the quota, and goes to on-demand. `VcpuLimitExceeded` means full, not failed. Either one closes that market until usage has been read again. From then on the launcher uses no more there than that listing counted, and raises this ceiling every 30 s without a refusal (by 16 vCPUs, then 32, and so on), or at once when a higher quota is read. Any other error is a launch failure, as without the pool.
- **Which job.** The oldest waiting job goes first, whatever its class. If it does not fit, the vCPUs that become free are held for it, so smaller jobs cannot starve it. A held job is read back from GitHub first, so one that is no longer queued does not hold room. A job that would not fit even if none of the deployment's own machines ran holds nothing. A class larger than both limits themselves can never start: it logs `ec2_pool_too_small` and is not reported as full.
- **Warm pool.** `min_idle` machines launch only with vCPUs that no waiting job needs. They hold their vCPUs while they are idle. One that launched on-demand because spot was full also serves a job that would have started on spot.
- **Standard families only.** A class with an instance type of another family (`g5`, `p5`, `x2idn`, ...) is refused at load (`ec2_pool_family`), because those have quotas of their own.

`/status.json` shows the pool under `remote.vcpu_pool`. `markets.spot` and `markets.on-demand` each give `limit_vcpus`, `used_vcpus` (`launching_vcpus` of them not answered yet), `reserve_vcpus`, `room_vcpus`, `quota_read_age_s` and `refused_age_s`; `held_for` is the oldest waiting job. `headroom` counts how many machines of a class fit in the room, and is 0 while room is held for another job. When one `/place` answer sends jobs to several classes, what it gives one class is taken from the room of the others. The counters are `pool_full`, `quota_refused_spot` and `quota_refused_on-demand`, and the journal logs `ec2_quota` when a quota changes and `ec2_quota_refused` for each refusal.

`python3 linux/ec2_spot/busy_hour.py` runs a simulated busy hour through the provider against a fake EC2 that enforces both quotas, with the pool and with fixed counts.

### Warm pool

By default every job waits for its own instance to boot. A class's `min_idle` keeps that many of its instances launched ahead of demand, booted and waiting for a job, so a job starts without waiting for a boot:

```json
"classes": {
  "spot-4": {"max_instances": 20, "min_idle": 2, "max_idle_s": 1800, "instance_types": ["m8a.xlarge", "m7a.xlarge"]},
  "spot-arm-4": {"arch": "arm64", "image_id": "ami-0fedcba9876543210", "min_idle": 1, "instance_types": ["m8g.xlarge", "m7g.xlarge"]}
}
```

- **Off by default.** `min_idle` is 0, and a class without it launches only for queued jobs, as before.
- **Its class's own image and types.** A warm instance is launched like any other of its class, through the same hooks (`launch_request` with `job` None), so an arm64 class's warm instances run its arm64 image on its Graviton types, and an x86_64 class's run its own. It carries the tag `ci-runners:warm` (`true`) and `ci-runners:job` `demand`.
- **Waiting.** Its agent boots and polls `/host/hello`, which answers 202 until a job takes it. For a class with `min_idle`, the user data raises the agent's `hello_deadline_s` to at least `max_idle_s + hello_timeout_s`, so the agent does not give up while it waits.
- **Taken by a confirmed job.** When a trusted job of the class is queued, the provider hands it a warm instance in place of a launch of its own: those that have said hello first, then the oldest. In webhook mode the job is read back from GitHub first, as for a launch (`confirm_webhook_jobs`). A job GitHub does not confirm never gets one, and while the read is on its way no instance is launched for the job either. The warm instance then serves that job as an instance launched for it would (it may take another job of the same labels; see How a job runs). Its `hello_timeout_s` counts from when it was handed over.
- **Refilled.** On every tick the provider launches warm instances until the class has `min_idle` idle or on the way, within `max_instances` (and the shared vCPU pool, when it is on) and outside the class's launch backoff. Warm instances count towards `max_instances`. `min_idle` may not exceed it. Spot or on-demand is chosen as for any launch (`market_for(None)`: spot, falling back to on-demand).
- **Recycled.** An idle warm instance is terminated `max_idle_s` (1800) after its launch (`reaped_warm_expired`) and replaced, so the pool never runs an image for long after you change it, and a lost agent costs no more than that. One that has not said hello `hello_timeout_s` after its launch is a hung boot (`reaped_hello_timeout`). On a spot notice an idle one is terminated at once (`reaped_warm_interrupted`); no job ran on it, so the scheduler's reclaim retry is not told.
- **Headroom.** `headroom()`, which `/place` and `/status.json` read, counts idle warm instances and warm launches on the way as starts the class can make now.
- **Cost.** Warm instances cost while they wait, whatever the demand: `min_idle` × the instance price, around the clock, while the controller runs. They get a runner only when the scheduler plans for a trusted job, so while the repository may run fork pull request workflows they wait unused. Set `min_idle` back to 0 to stop launching them; those already up are recycled within `max_idle_s`.
- **Controller replacement.** A new controller takes the previous one's idle warm instances for strays and terminates them (they have no runner config), then launches its own.

`health()` shows `min_idle` and `idle` for each class that has a warm pool, and the counters `launched_warm`, `warm_handed`, `reaped_warm_expired` and `reaped_warm_interrupted`. The journal logs `ec2_warm_handed` (instance, class, job, `idle_s`).

## Re-running jobs lost to a reclaim

A job whose instance got a spot interruption notice and then failed is re-run automatically, once, on on-demand capacity, so a reclaim does not show up as red CI. This is config.json's `retry` section, on by default whenever `providers.plugins` names the `ec2_spot` module:

```json
{ "retry": { "enabled": true, "max_per_job": 1, "check_s": 30 } }
```

1. The scheduler keeps each notice (`linux/reclaim_retry.py`): run id, run attempt, job id, job name and time. It survives a scheduler restart in `state.json`. A replacement controller has no `state.json`, so a notice the previous controller kept for a run still in progress is lost with it.
2. It reads the job's run (`GET /repos/{owner}/{repo}/actions/runs/{run_id}`) every `check_s` until that attempt completes, and at once when the job completes failed. A run that someone re-ran first is left alone.
3. When the attempt has completed, it reads the attempt's jobs (`GET …/actions/runs/{run_id}/attempts/{attempt}/jobs`). Only a job that failed (`failure`, `cancelled` or `timed_out`) and has a notice on record is re-run:
   - when every failed job of the attempt is such a job, with `POST …/actions/runs/{run_id}/rerun-failed-jobs`;
   - otherwise each of them on its own, with `POST …/actions/jobs/{job_id}/rerun`. The scheduler never asks GitHub to re-run a job without a notice.

   GitHub itself also re-runs the dependents of every job it re-runs (the jobs that `needs:` it), whatever their own conclusion, with either call. That is GitHub's rule, and those dependents' re-runs are not counted against `max_per_job`.

4. Each attempt of a run is decided once, and one job (run and job name) is re-run at most `max_per_job` times (default 1): a second reclaim of the re-run does not start a third attempt. The count is kept for 31 days, longer than GitHub lets a run be re-run. A controller that lost its state does not know the re-runs the previous one asked for, so for a job of attempt 2 or later with no re-run on record it counts them from the run's history (`GET …/actions/runs/{run_id}/attempts/{n}` and that attempt's predecessor's jobs). Each earlier attempt that a bot started (`triggering_actor.type` `Bot`, as the App's re-runs are, or no actor given) while the job had failed in the attempt before counts as one re-run (log `reclaim_retry_history`), and the count goes into the record of the re-run that follows, so later attempts hold the limit too. A re-run a person started never counts. A run that has not completed two days after its notice, or that no longer exists, is not re-run.
5. The scheduler records each re-run before it sends the call, so the re-run job is marked even if GitHub's webhook for it arrives before the call's answer. A refused call (4xx) is undone. When the answer never arrives (no reply, or a 5xx), the record is kept, because GitHub may still apply the call later. A kept record can only hold back a re-run, never allow an extra one. The scheduler reads the run again and logs whether the call was taken.
6. When the re-run job (the next attempt, same job name) is queued, the scheduler marks it `job.retry`, so `market_for` launches it on-demand. Its row in `timelines.jsonl` carries `reclaim_retry`: the interrupted job, its attempt, the call and when it was made. The journal logs `reclaim_rerun` (or `reclaim_rerun_failed`, `reclaim_retry_skipped` with a reason).

`/status.json` carries the counts under `retry` (`reruns`, `rerun_calls`, `rerun_failed`, `limit_reached`, `not_failed`, ...).

**Notices before a job is bound.** A runner that registered but has no job yet can get a spot notice. That notice names no run, so the scheduler logs `reclaim_interrupt_unbound` and cannot re-run anything for it. GitHub can still give that runner a queued job during the two minutes before EC2 reclaims the instance, and that job dies with it. So when the scheduler later sees a job bound to an instance that already has a notice, the provider hands the notice over again for that job, with its run id, attempt, job id and name (log `ec2_interrupt_late_bound`, counter `interrupts_late_bound`; the record in `fleet.interrupts` keeps the notice's own time and carries `late_bound: true`). The reclaim retry then treats that job like any other interrupted job. Each job gets this once per instance, and the `ci-runners:notice-job` tag keeps a restarted scheduler from handing it over twice. An instance with a notice also gets no runner config. The agent reads the spot notice before each `/host/hello` as well as while its runner runs, so a reclaim scheduled while it waits for its config is reported first. `/host/hello` then answers 403 `interrupted`, the agent powers off, and the reaper terminates any such instance that has no config yet (`interrupted_unconfigured`). The job it was launched for gets a launch of its own.

What it needs:

- **The GitHub App's Actions permission at Read and write** (it was Read). See [github-app.md](github-app.md) for changing it on an App that already exists; the installation's owner must approve the new permission. While `retry` is on, `doctor` fails `retry_permission` until the installation has it, and every re-run is refused with 403 (counted in `rerun_failed`).
- **No new IAM permission.** The on-demand launch is the same `CreateFleet` the spot fallback already makes, under the same policy.
- A deployment that names its own subclass module instead of `ec2_spot` turns it on with `"retry": {"enabled": true}`. `"enabled": false` turns it off.

## IAM

### The controller

The controller's instance role needs exactly these actions:

| Action                                | Why                                                                                       | Scope                                       |
| ------------------------------------- | ----------------------------------------------------------------------------------------- | ------------------------------------------- |
| `ec2:CreateLaunchTemplateVersion`     | each launch's own version, carrying its user data and `InstanceInitiatedShutdownBehavior` | the deployment's launch templates           |
| `ec2:DeleteLaunchTemplateVersions`    | deleting that version after the launch, and the sweep of leftovers                        | the deployment's launch templates           |
| `ec2:DescribeLaunchTemplateVersions`  | the sweep finds leftover versions (their `VersionDescription` names the deployment)       | `*` (no resource-level permissions)         |
| `ec2:CreateFleet`, `ec2:RunInstances` | launching one instance per job                                                            | instances and volumes tagged for deployment |
| `ec2:CreateTags`                      | tags at launch, then the configured, interrupted and notice-job marks                     | at launch, or on the deployment's instances |
| `ec2:TerminateInstances`              | single use, and the reaper                                                                | instances tagged for the deployment         |
| `ec2:DescribeInstances`               | the sweep, the restart re-adoption and the reaper                                         | `*` (no resource-level permissions)         |
| `servicequotas:GetServiceQuota`       | only with `vcpu_pool`: the account's two Standard vCPU quotas                             | the two quotas                              |
| `iam:PassRole`                        | only when the launch template names an instance profile (it should have no policies)      | the runner role                             |
| `iam:CreateServiceLinkedRole`         | once per account, for spot                                                                | `spot.amazonaws.com`                        |

Reading images and subnets (`ec2:DescribeImages`, `ec2:DescribeSubnets`) is not called by the provider, but `CreateFleet` validates its overrides with them. A policy that grants these, with launches and terminations scoped to the deployment's tag (replace `acme-ci`, the account, region, template and role names):

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "Read",
      "Effect": "Allow",
      "Action": [
        "ec2:DescribeInstances",
        "ec2:DescribeLaunchTemplateVersions",
        "ec2:DescribeImages",
        "ec2:DescribeSubnets"
      ],
      "Resource": "*"
    },
    {
      "Sid": "ReadVcpuQuotas",
      "Effect": "Allow",
      "Action": "servicequotas:GetServiceQuota",
      "Resource": [
        "arn:aws:servicequotas:us-east-1:111122223333:ec2/L-34B43A08",
        "arn:aws:servicequotas:us-east-1:111122223333:ec2/L-1216C47A"
      ]
    },
    {
      "Sid": "LaunchTemplateVersions",
      "Effect": "Allow",
      "Action": [
        "ec2:CreateLaunchTemplateVersion",
        "ec2:DeleteLaunchTemplateVersions"
      ],
      "Resource": "arn:aws:ec2:us-east-1:111122223333:launch-template/lt-0123456789abcdef0"
    },
    {
      "Sid": "LaunchTaggedOnly",
      "Effect": "Allow",
      "Action": ["ec2:CreateFleet", "ec2:RunInstances"],
      "Resource": [
        "arn:aws:ec2:us-east-1:111122223333:instance/*",
        "arn:aws:ec2:us-east-1:111122223333:volume/*"
      ],
      "Condition": {
        "StringEquals": { "aws:RequestTag/ci-runners:deployment": "acme-ci" }
      }
    },
    {
      "Sid": "LaunchFrom",
      "Effect": "Allow",
      "Action": ["ec2:CreateFleet", "ec2:RunInstances"],
      "Resource": [
        "arn:aws:ec2:us-east-1:111122223333:fleet/*",
        "arn:aws:ec2:us-east-1:111122223333:launch-template/lt-0123456789abcdef0",
        "arn:aws:ec2:us-east-1::image/*",
        "arn:aws:ec2:us-east-1:111122223333:subnet/*",
        "arn:aws:ec2:us-east-1:111122223333:network-interface/*",
        "arn:aws:ec2:us-east-1:111122223333:security-group/*"
      ]
    },
    {
      "Sid": "TagAtLaunch",
      "Effect": "Allow",
      "Action": "ec2:CreateTags",
      "Resource": [
        "arn:aws:ec2:us-east-1:111122223333:instance/*",
        "arn:aws:ec2:us-east-1:111122223333:volume/*"
      ],
      "Condition": {
        "StringEquals": { "ec2:CreateAction": ["CreateFleet", "RunInstances"] }
      }
    },
    {
      "Sid": "ManageOwnInstances",
      "Effect": "Allow",
      "Action": ["ec2:TerminateInstances", "ec2:CreateTags"],
      "Resource": "arn:aws:ec2:us-east-1:111122223333:instance/*",
      "Condition": {
        "StringEquals": { "aws:ResourceTag/ci-runners:deployment": "acme-ci" }
      }
    },
    {
      "Sid": "PassRunnerRole",
      "Effect": "Allow",
      "Action": "iam:PassRole",
      "Resource": "arn:aws:iam::111122223333:role/acme-ci-runner",
      "Condition": {
        "StringEquals": { "iam:PassedToService": "ec2.amazonaws.com" }
      }
    },
    {
      "Sid": "SpotServiceLinkedRole",
      "Effect": "Allow",
      "Action": "iam:CreateServiceLinkedRole",
      "Resource": "*",
      "Condition": {
        "StringEquals": { "iam:AWSServiceName": "spot.amazonaws.com" }
      }
    }
  ]
}
```

### The runners

The runner role has no policies. A job must not be able to act on AWS as the instance. Leave `IamInstanceProfile` out of the launch template, or attach a profile whose role has no policies (and drop `PassRunnerRole` above when there is none). The agent needs no AWS permission: it reads only its user data and the spot notice from the instance metadata service.

## Launch template

The launch template carries everything that is the same for every launch. The provider never edits it: for each launch it creates a version based on `launch_template_version` (default `$Default`), adding the user data and `InstanceInitiatedShutdownBehavior=terminate`, then deletes that version after `CreateFleet` answers. The AMI comes from `image_id`, and the instance type and subnet come from the class. An example:

```json
{
  "LaunchTemplateName": "acme-ci-runner",
  "LaunchTemplateData": {
    "SecurityGroupIds": ["sg-0runners"],
    "BlockDeviceMappings": [
      {
        "DeviceName": "/dev/sda1",
        "Ebs": {
          "VolumeSize": 100,
          "VolumeType": "gp3",
          "Iops": 6000,
          "Throughput": 400,
          "DeleteOnTermination": true
        }
      }
    ],
    "MetadataOptions": {
      "HttpEndpoint": "enabled",
      "HttpTokens": "required",
      "HttpPutResponseHopLimit": 1,
      "InstanceMetadataTags": "disabled"
    },
    "InstanceInitiatedShutdownBehavior": "terminate"
  }
}
```

Each per-launch version has the `VersionDescription` `ci-runners launch <deployment>`. The sweep deletes only versions with that description that are older than `template_version_max_age_s` (default 900 seconds; the settings are refused below twice the longest a launch can take, so a version still in use is never deleted), and never the template's default version. A template whose versions cannot be read or deleted is noted in health and skipped; the others are still swept. Keep the template's own versions under other descriptions.

`HttpTokens: required` allows only IMDSv2. A hop limit of 1 stops containers on the instance from reaching the metadata service. `InstanceInitiatedShutdownBehavior` is set by every launch anyway; keeping it in the template too means an instance launched by hand from it also cleans up after itself.

The image must have:

- `agent/agent.py` as `/opt/ci-runners/ec2_spot_agent.py`, with `agent/ci-spot-agent.service` installed and enabled;
- the Actions runner in `/opt/actions-runner`;
- a job user (`runner`);
- `python3`, `iptables` and systemd.

The `agent` settings change these paths and names. `build_ami.py` builds such an image (see Building the image).

## Building the image

`linux/ec2_spot/build_ami.py` builds the image from a toolchain profile. It uses the same profile directory as the Firecracker image builder (`profile.json` and `bake.sh`, see `linux/image_profile.py`), so a team keeps its toolchain in its own profile directory and uses it for both. It needs only Python 3 and AWS credentials:

```sh
python3 linux/ec2_spot/build_ami.py --profile linux/profiles/minimal --region us-east-1 --subnet subnet-0aaa
python3 linux/ec2_spot/build_ami.py --arch arm64 --profile linux/profiles/minimal --region us-east-1 --subnet subnet-0aaa
```

`--arch` is `x86_64` (the default) or `arm64` (AWS Graviton). It chooses the base image, the builder's default type and every pin:

| What                      | `x86_64`                                         | `arm64`                                             |
| ------------------------- | ------------------------------------------------ | --------------------------------------------------- |
| Base image (SSM)          | `.../24.04/stable/current/amd64/hvm/ebs-gp3/...` | `.../24.04/stable/current/arm64/hvm/ebs-gp3/...`    |
| Builder `--instance-type` | `m7i.large`                                      | `m7g.large`                                         |
| Actions runner            | `runner` row of the pins file                    | `runner_arm64` row, at the same version as `runner` |
| Node (`toolchains.node`)  | `sha256`                                         | `sha256_arm64`                                      |
| pnpm (`--pnpm-sha256`)    | `pnpm-linux-x64.tar.gz`'s                        | `pnpm-linux-arm64.tar.gz`'s                         |

The plan refuses a pin that is missing for the arch (`runner_pin_invalid`, `profile_node_pin_needs_arm64`) and a builder type of the other arch (`instance_type_arch_mismatch`), before it launches anything. A deployment that keeps its own pins file (`--pins`) adds a `runner_arm64` row with the arm64 tarball's sha256 to it.

The build runs these steps:

1. **Base image.** It reads Canonical's current Ubuntu 24.04 image for the arch from its public SSM parameter `/aws/service/canonical/ubuntu/server/24.04/stable/current/<amd64|arm64>/hvm/ebs-gp3/ami-id`, or uses `--base-ami`. The image must be available and of `--arch`, else the build stops with `base_image_unusable` before anything is launched.
2. **Builder.** It creates a temporary security group with no inbound rule in the subnet's VPC. It then launches one on-demand instance (`--instance-type`, a Nitro type of the arch) in `--subnet`, with IMDSv2 only and a gp3 root volume. The volume size is `--volume-gib`, else the profile's `rootfs_size_gib`, else 80 GiB. The subnet needs outbound HTTPS, through a NAT gateway or a public address. The builder has no instance profile and nothing reaches it.
3. **Bake.** The user data (gzip-compressed, which cloud-init unpacks) carries a checksummed payload: `ami-setup.sh`, the agent and its unit, the profile's files, and the Actions runner pin of the arch from `bootstrap.pins.json`. `ami-setup.sh` names no architecture itself: it checks that `uname -m` and `dpkg --print-architecture` are the arch's, and takes every download name, Docker's apt architecture and the prepull platform from the build's arch. It runs as root and does this, in order:
   - creates the job user (`--job-user`, default `runner`, with no sudo);
   - installs the profile's `toolchains.apt` packages, its `toolchains.node` (the official tarball, checksummed), its `toolchains.pnpm` (`--pnpm-version` and `--pnpm-sha256`, as for `build_image.py`) and its `toolchains.docker` (Docker Engine from Docker's apt repository, with the job user in the `docker` group);
   - sources `bake.sh`, with `staged_inputs` naming the directory of the profile's inputs;
   - installs the runner into `--runner-dir` (default `/opt/actions-runner`), checksummed;
   - installs the agent as `/opt/ci-runners/ec2_spot_agent.py` with `ci-spot-agent.service`, enabled but not started;
   - pulls `prepull_images` (a tag that does not pull is left out, and the build goes on);
   - checks the profile's `readiness`: `docker`, `pnpm` and `clients`.

   `readiness.kernel_release` describes the Firecracker guest kernel and is not checked here, because EC2 instances run Ubuntu's AWS kernel.

4. **Readiness.** The user data writes `ci-runners-ami <build id> ready`, or `ci-runners-ami <build id> failed <step> <status>`, on the serial console. The builder reads it with `GetConsoleOutput`, so the instance needs no IAM role. On `ready` the builder:
   - stops the instance;
   - runs `CreateImage`, tagging the image and its snapshots with `ci-runners:profile`, `ci-runners:package-commit` (the package's git commit, or `--package-commit`), `ci-runners:runner-version`, `ci-runners:ami-build`, `Name` and every `--tag KEY=VALUE`;
   - waits for the image to be available.
5. **Cleanup.** It terminates the builder and deletes the security group, on success, on failure, on Ctrl-C and on SIGTERM or SIGHUP (a CI timeout). After a failure it also deregisters an image that never became available and deletes its snapshots, which `DeregisterImage` leaves behind; the new image's own snapshots are never touched. Cleanup repeats until nothing is left (or for `--terminate-timeout-s`), and each pass finds the resources by their ids and again by the build's `ci-runners:ami-build` tag. A resource whose create reply was lost, or one EC2's search does not show yet, is therefore cleaned up too, and a search that fails does not stop the resources already known from being removed. After a create call that got no answer, or once an image was deregistered, cleanup searches three times, a poll apart, before it takes that resource as never created. A snapshot EC2 still reports in use is tried again on the next pass. The launch also sends a client token, so a retried launch does not start a second builder. An interrupt during cleanup ends its waiting and runs one more pass at once; a second interrupt ends it, and whatever is left is named. With `--keep-on-failure`, a failed build keeps the builder, its group and the unfinished image for debugging, and names them.

It prints the image id and its architecture as JSON (`{"image_id": "ami-...", "architecture": "arm64", ...}`) and exits 0. It exits 1 when the build failed, with an error naming the failure (`bake_failed: <step> <status>` with the console's last lines, `bake_timeout`, `image_failed` and so on). It exits 2 when it refused before launching anything, and 3 when the image was built but cleanup left resources (they are named in the output). `--dry-run` prints the plan and calls nothing: the architecture, base image resolution, builder launch, bake (with the runner and Node pins of the arch), image and cleanup.

Put the printed id in the provider's `image_id` setting, or for an arm64 image in the arm64 classes' `image_id` with `"arch": "arm64"`. The runner's launch template volume must be at least as large as the image's.

Limits:

- The payload travels in the user data, which EC2 caps at 16 KiB. After compression, the minimal profile uses about 9 KiB of it. The plan refuses a profile whose inputs do not fit before it launches anything. A profile with large inputs (a whole repository's lockfile) can download them from its `bake.sh` instead.
- No sharing across accounts and no scheduled rebuilds: run it again for a new image.

### The runner's work folder

Every runner config the scheduler mints carries the Actions runner's work folder, `scheduler.work_folder` in `config.json`. The default is `_work`, under `--runner-dir` (`/opt/actions-runner/_work`). Set it to an absolute path when this pool's workspace must be at the same path as another runner pool's, for example `/home/runner/_work`. Build tools such as a generated database client or a bundler write the absolute workspace path into their output, and a shared remote build cache whose hash ignores the path replays that output on every machine. On a machine where the path does not exist, the job fails.

The runner makes the folder when a job starts, as the job user, so that user must be able to create it. A path under the job user's home (`/home/<--job-user>`, which `ami-setup.sh` creates with `useradd --create-home`) needs nothing more. A path elsewhere needs its parent made writable for the job user in the profile's `bake.sh`. The agent creates no folder. A relative value without `..`, or an absolute path, is accepted; anything else refuses the scheduler's start with `invalid_work_folder`. The setting applies to every class, local Firecracker classes included, where the guest's RAM scratch drive is mounted only on `/opt/runner/_work`.

### IAM for the image builder

The credentials that run `build_ami.py` (an operator's, or a CI job's role) need these actions. The controller's role does not.

| Action                                        | Why                                                                      | Scope                                                                        |
| --------------------------------------------- | ------------------------------------------------------------------------ | ---------------------------------------------------------------------------- |
| `ssm:GetParameter`                            | Canonical's current Ubuntu image (not needed with `--base-ami`)          | `arn:aws:ssm:<region>::parameter/aws/service/canonical/ubuntu/*`             |
| `ec2:DescribeImages`                          | the base image, the new one, and cleanup's search for the build's images | `*` (no resource-level permissions)                                          |
| `ec2:DescribeSubnets`                         | the subnet's VPC, for the security group                                 | `*` (no resource-level permissions)                                          |
| `ec2:CreateSecurityGroup`                     | the builder's temporary group                                            | the VPC, and the new group tagged `ci-runners:ami-build`                     |
| `ec2:DeleteSecurityGroup`                     | cleanup                                                                  | groups tagged `ci-runners:ami-build`                                         |
| `ec2:DescribeSecurityGroups`                  | cleanup finds the build's group by its tag                               | `*` (no resource-level permissions)                                          |
| `ec2:RunInstances`                            | the builder                                                              | the subnet, image, group, and the instance and volume tagged at launch       |
| `ec2:CreateTags`                              | tags at launch and at `CreateImage`                                      | with `ec2:CreateAction` `RunInstances`, `CreateSecurityGroup`, `CreateImage` |
| `ec2:DescribeInstances`                       | the builder's state                                                      | `*` (no resource-level permissions)                                          |
| `ec2:GetConsoleOutput`                        | the readiness marker                                                     | instances tagged `ci-runners:ami-build`                                      |
| `ec2:StopInstances`, `ec2:TerminateInstances` | stopping before the image, and cleanup                                   | instances tagged `ci-runners:ami-build`                                      |
| `ec2:CreateImage`                             | the image and its snapshots                                              | the builder instance, and the new image and snapshots                        |
| `ec2:DeregisterImage`                         | cleanup of an image that never became available                          | images tagged `ci-runners:ami-build`                                         |
| `ec2:DescribeSnapshots`                       | cleanup finds the build's snapshots by their tag                         | `*` (no resource-level permissions)                                          |
| `ec2:DeleteSnapshot`                          | cleanup of a deregistered image's snapshots                              | snapshots tagged `ci-runners:ami-build`                                      |

## Networking

- The scheduler's listener stays on `127.0.0.1` (port 8787 by default). Nothing else on the controller changes.
- Runners reach `/host/*` through a private proxy on the controller's VPC address (`controller_url`). The proxy forwards `/host/hello`, `/host/interrupt` and `/host/exit` to the listener and nothing else: no `/status.json`, no `/place`, no webhook path. For example, with Caddy:

  ```
  http://192.0.2.10:8788 {
      @host path /host/hello /host/interrupt /host/exit
      reverse_proxy @host 127.0.0.1:8787
      respond 404
  }
  ```

- The controller's security group allows port 8788 from the runners' security group only. The runners' group allows no inbound traffic.
- Runners need outbound HTTPS to GitHub (and to whatever the jobs fetch), through a NAT gateway or public addresses.
- GitHub reaches the scheduler in webhook mode (through a tunnel, see `tunnels-and-polling.md`), or not at all in polling mode. Both work with this provider. In polling mode jobs come from the API already, so `confirm_webhook_jobs` reads nothing.

## Override hooks

A deployment changes the provider's behavior from its own repository by subclassing `Ec2SpotFleet` and naming its own module in config. These methods are a stable, public contract. Every launch and every reap goes through them, and no other code path bypasses them:

| Hook                                                       | Called                                                                         | Default                                                                                                                                                                                                       |
| ---------------------------------------------------------- | ------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `market_for(job)`                                          | once per launch                                                                | `"on-demand"` for a job the scheduler marks as a retry (`job.retry`), `"spot"` otherwise                                                                                                                      |
| `type_groups(class_, market)`                              | per launch, for each market it tries                                           | `[None]` (one request), or for a `"strict"` class on spot one group per instance type, in list order (see Instance type order)                                                                                |
| `launch_request(job, class_, market, instance_types=None)` | per request: each group of `type_groups`, and again for the on-demand fallback | the template, `LaunchTemplateData` additions and `CreateFleet` parameters built from settings, limited to `instance_types` when given, and `prioritized` for a `"strict"` class on-demand (see its docstring) |
| `instance_tags(job, class_)`                               | by the default `launch_request`                                                | settings `tags`, the class's `tags`, `Name`, and the deployment, class and job tags                                                                                                                           |
| `user_data(instance_token, class_)`                        | once per launch                                                                | the JSON the agent reads: `controller_url`, `token`, `class` and the `agent` settings (see Warm pool)                                                                                                         |
| `on_interrupt(instance, job)`                              | on each instance's first spot notice, after it is recorded                     | nothing                                                                                                                                                                                                       |
| `reap_policy(instance, now)`                               | every tick, for every instance and every stray                                 | `"unknown"` for a stray, `"hello_timeout"`, `"exit_grace"`, `"adopted_idle"`, `"warm_expired"`, `"warm_interrupted"`, `"interrupted_unconfigured"`, else `None` (keep)                                        |

`job` is the scheduler's `Job` (`id`, `kind`, `run_id`, `run_attempt`, `name`, `status`, ...). `instance` is a `provider.Instance` (`id`, `class_`, `job_id`, `market`, `launched_at`, `configured_at`, `job_done_at`, `interrupted_at`, `known`, `adopted`, `warm`, `handed_at`, ...). A warm launch calls `market_for`, `launch_request` and `instance_tags` with `job` None. The provider always adds its own tags after `instance_tags` (`ci-runners:deployment`, `ci-runners:class`, `ci-runners:market`, `ci-runners:token-sha256`), because the reaper and a restart depend on them. It also always adds the user data and the per-launch template version to the request.

`type_groups` returns the requests one launch sends in a market, in the order they are tried: each item is a list of instance types, passed to `launch_request` as `instance_types`, or `None` for one request over the class's own types. The next request is sent only when the one before answered nothing but capacity errors. The provider passes `instance_types` only for a group that is not `None`, so an override of `launch_request` written before the argument existed keeps working for a class whose `type_order` is `"any"`; to use it with `"strict"`, accept `instance_types` and pass it on to `super().launch_request`.

An example, kept in the deployment's own repository as `/opt/acme-ci/acme_spot.py`:

```python
from ec2_spot.provider import ON_DEMAND, Ec2SpotFleet


class AcmeFleet(Ec2SpotFleet):
    def instance_tags(self, job, class_):
        return {**super().instance_tags(job, class_), "team": "build"}

    def market_for(self, job):
        if job is not None and job.name and job.name.startswith("release"):
            return ON_DEMAND
        return super().market_for(job)


def create(ctx):
    return AcmeFleet(ctx)
```

```json
{
  "module": "acme_spot",
  "path": "/opt/acme-ci",
  "provider": "ec2",
  "settings": { "...": "as above" }
}
```

## Health

`health()` is the `remote` object of `/status.json`. The route guard reads its `healthy` (true or false) and `reason`:

| reason            | when                                                                            |
| ----------------- | ------------------------------------------------------------------------------- |
| `aws_api_error`   | every `DescribeInstances` for `unhealthy_after_s` failed                        |
| `aws_credentials` | the same, because the controller has no usable credentials                      |
| `launch_failures` | `failure_threshold` launches in a row failed (an AWS error other than capacity) |
| `capacity_miss`   | `failure_threshold` launches in a row found no capacity in any market           |

It also reports per-class instance counts, strays, adopted instances, interrupts, the last AWS error and counters (`launched_spot`, `launched_on-demand`, `capacity_misses`, `confirm_refused`, `confirm_rechecks`, `job_instance_moved`, `surplus_launches`, `surplus_capped`, `adopted`, `launched_warm`, `warm_handed`, `reaped_<reason>`, ...). While unhealthy, `live()` is false and headroom is 0, so `/place` routes the classes to hosted runners.

### A full class

A class at `max_instances`, or one that waits for vCPUs of the shared pool, is full, not unhealthy: its jobs wait for a machine to finish, and on a controller-only host the route guard keeps the routes. `/status.json` says so in `remote.classes.<class>.full_age_s`: the seconds since demand for the class last had to wait only because the limit was reached (`null`: never). `headroom` cannot say it, because it is also 0 during `launch_backoff_s` and while the fleet is unhealthy; neither of those counts as full.

The guard counts a waiting job as a wait for room, not ill health, while all of these hold for its class:

- it was full within `route_guard.capacity_restore_s` (120 s), so a machine that just left, or the last job's machine still booting, does not end it;
- it is `live`: outside its launch backoff, in a healthy fleet. A backoff after a brief launch failure does not end it (below);
- the scheduler does not hold it for failures;
- a job was bound to one of its runners within `route_guard.never_online_window_s` (300 s). When the shared vCPU pool is what it waits for, a job bound by any class of the pool counts, because the others may hold all the vCPUs for longer than that. `/status.json` names those classes in `remote.classes.<class>.shared_limit`. Runners of the waiting class that never come online still unset the routes.

Otherwise a job without a runner for `queued_unserved_s` unsets every route, as for any class. So machines that fill the limit and take no job still send CI to hosted runners. So does a class full by its own `max_instances`, or a whole pool, whose jobs all run longer than `never_online_window_s`; set that to 600 or 900 if yours do. When only some of them never come online and the others keep taking jobs, the class still counts as full and the routes stay on, until `never_online_threshold` (5) runners in a row fail and the scheduler holds the class. The guard's `state.json` lists full classes under `full`, with a reason ending in `:class_full`.

One failed launch does not turn a full class into an unhealthy one. `remote.classes.<class>.launch_failures` counts the class's own failed launches: `count` in a row since its last successful launch, `since` when the first of them failed (`null`: none has), and `backing_off` while failed launches, and no capacity miss, are why the class is in its launch backoff. A failure more than 600 s after the class's previous one starts the count again, because a class can go that long without a launch while the shared pool is full. During such a backoff the guard still counts the class as live, in a healthy fleet, while `count` is under `route_guard.failure_hold_streak` (3) and `since` is under `route_guard.failure_hold_s` (120 s) ago. The class gets no new placements meanwhile. A class whose launches keep failing passes one of those limits and stops counting as full, even while other classes launch.

A slow p95 (`slow_start`) is a wait for room when every class with slow starts is live (or in such a brief backoff), is not held for failures and was full within `latency_window_s` (600 s) plus the p95. A class has slow starts when its own p90 is over `latency_p95_max_s` across at least `latency_min_slow` (3) starts. On a controller-only host this rule has almost nothing to judge today: the p95 in `/status.json` `latency_windows` leaves plugin classes out, so there a slow class shows only as jobs that wait past `queued_unserved_s`.

### Stall check

A controller can stay healthy and still stop launching: its heartbeat ticks and `/health` answers 200 while jobs wait. The stall check catches that. A class is stalled when, for `stall_after_s` (default 300 seconds):

- the scheduler has asked the provider for runners of it (queued demand it has no runner for);
- it has room: `max_instances` is above its live instances (launches still on the way are not subtracted, so a launch whose answer never comes cannot hide a stall) and, with the shared vCPU pool, the pool would start one of its waiting jobs now (there, launches on the way take room for their first `stall_after_s`). A job that waits for a market it may use, or behind an older job, is no stall. A job whose warm machine waits for GitHub to confirm it counts however full the pool is, because it needs no vCPUs;
- it is outside its `launch_backoff_s`;
- and the provider has made no launch attempt for it: none started, and no launch or job read-back answered, a refusal or a capacity miss included. Handing a booted instance to the scheduler counts too.

Demand the scheduler holds back on purpose (untrusted jobs, its own backoffs, a class at `max_instances`) is not demand here, and capacity misses back the class off, so none of those trip the check however long they last.

When a class stalls, the scheduler:

1. logs one `scheduler_stall` line to the journal: `stalled_classes`; per class its `demand`, `live`, `room`, `launching`, `backoff_until`, `quiet_since`, `last_attempt` (`at`, `outcome`) and `last_error`; the pending launches (`pending.count` and the oldest 50 with class, job and age); the provider's `tasks`, its worker pool's `executor.threads` and `executor.queued`; `last_sweep_age_s`; `last_aws_error`; `last_github_error` and the scheduler's own `github.last_error` and `github.rate_remaining`; the counters; `action` (`restart` or `held`) and `exit_code`;
2. answers `/health` with 503 and `{"stalled": true, "stall": {"since", "classes", "action"}, ...}`. The off-host probe reads a 503 as a stale server;
3. exits with status 75. systemd's `Restart=always` starts it again 2 seconds later, with fresh state: it reads demand again as it does at boot, and re-adopts its instances. The exit is recorded in `<root>/sched/stall-exit.json`. A shutdown that takes longer than 20 seconds is cut short, so a stuck worker thread cannot keep the process up.

A second stall within 900 seconds of a stall exit does not exit again: the scheduler logs it (`action: held`), stays up and keeps `/health` at 503, so an off-host check or the Auto Scaling group can replace the controller. If the provider starts launching again, the scheduler logs `scheduler_stall_cleared` and `/health` answers 200. A crash loop is still bounded by the unit's start limit and `scheduler_recover.py`.

Set `stall_after_s` to 0 to turn the check off.

## Security model

- **Runner config, once, to its own instance.** Each instance has a random 256-bit token in its user data. `/host/hello` answers only that token, compared in constant time against the SHA-256 the controller keeps, and it hands out the runner config only once. A wrong token, a second hello, an instance that had a spot notice, or an instance with no runner (such as a duplicate launch) gets 403.
- **Jobs cannot read the token or act as the instance.** The agent rejects the job user's packets to the metadata service (an iptables owner match) before it asks for the runner config. The launch template's hop limit of 1 keeps containers out too. The runner role has no permissions. A job whose user is in the `docker` group is effectively root on its instance: it could read the token, but by then the runner config has already been handed out. The token can then only report its own instance's interrupt or exit early, and the instance is single use.
- **The controller can touch only its own instances.** Its policy launches only instances carrying the deployment tag, and terminates and tags only instances that carry it. The reaper's scope is the same tag.
- **Forged demand launches nothing.** In webhook mode every job is read back from GitHub before its launch, or before a warm instance is handed to it (`confirm_webhook_jobs`). Untrusted jobs (a fork's) never start an instance; that is the scheduler's rule for every plugin class.
- **Nothing is exposed.** The listener stays on `127.0.0.1`. The private proxy forwards only the three `/host/*` paths, and only the runners' security group can reach it.
- **Strays are cleaned up.** An instance with the deployment's tag that the controller does not know (after a crash, say) is terminated, unless it had its runner config or GitHub lists its runner busy: then it runs its job to the end and is terminated after (see Replacing the controller), and a hung boot is terminated after `hello_timeout_s`. A per-launch template version, which holds an instance token, is deleted as soon as its launch is answered, and the sweep removes any left behind.

## Limits

- Without a warm pool (`min_idle`), every job waits for an instance to boot. The warm pool is a fixed size per class; it does not follow the time of day or the queue.
- A job lost to a reclaim is re-run, not moved: the new attempt starts from the beginning on a new instance.
- One provider plugin per scheduler (`providers.MAX_PLUGINS`).
