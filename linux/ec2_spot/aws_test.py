"""The AWS client (aws.py): SigV4 against AWS's published test vectors, the EC2 Query client against the fake EC2
endpoint (fake_ec2.py), and IMDSv2 credentials against a fake metadata service. No real AWS, no real waiting."""

import datetime
import io
import json
import unittest
import urllib.error
import urllib.parse

from ec2_spot import aws, fake_ec2

# AWS's Signature Version 4 test suite (aws-sig-v4-test-suite) and the IAM example of the SigV4 documentation:
# every case signs with these credentials at 2015-08-30T12:36:00Z in us-east-1.
NOW = datetime.datetime(2015, 8, 30, 12, 36, tzinfo=datetime.timezone.utc)
SUITE = aws.Credentials(fake_ec2.EXAMPLE_ACCESS_KEY_ID, fake_ec2.EXAMPLE_SECRET_ACCESS_KEY)
STS_TOKEN = ("AQoDYXdzEPT//////////wEXAMPLEtc764bNrC9SAPBSM22wDOk4x4HIZ8j4FZTwdQWLWsKWHGBuFqwAeMicRXmxfpSPfIeoIY"
             "RqTflfKD8YUuwthAx7mSEI/qkPpKPi/kMcGdQrmGdeehM4IC1NtBmUpp2wUE8phUZampKsburEDy0KPkyQDYwT7WZ0wq5VSXDvp75Y"
             "U9HFvlRd8Tx6q6fE8YQcHNVXAkiY9q6d+xo0rKwT38xVqr7ZD0u0iPPkUL64lIZbqBAz+scqKmlzm8FDrypNC9Yjc8fPOLn9FX9KSYv"
             "KTr4rvx3iSIlTJabIQwj2ICCR/oLxBA==")
VECTORS = [
    # (name, method, url, extra headers, body, service, credentials, signed headers, signature)
    ("get-vanilla", "GET", "https://example.amazonaws.com/", {}, b"", "service", SUITE, "host;x-amz-date",
     "5fa00fa31553b73ebf1942676e86291e8372ff2a2260956d9b8aae1d763fbf31"),
    ("get-vanilla-query-order-key-case", "GET", "https://example.amazonaws.com/?Param2=value2&Param1=value1", {}, b"",
     "service", SUITE, "host;x-amz-date", "b97d918cfa904a5beff61c982a1b6f458b799221646efd99d3219ec94cdf2500"),
    ("post-x-www-form-urlencoded", "POST", "https://example.amazonaws.com/",
     {"Content-Type": "application/x-www-form-urlencoded"}, b"Param1=value1", "service", SUITE,
     "content-type;host;x-amz-date", "ff11897932ad3f4e8b18135d722051e5ac45fc38421b1da7b9d196a0fe09473a"),
    ("post-sts-header-before", "POST", "https://example.amazonaws.com/", {}, b"", "service",
     aws.Credentials(fake_ec2.EXAMPLE_ACCESS_KEY_ID, fake_ec2.EXAMPLE_SECRET_ACCESS_KEY, STS_TOKEN), "host;x-amz-date;x-amz-security-token",
     "85d96828115b5dc0cfc3bd16ad9e210dd772bbebba041836c64533a82be05ead"),
    ("iam-list-users (SigV4 documentation)", "GET", "https://iam.amazonaws.com/?Action=ListUsers&Version=2010-05-08",
     {"Content-Type": "application/x-www-form-urlencoded; charset=utf-8"}, b"", "iam", SUITE,
     "content-type;host;x-amz-date", "5d672d79c15b13162d9279b0855cfba6789a8edb4c82c400e06b5924a6f2b5d7"),
]


class SigV4Tests(unittest.TestCase):
    def test_signatures_match_the_published_test_vectors(self):
        for name, method, url, headers, body, service, credentials, signed, signature in VECTORS:
            with self.subTest(vector=name):
                out = aws.sign(method, url, headers, body, credentials, "us-east-1", service, NOW)
                self.assertEqual(out["X-Amz-Date"], "20150830T123600Z")
                self.assertEqual(out["Authorization"],
                                 f"AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20150830/us-east-1/{service}/aws4_request, "
                                 f"SignedHeaders={signed}, Signature={signature}")

    def test_the_signing_key_matches_the_documented_one(self):
        self.assertEqual(aws.signing_key(fake_ec2.EXAMPLE_SECRET_ACCESS_KEY, "20150830", "us-east-1", "iam").hex(),
                         "c4afb1cc5771d871763a393e44b703571b55cc28424d1a5e86da6ed3c154a4b9")

    def test_nested_parameters_flatten_to_query_names(self):
        self.assertEqual(aws.flatten({"A": {"B": [{"C": 1}, {"C": True}], "D": None}, "E": ["x"]}),
                         {"A.B.1.C": "1", "A.B.2.C": "true", "E.1": "x"})


class Ec2ClientTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0
        self.ec2 = fake_ec2.FakeEc2(lambda: self.now)
        self.addCleanup(self.ec2.close)
        self.sleeps = []
        self.client = aws.Ec2("us-east-1", aws.EnvCredentials(fake_ec2.ENV), endpoint=self.ec2.url,
                              now=lambda: self.now, sleep=self.sleeps.append, attempts=4, retry_s=0.5)

    def test_throttling_and_5xx_are_tried_again_with_backoff(self):
        self.ec2.add_instance({"ci-runners:deployment": "d"})
        self.ec2.fail = [(503, "RequestLimitExceeded"), (500, "InternalError")]
        [item] = self.client.describe_instances({"tag:ci-runners:deployment": ["d"]})
        self.assertEqual(item["state"], "running")
        self.assertEqual(self.ec2.actions(), ["DescribeInstances"] * 3)
        self.assertEqual(self.sleeps, [0.5, 1.0])
        # A throttle that never ends fails after `attempts` tries, with AWS's code.
        self.ec2.fail = [(400, "RequestLimitExceeded")] * 4
        with self.assertRaises(aws.AwsError) as caught:
            self.client.describe_instances({})
        self.assertEqual((caught.exception.code, caught.exception.status), ("RequestLimitExceeded", 400))
        self.assertEqual(len(self.ec2.actions()), 7)

    def test_any_other_4xx_fails_at_once_with_the_aws_error_code(self):
        self.ec2.fail = [(400, "InvalidParameterValue")]
        with self.assertRaises(aws.AwsError) as caught:
            self.client.create_tags(["i-1"], {"a": "b"})
        self.assertEqual((caught.exception.code, caught.exception.status), ("InvalidParameterValue", 400))
        self.assertEqual(self.ec2.actions(), ["CreateTags"])
        self.assertEqual(self.sleeps, [])

    def test_a_wrong_signature_is_refused_by_the_fake(self):
        client = aws.Ec2("us-east-1", aws.EnvCredentials({"AWS_ACCESS_KEY_ID": fake_ec2.EXAMPLE_ACCESS_KEY_ID,
                                                          "AWS_SECRET_ACCESS_KEY": "not-the-key"}),
                         endpoint=self.ec2.url, now=lambda: self.now, sleep=self.sleeps.append)
        with self.assertRaises(aws.AwsError) as caught:
            client.describe_instances({})
        self.assertEqual(caught.exception.code, "SignatureDoesNotMatch")

    def test_terminating_an_instance_that_is_already_gone_succeeds(self):
        self.client.terminate_instances(["i-gone"])
        self.assertEqual(self.ec2.actions(), ["TerminateInstances"])

    def test_ssm_get_parameter_reads_the_value_and_names_aws_errors(self):
        ssm = aws.Ssm("us-east-1", aws.EnvCredentials(fake_ec2.ENV), endpoint=self.ec2.url, now=lambda: self.now,
                      sleep=self.sleeps.append, attempts=3, retry_s=0.5)
        self.ec2.parameters["/p"] = "ami-0123"
        self.ec2.fail_actions["ssm:GetParameter"] = [(400, "ThrottlingException")]
        self.assertEqual(ssm.get_parameter("/p"), "ami-0123")
        self.assertEqual((self.ec2.actions("ssm:GetParameter"), self.sleeps), (["ssm:GetParameter"] * 2, [0.5]))
        with self.assertRaises(aws.AwsError) as caught:
            ssm.get_parameter("/missing")
        self.assertEqual((caught.exception.code, caught.exception.status), ("ParameterNotFound", 400))

    def test_missing_environment_credentials_fail_by_name(self):
        with self.assertRaises(aws.AwsError) as caught:
            aws.EnvCredentials({}).get()
        self.assertEqual(caught.exception.code, "credentials")


class InstanceArchTests(unittest.TestCase):
    def test_graviton_families_are_arm64_and_the_rest_x86_64_and_an_unknown_one_is_none(self):
        table = {
            aws.ARM64: ["m8g", "m7g", "c8g", "c7g", "g5g", "c7gn", "m7gd", "im4gn", "is4gen", "r8gd", "t4g", "x2gd",
                        "hpc7g", "a1"],
            aws.X86_64: ["m8a", "m7a", "m6a", "c7a", "c7i", "m7i", "m7i-flex", "g5", "g4dn", "gr6", "inf2", "trn1n",
                         "p5en", "r7iz", "x2iedn", "u7i-12tb"],
            None: ["mac1", "mac2", "mac2-m2pro", "q7g", "m", "", "m8g_large", "u-6tb1"],
        }
        for arch, families in table.items():
            for family in families:
                with self.subTest(family):
                    self.assertEqual(aws.instance_arch(family + ".xlarge"), arch)
        self.assertEqual(aws.instance_arch("m8g.metal-24xl"), aws.ARM64)
        self.assertEqual(aws.instance_arch("m8g"), aws.ARM64)  # a family alone reads the same


class FakeImds:
    """An IMDSv2 opener: a session token from PUT, then role credentials that expire at `expires`."""

    def __init__(self):
        self.requests = []
        self.expires = "2027-01-15T08:00:00Z"
        self.serial = 0

    def __call__(self, request, timeout=None):
        self.requests.append((request.get_method(), urllib.parse.urlsplit(request.full_url).path))
        if request.get_method() == "PUT":
            assert request.get_header("X-aws-ec2-metadata-token-ttl-seconds")
            return io.BytesIO(b"session-1")
        if request.get_header("X-aws-ec2-metadata-token") != "session-1":
            raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", {}, io.BytesIO())
        if request.full_url.endswith("/security-credentials/"):
            return io.BytesIO(b"ci-controller\n")
        self.serial += 1
        return io.BytesIO(json.dumps({"Code": "Success", "AccessKeyId": f"ASIAEXAMPLE{self.serial}",
                                      "SecretAccessKey": "secret", "Token": "session-token",
                                      "Expiration": self.expires}).encode())


class ImdsCredentialTests(unittest.TestCase):
    def test_role_credentials_are_cached_and_fetched_again_before_they_expire(self):
        imds = FakeImds()
        now = [aws.parse_time("2027-01-15T07:00:00Z")]
        credentials = aws.ImdsCredentials(aws.Imds(opener=imds, now=lambda: now[0]), now=lambda: now[0])
        first = credentials.get()
        self.assertEqual((first.access_key, first.token), ("ASIAEXAMPLE1", "session-token"))
        self.assertEqual(imds.requests[:3], [("PUT", "/latest/api/token"),
                                             ("GET", "/latest/meta-data/iam/security-credentials/"),
                                             ("GET", "/latest/meta-data/iam/security-credentials/ci-controller")])
        now[0] += 3299  # 301 s before expiry: still the cached ones
        self.assertIs(credentials.get(), first)
        now[0] += 2  # within refresh_before_s of expiry
        imds.expires = "2027-01-15T14:00:00Z"
        self.assertEqual(credentials.get().access_key, "ASIAEXAMPLE2")
        self.assertEqual(sum(method == "PUT" for method, _ in imds.requests), 1)  # one IMDSv2 session

    def test_no_role_fails_by_name(self):
        imds = FakeImds()
        imds_client = aws.Imds(opener=imds)
        imds_client.get = lambda path: ""
        with self.assertRaises(aws.AwsError) as caught:
            aws.ImdsCredentials(imds_client).get()
        self.assertEqual(caught.exception.code, "credentials")


if __name__ == "__main__":
    unittest.main()
