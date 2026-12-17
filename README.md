# Jira Connector for AutoCAM

An example integration that syncs CNC Router fabrication jobs from Jira to AutoCAM.

## Overview

This connector monitors a Jira Hardware project for issues marked "Ready to Fabricate" and automatically syncs them to AutoCAM. It extracts part information including material, thickness, quantity, and STEP file attachments, organizing them into part categories for CNC routing.

## Features

- **Automatic Sync**: Polls Jira every 60 seconds for new fabrication jobs
- **Part Categories**: Automatically organizes parts by material and thickness
- **STEP File Support**: Extracts and uploads `.step` file attachments
- **Box Tube Pictures**: Copies a PNG, JPEG or WebP on a box tube's ticket (one named with the part number first, else the newest; pasted screenshots count) to the tube's AutoCAM card, when the tube has no picture yet. AutoCAM sites from before pictures are left alone.
- **Draft Flow**: Saves incomplete Jira tickets as AutoCAM drafts and finalizes them when the missing data arrives
- **Cleanup**: Removes parts from AutoCAM when their corresponding Jira tickets are no longer in the queue

## Requirements

- Python 3.x
- A running AutoCAM instance at `localhost:3000`
- Jira account with access to the Hardware project

## Installation

```bash
pip install -r requirements.txt
```

## Configuration

Create a `.env` file in the project root with the following variables:

```env
JIRA_USERNAME=your_jira_email
JIRA_PASSWORD=your_jira_api_token
JIRA_SERVER=https://your-domain.atlassian.net
AUTOCAM_APIKEY=your_autocam_api_key
```

## Usage

Run the connector:

```bash
python JiraConnector.py
```

The connector will continuously poll Jira and sync matching issues to AutoCAM.

## How It Works

1. Queries Jira for issues matching:
   - Project: `Hardware`
   - Assignee: `Empty`
   - Status: `Ready to Fabricate`
   - Machinery: `CNC Router`

2. For each issue, extracts:
   - Part name (summary)
   - Epic name
   - Ticket key
   - Quantity
   - Material
   - Thickness
   - STEP file attachment

3. If required fields are missing, stores or updates an AutoCAM draft while waiting for the remaining information

4. Creates or updates part categories in AutoCAM based on material/thickness combinations

5. Uploads parts with their STEP files to the appropriate category

6. Cleans up any parts in AutoCAM that no longer have corresponding Jira tickets

## Laser Cutter (AutoLaser)

`JiraConnector.py` only takes `Machinery = "CNC Router"` tickets. Laser-cutter
tickets go to AutoLaser, the kiosk next to the laser, through `laser.py`:

- `laser.py queue` lists every `Machinery = "Laser Cutter"` ticket with its
  material, thickness, quantity, epic, DXFs and first picture. Files the laptop
  already has (by attachment id, in `KNOWN_IDS`) aren't sent again.
- `laser.py move` moves tickets forward and nothing else: Ready to Fabricate →
  Manufacturing when a plate starts cutting, Manufacturing → Post Processing
  once every copy is cut. Each move is checked against the ticket's current
  status, so Jira never goes backwards. Results come back one per move.

AutoLaser holds no Jira credentials. It connects over SSH with one key whose
`authorized_keys` entry is
`restrict,command="/home/homelab/Jira-Connector/laser-ssh"`. `laser-ssh`
accepts only attachment ids or `move <base64>` and pipes `laser.py` into the
running `jira-connector` container, so it uses the connector's `.env` and a
`git pull` deploys it without restarting the AutoCAM sync.

## Jira Custom Fields

This connector expects the following custom fields on Jira issues:

| Field | Custom Field ID | Description |
|-------|-----------------|-------------|
| Epic Link | `customfield_10110` | Link to parent epic |
| Quantity | `customfield_10206` | Number of parts to fabricate |
| Material | `customfield_10202` | Material type (e.g., Aluminum, Steel) |
| Thickness | `customfield_10207` | Material thickness |

## License

MIT






