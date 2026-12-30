"""A minimal AWS client for the EC2 spot provider: Signature Version 4 and the EC2 Query API, over urllib.

Stdlib only (linux/boundary_test.py). Nothing here knows about CI: the provider (provider.py) and the image builder
call it.

- `sign(...)`: SigV4 headers for one request (AWS's published test vectors are in aws_test.py).
- Credentials: `EnvCredentials` reads the standard AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY / AWS_SESSION_TOKEN
  variables (for tests and a controller outside EC2); `ImdsCredentials` reads the instance role through IMDSv2 and
  fetches new ones `refresh_before_s` before the old ones expire.
- `Ec2`: CreateFleet, DescribeInstances, TerminateInstances, CreateTags, and the launch template version calls
  a per-instance user data needs (CreateFleet takes user data only from a launch template): create, describe and
  delete. For the image builder (build_ami.py) also RunInstances, StopInstances, GetConsoleOutput, CreateImage,
  DescribeImages, DeregisterImage, DescribeSubnets and a security group's create, describe and delete.
- `Ssm`: GetParameter (the JSON protocol), for the public parameter that names Canonical's current Ubuntu image.
- `ServiceQuotas`: GetServiceQuota (the JSON protocol), for the account's applied vCPU quotas (vcpu_pool.py).
- `instance_arch(type)`: the CPU architecture an instance type runs, as EC2 names an image's (`x86_64`, `arm64`),
  from the type's name alone (no call). `instance_vcpus(type)` and `standard_family(type)` read its size and whether
  the Standard vCPU quotas count it the same way.

A throttled answer, a RetryableConflict, a 5xx or a broken connection is tried again with exponential backoff, up to
`attempts` times; any other 4xx fails at once as AwsError with AWS's error code.
"""

import base64
import datetime
import hashlib
import hmac
import http.client
import json
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ElementTree

IMDS_URL = "http://169.254.169.254"  # leak-check: allow the EC2 instance metadata service's fixed link-local address
EC2_VERSION = "2016-11-15"
ALGORITHM = "AWS4-HMAC-SHA256"
# Error codes AWS sends for "slow down" or "try again"; a 5xx is always tried again.
THROTTLED = frozenset({
    "RequestLimitExceeded", "Throttling", "ThrottlingException", "RequestThrottled", "TooManyRequestsException",
})
RETRYABLE = THROTTLED | {
    "ServiceUnavailable", "Unavailable", "InternalError", "InternalFailure",
    "RetryableConflict",  # a launch template changed by two calls at once: this one was refused and did nothing
}


# The architectures an image and an instance type can have, by EC2's names for an image's (DescribeImages).
X86_64, ARM64 = "x86_64", "arm64"
ARCHES = (X86_64, ARM64)
# An instance family: a series (m, c, r, im, hpc ...), a generation number, then attribute letters, and an optional
# suffix (-flex, -12tb ...). A `g` among the attributes is AWS Graviton (m8g, c7gn, m7gd, r8gd, im4gn, is4gen, t4g,
# g5g); every other family of a known series is x86_64 (m8a, m7a, m6a, c7a, c7i, m7i, g4dn, g5, gr6, inf2, ...). A
# series not listed here (a typo, a Mac family, a new one) is not read: the provider refuses it rather than guess.
FAMILY = re.compile(r"([a-z]+)([0-9]+)([a-z]*)(-[a-z0-9]+)?")
SERIES = frozenset({"a", "c", "d", "dl", "f", "g", "gr", "h", "hpc", "i", "im", "inf", "is", "m", "p", "r", "t", "trn",
                    "u", "vt", "x", "z"})
ARM64_FAMILIES = frozenset({"a1"})  # the first Graviton, named before the `g` attribute
# The known series the Standard vCPU quotas leave out ("Standard (A, C, D, H, I, M, R, T, Z)"): each has a quota of its
# own. A Mac runs on a dedicated host, which no vCPU quota counts.
OTHER_QUOTA_SERIES = frozenset({"dl", "f", "g", "gr", "hpc", "inf", "mac", "p", "trn", "u", "vt", "x"})
SIZE = re.compile(r"(?:metal-)?([0-9]*)xlarge|metal-([0-9]+)xl")


def instance_arch(instance_type):
    """`arm64` or `x86_64` for an EC2 instance type such as `m8g.xlarge`, or None for a name this does not read (a
    series not in SERIES, such as a Mac family, which runs on dedicated hosts, or a malformed name)."""
    family = str(instance_type).partition(".")[0]
    found = FAMILY.fullmatch(family)
    if not found or found[1] not in SERIES:
        return None
    if family in ARM64_FAMILIES:
        return ARM64
    return ARM64 if "g" in found[3] else X86_64


def standard_family(instance_type):
    """Whether the Standard vCPU quotas count `instance_type`. A series this does not know counts, to be safe."""
    return re.match(r"[a-z]*", str(instance_type))[0] not in OTHER_QUOTA_SERIES


def instance_vcpus(instance_type):
    """The default vCPUs of an EC2 instance type, from its name, or None for a size this does not read (`metal`)."""
    family, _, size = str(instance_type).partition(".")
    found = SIZE.fullmatch(size)
    if found:
        return 4 * int(found[1] or found[2] or 1)
    if size == "large":
        return 2
    if size == "medium":  # one vCPU, but two for the burstable families
        return 2 if family.startswith("t") else 1
    return 2 if size in ("nano", "micro", "small") else None


class AwsError(Exception):
    """A failed AWS call. `code` is AWS's error code (or `network`, `bad_reply`, `credentials`); `status` the HTTP
    status (None when no answer came). `may_have_run`: AWS may have done what was asked all the same, on this try or an
    earlier one of the same call."""

    def __init__(self, code, message="", status=None):
        super().__init__(f"{code}: {message}" if message else code)
        self.code, self.message, self.status = code, str(message)[:500], status
        self.may_have_run = code in ("network", "bad_reply") or ((status or 0) >= 500 and code not in THROTTLED)

    @property
    def retryable(self):
        return self.code in RETRYABLE or self.code == "network" or (self.status or 0) >= 500


def _error_body(error):
    """The body of an HTTP error, or nothing when it is cut short: the status alone still says what failed."""
    try:
        return error.read()
    except (http.client.HTTPException, OSError):
        return b""


# ------------------------------------------------------------------ signing


def _hmac(key, text):
    return hmac.new(key, text.encode(), hashlib.sha256).digest()


def signing_key(secret_key, date, region, service):
    """The SigV4 key for `date` (YYYYMMDD)."""
    key = _hmac(("AWS4" + secret_key).encode(), date)
    for part in (region, service, "aws4_request"):
        key = _hmac(key, part)
    return key


def _quote(text):
    return urllib.parse.quote(text, safe="-_.~")


def canonical_request(method, url, headers, body):
    """(canonical request, signed header names) for SigV4. `headers` must include host."""
    parts = urllib.parse.urlsplit(url)
    path = urllib.parse.quote(parts.path or "/", safe="/-_.~")
    query = sorted((_quote(k), _quote(v)) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
    canonical_query = "&".join(f"{k}={v}" for k, v in query)
    folded = {}
    for name, value in headers.items():
        folded.setdefault(name.lower().strip(), []).append(" ".join(str(value).split()))
    names = sorted(folded)
    canonical_headers = "".join(f"{name}:{','.join(folded[name])}\n" for name in names)
    signed = ";".join(names)
    payload = hashlib.sha256(body or b"").hexdigest()
    return "\n".join([method, path, canonical_query, canonical_headers, signed, payload]), signed


def sign(method, url, headers, body, credentials, region, service, now):
    """`headers` plus X-Amz-Date, X-Amz-Security-Token (with a session token) and Authorization. `now`: a UTC
    datetime or epoch seconds."""
    if not isinstance(now, datetime.datetime):
        now = datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date = amz_date[:8]
    signed_headers = dict(headers)
    if not any(name.lower() == "host" for name in signed_headers):
        signed_headers["Host"] = urllib.parse.urlsplit(url).netloc
    signed_headers["X-Amz-Date"] = amz_date
    if credentials.token:
        signed_headers["X-Amz-Security-Token"] = credentials.token
    request, signed = canonical_request(method, url, signed_headers, body)
    scope = f"{date}/{region}/{service}/aws4_request"
    to_sign = "\n".join([ALGORITHM, amz_date, scope, hashlib.sha256(request.encode()).hexdigest()])
    signature = hmac.new(signing_key(credentials.secret_key, date, region, service), to_sign.encode(),
                         hashlib.sha256).hexdigest()
    signed_headers["Authorization"] = (f"{ALGORITHM} Credential={credentials.access_key}/{scope}, "
                                       f"SignedHeaders={signed}, Signature={signature}")
    return signed_headers


# -------------------------------------------------------------- credentials


class Credentials:
    def __init__(self, access_key, secret_key, token=None, expires_at=None):
        self.access_key, self.secret_key, self.token, self.expires_at = access_key, secret_key, token, expires_at

    def __repr__(self):  # never print the secret
        return f"Credentials({self.access_key[:4]}…, expires_at={self.expires_at})"


class EnvCredentials:
    """The standard environment variables. Raises AwsError `credentials` when they are not set."""

    def __init__(self, env):
        self.env = env

    def get(self):
        access, secret = self.env.get("AWS_ACCESS_KEY_ID"), self.env.get("AWS_SECRET_ACCESS_KEY")
        if not access or not secret:
            raise AwsError("credentials", "AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY are not set")
        return Credentials(access, secret, self.env.get("AWS_SESSION_TOKEN") or None)


def parse_time(text):
    """Epoch seconds of an AWS ISO 8601 time ("2026-01-02T03:04:05Z" or with fractions)."""
    text = text.strip().replace("Z", "+00:00")
    return datetime.datetime.fromisoformat(text).timestamp()


class Imds:
    """IMDSv2: a session token from PUT /latest/api/token, then GETs with it. Used by ImdsCredentials."""

    def __init__(self, url=IMDS_URL, opener=urllib.request.urlopen, now=time.time, timeout=2.0, ttl_s=21600):
        self.url, self.opener, self.now, self.timeout, self.ttl_s = url.rstrip("/"), opener, now, timeout, ttl_s
        self.token, self.token_until = None, 0.0

    def session(self):
        if self.token is None or self.now() >= self.token_until:
            request = urllib.request.Request(self.url + "/latest/api/token", method="PUT",
                                             headers={"X-aws-ec2-metadata-token-ttl-seconds": str(self.ttl_s)})
            with self.opener(request, timeout=self.timeout) as response:
                self.token = response.read().decode().strip()
            self.token_until = self.now() + self.ttl_s - 60
        return self.token

    def get(self, path):
        """The body at `path`, or None on 404."""
        request = urllib.request.Request(self.url + path, headers={"X-aws-ec2-metadata-token": self.session()})
        try:
            with self.opener(request, timeout=self.timeout) as response:
                return response.read().decode()
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            if error.code == 401:
                self.token = None  # the session token expired early: a fresh one next time
            raise


class ImdsCredentials:
    """The instance role's credentials, from IMDSv2, cached until `refresh_before_s` before they expire."""

    ROLE_PATH = "/latest/meta-data/iam/security-credentials/"

    def __init__(self, imds=None, now=time.time, refresh_before_s=300.0):
        self.imds, self.now, self.refresh_before_s = imds or Imds(now=now), now, refresh_before_s
        self.cached = None

    def get(self):
        if self.cached is not None and self.now() < self.cached.expires_at - self.refresh_before_s:
            return self.cached
        try:
            role = (self.imds.get(self.ROLE_PATH) or "").split()
            if not role:
                raise AwsError("credentials", "the instance has no IAM role")
            document = json.loads(self.imds.get(self.ROLE_PATH + role[0]) or "{}")
            if document.get("Code", "Success") != "Success":
                raise AwsError("credentials", f"IMDS answered {document.get('Code')}")
            self.cached = Credentials(document["AccessKeyId"], document["SecretAccessKey"], document.get("Token"),
                                      parse_time(document["Expiration"]))
        except (OSError, ValueError, KeyError) as error:
            if self.cached is not None and self.now() < self.cached.expires_at:
                return self.cached  # still valid: refresh again next call
            raise AwsError("credentials", f"IMDS: {type(error).__name__}: {error}") from None
        return self.cached


# --------------------------------------------------------------- EC2 query


def flatten(value, prefix=""):
    """EC2 Query parameters of a nested value: dict keys joined with ".", list items numbered from 1."""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            out.update(flatten(item, f"{prefix}.{key}" if prefix else key))
        return out
    if isinstance(value, (list, tuple)):
        out = {}
        for index, item in enumerate(value, 1):
            out.update(flatten(item, f"{prefix}.{index}"))
        return out
    if value is None:
        return {}
    if isinstance(value, bool):
        return {prefix: "true" if value else "false"}
    return {prefix: str(value)}


def _strip(element):
    for node in element.iter():
        if isinstance(node.tag, str) and "}" in node.tag:
            node.tag = node.tag.split("}", 1)[1]
    return element


def _text(element, path, default=None):
    found = element.find(path)
    return default if found is None or found.text is None else found.text


def _items(element, path):
    found = element.find(path)
    return [] if found is None else found.findall("item")


def _retrying(send, attempts, retry_s, sleep):
    """send(), tried again with exponential backoff while it fails with a retryable AwsError."""
    may_have_run = False
    for attempt in range(attempts):
        try:
            return send()
        except AwsError as error:
            error.may_have_run = may_have_run = may_have_run or error.may_have_run
            if not error.retryable or attempt == attempts - 1:
                raise
            sleep(retry_s * 2 ** attempt)
    raise AssertionError("unreachable")


class Ec2:
    """The EC2 Query API for one region. `credentials` has get() -> Credentials. `endpoint` overrides
    https://ec2.<region>.amazonaws.com/ (a VPC endpoint, or a test's fake)."""

    def __init__(self, region, credentials, endpoint=None, opener=urllib.request.urlopen, now=time.time,
                 sleep=time.sleep, attempts=5, retry_s=0.5, timeout=30.0):
        self.region, self.credentials = region, credentials
        self.endpoint = endpoint or f"https://ec2.{region}.amazonaws.com/"
        self.opener, self.now, self.sleep = opener, now, sleep
        self.attempts, self.retry_s, self.timeout = max(1, attempts), retry_s, timeout

    def call(self, action, params=None):
        """The parsed XML answer of `action` (namespaces stripped). Raises AwsError."""
        body = urllib.parse.urlencode({"Action": action, "Version": EC2_VERSION, **flatten(params or {})}).encode()
        return _retrying(lambda: self._send(body), self.attempts, self.retry_s, self.sleep)

    def _send(self, body):
        headers = sign("POST", self.endpoint, {"Content-Type": "application/x-www-form-urlencoded; charset=utf-8"},
                       body, self.credentials.get(), self.region, "ec2", self.now())
        request = urllib.request.Request(self.endpoint, data=body, method="POST", headers=headers)
        try:
            with self.opener(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            raw = _error_body(error)
            code, message = "http_" + str(error.code), ""
            try:
                root = _strip(ElementTree.fromstring(raw))
                code = _text(root, ".//Error/Code", code)
                message = _text(root, ".//Error/Message", "")
            except ElementTree.ParseError:
                pass
            raise AwsError(code, message, error.code) from None
        except (urllib.error.URLError, http.client.HTTPException, OSError) as error:  # a reply cut short included
            raise AwsError("network", f"{type(error).__name__}: {error}") from None
        try:
            return _strip(ElementTree.fromstring(raw))
        except ElementTree.ParseError as error:
            raise AwsError("bad_reply", str(error), 200) from None

    # The calls the provider and the image builder use.

    def create_fleet(self, params):
        """CreateFleet (`params` as nested EC2 names). {"instances": [{id, lifecycle, type}], "errors": [{code,
        message, lifecycle}]}: an instant fleet answers 200 with errors for the pools it could not fill."""
        root = self.call("CreateFleet", params)
        instances = []
        for item in _items(root, "fleetInstanceSet"):
            for instance_id in _items(item, "instanceIds"):
                instances.append({"id": instance_id.text, "lifecycle": _text(item, "lifecycle"),
                                  "type": _text(item, "instanceType")})
        errors = [{"code": _text(item, "errorCode", "unknown"), "message": _text(item, "errorMessage", ""),
                   "lifecycle": _text(item, "lifecycle")} for item in _items(root, "errorSet")]
        return {"instances": instances, "errors": errors}

    def describe_instances(self, filters):
        """DescribeInstances with {filter name: [values]}, every page. [{id, state, launch_time, tags, lifecycle,
        type, vcpus (None: not said), private_ip}]."""
        params = {"Filter": [{"Name": name, "Value": list(values)} for name, values in filters.items()],
                  "MaxResults": 1000}
        out = []
        while True:
            root = self.call("DescribeInstances", params)
            for reservation in _items(root, "reservationSet"):
                for item in _items(reservation, "instancesSet"):
                    launched = _text(item, "launchTime")
                    out.append({
                        "id": _text(item, "instanceId"),
                        "state": _text(item, "instanceState/name"),
                        "launch_time": parse_time(launched) if launched else None,
                        "tags": {_text(tag, "key"): _text(tag, "value", "") for tag in _items(item, "tagSet")},
                        "lifecycle": _text(item, "instanceLifecycle", "on-demand"),
                        "type": _text(item, "instanceType"),
                        "vcpus": (int(_text(item, "cpuOptions/coreCount", "0"))
                                  * int(_text(item, "cpuOptions/threadsPerCore", "1"))) or None,
                        "private_ip": _text(item, "privateIpAddress"),
                    })
            token = _text(root, "nextToken")
            if not token:
                return out
            params = {**params, "NextToken": token}

    def terminate_instances(self, instance_ids):
        """TerminateInstances. An instance that is already gone counts as terminated."""
        if not instance_ids:
            return
        try:
            self.call("TerminateInstances", {"InstanceId": list(instance_ids)})
        except AwsError as error:
            if error.code != "InvalidInstanceID.NotFound":
                raise

    def create_tags(self, resource_ids, tags):
        self.call("CreateTags", {"ResourceId": list(resource_ids),
                                 "Tag": [{"Key": key, "Value": value} for key, value in tags.items()]})

    def create_launch_template_version(self, template_id, source_version, data, description=None):
        """A new version of `template_id` based on `source_version`, with `data` (LaunchTemplateData names)
        replacing what it names, and `description` as its VersionDescription. Its version number."""
        params = {"LaunchTemplateId": template_id, "LaunchTemplateData": data}
        if source_version:
            params["SourceVersion"] = source_version
        if description:
            params["VersionDescription"] = description
        root = self.call("CreateLaunchTemplateVersion", params)
        number = _text(root, "launchTemplateVersion/versionNumber")
        if number is None:
            raise AwsError("bad_reply", "CreateLaunchTemplateVersion named no version", 200)
        return int(number)

    def describe_launch_template_versions(self, template_id):
        """Every version of `template_id`, every page: [{version, description, create_time, default}]."""
        params = {"LaunchTemplateId": template_id, "MaxResults": 200}
        out = []
        while True:
            root = self.call("DescribeLaunchTemplateVersions", params)
            for item in _items(root, "launchTemplateVersionSet"):
                created = _text(item, "createTime")
                out.append({"version": int(_text(item, "versionNumber", "0")),
                            "description": _text(item, "versionDescription"),
                            "create_time": parse_time(created) if created else None,
                            "default": _text(item, "defaultVersion") == "true"})
            token = _text(root, "nextToken")
            if not token:
                return out
            params = {**params, "NextToken": token}

    def delete_launch_template_versions(self, template_id, versions):
        """Delete up to 200 versions of `template_id`. The version numbers AWS did not delete, with its codes:
        [(version, code)] (an already deleted version is not one of them)."""
        root = self.call("DeleteLaunchTemplateVersions", {"LaunchTemplateId": template_id,
                                                          "LaunchTemplateVersion": [str(v) for v in versions]})
        failed = []
        for item in _items(root, "unsuccessfullyDeletedLaunchTemplateVersionSet"):
            code = _text(item, "responseError/code", "unknown")
            if code != "launchTemplateVersionDoesNotExist":
                failed.append((int(_text(item, "versionNumber", "0")), code))
        return failed

    def run_instances(self, params):
        """RunInstances of one instance (`params` as nested EC2 names; MinCount and MaxCount are set here). Its id."""
        root = self.call("RunInstances", {**params, "MinCount": 1, "MaxCount": 1})
        instance_id = _text(root, "instancesSet/item/instanceId")
        if instance_id is None:
            raise AwsError("bad_reply", "RunInstances named no instance", 200)
        return instance_id

    def stop_instances(self, instance_ids):
        self.call("StopInstances", {"InstanceId": list(instance_ids)})

    def console_output(self, instance_id):
        """The instance's serial console text so far (GetConsoleOutput with Latest: Nitro instances only), or ""."""
        root = self.call("GetConsoleOutput", {"InstanceId": instance_id, "Latest": True})
        output = _text(root, "output")
        return base64.b64decode(output).decode("utf-8", "replace") if output else ""

    def create_image(self, instance_id, name, description=None, tags=None):
        """CreateImage of `instance_id`, with `tags` on the image and its snapshots. The image id."""
        params = {"InstanceId": instance_id, "Name": name}
        if description:
            params["Description"] = description
        if tags:
            tag_list = [{"Key": key, "Value": value} for key, value in tags.items()]
            params["TagSpecification"] = [{"ResourceType": kind, "Tag": tag_list} for kind in ("image", "snapshot")]
        image_id = _text(self.call("CreateImage", params), "imageId")
        if image_id is None:
            raise AwsError("bad_reply", "CreateImage named no image", 200)
        return image_id

    def describe_images(self, image_ids=(), filters=None, owners=()):
        """DescribeImages of `image_ids`, or of the images matching {filter name: [values]} owned by `owners` (such
        as "self"): [{id, state, name, architecture, root_device_name, state_reason, tags, snapshot_ids}]."""
        params = {"ImageId": list(image_ids), "Owner": list(owners)}
        if filters:
            params["Filter"] = [{"Name": name, "Value": list(values)} for name, values in filters.items()]
        root = self.call("DescribeImages", params)
        return [{"id": _text(item, "imageId"), "state": _text(item, "imageState"), "name": _text(item, "name"),
                 "architecture": _text(item, "architecture"), "root_device_name": _text(item, "rootDeviceName"),
                 "state_reason": _text(item, "stateReason/message"),
                 "tags": {_text(tag, "key"): _text(tag, "value", "") for tag in _items(item, "tagSet")},
                 "snapshot_ids": [_text(mapping, "ebs/snapshotId") for mapping in _items(item, "blockDeviceMapping")
                                  if _text(mapping, "ebs/snapshotId")]}
                for item in _items(root, "imagesSet")]

    def deregister_image(self, image_id):
        """DeregisterImage. An image that is already gone counts as deregistered."""
        try:
            self.call("DeregisterImage", {"ImageId": image_id})
        except AwsError as error:
            if error.code not in ("InvalidAMIID.NotFound", "InvalidAMIID.Unavailable"):
                raise

    def describe_snapshots(self, filters, owners=("self",)):
        """DescribeSnapshots matching {filter name: [values]}, owned by `owners`: [{id, state, tags}]."""
        params = {"Owner": list(owners),
                  "Filter": [{"Name": name, "Value": list(values)} for name, values in filters.items()]}
        root = self.call("DescribeSnapshots", params)
        return [{"id": _text(item, "snapshotId"), "state": _text(item, "status"),
                 "tags": {_text(tag, "key"): _text(tag, "value", "") for tag in _items(item, "tagSet")}}
                for item in _items(root, "snapshotSet")]

    def delete_snapshot(self, snapshot_id):
        """DeleteSnapshot. A snapshot that is already gone counts as deleted."""
        try:
            self.call("DeleteSnapshot", {"SnapshotId": snapshot_id})
        except AwsError as error:
            if error.code != "InvalidSnapshot.NotFound":
                raise

    def describe_subnets(self, subnet_ids):
        """DescribeSubnets of `subnet_ids`: [{id, vpc_id}]."""
        root = self.call("DescribeSubnets", {"SubnetId": list(subnet_ids)})
        return [{"id": _text(item, "subnetId"), "vpc_id": _text(item, "vpcId")} for item in _items(root, "subnetSet")]

    def describe_security_groups(self, filters):
        """DescribeSecurityGroups with {filter name: [values]}: [{id, name, vpc_id}]."""
        root = self.call("DescribeSecurityGroups",
                         {"Filter": [{"Name": name, "Value": list(values)} for name, values in filters.items()]})
        return [{"id": _text(item, "groupId"), "name": _text(item, "groupName"), "vpc_id": _text(item, "vpcId")}
                for item in _items(root, "securityGroupInfo")]

    def create_security_group(self, name, description, vpc_id, tags=None):
        """A security group in `vpc_id` (AWS gives it no inbound rule and all outbound). Its id."""
        params = {"GroupName": name, "GroupDescription": description, "VpcId": vpc_id}
        if tags:
            params["TagSpecification"] = [{"ResourceType": "security-group",
                                           "Tag": [{"Key": key, "Value": value} for key, value in tags.items()]}]
        group_id = _text(self.call("CreateSecurityGroup", params), "groupId")
        if group_id is None:
            raise AwsError("bad_reply", "CreateSecurityGroup named no group", 200)
        return group_id

    def delete_security_group(self, group_id):
        """DeleteSecurityGroup. A group that is already gone counts as deleted; one still in use raises
        AwsError `DependencyViolation`."""
        try:
            self.call("DeleteSecurityGroup", {"GroupId": group_id})
        except AwsError as error:
            if error.code != "InvalidGroup.NotFound":
                raise


class JsonApi:
    """An AWS API of the JSON protocol for one region. A subclass names its `service` (the endpoint's and the
    signature's) and the `target` prefix of X-Amz-Target. `endpoint` overrides https://<service>.<region>.amazonaws.com/."""

    service = target = None

    def __init__(self, region, credentials, endpoint=None, opener=urllib.request.urlopen, now=time.time,
                 sleep=time.sleep, attempts=5, retry_s=0.5, timeout=30.0):
        self.region, self.credentials = region, credentials
        self.endpoint = endpoint or f"https://{self.service}.{region}.amazonaws.com/"
        self.opener, self.now, self.sleep = opener, now, sleep
        self.attempts, self.retry_s, self.timeout = max(1, attempts), retry_s, timeout

    def call(self, action, payload):
        """The parsed JSON answer of `action`. Raises AwsError."""
        body = json.dumps(payload).encode()
        return _retrying(lambda: self._send(action, body), self.attempts, self.retry_s, self.sleep)

    def _send(self, action, body):
        headers = sign("POST", self.endpoint, {"Content-Type": "application/x-amz-json-1.1",
                                               "X-Amz-Target": f"{self.target}.{action}"},
                       body, self.credentials.get(), self.region, self.service, self.now())
        request = urllib.request.Request(self.endpoint, data=body, method="POST", headers=headers)
        try:
            with self.opener(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            raw = _error_body(error)
            code, message = "http_" + str(error.code), ""
            try:
                answer = json.loads(raw)
                code = str(answer.get("__type") or code).rsplit("#", 1)[-1]
                message = answer.get("message") or answer.get("Message") or ""
            except (ValueError, AttributeError):
                pass
            raise AwsError(code, message, error.code) from None
        except (urllib.error.URLError, http.client.HTTPException, OSError) as error:  # a reply cut short included
            raise AwsError("network", f"{type(error).__name__}: {error}") from None
        try:
            return json.loads(raw)
        except ValueError as error:
            raise AwsError("bad_reply", str(error), 200) from None


class Ssm(JsonApi):
    """The SSM API: GetParameter only."""

    service, target = "ssm", "AmazonSSM"

    def get_parameter(self, name):
        """The value of the parameter `name`."""
        value = (self.call("GetParameter", {"Name": name}).get("Parameter") or {}).get("Value")
        if not isinstance(value, str) or not value:
            raise AwsError("bad_reply", f"GetParameter {name} named no value", 200)
        return value


class ServiceQuotas(JsonApi):
    """The Service Quotas API: GetServiceQuota only."""

    service, target = "servicequotas", "ServiceQuotasV20190624"

    def get_service_quota(self, service_code, quota_code):
        """The applied value of an account's quota, rounded down to a whole number."""
        answer = self.call("GetServiceQuota", {"ServiceCode": service_code, "QuotaCode": quota_code})
        quota = answer.get("Quota") if isinstance(answer, dict) else None
        value = quota.get("Value") if isinstance(quota, dict) else None
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise AwsError("bad_reply", f"GetServiceQuota {quota_code} gave no usable value", 200)
        return int(value)
