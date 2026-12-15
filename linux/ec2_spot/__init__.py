"""The EC2 spot capacity provider plugin (provider.py). config.json names it as `"module": "ec2_spot"`; a deployment
that overrides a hook names its own module instead, whose create(context) returns its Ec2SpotFleet subclass."""

from ec2_spot.provider import Ec2SpotFleet, Instance, create  # noqa: F401 - the plugin's public names
