# Runbook: Power readings (Raspberry Pi 5)

What the Grafana dashboard **Site power (Pi 5)** shows, where the numbers come from, and how to fix it when they stop.

## What is measured
- The Raspberry Pi 5 has a power chip (PMIC) that reports the current and voltage of each internal power rail (`vcgencmd pmic_read_adc`). Only `lark-k3s-01` and `lark-k3s-02` are Pi 5s; the Pi 4s (`lark-k3s-03`, `lark-dns-01`) have no such chip, and neither does the switch.
- **Watts** are the sum of current × voltage over the rails that report both. That covers the processor, memory and the board's internal supplies, **not** USB devices, the SD card's full draw or losses in the power supply, so a meter at the wall reads more. On 11-28-2026 at idle, `lark-k3s-01` read about 3.1 W.
- **EXT5V** is the 5 V input from the power supply. A Pi 5 wants about 5.1 V; readings well below 4.8 V mean the supply or cable is too weak.

## How it works
1. Ansible role `pi_power` creates `/var/lib/node_exporter/textfile` on every cluster node (node-exporter reads it everywhere, and a missing directory raises `NodeTextFileCollectorScrapeError`). On Pi 5s only (it checks `/proc/device-tree/model`) it also installs `/usr/local/bin/pi-power-metrics` and the systemd timer `pi-power-metrics.timer`.
2. Every 30 s the timer runs the script, which writes `/var/lib/node_exporter/textfile/pi_power.prom` atomically: `rpi_pmic_current_amperes{rail}`, `rpi_pmic_voltage_volts{rail}`, `rpi_pmic_power_watts` and `rpi_pmic_read_success`.
3. node-exporter reads that directory through `--collector.textfile.directory` (set in `platform/apps/kube-prometheus-stack.yaml`; the node's root is mounted at `/host/root`), and Prometheus scrapes it with the other node metrics.
4. The dashboard is `platform/config/monitoring/power-dashboard.yaml`.

## Install or update
Run the playbook **before** node-exporter is given the textfile directory, so the directory exists on every node. WSL, from `ansible/` (only the power play; it changes nothing else):
```bash
ansible-playbook playbooks/site.yml -K --tags power
```

## Troubleshooting
| Symptom | Check | Fix |
|---|---|---|
| No values for a Pi 5 | `ssh larkadmin@lark-k3s-01.local cat /var/lib/node_exporter/textfile/pi_power.prom` | Missing file: `systemctl status pi-power-metrics.timer`, then rerun the playbook. File present: node-exporter is not reading it; check its `--collector.textfile.directory` argument |
| "Power chip read" shows Failed | `ssh larkadmin@lark-k3s-01.local vcgencmd pmic_read_adc` | The firmware tools are missing or broken; update the node (`patch.yml`) |
| Watts look too low compared with a wall meter | Expected | Only the measured rails are counted (see above) |
