# Heat pump control

Cost-optimised control of a Panasonic Aquarea heat pump via HeishaMon (MQTT), using
ESP32 one-wire sensors on the tank and radiator lines.

A [uv workspace](https://docs.astral.sh/uv/concepts/projects/workspaces/): one lockfile,
one module per directory.

| Module | Purpose |
| --- | --- |
| [`hpadvisor/`](hpadvisor/) | Heat pump control: switches the heat pump on in cheap hours to charge the tank, off in between, via HeishaMon (dry-run by default) |
| [`outdoor/`](outdoor/) | Outdoor temperature from three nearby temperatur.nu stations, best two of three, published on MQTT |
| [`spotprice/`](spotprice/) | Day-ahead spot prices from Nord Pool and elprisetjustnu.se, plus grid tariff, tax and VAT, published on MQTT (`spotprice-mqtt`) |

```sh
uv sync --all-packages                  # add --all-extras for plotting
uv run spotprice
uv run ruff format . && uv run ruff check . && uv run mypy */src */tests && uv run pytest
```

Deployment on the Raspberry Pi (Docker, one container per app): see [`deploy/`](deploy/README.md).

Add a module: `uv init --package <name>` in the root, then add it to `members` in `pyproject.toml`,
and to `Dockerfile` and `deploy/compose.yml`.
