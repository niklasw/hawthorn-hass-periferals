# Deploying on the Raspberry Pi

The peripheral apps run as Docker containers on the Pi (Raspberry Pi 4B, aarch64, Raspberry Pi OS 11 bullseye),
next to Home Assistant but in their own compose project. Restarting one doesn't touch the
other.

```text
peripherals/
├── Dockerfile          one image with every app in the workspace
└── deploy/
    ├── compose.yml     one container per app, all from that image
    ├── config/         the live config of each app (in git)
    ├── .env            broker login, temperatur.nu client id (NOT in git, see .env.example)
    └── README.md       this file
```

| Container | Command | Config |
| --- | --- | --- |
| `spotprice` | `spotprice-mqtt` | `config/spotprice.toml` (area, grid tariffs) |
| `hpadvisor` | `hpadvisor` | `config/hpadvisor.toml` (`dry_run = true` until you trust it) |
| `outdoor` | `outdoor` | `config/outdoor.toml` (temperatur.nu stations); `OUTDOOR_CLI` in `.env` |

The containers use the host's network, so they reach mosquitto (a system service on the
Pi) at `localhost:1883`, just like a program started on the Pi itself. For that, mosquitto's
config needs a localhost listener next to the LAN one:

```conf
listener 1883 <the Pi's LAN IP>    # HeishaMon, ESP32s, Home Assistant
listener 1883 127.0.0.1            # programs on the Pi, incl. these containers
```

Or set `MQTT_HOST` in `.env` to the broker's address instead.

## Cheat sheet (run in `deploy/`)

```sh
docker compose ps                    # what runs, and since when
docker compose logs -f               # follow all logs (or: logs -f hpadvisor)
docker compose restart spotprice     # after editing config/*.toml: restart is enough
git pull && docker compose up -d --build   # update to the latest code
docker compose down                  # stop everything (stays stopped across reboots)
docker compose up -d                 # start again
mosquitto_sub -t 'spotprice/#' -t 'hpadvisor/#' -t 'outdoor/#' -v   # what they publish
```

The containers come back on their own after a reboot or a crash (`restart: unless-stopped`).
Logs are rotated (3 × 10 MB per container), so they can't fill the SD card.

## First-time setup

1. Docker: the Pi needs **docker-ce** with the compose plugin, not bullseye's own `docker.io`,
   which can't unpack current images. It's already installed for Home Assistant; check with
   `docker compose version`.
2. Code: `git clone https://github.com/niklasw/hawthorn-hass-periferals.git ~/peripherals`
   (public repo: no keys needed on the Pi; never commit `.env` or passwords).
3. `cp .env.example .env` and fill it in: `OUTDOOR_CLI` (your e-mail address, for
   temperatur.nu), and the broker login if mosquitto requires one.
4. `cd ~/peripherals/deploy && docker compose up -d --build`. The first build takes a few minutes
   on the Pi; rebuilds after code changes are quick.
5. Check: `docker compose ps` shows all containers up, and `mosquitto_sub -t '+/status' -t '+/+/status' -v`
   shows `online`.

## Changing things

- **Prices, tariffs, hpadvisor tuning**: edit `config/*.toml`, then
  `docker compose restart <app>`. Commit the change, so git remembers why.
- **New grid tariff** (yearly): add a `[[tariff]]` with the new `valid_from` to
  `config/spotprice.toml` ahead of time. It switches over by itself at midnight.
- **hpadvisor live**: set `dry_run = false` in `config/hpadvisor.toml` and restart it. Read the
  "Before going live" list in `../hpadvisor/README.md` first. To stop it controlling the heat
  pump: `docker compose stop hpadvisor`. The heat pump's own thermostat keeps the tank warm.
- **Code**: change, test and commit on the dev machine, push, then on the Pi
  `git pull && docker compose up -d --build`.
- **Roll back**: `git log --oneline`, `git checkout <commit>`, `docker compose up -d --build`;
  return later with `git checkout main`.
- **New app** in the workspace: add its `pyproject.toml` and `src/` lines to `../Dockerfile`
  (next to the others), and a service to `compose.yml` copied from an existing one.

## When something is wrong

- **A container keeps restarting**: run `docker compose logs --tail 50 <app>`. "Bad config" means
  a typo in `config/*.toml`. The error names the option.
- **Connection refused** in the logs: check `systemctl status mosquitto`, and that its config
  still has the `listener 1883 127.0.0.1` line (see above).
- **No prices**: spotprice caches fetched prices in the `spotprice-cache` volume. To fetch again
  from scratch: `docker compose down && docker volume rm peripherals_spotprice-cache && docker compose up -d`.
- **No outdoor temperature**: `docker compose logs --tail 20 outdoor` shows each station's value.
  "refuses us" or "blocked" means temperatur.nu blocked the client id; it retries hourly. Don't
  restart it in a loop: every start is a request.
- **Test the image without the Pi**: `podman build -t peripherals .` in the repo root also works on
  the dev machine.
