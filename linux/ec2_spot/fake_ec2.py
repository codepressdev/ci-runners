"""A fake EC2 Query API endpoint for the tests: a real HTTP server on 127.0.0.1 that answers the calls aws.Ec2
makes with recorded-shape XML, and keeps its instances in memory. No test calls AWS.

Every request must be SigV4-signed with the test credentials (the fake checks the signature with aws.sign over
the same request). `calls` records (action, params) in order; `fail` queues (status, code) answers for the next
requests, and `fail_actions` {action: [(status, code)]} for the next requests of one action; `spot_capacity`
False answers every spot pool with InsufficientInstanceCapacity. `versions` is {template id: {number:
{"description", "create_time", "default"}}}, with version 1 the template's default.
"""

import http.server
import itertools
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
        self.on_demand_capacity = True
        self.instances = {}  # id -> {"state", "tags", "launch_time", "type", "lifecycle"}
        self.versions = {}  # template id -> {version number -> {"description", "create_time", "default"}}
        self.ids = itertools.count(1)
        self.version_numbers = itertools.count(2)
        self.lock = threading.Lock()
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                status, xml = fake.handle(self.headers, body, self.path)
                raw = xml.encode()
                self.send_response(status)
                self.send_header("Content-Type", "text/xml")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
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

    def add_instance(self, tags, state="running", launch_time=None, lifecycle="spot", instance_id=None):
        instance_id = instance_id or f"i-{next(self.ids):017x}"
        self.instances[instance_id] = {"state": state, "tags": dict(tags), "type": "m7i.large", "lifecycle": lifecycle,
                                       "launch_time": self.clock() if launch_time is None else launch_time}
        return instance_id

    # ---------------------------------------------------------------- serving

    def handle(self, headers, body, path):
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
            return getattr(self, action)(params)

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
        market = params["TargetCapacitySpecification.DefaultTargetCapacityType"]
        overrides = [key for key in params if key.startswith("LaunchTemplateConfigs.1.Overrides.")
                     and key.endswith(".SubnetId")]
        has = self.spot_capacity if market == "spot" else self.on_demand_capacity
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
        instance_id = self.add_instance(tags, state="pending", lifecycle=market)
        return 200, (f"<CreateFleetResponse {NS}><fleetId>fleet-1</fleetId><errorSet/><fleetInstanceSet><item>"
                     f"<lifecycle>{market}</lifecycle><instanceIds><item>{instance_id}</item></instanceIds>"
                     f"<instanceType>m7i.large</instanceType></item></fleetInstanceSet></CreateFleetResponse>")

    def DescribeInstances(self, params):
        filters = {f["Name"]: {v for k, v in f.items() if k.startswith("Value.")} for f in indexed(params, "Filter")}
        items = []
        for instance_id, item in self.instances.items():
            if not all(item["tags"].get(name[4:]) in values if name.startswith("tag:")
                       else item["state"] in values if name == "instance-state-name" else True
                       for name, values in filters.items()):
                continue
            tags = "".join(f"<item><key>{escape(k)}</key><value>{escape(v)}</value></item>"
                           for k, v in item["tags"].items())
            launched = aws.datetime.datetime.fromtimestamp(item["launch_time"], aws.datetime.timezone.utc)
            items.append(f"<item><instanceId>{instance_id}</instanceId><instanceState><name>{item['state']}</name>"
                         f"</instanceState><launchTime>{launched.strftime('%Y-%m-%dT%H:%M:%S.000Z')}</launchTime>"
                         f"<instanceType>{item['type']}</instanceType><privateIpAddress>192.0.2.10</privateIpAddress>"
                         f"{'<instanceLifecycle>spot</instanceLifecycle>' if item['lifecycle'] == 'spot' else ''}"
                         f"<tagSet>{tags}</tagSet></item>")
        body = "".join(f"<item><instancesSet>{item}</instancesSet></item>" for item in items)
        return 200, f"<DescribeInstancesResponse {NS}><reservationSet>{body}</reservationSet></DescribeInstancesResponse>"

    def TerminateInstances(self, params):
        ids = [value[""] for value in indexed(params, "InstanceId")]
        unknown = [instance_id for instance_id in ids if instance_id not in self.instances]
        if unknown:
            return 400, self.error("InvalidInstanceID.NotFound", f"{unknown} not found")
        for instance_id in ids:
            self.instances[instance_id]["state"] = "terminated"
        return 200, f"<TerminateInstancesResponse {NS}><instancesSet/></TerminateInstancesResponse>"

    def CreateTags(self, params):
        ids = [value[""] for value in indexed(params, "ResourceId")]
        tags = {tag["Key"]: tag.get("Value", "") for tag in indexed(params, "Tag")}
        for instance_id in ids:
            self.instances[instance_id]["tags"].update(tags)
        return 200, f"<CreateTagsResponse {NS}><return>true</return></CreateTagsResponse>"
