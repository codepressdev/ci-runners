"""The CI scheduler's class registry: the runner classes it serves, their labels, and who provides them.

`config.json` may carry `classes: [{name, labels, provider, placement_class, ...}]`. Without it the
registry is the four local Linux classes (default_classes), labelled with the deployment's label prefix
(ci_names.py: `<label_prefix>-<class>`). An entry for one of those names, or for a config-only local class in
OPTIONAL_LOCAL_CLASSES (`medium-lite`, `medium-4c`), inherits that class's values for whatever it leaves out; a new class names
its labels, and a new local class every admission figure. Stdlib only, so the scheduler, its status page and any
report reads classes from here.

Fields:
- `labels`: the exact label set a job asks for and a runner of this class is registered with.
- `provider`: the capacity provider that runs its VMs: `local`, the fcd pool (capacity.py), or the provider a plugin
  in config.json's `providers.plugins` names (providers.py). A class of a plugin provider has no fcd size, host memory
  or warm runners: its admission figures default to 0, and it may not use the local label prefix.
- `placement_class`: the /place class whose answer routes this class's jobs. The /place classes are
  the ones that are their own placement class; `fast` is routed with `small` (its own counts are not
  added to small's). None: /place never answers for it.
- `size`: the provider's VM size it is created as (`fast` VMs are small fcd VMs).
- `vcpus`: the size's vCPU count, for reports comparing it with hosted runners. It is the default: fcd may serve a size
  at another shape (FCD_CLASS_SHAPES), and the scheduler's status.json reports the shape fcd says (Registry.dump's `vcpus`).
- `charge_gib`, `peak_default_gib`, `scratch_default_gib`, `warm`: the defaults of the scheduler's
  per-class settings of the same names (scheduler.Config); `scheduler.<setting>` still overrides them.
- `spill`: a local class placed as itself may name a class of a plugin provider its /place jobs can spill to.
- `tools_label`: an extra label a job may add to the class's labels to ask for a runner that reports LINUX_TOOLS
  (a plugin provider's class only). Unset: the class has no such runners.
"""

import dataclasses
import json
import math
import os
from pathlib import Path
import re

import ci_names
import ci_runtime_config

LOCAL = "local"  # the built-in provider: the fcd pool
PROVIDERS = frozenset({LOCAL})  # the providers this build drives without a plugin
LAST_GOOD = "classes.last-good.json"  # under <root>/sched: the registry the scheduler last started with
SETTINGS = ("charge_gib", "peak_default_gib", "scratch_default_gib", "warm")
NAME = re.compile(r"[a-z0-9][a-z0-9-]*")


def linux_labels(kind, label_prefix=ci_names.DEFAULT.label_prefix):
    """The label set of a local Linux class: the route guard's route values and the default classes use it."""
    return ["self-hosted", "Linux", "X64", f"{label_prefix}-{kind}"]


RESERVED_LABELS = frozenset({"macbook-vm", "macbook-ci-pool"})  # the Mac pool's own labels (mac/)
# The tools a runner must report for a job that adds its class's tools_label.
LINUX_TOOLS = frozenset({"docker", "jq"})


@dataclasses.dataclass(frozen=True)
class RunnerClass:
    name: str
    labels: tuple
    provider: str
    placement_class: str | None
    size: str
    vcpus: int | None
    charge_gib: float
    peak_default_gib: float
    scratch_default_gib: float
    warm: int | None = None
    spill: str | None = None
    tools_label: str | None = None

    def dump(self):
        values = {**dataclasses.asdict(self), "labels": list(self.labels)}
        for optional in ("spill", "tools_label"):
            if values[optional] is None:
                del values[optional]
        return values


def default_classes(label_prefix=ci_names.DEFAULT.label_prefix):
    """The four local Linux classes, values as scheduler.Config always had them. The fast lane is a label, not a
    size: small fcd VMs registered with only the fast label, so a small job can never take one."""
    return (
        RunnerClass("small", tuple(linux_labels("small", label_prefix)), LOCAL, "small", "small", 2, 2, 8.0, 3.0, 4),
        RunnerClass("medium", tuple(linux_labels("medium", label_prefix)), LOCAL, "medium", "medium", 4, 4, 12.0, 5.0, 2),
        RunnerClass("large", tuple(linux_labels("large", label_prefix)), LOCAL, "large", "large", 8, 8, 20.0, 8.0, 1),
        RunnerClass("fast", tuple(linux_labels("fast", label_prefix)), LOCAL, "small", "small", 2, 2, 2.0, 1.0, 2),
    )


def optional_local_classes(label_prefix=ci_names.DEFAULT.label_prefix):
    """Local classes that are config-only: a config without `classes` never serves them, and naming one
    (`{"name": "medium-lite"}`) brings these values. medium-lite is a 4 vCPU / 8 GiB fcd VM for medium jobs that use
    about a third of a medium VM. It is placed with medium (/place's `route_medium` answers for it, as small's does
    for fast), and its admission figures are small's, the other 8 GiB guest, with medium's scratch expectation lowered
    to small's. medium-4c is a 4 vCPU / 16 GiB fcd VM for medium jobs that need medium's memory but not its cores:
    placed with medium too, with medium's admission figures (the same 16 GiB guest). No snapshot is built for either, so
    they cold boot and keep no warm runners."""
    return (
        RunnerClass("medium-lite", tuple(linux_labels("medium-lite", label_prefix)), LOCAL, "medium", "medium-lite",
                    4, 2, 8.0, 3.0, 0),
        RunnerClass("medium-4c", tuple(linux_labels("medium-4c", label_prefix)), LOCAL, "medium", "medium-4c",
                    4, 4, 12.0, 5.0, 0),
    )


DEFAULT_CLASSES = default_classes()
OPTIONAL_LOCAL_CLASSES = optional_local_classes()
FIELDS = tuple(field.name for field in dataclasses.fields(RunnerClass))


class Registry:
    """The configured classes, in order (the order breaks admission ties, as CLASSES always did)."""

    def __init__(self, classes, label_prefix=ci_names.DEFAULT.label_prefix):
        self.classes = tuple(classes)
        self.label_prefix = label_prefix
        self.by_name = {spec.name: spec for spec in self.classes}
        self.names = tuple(self.by_name)
        self.placement_classes = tuple(
            spec.name for spec in self.classes if spec.placement_class == spec.name
        )

    def __eq__(self, other):
        return isinstance(other, Registry) and self.classes == other.classes and self.label_prefix == other.label_prefix

    def __repr__(self):
        return f"Registry({list(self.names)})"

    def labels(self, kind):
        return list(self.by_name[kind].labels)

    def class_of(self, requested):
        """The class whose labels equal `requested` (case-insensitive, any order), or None."""
        wanted = {str(value).lower() for value in requested or []}
        for spec in self.classes:
            tools = (spec.tools_label or "").lower()
            if tools and tools in wanted:
                return spec.name if wanted - {tools} == {v.lower() for v in spec.labels} else None
        return next(
            (spec.name for spec in self.classes if wanted == {v.lower() for v in spec.labels}), None
        )

    def size_of(self, kind):
        spec = self.by_name.get(kind)
        return spec.size if spec else kind

    def built_in_size_of(self, kind):
        """The size a class has when config.json names no size for it (`fast`: small), or its configured size for a class
        the registry does not know. The scheduler creates a class at this size while fcd does not serve the configured one."""
        base = _DEFAULTS_BY_NAME.get(kind)
        return base.size if base else self.size_of(kind)

    def placement_of(self, kind):
        spec = self.by_name.get(kind)
        return spec.placement_class if spec else None

    def provider_of(self, kind):
        return self.by_name[kind].provider

    def tools_label_of(self, kind):
        """The class's tools label (a job adding it needs a runner reporting LINUX_TOOLS), or None."""
        spec = self.by_name.get(kind)
        return spec.tools_label if spec else None

    def providers(self):
        """The provider names the classes use, in class order, once each."""
        return tuple(dict.fromkeys(spec.provider for spec in self.classes))

    def spills(self):
        return {spec.name: spec.spill for spec in self.classes if spec.spill is not None}

    def of_provider(self, provider):
        return tuple(spec.name for spec in self.classes if spec.provider == provider)

    def defaults(self, setting):
        """class -> the registry's default for one of SETTINGS (warm: only the classes that set one)."""
        return {spec.name: getattr(spec, setting) for spec in self.classes if getattr(spec, setting) is not None}

    def vcpus(self):
        return {spec.name: spec.vcpus for spec in self.classes if spec.vcpus is not None}

    def dump(self, vcpus=None):
        """The registry as config's `classes` value. `vcpus` (class -> count) replaces a class's registry figure with
        the one actually served, as fcd's health reports it; a class it does not name keeps the registry's."""
        vcpus = vcpus or {}
        return [{**spec.dump(), **({"vcpus": vcpus[spec.name]} if spec.name in vcpus else {})} for spec in self.classes]


DEFAULT = Registry(DEFAULT_CLASSES)
_DEFAULTS_BY_NAME = {spec.name: spec for spec in (*DEFAULT_CLASSES, *OPTIONAL_LOCAL_CLASSES)}


def _bases(label_prefix):
    return {spec.name: spec for spec in (*default_classes(label_prefix), *optional_local_classes(label_prefix))}


def _number(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def parse(raw, providers=PROVIDERS, label_prefix=ci_names.DEFAULT.label_prefix):
    """A Registry from config's `classes` value (None or absent: the default classes with `label_prefix`). Raises
    ValueError naming the entry and the problem: an unknown field or provider, a missing figure, a duplicate name,
    two classes with the same label set, or a placement class that is not itself placed. `providers`: the provider
    names allowed besides `local` (config.json's plugins)."""
    providers = frozenset(providers) | PROVIDERS
    bases = _bases(label_prefix)
    if raw is None:
        return Registry(default_classes(label_prefix), label_prefix)
    if not isinstance(raw, list) or not raw:
        raise ValueError("classes must be a nonempty list of class objects")
    specs, names, label_sets = [], set(), {}
    for index, entry in enumerate(raw):
        where = f"classes[{index}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{where} must be an object")
        name = entry.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
            raise ValueError(f"{where}.name must be lowercase letters, digits and dashes")
        where = f"classes[{index}] ({name})"
        if name in names:
            raise ValueError(f"{where}: duplicate class name")
        if entry.keys() - set(FIELDS):
            raise ValueError(f"{where}: unknown fields {sorted(entry.keys() - set(FIELDS))}")
        base = bases.get(name)
        if base is not None:
            values = {"spill": None, "tools_label": None, **base.dump(), **entry}
        else:
            values = {"provider": LOCAL, "placement_class": None, "size": name, "vcpus": None, "warm": None,
                      "spill": None, "tools_label": None, **entry}
            if values["provider"] != LOCAL:  # served by its plugin's hosts: no fcd size, host memory or warm runners
                values = {"charge_gib": 0, "peak_default_gib": 0.0, "scratch_default_gib": 0.0, **values}
        missing = [field for field in FIELDS if field not in values]
        if missing:
            raise ValueError(f"{where}: missing {missing}")
        labels = values["labels"]
        if (not isinstance(labels, list) and not isinstance(labels, tuple)) or not labels or any(
            not isinstance(label, str) or not label.strip() for label in labels
        ):
            raise ValueError(f"{where}.labels must be a nonempty list of label strings")
        if not isinstance(values["provider"], str):
            raise ValueError(f"{where}.provider must be a provider name")
        if values["provider"] not in providers:
            raise ValueError(f"{where}: unknown provider {values['provider']!r} (known: {sorted(providers)})")
        key = frozenset(label.lower() for label in labels)
        if values["provider"] != LOCAL and any(
            label.startswith(f"{label_prefix}-".lower()) or label in RESERVED_LABELS for label in key
        ):
            raise ValueError(f"{where}: a class of a plugin provider may not use {label_prefix}-* or the Mac pool's labels")
        tools = values["tools_label"]
        if tools is not None and (not isinstance(tools, str) or not tools.strip() or values["provider"] == LOCAL
                                  or tools.lower() in key):
            raise ValueError(f"{where}.tools_label must be one more label, on a class of a plugin provider")
        if key in label_sets:
            raise ValueError(f"{where}: same label set as class {label_sets[key]!r}")
        if not isinstance(values["size"], str) or not values["size"]:
            raise ValueError(f"{where}.size must be a nonempty string")
        if values["placement_class"] is not None and not isinstance(values["placement_class"], str):
            raise ValueError(f"{where}.placement_class must be a class name or null")
        for field in ("charge_gib", "peak_default_gib", "scratch_default_gib"):
            if not _number(values[field]):
                raise ValueError(f"{where}.{field} must be a finite nonnegative number")
        for field in ("vcpus", "warm"):
            if values[field] is not None and (type(values[field]) is not int or values[field] < 0):
                raise ValueError(f"{where}.{field} must be a nonnegative integer or null")
        names.add(name)
        label_sets[key] = name
        specs.append(RunnerClass(**{**values, "labels": tuple(labels)}))
    tools_labels = [spec.tools_label.lower() for spec in specs if spec.tools_label]
    if len(set(tools_labels)) != len(tools_labels) or set(tools_labels) & {l.lower() for s in specs for l in s.labels}:
        raise ValueError("a tools_label must be unique and no class's own label")
    registry = Registry(specs, label_prefix)
    for spec in specs:
        if spec.placement_class is not None and spec.placement_class not in registry.placement_classes:
            raise ValueError(
                f"class {spec.name!r}: placement_class {spec.placement_class!r} is not a class placed as itself"
            )
        if spec.spill is not None and (
            not isinstance(spec.spill, str) or spec.provider != LOCAL or spec.placement_class != spec.name
            or spec.spill not in registry.by_name or registry.provider_of(spec.spill) == LOCAL
        ):
            raise ValueError(f"class {spec.name!r}: spill needs a local class placed as itself and a class of a plugin provider")
    return registry


def from_config(raw):
    """The registry of a parsed config.json (a dict): its `classes`, labelled with its names' label prefix, with the
    providers its plugins name."""
    raw = raw or {}
    try:
        label_prefix = ci_names.from_config(raw).label_prefix
    except ci_names.NamesError as error:
        raise ValueError(str(error)) from None
    return parse(raw.get("classes"), ci_runtime_config.plugin_providers(raw), label_prefix)


def read_last_good(path, providers=PROVIDERS):
    """The registry saved by write_last_good, or None when there is none or it no longer parses (with `providers`)."""
    try:
        saved = json.loads(Path(path).read_text())
        if isinstance(saved, list):  # written before the label prefix was saved: the default prefix
            saved = {"label_prefix": ci_names.DEFAULT.label_prefix, "classes": saved}
        return parse(saved["classes"], providers, saved["label_prefix"])
    except (OSError, ValueError, TypeError, KeyError):
        return None


def write_last_good(path, registry):
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"label_prefix": registry.label_prefix, "classes": registry.dump()}))
    os.replace(tmp, path)
