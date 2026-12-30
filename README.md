# PineTime Integration for Home Assistant

<p>
  <img src="docs/images/watch.jpg" alt="A page of buttons in HA Control on the watch" width="320">
  <img src="docs/images/watch-popup.jpg" alt="The long press popup for a light on the watch" width="320">
</p>

Two-way control of Home Assistant from a PineTime watch running InfiniTime HA, InfiniTime with
the HA Control app. Pages of buttons on the watch show live entity states, and a press on a button
calls the matching Home Assistant service. Home Assistant also reads the watch's battery, heart rate
and steps, keeps its clock right, and sends it notifications and the weather.

Everything runs locally over Bluetooth, through an adapter on the Home Assistant host or an
ESPHome Bluetooth proxy.

Needs Home Assistant 2026.9 or later. The buttons need InfiniTime HA
([rgitha/InfiniTime](https://github.com/rgitha/InfiniTime)). A watch running plain InfiniTime is
set up in a basic mode (readings, clock, notifications, weather and firmware updates), and
InfiniTime HA can be installed on it from Home Assistant in just a few clicks through OTA.

## Supported watches

| Watch and firmware | Mode | Tested |
|---|---|---|
| PineTime with InfiniTime HA ([rgitha/InfiniTime](https://github.com/rgitha/InfiniTime)) | Full: buttons, readings, status, clock, notifications, weather and firmware updates | Yes |
| PineTime with stock InfiniTime 1.16 | Basic: readings, clock, notifications, weather and firmware updates | Yes |
| PineTime with stock InfiniTime before 1.16 | Basic | No |

Firmware updates need the MCUBoot bootloader that InfiniTime 1.x ships with. Other watches and
other PineTime firmware (Wasp-OS, Mynewt) aren't supported.

## Features

On the watch, HA Control shows up to 8 pages of 4 buttons (2x2, no scrolling). It opens on the
first page. Swipe left or right for the others.

| Domain | Tap | Long press popup |
|---|---|---|
| light | Toggle | Brightness, colour or colour temperature |
| switch, input_boolean | Toggle | None |
| fan | Toggle | Speed |
| cover | Stop when moving, close when open, otherwise open | Position |
| climate | Opens the popup | Target temperature |
| scene, script | Run | None |

A button shows as pending after a press, then done, or failed if Home Assistant hasn't answered
within 5 s.

In Home Assistant, each watch is one device with:

- **Battery**, **Heart rate** and **Steps today** sensors. Heart rate has a value only while the
  watch's Heart Rate app runs or background measuring is on; otherwise it is unknown.
- **Connection status**: OK, or Unreachable when the watch isn't heard or the last exchange failed.
- **Firmware**: the installed firmware version (also on the device page) and the latest release
  of the firmware chosen in Configure > Watch firmware, with Install. See [Firmware updates](#firmware-updates).
- **Watch message** (notify entity): messages sent to it (`notify.send_message` in an automation or script) show
  on the watch as notifications. The watch keeps 100 bytes of each: the title, then the message.
- **Find watch** button: the watch vibrates and shows an alert.

With InfiniTime HA, also:

- **Charging**, **Charger**, **Alarm ringing** and **Firmware validated** binary sensors, and
  **Notifications** (On, Off or Sleep), **Alarm - next** and **Battery voltage** sensors (Battery
  voltage is off by default). The watch sends a change of these straight away while linked;
  otherwise they update with each read. From InfiniTime HA 1.16.0.8 the watch also asks Home
  Assistant to connect when one of them or the battery level changes. Firmware before InfiniTime HA
  1.16.0.6 doesn't report them, so they read unknown.

<p>
  <img src="docs/images/sensors.png" alt="The watch's button and sensors in Home Assistant" width="360">
</p>

Each new connection reads the watch's clock and sets it only when it is more than 10 s off, and
sets the watch's time zone when it differs from Home Assistant's.

When a weather entity is picked in Configure > Weather, the watch's weather app and weather watch faces show
it: the current weather and up to 5 days of forecast, sent when it changes and every hour.

Every command from the watch fires the event `pinetime_command` with `device_id`,
`entity_id`, `action`, `value` and `result` (`done`, `failed` or `unavailable`), for automations.

## Use cases

- Turn the lights, fan or heater on and off from the wrist, without a phone nearby.
- Get the doorbell, the washing machine finishing or a door left open as a notification on the
  watch.
- Show the outdoor weather on the watch face.
- Track the steps, battery and heart rate in Home Assistant's history and dashboards.
- Run an automation when a button on the watch is pressed, with the `pinetime_command` event.
- Make the watch vibrate when it can't be found.

## Examples

A notification on the watch when the doorbell rings:

```yaml
automation:
  - alias: "Doorbell on the watch"
    triggers:
      - trigger: state
        entity_id: binary_sensor.doorbell
        to: "on"
    actions:
      - action: notify.send_message
        target:
          entity_id: notify.pinetime_watch_message
        data:
          title: Door
          message: Someone is at the door
```

A reminder to charge the watch when its battery is low:

```yaml
automation:
  - alias: "Charge the watch"
    triggers:
      - trigger: numeric_state
        entity_id: sensor.pinetime_battery
        below: 15
    actions:
      - action: notify.send_message
        target:
          entity_id: notify.pinetime_watch_message
        data:
          message: Battery low, put the watch on its charger
```

Something extra when a button on the watch turns on the porch light:

```yaml
automation:
  - alias: "Porch light from the watch"
    triggers:
      - trigger: event
        event_type: pinetime_command
        event_data:
          entity_id: light.porch
          result: done
    actions:
      - action: light.turn_on
        target:
          entity_id: light.garden
```

## Connection modes

InfiniTime allows one connection at a time: while Home Assistant is connected, the phone can't be.

- **Connect on demand** (default): Home Assistant connects only when HA Control opens, a button is
  pressed, or one of the buttons' entities changes in Home Assistant, and disconnects as soon as that
  is done. It also reads the watch about once a minute while the watch is heard. A tap takes
  about 1 to 2 s through a proxy.
- **Stay connected**: Home Assistant holds the link, so states show at once and taps go straight
  through. It uses one Bluetooth connection slot all the time and the phone can't connect.

While a phone is connected the watch doesn't advertise, so Home Assistant can't reach it.

## Installation

### Marketplace or HACS (recommended)

[![Open in Marketplace](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=rgitha&repository=ha-pinetime&category=integration)

Click the button, or search for **PineTime**:
- **Home Assistant 2026.11 or later:** in **Settings → Marketplace**. Install it,
  and setup starts straight away.
- **Earlier versions:** in **HACS**. Download it and restart Home Assistant.

### Manual

Copy `custom_components/pinetime` into your Home Assistant `config/custom_components`
folder, then restart Home Assistant.

## Setup

Watches are discovered over Bluetooth and show under Discovered as "PineTime Watch" with the
last two bytes of their address: InfiniTime HA by its advertisement, plain InfiniTime by its
name (which needs active scanning on the adapter or proxy). To add one by hand, go to Settings,
Devices & services, Add integration, PineTime: pick the watch from the list, or choose Other and enter its Bluetooth address. Then choose Stay
connected or not. Home Assistant connects once to check the watch before adding it.

When a watch switches between plain InfiniTime and InfiniTime HA, its next connection notices it
and the same entry reloads with the matching entities. Nothing needs adding again.

## Configure

The watch's Configure opens a menu; each entry is one dialog, which saves and returns to the
menu (close Configure with the X when done):

<p>
  <img src="docs/images/configure.png" alt="The Configure menu" width="32%">
  <img src="docs/images/buttons.png" alt="The list of button pages" width="32%">
  <img src="docs/images/buttons-page.png" alt="Editing a page of buttons" width="32%">
</p>

- **Buttons** (shown when the watch runs InfiniTime HA): pages of up to 4 entities, each page
  with a name (up to 18 letters), shown as buttons in the order picked. Drag pages to change their
  order; the watch opens on the first. With no pages, HA Control on the watch shows "No buttons
  yet" (InfiniTime HA 1.16.0.8 and later). Pages stay saved while the watch runs stock InfiniTime.
- **Weather**: the weather entity for the watch.
- **Connection**: Stay connected or not.
- **Watch firmware**: what is on the watch now, where updates come from (starting on what the watch
  runs), and a file to install.
  See [Firmware updates](#firmware-updates).

Saving sends the changes to the watch within a few seconds, once Home Assistant hears it; the watch
stores its pages in flash, so they show straight after a reboot.

## How data updates

- **Reads**: while the watch is heard, Home Assistant reads it about once a minute: battery, heart
  rate, steps, firmware version and, with InfiniTime HA, its status. Only one watch is read at a
  time. A read that fails is tried again after 2 minutes, then 3, then every 5 minutes, and it is
  back to once a minute as soon as one gets through.
- **Status changes**: InfiniTime HA marks its advertisement when the battery level, charging, the
  alarm or the notification mode changes, and Home Assistant reads it straight away. While linked
  the watch sends these changes itself.
- **Buttons**: a change of a button's entity is sent to the watch within a few seconds, once it is
  heard. With Stay connected it shows at once.
- **Weather**: sent when the weather entity changes, and every hour.
- **Releases**: the latest firmware release is looked up every hour, when Get updates from changes
  and each time Configure > Watch firmware opens. The Update entity action
  (`homeassistant.update_entity`) on the Firmware entity looks it up straight away.
- **Not heard**: when Home Assistant stops hearing the watch, its entities are unavailable until it
  is heard again, and it is read then.

## Firmware updates

Home Assistant installs firmware over the watch's own firmware-update service, the same one
Gadgetbridge uses. Turn on Settings > Over-the-air on the watch first: since InfiniTime 1.16 it is
off until turned on, for Gadgetbridge too. Enabled keeps it on across restarts; Till reboot turns
it off again when the new firmware starts.

<p>
  <img src="docs/images/firmware.png" alt="The Watch firmware dialog" width="400">
</p>

- **From a release**: Configure > Watch firmware > Get updates from picks what the Firmware entity
  offers: **InfiniTime HA** (the latest release of rgitha/InfiniTime, shown like "InfiniTime HA
  (1.16.2 based on InfiniTime 1.16.1+)") or **Stock InfiniTime** (the latest release of
  InfiniTimeOrg/InfiniTime, without HA Control). Changing it takes effect at once.
- **From a file**: Configure > Watch firmware, then pick a `pinetime-mcuboot-app-dfu-*.zip` as the
  firmware file. The dialog shows the progress, any retry, and ends with the result or
  the error. Closing the dialog cancels the install; the watch remains on its firmware, and the
  next install waits about 10 s for the watch to clear the unfinished one.

The Firmware entity shows the progress, and an HA notification follows when an install ends. The transfer holds the Bluetooth connection until it ends
(several minutes through a proxy); taps and reads wait meanwhile. Firmware updates are much faster when InfiniTime HA is running on the watch.

A proxy can drop chunks of the firmware when its queue is full (depends on number of connections and how busy it is), and the watch then does not acknowledge the receipt and the install stops. The integration then starts the install again from the beginning with a smaller chunk size, for up to 3 tries. The install dialog and the log say which
try it is. If the third try fails too, the install ends with an error and the watch remains on its current firmware.

Below 20% battery an install is refused unless the watch reports that it is on its charger
(InfiniTime HA 1.16.0.6 and later; stock InfiniTime doesn't report charging status, so it needs 20%).

When it ends the watch restarts
into the new firmware. Then open Settings > Firmware on the watch and tap Validate: until then the
watch goes back to the old firmware at its next restart. A failed transfer leaves the current
firmware as it is.

## Known limitations

- No encryption yet: any nearby device that connects can change what the watch shows. Home
  Assistant acts only on commands from its own link.
- Heart rate measurement can't be started from Home Assistant, only from the watch.
- If the ID of an entity which is linked to a button changes, the button shows unavailable until it is
  edited again to point to the correct entity.

## Troubleshooting

- **The watch isn't discovered or shows Unreachable**: a watch connected to a phone doesn't
  advertise, so Home Assistant can't hear it. Disconnect the phone (or turn off its Bluetooth).
  Plain InfiniTime is found by its name, which needs active scanning on the adapter or proxy.
- **"Firmware updates are turned off on the watch"**: turn on Settings > Over-the-air on the watch.
- **An install fails with writes timed out on every try**: the Bluetooth proxy dropped pieces.
  Restart the proxy and install again. A proxy that has been up for a long time or has many connections can get into this
  state.
- **"The watch's battery is at …%"**: put the watch on its charger, or charge it to 20% or more.
- **The watch went back to its old firmware**: the new firmware wasn't validated. After an install,
  open Settings > Firmware on the watch and tap Validate.
- **A button shows failed**: the entity's service failed or Home Assistant didn't answer within
  5 s. The `pinetime_command` event and the log say which.
- **A button shows unavailable after an entity was renamed**: edit the page in Configure > Buttons
  and pick the entity again.

For a report, add the diagnostics download (the device page's menu, Download diagnostics; the
Bluetooth address is left out) and a debug log.

## Removal

Delete the device under Settings, Devices & services, PineTime, then remove the integration
in the Marketplace or HACS, or delete the `custom_components/pinetime` folder.

## Disclaimer

This project is not run by the PINE64 community or Pine Store Ltd. PINE64 and the pinecone logo
are trademarks of Pine Store Ltd, used here under their community brand terms.
