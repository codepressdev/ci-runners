"""A fake EC2 Query API endpoint for the tests: a real HTTP server on 127.0.0.1 that answers the calls aws.Ec2
makes with recorded-shape XML, and keeps its instances in memory. No test calls AWS.

Every request must be SigV4-signed with the test credentials (the fake checks the signature with aws.sign over
the same request). `calls` records (action, params) in order; `fail` queues (status, code) answers for the next
requests, and `fail_actions` {action: [(status, code)]} for the next requests of one action; `spot_capacity`
False answers every spot pool with InsufficientInstanceCapacity, and `no_spot_types` does so for the spot pools of
those instance types only; `fleet_errors` [[code, ...]] answers the next CreateFleets with only those errors.
CreateFleet answers a repeated ClientToken with its first answer (no second instance), or
IdempotentParameterMismatch when the parameters differ, and an on-demand request whose overrides carry Priority
launches the lowest one ("prioritized"). `versions` is {template id: {number: {"description", "create_time",
"default"}}}, with version 1 the template's default.

For the image builder (build_ami.py) it also keeps `subnets` {subnet id: vpc id}, `security_groups` {id: {name,
vpc_id, tags}}, `images` {id: {state, name, architecture, root_device_name, tags, instance_id, snapshot_id}}, `snapshots` {id:
{state, tags, image_id}} (CreateImage makes one, and DeregisterImage leaves it, as EC2 does), `console` {instance
id: serial console text} and `parameters` {SSM parameter name: value}. A stopped instance passes through `stopping`
and a new image through `pending`, each for one describe; `image_outcome` is the state a pending image then takes.
CreateImage needs a stopped instance and a new name, CreateSecurityGroup a new name, and RunInstances answers a
repeated ClientToken with the instance it already launched. `drop_reply` {action: n} runs the next n requests of an
action and then closes the connection without an answer (a reply lost on the way back). `gates` {action: (arrived,
answer)}, two threading.Events, runs the action, sets the first and answers once the second is set. `hide_tagged` n makes the
next n tag-filtered DescribeInstances, DescribeSecurityGroups and DescribeImages answer nothing (EC2's eventual
consistency), and `slow_terminate` n keeps a terminated instance `shutting-down` for n describes.
DescribeSnapshots honours `hide_tagged` too. DeleteSnapshot refuses (InvalidSnapshot.InUse) a snapshot a registered
image uses, and the next `snapshot_in_use` n deletes after its image is gone (EC2 frees it a little later).
A security group cannot be deleted while an instance that is not terminated uses it (DependencyViolation).
RunInstances and CreateFleet refuse an image the fake knows whose `architecture` is not the instance type's
(aws.instance_arch), as EC2 does; an instance records its `type` and `image_id`, and CreateImage gives the new image
its builder's architecture. SSM calls
(JSON, with X-Amz-Target) are answered on the same endpoint.

For the shared vCPU pool, `quotas` {"spot": vCPUs, "on-demand": vCPUs} (None: no such limit) makes CreateFleet and
RunInstances refuse as AWS does when a launch would pass the market's quota (MaxSpotInstanceCountExceeded,
VcpuLimitExceeded), counting every Standard instance that is pending, running or shutting down, whoever launched it.
GetServiceQuota (signed for `servicequotas`) answers with them; `published_quotas` overrides what it answers.
"""

import base64
import http.server
import itertools
import json
import threading
import urllib.parse
from xml.sax.saxutils import escape

from ec2_spot import aws

EXAMPLE_ACCESS_KEY_ID, EXAMPLE_SECRET_ACCESS_KEY = "AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY"
CREDENTIALS = aws.Credentials(EXAMPLE_ACCESS_KEY_ID, EXAMPLE_SECRET_ACCESS_KEY)
ENV = {"AWS_ACCESS_KEY_ID": EXAMPLE_ACCESS_KEY_ID, "AWS_SECRET_ACCESS_KEY": EXAMPLE_SECRET_ACCESS_KEY}
NS = 'xmlns="http://ec2.amazonaws.com/doc/2016-11-15/"'


def indexed(params, prefix):
    """The values of `prefix`.N.* in a flat Query dict, as a list of {rest: value} dicts."""
    out = {}
    for key, value in params.items():
        if key.startswith(prefix + "."):
            index, _, rest = key[len(prefix) + 1:].partition(".")
            out.setdefault(int(index), {})[rest] = value
    return [out[index] for index in sorted(out)]


class FakeEc2:
    def __init__(self, clock, region="us-east-1"):
        self.clock, self.region = clock, region
        self.calls = []
        self.fail = []
        self.fail_actions = {}
        self.spot_capacity = True
        self.no_spot_types = set()  # instance types with no spot capacity in any pool
        self.on_demand_capacity = True
        self.fleet_tokens = {}  # CreateFleet ClientToken -> (params, answer)
        self.fleet_errors = []  # [[error code, ...]]: the next CreateFleets answer 200 with only these errors
        self.instances = {}  # id -> {"state", "tags", "launch_time", "type", "lifecycle"}
        self.versions = {}  # template id -> {version number -> {"description", "create_time", "default"}}
        self.subnets = {}  # subnet id -> vpc id
        self.security_groups = {}  # group id -> {"name", "vpc_id", "tags"}
        self.images = {}  # image id -> {"state", "name", "architecture", "root_device_name", "tags", "instance_id"}
        self.snapshots = {}  # snapshot id -> {"state", "tags", "image_id"}
        self.snapshot_in_use = 0  # how many of the next deletes of a freed snapshot still answer InvalidSnapshot.InUse
        self.console = {}  # instance id -> serial console text
        self.parameters = {}  # SSM parameter name -> value
        self.image_outcome = "available"
        self.drop_reply = {}  # action -> how many of its next replies are lost after the action ran
        self.gates = {}  # action -> (set once it has run, waited for before it answers)
        self.hide_tagged = 0  # how many of the next tag-filtered describes show nothing (lag)
        self.slow_terminate = 0  # how many describes a terminated instance stays shutting-down
        self.client_tokens = {}  # RunInstances ClientToken -> instance id
        self.quotas = {}  # market -> vCPUs
        self.published_quotas = {}  # market -> what GetServiceQuota answers, when that is not the quota enforced
        self.refused = []  # the quota error of each launch refused for its quota
        self.ids = itertools.count(1)
        self.version_numbers = itertools.count(2)
        self.lock = threading.Lock()
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                status, xml = fake.handle(self.headers, body, self.path)
                if status is None:  # a lost reply: the action ran, the connection closes unanswered
                    self.close_connection = True
                    return
                raw = xml.encode()
                self.send_response(status)
                self.send_header("Content-Type", "text/xml")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        class Server(http.server.ThreadingHTTPServer):
            request_queue_size = 128  # a pass may launch many at once; the default backlog (5) resets some of them

        self.server = Server(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/"

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def actions(self, name=None):
        return [action for action, _ in self.calls if name is None or action == name]

    def params(self, name):
        return [params for action, params in self.calls if action == name]

    def add_instance(self, tags, state="running", launch_time=None, lifecycle="spot", instance_id=None,
                     kind="m7i.large"):
        instance_id = instance_id or f"i-{next(self.ids):017x}"
        self.instances[instance_id] = {"state": state, "tags": dict(tags), "type": kind, "lifecycle": lifecycle,
                                       "launch_time": self.clock() if launch_time is None else launch_time}
        return instance_id

    def add_image(self, image_id, name="ubuntu-noble-24.04-amd64-server", architecture="x86_64",
                  root_device_name="/dev/sda1", state="available"):
        self.images[image_id] = {"state": state, "name": name, "architecture": architecture,
                                 "root_device_name": root_device_name, "tags": {}, "instance_id": None}
        return image_id

    # ---------------------------------------------------------------- serving

    def handle(self, headers, body, path):
        if headers.get("X-Amz-Target"):
            return self.handle_json(headers, body)
        params = dict(urllib.parse.parse_qsl(body.decode(), keep_blank_values=True))
        expected = aws.sign("POST", self.url, {"Content-Type": headers["Content-Type"],
                                               "Host": headers["Host"]}, body, CREDENTIALS, self.region, "ec2",
                            aws.datetime.datetime.strptime(headers["X-Amz-Date"], "%Y%m%dT%H%M%SZ").replace(
                                tzinfo=aws.datetime.timezone.utc))
        if headers.get("Authorization") != expected["Authorization"]:
            return 403, self.error("SignatureDoesNotMatch", "bad signature")
        with self.lock:
            action = params.pop("Action")
            params.pop("Version", None)
            self.calls.append((action, params))
            queued = self.fail_actions.get(action)
            if self.fail or queued:
                status, code = queued.pop(0) if queued else self.fail.pop(0)
                return status, self.error(code, "injected")
            answer = getattr(self, action)(params)
            if self.drop_reply.get(action, 0) > 0:
                self.drop_reply[action] -= 1
                return None, None
        if action in self.gates:  # outside the lock: other calls go on meanwhile
            arrived, may_answer = self.gates[action]
            arrived.set()
            may_answer.wait(10)
        return answer

    def over_quota(self, market, kind):
        """The error code AWS refuses one more `kind` in `market` with, or None when the quota has room for it."""
        limit = self.quotas.get(market)
        if limit is None or not aws.standard_family(kind):
            return None
        used = sum(aws.instance_vcpus(item["type"]) or 0 for item in self.instances.values()
                   if item["lifecycle"] == market and item["state"] in ("pending", "running", "shutting-down")
                   and aws.standard_family(item["type"]))
        if used + (aws.instance_vcpus(kind) or 0) <= limit:
            return None
        self.refused.append("MaxSpotInstanceCountExceeded" if market == "spot" else "VcpuLimitExceeded")
        return self.refused[-1]

    def get_service_quota(self, payload):
        markets = {"L-34B43A08": "spot", "L-1216C47A": "on-demand"}
        market = markets.get(payload.get("QuotaCode")) if payload.get("ServiceCode") == "ec2" else None
        value = {**self.quotas, **self.published_quotas}.get(market)
        if value is None:
            return 400, json.dumps({"__type": "NoSuchResourceException", "Message": "no such quota"})
        return 200, json.dumps({"Quota": {"ServiceCode": "ec2", "QuotaCode": payload["QuotaCode"],
                                          "Value": float(value), "Unit": "None", "Adjustable": True}})

    def handle_json(self, headers, body):
        signed = {"Content-Type": headers["Content-Type"], "Host": headers["Host"],
                  "X-Amz-Target": headers["X-Amz-Target"]}
        prefix, _, action = headers["X-Amz-Target"].partition(".")
        service = {"AmazonSSM": "ssm", "ServiceQuotasV20190624": "servicequotas"}[prefix]
        expected = aws.sign("POST", self.url, signed, body, CREDENTIALS, self.region, service,
                            aws.datetime.datetime.strptime(headers["X-Amz-Date"], "%Y%m%dT%H%M%SZ").replace(
                                tzinfo=aws.datetime.timezone.utc))
        if headers.get("Authorization") != expected["Authorization"]:
            return 403, json.dumps({"__type": "SignatureDoesNotMatch", "message": "bad signature"})
        payload = json.loads(body or b"{}")
        with self.lock:
            self.calls.append((f"{service}:{action}", payload))
            queued = self.fail_actions.get(f"{service}:{action}")
            if queued:
                status, code = queued.pop(0)
                return status, json.dumps({"__type": f"com.amazonaws.{service}#{code}", "message": "injected"})
            if service == "servicequotas" and action == "GetServiceQuota":
                return self.get_service_quota(payload)
            if action != "GetParameter":
                return 400, json.dumps({"__type": "InvalidAction", "message": action})
            if payload.get("Name") not in self.parameters:
                return 400, json.dumps({"__type": "com.amazonaws.ssm#ParameterNotFound", "message": payload.get("Name")})
            return 200, json.dumps({"Parameter": {"Name": payload["Name"], "Type": "String",
                                                  "Value": self.parameters[payload["Name"]]}})

    @staticmethod
    def error(code, message):
        return (f"<Response><Errors><Error><Code>{code}</Code><Message>{escape(message)}</Message></Error></Errors>"
                f"<RequestID>req-1</RequestID></Response>")

    def template(self, template_id):
        return self.versions.setdefault(template_id, {1: {"description": None, "create_time": self.clock() - 86400,
                                                          "default": True}})

    def CreateLaunchTemplateVersion(self, params):
        number = next(self.version_numbers)
        self.template(params["LaunchTemplateId"])[number] = {"description": params.get("VersionDescription"),
                                                             "create_time": self.clock(), "default": False}
        return 200, (f"<CreateLaunchTemplateVersionResponse {NS}><launchTemplateVersion>"
                     f"<versionNumber>{number}</versionNumber></launchTemplateVersion>"
                     f"</CreateLaunchTemplateVersionResponse>")

    def DeleteLaunchTemplateVersions(self, params):
        versions = self.template(params["LaunchTemplateId"])
        done, failed = [], []
        for value in indexed(params, "LaunchTemplateVersion"):
            number = int(value[""])
            if number not in versions:
                failed.append((number, "launchTemplateVersionDoesNotExist"))
            elif versions[number]["default"]:
                failed.append((number, "launchTemplateVersionIsDefault"))
            else:
                del versions[number]
                done.append(number)
        ok = "".join(f"<item><versionNumber>{n}</versionNumber></item>" for n in done)
        bad = "".join(f"<item><versionNumber>{n}</versionNumber><responseError><code>{c}</code></responseError></item>"
                      for n, c in failed)
        return 200, (f"<DeleteLaunchTemplateVersionsResponse {NS}><successfullyDeletedLaunchTemplateVersionSet>{ok}"
                     f"</successfullyDeletedLaunchTemplateVersionSet><unsuccessfullyDeletedLaunchTemplateVersionSet>"
                     f"{bad}</unsuccessfullyDeletedLaunchTemplateVersionSet></DeleteLaunchTemplateVersionsResponse>")

    def DescribeLaunchTemplateVersions(self, params):
        items = []
        for number, version in sorted(self.template(params["LaunchTemplateId"]).items()):
            created = aws.datetime.datetime.fromtimestamp(version["create_time"], aws.datetime.timezone.utc)
            description = (f"<versionDescription>{escape(version['description'])}</versionDescription>"
                           if version["description"] else "")
            items.append(f"<item><launchTemplateId>{params['LaunchTemplateId']}</launchTemplateId>"
                         f"<versionNumber>{number}</versionNumber>{description}"
                         f"<createTime>{created.strftime('%Y-%m-%dT%H:%M:%S.000Z')}</createTime>"
                         f"<defaultVersion>{'true' if version['default'] else 'false'}</defaultVersion></item>")
        return 200, (f"<DescribeLaunchTemplateVersionsResponse {NS}><launchTemplateVersionSet>{''.join(items)}"
                     f"</launchTemplateVersionSet></DescribeLaunchTemplateVersionsResponse>")

    def CreateFleet(self, params):
        token = params.get("ClientToken")
        if token in self.fleet_tokens:
            seen, answer = self.fleet_tokens[token]
            if seen != params:
                return 400, self.error("IdempotentParameterMismatch", f"ClientToken {token} was used with other "
                                       "parameters")
            return answer
        answer = self.create_fleet(params)
        if token:
            self.fleet_tokens[token] = (params, answer)
        return answer

    def create_fleet(self, params):
        market = params["TargetCapacitySpecification.DefaultTargetCapacityType"]
        if self.fleet_errors:  # an answer of only these error codes, launching nothing
            errors = "".join(f"<item><lifecycle>{market}</lifecycle><errorCode>{code}</errorCode><errorMessage>"
                             f"injected</errorMessage></item>" for code in self.fleet_errors.pop(0))
            return 200, (f"<CreateFleetResponse {NS}><fleetId>fleet-1</fleetId><errorSet>{errors}</errorSet>"
                         f"<fleetInstanceSet/></CreateFleetResponse>")
        pools = indexed(params, "LaunchTemplateConfigs.1.Overrides")
        overrides = [key for key in params if key.startswith("LaunchTemplateConfigs.1.Overrides.")
                     and key.endswith(".SubnetId")]
        has = self.spot_capacity if market == "spot" else self.on_demand_capacity
        if market == "spot" and self.no_spot_types:
            pools = [pool for pool in pools if pool.get("InstanceType", "m7i.large") not in self.no_spot_types]
            has = has and bool(pools)
        elif market == "on-demand" and pools and any("Priority" in pool for pool in pools):
            # "prioritized": the pool with the lowest Priority that has capacity, as EC2 does for on-demand.
            pools = sorted(pools, key=lambda pool: float(pool.get("Priority", "inf")))
        if not has:
            errors = "".join(f"<item><lifecycle>{market}</lifecycle><errorCode>InsufficientInstanceCapacity"
                             f"</errorCode><errorMessage>no {market} capacity</errorMessage></item>"
                             for _ in overrides or [None])
            return 200, (f"<CreateFleetResponse {NS}><fleetId>fleet-1</fleetId><errorSet>{errors}</errorSet>"
                         f"<fleetInstanceSet/></CreateFleetResponse>")
        tags = {}
        for spec in indexed(params, "TagSpecification"):
            if spec.get("ResourceType") == "instance":
                keys = {k.split(".")[1]: v for k, v in spec.items() if k.startswith("Tag.") and k.endswith(".Key")}
                values = {k.split(".")[1]: v for k, v in spec.items() if k.startswith("Tag.") and k.endswith(".Value")}
                tags = {keys[i]: values.get(i, "") for i in keys}
        # The first override with capacity (on-demand prioritized: the lowest Priority) is the pool that launches.
        # Its image, when the fake knows it, must run on its instance type's architecture, as EC2 checks.
        [first, *_] = pools or [{}]
        kind = first.get("InstanceType", "m7i.large")
        image = self.images.get(first.get("ImageId"))
        if image is not None and image["architecture"] != aws.instance_arch(kind):
            errors = (f"<item><lifecycle>{market}</lifecycle><errorCode>InvalidParameterValue</errorCode><errorMessage>"
                      f"The architecture '{image['architecture']}' of the specified instance type does not match the "
                      f"architecture of {kind}</errorMessage></item>")
            return 200, (f"<CreateFleetResponse {NS}><fleetId>fleet-1</fleetId><errorSet>{errors}</errorSet>"
                         f"<fleetInstanceSet/></CreateFleetResponse>")
        code = self.over_quota(market, kind)
        if code is not None:
            return 200, (f"<CreateFleetResponse {NS}><fleetId>fleet-1</fleetId><errorSet><item><lifecycle>{market}"
                         f"</lifecycle><errorCode>{code}</errorCode><errorMessage>quota</errorMessage></item></errorSet>"
                         f"<fleetInstanceSet/></CreateFleetResponse>")
        instance_id = self.add_instance(tags, state="pending", lifecycle=market, kind=kind)
        self.instances[instance_id].update({"image_id": first.get("ImageId"),
                                            "subnet": first.get("SubnetId")})
        return 200, (f"<CreateFleetResponse {NS}><fleetId>fleet-1</fleetId><errorSet/><fleetInstanceSet><item>"
                     f"<lifecycle>{market}</lifecycle><instanceIds><item>{instance_id}</item></instanceIds>"
                     f"<instanceType>{kind}</instanceType></item></fleetInstanceSet></CreateFleetResponse>")

    @staticmethod
    def cpu_options(item):
        vcpus = item.get("vcpus", aws.instance_vcpus(item["type"]))
        return (f"<cpuOptions><coreCount>{vcpus}</coreCount><threadsPerCore>1</threadsPerCore></cpuOptions>"
                if vcpus else "")

    def DescribeInstances(self, params):
        filters = {f["Name"]: {v for k, v in f.items() if k.startswith("Value.")} for f in indexed(params, "Filter")}
        items = []
        hidden = self.lagging(filters)
        for instance_id, item in self.instances.items():
            if hidden:
                break
            if not all(item["tags"].get(name[4:]) in values if name.startswith("tag:")
                       else item["state"] in values if name == "instance-state-name"
                       else instance_id in values if name == "instance-id" else True
                       for name, values in filters.items()):
                continue
            tags = "".join(f"<item><key>{escape(k)}</key><value>{escape(v)}</value></item>"
                           for k, v in item["tags"].items())
            launched = aws.datetime.datetime.fromtimestamp(item["launch_time"], aws.datetime.timezone.utc)
            items.append(f"<item><instanceId>{instance_id}</instanceId><instanceState><name>{item['state']}</name>"
                         f"</instanceState><launchTime>{launched.strftime('%Y-%m-%dT%H:%M:%S.000Z')}</launchTime>"
                         f"<instanceType>{item['type']}</instanceType>{self.cpu_options(item)}<privateIpAddress>192.0.2.10</privateIpAddress>"
                         f"{'<instanceLifecycle>spot</instanceLifecycle>' if item['lifecycle'] == 'spot' else ''}"
                         f"<tagSet>{tags}</tagSet></item>")
        for item in self.instances.values():
            if item["state"] == "stopping":
                item["state"] = "stopped"
            elif item["state"] == "shutting-down" and item.get("slow_terminate"):
                item["slow_terminate"] -= 1
                if item["slow_terminate"] <= 0:
                    item["state"] = "terminated"
        body = "".join(f"<item><instancesSet>{item}</instancesSet></item>" for item in items)
        return 200, f"<DescribeInstancesResponse {NS}><reservationSet>{body}</reservationSet></DescribeInstancesResponse>"

    def TerminateInstances(self, params):
        ids = [value[""] for value in indexed(params, "InstanceId")]
        unknown = [instance_id for instance_id in ids if instance_id not in self.instances]
        if unknown:
            return 400, self.error("InvalidInstanceID.NotFound", f"{unknown} not found")
        for instance_id in ids:
            item = self.instances[instance_id]
            if self.slow_terminate and item["state"] != "terminated":
                item.update(state="shutting-down", slow_terminate=self.slow_terminate)
            else:
                item["state"] = "terminated"
        return 200, f"<TerminateInstancesResponse {NS}><instancesSet/></TerminateInstancesResponse>"

    def CreateTags(self, params):
        ids = [value[""] for value in indexed(params, "ResourceId")]
        tags = {tag["Key"]: tag.get("Value", "") for tag in indexed(params, "Tag")}
        for instance_id in ids:
            self.instances[instance_id]["tags"].update(tags)
        return 200, f"<CreateTagsResponse {NS}><return>true</return></CreateTagsResponse>"

    # ------------------------------------------------------------ image builder

    def lagging(self, filters):
        """Whether this tag-filtered describe answers nothing (`hide_tagged`)."""
        if self.hide_tagged > 0 and any(name.startswith("tag:") for name in filters):
            self.hide_tagged -= 1
            return True
        return False

    @staticmethod
    def tag_specs(params):
        """{resource type: {key: value}} of the TagSpecification.N parameters."""
        out = {}
        for spec in indexed(params, "TagSpecification"):
            keys = {k.split(".")[1]: v for k, v in spec.items() if k.startswith("Tag.") and k.endswith(".Key")}
            values = {k.split(".")[1]: v for k, v in spec.items() if k.startswith("Tag.") and k.endswith(".Value")}
            out[spec.get("ResourceType")] = {keys[i]: values.get(i, "") for i in keys}
        return out

    def DescribeSubnets(self, params):
        ids = [value[""] for value in indexed(params, "SubnetId")]
        unknown = [subnet for subnet in ids if subnet not in self.subnets]
        if unknown:
            return 400, self.error("InvalidSubnetID.NotFound", f"{unknown} not found")
        items = "".join(f"<item><subnetId>{s}</subnetId><vpcId>{self.subnets[s]}</vpcId></item>" for s in ids)
        return 200, f"<DescribeSubnetsResponse {NS}><subnetSet>{items}</subnetSet></DescribeSubnetsResponse>"

    def CreateSecurityGroup(self, params):
        if any(group["name"] == params["GroupName"] for group in self.security_groups.values()):
            return 400, self.error("InvalidGroup.Duplicate", params["GroupName"])
        group_id = f"sg-{next(self.ids):017x}"
        self.security_groups[group_id] = {"name": params["GroupName"], "vpc_id": params.get("VpcId"),
                                          "tags": self.tag_specs(params).get("security-group", {})}
        return 200, (f"<CreateSecurityGroupResponse {NS}><return>true</return><groupId>{group_id}</groupId>"
                     f"</CreateSecurityGroupResponse>")

    def DeleteSecurityGroup(self, params):
        group_id = params["GroupId"]
        if group_id not in self.security_groups:
            return 400, self.error("InvalidGroup.NotFound", f"{group_id} not found")
        if any(group_id in item.get("security_groups", ()) and item["state"] != "terminated"
               for item in self.instances.values()):
            return 400, self.error("DependencyViolation", f"{group_id} has a dependent object")
        del self.security_groups[group_id]
        return 200, f"<DeleteSecurityGroupResponse {NS}><return>true</return></DeleteSecurityGroupResponse>"

    def RunInstances(self, params):
        if params.get("ImageId") not in self.images:
            return 400, self.error("InvalidAMIID.NotFound", f"{params.get('ImageId')} not found")
        token = params.get("ClientToken")
        if token in self.client_tokens:
            return 200, (f"<RunInstancesResponse {NS}><instancesSet><item><instanceId>{self.client_tokens[token]}"
                         f"</instanceId></item></instancesSet></RunInstancesResponse>")
        image = self.images[params["ImageId"]]
        kind = params.get("InstanceType", "m7i.large")
        if image["architecture"] != aws.instance_arch(kind):
            return 400, self.error("InvalidParameterValue", f"The architecture '{kind}' of the specified instance type "
                                   f"does not match the architecture '{image['architecture']}' of the specified AMI")
        code = self.over_quota("on-demand", kind)
        if code is not None:
            return 400, self.error(code, "quota")
        instance_id = self.add_instance(self.tag_specs(params).get("instance", {}), state="running",
                                        lifecycle="on-demand")
        self.instances[instance_id].update({"type": kind,
            "security_groups": [value[""] for value in indexed(params, "SecurityGroupId")],
            "user_data": base64.b64decode(params.get("UserData", "")),
            "subnet": params.get("SubnetId"), "image_id": params["ImageId"]})
        if token:
            self.client_tokens[token] = instance_id
        return 200, (f"<RunInstancesResponse {NS}><instancesSet><item><instanceId>{instance_id}</instanceId>"
                     f"<instanceState><name>pending</name></instanceState></item></instancesSet></RunInstancesResponse>")

    def StopInstances(self, params):
        ids = [value[""] for value in indexed(params, "InstanceId")]
        for instance_id in ids:
            if self.instances[instance_id]["state"] != "stopped":
                self.instances[instance_id]["state"] = "stopping"
        return 200, f"<StopInstancesResponse {NS}><instancesSet/></StopInstancesResponse>"

    def GetConsoleOutput(self, params):
        text = self.console.get(params["InstanceId"], "")
        output = f"<output>{base64.b64encode(text.encode()).decode()}</output>" if text else ""
        return 200, (f"<GetConsoleOutputResponse {NS}><instanceId>{params['InstanceId']}</instanceId>{output}"
                     f"</GetConsoleOutputResponse>")

    def CreateImage(self, params):
        instance = self.instances.get(params["InstanceId"])
        if instance is None:
            return 400, self.error("InvalidInstanceID.NotFound", params["InstanceId"])
        if instance["state"] != "stopped":
            return 400, self.error("IncorrectInstanceState", f"{params['InstanceId']} is {instance['state']}")
        if any(image["name"] == params["Name"] for image in self.images.values()):
            return 400, self.error("InvalidAMIName.Duplicate", params["Name"])
        image_id = f"ami-{next(self.ids):017x}"
        snapshot_id = f"snap-{next(self.ids):017x}"
        source = self.images.get(instance.get("image_id")) or {}
        self.images[image_id] = {"state": "pending", "name": params["Name"],
                                 "architecture": source.get("architecture", "x86_64"),
                                 "root_device_name": "/dev/sda1", "tags": self.tag_specs(params).get("image", {}),
                                 "instance_id": params["InstanceId"],
                                 "snapshot_tags": self.tag_specs(params).get("snapshot", {}),
                                 "snapshot_id": snapshot_id}
        self.snapshots[snapshot_id] = {"state": "pending", "tags": self.tag_specs(params).get("snapshot", {}),
                                       "image_id": image_id}
        return 200, f"<CreateImageResponse {NS}><imageId>{image_id}</imageId></CreateImageResponse>"

    def DescribeImages(self, params):
        ids = [value[""] for value in indexed(params, "ImageId")]
        filters = {f["Name"]: {v for k, v in f.items() if k.startswith("Value.")} for f in indexed(params, "Filter")}
        if not ids:  # by filter (only tag:<key> here); every image counts as owned by "self"
            if self.lagging(filters):
                return 200, f"<DescribeImagesResponse {NS}><imagesSet></imagesSet></DescribeImagesResponse>"
            ids = [image_id for image_id, image in self.images.items()
                   if all(name.startswith("tag:") and image["tags"].get(name[4:]) in values
                          for name, values in filters.items())]
        unknown = [image_id for image_id in ids if image_id not in self.images]
        if unknown:
            return 400, self.error("InvalidAMIID.NotFound", f"{unknown} not found")
        items = []
        for image_id in ids:
            image = self.images[image_id]
            tags = "".join(f"<item><key>{escape(k)}</key><value>{escape(v)}</value></item>"
                           for k, v in image["tags"].items())
            reason = "<stateReason><message>injected</message></stateReason>" if image["state"] == "failed" else ""
            if image.get("snapshot_id"):
                reason += (f"<blockDeviceMapping><item><deviceName>/dev/sda1</deviceName><ebs><snapshotId>"
                           f"{image['snapshot_id']}</snapshotId></ebs></item></blockDeviceMapping>")
            items.append(f"<item><imageId>{image_id}</imageId><imageState>{image['state']}</imageState>"
                         f"<name>{escape(image['name'])}</name><architecture>{image['architecture']}</architecture>"
                         f"<rootDeviceName>{image['root_device_name']}</rootDeviceName>{reason}"
                         f"<tagSet>{tags}</tagSet></item>")
            if image["state"] == "pending":
                image["state"] = self.image_outcome
                if image.get("snapshot_id") in self.snapshots:
                    self.snapshots[image["snapshot_id"]]["state"] = "completed"
        return 200, f"<DescribeImagesResponse {NS}><imagesSet>{''.join(items)}</imagesSet></DescribeImagesResponse>"

    def DescribeSecurityGroups(self, params):
        filters = {f["Name"]: {v for k, v in f.items() if k.startswith("Value.")} for f in indexed(params, "Filter")}
        if self.lagging(filters):
            return 200, f"<DescribeSecurityGroupsResponse {NS}><securityGroupInfo></securityGroupInfo></DescribeSecurityGroupsResponse>"
        items = "".join(f"<item><groupId>{group_id}</groupId><groupName>{escape(group['name'])}</groupName>"
                        f"<vpcId>{group['vpc_id']}</vpcId></item>"
                        for group_id, group in self.security_groups.items()
                        if all(name.startswith("tag:") and group["tags"].get(name[4:]) in values
                               for name, values in filters.items()))
        return 200, (f"<DescribeSecurityGroupsResponse {NS}><securityGroupInfo>{items}</securityGroupInfo>"
                     f"</DescribeSecurityGroupsResponse>")

    def DescribeSnapshots(self, params):
        filters = {f["Name"]: {v for k, v in f.items() if k.startswith("Value.")} for f in indexed(params, "Filter")}
        if self.lagging(filters):
            return 200, f"<DescribeSnapshotsResponse {NS}><snapshotSet></snapshotSet></DescribeSnapshotsResponse>"
        items = "".join(f"<item><snapshotId>{snapshot_id}</snapshotId><status>{snapshot['state']}</status><tagSet>"
                        + "".join(f"<item><key>{escape(k)}</key><value>{escape(v)}</value></item>"
                                  for k, v in snapshot["tags"].items())
                        + "</tagSet></item>"
                        for snapshot_id, snapshot in self.snapshots.items()
                        if all(name.startswith("tag:") and snapshot["tags"].get(name[4:]) in values
                               for name, values in filters.items()))
        return 200, f"<DescribeSnapshotsResponse {NS}><snapshotSet>{items}</snapshotSet></DescribeSnapshotsResponse>"

    def DeleteSnapshot(self, params):
        snapshot = self.snapshots.get(params["SnapshotId"])
        if snapshot is None:
            return 400, self.error("InvalidSnapshot.NotFound", params["SnapshotId"])
        if snapshot["image_id"] in self.images:
            return 400, self.error("InvalidSnapshot.InUse", f"{params['SnapshotId']} is used by {snapshot['image_id']}")
        if self.snapshot_in_use > 0:
            self.snapshot_in_use -= 1
            return 400, self.error("InvalidSnapshot.InUse", f"{params['SnapshotId']} is still in use")
        del self.snapshots[params["SnapshotId"]]
        return 200, f"<DeleteSnapshotResponse {NS}><return>true</return></DeleteSnapshotResponse>"

    def DeregisterImage(self, params):
        if params["ImageId"] not in self.images:
            return 400, self.error("InvalidAMIID.NotFound", params["ImageId"])
        del self.images[params["ImageId"]]
        return 200, f"<DeregisterImageResponse {NS}><return>true</return></DeregisterImageResponse>"
