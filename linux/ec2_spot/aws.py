"""A minimal AWS client for the EC2 spot provider: Signature Version 4 and the EC2 Query API, over urllib.

Stdlib only (linux/boundary_test.py). Nothing here knows about CI: the provider (provider.py) and the image builder
call it.

- `sign(...)`: SigV4 headers for one request (AWS's published test vectors are in aws_test.py).
- Credentials: `EnvCredentials` reads the standard AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY / AWS_SESSION_TOKEN
  variables (for tests and a controller outside EC2); `ImdsCredentials` reads the instance role through IMDSv2 and
  fetches new ones `refresh_before_s` before the old ones expire.
- `Ec2`: CreateFleet, DescribeInstances, TerminateInstances, CreateTags, and the launch template version calls
  a per-instance user data needs (CreateFleet takes user data only from a launch template): create, describe and
  delete. A throttled
  answer, a 5xx or a broken connection is tried again with exponential backoff, up to `attempts` times; any other
  4xx fails at once as AwsError with AWS's error code.
"""

import datetime
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ElementTree

IMDS_URL = "http://169.254.169.254"  # leak-check: allow the EC2 instance metadata service's fixed link-local address
EC2_VERSION = "2016-11-15"
ALGORITHM = "AWS4-HMAC-SHA256"
# Error codes AWS sends for "slow down" or "try again"; a 5xx is always tried again.
RETRYABLE = frozenset({
    "RequestLimitExceeded", "Throttling", "ThrottlingException", "RequestThrottled", "TooManyRequestsException",
    "ServiceUnavailable", "Unavailable", "InternalError", "InternalFailure",
})


class AwsError(Exception):
    """A failed AWS call. `code` is AWS's error code (or `network`, `bad_reply`, `credentials`); `status` the HTTP
    status (None when no answer came)."""

    def __init__(self, code, message="", status=None):
        super().__init__(f"{code}: {message}" if message else code)
        self.code, self.message, self.status = code, str(message)[:500], status

    @property
    def retryable(self):
        return self.code in RETRYABLE or self.code == "network" or (self.status or 0) >= 500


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
        for attempt in range(self.attempts):
            try:
                return self._send(body)
            except AwsError as error:
                if not error.retryable or attempt == self.attempts - 1:
                    raise
                self.sleep(self.retry_s * 2 ** attempt)
        raise AssertionError("unreachable")

    def _send(self, body):
        headers = sign("POST", self.endpoint, {"Content-Type": "application/x-www-form-urlencoded; charset=utf-8"},
                       body, self.credentials.get(), self.region, "ec2", self.now())
        request = urllib.request.Request(self.endpoint, data=body, method="POST", headers=headers)
        try:
            with self.opener(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            raw = error.read()
            code, message = "http_" + str(error.code), ""
            try:
                root = _strip(ElementTree.fromstring(raw))
                code = _text(root, ".//Error/Code", code)
                message = _text(root, ".//Error/Message", "")
            except ElementTree.ParseError:
                pass
            raise AwsError(code, message, error.code) from None
        except (urllib.error.URLError, OSError) as error:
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
        type, private_ip}]."""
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
