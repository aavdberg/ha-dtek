# Home Assistant – DTEK (ha-dtek)

[![GitHub Release](https://img.shields.io/github/v/release/aavdberg/ha-dtek?include_prereleases&style=flat-square)](https://github.com/aavdberg/ha-dtek/releases)
[![Validate with hassfest](https://github.com/aavdberg/ha-dtek/actions/workflows/hassfest.yml/badge.svg)](https://github.com/aavdberg/ha-dtek/actions/workflows/hassfest.yml)
[![CI](https://github.com/aavdberg/ha-dtek/actions/workflows/lint.yml/badge.svg)](https://github.com/aavdberg/ha-dtek/actions/workflows/lint.yml)
[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg?style=flat-square)](https://github.com/hacs/integration)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg?style=flat-square)](LICENSE)

Custom Home Assistant integration for **DTEK** electricity distribution grids
(ДТЕК Дніпровські електромережі, Київські електромережі, Київські регіональні
електромережі, Одеські електромережі). It fetches both scheduled stabilization
outages (Графіки погодинних відключень / GPV) and **local grid maintenance &
emergency repair notices** directly from DTEK's regional distribution portals.

---

## Why DTEK alongside YASNO?

In Ukraine, electricity supply and network distribution are handled by separate entities:

| Provider | Role | What it provides | What it lacks |
|---|---|---|---|
| **YASNO** | Electricity Supplier | Rotational queue stabilization schedules (GPV) | Local grid maintenance, transformer servicing, emergency cable repairs |
| **DTEK** | Distribution System Operator (DSO) | Real-time network status, house-specific queue mapping, scheduled maintenance windows | Consumer billing & tariff contracts |

### The Problem
Users often receive official DTEK Telegram notifications for scheduled maintenance (e.g. *вул. Центральна 1: 24-09-2026 10:00 - 17:00 geplande werkzaamheden*), but these critical maintenance windows do not appear in YASNO calendars.

**ha-dtek** queries DTEK directly to bridge this gap, providing accurate power status predictions and calendar events in Home Assistant.

### Where outage data comes from

Outage windows are read from the public DTEK portal's address lookup, which reports a start time, an estimated restoration time and a reason per house number. Planned maintenance and emergency repairs are distinguished automatically and surface as `planned` and `emergency` respectively.

No Telegram access is required or used. The Telegram announcements are delivered by DTEK's own bot in a private bot chat, and the Telegram API does not let one bot read another bot's messages, so a user-account (MTProto) session would be needed to consume them. The same information is available from the portal, so the integration reads it there instead.

Be aware that it is not yet confirmed how far in advance the portal publishes a planned maintenance window to the address lookup. It may only appear once the window becomes current, in which case the integration gives less advance notice than the Telegram announcement does. See [issue #20](https://github.com/aavdberg/ha-dtek/issues/20) — the automation examples below that rely on advance warning depend on this.

---

## Features

- **Binary Sensor (`binary_sensor.dtek_power_expected`)**: Immediate `on`/`off` binary state indicating whether electricity is expected at your premises.
- **Countdown Sensors**:
  - `sensor.dtek_next_outage`: Timestamp of the next expected outage.
  - `sensor.dtek_restore_time`: Timestamp when power is scheduled to be restored.
  - `sensor.dtek_outage_reason`: Detailed reason (e.g., *Scheduled maintenance*, *Stabilization schedule*, *Emergency repair*).
  - `sensor.dtek_group`: Associated queue group (e.g., `GPV1.2`).
- **Calendar Platform (`calendar.dtek_outages`)**: Full calendar view of all planned maintenance windows and schedule intervals.
- **Refresh Button**: Request an immediate data refresh from the DTEK device instead of waiting for the next polling interval. DTEK's existing rate-limit and security cooldowns still apply.
- **Personal Cabinet Sensors** (created only when you sign in with a DTEK account, and only for the fields your account actually exposes):
  - `sensor.dtek_customer_name`, `sensor.dtek_eic`, `sensor.dtek_address`, `sensor.dtek_object_type`, `sensor.dtek_contract_capacity`
  - `sensor.dtek_meter_serial`, `sensor.dtek_meter_type`
  - `sensor.dtek_balance` (derived from the account's debit and credit figures)
  - Customer, contract, address and meter sensors retain their last-known values when the cabinet temporarily omits data. New values replace them when available. This cache is in memory only and is cleared on reload or restart; balance and outage data are not cached this way.
- **Zero-Config Account Setup**: Signing in with your Personal Cabinet credentials resolves your account number, EIC code, registered address and queue group automatically — no manual city, street or house number entry required.
- **Automatic Address Resolution**: Enter your settlement, street, and house number to automatically resolve your DTEK queue and local maintenance notices.
- **Manual Queue Fallback**: Enter your queue (e.g. `GPV1.2`) directly if address lookup is temporarily unreachable.
- **Multi-Region DSO Portals**:
  - Dnipro Grids (`dtek-dnem.com.ua`)
  - Kyiv City Grids (`dtek-kem.com.ua`)
  - Kyiv Regional Grids (`dtek-krem.com.ua`)
  - Odesa Grids (`dtek-oem.com.ua`)
- **Privacy & Diagnostics**: Automatic redaction of exact house numbers and session cookies in diagnostic exports.

---

## Installation

### 1. Via HACS (Recommended)

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=aavdberg&repository=ha-dtek&category=integration)

1. Open **HACS** in your Home Assistant instance.
2. Click the three dots menu (top right) → **Custom repositories**.
3. Add `https://github.com/aavdberg/ha-dtek` with category **Integration**.
4. Search for **DTEK Outages** and click **Download**.
5. Restart Home Assistant.

ha-dtek is being prepared for submission to the HACS default store. Once it is
accepted, you can find and install it by searching for **DTEK Outages** without
adding it as a custom repository first.

### 2. Manual Installation

1. Download the latest release from the [Releases page](https://github.com/aavdberg/ha-dtek/releases).
2. Copy the `custom_components/dtek` directory to your Home Assistant `config/custom_components/` folder.
3. Restart Home Assistant.

---

## Configuration

1. In Home Assistant, go to **Settings → Devices & services → Add integration**.
2. Search for **DTEK Outages**.
3. Select your regional DSO (e.g. *Dnipro Grids*).
4. Choose setup method:
   - **Automatic address lookup**: Enter your city/settlement (e.g. `м. Дніпро`), street (`вул. Центральна`), and house number (`1`).
   - **Manual queue selection**: Directly enter your queue identifier (e.g. `GPV1.2`).
5. Click **Submit**.

### Public portal access (Dnipro)

The Dnipro public portal can sometimes return an Incapsula security challenge to
automated requests, preventing address and outage data from loading ([#28](https://github.com/aavdberg/ha-dtek/issues/28), [#29](https://github.com/aavdberg/ha-dtek/issues/29)).
For **Automatic address lookup** or **Manual queue selection**, you can optionally
provide **Portal access** during setup. Open the outages page in a browser, then
in DevTools → Network select an `ajax` request and choose **Copy as cURL**. Paste
the copied command into the field. The integration extracts and stores only the
`_csrf-dtek-dnem` cookie; other cookies in the command are ignored. You can
replace it later in the integration options. If the portal rejects the saved
cookie, Home Assistant asks you to paste a fresh request during reauthentication.

### Personal Cabinet reauthentication

If saved cabinet credentials are rejected, follow Home Assistant's
reauthentication prompt and enter your replacement phone number and password.
The integration validates them against the entry's regional DSO and selected
portal, and verifies access to the existing linked account before saving.
Only the phone number and password are updated; your account, outage group,
options, and entry/entity IDs are preserved. Invalid credentials or connection
errors leave the existing configuration unchanged so you can retry.
Legacy reauthentication also validates access to the selected account through
the account-metadata endpoint before saving replacement credentials; normal
polling still tolerates temporary missing metadata.

### New Dnipro Personal Cabinet (`my.dtek`)

The new portal is an **explicit opt-in**, currently only for Dnipro. Existing
entries keep the legacy `ok.dtek` login unless you change their options.

For an existing cabinet entry, open **Settings → Devices & services → ha-dtek →
Configure**, choose **New Personal Cabinet (my.dtek)**, and submit. If you reset
your password on the new website, enter it in the optional new-password field.
The integration verifies the same linked account before saving the choice.
Your entry and entity IDs are preserved; do not delete the integration to switch.
After saving, the entry reloads and authenticates using the selected portal.

For a new entry, select **New Personal Cabinet (my.dtek) — Dnipro**, sign in,
select your account explicitly. The outage group is discovered from the linked
cabinet profile or registered address. The group field is optional; enter a
confirmed group only if automatic detection fails. No queue is guessed from an
account number. The discovered EIC and address are saved with the entry.
Other DSOs continue to use the legacy flow.

The new client uses an isolated, in-memory cookie session, locally generated
PKCE and validated authorization state. It renews an expired OAuth session and
the account token once on HTTP 401. A failed renewal prompts reauthentication.
Reloads/restarts establish a fresh session using the configured credentials;
cookies and tokens are not copied from your browser or saved in config entries.
Required password/phone changes must be completed on the DTEK website first.
This uses the portal's first-party web protocol, not an officially registered
third-party OAuth client or a supported external HA callback.

Verified new-portal metadata includes registered address, EIC, meter serial
and type. These API requests use the unmodified `X-Id-Token` header; adding an
authorization scheme prefix causes the meter endpoint to reject access. Meter
serial/type are fetched from the linked legacy cabinet's meter endpoints, with
the new-portal meter response retained as a fallback. The integration also
follows DTEK's first-party authorization handoff to obtain a separate session
for the old Dnipro cabinet. It does not send the new account token as a legacy
bearer token or require another password. Legacy requests verify the selected
account and supplement the profile with the queue group, customer name,
contracted capacity and balance when provided.
The verified queue can update the manually entered group after setup.
The known queue remains visible if public outage requests are temporarily
unavailable; outage-dependent entities still become unavailable.

The legacy session stays in memory, is renewed once when rejected, and is
disposed of with the new session. A legacy-source failure is logged without
discarding working new-portal metadata. Missing fields remain unavailable rather
than being fabricated. Energy history and live power measurements are not included.

**The new login does not bypass public-portal security checks.** Outage data
still comes from the separate public shutdowns page. If it returns a challenge,
account/meter data can remain available while outage entities are unavailable.

### Polling and portal blocking

The integration options use **minutes**, not seconds. The schedule check defaults
to 5 minutes and the house status lookup to 15 minutes; both are adjustable from
5 to 60 minutes. The defaults match how often the portal page itself polls. House
status is fetched on the first schedule check after its interval has passed, so its
actual period rounds up to a multiple of the schedule interval. The refresh button fetches
both immediately. These intervals are separate from Home Assistant's automatic
setup retries.

If the public portal returns HTTP 403, HTTP 429, or a recognized Incapsula security
page (sometimes with HTTP 200), ha-dtek pauses portal requests for **15 minutes**.
The pause is shared by entries using the same portal and Home Assistant HTTP
session, including automatic setup retries and manual integration reloads.
Home Assistant may still show "Retrying", but those attempts do not contact the
portal during the pause. Requests can resume on the next attempt after it expires.
A full Home Assistant restart resets the pause; avoid repeated restarts/reloads
while troubleshooting a suspected block.

When a linked Personal Cabinet still returns a profile, setup and account/meter
sensors remain available even if the public outage portal fails or is paused.
Outage sensors and the calendar are marked **unavailable**, not "no outage";
calendar queries report an error rather than a confirmed empty schedule. If
neither source can be refreshed, or no cabinet is linked, the update/setup still
fails. The public cooldown does not block requests to the separate cabinet.

A cooldown reduces request traffic but cannot guarantee that DTEK will remove a
network or IP block. Missing CSRF tokens alone do not prove a block. This source
separation is independent of the selected cabinet authentication method.

---

## Automation Examples

### 1. Telegram Notification 24 Hours Before Planned Maintenance

```yaml
alias: "DTEK: Maintenance alert 24h in advance"
trigger:
  - platform: calendar
    event: start
    offset: "-24:00:00"
    entity_id: calendar.dtek_outages
action:
  - service: telegram_bot.send_message
    data:
      title: "⚠️ DTEK Planned Maintenance in 24 hours"
      message: >
        DTEK maintenance is scheduled to start tomorrow at
        {{ state_attr('calendar.dtek_outages', 'start_time') }}.
        Estimated restoration: {{ state_attr('calendar.dtek_outages', 'end_time') }}.
        Description: {{ state_attr('calendar.dtek_outages', 'description') }}.
```

### 2. Prepare EcoFlow / Home Battery 1 Hour Before Outage

```yaml
alias: "DTEK: Pre-charge EcoFlow battery 1h before outage"
trigger:
  - platform: calendar
    event: start
    offset: "-01:00:00"
    entity_id: calendar.dtek_outages
condition:
  - condition: numeric_state
    entity_id: sensor.ecoflow_battery_level
    below: 90
action:
  - service: switch.turn_on
    target:
      entity_id: switch.ecoflow_ac_fast_charge
  - service: notify.notify
    data:
      title: "🔋 Charging EcoFlow"
      message: "DTEK outage starts in 1 hour. Fast charging battery storage."
```

### 3. Emergency Blackout Safeguard

```yaml
alias: "DTEK: Power outage active"
trigger:
  - platform: state
    entity_id: binary_sensor.dtek_power_expected
    to: "off"
action:
  - service: notify.notify
    data:
      title: "⚡ Power Outage Active"
      message: >
        Power is off according to DTEK schedule.
        Expected restoration: {{ states('sensor.dtek_restore_time') }}.
        Reason: {{ states('sensor.dtek_outage_reason') }}.
```

---

## Development & Contributing

### Setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements_test.txt ruff
```

### Running Checks

```powershell
# Lint & format check
ruff check custom_components/
ruff format --check custom_components/

# Run unit tests
pytest -v
```

### Branching & Merge Gate

- `main` is production; `dev` is the integration branch.
- Every change follows: Plan → Confirm → Issue → Branch from `dev` → PR to `dev` → CI green → Copilot review resolved → Squash merge into `dev`.
- Releases to `main` happen only when explicitly requested.

---

## License

This project is licensed under the [MIT License](LICENSE).
