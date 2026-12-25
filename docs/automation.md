# Rules, timers and charts in detail

[← Back to the README](../README.md)

- [When a rule is evaluated](#when-a-rule-is-evaluated)
- [Who wins](#who-wins)
- [Times that overlap](#times-that-overlap)
- [Rules with several steps](#rules-with-several-steps)
- [When a device or a web source does not answer](#when-a-device-or-a-web-source-does-not-answer)
- [Lamps](#lamps)
- [Hidden and locked devices](#hidden-and-locked-devices)
- [Charts](#charts)

## When a rule is evaluated

<img src="images/rule-editor.png" width="600" alt="The editor of a rule: condition, action, pause between runs and priority">

The app reads the devices at regular intervals, every 3 minutes by default. The interval is set under **Settings → Polling**, and for a single device or hub on the **Devices** page. The shortest is 30 seconds. All rules are evaluated after every reading, and those with a time window also once a minute.

- Conditions are joined from top to bottom: "A OR B AND C" means "(A OR B) AND C".
- A time window across midnight belongs to the day on which it starts.
- A rule can have up to 20 conditions and 20 steps.
- **Pause between runs** is the time a rule waits after it has switched something, before it acts again.

## Who wins

When several things want a device to be in different states:

1. **Dependencies** ("while the heating is off, the pump must be off") overrule all rules, whatever their priority.
2. Then the rule with the **higher priority** decides, and with the same priority **ON wins over OFF**. A rule that pauses between two runs, or whose steps are still running, keeps its say, so two rules never take turns at the switch.
3. The **newest command** wins over a timer that is late: a timer that is still retrying gives up when somebody, a rule or another timer has switched the device since.

A plain "on" or "off", by hand, by a timer or by a rule, is meant for good. It also ends whatever was only on or off for some minutes at that moment.

## Times that overlap

Both rules and timers know "on for N minutes". When several of these times overlap, the later end counts. When "on for" and "off for" overlap, the device is in the end where it was before the first of them.

| What happens | Result |
|---|---|
| 10:00 on for 30 minutes, 10:10 on for 60 minutes | off at 11:10 |
| 10:00 on for 60 minutes, 10:20 somebody switches it off, 10:30 on again | stays on |
| The lamp is off. 10:00 on for 60 minutes, 10:30 off for 60 minutes | off from 10:30, and stays off |
| The lamp is on. 10:00 off for 60 minutes, 10:30 on for 60 minutes | on from 10:30, and stays on |
| The lamp is on for good, and a **rule** says "on for 20 minutes" | the rule leaves it alone, it stays on |
| The lamp is on for good, and a **timer** says "on for 45 minutes" | off after 45 minutes |

For a rule, the time starts again for as long as its conditions are met. A fan that runs "for 20 minutes" while the bathroom is damp goes off 20 minutes after it was damp for the last time. If the rule has a pause that is longer than its time, the device goes back on time: "on for 5 minutes, pause 60" means five minutes of every hour.

The end of such a time is nobody's wish. The device stays as it is when a rule wants that, or when a dependency does not allow the change yet. A rule that is not true any more still has its time, but only against rules with a lower priority.

**Toggle** acts once, at the moment the conditions become true.

## Rules with several steps

Steps run from top to bottom, and a **Wait** step pauses the rule. "On, wait 10 minutes, off" is much the same as "on for 10 minutes".

The remaining steps are only kept in the memory of the app, so after a restart they are not carried out. What the rule was going to switch back is switched back all the same: it is stored as a timer before the first of the two commands is sent.

## When a device or a web source does not answer

- **A condition** whose device is offline is left out, and the other conditions decide. The same goes for a web source that has not answered for 15 minutes longer than its cache time. A rule without any condition left does nothing.
- **A timer** tries again after 30 seconds, after 1 and 2 minutes, and then every 5 minutes, for about an hour. The automatic return of "on for N minutes" is tried for about a day, because a heater must not stay on just because the Wi-Fi was down at the wrong moment. Both times can be changed under **Settings → Reliability of timers**.
- **A device** counts as offline after three failed readings in a row (**Settings → Polling**). Its tile then says when it was seen last.

## Lamps

- Setting the brightness, colour, white or effect of a lamp also switches it on. After "on for N minutes" of the same lamp in the same rule, it only changes the lamp while it is on and never switches it on.
- When two rules set the brightness (or the colour) of the same lamp, the one with the higher priority does it, and with the same priority the older one.

## Hidden and locked devices

- **Hide** a device on the **Devices** page and it has no tile and is not offered for selection any more. Groups, widgets, rules and timers that already use it go on working.
- **Guests can control** is switched on for every device. Untick it, and only the administrator can switch the device. That also locks the groups it belongs to.

## Charts

Create a widget of the type **Chart (history)** on the **Widgets** page, or press the chart button of an HTTP widget. It takes up to six series:

- **Device:** temperature, humidity, power, or the share of time it was switched on, from the regular readings.
- **HTTP widget:** the numeric value of every refresh, stored at most once a minute. The server does that also when nobody has the page open. Its history starts with the first refresh. If you do not need it, untick *Record values for charts* in the widget.

A chart shows 6, 24 or 48 hours, 7 or 30 days, or a year, and the arrows go back in time. The points are averages over 1 minute for the last 6 hours, 5 minutes for a day, 30 minutes for a week and a day for a year. From a week on, the pale band shows the lowest and highest value of every point, so a cold night is never averaged away.

Readings of devices are kept for 30 days and values of HTTP widgets for 365. For a chart of a sensor over a whole year, raise the first number under **Settings → Data retention**; 0 keeps everything.
