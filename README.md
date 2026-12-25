<div align="center">

# Tapo Smart Home

**All your TP-Link Tapo and Kasa devices on one page, with rules, timers and charts.**<br>
It runs at home, on a Raspberry Pi or any computer that stays on, and talks to the devices directly.

![Python 3.11 or newer](https://img.shields.io/badge/python-3.11%2B-3776ab)
![Database: SQLite or MariaDB](https://img.shields.io/badge/database-SQLite%20%7C%20MariaDB-003545)
![Interface in English and Czech](https://img.shields.io/badge/interface-English%20%7C%20%C4%8Ce%C5%A1tina-2563eb)
[![License: MIT](https://img.shields.io/badge/license-MIT-10b981)](LICENSE)

[Get started](#get-started) · [Rules and timers in detail](docs/automation.md) · [Running it on a server](docs/deployment.md) · [Development](docs/development.md)

<p><img src="docs/images/dashboard.png" width="900" alt="The dashboard on a computer and on a phone: temperatures of the rooms, a chart of the last 24 hours, lights and plugs"></p>

</div>

- **One page for everything.** Devices, groups, sensors, charts and values from the web are tiles that you arrange as you like. Phones and tablets show the same tiles in rows.
- **Rules.** "When the bathroom is damper than 65 %, run the fan for 20 minutes." They can read sensors, switches, power meters and any web API.
- **Timers.** Once, every weekday or every few hours, "on for 45 minutes", or at random times while you are away.
- **Charts.** Temperature, humidity, power and switching, from the last 6 hours to a whole year.
- **Made to share.** Everybody at home opens the page and uses it, without an app or an account. Rules, timers and settings need the administrator password.
- **Installed in minutes.** Python is all it needs. The data is kept in one file, or on your MariaDB server if you prefer that.

The pictures on this page show an invented demo home.

## Rules

Say when, and what should happen. This rule keeps the frost out of a greenhouse, and the chart shows the night when it was needed:

![The rule "Greenhouse colder than 4 °C: turn the frost heater on for 30 minutes", and a chart of the temperatures and of the heater during the last 24 hours](docs/images/greenhouse.png)

Outside (blue) it went down to −3.5 °C. Each time the greenhouse (green) fell below 4 °C, the heater (orange) ran for 30 minutes: ten times that night, and inside it never got colder than 3.8 °C.

More rules of the same home:

![Five rules: radiator off while the window is open, frost protection, a fan that dries the bathroom, hot water while electricity is cheap, and bedtime](docs/images/rules.png)

- **When:** temperature, humidity, power, battery, motion, a door or window, a water leak, the state of another device, or a number from a web API. Join the conditions with AND and OR, and limit them to certain hours and days.
- **What:** on, off or toggle, for good or for some minutes; brightness, colour, white and light effects; and waiting before the next step.
- **When rules disagree,** the higher priority wins. A *dependency* such as "the pump never runs without the heating" stands above all rules.

How rules, timers and switching by hand get along is described in [Rules, timers and charts in detail](docs/automation.md).

## Timers

![The list of timers: a fan that goes off by itself, a TV with a timer, lamps in vacation mode, hot water every night, a router that restarts on Sundays and lights on weekday mornings](docs/images/timers.png)

- **"On for 45 minutes" really ends.** The switch-off is stored in the database and also happens when the app was restarted in between. If the device cannot be reached at that moment, the app keeps trying for up to a day.
- **Vacation mode** switches lamps on and off at random times in the evening, so that the house looks lived in.
- **Skip the next run** of a repeating timer without deleting it, or look up in its log what it did.

## Charts and values from the web

![The outdoor temperature of a whole year with the range of every day](docs/images/chart-year.png)

Every sensor, power meter and switch can be drawn, up to six lines in a chart. Over a year the line is the average of each day and the pale band its lowest and highest value.

A number from the web can be a tile, a line in a chart and a condition of a rule. Two sources to start with, both without an account:

| What | URL | JSON path |
|---|---|---|
| Outdoor temperature (here Berlin, put in your own coordinates) | `https://api.open-meteo.com/v1/forecast?latitude=52.52&longitude=13.41&current=temperature_2m` | `current.temperature_2m` |
| Price of electricity in Germany in this hour, €/MWh | `https://api.awattar.de/v1/marketdata` | `data[0].marketprice` |

## For everybody at home

![Three phones: the dashboard, the colours of the living room lights, and devices with their timers](docs/images/phone.png)

This is what the family sees, without signing in: the dashboard, where they can switch, dim and set a timer on a card. Everything else needs the administrator password. A device that has to stay on, such as the fridge or the router, can be locked for guests.

## More pictures

<table>
  <tr>
    <td width="50%"><img src="docs/images/gallery-light.png" alt="The dashboard with the light theme"><br>The dashboard with the light theme</td>
    <td width="50%"><img src="docs/images/gallery-arrange.png" alt="Tiles with handles for moving and resizing"><br>Arranging the tiles</td>
  </tr>
  <tr>
    <td><img src="docs/images/gallery-rule.png" alt="The editor of a rule with its condition and its action"><br>Editing a rule</td>
    <td><img src="docs/images/gallery-vacation.png" alt="The form of a timer in vacation mode"><br>A timer for the vacation</td>
  </tr>
  <tr>
    <td><img src="docs/images/gallery-chart.png" alt="The editor of a chart with a live preview"><br>Editing a chart, with a live preview</td>
    <td><img src="docs/images/gallery-groups.png" alt="Six groups of devices, each with one button"><br>Groups: one button for many devices</td>
  </tr>
  <tr>
    <td><img src="docs/images/gallery-logs.png" alt="The log with filters by level, source and text"><br>The log: what was switched, when and why</td>
    <td><img src="docs/images/gallery-settings.png" alt="The settings: language, administrator password and Tapo account"><br>Settings</td>
  </tr>
</table>

## Get started

### What you need

- **A computer that is always on** and in the same network as the devices. The commands below are for Linux and macOS, and it also runs on [Windows](docs/deployment.md#windows).
- **Python 3.11** or newer. There is no database to install.
- **Your devices, set up in the Tapo or Kasa app,** and the e-mail address and password of that account. The devices themselves ask for them; the app never contacts the servers of TP-Link.

It controls plugs, power strips, wall switches, dimmers, bulbs, light strips and fans, and reads the sensors of a hub: temperature and humidity, motion, doors and windows, water leaks. The models are those that [python-kasa supports](https://github.com/python-kasa/python-kasa/blob/master/SUPPORTED.md), except for cameras, doorbells and vacuum cleaners.

### Install

```bash
git clone https://github.com/JeyC0b/tapo-smart-home.git
cd tapo-smart-home
python3 install.py
```

This puts the packages into the folder `.venv` and asks which database to use. The app does the same with both:

| | SQLite (recommended) | MariaDB |
|---|---|---|
| You have to install | nothing | a server, version 10.6 or newer (MySQL does not work) |
| The data is | in one file, `data/tapo.db` | on that server |
| Right for you if | you just want to use the app | you run such a server already and want the data there |

Now start the app:

```bash
.venv/bin/python -m tapo serve
```

It runs on <http://localhost:3000>, and for the other devices in your network on port 3000 of this computer.

### First steps in the browser

1. Choose an **administrator password**. Until then, everybody in your network can change everything.
2. In **Settings**, enter the e-mail address and password of your Tapo account.
3. In **Devices**, press **Scan network** and add what it finds. A hub brings its sensors and switches along.
4. Give the devices names and rooms, and arrange the tiles on the **Overview** page.

<img src="docs/images/scan.png" width="600" alt="The network scan has found a hub, a plug and a bulb, each with a button to add it">

### Keep it running

Stop the app in the terminal with Ctrl+C, and let Linux start it together with the computer:

```bash
.venv/bin/python -m tapo service | sudo tee /etc/systemd/system/tapo.service
sudo systemctl enable --now tapo
```

Update to a new version:

```bash
git pull
python3 install.py
sudo systemctl restart tapo
```

Copy the SQLite database to `data/backups`, also while the app is running:

```bash
.venv/bin/python -m tapo backup
```

[Running it on a server](docs/deployment.md) has more on this, and on Windows, MariaDB and HTTPS.

## Good to know

- **A rule reacts at the next reading.** The app asks the devices for their state, every 3 minutes unless you change it and every 30 seconds at best. That is right for heating, fans and dehumidifiers, but too slow for a light that should come on as you walk in.
- **Timers follow the clock of the server.** Set its time zone (`timedatectl set-timezone Europe/Berlin`). A MariaDB server has to use the same one, and normally does.
- **Run the app only once per database.** Two of them would read and switch every device twice.
- **A new device refuses to connect?** In the Tapo app, try to turn on *Third-Party Compatibility* in *Tapo Lab*, as python-kasa recommends.
- **Keep it at home.** Everybody who can open the page sees the dashboard and can use the devices that you have not locked. From outside, use a VPN. The login of your Tapo account is stored in the database in readable form, because the devices ask for it, so keep the database and its backups to yourself.

## Documentation

- **Rules, timers and charts:** [docs/automation.md](docs/automation.md) explains who wins when several things want different states, what becomes of times that overlap, and what happens when a device does not answer.
- **Running it on a server:** [docs/deployment.md](docs/deployment.md) covers starting with the computer, backups, SQLite and MariaDB, HTTPS, updates that go back by themselves when the new version does not start, and the upgrade from version 1.x.
- **Development:** [docs/development.md](docs/development.md) shows how the app is built, how to try it safely, and how to run the tests.

## License

[MIT](LICENSE). Built on [python-kasa](https://github.com/python-kasa/python-kasa), [FastAPI](https://fastapi.tiangolo.com/), [Alpine.js](https://alpinejs.dev/) and [Tailwind CSS](https://tailwindcss.com/).
Tapo and Kasa are trademarks of TP-Link, which has nothing to do with this project.
