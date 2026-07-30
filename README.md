# nx-upgrade

NX-OS image staging and upgrade automation using SFTP and Netmiko.

## Setup

Install dependencies:

```powershell
pip install -r requirements.txt
```

## Local Configuration

This repo uses the standard example-file pattern so real device and SFTP details are not committed.

Copy the example files and fill in your local values:

```powershell
Copy-Item devices.example.yaml devices.yaml
Copy-Item sftp.example.yaml sftp.yaml
```

Keep `devices.yaml` and `sftp.yaml` local. They are ignored by Git because they can contain device IPs, usernames, passwords, SFTP server details, and image paths.

If `sftp.yaml` does not include a password, the script prompts for it at runtime.

## Usage

Preview actions without connecting to switches:

```powershell
python main.py --dry-run
```

Copy only, without installing:

```powershell
python main.py --copy-only
```

Run an upgrade with an explicit worker count:

```powershell
python main.py --workers 1
```

Limit to specific hosts:

```powershell
python main.py --limit 192.0.2.10 192.0.2.11
```

## Safety

Upgrades and reloads are disruptive. Keep worker count low unless you intentionally want parallel upgrades.

## GitHub Safety

Commit `devices.example.yaml` and `sftp.example.yaml`, not the real local files.

Do not commit credentials, private keys, local images, or environment-specific inventories.
