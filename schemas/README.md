# Runtime file schemas

JSON Schemas (draft 2020-12) for the files the runtime writes, so a reader outside this package (a dashboard, a report, an alert) can rely on their shape. `<root>` is the `names.root` directory of `config.json`, by default `/home/<user>/ci-server`.

| Schema                       | File                                                                                                                                                                                                                | Written by                                                          |
| ---------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------- |
| `status.v1.schema.json`      | The scheduler's `/status.json`, served on its listener to callers on the machine. Queues, the router's last hour, admission, fcd, the class registry, providers, the last finished jobs and the host caches' units. | `linux/scheduler.py`, `Scheduler.status`                            |
| `timelines.v1.schema.json`   | `<root>/sched/timelines.jsonl`: one JSON object per line, one line per finished job the scheduler served, with its marks (`t`), spans, fcd phases, how its VM ended and the resources it used.                      | `linux/scheduler.py`, `Scheduler.record`                            |
| `guard-state.v1.schema.json` | `<root>/guard/state.json`: the route guard's live view, rewritten every tick. Whether the routes should be on, why not, full classes, the routes as read back and any maintenance hold.                             | `linux/route_guard.py`, `Guard.write_state`                         |
| `guard-flips.v1.schema.json` | `<root>/guard/flips.jsonl`: one JSON object per line, appended for every route flip (`on`, `off`) and every maintenance hold event (`maintenance_hold`, `maintenance_hold_expired`, `maintenance_hold_released`).   | `linux/route_guard.py`, `Guard.record_flip` and `Guard.record_hold` |

Maps keyed by a class name take any class `config.json` configures; no class name is fixed.

## Versioning

`status.json`, each `timelines.jsonl` row and `state.json` carry `v`, which is `1` for every schema here. `flips.jsonl` rows carry no `v`; they follow the same rule through the schema's file name.

- Adding an optional field keeps v1. Objects stay open, so a reader built against v1 accepts a document with fields it does not know.
- Removing a field, changing its type, or making a field required is v2: the writer writes `v: 2` and a new schema file (`status.v2.schema.json`) is added next to the v1 one.

A field is required only when every writer always emits it and the readers depend on it. Many fields the writers always emit today are optional in v1, so a reader checks for them before use.

## Validating a file

With the package's own validator (stdlib only), from the package folder:

```sh
python3 linux/json_schema.py schemas/status.v1.schema.json status.json
python3 linux/json_schema.py schemas/timelines.v1.schema.json /home/<user>/ci-server/sched/timelines.jsonl
```

A `.jsonl` file is checked line by line. Each error names the field (`queue.small.queued must be integer, ...`), and the exit status is 1 when any line is invalid. `linux/runtime_schemas_test.py` checks that the documents the package's own writers produce validate.
